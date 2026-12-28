"""OpenAI Platform project-key transport. No subscriber credentials or configurable origin."""
from __future__ import annotations

import asyncio
import json
import math
import re
import uuid
from urllib.parse import urlencode

import httpx

from . import openai_subscription, relay_http, usage as usage_meter

ORIGIN = "https://api.openai.com/v1"
CHATGPT_ORIGIN = openai_subscription.CODEX_ORIGIN
FIXED_ORIGINS = frozenset(("api.openai.com", "chatgpt.com"))
DEFAULT_OUTPUT_TOKENS = 2048
MAX_OUTPUT_TOKENS = 8192
# The shared gateway reservation expires after 20 minutes. Do not keep an
# official generation in flight for longer than half that window.
MAX_REQUEST_SECONDS = 600.0
_OAUTH_EXCLUDED_MODEL = re.compile(
    r"(?:^|[-_/])(?:image|audio|realtime|transcribe|tts|embedding|embed|moderation|sora|dall-?e|whisper)(?:$|[-_.])",
    re.IGNORECASE,
)


class OpenAIError(Exception):
    def __init__(self, message, status_code=502, code="upstream_error", upstream_code=""):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.upstream_code = upstream_code


def _auth_mode(credential):
    return "chatgpt_oauth" if isinstance(credential, dict) and credential.get("auth_mode") == "chatgpt_oauth" else "api_key"


def _client_proxy(credential, proxy):
    return proxy or None


def _sync_client(timeout, proxy=None):
    kwargs = dict(timeout=httpx.Timeout(timeout, connect=min(timeout, 10)), trust_env=False,
                  follow_redirects=False, verify=True,
                  event_hooks=relay_http.request_hooks(
                      proxy, allowed_hosts=FIXED_ORIGINS, validate_proxy_dns=False))
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.Client(**kwargs)


def _async_client(timeout, proxy=None):
    kwargs = dict(timeout=httpx.Timeout(timeout, connect=min(timeout, 10)), trust_env=False,
                  follow_redirects=False, verify=True,
                  event_hooks=relay_http.request_hooks(
                      proxy, asynchronous=True, allowed_hosts=FIXED_ORIGINS,
                      validate_proxy_dns=False))
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.AsyncClient(**kwargs)


def _printable_token(value, *, label, max_len=32768):
    if (not isinstance(value, str) or not value or len(value) > max_len or not value.isascii()
            or not all(33 <= ord(c) <= 126 for c in value)):
        raise OpenAIError(f"OpenAI 订阅凭据缺少有效的 {label}", 401, "invalid_upstream_credential")
    return value


def _codex_session(credential):
    account_id = str((credential or {}).get("account_id") or "")
    installation_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "odai:codex-installation:" + account_id))
    session_id = str(uuid.uuid4())
    thread_id = str(uuid.uuid4())
    return {
        "installation_id": installation_id,
        "session_id": session_id,
        "thread_id": thread_id,
        "window_id": str(uuid.uuid4()),
    }


def _oauth_headers(credential, stream=False, session=None):
    token = _printable_token(credential.get("access_token"), label="access_token")
    account_id = _printable_token(credential.get("account_id"), label="chatgpt_account_id", max_len=256)
    if any(ch.isspace() for ch in account_id):
        raise OpenAIError("OpenAI 订阅账号标识无效", 401, "invalid_upstream_credential")
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "text/event-stream" if stream else "application/json",
        "User-Agent": openai_subscription.USER_AGENT,
        "Originator": openai_subscription.ORIGINATOR,
        "Version": openai_subscription.CLIENT_VERSION,
        "OpenAI-Beta": "responses=experimental",
        "chatgpt-account-id": account_id,
    }
    if session:
        headers.update({
            "session-id": session["session_id"],
            "thread-id": session["thread_id"],
            "x-client-request-id": session["thread_id"],
            "x-codex-installation-id": session["installation_id"],
            "x-codex-window-id": session["window_id"],
        })
    return headers


def _headers(credential, stream=False, session=None):
    if _auth_mode(credential) == "chatgpt_oauth":
        return _oauth_headers(credential, stream, session)
    key = credential.get("api_key") if isinstance(credential, dict) else None
    if not isinstance(key, str) or not key.startswith("sk-") or key.startswith("sk-admin-") or not key.isascii() or not all(33 <= ord(c) <= 126 for c in key):
        raise OpenAIError("需要 OpenAI 项目 API Key", 401, "invalid_upstream_credential")
    return {"Authorization": "Bearer " + key, "Accept": "text/event-stream" if stream else "application/json"}


def _origin(credential):
    return CHATGPT_ORIGIN if _auth_mode(credential) == "chatgpt_oauth" else ORIGIN


_SAFE_AUTH_CODES = frozenset({
    "token_expired", "token_revoked", "token_invalidated", "invalid_token", "unauthorized",
    "refresh_token_expired", "refresh_token_reused", "refresh_token_invalidated",
    "account_deactivated", "invalid_api_key",
})


def _safe_auth_code(resp, raw=None):
    try:
        if raw is None:
            raw = resp.content
        if not isinstance(raw, (bytes, bytearray)):
            return ""
        if len(raw) > 16384:
            raw = raw[:16384]
        data = json.loads(bytes(raw))
    except (ValueError, UnicodeError, TypeError, AttributeError):
        return ""
    candidates = []
    if isinstance(data, dict):
        for container in (data.get("error"), data.get("detail"), data.get("data")):
            if isinstance(container, dict):
                candidates.extend((container.get("code"), container.get("type"), container.get("error_code")))
            elif isinstance(container, str):
                candidates.append(container)
        candidates.extend((data.get("code"), data.get("error_code"), data.get("reason")))
    for value in candidates:
        if not isinstance(value, str):
            continue
        code = value.strip().lower()
        if code in _SAFE_AUTH_CODES:
            return code
    return ""


