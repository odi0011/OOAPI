"""统一 AI 网关执行引擎与动态 API 后缀路由（四端自动适配 + 故障转移 + OD币计费）。"""

from __future__ import annotations

import asyncio
import json
import re
import time
import threading
import hashlib
from dataclasses import replace
from typing import Any, AsyncIterator

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from . import usage as usage_meter, openai_provider, dot_bridge
from . import native_stream, trace_store, chat, db, gateway_db, gateway_protocols as proto, gateway_router as router, model_registry as registry, pricing

_GEMINI_PATH_RE = re.compile(r"^/models/([^/:]+):(generateContent|streamGenerateContent)$")


from . import activity, reconciliation, qoder_limits

def _extract_usage(raw_usage: dict[str, Any] | None) -> dict[str, int]:
    return usage_meter.extract(raw_usage)


def _account_proxy(secret: dict[str, Any], settings: dict[str, Any]) -> str | None:
    proxies = db.resolve_proxies(settings, secret["app"], secret.get("profile"))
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
        "policy_denied", "invalid_tools", "incomplete_response",
        "unsupported_request", "unsupported_options",
    )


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
            if codes & {"402","insufficient_quota","quota_exceeded","insufficient_balance"}:
                raise router.GatewayError("上游额度不足", status_code=402, code="upstream_quota")
        raise router.GatewayError('上游在响应中返回错误', status_code=502)
    choices = frame.get('choices') or []
    if not isinstance(choices,list) or (choices and not isinstance(choices[0],dict)):
        raise router.GatewayError('上游候选格式错误', status_code=502)


async def _stream_official(req, secret, timeout):
    credential = secret["credential"]
    proxy = _account_proxy(secret, db.load_settings()) if credential.get("auth_mode") == "chatgpt_oauth" else None
    try:
        events = (openai_provider.stream(req, credential, timeout, proxy=proxy) if proxy
                  else openai_provider.stream(req, credential, timeout))
        async for ev in events:
            yield ev
    except openai_provider.OpenAIError as exc:
        raise router.GatewayError(str(exc), status_code=exc.status_code, code=exc.code) from None


async def _stream_dot(account_id, req, timeout):
    keepalive = max(2.0, min(10.0, float(timeout) / 2.0 if timeout else 5.0))
    try:
        async for ev in dot_bridge.stream(
            account_id, req, dot_bridge.wait_timeout(timeout), keepalive_interval=keepalive
        ):
            yield ev
    except dot_bridge.DotError as exc:
        raise router.GatewayError(str(exc), status_code=exc.status_code, code=exc.code) from None


async def _call_relay_nonstream(
    secret: dict[str, Any],
    req: proto.CanonicalRequest,
    settings: dict[str, Any],
    timeout_sec: float,
) -> tuple[str, list[dict[str, Any]] | None, str, dict[str, int], str]:
    candidates = chat.relay_route_candidates(secret["id"], req.model)
    if not candidates:
        raise router.GatewayError("上游中转站未绑定有效 API Key", status_code=502, code="upstream_no_key")
    client = router.get_async_client(_account_proxy(secret, settings), timeout_sec, candidates[0]["base_url"])
    last_err: Exception | None = None
    for cand in candidates:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ODAI-Gateway/1.0",
            **(cand.get("headers") or {}),
            "Authorization": f"Bearer {cand['key']}",
        }
        try:
            resp = await client.post(cand["base_url"] + "/v1/chat/completions", headers=headers,
                                     json=req.to_openai_body(force_stream=False))
        except httpx.HTTPError as exc:
            last_err = router.GatewayError(f"上游连接失败（{type(exc).__name__}）", status_code=502, code="upstream_retryable")
            continue
        if resp.is_redirect:
            raise router.GatewayError("中转站返回重定向，请核对站点地址", status_code=502)
        if resp.status_code >= 400:
            _reject_policy(resp.text)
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
) -> AsyncIterator[dict[str, Any]]:
    candidates = chat.relay_route_candidates(secret["id"], req.model)
    if not candidates:
        raise router.GatewayError("上游中转站未绑定有效 API Key", status_code=502, code="upstream_no_key")
    client = router.get_async_client(_account_proxy(secret, settings), timeout_sec, candidates[0]["base_url"])
    last_err: Exception | None = None
    for cand in candidates:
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
        data = native_stream.payload(req) if decoder else req.to_openai_body(force_stream=True)
        headers['Accept']='text/event-stream'
        try:
            async with client.stream("POST", cand["base_url"] + path, headers=headers, json=data) as resp:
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
                    body = chat._redact_upstream((await resp.aread()).decode("utf-8", errors="ignore"), headers)
                    _reject_policy(body)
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

    cancelled = threading.Event()

    def _worker() -> None:
        try:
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
            loop.call_soon_threadsafe(queue.put_nowait, exc)
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    fut = loop.run_in_executor(None, _worker)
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
                    raise rejected
                _reject_policy(str(item))
                if isinstance(item, chat.ChatError) and item.result == 'INVALID_TOOLS':
                    raise router.GatewayError(item.message, status_code=400, code='invalid_tools')
                if isinstance(item, chat.ChatError) and item.result in ("NO_ENTITLEMENT","INSUFFICIENT_QUOTA","QUOTA_EXCEEDED"):
                    raise router.GatewayError(item.message, status_code=402, code="upstream_quota")
                if isinstance(item, chat.ChatError) and item.result in ('COOLDOWN', 'BUSY', 'QUEUED', 'RATE_LIMITED'):
                    error = router.GatewayError(item.message, status_code=429, code='upstream_throttled' if item.result == 'RATE_LIMITED' else 'local_busy')
                    error.retry_after = item.details.get('retry_after_sec', 0)
                    raise error
                raise router.GatewayError(str(item), status_code=502, code="upstream_retryable")
            yield item
    finally:
        cancelled.set()
        fut.cancel()


