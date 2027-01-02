"""统一 AI 网关执行引擎与动态 API 后缀路由（四端自动适配 + 故障转移 + OD币计费）。"""

from __future__ import annotations

import asyncio
import contextvars
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
import re
import time
import threading
import hashlib
from dataclasses import replace
from typing import Any, AsyncIterator

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.requests import ClientDisconnect

from . import flash_variant as fv
from . import usage as usage_meter, openai_provider, dot_bridge
from collections import deque
from . import gateway_adapt, gateway_media
from .gateway_errors import public_error
from . import client_detect, native_stream, trace_store, chat, db, gateway_db, gateway_protocols as proto, gateway_router as router, model_registry as registry, pricing

_GEMINI_PATH_RE = re.compile(r"^/models/([^/:]+):(generateContent|streamGenerateContent)$")


from . import gateway_billing, gateway_files, gateway_rejections, response_history
from . import activity, reconciliation, qoder_limits

def _extract_usage(raw_usage: dict[str, Any] | None) -> dict[str, int]:
    return usage_meter.extract(raw_usage)


def _account_proxy(secret: dict[str, Any], settings: dict[str, Any]) -> str | None:
    proxies = db.resolve_proxies(settings, secret["app"], secret.get("profile"))
    if not proxies and db.proxy_required(secret["app"], secret.get("profile")):
        raise router.GatewayError("代理节点不可用，请重新选择", status_code=503, code="proxy_unavailable")
    return proxies[0] if proxies else None


def _reject_policy(message: str) -> None:
    if re.search(r'"code"\s*:\s*"?11148',message):
        raise router.GatewayError('工具调用与返回结果不匹配（11148）',status_code=400,code='invalid_tools')
    if '11128' in message and ('channel' in message.lower() or 'code' in message):
        raise router.GatewayError('上游拒绝当前调用渠道（11128），请检查渠道授权', status_code=400, code='policy_denied')
    if re.search(r'"retry"\s*:\s*false', message):
        raise router.GatewayError('上游明确拒绝重试', status_code=400, code='policy_denied')


def _terminal(exc: Exception) -> bool:
    return isinstance(exc, router.GatewayError) and (exc.code in ('policy_denied','invalid_tools','official_usage_unavailable','official_budget_mismatch') or
        (400 <= exc.status_code < 500 and exc.status_code not in (408,429)))


def _app_wide_terminal(exc: Exception) -> bool:
    """Terminal failures caused by the request/adapter contract, not one account's auth/quota."""
    return isinstance(exc, router.GatewayError) and getattr(exc, "code", "") in (
        "policy_denied", "invalid_tools",
        "unsupported_request", "unsupported_options",
    )


_ACCOUNT_SCOPED_4XX_CODES = frozenset({
    "upstream_auth", "upstream_permission", "upstream_quota", "upstream_balance",
    "incomplete_response", "unexpected_tool", "parallel_tools", "missing_tool",
})
_REQUEST_FATAL_CODES = frozenset({
    "invalid_output_limit", "invalid_request", "invalid_json",
    "unsupported_state", "request_too_large", "model_not_found",
})


def _client_contract_error(exc: Exception) -> bool:
    """True for request/client 4xx errors that must not penalize account health."""
    if not isinstance(exc, router.GatewayError):
        return False
    status = exc.status_code
    if not (400 <= status < 500):
        return False
    code = getattr(exc, "code", "") or ""
    if code in _ACCOUNT_SCOPED_4XX_CODES or code == "policy_denied":
        return False
    return status not in (401, 402, 403, 408, 429)


def _penalize_health(exc: Exception) -> bool:
    code = getattr(exc, "code", "") or ""
    if code in ("unsupported_request", "unsupported_options", "invalid_tools",
                "local_busy", "sharing_limit"):
        return False
    return not _client_contract_error(exc)


def _attempt_budget(remaining: float, timeout_sec: float, *, has_other_accounts: bool) -> float:
    """Compute one attempt's timeout budget from the remaining overall budget.

    With another distinct account candidate still reachable, cap this attempt at
    60% of the available time so failover keeps a geometrically shrinking share.
    Short budgets get a floor of min(available, 10s). When no other account
    remains (only same-account model variants), give the attempt all available
    time so single-account long generations are not cut short. Never exceed
    remaining (or an explicit positive configured timeout).
    """
    remaining = max(0.0, float(remaining))
    configured = max(0.0, float(timeout_sec)) if timeout_sec is not None else remaining
    available = min(remaining, configured) if configured > 0 else remaining
    if available <= 0:
        return 0.0
    if not has_other_accounts:
        return available
    cap = available * 0.6
    floor = min(available, 10.0)
    return min(available, max(cap, floor))


def _first_token_budget(attempt_timeout: float, timeout_sec: float) -> float:
    cap = max(15.0, min(45.0, float(timeout_sec) * 0.375))
    return min(max(0.0, float(attempt_timeout)), cap)


def _has_other_account_candidate(
    candidates: list[dict[str, Any]],
    start: int,
    current_aid: int,
    *,
    blocked_accounts: set[int],
    blocked_apps: set[str],
    attempted_accounts: set[int],
    max_accounts: int,
) -> bool:
    """Rough lookahead for a reachable different-account candidate.

    Candidates contain model variants for the same account, so only distinct
    account_id values count. Blocked accounts/apps are ignored, and once
    max_accounts distinct accounts have been attempted a new account can no
    longer start (already-attempted accounts may still retry another variant
    because that does not consume a new account slot).
    """
    can_add_account = len(attempted_accounts) < max_accounts
    for member in candidates[start + 1:]:
        other = member.get("account_id")
        if other is None or other == current_aid or other in blocked_accounts:
            continue
        if member.get("app") in blocked_apps:
            continue
        if other in attempted_accounts or can_add_account:
            return True
    return False


def _relay_http_timeout(seconds: float) -> httpx.Timeout:
    seconds = max(0.001, float(seconds))
    return httpx.Timeout(seconds, connect=min(10.0, seconds))


def _relay_deadline_error() -> router.GatewayError:
    return router.GatewayError("上游中转请求超时", status_code=504, code="upstream_timeout")


def _public_response(protocol, status, code="", headers=None):
    status, code, message = public_error(status, code)
    return JSONResponse(proto.format_protocol_error(protocol, message, status_code=status, code=code),
                        status_code=status, headers=headers)


def _retry_headers(error: Exception) -> dict[str, str]:
    value = getattr(error, "retry_after", 0) or 0
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return {}
    if not math.isfinite(seconds) or seconds <= 0:
        return {}
    return {"Retry-After": str(max(1, math.ceil(seconds)))}


def _attach_retry_after(error: router.GatewayError, response: httpx.Response) -> router.GatewayError:
    wait = qoder_limits._seconds(response.headers.get("Retry-After"))
    if wait:
        error.retry_after = wait
    return error


def _check_tools(calls):
    for call in calls or []:
        fn = call.get('function') if isinstance(call,dict) else None
        if not isinstance(fn,dict) or not fn.get('name') or not call.get('id'):
            raise router.GatewayError('上游工具调用缺少名称或 ID',status_code=502)
        try:
            args = json.loads(fn.get('arguments') or '{}')
            if not isinstance(args,dict):
                raise ValueError
        except (ValueError,TypeError):
            raise router.GatewayError('上游工具参数不完整，请检查输出上限',status_code=502) from None


def _check_frame(frame):
    if not isinstance(frame, dict):
        raise router.GatewayError('上游数据格式错误', status_code=502)
    if frame.get('error') or frame.get('type') == 'error' or str(frame.get('code')) == '11128' or (isinstance(frame.get('retry_policy'),dict) and frame['retry_policy'].get('retry') is False):
        _reject_policy(json.dumps(frame))
        error = frame.get("error") or frame
        if isinstance(error, dict):
            codes = {str(error.get(k, "")).lower() for k in ("status", "status_code", "code", "type")}
            if codes & {"429","rate_limit_error","rate_limit_exceeded","too_many_requests"}:
                raise router.GatewayError("上游限流", status_code=429, code="upstream_throttled")
            if codes & {"402","insufficient_quota","quota_exceeded","insufficient_balance"} or chat.relay_balance_exhausted(error):
                raise router.GatewayError("上游额度不足", status_code=402, code="upstream_quota")
        raise router.GatewayError('上游在响应中返回错误', status_code=502)
    choices = frame.get('choices') or []
    if not isinstance(choices,list) or (choices and not isinstance(choices[0],dict)):
        raise router.GatewayError('上游候选格式错误', status_code=502)


async def _recover_official_async(secret, upstream_code, proxy):
    try:
        fresh = await asyncio.to_thread(
            chat.recover_official_credential, secret["id"], upstream_code, proxy=proxy
        )
    except chat.ChatError as exc:
        raise router.GatewayError(
            str(exc), status_code=exc.details.get("status_code", 401),
            code=exc.details.get("code", "subscription_reauth_required"),
        ) from None
    chat.adopt_official_secret(secret, fresh)


async def _stream_official(req, secret, timeout):
    proxy = _account_proxy(secret, await asyncio.to_thread(db.load_settings))
    for attempt in range(2):
        credential = secret["credential"]
        try:
            events = (openai_provider.stream(req, credential, timeout, proxy=proxy) if proxy
                      else openai_provider.stream(req, credential, timeout))
            async for ev in events:
                yield ev
            return
        except openai_provider.OpenAIError as exc:
            if attempt == 0 and exc.status_code == 401:
                await _recover_official_async(secret, exc.upstream_code, proxy)
                proxy = _account_proxy(secret, await asyncio.to_thread(db.load_settings))
                continue
            raise router.GatewayError(str(exc), status_code=exc.status_code, code=exc.code) from None


async def _stream_dot(account_id, req, timeout):
    keepalive = max(2.0, min(10.0, float(timeout) / 2.0 if timeout else 5.0))
    try:
        async for ev in dot_bridge.stream(
            account_id, req, max(0.5, float(timeout)), keepalive_interval=keepalive
        ):
            yield ev
    except dot_bridge.DotError as exc:
        raise router.GatewayError(str(exc), status_code=exc.status_code, code=exc.code) from None


# Catalogue discovery performs synchronous DB and HTTP work. Isolate it from
# both the event loop and the executor shared by authentication and billing.
_RELAY_LOOKUP_WORKERS = 8
_relay_lookup_pool = ThreadPoolExecutor(max_workers=_RELAY_LOOKUP_WORKERS, thread_name_prefix="relay-catalog")
# Synchronous IDE/bridge upstream streams (workbuddy_ai, codebuddy_ai, qoder, etc.)
# hold one thread for the entire stream duration. Isolate them from the default
# asyncio.to_thread executor so concurrent streaming outputs cannot starve auth,
# routing, settings loads, or billing settlement.
_IDE_STREAM_WORKERS = max(16, int(os.getenv("ODAI_IDE_STREAM_WORKERS", "64")))
_ide_stream_pool = ThreadPoolExecutor(max_workers=_IDE_STREAM_WORKERS, thread_name_prefix="ide-stream")
_ide_slots = threading.BoundedSemaphore(_IDE_STREAM_WORKERS)
_relay_lookup_states_lock = threading.Lock()
_relay_lookup_states = {}


class _RelayLookupState:
    def __init__(self):
        self.slots = asyncio.Semaphore(_RELAY_LOOKUP_WORKERS)
        self.accounts = {}


class _RelayAccountGate:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.users = 0


def _relay_lookup_state(loop):
    with _relay_lookup_states_lock:
        for old in tuple(_relay_lookup_states):
            if old.is_closed():
                _relay_lookup_states.pop(old, None)
        state = _relay_lookup_states.get(loop)
        if state is None:
            state = _relay_lookup_states[loop] = _RelayLookupState()
        return state


async def _relay_route_candidates_async(aid, model, deadline):
    async def resolve():
        loop = asyncio.get_running_loop()
        state = _relay_lookup_state(loop)
        gate = state.accounts.get(aid)
        if gate is None:
            gate = state.accounts[aid] = _RelayAccountGate()
        gate.users += 1
        locked = submitted = handed_off = False

        def release():
            if submitted:
                state.slots.release()
            if locked:
                gate.lock.release()
            gate.users -= 1
            if not gate.users:
                state.accounts.pop(aid, None)

        def finished(work, waiter):
            # Called on the owning event loop only after the concurrent
            # Future has finished. A cancelled client cannot release a
            # permit for a blocking HTTP call still running.
            try:
                if not waiter.done():
                    if work.cancelled():
                        waiter.cancel()
                    elif (error := work.exception()) is not None:
                        waiter.set_exception(error)
                    else:
                        waiter.set_result(work.result())
            finally:
                release()

        try:
            # Queue at most one worker per account; an account's waiters
            # must not occupy all of the shared catalogue workers.
            await gate.lock.acquire()
            locked = True
            await state.slots.acquire()
            submitted = True
            context = contextvars.copy_context()
            abandoned = threading.Event()

            def lookup():
                if abandoned.is_set() or time.monotonic() >= deadline:
                    raise _relay_deadline_error()
                return context.run(chat.relay_route_candidates, aid, model)

            # Retain the concurrent Future separately from the caller waiter.
            # On cancellation we can remove a job still waiting for a thread
            # (including a pool shared with a closing event loop).
            waiter = loop.create_future()
            work = _relay_lookup_pool.submit(lookup)

            def notify(job):
                try:
                    loop.call_soon_threadsafe(finished, job, waiter)
                except RuntimeError:
                    if not loop.is_closed():
                        raise
                    # A replaced loop's state is discarded, never released
                    # from this worker thread or transferred to a new loop.

            work.add_done_callback(notify)
            handed_off = True
            try:
                return await waiter
            except asyncio.CancelledError:
                abandoned.set()
                work.cancel()
                raise
        finally:
            if not handed_off:
                release()

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _relay_deadline_error()
    # Use the native timeout context on the caller task (including any
    # gate/slot wait), so a queue timeout is distinguishable from another
    # cancellation. Arm it only after checking the real absolute deadline,
    # because coarse asyncio clocks may invoke a timer a tick early.
    loop = asyncio.get_running_loop()
    limit = asyncio.timeout(None)
    tick = time.get_clock_info("monotonic").resolution
    handle = None

    def check_deadline():
        nonlocal handle
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            limit.reschedule(loop.time())
        else:
            handle = loop.call_later(max(remaining, 2 * tick), check_deadline)

    try:
        async with limit:
            check_deadline()
            result = await resolve()
            if time.monotonic() >= deadline:
                raise _relay_deadline_error()
            return result
    except TimeoutError:
        if limit.expired():
            raise _relay_deadline_error() from None
        raise
    finally:
        if handle is not None:
            handle.cancel()