def _status(resp, raw=None):
    if resp.is_success:
        return
    status = resp.status_code
    if resp.is_redirect:
        raise OpenAIError("OpenAI 官方端点返回重定向，已拒绝跟随", 502)
    # Error bodies can contain sensitive request text or partially echoed credentials.
    code = {401: "upstream_auth", 403: "upstream_permission", 429: "upstream_throttled"}.get(status)
    upstream_code = ""
    if status == 401:
        upstream_code = _safe_auth_code(resp, raw)
        message = "OpenAI 官方接口返回 HTTP 401"
        if upstream_code:
            message += f"（{upstream_code}）"
        raise OpenAIError(message, status, code, upstream_code=upstream_code)
    if status == 429:
        try:
            if resp.json()["error"].get("code") == "insufficient_quota":
                code = "upstream_quota"
        except (ValueError, KeyError, TypeError, AttributeError, httpx.ResponseNotRead):
            pass
    raise OpenAIError(f"OpenAI 官方接口返回 HTTP {status}", status if 400 <= status <= 599 else 502,
                      code or ("upstream_retryable" if status >= 500 else "upstream_request_error"))


def _json_obj(resp):
    try:
        data = resp.json()
    except (ValueError, UnicodeError):
        raise OpenAIError("OpenAI 返回的不是有效 JSON") from None
    if not isinstance(data, dict) or data.get("error"):
        raise OpenAIError("OpenAI 返回了错误或无效对象")
    return data


IMAGE_TEST_MODEL = "gpt-image-2"


IMAGE_TEST_MODELS = {
    "gpt-image-1": "GPT Image 1",
    "gpt-image-1.5": "GPT Image 1.5",
    "gpt-image-2": "GPT Image 2",
    "gpt-image-2.5-flare": "GPT Image 2.5 Flare",
    "gpt-image-2.5-sunburst": "GPT Image 2.5 Sunburst",
    "gpt-image-2.6-flare": "GPT Image 2.6 Flare",
    "gpt-image-2.6-sunburst": "GPT Image 2.6 Sunburst",
}


def _image_trace_label(trace):
    if trace.get("request_id"):
        return "Request ID " + trace["request_id"]
    if trace.get("cf_ray"):
        return "Ray ID " + trace["cf_ray"]
    return ""


def _image_error(data, trace, status=502):
    import re
    if not isinstance(data, dict):
        data = {}
    error = data.get("error") or data.get("detail") or data
    if isinstance(error, str):
        error = {"message": error}
    if not isinstance(error, dict):
        error = {}
    for key in ("code", "type", "param"):
        value = error.get(key)
        if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_.]{0,60}", value):
            trace["upstream_" + key] = value
    message = error.get("message")
    # Only retain known diagnostic templates. Other errors may echo the prompt or secrets.
    if isinstance(message, str) and re.fullmatch(
            r"Forbidden|Unauthorized|Not Found|Access denied|Too Many Requests|"
            r"Tool choice \x27image_generation\x27 not found in \x27tools\x27 parameter[.]?|"
            r"Country, region, or territory not supported", message, re.I):
        trace["upstream_message"] = message
    kind = {401: "upstream_auth", 403: "upstream_permission", 429: "upstream_throttled"}.get(status, "upstream_error")
    if status == 429 and trace.get("upstream_code") == "insufficient_quota":
        kind = "upstream_quota"
    reason = trace.get("upstream_message") or trace.get("upstream_code") or "未提供可安全展示的原因"
    if status == 403:
        reason = "上游拒绝图片请求 · " + reason
    elif trace.get("upstream_param") == "tool_choice":
        reason = "上游未识别指定的生图工具 · " + reason
    rid = _image_trace_label(trace)
    raise OpenAIError(f"生图失败（HTTP {status}）{reason}" + (f" · {rid}" if rid else ""), status, kind)