def _upstream_request(req: proto.CanonicalRequest, member: dict[str, Any]) -> proto.CanonicalRequest:
    native = member.get('upstream_model') or (member.get('model_routes') or {}).get(req.model.lower())
    upstream = replace(req, model=native) if native else req
    plan = member.get("_output_plan")
    if plan and plan["effective"] < plan["requested"]:
        upstream = replace(upstream, max_tokens=plan["effective"])
    if "_wb_options" in member:
        upstream = replace(upstream, extra=member["_wb_options"])
    return upstream


def _attempt_step(aid, native, app, member):
    step = _attempt(aid, native, app)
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
    return (key["user_id"], key["id"], key["group_id"], req.model, req.protocol, tag)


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
    vision = any(isinstance(m.get('content'),list) and any(
        isinstance(x,dict) and x.get('type')=='image_url' for x in m['content']) for m in req.messages)
    return (req.protocol, bool(req.stream), req.model, tools, effort, has_results, vision,
            req.extra.get('parallel_tool_calls'), req.extra.get('thinking',{}).get('type'))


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


def _fill_missing_usage(usage, req, output):
    sources = getattr(usage, "sources", {})
    if sources.get("prompt_tokens", "estimated") != "reported" and not usage["prompt_tokens"]:
        usage["prompt_tokens"] = proto.estimate_tokens(json.dumps(req.messages, ensure_ascii=False))
    if sources.get("completion_tokens", "estimated") != "reported" and not usage["completion_tokens"]:
        usage["completion_tokens"] = proto.estimate_tokens(output)


def _note_usage_source(bill, usage):
    if isinstance(usage, openai_provider.UsageCounts):
        bill.setdefault("price_snapshot", {})["usage_source"] = dict(usage.sources)


def _market_kw(key):
    market = key.get("_official_market")
    return {"official_market": market} if market is not None else {}


def _failed_usage(req, key, aid, native, usage, credits):
    # Never estimate missing tokens on a failed call. Only account for reported usage.
    result = dict(_extract_usage(usage), cost_od=0.0)
    if any(result.values()) or credits:
        try:
            quote = pricing.calculate_request_billing(
                key["group_id"], aid, req.model, upstream_model=native.model,
                key_prefs=key.get("model_price_prefs"), price_at=key.get("_price_time"),
                upstream_credits=credits, **_market_kw(key), **_extract_usage(usage))
            result["upstream_cost_od"] = quote["upstream_cost_od"]
        except Exception:
            key["_route"]["steps"].append(dict(account=aid, reason="上游成本待核算"))
    return result


def _validate_result(req, calls, finish):
    _check_tools(calls)
    if finish in ("content_filter", "error", "failed", "incomplete", "length", "max_tokens"):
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


async def _with_keepalive(source, timeout, *, total_timeout=None):
    # Comments do not commit a model response. Only one upstream read is
    # pending at a time, and it is cancelled when the client disconnects.
    it = aiter(source)
    absolute = time.monotonic() + total_timeout if total_timeout is not None else None
    try:
        while True:
            if absolute is not None and time.monotonic() >= absolute:
                raise router.GatewayError("OpenAI 总响应时间超限，上游用量待核对",
                                          status_code=504, code="official_usage_unavailable")
            task = asyncio.ensure_future(anext(it))
            deadline = time.monotonic() + timeout
            if absolute is not None:
                deadline = min(deadline, absolute)
            try:
                while not task.done():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        if absolute is not None:
                            raise router.GatewayError("OpenAI 总响应时间超限，上游用量待核对",
                                                      status_code=504, code="official_usage_unavailable")
                        raise router.GatewayError('上游响应超时', status_code=504)
                    done, _ = await asyncio.wait({task}, timeout=min(10,remaining))
                    if not done and remaining > 10:
                        yield {'type':'keepalive'}
                try:
                    event = task.result()
                except StopAsyncIteration:
                    return
                yield event
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task,return_exceptions=True)
    finally:
        if absolute is not None and hasattr(it, "aclose"):
            await it.aclose()


def _input_estimate(req):
    # Count text and tools, never mistake encoded image bytes for text tokens.
    messages = req.messages
    if _scope(req)[6]:
        messages = [dict(m, content=[part for part in m["content"]
                    if not isinstance(part, dict) or part.get("type") != "image_url"])
                    if isinstance(m.get("content"), list) else m for m in messages]
    return proto.estimate_tokens(json.dumps([messages, req.tools], ensure_ascii=False))