def _media_keys(candidates, req):
    if not candidates:
        return candidates
    kinds = gateway_media.required(req.messages)
    if not kinds:
        return candidates
    eligible = [key for key in candidates if gateway_media.supports(key, kinds)]
    if not eligible:
        raise router.GatewayError("上游目录不支持该附件", status_code=400, code="unsupported_media")
    return sorted(eligible, key=lambda key: not gateway_media.confirmed(key, kinds))


async def _call_relay_nonstream(
    secret: dict[str, Any],
    req: proto.CanonicalRequest,
    settings: dict[str, Any],
    timeout_sec: float,
    *,
    deadline: float | None = None,
) -> tuple[str, list[dict[str, Any]] | None, str, dict[str, int], str]:
    if deadline is None:
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
    candidates = await _relay_route_candidates_async(secret["id"], req.model, deadline)
    candidates = _media_keys(candidates, req)
    if not candidates:
        raise router.GatewayError("上游中转站未绑定有效 API Key", status_code=502, code="upstream_no_key")
    client = router.get_async_client(_account_proxy(secret, settings), timeout_sec, candidates[0]["base_url"])
    last_err: Exception | None = None
    queue = deque((candidate, None) for candidate in candidates)
    while queue:
        cand, fallback = queue.popleft()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _relay_deadline_error()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ODAI-Gateway/1.0",
            **(cand.get("headers") or {}),
            "Authorization": f"Bearer {cand['key']}",
        }
        data = fallback or req.to_openai_body(force_stream=False)
        try:
            resp = await asyncio.wait_for(
                client.post(cand["base_url"] + "/v1/chat/completions", headers=headers,
                            json=data,
                            timeout=_relay_http_timeout(remaining)),
                timeout=remaining,
            )
        except TimeoutError:
            raise _relay_deadline_error() from None
        except httpx.HTTPError as exc:
            last_err = router.GatewayError(f"上游连接失败（{type(exc).__name__}）", status_code=502, code="upstream_retryable")
            continue
        if resp.is_redirect:
            raise router.GatewayError("中转站返回重定向，请核对站点地址", status_code=502)
        if resp.status_code >= 400:
            _reject_policy(resp.text)
            repaired = gateway_adapt.retry_payload(data, resp.status_code, resp.text, req.adapt_steps)
            if repaired is not None:
                queue.appendleft((cand, repaired))
                continue
        if resp.status_code == 403 and chat.relay_balance_exhausted(resp.text):
            last_err = _attach_retry_after(router.GatewayError(
                "上游余额不足（HTTP 403）", status_code=403, code="upstream_balance"), resp)
            continue
        if resp.status_code in (429, 500, 502, 503, 504):
            last_err = router.GatewayError(f"上游临时不可用（HTTP {resp.status_code}）", status_code=resp.status_code, code="upstream_retryable")
            if resp.status_code == 429:
                _attach_retry_after(last_err, resp)
            continue
        if resp.status_code >= 400:
            detail = chat._redact_upstream(resp.text[:240], headers)
            last_err = router.GatewayError(f"上游返回错误（HTTP {resp.status_code}）：{detail}", status_code=resp.status_code, code="upstream_error")
            continue
        try:
            data = resp.json()
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            last_err = router.GatewayError('上游返回格式异常', status_code=502, code='upstream_retryable')
            continue
        _check_frame(data)
        choices = data.get("choices") or []
        msg = (choices[0].get("message") or {}) if choices else {}
        if not isinstance(msg,dict):
            raise router.GatewayError("上游消息格式错误", status_code=502)
        text = str(msg.get("content") or "")
        tool_calls = msg.get("tool_calls") if isinstance(msg.get("tool_calls"), list) else None
        finish = str((choices[0].get("finish_reason") or "stop")) if choices else "stop"
        reasoning = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
        secret["_receipt"] = reconciliation.ref(getattr(resp,"headers",{}))
        return text, tool_calls, finish, _extract_usage(data.get("usage")), reasoning
    if last_err is not None:
        raise last_err
    raise router.GatewayError("上游中转站没有可用调度渠道", status_code=502, code="upstream_no_key")


async def _stream_relay(
    secret: dict[str, Any],
    req: proto.CanonicalRequest,
    settings: dict[str, Any],
    timeout_sec: float,
    *,
    deadline: float | None = None,
) -> AsyncIterator[dict[str, Any]]:
    if deadline is None:
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
    candidates = await _relay_route_candidates_async(secret["id"], req.model, deadline)
    candidates = _media_keys(candidates, req)
    if not candidates:
        raise router.GatewayError("上游中转站未绑定有效 API Key", status_code=502, code="upstream_no_key")
    client = router.get_async_client(_account_proxy(secret, settings), timeout_sec, candidates[0]["base_url"])
    last_err: Exception | None = None
    queue = deque((candidate, None) for candidate in candidates)
    while queue:
        cand, fallback = queue.popleft()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _relay_deadline_error()
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "User-Agent": "ODAI-Gateway/1.0",
            **(cand.get("headers") or {}),
            "Authorization": f"Bearer {cand['key']}",
        }
        emitted = ended = False
        reported = {}
        decoder = native_stream.Decoder(req.protocol) if req.use_native else None
        if decoder and req.protocol=='claude':
            headers['anthropic-version']='2023-06-01'
        path = native_stream.PATHS[req.protocol] if decoder else '/v1/chat/completions'
        data = fallback or (native_stream.payload(req) if decoder else req.to_openai_body(force_stream=True))
        headers['Accept']='text/event-stream'
        try:
            async with client.stream("POST", cand["base_url"] + path, headers=headers, json=data,
                                     timeout=_relay_http_timeout(remaining)) as resp:
                if resp.is_redirect:
                    raise router.GatewayError("中转站返回重定向，请核对站点地址", status_code=502)
                if resp.status_code in (429, 500, 502, 503, 504):
                    body = chat._redact_upstream((await resp.aread()).decode("utf-8", errors="ignore"), headers)
                    _reject_policy(body)
                    error = router.GatewayError(f"上游临时不可用（HTTP {resp.status_code}）：{body[:200]}",
                                                status_code=resp.status_code, code="upstream_retryable")
                    if resp.status_code == 429:
                        _attach_retry_after(error, resp)
                    raise error
                if resp.status_code >= 400:
                    raw = (await resp.aread()).decode("utf-8", errors="ignore")
                    body = chat._redact_upstream(raw, headers)
                    _reject_policy(raw)
                    repaired = gateway_adapt.retry_payload(data, resp.status_code, raw, req.adapt_steps)
                    if repaired is not None:
                        queue.appendleft((cand, repaired))
                        continue
                    if resp.status_code == 403 and chat.relay_balance_exhausted(body):
                        raise _attach_retry_after(router.GatewayError(
                            "上游余额不足（HTTP 403）", status_code=403, code="upstream_balance"), resp)
                    raise router.GatewayError(f"上游返回错误（HTTP {resp.status_code}）：{body[:200]}",
                                              status_code=resp.status_code, code="upstream_error")
                secret["_receipt"] = reconciliation.ref(getattr(resp,"headers",{}))
                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if not payload:
                        continue
                    if payload == "[DONE]":
                        ended = decoder.ended if decoder else True
                        break
                    try:
                        chunk = json.loads(payload)
                    except ValueError as exc:
                        raise router.GatewayError("上游流数据损坏", status_code=502) from exc
                    _check_frame(chunk)
                    if decoder:
                        try:
                            for event in decoder.events(chunk):
                                emitted = True
                                yield event
                            if decoder.ended:
                                ended = True
                                yield dict(type='usage',usage=_extract_usage(decoder.usage))
                                yield dict(type='finish',reason=decoder.finish)
                                break
                        except (TypeError, KeyError, AttributeError, ValueError):
                            raise router.GatewayError("原生响应格式错误",status_code=502) from None
                        continue
                    if isinstance(chunk.get("usage"), dict):
                        yield {"type": "usage", "usage": _extract_usage(usage_meter.merge(reported,chunk["usage"]))}
                    choices = chunk.get("choices") or []
                    if choices:
                        if choices[0].get('finish_reason'):
                            ended = True
                            yield {'type':'finish','reason':choices[0]['finish_reason']}
                        fragment = choices[0].get('delta') or {}
                        if not isinstance(fragment,dict):
                            raise router.GatewayError("上游增量格式错误",status_code=502)
                        if fragment.get('tool_calls'):
                            emitted = True
                            yield {'type': 'tool_calls', 'calls': fragment['tool_calls']}
                        reasoning = fragment.get('reasoning_content') or fragment.get('reasoning')
                        if isinstance(reasoning, str) and reasoning:
                            emitted = True
                            yield {'type': 'reasoning', 'text': reasoning}
                        delta = fragment.get("content")
                        if delta:
                            emitted = True
                            yield {"type": "delta", "text": str(delta)}
            if not ended:
                raise router.GatewayError("上游流提前断开", status_code=502)
            return
        except (router.GatewayError, httpx.HTTPError) as exc:
            err = exc if isinstance(exc, router.GatewayError) else router.GatewayError(
                f"上游连接失败（{type(exc).__name__}）", status_code=502, code="upstream_retryable")
            last_err = err
            if emitted or getattr(err, "code", "") in ("policy_denied", "invalid_tools"):
                raise err
            continue
    if last_err is not None:
        raise last_err
    raise router.GatewayError("上游中转站没有可用调度渠道", status_code=502, code="upstream_no_key")


async def _stream_ide_bridge(account_id: int, req: proto.CanonicalRequest) -> AsyncIterator[dict[str, Any]]:
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[dict[str, Any] | Exception | None] = asyncio.Queue()

    stop = chat.StreamCancellation()
    cancelled = stop.cancelled

    def _worker() -> None:
        token = chat.stream_cancellation.set(stop)
        try:
            if cancelled.is_set():
                return
            options = req.to_openai_body(force_stream=True)
            for field in ('messages', 'stream', 'model', 'stream_options'):
                options.pop(field, None)
            for ev in chat.chat_stream_for_account_messages(account_id, req.model, req.messages, options=options):
                if cancelled.is_set():
                    return
                if ev.get('type') == 'error':
                    raise chat.ChatError(str(ev.get('message') or ev.get('error') or '上游流错误'))
                if ev.get("type") == "delta" and ev.get("text"):
                    loop.call_soon_threadsafe(queue.put_nowait, {"type": "delta", "text": str(ev["text"])})
                elif ev.get('type') in ('tool_calls','finish'):
                    loop.call_soon_threadsafe(queue.put_nowait, ev)
                elif ev.get('type') == 'reasoning' and ev.get('text'):
                    loop.call_soon_threadsafe(queue.put_nowait, {'type': 'reasoning', 'text': str(ev['text'])})
                elif ev.get("type") == "usage":
                    loop.call_soon_threadsafe(queue.put_nowait, {"type": "usage", "usage": _extract_usage(ev),
                                                               "receipt": ev.get("receipt"), "credits": ev.get('credits')})
        except Exception as exc:
            if not cancelled.is_set():
                loop.call_soon_threadsafe(queue.put_nowait, exc)
        finally:
            chat.stream_cancellation.reset(token)
            if not cancelled.is_set():
                loop.call_soon_threadsafe(queue.put_nowait, None)

    # A cancelled asyncio wrapper is not proof that a blocking read ended.
    if not _ide_slots.acquire(blocking=False):
        raise router.GatewayError("上游请求繁忙，请稍后重试", status_code=503)
    try:
        fut = _ide_stream_pool.submit(_worker)
    except BaseException:
        _ide_slots.release()
        raise
    fut.add_done_callback(lambda _: _ide_slots.release())
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(),timeout=120)
            except TimeoutError:
                raise router.GatewayError("上游响应超时", status_code=504) from None
            if item is None:
                break
            if isinstance(item, Exception):
                if isinstance(item, chat.ChatError) and item.result == 'UPSTREAM_REJECTED':
                    rejected = router.GatewayError(item.message, status_code=item.details.get('status_code',400), code='policy_denied')
                    rejected.upstream_request_id = item.details.get("request_id")
                    wait = item.details.get("retry_after_sec")
                    if wait:
                        rejected.retry_after = wait
                    raise rejected
                _reject_policy(str(item))
                if isinstance(item, chat.ChatError) and item.result == 'INVALID_TOOLS':
                    raise router.GatewayError(item.message, status_code=400, code='invalid_tools')
                if isinstance(item, chat.ChatError) and item.result in ("NO_ENTITLEMENT","INSUFFICIENT_QUOTA","QUOTA_EXCEEDED"):
                    if item.details.get("code") == "upstream_balance":
                        error = router.GatewayError(item.message, status_code=403, code="upstream_balance")
                    else:
                        error = router.GatewayError(item.message, status_code=402, code="upstream_quota")
                    wait = item.details.get("retry_after_sec")
                    if wait:
                        error.retry_after = wait
                    raise error
                if isinstance(item, chat.ChatError) and item.result in ('COOLDOWN', 'BUSY', 'QUEUED', 'RATE_LIMITED'):
                    error = router.GatewayError(item.message, status_code=429, code='upstream_throttled' if item.result == 'RATE_LIMITED' else 'local_busy')
                    error.retry_after = item.details.get('retry_after_sec', 0)
                    raise error
                if isinstance(item, chat.ChatError):
                    details = item.details or {}
                    status = details.get('status_code')
                    code = details.get('code') if isinstance(details.get('code'), str) and details.get('code') else 'upstream_error'
                    error = router.GatewayError(
                        item.message,
                        status_code=status if type(status) is int and 400 <= status <= 599 else 502,
                        code=code,
                    )
                    wait = details.get('retry_after_sec')
                    if wait:
                        error.retry_after = wait
                    raise error
                raise router.GatewayError(str(item), status_code=502, code="upstream_retryable")
            yield item
    finally:
        stop.cancel()
        fut.cancel()