def generate_test_image(credential, prompt, proxy, model=IMAGE_TEST_MODEL, *, diagnostics=None, plan_type=None, size="1024x1024", quality="low"):
    import re
    trace = diagnostics if diagnostics is not None else {}
    if model not in IMAGE_TEST_MODELS:
        raise OpenAIError("未知的生图测试型号", 400)
    import base64
    if not proxy:
        raise OpenAIError("生图测试需要绑定有效代理", 503, "proxy_unavailable")
    if _auth_mode(credential) != "chatgpt_oauth":
        raise OpenAIError("请选择 ChatGPT 订阅账户", 400)
    effective_plan = str(
        plan_type if plan_type is not None else credential.get("plan_type") or ""
    ).strip().lower()
    if effective_plan == "free":
        trace["image_model"] = "auto"
        from . import openai_web_image
        try:
            return openai_web_image.generate_image(
                credential, prompt, proxy, diagnostics=trace
            )
        except openai_web_image.WebImageError as exc:
            raise OpenAIError(exc.message, exc.status_code, exc.code) from None
    bridge = model == "gpt-image-1"
    path = "/responses" if bridge else "/images/generations"
    trace.update(size=size, quality=quality)
    options = {"model": model, "size": size, "quality": quality, "output_format": "png"}
    headers = _headers(credential, bridge)
    if not bridge:
        headers.pop("OpenAI-Beta", None)
    body = {**options, "prompt": prompt}
    if bridge:
        body = {"model": "gpt-5.6-luna", "store": False, "stream": True,
                "instructions": "Use the image generation tool with the exact user prompt.",
                "input": [{"type": "message", "role": "user",
                           "content": [{"type": "input_text", "text": prompt}]}],
                "tools": [{"type": "image_generation", "action": "generate", **options}],
                "tool_choice": {"type": "image_generation"}}
    try:
        with _sync_client(120, proxy) as client:
            with client.stream("POST", CHATGPT_ORIGIN + path,
                               headers=headers, json=body) as response:
                trace["upstream_status"] = response.status_code
                for header, key in (("x-request-id", "request_id"), ("openai-request-id", "request_id"),
                                    ("request-id", "request_id"), ("cf-ray", "cf_ray")):
                    value = response.headers.get(header, "")
                    if re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
                        trace.setdefault(key, value)
                if response.status_code >= 400:
                    raw = next(response.iter_bytes(chunk_size=8192), b"")
                    try:
                        data = json.loads(raw)
                    except (ValueError, RecursionError):
                        data = {}
                    _image_error(data, trace, response.status_code)
                _status(response)
                raw = bytearray()
                for chunk in response.iter_bytes():
                    if len(raw) + len(chunk) > (64 if bridge else 28) * 1024 * 1024:
                        raise OpenAIError("图片响应过大")
                    raw.extend(chunk)
    except httpx.HTTPError:
        raise OpenAIError("生图代理链路请求失败", 502) from None
    try:
        if bridge:
            encoded = None
            completed = False
            for line in raw.splitlines():
                if not line.startswith(b"data:") or line[5:].strip() in (b"", b"[DONE]"):
                    continue
                event = json.loads(line[5:])
                if event.get("type") in ("error", "response.failed", "response.incomplete"):
                    _image_error(event.get("response") or event, trace)
                if event.get("type") == "response.completed":
                    completed = True
                    items = event["response"].get("output", [])
                elif event.get("type") == "response.output_item.done":
                    items = [event["item"]]
                else:
                    continue
                for item in items:
                    if item.get("type") == "image_generation_call" and item.get("result"):
                        encoded = item["result"]
            if not completed or not encoded:
                reason = "上游响应已结束，但没有返回图片" if completed else "生图响应流未完整结束"
                trace["image_result"] = "no_image" if completed else "incomplete"
                raise OpenAIError((reason + " " + _image_trace_label(trace)).strip())
        else:
            payload = json.loads(raw)
            if isinstance(payload, dict) and payload.get("error"):
                _image_error(payload, trace)
            encoded = payload["data"][0]["b64_json"]
            actual = payload.get("model", model)
            if isinstance(actual, str) and actual in IMAGE_TEST_MODELS:
                trace["image_model"] = actual
            u = payload.get("usage")
            if isinstance(u, dict):
                inputs = u.get("input_tokens_details") or {}
                if isinstance(inputs, dict) and not inputs.get("image_tokens"):
                    trace["image_usage"] = {k: v for k, v in (
                        ("input_tokens", u.get("input_tokens")), ("output_tokens", u.get("output_tokens")),
                        ("cached_tokens", inputs.get("cached_tokens", 0))) if type(v) is int}
        png = base64.b64decode(encoded, validate=True)
        if not png.startswith(b"\x89PNG\r\n\x1a\n") or not png.endswith(b"IEND\xaeB\x60\x82"):
            raise ValueError
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        raise OpenAIError("上游未返回有效的 PNG 图片") from None
    return encoded


def _excluded_subscription_model(model_id):
    lowered = model_id.strip().lower()
    if lowered.startswith("codex-auto-"):
        return True
    return bool(_OAUTH_EXCLUDED_MODEL.search(lowered))


def _subscription_models(data):
    rows = data.get("models")
    if rows is None:
        rows = data.get("data")
    if not isinstance(rows, list):
        raise OpenAIError("OpenAI 模型目录格式不正确")
    out = []
    seen = set()
    for item in rows:
        if not isinstance(item, dict):
            continue
        hidden = item.get("visibility") in ("hide", "none")
        if not hidden and item.get("supported_in_api") is False:
            continue
        model_id = item.get("slug") or item.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        model_id = model_id.strip()
        if len(model_id) > 200 or (not hidden and _excluded_subscription_model(model_id)) or model_id in seen:
            continue
        seen.add(model_id)
        row = {"id": model_id, "name": str(item.get("display_name") or item.get("name") or model_id).strip() or model_id}
        if hidden:
            row["upstream_hidden"] = True
        declared = item.get("supported_reasoning_levels")
        if isinstance(declared, list):
            levels = []
            for entry in declared:
                value = entry.get("effort") if isinstance(entry, dict) else entry
                if isinstance(value, str) and re.fullmatch(r"[a-z0-9_-]{1,20}", value) and value not in levels:
                    levels.append(value)
            if levels:
                default = item.get("default_reasoning_level")
                row["reasoning_cap"] = {"levels": levels, "default": default if default in levels else None,
                                        "switch": "none" in levels}
        context = item.get("context_window") or item.get("max_context_window")
        if type(context) is int and context > 0:
            row["context_length"] = context
        maximum = item.get("max_output_tokens")
        if type(maximum) is int and maximum > 0:
            row["max_output_tokens"] = maximum
        out.append(row)
    return out


