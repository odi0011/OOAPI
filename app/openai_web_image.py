"""ChatGPT web image generation for Free subscription accounts.

The Codex OAuth image API is unavailable on Free plans, but the normal ChatGPT
web conversation flow (``picture_v2``) uses the account's web image quota. This
module implements the protocol used by ChatGPT2API: sentinel requirements with
proof-of-work, conduit preparation, SSE generation, conversation polling and
file-service image download. It uses only the existing OAuth bearer credential
and the account's bound proxy; no browser session is required.
"""
from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import relay_http

WEB_ORIGIN = "https://chatgpt.com"
WEB_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0"
)
WEB_CLIENT_VERSION = "prod-a194cd50d4416d3c0b47c740f206b12ce60f5887"
WEB_CLIENT_BUILD_NUMBER = "6708908"
DEFAULT_POW_SCRIPT = "https://chatgpt.com/backend-api/sentinel/sdk.js"
MAX_IMAGE_BYTES = 28 * 1024 * 1024
DEFAULT_WEB_IMAGE_TIMEOUT = 180.0

_SCREEN_RESOLUTIONS = ((1920, 1080), (1440, 900), (2560, 1440), (3840, 2160))
_DOCUMENT_KEYS = ("__reactContainer$fzelfjyxej8", "_reactListening5dehydibo78", "location")
_NAVIGATOR_KEYS = (
    "registerProtocolHandler−function registerProtocolHandler() { [native code] }",
    "storage−[object StorageManager]",
    "locks−[object LockManager]",
    "appCodeName−Mozilla",
    "permissions−[object Permissions]",
    "webdriver−false",
    "vendor−Google Inc.",
    "language−zh-CN",
)
_WINDOW_KEYS = (
    "0", "window", "self", "document", "name", "location", "customElements",
    "history", "navigation", "innerWidth", "navigator", "performance",
    "crypto", "localStorage", "sessionStorage",
)
_CORES = (8, 16, 24, 32)
_FILE_SERVICE_RE = re.compile(r"file-service://([A-Za-z0-9_-]+)")
_SEDIMENT_RE = re.compile(r"sediment://([A-Za-z0-9_-]+)")
_FILE_ID_RE = re.compile(r"\bfile_00000000[a-f0-9]{24}\b")
_SAFE_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


class WebImageError(Exception):
    def __init__(self, message: str, *, status_code: int = 502, code: str = "upstream_error") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def _legacy_parse_time() -> str:
    now = datetime.now(timezone(timedelta(hours=-5)))
    return now.strftime("%a %b %d %Y %H:%M:%S") + " GMT-0500 (Eastern Standard Time)"


def _pow_config(user_agent: str) -> list[Any]:
    return [
        sum(random.choice(_SCREEN_RESOLUTIONS)),
        _legacy_parse_time(),
        4294705152,
        1,
        user_agent,
        DEFAULT_POW_SCRIPT,
        "",
        "en-US",
        "en-US,es-US,en,es",
        random.random(),
        random.choice(_NAVIGATOR_KEYS),
        random.choice(_DOCUMENT_KEYS),
        random.choice(_WINDOW_KEYS),
        time.perf_counter() * 1000,
        str(uuid.uuid4()),
        "",
        random.choice(_CORES),
        time.time() * 1000 - (time.perf_counter() * 1000),
        0, 0, 0, 0, 0, 0, 0,
    ]