def _upstream_request(req: proto.CanonicalRequest, member: dict[str, Any]) -> proto.CanonicalRequest:
    native = member.get('upstream_model') or (member.get('model_routes') or {}).get(req.model.lower())
    upstream = replace(req, model=native) if native else req
    plan = member.get("_output_plan")
    if plan and plan["effective"] < plan["requested"]:
        upstream = replace(upstream, max_tokens=plan["effective"])
    if "_effort_options" in member or (req.adapt_steps is not None and req.reasoning_effort
                                       and "reasoning_effort" in req.extra):
        opts = member.get("_effort_options", req.extra)
        level = opts.get("reasoning_effort")
        body = dict(upstream.native_input or {})
        if upstream.protocol == "openai_responses":
            reasoning = dict(body.get("reasoning") or {})
            reasoning.pop("effort", None)
            if level:
                reasoning["effort"] = level
            body.pop("reasoning", None)
            if reasoning:
                body["reasoning"] = reasoning
        elif upstream.protocol == "openai":
            body.pop("reasoning_effort", None)
            if level:
                body["reasoning_effort"] = level
        elif upstream.protocol == "claude":
            if "thinking" not in opts:
                body.pop("thinking", None)
            oc = dict(body.get("output_config") or {})
            oc.pop("effort", None)
            if level:
                oc["effort"] = level
            body.pop("output_config", None)
            if oc:
                body["output_config"] = oc
        upstream = replace(upstream, extra=opts, native_input=body, reasoning_effort=level or "")
    if "_wb_options" in member:
        upstream = replace(upstream, extra=member["_wb_options"])
    return upstream


def _attempt_step(aid, native, app, member):
    step = _attempt(aid, native, app)
    if member.get("_effort_plan"):
        step["effort_plan"] = member["_effort_plan"]
    plan = member.get("_output_plan")
    if plan:
        step["output_plan"] = plan
        step["reason"] += (f" · 请求 {plan['requested']} → 实际 {plan['effective']}"
                           f" · 目录上限 {plan['maximum'] or '未知'} · {plan['reason']}")
        if plan["shared"]:
            step["reason"] += f" · 共享窗口 {plan['shared']} / 剩余 {plan['remaining']}"
    return step


def _member_multiplier(member: dict[str, Any], aid: int, native_model: str) -> float | None:
    mult = member.get("_multiplier")
    if type(mult) in (int, float) and 0 <= mult < float("inf"):
        return mult
    cmap = pricing._account_cached_models_map(aid)
    meta = cmap.get(native_model) or next((v for k, v in cmap.items() if k.lower() == native_model.lower()), None)
    val = meta.get("multiplier") if isinstance(meta, dict) else None
    return val if type(val) in (int, float) and 0 <= val < float("inf") else None


_sessions = {}


def _session_key(headers, key, req):
    sid = headers.get("session_id") or headers.get("x-session-id") or headers.get("session-id")
    tag = hashlib.sha256(sid.encode()).digest() if sid and len(sid) <= 256 else None
    return (key["user_id"], key["id"], key["group_id"], fv.public(req), req.protocol, tag)


def _remember(key, aid):
    sid = key.get("_session")
    if sid:
        if len(_sessions) >= 4096:
            _sessions.pop(next(iter(_sessions)))
        _sessions[sid] = (time.monotonic() + 1200, aid)


def _scope(req):
    tools = bool((req.tools and req.tool_choice!='none') or any(m.get('role')=='tool' or m.get('tool_calls') for m in req.messages))
    effort = req.extra.get("reasoning_effort") or req.extra.get("thinking", {}).get("type") or ""
    has_results = any(turn.get('role') == 'tool' for turn in req.messages)
    kinds = gateway_media.required(req.messages)
    scope = (req.protocol, bool(req.stream), req.model, tools, effort, has_results, "image" in kinds,
             req.extra.get('parallel_tool_calls'), req.extra.get('thinking',{}).get('type'))
    # Keep existing text and vision scopes. A video rejection must not disable text calls.
    return scope + (",".join(sorted(kinds)),) if kinds - {"image"} else scope


def _attempt(aid, native, app):
    if app not in chat.WB_APPS:
        return dict(account=aid,reason="调用",model=native.model)
    effort = native.extra.get("reasoning_effort") or "未指定"
    thinking = native.extra.get("thinking",{}).get("type") or "未指定"
    parallel = {None:"未指定",True:"开",False:"关"}[native.extra.get("parallel_tool_calls")]
    opts = chat._wb_chat_options({"tools":native.tools,"tool_choice":native.tool_choice})
    choice = opts.get("tool_choice")
    choice = choice if isinstance(choice,str) and choice in ("auto","required","none") else (
        "指定" if choice is not None else "未指定")
    # Keep only structural metadata, no content, tool names, arguments, or headers.
    if effort not in ("low","minimal","medium","high","xhigh","max","ultra","未指定"):
        effort = "其他"
    results = sum(m.get("role")=="tool" for m in native.messages)
    reason = (f"调用 · 推理 {effort} · thinking {thinking} · 上限 {native.max_tokens or '默认'}"
              f" · 工具 {len(opts.get('tools') or [])} · 回传 {results} · 选择 {choice}"
              f" · 并行 {parallel}")
    return dict(account=aid, reason=reason, model=native.model)


def _rejection_step(aid, exc, model: str | None = None):
    step = dict(account=aid, reason=getattr(exc,"code","transport_error"))
    if model:
        step["model"] = model
    if getattr(exc,"upstream_request_id",None):
        step["reason"] += f" · 上游请求号 {exc.upstream_request_id}"
    return step


def _note_rejection(aid, req, exc):
    # 11128 is a request-level channel verification / fingerprint block. It is
    # handled by same-account retries inside the WorkBuddy adapter; never punish
    # or temporarily disable a healthy account/route for it.
    del aid, req, exc


_IMAGE_PART_TYPES = frozenset(gateway_media.TYPES)


def _messages_for_estimate(messages: Any) -> Any:
    """Drop binary image/audio payloads from token estimates; keep text intact."""
    if not isinstance(messages, list):
        return messages
    out = []
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            out.append(message)
            continue
        projected = []
        for part in message["content"]:
            if isinstance(part, dict) and (
                part.get("type") in _IMAGE_PART_TYPES or "image_url" in part
            ):
                projected.append({"type": part.get("type") or "image"})
            else:
                projected.append(part)
        out.append({**message, "content": projected})
    return out


def _estimate_prompt_tokens(req) -> int:
    messages = _messages_for_estimate(req.messages)
    tokens = proto.estimate_tokens(json.dumps(messages, ensure_ascii=False))
    if req.tools:
        tokens += proto.estimate_tokens(json.dumps(req.tools, ensure_ascii=False))
    return tokens


def _normalize_finish(finish: Any) -> str:
    value = str(finish or "stop")
    return "length" if value in ("length", "max_tokens") else value


def _fill_missing_usage(usage, req, output):
    sources = getattr(usage, "sources", {})
    if sources.get("prompt_tokens", "estimated") != "reported" and not usage["prompt_tokens"]:
        usage["prompt_tokens"] = _estimate_prompt_tokens(req)
    if sources.get("completion_tokens", "estimated") != "reported" and not usage["completion_tokens"]:
        usage["completion_tokens"] = proto.estimate_tokens(output)


def _completion_limit(req, native=None):
    limits = []
    for source in (req, native):
        limit = getattr(source, "max_tokens", None)
        if type(limit) is int and limit > 0:
            limits.append(limit)
    return min(limits) if limits else None


def _normalize_settlement_usage(usage, req=None, native=None):
    for field in ("prompt_tokens", "completion_tokens", "cache_read_tokens", "cache_write_tokens"):
        usage[field] = usage_meter.count(usage.get(field))
    limit = _completion_limit(req, native)
    if limit is not None:
        usage["completion_tokens"] = min(usage["completion_tokens"], limit)
    usage["cache_read_tokens"] = min(usage["prompt_tokens"], usage["cache_read_tokens"])
    usage["cache_write_tokens"] = min(
        max(0, usage["prompt_tokens"] - usage["cache_read_tokens"]),
        usage["cache_write_tokens"],
    )
    return usage


def _delivered_calls(req, calls):
    # Only Chat Completions sends usable function deltas before the terminal frame.
    if req.protocol != "openai" or not calls:
        return {}
    try:
        _validate_result(req, list(calls.values()), "tool_calls")
    except router.GatewayError:
        return {}
    return calls


def _stream_has_output(req, chunks, calls):
    return any(t.strip() for t in chunks) or bool(_delivered_calls(req, calls))


def _note_usage_source(bill, usage):
    if isinstance(usage, openai_provider.UsageCounts):
        bill.setdefault("price_snapshot", {})["usage_source"] = dict(usage.sources)


def _market_kw(key):
    return dict(official_market=key.get("_official_market"), frozen=key.get("_tariff"),
                cost_config=key.get("_cost_config"))


def _failed_usage(req, key, aid, native, usage, credits):
    # Never estimate missing tokens on a failed call. Only account for reported usage.
    counts = _normalize_settlement_usage(_extract_usage(usage), req, native)
    result = dict(counts, cost_od=0.0)
    if any(result.values()) or credits:
        try:
            quote = pricing.calculate_request_billing(
                key["group_id"], aid, req.model, upstream_model=native.model,
                key_prefs=key.get("model_price_prefs"), price_at=key.get("_price_time"),
                upstream_credits=credits, **_market_kw(key), **counts)
            result["upstream_cost_od"] = quote["upstream_cost_od"]
        except Exception:
            key["_route"]["steps"].append(dict(account=aid, reason="上游成本待核算"))
    return result


def _validate_result(req, calls, finish):
    _check_tools(calls)
    if finish in ("content_filter", "error", "failed", "incomplete"):
        raise router.GatewayError("上游结果被截断或拦截，本次未扣费", status_code=422,code="incomplete_response")
    if req.tool_choice == "required" or isinstance(req.tool_choice,dict):
        if not calls:
            raise router.GatewayError("上游未返回必需的工具调用",status_code=502,code="missing_tool")
    if calls:
        names = {(t.get("function") or {}).get("name") for t in req.tools or [] if isinstance(t,dict)}
        if isinstance(req.tool_choice,dict):
            names = {req.tool_choice.get("function",{}).get("name")}
        if req.tool_choice=="none" or any(c["function"]["name"] not in names for c in calls):
            raise router.GatewayError("上游返回了未授权的工具名称",status_code=502,code="unexpected_tool")
        if req.extra.get("parallel_tool_calls") is False and len(calls)>1:
            raise router.GatewayError("上游未遵循串行工具约束",status_code=502,code="parallel_tools")


def _record_output(bill, req, text, calls, finish):
    snapshot = bill.get("price_snapshot")
    if snapshot is not None:
        snapshot["output"] = {
            "text_chars": len(text.strip()),
            "tool_calls": len(calls or []),
            "tools_offered": len(req.tools or []),
            "finish": str(finish)[:32],
        }


async def _with_keepalive(source, timeout, *, total_timeout=None, total_error=None, first_timeout=None):
    # Comments do not commit a model response. Only one upstream read is
    # pending at a time, and it is cancelled when the client disconnects.
    it = aiter(source)
    started_at = time.monotonic()
    absolute = started_at + total_timeout if total_timeout is not None else None
    first_deadline = started_at + max(0.0, float(first_timeout)) if first_timeout is not None else None
    awaiting_first = first_deadline is not None
    timeout_error = total_error or router.GatewayError(
        "上游总响应时间超限", status_code=504, code="upstream_timeout"
    )
    first_error = router.GatewayError(
        "上游首字响应超时", status_code=504, code="upstream_first_token_timeout"
    )
    try:
        while True:
            now = time.monotonic()
            if absolute is not None and now >= absolute:
                raise timeout_error
            if awaiting_first and first_deadline is not None and now >= first_deadline:
                raise first_error
            task = asyncio.ensure_future(anext(it))
            deadline = now + timeout
            if awaiting_first and first_deadline is not None:
                deadline = min(deadline, first_deadline)
            if absolute is not None:
                deadline = min(deadline, absolute)
            try:
                while not task.done():
                    now = time.monotonic()
                    remaining = deadline - now
                    if remaining <= 0:
                        if absolute is not None and now >= absolute:
                            raise timeout_error
                        if awaiting_first and first_deadline is not None and now >= first_deadline:
                            raise first_error
                        raise router.GatewayError('上游响应超时', status_code=504)
                    done, _ = await asyncio.wait({task}, timeout=min(10,remaining))
                    if not done and remaining > 10:
                        yield {'type':'keepalive'}
                try:
                    event = task.result()
                except StopAsyncIteration:
                    return
                if awaiting_first and not (isinstance(event, dict) and event.get('type') == 'keepalive'):
                    awaiting_first = False
                yield event
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task,return_exceptions=True)
    finally:
        if hasattr(it, "aclose"):
            try:
                await it.aclose()
            except Exception:
                pass


def _input_estimate(req):
    # Count text and tools, never mistake encoded image bytes for text tokens.
    messages = _messages_for_estimate(req.messages)
    return proto.estimate_tokens(json.dumps([messages, req.tools], ensure_ascii=False))


async def _prefetch_models(account_ids: list[int], *, timeout: float = 8.0, concurrency: int = 8) -> None:
    ids = list(dict.fromkeys(int(aid) for aid in account_ids))
    if not ids:
        return
    sem = asyncio.Semaphore(max(1, min(concurrency, len(ids))))
    async def load(aid: int) -> None:
        async with sem:
            try:
                await asyncio.to_thread(chat.fetch_models_for_account, aid)
            except Exception:
                pass
    try:
        await asyncio.wait_for(asyncio.gather(*(load(aid) for aid in ids)), timeout=timeout)
    except TimeoutError:
        pass