def _subscription_image_quota(client, credential):
    """Read the web-side image generation allowance without consuming it."""
    try:
        response = client.post(
            "https://chatgpt.com/backend-api/conversation/init",
            headers=_headers(credential),
            json={"gizmo_id": None, "requested_default_model": None,
                  "conversation_id": None, "timezone_offset_min": -480,
                  "system_hints": ["picture_v2"]},
        )
        if response.status_code != 200:
            return None
        data = response.json()
    except (httpx.HTTPError, ValueError, TypeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("limits_progress"), list):
        return None
    features = [item for item in data["limits_progress"] if isinstance(item, dict)]
    if not features:
        return None
    for item in features:
        if item.get("feature_name") != "image_gen":
            continue
        remaining = item.get("remaining")
        if type(remaining) is not int or remaining < 0 or remaining > 1_000_000:
            return None
        result = {"image_gen_remaining": remaining}
        reset = item.get("reset_after")
        if isinstance(reset, str) and 0 < len(reset) <= 64:
            result["image_gen_reset_after"] = reset
        return result
    return {"image_gen_remaining": 0}


def subscription_usage(credential, proxy=None):
    import math
    if _auth_mode(credential) != "chatgpt_oauth":
        return {}
    with _sync_client(10, proxy) as client:
        response = client.get("https://chatgpt.com/backend-api/wham/usage",
                              headers=_headers(credential))
        _status(response)
        data = _json_obj(response)
        image_quota = _subscription_image_quota(client, credential)
    credits = data.get("credits") or {}
    result = {}
    if image_quota is not None:
        result.update(image_quota)
    if credits.get("unlimited") is True:
        result["unlimited"] = True
    raw = credits.get("balance")
    if type(raw) in (int, float, str):
        try:
            amount = float(raw)
            if math.isfinite(amount):
                result["credit_balance"] = amount
        except ValueError:
            pass
    limits = data.get("rate_limit") or {}
    windows = []
    for field in ("primary_window", "secondary_window"):
        window = limits.get(field)
        if not isinstance(window, dict):
            continue
        used = window.get("used_percent")
        seconds = window.get("limit_window_seconds")
        if type(used) not in (int, float) or not 0 <= used <= 100:
            continue
        if field == "primary_window":
            result["remaining_percent"] = 100 - used
        if type(seconds) is not int or seconds <= 0:
            continue
        entry = {"seconds": seconds, "remaining": 100 - used}
        if type(window.get("reset_at")) is int and 0 < window["reset_at"] < 100000000000:
            entry["reset_at"] = window["reset_at"]
        windows.append(entry)
    if windows:
        result.setdefault("remaining_percent", windows[0]["remaining"])
        result["window_seconds"] = windows[0]["seconds"]
        result["windows"] = sorted(windows, key=lambda row: row["seconds"])
    return result


def list_models(credential, proxy=None):
    oauth = _auth_mode(credential) == "chatgpt_oauth"
    try:
        client_proxy = _client_proxy(credential, proxy)
        with (_sync_client(20.0, client_proxy) if client_proxy else _sync_client(20.0)) as client:
            if oauth:
                url = CHATGPT_ORIGIN + "/models?" + urlencode(
                    {"client_version": openai_subscription.CLIENT_VERSION}
                )
                resp = client.get(url, headers=_headers(credential))
            else:
                resp = client.get(ORIGIN + "/models", headers=_headers(credential))
            _status(resp, resp.content)
            payload = _json_obj(resp)
    except httpx.HTTPError:
        raise OpenAIError("无法连接 OpenAI 模型目录", 502, "upstream_retryable") from None
    if oauth:
        return _subscription_models(payload)
    data = payload.get("data")
    if not isinstance(data, list):
        raise OpenAIError("OpenAI 模型目录格式不正确")
    ids = dict.fromkeys(item["id"] for item in data if isinstance(item, dict)
                        and isinstance(item.get("id"), str) and item["id"].strip())
    return [{"id": key, "name": key} for key in ids]


def _unsupported():
    return OpenAIError("此官方接入仅支持无状态文本和函数工具；请使用支持的请求格式", 400, "unsupported_request")


def invalid_requested_limit(protocol, body):
    fields = {"openai": ("max_completion_tokens", "max_tokens"),
              "openai_responses": ("max_output_tokens", "max_tokens")}.get(protocol, ())
    return any(body.get(field) is not None and
               (type(body[field]) is not int or body[field] <= 0) for field in fields)


def output_limit(requested):
    if requested is None:
        return DEFAULT_OUTPUT_TOKENS
    if type(requested) is not int or requested <= 0:
        raise OpenAIError("输出 Token 上限应为正整数", 400, "invalid_output_limit")
    return min(requested, MAX_OUTPUT_TOKENS)


def request_timeout(configured):
    return min(max(configured, 1.0), MAX_REQUEST_SECONDS) if math.isfinite(configured) else MAX_REQUEST_SECONDS


def generation_budget(req, auth_mode="api_key"):
    """Conservative pre-quote for the supported text/function subset, not tokenization."""
    _, payload = _request(req, req.stream, auth_mode=auth_mode)
    turns = payload.get("messages", payload.get("input"))
    try:
        wire_bytes = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                                    allow_nan=False).encode("utf-8"))
    except (ValueError, TypeError):
        raise _unsupported() from None
    input_quote = wire_bytes + 128 + (16 * len(turns) if isinstance(turns, list) else 16)
    input_quote += 32 * len(payload.get("tools") or [])
    return input_quote, payload.get("max_completion_tokens", payload.get("max_output_tokens"))