def _legacy_requirements_token() -> str:
    config = _pow_config(WEB_USER_AGENT)
    encoded = base64.b64encode(json.dumps(
        config, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")).decode("ascii")
    return "gAAAAAC" + encoded


def _proof_token(seed: str, difficulty: str, *, limit: int = 500_000) -> str:
    try:
        target = bytes.fromhex(difficulty)
        difficulty_len = len(difficulty) // 2
    except ValueError:
        raise WebImageError("ChatGPT 网页生成了无效的 PoW 挑战", status_code=502) from None
    if not target or difficulty_len <= 0:
        raise WebImageError("ChatGPT 网页 PoW 强度无效", status_code=502)
    config = _pow_config(WEB_USER_AGENT)
    seed_bytes = seed.encode("utf-8")
    static_1 = (json.dumps(config[:3], separators=(",", ":"), ensure_ascii=False)[:-1] + ",").encode("utf-8")
    static_2 = ("," + json.dumps(config[4:9], separators=(",", ":"), ensure_ascii=False)[1:-1] + ",").encode("utf-8")
    static_3 = ("," + json.dumps(config[10:], separators=(",", ":"), ensure_ascii=False)[1:]).encode("utf-8")
    for index in range(max(1, int(limit))):
        final_json = (
            static_1 + str(index).encode("ascii") + static_2
            + str(index >> 1).encode("ascii") + static_3
        )
        encoded = base64.b64encode(final_json)
        digest = hashlib.sha3_512(seed_bytes + encoded).digest()
        if digest[:difficulty_len] <= target:
            return "gAAAAAB" + encoded.decode("ascii")
    raise WebImageError("ChatGPT 网页 PoW 求解失败", status_code=503, code="pow_failed")


def _new_uuid() -> str:
    return str(uuid.uuid4())


def _base_headers(credential: dict[str, Any], device_id: str) -> dict[str, str]:
    token = str(credential.get("access_token") or "")
    account_id = str(credential.get("account_id") or "")
    if not token or not account_id:
        raise WebImageError("ChatGPT 订阅凭据不完整", status_code=401, code="invalid_upstream_credential")
    return {
        "User-Agent": WEB_USER_AGENT,
        "Origin": WEB_ORIGIN,
        "Referer": WEB_ORIGIN + "/",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8,en-US;q=0.7",
        "Authorization": "Bearer " + token,
        "chatgpt-account-id": account_id,
        "oai-device-id": device_id,
        "oai-language": "zh-CN",
        "oai-client-version": WEB_CLIENT_VERSION,
        "oai-client-build-number": WEB_CLIENT_BUILD_NUMBER,
        "Sec-Ch-Ua": '"Microsoft Edge";v="143", "Chromium";v="143", "Not A(Brand";v="24"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
    }


def _target_headers(path: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"X-OpenAI-Target-Path": path, "X-OpenAI-Target-Route": path}
    if extra:
        headers.update(extra)
    return headers


def _request_headers(
    base_headers: dict[str, str], path: str, extra: dict[str, str] | None = None,
) -> dict[str, str]:
    return {**base_headers, **_target_headers(path, extra)}


def _json_object(response: httpx.Response, stage: str) -> dict[str, Any]:
    if response.status_code != 200:
        raise _status_error(response.status_code, stage)
    try:
        data = response.json()
    except ValueError:
        raise WebImageError(f"ChatGPT 网页生图失败（{stage} 返回非 JSON）", status_code=502) from None
    if not isinstance(data, dict):
        raise WebImageError(f"ChatGPT 网页生图失败（{stage} 返回格式无效）", status_code=502)
    return data


def _status_error(status: int, stage: str) -> WebImageError:
    code = {401: "upstream_auth", 403: "upstream_permission", 429: "upstream_throttled"}.get(
        status, "upstream_retryable" if status >= 500 else "upstream_request_error"
    )
    safe_status = status if 400 <= status <= 599 else 502
    return WebImageError(f"ChatGPT 网页生图失败（{stage} HTTP {status}）", status_code=safe_status, code=code)


def _requirements(
    client: httpx.Client, base_headers: dict[str, str], trace: dict[str, Any],
) -> tuple[str, str]:
    p_token = _legacy_requirements_token()
    path = "/backend-api/sentinel/chat-requirements/prepare"
    response = client.post(
        WEB_ORIGIN + path,
        json={"p": p_token},
        headers=_request_headers(base_headers, path, {"Content-Type": "application/json", "Accept": "*/*"}),
    )
    prepare = _json_object(response, "sentinel prepare")
    proof_info = prepare.get("proofofwork") or {}
    proof = ""
    if isinstance(proof_info, dict) and proof_info.get("required"):
        proof = _proof_token(str(proof_info.get("seed") or ""), str(proof_info.get("difficulty") or ""))
    path = "/backend-api/sentinel/chat-requirements/finalize"
    response = client.post(
        WEB_ORIGIN + path,
        json={
            "prepare_token": str(prepare.get("prepare_token") or ""),
            "proof_token": proof,
            "turnstile_token": "",
        },
        headers=_request_headers(base_headers, path, {"Content-Type": "application/json", "Accept": "*/*"}),
    )
    finalize = _json_object(response, "sentinel finalize")
    token = finalize.get("token")
    if not isinstance(token, str) or not token:
        raise WebImageError("ChatGPT 网页未返回可用会话令牌", status_code=502, code="upstream_auth")
    trace["upstream_auth_mode"] = "chatgpt-web"
    return token, proof


def _collect_asset_ids(value: Any, files: list[str], sediments: list[str]) -> None:
    strings: list[str] = []
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            strings.append(item)
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    for text in strings:
        for match in _FILE_SERVICE_RE.finditer(text):
            if match.group(1) not in files:
                files.append(match.group(1))
        for match in _SEDIMENT_RE.finditer(text):
            if match.group(1) not in sediments:
                sediments.append(match.group(1))
        for match in _FILE_ID_RE.finditer(text):
            if match.group(0) not in files:
                files.append(match.group(0))


def _conversation_id(payload: dict[str, Any]) -> str:
    candidate = payload.get("conversation_id")
    if not isinstance(candidate, str) or not candidate:
        message = payload.get("message")
        if isinstance(message, dict):
            metadata = message.get("metadata")
            candidate = message.get("conversation_id")
            if not candidate and isinstance(metadata, dict):
                candidate = metadata.get("conversation_id")
    return candidate.strip() if isinstance(candidate, str) and candidate.strip() else ""


def _response_request_id(response: httpx.Response, trace: dict[str, Any]) -> None:
    for header, key in (
        ("x-request-id", "request_id"), ("openai-request-id", "request_id"),
        ("request-id", "request_id"), ("cf-ray", "cf_ray"),
    ):
        value = response.headers.get(header, "")
        if _SAFE_REQUEST_ID_RE.fullmatch(value):
            trace.setdefault(key, value)


def _download_bytes(
    client: httpx.Client, url: str, trace: dict[str, Any], base_headers: dict[str, str] | None = None,
) -> bytes:
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise WebImageError("ChatGPT 网页返回了无效的图片下载地址", status_code=502)
    headers = {
        "User-Agent": WEB_USER_AGENT,
        "Origin": WEB_ORIGIN,
        "Referer": WEB_ORIGIN + "/",
        "Accept": "image/*,*/*;q=0.8",
    }
    host = parsed.hostname.lower()
    if base_headers and (host == "chatgpt.com" or host.endswith((
            ".chatgpt.com", ".oaiusercontent.com", ".openai.com"))):
        for key in (
            "Authorization", "chatgpt-account-id", "oai-device-id", "oai-language",
            "oai-client-version", "oai-client-build-number", "Accept-Language",
        ):
            if base_headers.get(key):
                headers[key] = base_headers[key]
    with client.stream("GET", url, headers=headers, timeout=httpx.Timeout(90, connect=15)) as response:
        if response.status_code != 200:
            raise _status_error(response.status_code, "图片下载")
        raw = bytearray()
        for chunk in response.iter_bytes(1024 * 64):
            raw.extend(chunk)
            if len(raw) > MAX_IMAGE_BYTES:
                raise WebImageError("ChatGPT 网页返回的图片过大", status_code=502)
    if len(raw) < 8 or not bytes(raw).startswith(b"\x89PNG\r\n\x1a\n"):
        trace["image_result"] = "no_image"
        raise WebImageError("ChatGPT 网页未返回有效 PNG 图片", status_code=502)
    return bytes(raw)


def _fetch_download_url(client: httpx.Client, base_headers: dict[str, str], path: str) -> str:
    response = client.get(
        WEB_ORIGIN + path,
        headers=_request_headers(base_headers, path, {"Accept": "application/json"}),
    )
    if response.status_code != 200:
        return ""
    try:
        payload = response.json()
    except ValueError:
        return ""
    url = (payload.get("download_url") or payload.get("url") or "") if isinstance(payload, dict) else ""
    return url if isinstance(url, str) and url else ""


def _poll_conversation(
    client: httpx.Client, base_headers: dict[str, str], conversation_id: str,
    files: list[str], sediments: list[str],
) -> None:
    path = f"/backend-api/conversation/{conversation_id}"
    response = client.get(
        WEB_ORIGIN + path,
        headers=_request_headers(base_headers, path, {"Accept": "application/json"}),
    )
    if response.status_code == 200:
        try:
            _collect_asset_ids(response.json(), files, sediments)
        except ValueError:
            pass


def _web_client(proxy: str, timeout: float) -> httpx.Client:
    return httpx.Client(
        proxy=proxy,
        timeout=httpx.Timeout(timeout, connect=15.0),
        trust_env=False,
        follow_redirects=False,
        verify=True,
        event_hooks=relay_http.request_hooks(proxy),
    )


def generate_image(
    credential: dict[str, Any],
    prompt: str,
    proxy: str,
    *,
    diagnostics: dict[str, Any] | None = None,
    timeout: float = DEFAULT_WEB_IMAGE_TIMEOUT,
) -> str:
    """Generate one PNG through the ChatGPT web quota and return base64."""
    trace = diagnostics if diagnostics is not None else {}
    trace["endpoint"] = "/backend-api/f/conversation"
    if not proxy:
        raise WebImageError("生图测试需要绑定有效代理", status_code=503, code="proxy_unavailable")
    account_id = str(credential.get("account_id") or "")
    device_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "odai:chatgpt-web-device:" + account_id)) if account_id else str(uuid.uuid4())
    base_headers = _base_headers(credential, device_id)
    started = time.monotonic()
    deadline = started + max(10.0, float(timeout))
    files: list[str] = []
    sediments: list[str] = []
    conversation_id = ""
    stream_error = ""
    try:
        with _web_client(proxy, timeout) as client:
            req_token, proof = _requirements(client, base_headers, trace)
            trace_path = "/backend-api/f/conversation/prepare"
            response = client.post(
                WEB_ORIGIN + trace_path,
                json={
                    "action": "next",
                    "fork_from_shared_post": False,
                    "parent_message_id": _new_uuid(),
                    "model": "auto",
                    "client_prepare_state": "success",
                    "timezone_offset_min": -480,
                    "timezone": "Asia/Shanghai",
                    "conversation_mode": {"kind": "primary_assistant"},
                    "system_hints": ["picture_v2"],
                    "partial_query": {
                        "id": _new_uuid(),
                        "author": {"role": "user"},
                        "content": {"content_type": "text", "parts": [prompt]},
                    },
                    "supports_buffering": True,
                    "supported_encodings": ["v1"],
                    "client_contextual_info": {"app_name": "chatgpt.com"},
                },
                headers=_request_headers(base_headers, trace_path, {
                    "Content-Type": "application/json", "Accept": "*/*",
                    "OpenAI-Sentinel-Chat-Requirements-Token": req_token,
                    **({"OpenAI-Sentinel-Proof-Token": proof} if proof else {}),
                }),
            )
            prepared = _json_object(response, "conversation prepare")
            conduit = prepared.get("conduit_token")
            if not isinstance(conduit, str) or not conduit:
                raise WebImageError("ChatGPT 网页未返回 conduit token", status_code=502)

            path = "/backend-api/f/conversation"
            extra = {
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "OpenAI-Sentinel-Chat-Requirements-Token": req_token,
                "X-Conduit-Token": conduit,
                "X-Oai-Turn-Trace-Id": _new_uuid(),
            }
            if proof:
                extra["OpenAI-Sentinel-Proof-Token"] = proof
            payload = {
                "action": "next",
                "messages": [{
                    "id": _new_uuid(),
                    "author": {"role": "user"},
                    "create_time": time.time(),
                    "content": {"content_type": "text", "parts": [prompt]},
                    "metadata": {
                        "system_hints": ["picture_v2"],
                        "serialization_metadata": {"custom_symbol_offsets": []},
                    },
                }],
                "parent_message_id": _new_uuid(),
                "model": "auto",
                "client_prepare_state": "sent",
                "timezone_offset_min": -480,
                "timezone": "Asia/Shanghai",
                "conversation_mode": {"kind": "primary_assistant"},
                "enable_message_followups": True,
                "system_hints": ["picture_v2"],
                "supports_buffering": True,
                "supported_encodings": ["v1"],
                "client_contextual_info": {
                    "is_dark_mode": False, "time_since_loaded": 1200,
                    "page_height": 1072, "page_width": 1724, "pixel_ratio": 1.2,
                    "screen_height": 1440, "screen_width": 2560, "app_name": "chatgpt.com",
                },
                "paragen_cot_summary_display_override": "allow",
                "force_parallel_switch": "auto",
            }
            with client.stream(
                "POST", WEB_ORIGIN + path, json=payload,
                headers=_request_headers(base_headers, path, extra),
                timeout=httpx.Timeout(timeout, connect=15.0),
            ) as response:
                trace["upstream_status"] = response.status_code
                _response_request_id(response, trace)
                if response.status_code != 200:
                    raise _status_error(response.status_code, "conversation stream")
                for line in response.iter_lines():
                    if time.monotonic() > deadline:
                        raise WebImageError("ChatGPT 网页生图超时", status_code=504, code="upstream_timeout")
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw or raw == "[DONE]":
                        continue
                    try:
                        event = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    if not conversation_id:
                        conversation_id = _conversation_id(event)
                    _collect_asset_ids(event, files, sediments)
                    event_type = str(event.get("type") or "")
                    if event_type == "error":
                        stream_error = str(event.get("message") or event.get("error") or "stream error")[:160]
                        break
            if stream_error:
                raise WebImageError("ChatGPT 网页生图流返回错误", status_code=502)
            if not conversation_id and not files and not sediments:
                raise WebImageError("ChatGPT 网页生图未返回会话或图片结果", status_code=502)

            while True:
                if conversation_id and not files and not sediments:
                    _poll_conversation(client, base_headers, conversation_id, files, sediments)
                for file_id in files:
                    path = f"/backend-api/files/{file_id}/download"
                    url = _fetch_download_url(client, base_headers, path)
                    if url:
                        return base64.b64encode(_download_bytes(client, url, trace, base_headers)).decode("ascii")
                for sediment_id in sediments:
                    if not conversation_id:
                        continue
                    path = f"/backend-api/conversation/{conversation_id}/attachment/{sediment_id}/download"
                    url = _fetch_download_url(client, base_headers, path)
                    if url:
                        return base64.b64encode(_download_bytes(client, url, trace, base_headers)).decode("ascii")
                if time.monotonic() >= deadline:
                    break
                if conversation_id:
                    _poll_conversation(client, base_headers, conversation_id, files, sediments)
                time.sleep(1.5)
            trace["image_result"] = "no_image"
            raise WebImageError("ChatGPT 网页生图超时，未返回可下载图片", status_code=504, code="upstream_timeout")
    except WebImageError:
        raise
    except httpx.TimeoutException:
        raise WebImageError("ChatGPT 网页生图超时", status_code=504, code="upstream_timeout") from None
    except httpx.HTTPError:
        raise WebImageError("ChatGPT 网页生图连接失败", status_code=502, code="upstream_retryable") from None