async def _candidates(req: proto.CanonicalRequest, key: dict[str, Any]) -> list[dict]:
    group = gateway_db.get_group(key['group_id'])
    if not group or not group['enabled']:
        raise router.GatewayError('账户分组不可用', status_code=503)
    # Resolve opaque IDs from the native directory even for the first request
    # after a restart. Explicit routes never depend on a directory refresh.
    tools = req.tools or any(turn.get('tool_calls') or turn.get('role') == 'tool' for turn in req.messages)
    advanced = {*db.RELAY_APPS,'workbuddy','workbuddy_ai','codebuddy_ai'}
    if req.protocol in ('openai','openai_responses') or req.model.lower() == dot_bridge.MODEL:
        advanced.add('openai')
    allowed = advanced if tools or req.extra or req.tool_choice else None
    if _scope(req)[6]:
        allowed = advanced if allowed else advanced | {'trae','trae_global'}
    missing, official_ids = [], []
    for m in group['members']:
        if not m['enabled'] or (allowed and m['app'] not in allowed):
            continue
        aid = m['account_id']
        if m["app"] == "openai":
            if (req.protocol in ("openai","openai_responses")
                    and req.model.lower() != dot_bridge.MODEL and db.official_keys_enabled()):
                official_ids.append(aid)
            continue
        if ((not m.get('model_routes') or m['app'] in db.NEWAPI_FAMILY_APPS) and chat.cached_model_ids(aid) is None) or (
                m['app'] in chat.WB_APPS and (req.extra or tools or req.max_tokens or _scope(req)[6])
                and not chat.wb_catalog_fresh(aid)):
            missing.append(aid)
    if official_ids:
        missing.extend(await asyncio.to_thread(
            lambda: [aid for aid in official_ids if not pricing.official_catalog_fresh(aid)]))
    if missing:
        try:
            await asyncio.wait_for(asyncio.gather(
                *(asyncio.to_thread(chat.fetch_models_for_account, aid) for aid in missing),
                return_exceptions=True), timeout=8)
        except TimeoutError:
            pass
    expires, preferred = _sessions.get(key.get("_session"), (0, None))
    if preferred is not None and key.get("_session") and key["_session"][5] is None:
        strategy = str(key.get("group_strategy") or (db.load_settings().get("gateway") or {}).get("default_strategy") or "smart").lower()
        if strategy == "weighted_rr":
            preferred = None
    key["_route"] = {"scope": _scope(req), "steps": []}
    try:
        return await asyncio.to_thread(router.select_candidates, key['group_id'], trace=key["_route"]["steps"],
                                   affinity=preferred if expires > time.monotonic() else None, model=req.model,
                                   strategy=key['group_strategy'], key_prefs=key.get('model_price_prefs'),
                                   input_estimate=_input_estimate(req),
                                   output_limit=req.max_tokens or 0, smart_adapt=key.get("smart_adapt") is True,
                                   allowed_apps=allowed, scope=_scope(req),
                                   options=req.extra, requested_effort=req.reasoning_effort)
    except router.GatewayError as exc:
        key["_route"]["steps"].append(dict(account="—",reason=exc.code))
        key["_log_id"] = gateway_db.record_usage(
            captured=key.get("_history"), key_id=key["id"],user_id=key["user_id"],group_id=key["group_id"],account_id=None,
            model=req.model,protocol=req.protocol,endpoint=req.endpoint,is_stream=req.stream,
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


def _reserve(req: proto.CanonicalRequest, key: dict[str, Any], aid: int, request_id: str, output: int = 0,
             *, upstream_model: str | None = None, official_budget: dict | None = None) -> int:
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
        prompt = proto.estimate_tokens(json.dumps(req.messages, ensure_ascii=False))
        if req.tools:
            prompt += proto.estimate_tokens(json.dumps(req.tools, ensure_ascii=False))
    key.setdefault('_price_time', time.time())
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
    gateway_db.reserve_charge(request_id, key, amount)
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
) -> JSONResponse:
    settings = db.load_settings()
    gw = settings.get("gateway") or {}
    timeout_sec = float(gw.get("request_timeout_sec") or 120.0)
    cb_thresh = int(gw.get("circuit_breaker_threshold") or 3)
    cb_cool = int(gw.get("circuit_breaker_cooldown_sec") or 60)

    candidates = await _candidates(req, key_info)
    last_err: Exception | None = None
    req_id = proto.new_req_id()
    last_route = {"account_id": None, "latency_ms":0, "prompt_tokens":0, "completion_tokens":0}
    blocked_accounts: set[int] = set()
    blocked_apps: set[str] = set()

    for member in candidates:
        aid = member["account_id"]
        if aid in blocked_accounts:
            key_info.setdefault("_route", {"steps": []})["steps"].append(
                dict(account=aid, reason="该账户已拒绝该类请求，切换其他账户"))
            continue
        secret = db.get_account_secret(aid)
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
        t0 = time.monotonic()
        pending = False
        official = secret["app"] == db.OPENAI_APP and not dot_route
        official_budget = None
        key_info["_official_usage_snapshot"] = None
        key_info["_official_market"] = member.get("_official_market")
        budget_req = replace(req, max_tokens=native.max_tokens)
        attempt = _attempt_step(aid, native, secret["app"], member)
        key_info.setdefault("_route", {"steps":[]})["steps"].append(attempt)
        if last_route.get("upstream_cost_od"):
            gateway_db.record_usage(
                **last_route, captured=key_info.get("_history"), key_id=key_info["id"], user_id=key_info["user_id"], group_id=key_info["group_id"],
                protocol=req.protocol, endpoint=req.endpoint, model=req.model, is_stream=req.stream,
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
                _reserve(replace(budget_req, max_tokens=native.max_tokens), key_info, aid, req_id,
                         upstream_model=native.model, official_budget=official_budget)
            else:
                _reserve(budget_req, key_info, aid, req_id, upstream_model=native.model)
            pending = True
            activity.change(aid, key_info, 1)
            tracking = True
            if official:
                proxy = _account_proxy(secret, settings) if secret["credential"].get("auth_mode") == "chatgpt_oauth" else None
                try:
                    if proxy:
                        text, tool_calls, finish, usage, reasoning = await openai_provider.complete(
                            native, secret["credential"], timeout_sec, proxy=proxy
                        )
                    else:
                        text, tool_calls, finish, usage, reasoning = await openai_provider.complete(
                            native, secret["credential"], timeout_sec
                        )
                except openai_provider.OpenAIError as exc:
                    raise router.GatewayError(str(exc), status_code=exc.status_code, code=exc.code) from None
            elif dot_route:
                try:
                    text, tool_calls, finish, usage, reasoning = await dot_bridge.complete(
                        aid, native, dot_bridge.wait_timeout(timeout_sec)
                    )
                except dot_bridge.DotError as exc:
                    raise router.GatewayError(str(exc), status_code=exc.status_code, code=exc.code) from None
            elif secret["app"] in db.RELAY_APPS and secret["app"] != "sub2api":
                text, tool_calls, finish, usage, reasoning = await _call_relay_nonstream(secret, native, settings, timeout_sec)
            else:
                chunks: list[str] = []
                reasoning_parts: list[str] = []
                calls = {}
                usage = {"prompt_tokens": 0, "completion_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
                finish = 'stop'
                async for ev in _with_keepalive(_stream_ide_bridge(aid, native),timeout_sec):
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

            if official_budget is not None:
                _validate_official_usage(usage, official_budget)
            limited = official and finish == "length"
            if not limited:
                _validate_result(req,tool_calls,finish)
            elif tool_calls:
                # A partial argument string must never be represented as a completed tool call.
                raise router.GatewayError("OpenAI 工具参数因输出限制而不完整",status_code=422,code="incomplete_response")
            if not limited and not text.strip() and not tool_calls:
                raise router.GatewayError('上游未返回正文或工具调用，本次未扣费', status_code=502, code='upstream_empty')

            latency_ms = int((time.monotonic() - t0) * 1000)
            if not official:
                _fill_missing_usage(usage, req, reasoning + text + (json.dumps(tool_calls) if tool_calls else ''))

            bill = pricing.calculate_request_billing(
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
            router.health_tracker.record_success(aid, latency_ms=latency_ms, ttft_ms=latency_ms)
            router.health_tracker.outcome(aid,_scope(req),ok=True,latency=latency_ms,first=latency_ms,native=native.model)
            key_info["_log_id"] = gateway_db.record_usage(
                endpoint=req.endpoint, is_stream=req.stream, reasoning_effort=req.reasoning_effort,
                native_model=native.model, native_app=secret["app"], native_multiplier=native_mult, request_id=req_id,
                captured=key_info.get("_history"), key_id=key_info["id"],
                user_id=key_info["user_id"],
                group_id=key_info["group_id"],
                account_id=aid,
                protocol=req.protocol,
                model=req.model,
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
            _remember(key_info, aid)
            if req.protocol == "claude":
                body = proto.format_claude_message(req_id, req.model, text, usage, tool_calls=tool_calls, finish_reason=finish)
            elif req.protocol == "gemini":
                body = proto.format_gemini_response(req.model, text, usage, finish_reason=finish,tool_calls=tool_calls)
            elif req.protocol == "openai_responses":
                body = proto.format_openai_responses(req_id, req.model, text, usage, tool_calls=tool_calls,finish_reason=finish)
            elif req.protocol == "openai_responses_compact":
                body = proto.format_openai_responses_compact(req_id, req.model, text, usage)
            elif req.protocol == "plain":
                body = proto.format_plain_response(req_id, req.model, text, usage, cost_od)
            else:
                body = proto.format_openai_chat(req_id, req.model, text, usage, tool_calls=tool_calls, finish_reason=finish,
                                                reasoning_content=reasoning if req.protocol == 'openai' else '')
            key_info["_reply"] = text
            return JSONResponse(body, headers={"X-ODAI-Cost-OD": f"{cost_od:.8f}", "X-ODAI-Protocol": req.protocol})
        except gateway_db.SettlementError as exc:
            if official_budget is not None and not pending:
                last_err = router.GatewayError(str(exc), status_code=exc.status_code,
                                               code="official_reservation_rejected")
                last_route.update(prompt_tokens=0, completion_tokens=0)
                key_info["_route"]["steps"].append(_rejection_step(aid, last_err, model=native.model))
                break
            return JSONResponse(proto.format_protocol_error(req.protocol, str(exc), status_code=exc.status_code),
                                status_code=exc.status_code)
        except (router.GatewayError, httpx.HTTPError) as exc:
            last_err = exc
            last_route["latency_ms"]=int((time.monotonic()-t0)*1000)
            _note_rejection(aid, req, exc)
            held = db.cool_on_error(aid, native.model, exc)
            last_route.update(_failed_usage(req,key_info,aid,native,usage,credits))
            if official and pending:
                _remember_official_failure(key_info, usage)
            key_info["_route"]["steps"].append(_rejection_step(aid,exc,model=native.model))
            if getattr(exc, "code", "") in ("official_usage_unavailable", "official_budget_mismatch"):
                break
            if _terminal(exc) and not held:
                if _app_wide_terminal(exc):
                    blocked_apps.add(secret["app"])
                else:
                    blocked_accounts.add(aid)
                continue
            if not held and not _terminal(exc) and getattr(exc, "code", "") != "local_busy":
                router.health_tracker.outcome(aid,_scope(req),ok=False,threshold=cb_thresh,cooldown=cb_cool,native=native.model)
        finally:
            if tracking:
                activity.change(aid, key_info, -1)
            if pending:
                gateway_db.release_charge(req_id)

    msg = last_err.message if isinstance(last_err, router.GatewayError) else f"所有上游节点请求失败（{type(last_err).__name__ if last_err else 'Unknown'}）"
    status = last_err.status_code if isinstance(last_err, router.GatewayError) else 502
    key_info["_log_id"] = gateway_db.record_usage(
        endpoint=req.endpoint, is_stream=req.stream, reasoning_effort=req.reasoning_effort,
        captured=key_info.get("_history"), key_id=key_info["id"],
        user_id=key_info["user_id"],
        group_id=key_info["group_id"],
        **last_route, price_snapshot=_failure_price_snapshot(key_info),
        protocol=req.protocol,
        model=req.model,
        status_code=status,
        error=msg,
        client_ip=client_ip,
    )
    code = last_err.code if isinstance(last_err, router.GatewayError) else "upstream_error"
    return JSONResponse(proto.format_protocol_error(req.protocol, msg, status_code=status, code=code), status_code=status)


async def _execute_stream(
    req: proto.CanonicalRequest,
    key_info: dict[str, Any],
    client_ip: str,
) -> StreamingResponse | JSONResponse:
    settings = db.load_settings()
    gw = settings.get("gateway") or {}
    timeout_sec = float(gw.get("request_timeout_sec") or 120.0)
    cb_thresh = int(gw.get("circuit_breaker_threshold") or 3)
    cb_cool = int(gw.get("circuit_breaker_cooldown_sec") or 60)
    candidates = await _candidates(req, key_info)
    req_id = proto.new_req_id()

    def _sse_err(err_msg: str, status_code: int, code: str = "gateway_error") -> str:
        metering_failure = code in ("official_usage_unavailable", "official_budget_mismatch")
        if req.protocol == "openai_responses":
            return proto.response_failure(req_id, req.model, err_msg, code=code if metering_failure else "server_error")
        payload = proto.format_protocol_error(req.protocol, err_msg, status_code=status_code,
                                              code=code if metering_failure else "gateway_error")
        return proto.sse_event("error", payload) if req.protocol == "claude" else proto.sse_data(payload)

    early_error = None

    async def _gen() -> AsyncIterator[str]:
        nonlocal early_error
        last_err: Exception | None = None
        last_route = {"account_id": None, "latency_ms":0, "prompt_tokens":0, "completion_tokens":0}
        blocked_accounts: set[int] = set()
        blocked_apps: set[str] = set()
        for member in candidates:
            aid = member["account_id"]
            if aid in blocked_accounts:
                key_info.setdefault("_route", {"steps": []})["steps"].append(
                    dict(account=aid, reason="该账户已拒绝该类请求，切换其他账户"))
                continue
            secret = db.get_account_secret(aid)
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
            t0 = time.monotonic()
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
            if secret["app"] in db.RELAY_APPS and native_stream.verified(aid,native):
                native = replace(native,use_native=True)
                key_info["_route"]["steps"].append(dict(account=aid,reason="原生 "+native_stream.PATHS[req.protocol]))
            attempt = _attempt_step(aid,native,secret["app"],member)
            key_info.setdefault("_route", {"steps":[]})["steps"].append(attempt)
            if last_route.get("upstream_cost_od"):
                gateway_db.record_usage(
                    **last_route, captured=key_info.get("_history"), key_id=key_info["id"], user_id=key_info["user_id"], group_id=key_info["group_id"],
                    protocol=req.protocol, endpoint=req.endpoint, model=req.model, is_stream=req.stream,
                    status_code=getattr(last_err, "status_code", 502),
                    error="上游失败，切换模型变体" if last_route.get("account_id") == aid else "上游失败，切换账户")
            native_mult = _member_multiplier(member, aid, native.model)
            last_route = dict(account_id=aid, native_model=native.model, native_app=secret["app"], native_multiplier=native_mult)
            tracking = False
            credits = None
            chunks: list[str] = []
            reasoning_parts: list[str] = []
            usage = {"prompt_tokens": 0, "completion_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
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
                    reserved_tokens = _reserve(replace(budget_req, max_tokens=native.max_tokens), key_info, aid, req_id,
                                               upstream_model=native.model, official_budget=official_budget)
                else:
                    reserved_tokens = _reserve(budget_req, key_info, aid, req_id, upstream_model=native.model)
                pending = True
                activity.change(aid, key_info, 1)
                tracking = True
                stream_iter = (
                    _stream_dot(aid, native, timeout_sec) if dot_route else
                    _stream_official(native, secret, timeout_sec) if secret["app"] == "openai" else
                    _stream_relay(secret, native, settings, timeout_sec)
                    if secret["app"] in db.RELAY_APPS and (secret["app"] != "sub2api" or native.use_native)
                    else _stream_ide_bridge(aid, native)
                )
                finish = 'stop'
                stream_events = (_with_keepalive(stream_iter, timeout_sec, total_timeout=openai_provider.request_timeout(timeout_sec))
                                 if official else _with_keepalive(stream_iter, timeout_sec))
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
                        reasoning_parts.append(ev['text'])
                        if req.protocol == 'openai':
                            chars += len(ev['text'])
                            if not official and chars > reserved_tokens * 3 and (not native.max_tokens or reserved_tokens < native.max_tokens):
                                reserved_tokens = _reserve(budget_req, key_info, aid, req_id, chars // 3 + 256, upstream_model=native.model)
                            if not started:
                                started = True
                                ttft_ms = int((time.monotonic() - t0) * 1000)
                                for s in proto.stream_start_chunks(req.protocol, req_id, req.model):
                                    yield s
                            yield proto.stream_reasoning_chunk(req_id, req.model, ev['text'])
                        continue
                    if ev['type'] in ('tool_calls', 'delta'):
                        chars += len(ev['text']) if ev['type'] == 'delta' else len(json.dumps(ev['calls']))
                        if not official and chars > reserved_tokens * 3 and (not native.max_tokens or reserved_tokens < native.max_tokens):
                            reserved_tokens = _reserve(budget_req, key_info, aid, req_id, chars // 3 + 256, upstream_model=native.model)
                        if not started:
                            started = True
                            ttft_ms = int((time.monotonic() - t0) * 1000)
                            for s in proto.stream_start_chunks(req.protocol, req_id, req.model):
                                yield s
                        if ev['type'] == 'tool_calls':
                            proto.merge_tool_deltas(calls, ev['calls'])
                            if req.protocol == 'openai':
                                yield proto.sse_data({'id': req_id, 'object': 'chat.completion.chunk', 'created': int(time.time()),
                                    'model': req.model, 'choices': [{'index': 0, 'delta': {'tool_calls': ev['calls']}, 'finish_reason': None}]})
                        else:
                            chunks.append(ev["text"])
                            yield proto.stream_delta_chunk(req.protocol, req_id, req.model, ev["text"])

                if official_budget is not None:
                    _validate_official_usage(usage, official_budget)
                limited = official and finish == "length"
                if not limited:
                    _validate_result(req,list(calls.values()),finish)
                elif calls:
                    raise router.GatewayError("OpenAI 工具参数因输出限制而不完整",status_code=422,code="incomplete_response")
                full_text = "".join(chunks)
                if not limited and not full_text.strip() and not calls:
                    raise router.GatewayError('上游未返回正文或工具调用，本次未扣费', status_code=502, code='upstream_empty')
                latency_ms = int((time.monotonic() - t0) * 1000)
                if not official:
                    _fill_missing_usage(usage, req, ''.join(reasoning_parts) + full_text + (json.dumps(list(calls.values())) if calls else ''))
                bill = pricing.calculate_request_billing(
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
                _record_output(bill, req, full_text, calls, finish)
                bill.setdefault("price_snapshot", {})["route"] = key_info.get("_route")
                cost_od = bill["sale_cost_od"]
                router.health_tracker.record_success(aid, latency_ms=latency_ms, ttft_ms=ttft_ms or latency_ms)
                router.health_tracker.outcome(aid,_scope(req),ok=True,latency=latency_ms,first=ttft_ms or latency_ms,native=native.model)
                key_info["_log_id"] = gateway_db.record_usage(
                    endpoint=req.endpoint, is_stream=req.stream, reasoning_effort=req.reasoning_effort,
                    native_model=native.model, native_app=secret["app"], native_multiplier=native_mult, request_id=req_id,
                    captured=key_info.get("_history"), key_id=key_info["id"],
                    user_id=key_info["user_id"],
                    group_id=key_info["group_id"],
                    account_id=aid,
                    protocol=req.protocol,
                    model=req.model,
                    cost_od=cost_od,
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
                pending = False
                _remember(key_info, aid)
                key_info["_reply"] = full_text
                if limited and not started:
                    # A budget cutoff may spend reasoning tokens without visible text. Open the
                    # protocol lifecycle before its incomplete terminal, without inventing a delta.
                    for chunk in proto.stream_start_chunks(req.protocol, req_id, req.model):
                        yield chunk
                for end_chunk in proto.stream_end_chunks(req.protocol, req_id, req.model, full_text, usage, cost_od,
                                                        tool_calls=list(calls.values()),finish_reason=finish):
                    yield end_chunk
                return
            except (GeneratorExit, asyncio.CancelledError):
                if pending:
                    if official:
                        _remember_official_failure(key_info, usage)
                    gateway_db.record_usage(
                        captured=key_info.get("_history"), key_id=key_info["id"], user_id=key_info["user_id"], group_id=key_info["group_id"],
                        **last_route, **_failed_usage(req,key_info,aid,native,usage,credits),
                        endpoint=req.endpoint, protocol=req.protocol, model=req.model, is_stream=True,
                        latency_ms=int((time.monotonic()-t0)*1000), ttft_ms=ttft_ms, client_ip=client_ip,
                        price_snapshot=_failure_price_snapshot(key_info), status_code=499, error="客户端取消")
                raise
            except gateway_db.SettlementError as exc:
                if official_budget is not None and not pending:
                    last_err = router.GatewayError(str(exc), status_code=exc.status_code,
                                                   code="official_reservation_rejected")
                    last_route.update(prompt_tokens=0, completion_tokens=0)
                    key_info["_route"]["steps"].append(_rejection_step(aid, last_err, model=native.model))
                    break
                yield _sse_err(str(exc), exc.status_code)
                return
            except (router.GatewayError, httpx.HTTPError) as exc:
                last_err = exc
                last_route["latency_ms"]=int((time.monotonic()-t0)*1000)
                _note_rejection(aid, req, exc)
                held = db.cool_on_error(aid, native.model, exc)
                last_route.update(_failed_usage(req,key_info,aid,native,usage,credits))
                if official and pending:
                    _remember_official_failure(key_info, usage)
                key_info["_route"]["steps"].append(_rejection_step(aid,exc,model=native.model))
                if getattr(exc, "code", "") in ("official_usage_unavailable", "official_budget_mismatch"):
                    break
                if _terminal(exc) and not held:
                    if _app_wide_terminal(exc):
                        blocked_apps.add(secret["app"])
                    else:
                        blocked_accounts.add(aid)
                    if not started:
                        continue
                if not held and not _terminal(exc) and getattr(exc, "code", "") != "local_busy":
                    router.health_tracker.outcome(aid,_scope(req),ok=False,threshold=cb_thresh,cooldown=cb_cool,native=native.model)
                if started:
                    status = exc.status_code if isinstance(exc, router.GatewayError) else 502
                    err_msg = exc.message if isinstance(exc, router.GatewayError) else str(exc)
                    key_info["_log_id"] = gateway_db.record_usage(
                        endpoint=req.endpoint, is_stream=req.stream, reasoning_effort=req.reasoning_effort,
                        captured=key_info.get("_history"), key_id=key_info["id"], user_id=key_info["user_id"], group_id=key_info["group_id"],
                        **last_route, protocol=req.protocol, model=req.model, ttft_ms=ttft_ms,
                        price_snapshot=_failure_price_snapshot(key_info), status_code=status, error=err_msg, client_ip=client_ip,
                    )
                    yield _sse_err(err_msg, status, getattr(exc, "code", "gateway_error"))
                    return
            finally:
                if tracking:
                    activity.change(aid, key_info, -1)
                if pending:
                    gateway_db.release_charge(req_id)

        msg = last_err.message if isinstance(last_err, router.GatewayError) else "所有上游节点流式请求失败"
        status = last_err.status_code if isinstance(last_err, router.GatewayError) else 502
        key_info["_log_id"] = gateway_db.record_usage(
            endpoint=req.endpoint, is_stream=req.stream, reasoning_effort=req.reasoning_effort,
            captured=key_info.get("_history"), key_id=key_info["id"], user_id=key_info["user_id"], group_id=key_info["group_id"],
            **last_route, price_snapshot=_failure_price_snapshot(key_info), protocol=req.protocol, model=req.model,
            status_code=status, error=msg, client_ip=client_ip,
        )
        code = last_err.code if isinstance(last_err, router.GatewayError) else "upstream_error"
        early_error = JSONResponse(
            proto.format_protocol_error(req.protocol, msg, status_code=status, code=code),
            status_code=status,
        )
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


async def _handle_models(key_info: dict[str, Any]) -> JSONResponse:
    group = gateway_db.get_group(key_info["group_id"])
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for member in (group or {}).get("members") or []:
        if not member["enabled"]:
            continue
        if member['app'] == 'openai':
            try:
                await asyncio.to_thread(chat.fetch_models_for_account, member['account_id'])
                models = await asyncio.to_thread(pricing.member_catalog, member)
            except chat.ChatError:
                if not await asyncio.to_thread(dot_bridge.is_enabled, member['account_id']):
                    continue
                models = await asyncio.to_thread(pricing.member_catalog, member)
        elif member.get('model_routes'):
            models = pricing.member_catalog(member)
        else:
            try:
                rows = await asyncio.to_thread(chat.fetch_models_for_account, member["account_id"])
                models = registry.catalog(member['app'], rows)
            except Exception:
                continue
        for mid in models:
            if not mid or mid in seen:
                continue
            if not router.model_matches_rules(mid, key_info["group_allowed_models"]):
                continue
            if not router.model_matches_rules(mid, key_info["allowed_models"]):
                continue
            seen.add(mid)
            items.append({"id": mid, "object": "model", "created": int(time.time()), "owned_by": registry.vendor(mid) or 'odai'})
    return JSONResponse({"object": "list", "data": items})


def _effort(body):
    def nested(obj, field):
        return obj.get(field) if isinstance(obj, dict) else None

    value = (body.get("reasoning_effort") or nested(body.get("reasoning"), "effort")
             or nested(body.get("output_config"), "effort")
             or nested(nested(body.get("generationConfig"), "thinkingConfig"), "thinkingLevel"))
    level = str(value or "").lower().strip()
    return level if level in {"none","minimal","low","medium","high","xhigh","max","ultra","adaptive","auto"} else ""


async def dispatch_gateway_request(request: Request, full_path: str) -> JSONResponse | StreamingResponse | None:
    """动态匹配超管配置的统一 API 后缀，分发至四端协议处理器；不匹配时返回 None。"""
    settings = db.load_settings()
    prefix = str((settings.get("gateway") or {}).get("api_prefix") or "/v1").rstrip("/")
    norm_path = "/" + full_path.lstrip("/")
    if not (norm_path == prefix or norm_path.startswith(prefix + "/")):
        return None
    subpath = norm_path[len(prefix):].rstrip("/") or "/"
    method = request.method.upper()
    raw_key = router.extract_api_key(request.headers, request.query_params)
    client_ip = router.extract_client_ip(request.headers, request.client.host if request.client else "")

    # Identify protocol & endpoint
    protocol_hint = "openai"
    if subpath == "/messages":
        protocol_hint = "claude"
    elif _GEMINI_PATH_RE.match(subpath):
        protocol_hint = "gemini"
    elif subpath == "/chat":
        protocol_hint = "plain"

    try:
        if method == "GET" and subpath == "/models":
            key_info = router.validate_gateway_request(raw_key, client_ip=client_ip)
            return await _handle_models(key_info)

        if method != "POST":
            return JSONResponse(
                proto.format_protocol_error(protocol_hint, f"不支持的网关方法或路径：{method} {subpath}", status_code=404),
                status_code=404,
            )

        try:
            body = await request.json()
        except Exception:
            raise router.GatewayError("请求体必须是有效的 JSON", status_code=400, code="invalid_json") from None
        if not isinstance(body, dict):
            raise router.GatewayError("请求体必须是 JSON 对象", status_code=400, code="invalid_json")

        try:
            if subpath == "/chat/completions":
                canonical = proto.parse_openai_chat(body)
            elif subpath == "/responses":
                canonical = proto.parse_openai_responses(body)
            elif subpath == "/responses/compact":
                canonical = proto.parse_openai_responses_compact(body)
            elif subpath == "/messages":
                canonical = proto.parse_claude_messages(body)
            elif subpath == "/chat":
                canonical = proto.parse_plain_chat(body)
            else:
                gm = _GEMINI_PATH_RE.match(subpath)
                if not gm:
                    return JSONResponse(
                        proto.format_protocol_error(protocol_hint, f"未知网关端点：{subpath}", status_code=404),
                        status_code=404,
                    )
                canonical = proto.parse_gemini_generate(gm.group(1), body, stream=(gm.group(2) == "streamGenerateContent"))
            canonical.native_input = native_stream.safe_fields(canonical.protocol,body)
            canonical.endpoint = norm_path
            canonical.reasoning_effort = _effort(body)
            canonical.raw_tools = bool(
                body.get("tools") or body.get("functions") or body.get("tool_choice") is not None
            )
            canonical.model = registry.canonical(canonical.model)
            if canonical.model == dot_bridge.MODEL and (
                body.get("tools") or body.get("functions") or body.get("tool_choice") is not None
            ):
                raise router.GatewayError(
                    "Dot 模型仅支持纯文本对话，不支持工具调用", status_code=400, code="unsupported_request"
                )
            if canonical.max_tokens is not None and (type(canonical.max_tokens) is not int or canonical.max_tokens < 1):
                raise ValueError('输出 Token 上限应为正整数')
            canonical.messages = proto.repair_tool_messages(canonical.messages)
            proto.validate_tools(canonical.messages)
            canonical.extra = registry.reasoning_options(canonical.model, body)
            if "parallel_tool_calls" in body and canonical.tools:
                if type(body["parallel_tool_calls"]) is not bool:
                    raise ValueError("parallel_tool_calls 必须是布尔值")
                canonical.extra["parallel_tool_calls"] = body["parallel_tool_calls"]
        except ValueError as exc:
            raise router.GatewayError(str(exc), status_code=400, code="invalid_request") from None

        key_info = router.validate_gateway_request(raw_key, client_ip=client_ip, model=canonical.model)
        key_info["_ip"] = client_ip
        key_info["_official_unsupported"] = openai_provider.unsupported_options(canonical.protocol, body)
        key_info["_official_unsupported_oauth"] = openai_provider.unsupported_options(
            canonical.protocol, body, auth_mode="chatgpt_oauth"
        )
        key_info["_official_invalid_limit"] = openai_provider.invalid_requested_limit(canonical.protocol, body)
        key_info["_session"] = _session_key(request.headers, key_info, canonical)
        if body.get("previous_response_id") and canonical.protocol == "openai_responses":
            raise router.GatewayError("当前适配器无法恢复 previous_response_id，请提供完整历史", status_code=400, code="unsupported_state")
        execute = _execute_stream if canonical.stream else _execute_nonstream
        response = await execute(canonical, key_info, client_ip)
        return trace_store.attach(response, key_info, body, request)
    except router.GatewayError as exc:
        return JSONResponse(
            proto.format_protocol_error(protocol_hint, exc.message, status_code=exc.status_code, code=exc.code),
            status_code=exc.status_code,
        )