def _oauth_messages_supported(messages):
    if not isinstance(messages, list) or not messages:
        return False
    for message in messages:
        if not isinstance(message, dict):
            return False
        role = message.get("role")
        if role not in ("system", "developer", "user", "assistant", "tool"):
            return False
        content = message.get("content")
        if content is not None:
            if isinstance(content, str):
                pass
            elif isinstance(content, list):
                if any(not isinstance(part, dict) or part.get("type") not in ("text", "input_text", "output_text")
                       or not isinstance(part.get("text"), str) for part in content):
                    return False
            else:
                return False
        if message.get("audio") is not None:
            return False
        calls = message.get("tool_calls")
        if calls is not None:
            if not isinstance(calls, list) or any(
                not isinstance(call, dict) or call.get("type", "function") != "function"
                or not isinstance(call.get("id"), str) or not call["id"]
                or not isinstance(call.get("function"), dict)
                or not isinstance(call["function"].get("name"), str)
                or not call["function"]["name"]
                or not isinstance(call["function"].get("arguments"), str)
                for call in calls
            ):
                return False
        if role == "tool" and not isinstance(message.get("tool_call_id"), str):
            return False
    return True


def _oauth_responses_input_supported(body):
    instructions = body.get("instructions")
    if instructions is not None and not isinstance(instructions, str):
        return False
    inp = body.get("input")
    if isinstance(inp, str):
        return True
    if not isinstance(inp, list):
        return False
    for item in inp:
        if not isinstance(item, dict):
            return False
        kind = item.get("type", "message")
        if kind not in ("message", "function_call", "function_call_output") or "id" in item:
            return False
        if kind == "function_call":
            if not all(isinstance(item.get(key), str) and item[key] for key in ("call_id", "name")):
                return False
            if not isinstance(item.get("arguments"), str):
                return False
            continue
        if kind == "function_call_output":
            if not isinstance(item.get("call_id"), str) or not isinstance(item.get("output"), str):
                return False
            continue
        if item.get("role") not in (None, "system", "developer", "user", "assistant"):
            return False
        content = item.get("content")
        if content is not None:
            if isinstance(content, str):
                continue
            if not isinstance(content, list):
                return False
            if any(not isinstance(part, dict) or part.get("type") not in ("input_text", "output_text", "text")
                   or not isinstance(part.get("text"), str) for part in content):
                return False
    return True


def unsupported_options(protocol, body, auth_mode="api_key"):
    """Inspect raw fields before the cross-provider parser can discard their semantics."""
    oauth = auth_mode == "chatgpt_oauth"
    common = {"model","stream","temperature","top_p","tools","tool_choice","parallel_tool_calls","store"}
    if body.get("store") is not None and body.get("store") is not False:
        return True
    if oauth and any(body.get(k) is not None for k in ("temperature", "top_p")):
        return True
    if protocol == "openai":
        allowed = common | {"messages","max_tokens","max_completion_tokens","stop","reasoning_effort","n","stream_options"}
        so = body.get("stream_options")
        if set(body) - allowed or body.get("n",1) != 1 or (
                so is not None and (not isinstance(so,dict) or set(so) - {"include_usage"})):
            return True
        if oauth and (body.get("stop") not in (None, "", []) or not _oauth_messages_supported(body.get("messages"))):
            return True
        return False
    if protocol == "openai_responses":
        if body.get("include") not in (None, [], ["reasoning.encrypted_content"]):
            return True
        allowed = common | {"include","input","instructions","max_output_tokens","max_tokens","reasoning","text","previous_response_id"}
        r = body.get("reasoning")
        if set(body) - allowed or body.get("previous_response_id") or (
                r is not None and (not isinstance(r,dict) or set(r) - {"effort"})):
            return True
        if oauth and (body.get("text") is not None or not _oauth_responses_input_supported(body)):
            return True
        return False
    return True


def _content_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for part in value:
            if (not isinstance(part, dict) or part.get("type") not in ("text", "input_text", "output_text")
                    or not isinstance(part.get("text"), str)):
                raise _unsupported()
            parts.append(part["text"])
        return "\n".join(parts)
    raise _unsupported()


def _subscription_request(req, session=None):
    if req.protocol not in ("openai", "openai_responses"):
        raise _unsupported()
    session = session or _codex_session({})
    instructions = []
    items = []
    for message in req.messages or []:
        if not isinstance(message, dict):
            raise _unsupported()
        role = message.get("role")
        if role in ("system", "developer"):
            text = _content_text(message.get("content"))
            if text.strip():
                instructions.append(text)
            continue
        if role == "user":
            text = _content_text(message.get("content"))
            if text:
                items.append({"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]})
            continue
        if role == "assistant":
            text = _content_text(message.get("content"))
            if text:
                items.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]})
            calls = message.get("tool_calls") or []
            if not isinstance(calls, list):
                raise _unsupported()
            for call in calls:
                if not isinstance(call, dict) or call.get("type", "function") != "function":
                    raise _unsupported()
                fn = call.get("function")
                if (not isinstance(fn, dict) or not isinstance(call.get("id"), str) or not call["id"]
                        or not isinstance(fn.get("name"), str) or not fn["name"]
                        or not isinstance(fn.get("arguments"), str)):
                    raise _unsupported()
                items.append({"type": "function_call", "call_id": call["id"],
                              "name": fn["name"], "arguments": fn["arguments"]})
            continue
        if role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id:
                raise _unsupported()
            items.append({"type": "function_call_output", "call_id": call_id,
                          "output": _content_text(message.get("content"))})
            continue
        raise _unsupported()
    if not items:
        raise _unsupported()
    data = {
        "model": req.model,
        "input": items,
        "instructions": "\n\n".join(instructions),
        "stream": True,
        "store": False,
        "max_output_tokens": output_limit(req.max_tokens),
        "prompt_cache_key": session["session_id"],
        "client_metadata": {
            "x-codex-installation-id": session["installation_id"],
            "originator": openai_subscription.ORIGINATOR,
            "session_id": session["session_id"],
            "thread_id": session["thread_id"],
            "x-codex-window-id": session["window_id"],
        },
    }
    tools = []
    for tool in req.tools or []:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            raise _unsupported()
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = fn.get("name")
        if not isinstance(name, str) or not name.strip():
            raise _unsupported()
        parameters = fn.get("parameters") or {"type": "object", "properties": {}}
        if not isinstance(parameters, dict):
            raise _unsupported()
        item = {"type": "function", "name": name.strip(), "parameters": parameters}
        if isinstance(fn.get("description"), str) and fn["description"]:
            item["description"] = fn["description"]
        if isinstance(fn.get("strict"), bool):
            item["strict"] = fn["strict"]
        tools.append(item)
    data["tools"] = tools
    if req.tool_choice is not None:
        choice = req.tool_choice
        if isinstance(choice, str):
            if choice not in ("auto", "none", "required"):
                raise _unsupported()
            data["tool_choice"] = choice
        elif isinstance(choice, dict) and choice.get("type") == "function":
            fn = choice.get("function") if isinstance(choice.get("function"), dict) else {}
            name = fn.get("name") or choice.get("name")
            if not isinstance(name, str) or not name.strip():
                raise _unsupported()
            data["tool_choice"] = {"type": "function", "name": name.strip()}
        else:
            raise _unsupported()
    else:
        data["tool_choice"] = "auto"
    data.setdefault("parallel_tool_calls", False)
    extra = req.extra if isinstance(req.extra, dict) else {}
    if isinstance(extra.get("parallel_tool_calls"), bool):
        data["parallel_tool_calls"] = extra["parallel_tool_calls"]
    effort = extra.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip():
        data["reasoning"] = {"effort": effort.strip()}
    if "reasoning" in data or (req.native_input or {}).get("include") == ["reasoning.encrypted_content"]:
        data["include"] = ["reasoning.encrypted_content"]
    return "/responses", data