async def _candidates(
    req: proto.CanonicalRequest, key: dict[str, Any], *, settings: dict[str, Any] | None = None
) -> list[dict]:
    group = await asyncio.to_thread(
        gateway_db.get_group, key['group_id'], include_spend=False, settings=settings
    )
    if not group or not group['enabled']:
        raise router.GatewayError('账户分组不可用', status_code=503)
    if key.get("_variant") and not fv.available(group):
        raise router.GatewayError("分组未启用此模型", status_code=403, code="model_not_allowed")
    # Resolve opaque IDs from the native directory even for the first request
    # after a restart. Explicit routes never depend on a directory refresh.
    tools = req.tools or any(turn.get('tool_calls') or turn.get('role') == 'tool' for turn in req.messages)
    advanced = {*db.RELAY_APPS,'workbuddy','workbuddy_ai','codebuddy_ai'}
    if req.protocol in ('openai','openai_responses') or req.model.lower() == dot_bridge.MODEL:
        advanced.add('openai')
    allowed = advanced if tools or req.extra or req.tool_choice else None
    media = gateway_media.required(req.messages)
    if media:
        allowed = set(db.RELAY_APPS)
        if media == {"image"}:
            allowed.update(chat.WB_APPS)
    missing, official_ids = [], []
    from . import sharing
    enabled_members = await asyncio.to_thread(
        sharing.candidates, group["members"], key.get("user_id")
    )
    for m in enabled_members:
        if not m['enabled'] or m.get('_paused') or (allowed and m['app'] not in allowed):
            continue
        aid = m['account_id']
        if m["app"] == "openai":
            if (req.protocol in ("openai","openai_responses")
                    and req.model.lower() != dot_bridge.MODEL and db.official_keys_enabled()):
                official_ids.append(aid)
            continue
        if ((not m.get('model_routes') or m['app'] in db.NEWAPI_FAMILY_APPS) and chat.cached_model_ids(aid) is None) or (
                m['app'] in chat.WB_APPS and (req.extra or tools or req.max_tokens or ('image' in media))
                and not chat.wb_catalog_fresh(aid)):
            missing.append(aid)
    if official_ids:
        missing.extend(await asyncio.to_thread(
            lambda: [aid for aid in official_ids if not pricing.official_catalog_fresh(aid)]))
    await _prefetch_models(missing)
    expires, preferred = _sessions.get(key.get("_session"), (0, None))
    if preferred is not None and key.get("_session") and key["_session"][5] is None:
        strategy = str(key.get("group_strategy") or "").lower()
        if not strategy:
            strategy_settings = await asyncio.to_thread(db.load_settings)
            strategy = str((strategy_settings.get("gateway") or {}).get("default_strategy") or "smart").lower()
        if strategy == "weighted_rr":
            preferred = None
    key["_route"] = {"scope": _scope(req), "steps": req.adapt_steps if req.adapt_steps is not None else []}
    if key.get("_variant"):
        key["_route"]["variant"] = key["_variant"]
    try:
        def _select_with_estimate():
            return router.select_candidates(
                key['group_id'], caller=key.get('user_id'), trace=key["_route"]["steps"],
                affinity=preferred if expires > time.monotonic() else None, model=req.model,
                strategy=key['group_strategy'], key_prefs=key.get('model_price_prefs'),
                input_estimate=_input_estimate(req),
                output_limit=req.max_tokens or 0, smart_adapt=key.get("smart_adapt") is True,
                allowed_apps=allowed, scope=_scope(req),
                **({"required_media": media} if media else {}),
                options=req.extra, requested_effort=req.reasoning_effort,
                prefetched_group=group, prefetched_members=enabled_members,
                **({"require_catalog": True} if key.get("_variant") else {}),
                settings=settings,
            )
        return await asyncio.to_thread(_select_with_estimate)
    except router.GatewayError as exc:
        # Only a pre-dispatch capability mismatch may reduce tool media. Each
        # retry strictly decreases the set of types, before reservation or billing.
        if (exc.code == "unsupported_media" and key.get("smart_adapt") is True
                and proto.recover_tool_media(req)):
            return await _candidates(req, key, settings=settings)
        key["_route"]["steps"].append(dict(account="—",reason=exc.code))
        key["_log_id"] = await asyncio.to_thread(
            gateway_db.record_usage,
            request_id=key.get("_trace_id"), captured=key.get("_history"), key_id=key["id"],user_id=key["user_id"],group_id=key["group_id"],account_id=None,
            model=fv.public(req),protocol=req.protocol,endpoint=req.endpoint,is_stream=req.stream,
            reasoning_effort=req.reasoning_effort,client_ip=key.get("_ip",""),
            prompt_tokens=0,completion_tokens=0,status_code=exc.status_code,error=exc.message,
            price_snapshot={"route":key["_route"]})
        raise



def _prepare_official_budget(req, native, key, attempt, credential):
    mode = "chatgpt_oauth" if isinstance(credential, dict) and credential.get("auth_mode") == "chatgpt_oauth" else "api_key"
    if key.get("_official_invalid_limit"):
        raise router.GatewayError("输出 Token 上限应为正整数", status_code=400, code="invalid_output_limit")
    unsupported = key.get("_official_unsupported_oauth") if mode == "chatgpt_oauth" else key.get("_official_unsupported")
    if unsupported is None:
        unsupported = key.get("_official_unsupported")
    if unsupported:
        raise router.GatewayError("OpenAI 官方接入不支持此请求中的状态、工具或输出选项",
                                  status_code=400, code="unsupported_request")
    omitted = key.get("_official_defaults", {}).get(mode, ())
    if omitted:
        fields = {k: None for k in ("temperature", "top_p", "seed") if k in omitted}
        wire = {k:v for k, v in (native.native_input or {}).items() if k not in omitted}
        native = replace(native, native_input=wire, **fields)
        attempt["reason"] += " · 使用上游默认值 " + "、".join(omitted)
        attempt["adapted_fields"] = omitted
    if not key.get("_official_market"):
        raise router.GatewayError("官方模型未配置有效的原生费率，本次未发起请求",
                                  status_code=503, code="pricing_unavailable")
    try:
        native = replace(native, max_tokens=openai_provider.output_limit(native.max_tokens))
        prompt, output = openai_provider.generation_budget(native, auth_mode=mode)
    except openai_provider.OpenAIError as exc:
        raise router.GatewayError(str(exc), status_code=exc.status_code, code=exc.code) from None
    budget = {"requested_output_tokens": req.max_tokens, "effective_output_tokens": output,
              "reserved_input_tokens": prompt, "basis": "wire_utf8_plus_framing"}
    attempt["official_budget"] = budget
    return native, budget


def _stream_reserver(req, key, aid, request_id, upstream_model):
    """Reuse only this attempt's input size. Recheck every reservation and available budget."""
    prompt = None

    def reserve(*args):
        nonlocal prompt
        if prompt is None:
            prompt = _estimate_prompt_tokens(req)
        return _reserve(req, key, aid, request_id, *args, upstream_model=upstream_model,
                        prompt_estimate=prompt)

    return reserve


def _reserve(req: proto.CanonicalRequest, key: dict[str, Any], aid: int, request_id: str, output: int = 0,
             *, upstream_model: str | None = None, official_budget: dict | None = None,
             prompt_estimate: int | None = None) -> int:
    if official_budget is not None:
        # Reserve the whole upstream completion budget, including invisible reasoning, before POST.
        output = official_budget["effective_output_tokens"]
        prompt = official_budget["reserved_input_tokens"]
    else:
        # Legacy bridges reserve the next visible-output block as before.
        if not output:
            limit = req.max_tokens
            if limit is not None and (type(limit) is not int or limit <= 0):
                raise gateway_db.SettlementError(400, "输出 Token 上限应为正整数")
            output = min(limit or 512, 512)
        elif req.max_tokens:
            output = min(output, req.max_tokens)
        prompt = _estimate_prompt_tokens(req) if prompt_estimate is None else prompt_estimate
    key.setdefault('_price_time', time.time())
    official_market = key.get("_official_market")
    market_key = None
    if isinstance(official_market, dict):
        market_key = (
            official_market.get("model_id"),
            official_market.get("source"),
            *(official_market.get(field) for field in pricing.RATE_FIELDS),
        )
    tariff_key = (key["group_id"], req.model, market_key)
    need_tariff = "_tariff" not in key or key.get("_tariff_key") != tariff_key
    need_cost = key.get("_cost_account") != aid
    if need_tariff or need_cost:
        from . import platform_db
        with db.db() as conn:
            if need_tariff:
                key["_tariff"] = pricing.request_tariff(
                    key["group_id"], req.model, key["_price_time"],
                    official_market, conn=conn,
                )
                key["_tariff_key"] = tariff_key
            if need_cost:
                key["_cost_config"] = platform_db.get_account_billing(aid, conn=conn)
                key["_cost_account"] = aid
    quote = pricing.calculate_request_billing(key["group_id"], aid, req.model, key_prefs=key.get("model_price_prefs"),
                                              price_at=key["_price_time"], prompt_tokens=prompt, completion_tokens=output, upstream_model=upstream_model, **_market_kw(key))
    amount = quote["sale_cost_od"]
    if official_budget is not None:
        # A manually configured cache tariff can exceed the normal input tariff.
        rates = quote.get("sale_rates", {})
        for cache_rate, field in (("cache_read_per_m", "cache_read_tokens"),
                                  ("cache_write_per_m", "cache_write_tokens")):
            if rates.get(cache_rate, 0) > rates.get("input_per_m", 0):
                amount = max(amount, float(pricing._calc_tokens_od(
                    rates, prompt_tokens=prompt, completion_tokens=output, **{field: prompt})))
    gateway_db.reserve_charge(request_id, key, amount, aid, est_tokens=prompt + output)
    if official_budget is not None:
        official_budget["reserved_od"] = amount
    return output


def _official_usage_state(usage):
    sources = getattr(usage, "sources", {})
    fields = ("prompt_tokens", "completion_tokens", "cache_read_tokens")
    return {field: sources.get(field, "not_reported") for field in fields}


def _validate_official_usage(usage, budget):
    sources = _official_usage_state(usage)
    if any(sources[k] != "reported" for k in ("prompt_tokens", "completion_tokens")):
        raise router.GatewayError("OpenAI 未提供完整用量，本次未向用户结算，上游成本待核对",
                                  status_code=502, code="official_usage_unavailable")
    if usage["prompt_tokens"] > budget["reserved_input_tokens"] or usage["completion_tokens"] > budget["effective_output_tokens"]:
        raise router.GatewayError("OpenAI 实报用量超出预留，本次未向用户结算，上游成本待核对",
                                  status_code=502, code="official_budget_mismatch")


def _remember_official_failure(key, usage):
    sources = _official_usage_state(usage)
    key["_official_usage_snapshot"] = {
        "usage_source": sources,
        "official_usage_state": ("measured" if sources["prompt_tokens"] == sources["completion_tokens"] == "reported"
                                 else "unknown"),
    }


def _failure_price_snapshot(key):
    return {"route": key.get("_route"), **(key.get("_official_usage_snapshot") or {})}


def _official_route_changed(member: dict[str, Any], secret: dict[str, Any] | None,
                            key: dict[str, Any]) -> bool:
    if (member.get("app") or (secret or {}).get("app")) != db.OPENAI_APP:
        return False
    revision = member.get("_official_revision")
    if revision and secret and secret.get("_official_revision") == revision and db.official_keys_enabled():
        return False
    key["_route"]["steps"].append(dict(account=member["account_id"], reason="官方凭据已变更或不可用"))
    return True


def _official_route_unavailable() -> router.GatewayError:
    return router.GatewayError("OpenAI 凭据已变更或不可用，请重试以重新读取模型目录",
                               status_code=503, code="catalog_unavailable")


