"""Real model catalog & chat-stream adapters for additional platforms:

- MiniMax Code (minimax_code): agent.minimax.cn/mavis/api/v1/llm/v1 (Anthropic Messages SSE)
- Huawei Cloud CodeArts (codearts): snap-access.cn-north-4.myhuaweicloud.com
  (/v1/model/builtin + heartbeat busy/idle session slot guard + /api/v2/chat/completions OpenAI SSE)
- Baidu DuMate (dumate): www.dumate.cn/api/dumate/app/token/get ->
  dumate-svc.baidu.com/gateway/apis/v1/chat/completions (OpenAI SSE)
- Chaitin MonkeyCode CN/Global (monkeycode / monkeycode_global):
  /api/v1/users/models + /api/v1/users/ohmyagent/api-keys +
  proxy.monkeycode-ai.{com,net}/v1/messages (Anthropic Messages SSE + X-OhMyAgent-Signature)
- ModelScope (modelscope): api-inference.modelscope.cn/v1 (OpenAI SSE with ms-... token)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import httpx
from . import usage as usage_meter

from . import providers, relay_http

_WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)


class ExtraChatError(Exception):
    def __init__(self, message: str, *, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _client(timeout: float, proxy: str | None) -> httpx.Client:
    kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(timeout, connect=min(12.0, timeout)),
        "follow_redirects": True,
        "trust_env": False,
        "event_hooks": relay_http.request_hooks(proxy),
    }
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.Client(**kwargs)


def _to_anthropic_payload(
    model: str,
    messages: list[dict[str, Any]],
    *,
    fallback_system: str | None = None,
    max_tokens: int = 4096,
) -> dict[str, Any]:
    system_parts: list[str] = []
    converted: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        raw_content = msg.get("content")
        if isinstance(raw_content, list):
            text = "\n".join(
                str(p.get("text") or "") for p in raw_content if isinstance(p, dict) and p.get("text")
            )
        else:
            text = str(raw_content or "")
        if role in ("system", "developer"):
            if text.strip():
                system_parts.append(text.strip())
            continue
        ant_role = "assistant" if role == "assistant" else "user"
        if converted and converted[-1]["role"] == ant_role:
            converted[-1]["content"] = f"{converted[-1]['content']}\n{text}"
        else:
            converted.append({"role": ant_role, "content": text or " "})
    if not converted:
        converted = [{"role": "user", "content": "hi"}]
    elif converted[0]["role"] != "user":
        converted.insert(0, {"role": "user", "content": " "})

    body: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "stream": True,
        "messages": converted,
    }
    system_text = "\n\n".join(system_parts).strip() or (fallback_system or "")
    if system_text:
        body["system"] = system_text
    return body


def _stream_anthropic_sse(
    resp: httpx.Response,
    label: str,
) -> Iterator[dict[str, Any]]:
    usage: dict[str, Any] = {}
    ended = False
    for raw_line in resp.iter_lines():
        if not raw_line:
            continue
        line = raw_line.strip()
        if not line or line.startswith(":") or line.startswith("event:"):
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
        if not line or line == "[DONE]":
            continue
        try:
            data = json.loads(line)
        except ValueError:
            raise ExtraChatError("上游流数据损坏") from None
        if not isinstance(data, dict):
            continue
        ev_type = data.get("type")
        if ev_type == "error":
            err = data.get("error")
            msg = err.get("message") if isinstance(err, dict) else str(err or data)
            raise ExtraChatError(f"{label} 错误：{msg[:240]}")
        if ev_type == "message_stop":
            ended = True
        if ev_type == "message_start":
            u = (data.get("message") or {}).get("usage")
            if isinstance(u, dict):
                usage_meter.merge(usage, u)
        elif ev_type == "message_delta":
            u = data.get("usage")
            if isinstance(u, dict):
                usage_meter.merge(usage, u)
        elif ev_type == "content_block_delta":
            delta = data.get("delta") or {}
            if not isinstance(delta, dict):
                continue
            dtype = delta.get("type")
            if dtype == "thinking_delta":
                text = delta.get("thinking")
                if isinstance(text, str) and text:
                    yield {"type": "reasoning", "text": text}
            elif dtype == "text_delta":
                text = delta.get("text")
                if isinstance(text, str) and text:
                    yield {"type": "delta", "text": text}
    if not ended:
        raise ExtraChatError("缺少 message_stop，上游提前断开")
    extracted = usage_meter.extract(usage)
    yield {
        "type": "usage", "tokens": extracted["prompt_tokens"] + extracted["completion_tokens"],
        **extracted,
    }


def _stream_openai_sse(
    resp: httpx.Response,
    label: str,
) -> Iterator[dict[str, Any]]:
    ended = False
    usage: dict[str, Any] = {}
    for raw_line in resp.iter_lines():
        if not raw_line:
            continue
        line = raw_line.strip()
        if not line or line.startswith(":") or line.startswith("event:"):
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
        if not line:
            continue
        if line == "[DONE]":
            ended = True
            break
        try:
            data = json.loads(line)
        except ValueError:
            raise ExtraChatError("上游流数据损坏") from None
        if not isinstance(data, dict):
            continue
        if data.get("error"):
            err = data.get("error")
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise ExtraChatError(f"{label} 错误：{msg[:240]}")
        if isinstance(data.get("usage"), dict):
            usage_meter.merge(usage,data["usage"])
        for choice in data.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            ended |= bool(choice.get("finish_reason"))
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                continue
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                yield {"type": "reasoning", "text": reasoning}
            content = delta.get("content")
            if isinstance(content, str) and content:
                yield {"type": "delta", "text": content}
    if not ended:
        raise ExtraChatError("上游流缺少结束标记")
    extracted = usage_meter.extract(usage)
    total = int(usage.get("total_tokens") or (extracted["prompt_tokens"] + extracted["completion_tokens"]))
    yield {
        "type": "usage",
        "tokens": total,
        **extracted,
        "credits": usage.get("credits"),
    }


# ---------------------------------------------------------------------------
# 1. MiniMax Code (minimax_code)
# ---------------------------------------------------------------------------

_MINIMAX_LLM_BASE = "https://agent.minimax.cn/mavis/api/v1/llm/v1"
_MINIMAX_BUILTIN_MODELS: tuple[dict[str, Any], ...] = (
    {"id": "MiniMax-M4", "name": "MiniMax-M4", "context_length": 400000, "is_reasoning": True},
    {"id": "MiniMax-M3.1-Flash", "name": "MiniMax-M3.1-Flash", "context_length": 512000, "is_reasoning": True},
    {"id": "MiniMax-M3", "name": "MiniMax-M3", "context_length": 512000, "is_reasoning": True},
    {"id": "MiniMax-M2.5", "name": "MiniMax-M2.5", "context_length": 204800, "is_reasoning": True},
)


def _minimax_token(
    credential: dict[str, Any],
    proxy: str | None,
    patch_fn: Callable[[dict[str, Any], dict[str, Any] | None], None] | None,
) -> str:
    tok_ctx = providers._PROXY.set(proxy)
    try:
        token, cred_patch, prof_patch = providers._minimax_ensure_token(credential)
    except providers.ProviderError as exc:
        raise ExtraChatError(exc.message, status_code=401 if exc.result == "AUTH_EXPIRED" else 502) from None
    finally:
        providers._PROXY.reset(tok_ctx)
    if (cred_patch or prof_patch) and patch_fn:
        patch_fn(cred_patch or {}, prof_patch)
    return token


def minimax_models(
    credential: dict[str, Any],
    proxy: str | None,
    patch_fn: Callable[[dict[str, Any], dict[str, Any] | None], None] | None = None,
) -> list[dict[str, Any]]:
    token = _minimax_token(credential, proxy, patch_fn)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": _WEB_UA,
        **(credential.get("headers") or {}),
    }
    live_models: list[dict[str, Any]] = []
    builtin_by_id = {m["id"]: m for m in _MINIMAX_BUILTIN_MODELS}
    try:
        with _client(20.0, proxy) as client:
            resp = client.get(f"{_MINIMAX_LLM_BASE}/models", headers=headers)
        if resp.status_code == 401:
            raise ExtraChatError("MiniMax Code 令牌已失效，请重新一键登录", status_code=401)
        if resp.is_success:
            data = resp.json()
            rows = data.get("data") if isinstance(data, dict) else None
            if isinstance(rows, list):
                for item in rows:
                    if not isinstance(item, dict):
                        continue
                    mid = str(item.get("id") or "").strip()
                    if not mid:
                        continue
                    base = builtin_by_id.get(mid, {})
                    live_models.append({
                        "id": mid,
                        "name": str(item.get("display_name") or item.get("name") or mid).strip(),
                        "max_output_tokens": item.get("max_output_tokens") or item.get("maxOutputTokens"),
                        "shared_context_tokens": item.get("max_total_tokens") or item.get("maxTotalTokens"),
                        "context_length": item.get("context_length") or base.get("context_length"),
                        "is_reasoning": True,
                    })
    except ExtraChatError:
        raise
    except Exception:
        pass
    return live_models if live_models else [dict(m) for m in _MINIMAX_BUILTIN_MODELS]


def minimax_chat_stream(
    credential: dict[str, Any],
    proxy: str | None,
    model: str,
    messages: list[dict[str, Any]],
    patch_fn: Callable[[dict[str, Any], dict[str, Any] | None], None] | None = None,
    *, max_tokens: int | None = None,
) -> Iterator[dict[str, Any]]:
    token = _minimax_token(credential, proxy, patch_fn)
    headers = {
        "Authorization": f"Bearer {token}",
        "x-api-key": token,
        "anthropic-version": "2023-06-01",
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": _WEB_UA,
        **(credential.get("headers") or {}),
    }
    body = _to_anthropic_payload(model, messages, max_tokens=max_tokens or 2048)
    url = f"{_MINIMAX_LLM_BASE}/messages"
    try:
        with _client(180.0, proxy) as client:
            yield {"type": "request"}
            with client.stream("POST", url, headers=headers, json=body) as resp:
                if resp.status_code >= 400:
                    raw = resp.read().decode("utf-8", "replace")
                    if resp.status_code == 401:
                        raise ExtraChatError("MiniMax Code 令牌已失效，请重新一键登录", status_code=401)
                    raise ExtraChatError(f"MiniMax Code 返回 HTTP {resp.status_code}：{raw[:220]}")
                yield {"type": "connected"}
                yield from _stream_anthropic_sse(resp, "MiniMax Code")
    except ExtraChatError:
        raise
    except httpx.HTTPError as exc:
        raise ExtraChatError(f"MiniMax Code 网络请求失败（{type(exc).__name__}）") from None


# ---------------------------------------------------------------------------
# 2. Huawei Cloud CodeArts (codearts)
# ---------------------------------------------------------------------------

_CODEARTS_HOST = "snap-access.cn-north-4.myhuaweicloud.com"
_CODEARTS_BASE = f"https://{_CODEARTS_HOST}"
_CODEARTS_CLIENT_HEADERS = {
    "ide-name": "CodeArts Agent",
    "ide-version": "1.109.5",
    "plugin-name": "snap_vscode",
    "plugin-version": "26.11.200",
}


def _codearts_signed_headers(
    method: str,
    url: str,
    body_bytes: bytes,
    credential: dict[str, Any],
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    base: dict[str, str] = {
        "Host": _CODEARTS_HOST,
        "Accept": "application/json",
        "x-snap-traceid": str(uuid.uuid4()),
        **_CODEARTS_CLIENT_HEADERS,
        **(credential.get("headers") or {}),
    }
    if body_bytes:
        base["Content-Type"] = "application/json"
    if extra:
        base.update(extra)
    try:
        return providers._codearts_sign_headers(method, url, base, body_bytes, credential)
    except providers.ProviderError as exc:
        raise ExtraChatError(exc.message, status_code=401) from None


def codearts_models(credential: dict[str, Any], proxy: str | None) -> list[dict[str, Any]]:
    url = f"{_CODEARTS_BASE}/v1/model/builtin"
    headers = _codearts_signed_headers("GET", url, b"", credential)
    try:
        with _client(25.0, proxy) as client:
            resp = client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        raise ExtraChatError(f"CodeArts 获取模型列表失败（{type(exc).__name__}）") from None
    if resp.status_code in (401, 403):
        raise ExtraChatError(f"CodeArts 鉴权失败（HTTP {resp.status_code}），请更新 AK/SK", status_code=401)
    if not resp.is_success:
        raise ExtraChatError(f"CodeArts 模型接口返回 HTTP {resp.status_code}：{resp.text[:200]}")
    try:
        payload = resp.json()
    except ValueError:
        raise ExtraChatError("CodeArts 模型接口返回非 JSON") from None
    rows = None
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        for candidate in (
            payload.get("builtinModels"),
            payload.get("models"),
            payload.get("data"),
            (payload.get("data") or {}).get("builtinModels") if isinstance(payload.get("data"), dict) else None,
            (payload.get("data") or {}).get("models") if isinstance(payload.get("data"), dict) else None,
            payload.get("result"),
        ):
            if isinstance(candidate, list):
                rows = candidate
                break
    models: list[dict[str, Any]] = []
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        mid = str(
            item.get("id") or item.get("model_id") or item.get("model") or item.get("modelId") or item.get("name") or ""
        ).strip()
        name = str(item.get("model_name") or item.get("name") or mid).strip()
        if not mid or mid.lower() == "speed" or name == "智速模式":
            continue
        mult = None
        credit = item.get("credit")
        if isinstance(credit, list) and credit and isinstance(credit[0], dict):
            ratio_disp = str(credit[0].get("ratio_display") or "").rstrip("xX").strip()
            try:
                mult = float(ratio_disp)
            except ValueError:
                pass
        elif isinstance(item.get("rate"), (int, float)):
            mult = float(item["rate"])
        models.append(
            {
                "id": mid,
                "name": name,
                "multiplier": mult,
                "max_output_tokens": item.get("max_output_tokens") or item.get("maxOutputTokens"),
                "shared_context_tokens": item.get("max_total_tokens") or item.get("maxTotalTokens"),
                "context_length": item.get("context_window") or item.get("context_length") or item.get("contextLength"),
                "is_reasoning": bool(item.get("supports_reasoning") or item.get("supportsReasoning")),
            }
        )
    if not models:
        raise ExtraChatError("CodeArts 未返回可用模型清单")
    return models


def _codearts_heartbeat(
    client: httpx.Client,
    credential: dict[str, Any],
    session_id: str,
    status: str,
) -> bool:
    url = f"{_CODEARTS_BASE}/snap-manager/v1/chat-session/heartbeat?status={status}"
    headers = _codearts_signed_headers(
        "PUT", url, b"", credential, extra={"user-session-id": session_id}
    )
    try:
        resp = client.put(url, headers=headers)
        return resp.is_success
    except Exception:
        return False


def codearts_chat_stream(
    credential: dict[str, Any],
    proxy: str | None,
    model: str,
    messages: list[dict[str, Any]],
    *, max_tokens: int | None = None,
) -> Iterator[dict[str, Any]]:
    session_id = uuid.uuid4().hex
    affinity_seed = json.dumps(messages[:2], ensure_ascii=False, sort_keys=True)
    affinity = hashlib.sha256(affinity_seed.encode("utf-8")).hexdigest()[:32]
    body_obj = {
        "model": model,
        "messages": messages,
        "stream": True,
        "max_tokens": max_tokens or 2048,
    }
    body_bytes = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    url = f"{_CODEARTS_BASE}/api/v2/chat/completions"

    acquired = False
    try:
        with _client(180.0, proxy) as client:
            acquired = _codearts_heartbeat(client, credential, session_id, "busy")
            extra: dict[str, str] = {
                "Accept": "text/event-stream",
                "x-session-affinity": affinity,
            }
            if acquired:
                extra["user-session-id"] = session_id
            headers = _codearts_signed_headers("POST", url, body_bytes, credential, extra=extra)
            try:
                yield {"type": "request"}
                with client.stream("POST", url, headers=headers, content=body_bytes) as resp:
                    if resp.status_code >= 400:
                        raw = resp.read().decode("utf-8", "replace")
                        if resp.status_code in (401, 403):
                            raise ExtraChatError(
                                f"CodeArts 鉴权失败（HTTP {resp.status_code}），请检查 AK/SK", status_code=401
                            )
                        raise ExtraChatError(f"CodeArts 返回 HTTP {resp.status_code}：{raw[:220]}")
                    yield {"type": "connected"}
                    yield from _stream_openai_sse(resp, "CodeArts")
            finally:
                if acquired:
                    _codearts_heartbeat(client, credential, session_id, "idle")
    except ExtraChatError:
        raise
    except httpx.HTTPError as exc:
        raise ExtraChatError(f"CodeArts 网络请求失败（{type(exc).__name__}）") from None


# ---------------------------------------------------------------------------
# 3. Baidu DuMate (dumate)
# ---------------------------------------------------------------------------

_DUMATE_TOKEN_URL = "https://www.dumate.cn/api/dumate/app/token/get"
_DUMATE_CHAT_URL = "https://dumate-svc.baidu.com/gateway/apis/v1/chat/completions"
_DUMATE_TOKEN_LOCK = threading.Lock()
_DUMATE_TOKEN_CACHE: dict[str, tuple[str, float]] = {}

_DUMATE_MODELS: tuple[dict[str, Any], ...] = (
    {"id": "deepseek-v41-flash", "name": "DeepSeek-V4.1-Flash", "context_length": 1000000, "is_reasoning": True},
    {"id": "deepseek-v4-pro", "name": "DeepSeek-V4-Pro", "context_length": 1000000, "is_reasoning": True},
    {"id": "glm-54", "name": "GLM-5.4", "context_length": 1000000, "is_reasoning": True},
    {"id": "glm-53", "name": "GLM-5.3", "context_length": 1000000, "is_reasoning": True},
    {"id": "glm-53-flash", "name": "GLM-5.3-Flash", "context_length": 1000000, "is_reasoning": True},
    {"id": "kimi-k31", "name": "Kimi-K3.1", "context_length": 1048576, "is_reasoning": True},
    {"id": "kimi-k3", "name": "Kimi-K3", "context_length": 1048576, "is_reasoning": True},
    {"id": "minimax-m4", "name": "MiniMax-M4", "context_length": 1000000, "is_reasoning": True},
    {"id": "qwen4-max", "name": "Qwen4-Max", "context_length": 983000, "is_reasoning": True},
    {"id": "qwen3.8-max", "name": "Qwen3.8-Max", "context_length": 983000, "is_reasoning": True},
    {"id": "qwen38-flash", "name": "Qwen3.8-Flash", "context_length": 983000},
    {"id": "ernie-v55-flash-preview", "name": "ERNIE-5.5-Flash", "context_length": 1024000},
    {"id": "doubao-seed-2-0-pro", "name": "Doubao-Seed-2.0-Pro", "context_length": 200000},
    {"id": "gpt-6-sol", "name": "GPT-6-Sol", "context_length": 1050000},
    {"id": "model-text", "name": "DuMate Auto (Text)", "context_length": 1000000},
    {"id": "dm-auto-model/text.L0", "name": "DuMate Auto L0", "context_length": 1000000},
)


def _dumate_app_token(credential: dict[str, Any], proxy: str | None, *, force: bool = False) -> str:
    cookie = str(credential.get("cookie") or "").strip()
    if not cookie:
        raise ExtraChatError("百度搭子凭据缺少 Cookie", status_code=401)
    cache_key = hashlib.sha256(cookie.encode("utf-8")).hexdigest()[:24]
    now = time.time()
    if not force:
        with _DUMATE_TOKEN_LOCK:
            cached = _DUMATE_TOKEN_CACHE.get(cache_key)
            if cached and cached[1] - 60 > now:
                return cached[0]
    headers = {
        "Cookie": cookie,
        "Accept": "application/json",
        "Referer": "https://www.dumate.cn/",
        "Origin": "https://www.dumate.cn",
        "User-Agent": _WEB_UA,
        **(credential.get("headers") or {}),
    }
    csrf = str(credential.get("csrftoken") or "").strip()
    if csrf:
        headers["x-bce-csrftoken"] = csrf
    try:
        with _client(20.0, proxy) as client:
            resp = client.get(_DUMATE_TOKEN_URL, headers=headers)
    except httpx.HTTPError as exc:
        raise ExtraChatError(f"百度搭子换取网关令牌失败（{type(exc).__name__}）") from None
    if resp.status_code in (401, 403):
        raise ExtraChatError("百度搭子 Cookie 已失效，请重新获取", status_code=401)
    try:
        body = resp.json()
    except ValueError:
        raise ExtraChatError(f"百度搭子换票返回非 JSON（HTTP {resp.status_code}）") from None
    result = body.get("result") if isinstance(body, dict) and isinstance(body.get("result"), dict) else body
    token = str((result or {}).get("token") or "").strip() if isinstance(result, dict) else ""
    if not token:
        msg = str((body or {}).get("message") or (body or {}).get("msg") or "Cookie 可能已过期") if isinstance(body, dict) else ""
        raise ExtraChatError(f"百度搭子换票失败：{msg}", status_code=401)
    exp = now + 1500
    exp_raw = (result or {}).get("expired_at") if isinstance(result, dict) else None
    if isinstance(exp_raw, (int, float)) and exp_raw > now:
        exp = float(exp_raw)
    with _DUMATE_TOKEN_LOCK:
        _DUMATE_TOKEN_CACHE[cache_key] = (token, exp)
    return token


def dumate_models(credential: dict[str, Any], proxy: str | None) -> list[dict[str, Any]]:
    # Validate cookie/token works before advertising models
    _dumate_app_token(credential, proxy)
    return [dict(m) for m in _DUMATE_MODELS]


def dumate_chat_stream(
    credential: dict[str, Any],
    proxy: str | None,
    model: str,
    messages: list[dict[str, Any]],
    *, max_tokens: int | None = None,
) -> Iterator[dict[str, Any]]:
    body = {
        "model": model,
        "messages": messages,
        "stream": True,
        "max_tokens": max_tokens or 2048,
    }
    for attempt in range(2):
        token = _dumate_app_token(credential, proxy, force=attempt > 0)
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
            "X-Dumate-Client-Type": "web",
            "X-Dumate-Account-Id": "global",
            "User-Agent": _WEB_UA,
        }
        try:
            with _client(180.0, proxy) as client:
                if attempt == 0:
                    yield {"type": "request"}
                with client.stream("POST", _DUMATE_CHAT_URL, headers=headers, json=body) as resp:
                    if resp.status_code == 401 and attempt == 0:
                        continue
                    if resp.status_code >= 400:
                        raw = resp.read().decode("utf-8", "replace")
                        if resp.status_code in (401, 403):
                            raise ExtraChatError("百度搭子鉴权失败，请更新 Cookie", status_code=401)
                        raise ExtraChatError(f"百度搭子返回 HTTP {resp.status_code}：{raw[:220]}")
                    yield {"type": "connected"}
                    yield from _stream_openai_sse(resp, "百度搭子")
                    return
        except ExtraChatError:
            raise
        except httpx.HTTPError as exc:
            raise ExtraChatError(f"百度搭子网络请求失败（{type(exc).__name__}）") from None


# ---------------------------------------------------------------------------
# 4. Chaitin MonkeyCode CN / Global (monkeycode / monkeycode_global)
# ---------------------------------------------------------------------------

_MONKEYCODE_FALLBACK_MODELS: tuple[dict[str, Any], ...] = (
    {"id": "deepseek-flash", "name": "DeepSeek-V4.1-Flash", "context_length": 1048576},
    {"id": "deepseek-v4-flash", "name": "DeepSeek-V4-Flash", "context_length": 1048576},
    {"id": "deepseek-v4-pro", "name": "DeepSeek-V4-Pro", "context_length": 1048576},
    {"id": "glm-5", "name": "GLM-5"},
)


def _monkeycode_bases(app: str) -> tuple[str, str]:
    if app == "monkeycode_global":
        return "https://monkeycode-ai.net", "https://proxy.monkeycode-ai.net/v1"
    return "https://monkeycode-ai.com", "https://proxy.monkeycode-ai.com/v1"


def _monkeycode_cookie_headers(app: str, credential: dict[str, Any]) -> dict[str, str]:
    platform_base, _ = _monkeycode_bases(app)
    cookie = str(credential.get("cookie") or "").strip()
    if not cookie:
        raise ExtraChatError("MonkeyCode 凭据缺少会话 Cookie", status_code=401)
    if "=" not in cookie:
        cookie = f"monkeycode_ai_session={cookie}"
    return {
        "Cookie": cookie,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Referer": f"{platform_base}/",
        "Origin": platform_base,
        "User-Agent": _WEB_UA,
        **(credential.get("headers") or {}),
    }


def _monkeycode_pretty_name(raw_model: str) -> str:
    if not raw_model:
        return ""
    tier = ""
    base = raw_model
    if "/" in raw_model:
        prefix, base = raw_model.split("/", 1)
        if prefix.startswith("monkeycode-"):
            tier = " · 每日额度"
    brands = {
        "glm": "GLM",
        "qwen": "Qwen",
        "deepseek": "DeepSeek",
        "kimi": "Kimi",
        "minimax": "MiniMax",
        "hy": "HY",
        "gpt": "GPT",
        "claude": "Claude",
    }
    low = base.lower()
    for k, v in brands.items():
        if low.startswith(k):
            base = v + base[len(k):]
            break
    return f"{base}{tier}"


def monkeycode_models(app: str, credential: dict[str, Any], proxy: str | None) -> list[dict[str, Any]]:
    platform_base, _ = _monkeycode_bases(app)
    headers = _monkeycode_cookie_headers(app, credential)
    try:
        with _client(20.0, proxy) as client:
            resp = client.get(f"{platform_base}/api/v1/users/models", headers=headers)
        if resp.status_code in (401, 403):
            raise ExtraChatError("MonkeyCode 会话已失效，请重新获取 Cookie", status_code=401)
        if resp.is_success:
            body = resp.json()
            rows = body.get("data") if isinstance(body, dict) else body
            if isinstance(rows, dict):
                rows = rows.get("models") or rows.get("list") or []
            models: list[dict[str, Any]] = []
            for item in rows or []:
                if not isinstance(item, dict) or item.get("is_hidden") is True:
                    continue
                mid = str(item.get("id") or item.get("model") or "").strip()
                raw_name = str(item.get("model") or item.get("name") or mid).strip()
                if not mid:
                    continue
                models.append(
                    {
                        "id": mid,
                        "name": _monkeycode_pretty_name(raw_name) or mid,
                        "max_output_tokens": item.get("max_output_tokens") or item.get("maxOutputTokens"),
                        "shared_context_tokens": item.get("max_total_tokens") or item.get("maxTotalTokens"),
                        "context_length": item.get("context_limit") or item.get("context_length"),
                        "is_reasoning": bool(item.get("thinking_enabled")),
                    }
                )
            if models:
                return models
    except ExtraChatError:
        raise
    except Exception:
        pass
    return [dict(m) for m in _MONKEYCODE_FALLBACK_MODELS]


def _monkeycode_ensure_gateway_key(
    app: str,
    credential: dict[str, Any],
    proxy: str | None,
    patch_fn: Callable[[dict[str, Any], dict[str, Any] | None], None] | None,
) -> tuple[str, str]:
    api_key = str(credential.get("api_key") or "").strip()
    signing_secret = str(credential.get("signing_secret") or "").strip()
    if api_key and signing_secret:
        return api_key, signing_secret
    platform_base, _ = _monkeycode_bases(app)
    headers = _monkeycode_cookie_headers(app, credential)
    try:
        with _client(25.0, proxy) as client:
            resp = client.post(
                f"{platform_base}/api/v1/users/ohmyagent/api-keys",
                headers=headers,
                json={},
            )
    except httpx.HTTPError as exc:
        raise ExtraChatError(f"MonkeyCode 兑换对话密钥失败（{type(exc).__name__}）") from None
    if resp.status_code in (401, 403):
        raise ExtraChatError("MonkeyCode 会话已失效，无法兑换对话密钥", status_code=401)
    try:
        body = resp.json()
    except ValueError:
        raise ExtraChatError(f"MonkeyCode 兑换密钥返回非 JSON（HTTP {resp.status_code}）") from None
    data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body
    api_key = str((data or {}).get("api_key") or "").strip() if isinstance(data, dict) else ""
    signing_secret = str((data or {}).get("signing_secret") or "").strip() if isinstance(data, dict) else ""
    if not api_key or not signing_secret:
        raise ExtraChatError("MonkeyCode 未返回 api_key / signing_secret，请确认账户已开通对话权限")
    if patch_fn:
        patch_fn({"api_key": api_key, "signing_secret": signing_secret}, None)
    return api_key, signing_secret


def monkeycode_chat_stream(
    app: str,
    credential: dict[str, Any],
    proxy: str | None,
    model: str,
    messages: list[dict[str, Any]],
    patch_fn: Callable[[dict[str, Any], dict[str, Any] | None], None] | None = None,
    *, max_tokens: int | None = None,
) -> Iterator[dict[str, Any]]:
    api_key, signing_secret = _monkeycode_ensure_gateway_key(app, credential, proxy, patch_fn)
    _, gateway_base = _monkeycode_bases(app)
    body = _to_anthropic_payload(
        model, messages, fallback_system="You are a helpful assistant.", max_tokens=max_tokens or 2048
    )
    prompt = str(body.get("system") or "")
    sig = "v1=" + hmac.new(signing_secret.encode("utf-8"), prompt.encode("utf-8"), hashlib.sha256).hexdigest()
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "X-OhMyAgent-Signature": sig,
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": _WEB_UA,
    }
    url = f"{gateway_base}/messages"
    try:
        with _client(180.0, proxy) as client:
            yield {"type": "request"}
            with client.stream("POST", url, headers=headers, json=body) as resp:
                if resp.status_code >= 400:
                    raw = resp.read().decode("utf-8", "replace")
                    if resp.status_code in (401, 403):
                        raise ExtraChatError(
                            f"MonkeyCode 网关鉴权拒绝（HTTP {resp.status_code}）：{raw[:180]}", status_code=401
                        )
                    raise ExtraChatError(f"MonkeyCode 返回 HTTP {resp.status_code}：{raw[:220]}")
                yield {"type": "connected"}
                yield from _stream_anthropic_sse(resp, "MonkeyCode")
    except ExtraChatError:
        raise
    except httpx.HTTPError as exc:
        raise ExtraChatError(f"MonkeyCode 网络请求失败（{type(exc).__name__}）") from None


# ---------------------------------------------------------------------------
# 5. ModelScope (modelscope) — API-Inference OpenAI-compatible endpoint
# ---------------------------------------------------------------------------

_MODELSCOPE_API_BASE = "https://api-inference.modelscope.cn/v1"


def _modelscope_api_key(credential: dict[str, Any]) -> str:
    key = str(credential.get("api_key") or credential.get("token") or "").strip()
    if not key:
        raise ExtraChatError(
            "魔搭社区对话需要 API-Inference 令牌（ms-...），请在编辑账户凭据 JSON 中补充 api_key（可与 Cookie 共存）",
            status_code=400,
        )
    return key


def modelscope_models(credential: dict[str, Any], proxy: str | None) -> list[dict[str, Any]]:
    key = _modelscope_api_key(credential)
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": _WEB_UA,
    }
    try:
        with _client(20.0, proxy) as client:
            resp = client.get(f"{_MODELSCOPE_API_BASE}/models", headers=headers)
    except httpx.HTTPError as exc:
        raise ExtraChatError(f"魔搭获取模型列表失败（{type(exc).__name__}）") from None
    if resp.status_code in (401, 403):
        raise ExtraChatError("魔搭 API-Inference 令牌无效或已过期", status_code=401)
    if not resp.is_success:
        raise ExtraChatError(f"魔搭模型接口返回 HTTP {resp.status_code}：{resp.text[:200]}")
    try:
        data = resp.json()
    except ValueError:
        raise ExtraChatError("魔搭模型接口返回非 JSON") from None
    rows = data.get("data") if isinstance(data, dict) else None
    models: list[dict[str, Any]] = []
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        short_name = mid.split("/", 1)[-1] if "/" in mid else mid
        models.append({"id": mid, "name": short_name})
    if not models:
        raise ExtraChatError("魔搭未返回可用模型")
    return models


def modelscope_chat_stream(
    credential: dict[str, Any],
    proxy: str | None,
    model: str,
    messages: list[dict[str, Any]],
    *, max_tokens: int | None = None,
) -> Iterator[dict[str, Any]]:
    key = _modelscope_api_key(credential)
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": _WEB_UA,
    }
    body = {
        "model": model,
        "messages": messages,
        "stream": True,
        "max_tokens": max_tokens or 2048,
    }
    url = f"{_MODELSCOPE_API_BASE}/chat/completions"
    try:
        with _client(180.0, proxy) as client:
            yield {"type": "request"}
            with client.stream("POST", url, headers=headers, json=body) as resp:
                if resp.status_code >= 400:
                    raw = resp.read().decode("utf-8", "replace")
                    if resp.status_code in (401, 403):
                        raise ExtraChatError("魔搭 API-Inference 令牌无效或已过期", status_code=401)
                    raise ExtraChatError(f"魔搭返回 HTTP {resp.status_code}：{raw[:220]}")
                yield {"type": "connected"}
                yield from _stream_openai_sse(resp, "魔搭")
    except ExtraChatError:
        raise
    except httpx.HTTPError as exc:
        raise ExtraChatError(f"魔搭网络请求失败（{type(exc).__name__}）") from None