def _request(req, stream, auth_mode="api_key", session=None):
    if auth_mode == "chatgpt_oauth":
        return _subscription_request(req, session=session)
    maximum = output_limit(req.max_tokens)
    if req.protocol == "openai_responses":
        src = req.native_input or {}
        if "input" not in src:
            raise _unsupported()
        data = {k: src[k] for k in ("input","instructions","tools","tool_choice","temperature",
                                     "top_p","parallel_tool_calls","text","reasoning","include") if k in src}
        if any(not isinstance(t, dict) or t.get("type") != "function" for t in data.get("tools") or []):
            raise _unsupported()
        inp = data["input"]
        if isinstance(inp, list):
            for item in inp:
                if not isinstance(item, dict) or item.get("type", "message") not in ("message","function_call","function_call_output"):
                    raise _unsupported()
                if item.get("type") == "function_call_output" and not isinstance(item.get("output"), str):
                    raise _unsupported()
                if item.get("type") == "function_call" and not isinstance(item.get("arguments"), str):
                    raise _unsupported()
                content = item.get("content")
                if content is not None and not isinstance(content, (str, list)):
                    raise _unsupported()
                for part in content if isinstance(content, list) else []:
                    if (not isinstance(part, dict) or part.get("type") not in ("input_text", "output_text") or
                            not isinstance(part.get("text"), str)):
                        raise _unsupported()
                if "id" in item:  # References to stored items are not portable between ODAI users/projects.
                    raise _unsupported()
        elif not isinstance(inp, str):
            raise _unsupported()
        data.update(model=req.model, stream=stream, store=False, max_output_tokens=maximum)
        return "/responses", data
    if req.protocol != "openai":
        raise _unsupported()
    data = req.to_openai_body(force_stream=stream)
    for msg in data.get("messages") or []:
        if not isinstance(msg,dict):
            raise _unsupported()
        content = msg.get("content")
        if msg.get("audio") is not None or (content is not None and not isinstance(content, (str, list))):
            raise _unsupported()
        if isinstance(content,list) and any(not isinstance(p,dict) or p.get("type")!="text" or
                                            not isinstance(p.get("text"), str) for p in content):
            raise _unsupported()
    if any(not isinstance(t,dict) or t.get("type")!="function" for t in data.get("tools") or []):
        raise _unsupported()
    data.pop("max_tokens", None)
    data["max_completion_tokens"] = maximum
    data["store"] = False
    return "/chat/completions", data


class UsageCounts(dict):
    """Preserve absent-vs-reported zero without adding billing kwargs."""
    def __init__(self, raw):
        super().__init__(usage_meter.extract(raw))
        raw = raw if isinstance(raw, dict) else {}
        def valid(value):
            return type(value) is int and value >= 0
        self.sources = {
            "prompt_tokens": "reported" if any(valid(raw.get(k)) for k in ("input_tokens", "prompt_tokens")) else "not_reported",
            "completion_tokens": "reported" if any(valid(raw.get(k)) for k in ("output_tokens", "completion_tokens")) else "not_reported",
            "cache_read_tokens": "reported" if any(isinstance(raw.get(k),dict) and valid(raw[k].get("cached_tokens"))
                    for k in ("input_tokens_details", "prompt_tokens_details")) else "not_reported",
        }