async def _execute_nonstream(
    req: proto.CanonicalRequest,
    key_info: dict[str, Any],
    client_ip: str,
    *,
    settings: dict[str, Any] | None = None,
) -> JSONResponse:
    if settings is None and isinstance(key_info, dict):
        settings = key_info.pop("_settings_snapshot", None)
    if settings is None:
        settings = await asyncio.to_thread(db.load_settings)
    gw = settings.get("gateway") or {}
    timeout_sec = float(gw.get("request_timeout_sec") or 120.0)
    max_accounts = max(1, min(10, int(gw.get("max_failover_attempts") or 3)))
    max_total_attempts = min(30, max(10, max_accounts * 5))
    overall_deadline = time.monotonic() + max(1.0, timeout_sec)
    attempted_accounts: set[int] = set()
    attempts = 0
    cb_thresh = int(gw.get("circuit_breaker_threshold") or 3)
    cb_cool = int(gw.get("circuit_breaker_cooldown_sec") or 60)

    candidates = await _candidates(req, key_info, settings=settings)
    last_err: Exception | None = None
    req_id = key_info.get("_trace_id") or proto.new_req_id()
    last_route = {"account_id": None, "latency_ms":0, "prompt_tokens":0, "completion_tokens":0}
    blocked_accounts: set[int] = set()
    blocked_apps: set[str] = set()

    for index, member in enumerate(candidates):
        aid = member["account_id"]
        if aid in blocked_accounts:
            key_info.setdefault("_route", {"steps": []})["steps"].append(
                dict(account=aid, reason="该账户已拒绝该类请求，切换其他账户"))
            continue
        secret = await asyncio.to_thread(db.get_account_secret, aid)
        if not secret:
            continue
        native = _upstream_request(req, member)
        dot_route = member.get("_dot_model") is True
        if not dot_route and _official_route_changed(member, secret, key_info):
            last_err = last_err or _official_route_unavailable()
            continue
        if secret["app"] in blocked_apps:
            key_info.setdefault("_route", {"steps": []})["steps"].append(
                dict(account=aid, app=secret["app"], reason="同一应用已拒绝该类请求，切换其他应用"))
            continue
        if aid not in attempted_accounts:
            if len(attempted_accounts) >= max_accounts:
                break
            attempted_accounts.add(aid)
        if attempts >= max_total_attempts:
            break
        t0 = time.monotonic()
        remaining = overall_deadline - t0
        if remaining <= 0:
            last_err = last_err or router.GatewayError(
                "上游总响应时间超限", status_code=504, code="upstream_timeout"
            )
            break
        attempts += 1
        has_other_accounts = _has_other_account_candidate(
            candidates, index, aid,
            blocked_accounts=blocked_accounts, blocked_apps=blocked_apps,
            attempted_accounts=attempted_accounts, max_accounts=max_accounts,
        )
        attempt_timeout = _attempt_budget(
            remaining, timeout_sec, has_other_accounts=has_other_accounts
        )
        attempt_deadline = t0 + attempt_timeout
        pending = False
        official = secret["app"] == db.OPENAI_APP and not dot_route
        official_budget = None
        key_info["_official_usage_snapshot"] = None
        key_info["_official_market"] = member.get("_official_market")
        budget_req = replace(req, max_tokens=native.max_tokens)
        attempt = _attempt_step(aid, native, secret["app"], member)
        key_info.setdefault("_route", {"steps":[]})["steps"].append(attempt)
        if last_route.get("upstream_cost_od"):
            await asyncio.to_thread(
                gateway_db.record_usage,
                **last_route, captured=key_info.get("_history"), key_id=key_info["id"], user_id=key_info["user_id"], group_id=key_info["group_id"],
                protocol=req.protocol, endpoint=req.endpoint, model=fv.public(req), is_stream=req.stream,
                status_code=getattr(last_err, "status_code", 502),
                error="上游失败，切换模型变体" if last_route.get("account_id") == aid else "上游失败，切换账户")
        native_mult = _member_multiplier(member, aid, native.model)
        last_route = dict(account_id=aid, native_model=native.model, native_app=secret["app"], native_multiplier=native_mult)
        tracking = False
        credits = None
        reasoning = ''
        usage = {}
        try:
            if official:
                if secret["credential"].get("auth_mode") == "chatgpt_oauth":
                    try:
                        secret = await asyncio.to_thread(chat.ensure_official_credential, aid)
                    except chat.ChatError as exc:
                        raise router.GatewayError(
                            str(exc), status_code=exc.details.get("status_code", 502),
                            code=exc.details.get("code", "upstream_error"),
                        ) from None
                native, official_budget = _prepare_official_budget(req, native, key_info, attempt, secret["credential"])
                await asyncio.to_thread(
                    _reserve, replace(budget_req, max_tokens=native.max_tokens), key_info, aid, req_id,
                    upstream_model=native.model, official_budget=official_budget,
                )
            else:
                await asyncio.to_thread(
                    _reserve, budget_req, key_info, aid, req_id, upstream_model=native.model
                )
            pending = True
            activity.change(aid, key_info, 1)
            tracking = True
            if official:
                proxy = _account_proxy(secret, settings)
                try:
                    for attempt in range(2):
                        try:
                            if proxy:
                                result = await openai_provider.complete(
                                    native, secret["credential"], attempt_timeout, proxy=proxy
                                )
                            else:
                                result = await openai_provider.complete(
                                    native, secret["credential"], attempt_timeout
                                )
                            break
                        except openai_provider.OpenAIError as exc:
                            if attempt == 0 and exc.status_code == 401:
                                await _recover_official_async(secret, exc.upstream_code, proxy)
                                proxy = _account_proxy(secret, settings)
                                continue
                            raise
                    text, tool_calls, finish, usage, reasoning = result
                except openai_provider.OpenAIError as exc:
                    raise router.GatewayError(str(exc), status_code=exc.status_code, code=exc.code) from None
            elif dot_route:
                try:
                    text, tool_calls, finish, usage, reasoning = await dot_bridge.complete(
                        aid, native, attempt_timeout
                    )
                except dot_bridge.DotError as exc:
                    raise router.GatewayError(str(exc), status_code=exc.status_code, code=exc.code) from None
            elif secret["app"] in db.RELAY_APPS and secret["app"] != "sub2api":
                text, tool_calls, finish, usage, reasoning = await _call_relay_nonstream(
                    secret, native, settings, attempt_timeout, deadline=attempt_deadline
                )
            else:
                chunks: list[str] = []
                reasoning_parts: list[str] = []
                calls = {}
                usage = {"prompt_tokens": 0, "completion_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
                finish = 'stop'
                # Non-streaming consumes the full result under one attempt budget;
                # there is no separate streaming first-token deadline here.
                async for ev in _with_keepalive(
                    _stream_ide_bridge(aid, native), attempt_timeout,
                    total_timeout=max(0.5, overall_deadline - time.monotonic()),
                ):
                    if ev['type']=='finish':
                        finish=ev['reason']
                    if ev["type"] == "delta":
                        chunks.append(ev["text"])
                    elif ev['type'] == 'tool_calls':
                        proto.merge_tool_deltas(calls, ev['calls'])
                    elif ev['type'] == 'reasoning':
                        reasoning_parts.append(ev['text'])
                    elif ev["type"] == "usage":
                        usage = ev["usage"]
                        if ev.get('receipt'):
                            secret['_receipt'] = ev['receipt']
                        if ev.get('credits') is not None:
                            credits = ev['credits']
                text, tool_calls = ''.join(chunks), list(calls.values())
                reasoning = ''.join(reasoning_parts)
                if tool_calls and finish=='stop':
                    finish = 'tool_calls'

            finish = _normalize_finish(finish)
            if official_budget is not None:
                _validate_official_usage(usage, official_budget)
            limited = finish == "length"
            if limited and tool_calls:
                # A partial argument string must never be represented as a completed tool call.
                raise router.GatewayError("上游工具参数因输出限制而不完整",status_code=422,code="incomplete_response")
            _validate_result(req,tool_calls,finish)
            if not limited and not text.strip() and not tool_calls:
                raise router.GatewayError('上游未返回正文或工具调用，本次未扣费', status_code=502, code='upstream_empty')

            latency_ms = int((time.monotonic() - t0) * 1000)
            if not official:
                _fill_missing_usage(usage, req, reasoning + text + (json.dumps(tool_calls) if tool_calls else ''))
            _normalize_settlement_usage(usage, req, native)

            bill = await asyncio.to_thread(
                pricing.calculate_request_billing,
                key_info["group_id"], aid, req.model,
                key_prefs=key_info.get("model_price_prefs"), upstream_credits=credits, price_at=key_info.get("_price_time"), upstream_model=native.model, **_market_kw(key_info), **usage,
            )
            _note_usage_source(bill, usage)
            if dot_route:
                bill.setdefault("price_snapshot", {})["usage_source"] = {
                    "prompt_tokens": "estimated", "completion_tokens": "estimated",
                    "cache_read_tokens": "not_reported",
                }
            reconciliation.attach(bill,secret)
            _record_output(bill, req, text, tool_calls, finish)
            bill.setdefault("price_snapshot", {})["route"] = key_info.get("_route")
            cost_od = bill["sale_cost_od"]
            key_info["_log_id"] = await asyncio.to_thread(
                gateway_db.record_usage,
                endpoint=req.endpoint, is_stream=req.stream, reasoning_effort=req.reasoning_effort,
                native_model=native.model, native_app=secret["app"], native_multiplier=native_mult, request_id=req_id,
                captured=key_info.get("_history"), key_id=key_info["id"],
                user_id=key_info["user_id"],
                group_id=key_info["group_id"],
                account_id=aid,
                protocol=req.protocol,
                model=fv.public(req),
                cost_od=cost_od,
                upstream_cost_od=bill["upstream_cost_od"],
                profit_od=bill["profit_od"],
                pricing_source=bill["pricing_source"], price_snapshot=bill.get("price_snapshot"),
                billing_mode=bill["billing_mode"],
                latency_ms=latency_ms,
                ttft_ms=latency_ms,
                status_code=200,
                client_ip=client_ip,
                **usage,
            )
            pending = False
            await asyncio.to_thread(
                router.health_tracker.outcome, aid, _scope(req),
                ok=True, latency=latency_ms, first=latency_ms, native=native.model,
            )
            _remember(key_info, aid)
            if req.protocol == "claude":
                body = proto.format_claude_message(req_id, fv.public(req), text, usage, tool_calls=tool_calls,
                                                   finish_reason=finish, reasoning_content=reasoning)
            elif req.protocol == "gemini":
                body = proto.format_gemini_response(fv.public(req), text, usage, finish_reason=finish,
                                                    tool_calls=tool_calls, reasoning_content=reasoning)
            elif req.protocol == "openai_responses":
                body = proto.format_openai_responses(req_id, fv.public(req), text, usage, tool_calls=tool_calls,
                                                      finish_reason=finish, reasoning_content=reasoning)
            elif req.protocol == "openai_responses_compact":
                body = proto.format_openai_responses_compact(req_id, fv.public(req), text, usage)
            elif req.protocol == "plain":
                body = proto.format_plain_response(req_id, fv.public(req), text, usage, cost_od, reasoning_content=reasoning)
            else:
                body = proto.format_openai_chat(req_id, fv.public(req), text, usage, tool_calls=tool_calls, finish_reason=finish,
                                                reasoning_content=reasoning if req.protocol == 'openai' else '')
            if req.protocol == "openai_responses" and not limited:
                response_history.remember(key_info, req_id, text, tool_calls)
            key_info["_reply"] = text
            return JSONResponse(body, headers={"X-ODAI-Cost-OD": f"{cost_od:.8f}", "X-ODAI-Protocol": req.protocol})
        except gateway_db.SettlementError as exc:
            if exc.status_code==503 and not pending:
                last_err=router.GatewayError(str(exc),status_code=503,code="sharing_limit")
                last_route.update(prompt_tokens=0, completion_tokens=0)
                blocked_accounts.add(aid)
                key_info["_route"]["steps"].append(_rejection_step(aid,last_err,model=native.model))
                continue
            if not pending:
                last_err = router.GatewayError(str(exc), status_code=exc.status_code,
                                               code="official_reservation_rejected" if official_budget is not None else "reservation_rejected")
                last_route.update(prompt_tokens=0, completion_tokens=0)
                key_info["_route"]["steps"].append(_rejection_step(aid, last_err, model=native.model))
                break
            return _public_response(req.protocol, exc.status_code)
        except (router.GatewayError, httpx.HTTPError) as exc:
            last_err = exc
            last_route["latency_ms"]=int((time.monotonic()-t0)*1000)
            _note_rejection(aid, req, exc)
            if await asyncio.to_thread(db.note_chat_auth_error, aid, exc):
                blocked_accounts.add(aid)
            held = await asyncio.to_thread(db.cool_on_error, aid, native.model, exc)
            last_route.update(_failed_usage(req,key_info,aid,native,usage,credits))
            if official and pending:
                _remember_official_failure(key_info, usage)
            key_info["_route"]["steps"].append(_rejection_step(aid,exc,model=native.model))
            code = getattr(exc, "code", "")
            if code in ("official_usage_unavailable", "official_budget_mismatch"):
                break
            if code in _REQUEST_FATAL_CODES:
                break
            if _terminal(exc) and not held:
                if _app_wide_terminal(exc):
                    blocked_apps.add(secret["app"])
                else:
                    blocked_accounts.add(aid)
                if code == "policy_denied":
                    await asyncio.to_thread(router.health_tracker.deny_channel, aid, _scope(req), native.model)
                elif _penalize_health(exc):
                    await asyncio.to_thread(
                        router.health_tracker.outcome,
                        aid, _scope(req), ok=False, threshold=cb_thresh, cooldown=cb_cool,
                        native=native.model,
                    )
                continue
            if not held and not _terminal(exc) and _penalize_health(exc):
                await asyncio.to_thread(
                    router.health_tracker.outcome, aid, _scope(req),
                    ok=False, threshold=cb_thresh, cooldown=cb_cool, native=native.model,
                )
        finally:
            if tracking:
                activity.change(aid, key_info, -1)
            if pending:
                await asyncio.to_thread(gateway_db.release_charge, req_id)

    msg = last_err.message if isinstance(last_err, router.GatewayError) else f"所有上游节点请求失败（{type(last_err).__name__ if last_err else 'Unknown'}）"
    status = last_err.status_code if isinstance(last_err, router.GatewayError) else 502
    key_info["_log_id"] = await asyncio.to_thread(
        gateway_db.record_usage, request_id=req_id,
        endpoint=req.endpoint, is_stream=req.stream, reasoning_effort=req.reasoning_effort,
        captured=key_info.get("_history"), key_id=key_info["id"],
        user_id=key_info["user_id"],
        group_id=key_info["group_id"],
        **last_route, price_snapshot=_failure_price_snapshot(key_info),
        protocol=req.protocol,
        model=fv.public(req),
        status_code=status,
        error=msg,
        client_ip=client_ip,
    )
    code = last_err.code if isinstance(last_err, router.GatewayError) else "upstream_error"
    headers = _retry_headers(last_err) if last_err is not None else {}
    return _public_response(req.protocol, status, code, headers=headers)


def _settle_stream(
    key_info: dict[str, Any],
    aid: int,
    req: proto.CanonicalRequest,
    native: proto.CanonicalRequest,
    secret: dict[str, Any],
    native_mult: Any,
    usage: dict[str, Any],
    credits: Any,
    output_text: str,
    calls: list[dict[str, Any]] | None,
    finish: str,
    *,
    request_id: str,
    latency_ms: int,
    ttft_ms: int,
    status_code: int = 200,
    error: str = "",
    dot_route: bool = False,
    estimate_output: str | None = None,
    allow_partial: bool = True,
) -> dict[str, Any]:
    usage = dict(usage or {})
    _normalize_settlement_usage(usage)
    calls = list(calls or [])
    output_text = output_text or ""
    fill_output = estimate_output
    if fill_output is None:
        fill_output = output_text + (json.dumps(calls, ensure_ascii=False) if calls else "")
    _fill_missing_usage(usage, req, fill_output)
    _normalize_settlement_usage(usage, req, native)
    bill = pricing.calculate_request_billing(
        key_info["group_id"], aid, req.model,
        key_prefs=key_info.get("model_price_prefs"), upstream_credits=credits,
        price_at=key_info.get("_price_time"), upstream_model=native.model,
        **_market_kw(key_info), **usage,
    )
    _note_usage_source(bill, usage)
    if dot_route:
        bill.setdefault("price_snapshot", {})["usage_source"] = {
            "prompt_tokens": "estimated", "completion_tokens": "estimated",
            "cache_read_tokens": "not_reported",
        }
    reconciliation.attach(bill, secret)
    _record_output(bill, req, output_text, calls, finish)
    bill.setdefault("price_snapshot", {})["route"] = key_info.get("_route")
    if status_code != 200:
        snapshot = dict(bill.get("price_snapshot") or {})
        snapshot["stream_failure"] = {"status_code": status_code, "error": str(error)[:200]}
        bill["price_snapshot"] = snapshot
    receipt = {}
    key_info["_log_id"] = gateway_db.record_usage(
        receipt=receipt, endpoint=req.endpoint, is_stream=True, reasoning_effort=req.reasoning_effort,
        native_model=native.model, native_app=secret["app"], native_multiplier=native_mult,
        request_id=request_id, captured=key_info.get("_history"), key_id=key_info["id"],
        user_id=key_info["user_id"], group_id=key_info["group_id"], account_id=aid,
        protocol=req.protocol, model=fv.public(req), cost_od=bill["sale_cost_od"],
        upstream_cost_od=bill["upstream_cost_od"], profit_od=bill["profit_od"],
        pricing_source=bill["pricing_source"], price_snapshot=bill.get("price_snapshot"),
        billing_mode=bill["billing_mode"], latency_ms=latency_ms, ttft_ms=ttft_ms,
        status_code=status_code, error=error, client_ip=key_info.get("_ip", ""),
        allow_partial=allow_partial, **usage,
    )
    if receipt:
        bill["sale_cost_od"] = receipt.pop("cost_od")
        bill["settled_usage"] = receipt
    return bill


async def _execute_stream(
    req: proto.CanonicalRequest,
    key_info: dict[str, Any],
    client_ip: str,
    *,
    settings: dict[str, Any] | None = None,
) -> StreamingResponse | JSONResponse:
    if settings is None and isinstance(key_info, dict):
        settings = key_info.pop("_settings_snapshot", None)
    if settings is None:
        settings = await asyncio.to_thread(db.load_settings)
    gw = settings.get("gateway") or {}
    timeout_sec = float(gw.get("request_timeout_sec") or 120.0)
    cb_thresh = int(gw.get("circuit_breaker_threshold") or 3)
    cb_cool = int(gw.get("circuit_breaker_cooldown_sec") or 60)
    candidates = await _candidates(req, key_info, settings=settings)
    req_id = key_info.get("_trace_id") or proto.new_req_id()

    def _sse_err(err_msg: str, status_code: int, code: str = "gateway_error") -> str:
        status_code, code, err_msg = public_error(status_code, code)
        if req.protocol == "openai_responses":
            return proto.response_failure(req_id, fv.public(req), err_msg, code=code)
        payload = proto.format_protocol_error(req.protocol, err_msg, status_code=status_code,
                                              code=code)
        return proto.sse_event("error", payload) if req.protocol == "claude" else proto.sse_data(payload)

    early_error = None

    async def _gen() -> AsyncIterator[str]:
        nonlocal early_error
        last_err: Exception | None = None
        last_route = {"account_id": None, "latency_ms":0, "prompt_tokens":0, "completion_tokens":0}
        blocked_accounts: set[int] = set()
        blocked_apps: set[str] = set()
        max_accounts = max(1, min(10, int(gw.get("max_failover_attempts") or 3)))
        max_total_attempts = min(30, max(10, max_accounts * 5))
        overall_deadline = time.monotonic() + max(1.0, timeout_sec)
        attempted_accounts: set[int] = set()
        attempts = 0

        async def _partial_stream_settle(
            *, aid: int, req_in: proto.CanonicalRequest, native_in: proto.CanonicalRequest,
            secret_in: dict[str, Any], native_mult_in: Any, req_id: str,
            usage_in: dict[str, Any], credits_in: Any, chunks_in: list[str],
            calls_in: dict[int, dict[str, Any]], reasoning_in: list[str], finish_in: str,
            started_at: float, ttft: int, status_code: int, error: str, dot_route_in: bool,
        ) -> bool:
            output = "".join(chunks_in)
            delivered = _delivered_calls(req_in, calls_in)
            if not output.strip() and not delivered:
                return False
            if calls_in and not delivered:
                # Do not bill hidden tool deltas as output even if usage arrived.
                usage_in = dict(usage_in)
                cap = proto.estimate_tokens(output)
                usage_in["completion_tokens"] = min(usage_in.get("completion_tokens") or cap, cap)
                reasoning_in = []
            calls_in = delivered
            estimate = (
                "".join(reasoning_in) + output
                + (json.dumps(list(calls_in.values()), ensure_ascii=False) if calls_in else "")
            )
            try:
                await asyncio.to_thread(
                    _settle_stream, key_info, aid, req_in, native_in, secret_in, native_mult_in,
                    dict(usage_in), credits_in, output, list(calls_in.values()), finish_in,
                    request_id=req_id,
                    latency_ms=int((time.monotonic() - started_at) * 1000),
                    ttft_ms=ttft, status_code=status_code, error=error,
                    dot_route=dot_route_in, estimate_output=estimate, allow_partial=True,
                )
                return True
            except Exception:
                return False

        for index, member in enumerate(candidates):
            aid = member["account_id"]
            if aid in blocked_accounts:
                key_info.setdefault("_route", {"steps": []})["steps"].append(
                    dict(account=aid, reason="该账户已拒绝该类请求，切换其他账户"))
                continue
            secret = await asyncio.to_thread(db.get_account_secret, aid)
            if not secret:
                continue
            native = _upstream_request(req, member)
            dot_route = member.get("_dot_model") is True
            if not dot_route and _official_route_changed(member, secret, key_info):
                last_err = last_err or _official_route_unavailable()
                continue
            if secret["app"] in blocked_apps:
                key_info.setdefault("_route", {"steps": []})["steps"].append(
                    dict(account=aid, app=secret["app"], reason="同一应用已拒绝该类请求，切换其他应用"))
                continue
            if aid not in attempted_accounts:
                if len(attempted_accounts) >= max_accounts:
                    break
                attempted_accounts.add(aid)
            if attempts >= max_total_attempts:
                break
            t0 = time.monotonic()
            remaining = overall_deadline - t0
            if remaining <= 0:
                last_err = last_err or router.GatewayError(
                    "上游总响应时间超限", status_code=504, code="upstream_timeout"
                )
                break
            attempts += 1
            has_other_accounts = _has_other_account_candidate(
                candidates, index, aid,
                blocked_accounts=blocked_accounts, blocked_apps=blocked_apps,
                attempted_accounts=attempted_accounts, max_accounts=max_accounts,
            )
            attempt_timeout = _attempt_budget(
                remaining, timeout_sec, has_other_accounts=has_other_accounts
            )
            attempt_deadline = t0 + attempt_timeout
            ttft_ms = 0
            started = False
            pending = False
            chars = 0
            calls = {}
            official = secret["app"] == db.OPENAI_APP and not dot_route
            official_budget = None
            key_info["_official_usage_snapshot"] = None
            key_info["_official_market"] = member.get("_official_market")
            budget_req = replace(req, max_tokens=native.max_tokens)
            if (secret["app"] in db.RELAY_APPS and not req.tool_history and not gateway_media.required(native.messages)
                    and await asyncio.to_thread(native_stream.verified, aid, native)):
                native = replace(native,use_native=True)
                key_info["_route"]["steps"].append(dict(account=aid,reason="原生 "+native_stream.PATHS[req.protocol]))
            attempt = _attempt_step(aid,native,secret["app"],member)
            key_info.setdefault("_route", {"steps":[]})["steps"].append(attempt)
            if last_route.get("upstream_cost_od"):
                await asyncio.to_thread(
                    gateway_db.record_usage,
                    **last_route, captured=key_info.get("_history"), key_id=key_info["id"], user_id=key_info["user_id"], group_id=key_info["group_id"],
                    protocol=req.protocol, endpoint=req.endpoint, model=fv.public(req), is_stream=req.stream,
                    status_code=getattr(last_err, "status_code", 502),
                    error="上游失败，切换模型变体" if last_route.get("account_id") == aid else "上游失败，切换账户")
            native_mult = _member_multiplier(member, aid, native.model)
            last_route = dict(account_id=aid, native_model=native.model, native_app=secret["app"], native_multiplier=native_mult)
            tracking = False
            credits = None
            chunks: list[str] = []
            reasoning_parts: list[str] = []
            usage = {"prompt_tokens": 0, "completion_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
            finish = 'stop'
            try:
                if official:
                    if secret["credential"].get("auth_mode") == "chatgpt_oauth":
                        try:
                            secret = await asyncio.to_thread(chat.ensure_official_credential, aid)
                        except chat.ChatError as exc:
                            raise router.GatewayError(
                                str(exc), status_code=exc.details.get("status_code", 502),
                                code=exc.details.get("code", "upstream_error"),
                            ) from None
                    native, official_budget = _prepare_official_budget(req, native, key_info, attempt, secret["credential"])
                    reserved_tokens = await asyncio.to_thread(
                        _reserve, replace(budget_req, max_tokens=native.max_tokens), key_info, aid, req_id,
                        upstream_model=native.model, official_budget=official_budget,
                    )
                else:
                    reserve_block = _stream_reserver(budget_req, key_info, aid, req_id, native.model)
                    reserved_tokens = await asyncio.to_thread(reserve_block)
                pending = True
                activity.change(aid, key_info, 1)
                tracking = True
                stream_total_timeout = max(0.5, overall_deadline - time.monotonic())
                stream_iter = (
                    # dot_bridge.stream's timeout is a total task deadline, not a
                    # per-read idle timeout; keep the overall budget there so a
                    # started long stream is not cut at the attempt cap. The
                    # first-token deadline below still bounds pre-output wait.
                    _stream_dot(aid, native, stream_total_timeout) if dot_route else
                    _stream_official(native, secret, attempt_timeout) if secret["app"] == "openai" else
                    _stream_relay(secret, native, settings, attempt_timeout, deadline=attempt_deadline)
                    if secret["app"] in db.RELAY_APPS and (secret["app"] != "sub2api" or native.use_native)
                    else _stream_ide_bridge(aid, native)
                )
                official_timeout_error = (
                    router.GatewayError("OpenAI 总响应时间超限，上游用量待核对",
                                        status_code=504, code="official_usage_unavailable")
                    if official else None
                )
                stream_events = _with_keepalive(
                    stream_iter, timeout_sec,
                    total_timeout=stream_total_timeout,
                    total_error=official_timeout_error,
                    first_timeout=_first_token_budget(attempt_timeout, timeout_sec),
                )
                async for ev in stream_events:
                    if ev['type']=='keepalive':
                        yield ': keep-alive\n\n'
                        continue
                    if ev['type']=='finish':
                        finish=ev['reason']
                        continue
                    if ev["type"] == "usage":
                        usage = ev["usage"]
                        if ev.get('receipt'):
                            secret['_receipt'] = ev['receipt']
                        if ev.get('credits') is not None:
                            credits = ev['credits']
                        continue
                    if ev['type'] == 'reasoning':
                        piece = str(ev.get('text') or '')
                        new_chars = chars + len(piece)
                        new_reserved = reserved_tokens
                        if (not official and new_chars > reserved_tokens * 3
                                and (not native.max_tokens or reserved_tokens < native.max_tokens)):
                            try:
                                new_reserved = await asyncio.to_thread(reserve_block, new_chars // 3 + 256)
                            except gateway_db.SettlementError as exc:
                                if not started or not _stream_has_output(req, chunks, calls):
                                    raise
                                if await _partial_stream_settle(
                                    aid=aid, req_in=req, native_in=native, secret_in=secret,
                                    native_mult_in=native_mult, req_id=req_id, usage_in=usage,
                                    credits_in=credits, chunks_in=chunks, calls_in=calls,
                                    reasoning_in=reasoning_parts, finish_in=_normalize_finish(finish),
                                    started_at=t0, ttft=ttft_ms, status_code=exc.status_code,
                                    error=str(exc), dot_route_in=dot_route,
                                ):
                                    pending = False
                                yield _sse_err(str(exc), exc.status_code)
                                return
                        reserved_tokens = new_reserved
                        chars = new_chars
                        reasoning_parts.append(piece)
                        if not started:
                            started = True
                            ttft_ms = int((time.monotonic() - t0) * 1000)
                            for s in proto.stream_start_chunks(req.protocol, req_id, fv.public(req)):
                                yield s
                        reasoning_chunk = proto.stream_reasoning_chunk(
                            req_id, fv.public(req), piece, protocol=req.protocol
                        )
                        if reasoning_chunk:
                            yield reasoning_chunk
                        continue
                    if ev['type'] in ('tool_calls', 'delta'):
                        piece_text = str(ev.get("text") or "") if ev['type'] == 'delta' else ""
                        piece_calls = ev.get('calls') or []
                        new_chars = chars + (
                            len(piece_text) if ev['type'] == 'delta' else len(json.dumps(piece_calls))
                        )
                        new_reserved = reserved_tokens
                        if (not official and new_chars > reserved_tokens * 3
                                and (not native.max_tokens or reserved_tokens < native.max_tokens)):
                            try:
                                new_reserved = await asyncio.to_thread(reserve_block, new_chars // 3 + 256)
                            except gateway_db.SettlementError as exc:
                                if not started or not _stream_has_output(req, chunks, calls):
                                    raise
                                if await _partial_stream_settle(
                                    aid=aid, req_in=req, native_in=native, secret_in=secret,
                                    native_mult_in=native_mult, req_id=req_id, usage_in=usage,
                                    credits_in=credits, chunks_in=chunks, calls_in=calls,
                                    reasoning_in=reasoning_parts, finish_in=_normalize_finish(finish),
                                    started_at=t0, ttft=ttft_ms, status_code=exc.status_code,
                                    error=str(exc), dot_route_in=dot_route,
                                ):
                                    pending = False
                                yield _sse_err(str(exc), exc.status_code)
                                return
                        reserved_tokens = new_reserved
                        chars = new_chars
                        if not started:
                            started = True
                            ttft_ms = int((time.monotonic() - t0) * 1000)
                            for s in proto.stream_start_chunks(req.protocol, req_id, fv.public(req)):
                                yield s
                        if ev['type'] == 'tool_calls':
                            proto.merge_tool_deltas(calls, piece_calls)
                            if req.protocol == 'openai':
                                yield proto.sse_data({'id': req_id, 'object': 'chat.completion.chunk', 'created': int(time.time()),
                                    'model': fv.public(req), 'choices': [{'index': 0, 'delta': {'tool_calls': piece_calls}, 'finish_reason': None}]})
                        else:
                            chunks.append(piece_text)
                            yield proto.stream_delta_chunk(req.protocol, req_id, fv.public(req), piece_text)

                finish = _normalize_finish(finish)
                if official_budget is not None:
                    _validate_official_usage(usage, official_budget)
                limited = finish == "length"
                if limited and calls:
                    raise router.GatewayError("OpenAI 工具参数因输出限制而不完整",status_code=422,code="incomplete_response")
                _validate_result(req,list(calls.values()),finish)
                full_text = "".join(chunks)
                if not limited and not full_text.strip() and not calls:
                    raise router.GatewayError('上游未返回正文或工具调用，本次未扣费', status_code=502, code='upstream_empty')
                latency_ms = int((time.monotonic() - t0) * 1000)
                if official:
                    _normalize_settlement_usage(usage, req, native)
                    bill = await asyncio.to_thread(
                        pricing.calculate_request_billing,
                        key_info["group_id"], aid, req.model,
                        key_prefs=key_info.get("model_price_prefs"), upstream_credits=credits,
                        price_at=key_info.get("_price_time"), upstream_model=native.model,
                        **_market_kw(key_info), **usage,
                    )
                    _note_usage_source(bill, usage)
                    reconciliation.attach(bill, secret)
                    _record_output(bill, req, full_text, calls, finish)
                    bill.setdefault("price_snapshot", {})["route"] = key_info.get("_route")
                    key_info["_log_id"] = await asyncio.to_thread(
                        gateway_db.record_usage,
                        endpoint=req.endpoint, is_stream=req.stream, reasoning_effort=req.reasoning_effort,
                        native_model=native.model, native_app=secret["app"], native_multiplier=native_mult, request_id=req_id,
                        captured=key_info.get("_history"), key_id=key_info["id"],
                        user_id=key_info["user_id"],
                        group_id=key_info["group_id"],
                        account_id=aid,
                        protocol=req.protocol,
                        model=fv.public(req),
                        cost_od=bill["sale_cost_od"],
                        upstream_cost_od=bill["upstream_cost_od"],
                        profit_od=bill["profit_od"],
                        pricing_source=bill["pricing_source"], price_snapshot=bill.get("price_snapshot"),
                        billing_mode=bill["billing_mode"],
                        latency_ms=latency_ms,
                        ttft_ms=ttft_ms or latency_ms,
                        status_code=200,
                        client_ip=client_ip,
                        **usage,
                    )
                else:
                    estimate_output = (
                        ''.join(reasoning_parts) + full_text
                        + (json.dumps(list(calls.values()), ensure_ascii=False) if calls else '')
                    )
                    bill = await asyncio.to_thread(
                        _settle_stream, key_info, aid, req, native, secret, native_mult, dict(usage),
                        credits, full_text, list(calls.values()), finish, request_id=req_id,
                        latency_ms=latency_ms, ttft_ms=ttft_ms or latency_ms, dot_route=dot_route,
                        estimate_output=estimate_output, allow_partial=True,
                    )
                cost_od = bill["sale_cost_od"]
                usage = bill.get("settled_usage") or usage
                await asyncio.to_thread(
                    router.health_tracker.outcome, aid, _scope(req),
                    ok=True, latency=latency_ms, first=ttft_ms or latency_ms, native=native.model,
                )
                pending = False
                _remember(key_info, aid)
                if req.protocol == "openai_responses" and not limited:
                    response_history.remember(key_info, req_id, full_text, list(calls.values()))
                key_info["_reply"] = full_text
                if limited and not started:
                    # A budget cutoff may spend reasoning tokens without visible text. Open the
                    # protocol lifecycle before its incomplete terminal, without inventing a delta.
                    for chunk in proto.stream_start_chunks(req.protocol, req_id, fv.public(req)):
                        yield chunk
                for end_chunk in proto.stream_end_chunks(req.protocol, req_id, fv.public(req), full_text, usage, cost_od,
                                                        tool_calls=list(calls.values()),finish_reason=finish,
                                                        reasoning_content=''.join(reasoning_parts)):
                    yield end_chunk
                return
            except (GeneratorExit, asyncio.CancelledError):
                if pending:
                    if official:
                        _remember_official_failure(key_info, usage)
                        await asyncio.to_thread(
                            gateway_db.record_usage, request_id=req_id,
                            captured=key_info.get("_history"), key_id=key_info["id"], user_id=key_info["user_id"], group_id=key_info["group_id"],
                            **last_route, **_failed_usage(req,key_info,aid,native,usage,credits),
                            endpoint=req.endpoint, protocol=req.protocol, model=fv.public(req), is_stream=True,
                            latency_ms=int((time.monotonic()-t0)*1000), ttft_ms=ttft_ms, client_ip=client_ip,
                            price_snapshot=_failure_price_snapshot(key_info), status_code=499, error="客户端取消")
                    elif _stream_has_output(req, chunks, calls):
                        if await _partial_stream_settle(
                            aid=aid, req_in=req, native_in=native, secret_in=secret,
                            native_mult_in=native_mult, req_id=req_id, usage_in=usage,
                            credits_in=credits, chunks_in=chunks, calls_in=calls,
                            reasoning_in=reasoning_parts, finish_in=_normalize_finish(finish),
                            started_at=t0, ttft=ttft_ms, status_code=499,
                            error="客户端取消", dot_route_in=dot_route,
                        ):
                            pending = False
                    else:
                        await asyncio.to_thread(
                            gateway_db.record_usage, request_id=req_id,
                            captured=key_info.get("_history"), key_id=key_info["id"], user_id=key_info["user_id"], group_id=key_info["group_id"],
                            **last_route, **_failed_usage(req,key_info,aid,native,usage,credits),
                            endpoint=req.endpoint, protocol=req.protocol, model=fv.public(req), is_stream=True,
                            latency_ms=int((time.monotonic()-t0)*1000), ttft_ms=ttft_ms, client_ip=client_ip,
                            price_snapshot=_failure_price_snapshot(key_info), status_code=499, error="客户端取消")
                raise
            except gateway_db.SettlementError as exc:
                if exc.status_code==503 and not pending:
                    last_err=router.GatewayError(str(exc),status_code=503,code="sharing_limit")
                    last_route.update(prompt_tokens=0, completion_tokens=0)
                    blocked_accounts.add(aid)
                    key_info["_route"]["steps"].append(_rejection_step(aid,last_err,model=native.model))
                    continue
                if not pending:
                    last_err = router.GatewayError(str(exc), status_code=exc.status_code,
                                                   code="official_reservation_rejected" if official_budget is not None else "reservation_rejected")
                    last_route.update(prompt_tokens=0, completion_tokens=0)
                    key_info["_route"]["steps"].append(_rejection_step(aid, last_err, model=native.model))
                    break
                if pending and not key_info.get("_log_id"):
                    key_info["_log_id"] = await asyncio.to_thread(
                        gateway_db.record_usage, request_id=req_id, captured=key_info.get("_history"), key_id=key_info["id"],
                        user_id=key_info["user_id"], group_id=key_info["group_id"], **last_route,
                        **_failed_usage(req,key_info,aid,native,usage,credits),
                        protocol=req.protocol, endpoint=req.endpoint, model=fv.public(req), is_stream=True,
                        latency_ms=int((time.monotonic()-t0)*1000), ttft_ms=ttft_ms, client_ip=client_ip,
                        status_code=exc.status_code, error=str(exc), price_snapshot=_failure_price_snapshot(key_info))
                yield _sse_err(str(exc), exc.status_code)
                return
            except (router.GatewayError, httpx.HTTPError) as exc:
                last_err = exc
                last_route["latency_ms"]=int((time.monotonic()-t0)*1000)
                _note_rejection(aid, req, exc)
                if await asyncio.to_thread(db.note_chat_auth_error, aid, exc):
                    blocked_accounts.add(aid)
                held = await asyncio.to_thread(db.cool_on_error, aid, native.model, exc)
                last_route.update(_failed_usage(req,key_info,aid,native,usage,credits))
                if official and pending:
                    _remember_official_failure(key_info, usage)
                key_info["_route"]["steps"].append(_rejection_step(aid,exc,model=native.model))
                code = getattr(exc, "code", "")
                if code in ("official_usage_unavailable", "official_budget_mismatch"):
                    break
                if code in _REQUEST_FATAL_CODES:
                    break
                if _terminal(exc) and not held:
                    if _app_wide_terminal(exc):
                        blocked_apps.add(secret["app"])
                    else:
                        blocked_accounts.add(aid)
                    if code == "policy_denied":
                        await asyncio.to_thread(router.health_tracker.deny_channel, aid, _scope(req), native.model)
                    elif _penalize_health(exc):
                        await asyncio.to_thread(
                            router.health_tracker.outcome,
                            aid, _scope(req), ok=False, threshold=cb_thresh, cooldown=cb_cool,
                            native=native.model,
                        )
                    if not started:
                        continue
                if not held and not _terminal(exc) and _penalize_health(exc):
                    await asyncio.to_thread(
                        router.health_tracker.outcome, aid, _scope(req),
                        ok=False, threshold=cb_thresh, cooldown=cb_cool, native=native.model,
                    )
                if started:
                    status = exc.status_code if isinstance(exc, router.GatewayError) else 502
                    err_msg = exc.message if isinstance(exc, router.GatewayError) else str(exc)
                    if not official and _stream_has_output(req, chunks, calls):
                        if await _partial_stream_settle(
                            aid=aid, req_in=req, native_in=native, secret_in=secret,
                            native_mult_in=native_mult, req_id=req_id, usage_in=usage,
                            credits_in=credits, chunks_in=chunks, calls_in=calls,
                            reasoning_in=reasoning_parts, finish_in=_normalize_finish(finish),
                            started_at=t0, ttft=ttft_ms, status_code=status,
                            error=err_msg, dot_route_in=dot_route,
                        ):
                            pending = False
                        else:
                            key_info["_log_id"] = await asyncio.to_thread(
                                gateway_db.record_usage, request_id=req_id,
                                endpoint=req.endpoint, is_stream=req.stream, reasoning_effort=req.reasoning_effort,
                                captured=key_info.get("_history"), key_id=key_info["id"], user_id=key_info["user_id"], group_id=key_info["group_id"],
                                **last_route, protocol=req.protocol, model=fv.public(req), ttft_ms=ttft_ms,
                                price_snapshot=_failure_price_snapshot(key_info), status_code=status, error=err_msg, client_ip=client_ip,
                            )
                    else:
                        key_info["_log_id"] = await asyncio.to_thread(
                            gateway_db.record_usage, request_id=req_id,
                            endpoint=req.endpoint, is_stream=req.stream, reasoning_effort=req.reasoning_effort,
                            captured=key_info.get("_history"), key_id=key_info["id"], user_id=key_info["user_id"], group_id=key_info["group_id"],
                            **last_route, protocol=req.protocol, model=fv.public(req), ttft_ms=ttft_ms,
                            price_snapshot=_failure_price_snapshot(key_info), status_code=status, error=err_msg, client_ip=client_ip,
                        )
                    yield _sse_err(err_msg, status, getattr(exc, "code", "gateway_error"))
                    return
            finally:
                if tracking:
                    activity.change(aid, key_info, -1)
                if pending:
                    await asyncio.to_thread(gateway_db.release_charge, req_id)

        msg = last_err.message if isinstance(last_err, router.GatewayError) else "所有上游节点流式请求失败"
        status = last_err.status_code if isinstance(last_err, router.GatewayError) else 502
        key_info["_log_id"] = await asyncio.to_thread(
            gateway_db.record_usage, request_id=req_id,
            endpoint=req.endpoint, is_stream=req.stream, reasoning_effort=req.reasoning_effort,
            captured=key_info.get("_history"), key_id=key_info["id"], user_id=key_info["user_id"], group_id=key_info["group_id"],
            **last_route, price_snapshot=_failure_price_snapshot(key_info), protocol=req.protocol, model=fv.public(req),
            status_code=status, error=msg, client_ip=client_ip,
        )
        code = last_err.code if isinstance(last_err, router.GatewayError) else "upstream_error"
        # /chat consumers expect an SSE error even when reservation fails before the first delta.
        if not (req.protocol == "plain" and code == "reservation_rejected"):
            early_error = _public_response(req.protocol, status, code, headers=_retry_headers(last_err) if last_err else {})
        yield _sse_err(msg, status, code)

    events = _gen()
    first = await anext(events)
    if early_error is not None:
        await events.aclose()
        return early_error

    async def forward():
        try:
            yield first
            async for event in events:
                yield event
        finally:
            await events.aclose()

    return StreamingResponse(
        forward(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-ODAI-Protocol": req.protocol},
    )


def _model_sources(group_id):
    group = gateway_db.get_group(group_id, include_spend=False)
    members = [m for m in (group or {}).get("members") or [] if m["enabled"]]
    missing = []
    for member in members:
        aid = member["account_id"]
        if member["app"] == "openai":
            if db.official_keys_enabled() and not pricing.official_catalog_fresh(aid):
                missing.append(aid)
        elif not member.get("model_routes") and chat.cached_model_ids(aid) is None:
            missing.append(aid)
    return group, members, missing


async def _handle_models(key_info: dict[str, Any]) -> JSONResponse:
    group, members, missing = await asyncio.to_thread(_model_sources, key_info["group_id"])
    await _prefetch_models(missing)
    seen: set[str] = set()
    inputs = {}
    items: list[dict[str, Any]] = []
    for member in members:
        try:
            models = await asyncio.to_thread(pricing.member_catalog, member)
        except Exception:
            continue
        for mid, metadata in models.items():
            if isinstance(metadata, dict) and metadata.get("kind") != "image":
                inputs.setdefault(mid, set()).update(gateway_media.available(member["app"], metadata))
            if mid == fv.BASE and fv.available(group) and fv.visible(fv.ALIAS, key_info) and fv.ALIAS not in seen:
                seen.add(fv.ALIAS)
                items.append(dict(id=fv.ALIAS, object="model", created=int(time.time()), owned_by=registry.vendor(mid) or "odai"))
            if not mid or mid in seen or mid == fv.ALIAS:
                continue
            if not router.model_matches_rules(mid, key_info["group_allowed_models"]):
                continue
            if not router.model_matches_rules(mid, key_info["allowed_models"]):
                continue
            seen.add(mid)
            items.append({"id": mid, "object": "model", "created": int(time.time()), "owned_by": registry.vendor(mid) or 'odai'})
    for item in items:
        model = fv.BASE if item["id"] == fv.ALIAS else item["id"]
        if model in inputs:
            item["input_modalities"] = ["text", *sorted(inputs[model])]
    return JSONResponse({"object": "list", "data": items})


def _effort(body):
    def nested(obj, field):
        return obj.get(field) if isinstance(obj, dict) else None

    value = (body.get("reasoning_effort") or nested(body.get("reasoning"), "effort")
             or nested(body.get("output_config"), "effort")
             or nested(nested(body.get("generationConfig"), "thinkingConfig"), "thinkingLevel"))
    level = str(value or "").lower().strip()
    return level if level in {"none","minimal","low","medium","high","xhigh","max","ultra","adaptive","auto"} else ""


def _is_known_gateway_subpath(subpath: str, *, beta_alias: bool = False) -> bool:
    if subpath in ("/chat/completions", "/responses", "/responses/compact", "/messages", "/chat", "/models"):
        return True
    if subpath == "/images/generations" and not beta_alias:
        return True
    if gateway_files.match_files_path(subpath)[0]:
        return True
    return bool(_GEMINI_PATH_RE.match(subpath))


def _normalize_gateway_subpath(subpath: str, prefix: str, *, beta_alias: bool = False) -> tuple[str, bool, bool]:
    """Auto-correct duplicated version/prefix segments (e.g. /v1/v1/messages, /v1/v1beta/models/...)."""
    if _is_known_gateway_subpath(subpath, beta_alias=beta_alias):
        return subpath, beta_alias, False
    candidate = subpath
    eff_beta = beta_alias
    redundant = tuple(dict.fromkeys(p for p in (prefix, "/v1", "/v1beta") if p and p != "/"))
    for _ in range(2):
        stripped = False
        for seg in redundant:
            if candidate.startswith(seg + "/"):
                candidate = candidate[len(seg):]
                if seg == "/v1beta":
                    eff_beta = True
                stripped = True
                break
        if not stripped:
            break
        if _is_known_gateway_subpath(candidate, beta_alias=eff_beta):
            return candidate, eff_beta, True
    return subpath, beta_alias, False


async def dispatch_gateway_request(request: Request, full_path: str) -> JSONResponse | Response | StreamingResponse | None:
    """动态匹配超管配置的统一 API 后缀，分发至四端协议处理器；不匹配时返回 None。"""
    settings = await asyncio.to_thread(db.load_settings)
    prefix = re.sub(r"/{2,}", "/", str((settings.get("gateway") or {}).get("api_prefix") or "/v1")).rstrip("/") or "/v1"
    billing_kind = gateway_billing.match_billing_route(full_path, prefix)
    if billing_kind is not None:
        return await gateway_billing.handle_billing_request(request, billing_kind, settings=settings)
    norm_path = re.sub(r"/{2,}", "/", "/" + full_path.lstrip("/"))
    beta_alias = prefix == "/v1" and (norm_path == "/v1beta" or norm_path.startswith("/v1beta/"))
    if not (norm_path == prefix or norm_path.startswith(prefix + "/") or beta_alias):
        return None
    raw_subpath = (norm_path[len("/v1beta"):] if beta_alias else norm_path[len(prefix):]).rstrip("/") or "/"
    subpath, beta_alias, corrected = _normalize_gateway_subpath(raw_subpath, prefix, beta_alias=beta_alias)
    if corrected:
        norm_path = ("/v1beta" if beta_alias else prefix) + subpath
    method = request.method.upper()

    # Identify protocol & endpoint
    is_files_req, files_id = gateway_files.match_files_path(subpath)
    protocol_hint = "openai"
    if subpath == "/messages" or (is_files_req and gateway_files.is_anthropic_files_request(request)):
        protocol_hint = "claude"
    elif _GEMINI_PATH_RE.match(subpath):
        protocol_hint = "gemini"
    elif subpath == "/chat":
        protocol_hint = "plain"

    if method == "OPTIONS":
        requested = request.headers.get("access-control-request-headers") or (
            "Authorization, Content-Type, x-api-key, x-goog-api-key, api-key, anthropic-version, "
            "anthropic-beta, session_id, x-session-id, session-id, "
            "x-odai-template, x-odai-channel, x-odai-skills, x-odai-session-reset, "
            "x-deepseek-harness-session-id, x-deepseek-harness-compact"
        )
        return Response(status_code=204, headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": requested,
            "Access-Control-Max-Age": "600",
        })

    raw_key = router.extract_api_key(
        request.headers, request.query_params, allow_query=(protocol_hint == "gemini")
    )
    client_ip = router.extract_client_ip(request.headers, request.client.host if request.client else "")

    started = time.monotonic()
    key_info = None
    body = {}
    rid = proto.new_req_id()
    log_protocol = {"/responses": "openai_responses", "/responses/compact": "openai_responses_compact",
                    "/images/generations": "openai_images"}.get(subpath, protocol_hint)
    try:
        if method == "GET" and subpath == "/models":
            key_info = await asyncio.to_thread(
                router.validate_gateway_request, raw_key, client_ip=client_ip
            )
            response = await _handle_models(key_info)
            response.headers["X-Request-ID"] = rid
            return response

        if is_files_req and method in ("GET", "POST", "DELETE"):
            if method == "POST":
                key_info = await asyncio.to_thread(
                    router.precheck_gateway_request, raw_key, client_ip=client_ip, settings=settings
                )
            else:
                key_info = await asyncio.to_thread(
                    router.validate_gateway_request, raw_key, client_ip=client_ip
                )
            key_info["_trace_id"] = rid
            client_meta = client_detect.extract_client(request)
            key_info["_client"] = client_meta
            if isinstance(key_info.get("_history"), tuple) and len(key_info["_history"]) == 2 and client_meta:
                hist_base, hist_members = key_info["_history"]
                key_info["_history"] = ({**hist_base, "client": client_meta}, hist_members)
            return await gateway_files.handle_request(request, key_info, method, files_id, rid)

        if method != "POST":
            return _public_response(protocol_hint, 404, "not_found")

        # Authenticate and verify quota/IP before reading or parsing a request body.
        key_info = await asyncio.to_thread(
            router.precheck_gateway_request, raw_key, client_ip=client_ip, settings=settings
        )
        key_info["_trace_id"] = rid
        client_meta = client_detect.extract_client(request)
        key_info["_client"] = client_meta
        if isinstance(key_info.get("_history"), tuple) and len(key_info["_history"]) == 2 and client_meta:
            hist_base, hist_members = key_info["_history"]
            key_info["_history"] = ({**hist_base, "client": client_meta}, hist_members)

        supported_post = (
            subpath in ("/chat/completions", "/responses", "/responses/compact", "/messages", "/chat")
            or (subpath == "/images/generations" and not beta_alias)
            or bool(_GEMINI_PATH_RE.match(subpath))
        )
        if not supported_post:
            raise router.GatewayError("端点不存在", status_code=404, code="not_found")

        max_body = 64 * 1024 * 1024
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        if declared > max_body:
            raise router.GatewayError("请求体过大", status_code=413, code="request_too_large")
        raw_body = bytearray()
        try:
            async for chunk in request.stream():
                raw_body.extend(chunk)
                if len(raw_body) > max_body:
                    raise router.GatewayError("请求体过大", status_code=413, code="request_too_large")
        except ClientDisconnect:
            # Client went away before the body was fully read; nothing was dispatched or billed.
            raise
        large_body = len(raw_body) > 16384
        try:
            if large_body:
                body = await asyncio.to_thread(lambda b=raw_body: json.loads(b.decode("utf-8")))
            else:
                body = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise router.GatewayError("请求体必须是有效的 JSON", status_code=400, code="invalid_json") from None
        finally:
            del raw_body
        if not isinstance(body, dict):
            raise router.GatewayError("请求体必须是 JSON 对象", status_code=400, code="invalid_json")

        if subpath == "/images/generations" and not beta_alias:
            from . import image_gateway
            model = image_gateway.validate(body)
            await asyncio.to_thread(router.finalize_gateway_request, key_info, model=model)
            if db.official_keys_enabled():
                def missing_images():
                    group = gateway_db.get_group(key_info["group_id"], include_spend=False)
                    return [m["account_id"] for m in (group or {}).get("members", [])
                            if image_gateway.needs_warmup(m)]
                await _prefetch_models(await asyncio.to_thread(missing_images))
            payload = await asyncio.to_thread(image_gateway.execute, body, key_info, norm_path, client_ip)
            return JSONResponse(payload, headers={"Cache-Control": "no-store", "X-Request-ID": rid})

        adapt_steps = [] if key_info.get("smart_adapt") is True else None
        def _parse_and_prepare():
            local_body = gateway_adapt.normalize(body, subpath, adapt_steps)
            if subpath == "/responses":
                local_body = response_history.prepare(key_info, local_body)
            local_body = gateway_files.hydrate_body(key_info, local_body, subpath)
            if subpath == "/chat/completions":
                parsed = proto.parse_openai_chat(local_body, adapt_media=adapt_steps is not None)
            elif subpath == "/responses":
                parsed = proto.parse_openai_responses(local_body, adapt_media=adapt_steps is not None)
            elif subpath == "/responses/compact":
                parsed = proto.parse_openai_responses_compact(local_body)
            elif subpath == "/messages":
                parsed = proto.parse_claude_messages(local_body, adapt_media=adapt_steps is not None)
            elif subpath == "/chat":
                parsed = proto.parse_plain_chat(local_body, adapt_media=adapt_steps is not None)
            else:
                gm = _GEMINI_PATH_RE.match(subpath)
                if not gm:
                    raise router.GatewayError("端点不存在", status_code=404, code="not_found")
                parsed = proto.parse_gemini_generate(gm.group(1), local_body,
                    stream=(gm.group(2) == "streamGenerateContent"), adapt_media=adapt_steps is not None)
            parsed.native_input = native_stream.safe_fields(parsed.protocol, local_body)
            if parsed.protocol == "openai_responses" and local_body.get("include") == ["reasoning.encrypted_content"]:
                parsed.native_input["include"] = ["reasoning.encrypted_content"]
            parsed.endpoint = norm_path
            parsed.adapt_steps = adapt_steps
            parsed.reasoning_effort = _effort(local_body) or (parsed.reasoning_effort if parsed.protocol == "gemini" else "")
            parsed.raw_tools = bool(
                local_body.get("tools") or local_body.get("functions") or local_body.get("tool_choice") is not None
            )
            parsed.model = registry.canonical(parsed.model)
            fv.resolve(parsed, key_info, headers=request.headers, raw_body=local_body)
            if parsed.model == dot_bridge.MODEL and (
                local_body.get("tools") or local_body.get("functions") or local_body.get("tool_choice") is not None
            ):
                raise router.GatewayError(
                    "Dot 模型仅支持纯文本对话，不支持工具调用", status_code=400, code="unsupported_request"
                )
            if parsed.max_tokens is not None and (type(parsed.max_tokens) is not int or parsed.max_tokens < 1):
                raise ValueError('输出 Token 上限应为正整数')
            proto.prepare_tools(parsed,
                preserve_unmatched=subpath == "/responses" and adapt_steps is not None)
            return local_body, parsed

        try:
            if large_body or subpath == "/responses":
                body, canonical = await asyncio.to_thread(_parse_and_prepare)
            else:
                body, canonical = _parse_and_prepare()
            canonical.extra = registry.reasoning_options(
                canonical.model, ({**body, "reasoning_effort": canonical.reasoning_effort}
                                  if canonical.protocol == "gemini" and canonical.reasoning_effort else body),
                smart_adapt=adapt_steps is not None,
            )
            if "parallel_tool_calls" in body and canonical.tools:
                if type(body["parallel_tool_calls"]) is not bool:
                    raise ValueError("parallel_tool_calls 必须是布尔值")
                canonical.extra["parallel_tool_calls"] = body["parallel_tool_calls"]
        except gateway_media.UnsupportedMedia as exc:
            raise router.GatewayError(str(exc), status_code=400, code="unsupported_media") from None
        except ValueError as exc:
            raise router.GatewayError(str(exc), status_code=400, code="invalid_request") from None

        await asyncio.to_thread(
            router.finalize_gateway_request, key_info, model=canonical.model
        )
        if canonical.model in openai_provider.IMAGE_TEST_MODELS:
            raise router.GatewayError("生图模型请使用 " + prefix + "/images/generations", code="wrong_endpoint")
        key_info["_ip"] = client_ip
        for mode, flag in (("api_key", "_official_unsupported"), ("chatgpt_oauth", "_official_unsupported_oauth")):
            effective = body
            if adapt_steps is not None:
                effective, defaults = gateway_adapt.official_options(body, oauth=mode == "chatgpt_oauth")
                key_info.setdefault("_official_defaults", {})[mode] = defaults
            key_info[flag] = openai_provider.unsupported_options(canonical.protocol, effective, auth_mode=mode)
        key_info["_official_invalid_limit"] = openai_provider.invalid_requested_limit(canonical.protocol, body)
        key_info["_session"] = _session_key(request.headers, key_info, canonical)
        if body.get("previous_response_id") and canonical.protocol == "openai_responses":
            raise router.GatewayError("当前适配器无法恢复 previous_response_id，请提供完整历史", status_code=400, code="unsupported_state")
        key_info["_settings_snapshot"] = settings
        if canonical.stream:
            response = await _execute_stream(canonical, key_info, client_ip)
        else:
            response = await _execute_nonstream(canonical, key_info, client_ip)
        response.headers["X-Request-ID"] = rid
        for hk, hv in fv.response_headers(key_info).items():
            response.headers[hk] = hv
        return trace_store.attach(response, key_info, body, request)
    except ClientDisconnect:
        failure = router.GatewayError("客户端取消", status_code=499, code="disconnected")
    except router.GatewayError as exc:
        failure = exc
        key_info = key_info or getattr(exc, "log_key", None)
    except Exception as exc:
        if not key_info:
            raise
        failure = router.GatewayError("网关处理异常 " + type(exc).__name__, status_code=500, code="internal_error")
    if not isinstance(body, dict):
        body = {}
    await asyncio.to_thread(gateway_rejections.record, key_info, body, norm_path, log_protocol,
                            client_ip, _effort(body), started, rid, failure)
    if failure.status_code == 499:
        return Response(status_code=499)
    headers = _retry_headers(failure)
    headers["X-Request-ID"] = rid
    return _public_response(protocol_hint, failure.status_code, failure.code, headers)