def _response_result(data):
    status = data.get("status")
    reason = (data.get("incomplete_details") or {}).get("reason") if isinstance(data.get("incomplete_details"), dict) else None
    limited = status == "incomplete" and reason == "max_output_tokens"
    if status != "completed" and not limited:
        raise OpenAIError("OpenAI 响应未完成", 422 if status == "incomplete" else 502, "incomplete_response")
    if not isinstance(data.get("output"), list):
        raise OpenAIError("OpenAI 响应缺少输出列表")
    parts, calls = [], []
    for item in data["output"]:
        if not isinstance(item, dict):
            raise OpenAIError("OpenAI 响应项格式错误")
        if item.get("type") == "message":
            for part in item.get("content") or []:
                if not isinstance(part, dict):
                    raise OpenAIError("OpenAI 输出文本格式错误")
                if part.get("type") == "refusal":
                    raise OpenAIError("OpenAI 拒绝此请求", 422, "upstream_refusal")
                if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                    parts.append(part["text"])
        elif item.get("type") == "function_call":
            if limited or item.get("status") in ("incomplete", "in_progress"):
                raise OpenAIError("OpenAI 工具参数因输出限制而不完整", 422, "incomplete_response")
            if not all(isinstance(item.get(k), str) for k in ("call_id","name","arguments")):
                raise OpenAIError("OpenAI 函数调用格式错误")
            calls.append({"id": item["call_id"], "type": "function",
                          "function": {"name": item["name"], "arguments": item["arguments"]}})
    finish = "length" if limited else "tool_calls" if calls else "stop"
    return "".join(parts), calls or None, finish, UsageCounts(data.get("usage")), ""


def _chat_result(data):
    choices = data.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise OpenAIError("OpenAI Chat 缺少有效选项")
    choice = choices[0]
    msg = choice.get("message")
    if not isinstance(msg,dict) or choice.get("finish_reason") not in ("stop","tool_calls","length","content_filter"):
        raise OpenAIError("OpenAI Chat 缺少有效终态")
    if msg.get("refusal") or choice["finish_reason"] == "content_filter":
        raise OpenAIError("OpenAI 拒绝此请求", 422, "upstream_refusal")
    if msg.get("content") is not None and not isinstance(msg["content"], str):
        raise OpenAIError("OpenAI Chat 内容格式错误")
    calls = msg.get("tool_calls")
    if calls is not None and (not isinstance(calls,list) or any(not isinstance(c,dict) for c in calls)):
        raise OpenAIError("OpenAI Chat 函数调用格式错误")
    return msg.get("content") or "", calls, choice["finish_reason"], UsageCounts(data.get("usage")), ""


async def _complete_from_sse(resp):
    decoder = _Decoder(True)
    parts = []
    calls = []
    usage = UsageCounts({})
    finish = None
    async for line in resp.aiter_lines():
        if line.startswith("data:") and line[5:].strip():
            raw = line[5:].strip()
            for event in decoder.events(raw):
                if event["type"] == "delta":
                    parts.append(event["text"])
                elif event["type"] == "tool_calls":
                    calls.extend({k: v for k, v in call.items() if k != "index"} for call in event["calls"])
                elif event["type"] == "usage":
                    usage = event["usage"]
            if decoder.ended:
                break
    for event in decoder.finish_events():
        if event["type"] == "finish":
            finish = event["reason"]
        elif event["type"] == "usage":
            usage = event["usage"]
    return "".join(parts), calls or None, finish, usage, ""


def _accept_event_stream(resp, oauth):
    # Codex subscriptions sometimes omit Content-Type on successful SSE.
    # Keep the decoder's event, completion and usage validation mandatory.
    mime = resp.headers.get("content-type", "").partition(";")[0].strip().lower()
    return mime == "text/event-stream" or (oauth and not mime and resp.status_code == 200)


async def complete(req, credential, timeout, proxy=None):
    oauth = _auth_mode(credential) == "chatgpt_oauth"
    if oauth:
        session = _codex_session(credential)
        path, data = _request(req, True, auth_mode="chatgpt_oauth", session=session)
        client_proxy = _client_proxy(credential, proxy)
        try:
            async def run():
                async with (_async_client(timeout, client_proxy) if client_proxy else _async_client(timeout)) as client:
                    async with client.stream("POST", _origin(credential) + path,
                                             headers=_headers(credential, True, session), json=data) as resp:
                        if not resp.is_success:
                            raw = await resp.aread()
                            _status(resp, raw)
                        if not _accept_event_stream(resp, oauth):
                            raise OpenAIError("OpenAI 未返回事件流")
                        return await _complete_from_sse(resp)
            return await asyncio.wait_for(run(), timeout=request_timeout(timeout))
        except TimeoutError:
            raise OpenAIError("OpenAI 总响应时间超限，上游用量待核对", 504, "official_usage_unavailable") from None
        except httpx.HTTPError:
            raise OpenAIError("OpenAI 官方接口连接失败", 502, "upstream_retryable") from None
    path, data = _request(req, False)
    try:
        async with (_async_client(timeout, proxy) if proxy else _async_client(timeout)) as client:
            resp = await asyncio.wait_for(client.post(ORIGIN + path, headers=_headers(credential), json=data),
                                          timeout=request_timeout(timeout))
            _status(resp)
            body = _json_obj(resp)
            return _response_result(body) if path == "/responses" else _chat_result(body)
    except TimeoutError:
        raise OpenAIError("OpenAI 总响应时间超限，上游用量待核对", 504, "official_usage_unavailable") from None
    except httpx.HTTPError:
        raise OpenAIError("OpenAI 官方接口连接失败", 502, "upstream_retryable") from None


def _frame(raw):
    try:
        data = json.loads(raw)
    except ValueError:
        raise OpenAIError("OpenAI 流数据不是有效 JSON") from None
    if not isinstance(data,dict) or data.get("error") or data.get("type") in ("error","response.failed"):
        raise OpenAIError("OpenAI 流返回错误")
    return data


class _Decoder:
    def __init__(self, responses):
        self.responses = responses
        self.emitted_text = []
        self.finish = None
        self.ended = False
        self.reported = {}

    def events(self, raw):
        if raw == "[DONE]":
            if self.responses or self.finish is None:
                raise OpenAIError("OpenAI 流缺少终态", 502, "upstream_interrupted")
            self.ended = True
            return
        frame = _frame(raw)
        if self.responses:
            kind = frame.get("type")
            if kind == "response.output_text.delta":
                delta = frame.get("delta")
                if not isinstance(delta,str):
                    raise OpenAIError("OpenAI 文本增量格式错误")
                if delta:
                    self.emitted_text.append(delta)
                    yield {"type":"delta","text":delta}
            if kind in ("response.completed","response.incomplete"):
                resp = frame.get("response")
                if not isinstance(resp,dict) or resp.get("status") != kind.split(".")[1]:
                    raise OpenAIError("OpenAI 流终态格式错误")
                text,calls,self.finish,usage,_ = _response_result(resp)
                already = "".join(self.emitted_text)
                if already and not text.startswith(already):
                    raise OpenAIError("OpenAI 结束帧与文本增量不一致")
                if len(text) > len(already):
                    yield {"type":"delta","text":text[len(already):]}
                if calls:
                    yield {"type":"tool_calls","calls":[dict(c,index=i) for i,c in enumerate(calls)]}
                self.ended = True
                yield {"type":"usage","usage":usage}
            return
        if isinstance(frame.get("usage"),dict):
            usage_meter.merge(self.reported,frame["usage"])
        choices = frame.get("choices")
        if not isinstance(choices,list):
            raise OpenAIError("OpenAI 流缺少选项")
        if not choices:  # include_usage frame
            return
        if len(choices)!=1 or not isinstance(choices[0],dict) or choices[0].get("index",0)!=0:
            raise OpenAIError("OpenAI Chat 返回多个未请求的选项")
        choice = choices[0]
        if self.finish is not None:
            raise OpenAIError("OpenAI Chat 在终态后返回了额外选项")
        d=choice.get("delta") or {}
        if not isinstance(d,dict):
            raise OpenAIError("OpenAI Chat 增量格式错误")
        if d.get("refusal") or choice.get("finish_reason") == "content_filter":
            raise OpenAIError("OpenAI 拒绝此请求",422,"upstream_refusal")
        if d.get("content"):
            if not isinstance(d["content"],str):
                raise OpenAIError("OpenAI 文本增量格式错误")
            yield {"type":"delta","text":d["content"]}
        if d.get("tool_calls"):
            raw_calls = d["tool_calls"]
            if not isinstance(raw_calls,list) or any(not isinstance(c,dict) for c in raw_calls):
                raise OpenAIError("OpenAI 函数调用增量格式错误")
            yield {"type":"tool_calls","calls":raw_calls}
        if choice.get("finish_reason") is not None:
            self.finish=choice["finish_reason"]
            if self.finish not in ("stop","tool_calls","length"):
                raise OpenAIError("OpenAI Chat 未知终态")

    def finish_events(self):
        if not self.ended:
            raise OpenAIError("OpenAI 流在终态前中断",502,"upstream_interrupted")
        if not self.responses:
            yield {"type":"usage","usage":UsageCounts(self.reported)}
        yield {"type":"finish","reason":self.finish}


async def stream(req, credential, timeout, proxy=None):
    oauth = _auth_mode(credential) == "chatgpt_oauth"
    session = _codex_session(credential) if oauth else None
    path,data=_request(req,True,auth_mode="chatgpt_oauth" if oauth else "api_key",session=session)
    dec=_Decoder(path=="/responses")
    client_proxy = _client_proxy(credential, proxy)
    try:
        async with (_async_client(timeout, client_proxy) if client_proxy else _async_client(timeout)) as client:
            async with client.stream("POST",_origin(credential)+path,headers=_headers(credential,True,session),json=data) as resp:
                if not resp.is_success:
                    raw = await resp.aread()
                    _status(resp, raw)
                if not _accept_event_stream(resp, oauth):
                    raise OpenAIError("OpenAI 未返回事件流")
                async for line in resp.aiter_lines():
                    if line.startswith("data:") and line[5:].strip():
                        for event in dec.events(line[5:].strip()):
                            yield event
                        if dec.ended:
                            break
        for event in dec.finish_events():
            yield event
    except httpx.HTTPError:
        raise OpenAIError("OpenAI 流连接失败",502,"upstream_interrupted") from None


def panel_stream(req, credential, timeout=60.0, proxy=None):
    oauth = _auth_mode(credential) == "chatgpt_oauth"
    session = _codex_session(credential) if oauth else None
    path,data=_request(req,True,auth_mode="chatgpt_oauth" if oauth else "api_key",session=session)
    dec=_Decoder(path=="/responses")
    client_proxy = _client_proxy(credential, proxy)
    try:
        with (_sync_client(timeout, client_proxy) if client_proxy else _sync_client(timeout)) as client:
            yield {"type":"request"}
            with client.stream("POST",_origin(credential)+path,headers=_headers(credential,True,session),json=data) as resp:
                raw = None
                if not resp.is_success:
                    raw = resp.read()
                _status(resp, raw)
                if not _accept_event_stream(resp, oauth):
                    raise OpenAIError("OpenAI 未返回事件流")
                yield {"type":"connected"}
                for line in resp.iter_lines():
                    if line.startswith("data:") and line[5:].strip():
                        yield from dec.events(line[5:].strip())
                        if dec.ended:
                            break
        for event in dec.finish_events():
            if event["type"]=="usage":
                u=event["usage"]
                event.update(tokens=u["prompt_tokens"]+u["completion_tokens"])
            yield event
    except httpx.HTTPError:
        raise OpenAIError("OpenAI 流连接失败",502,"upstream_interrupted") from None
