"""各平台预设、凭据解析与测试/签到执行。

预设应用：WorkBuddy / CodeBuddy、Qoder CN、Trae CN。
凭据只在服务端解析和保存，任何 API 都不返回原始凭据。
"""

from __future__ import annotations

import base64
import contextvars
import hashlib
import hmac
import ipaddress
import json
import math
import random
import re
import secrets
import time
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import codebuddy_proxy, relay_http
from .db import NEWAPI_FAMILY_APPS, OPENAI_API_BASE, OPENAI_APP, RELAY_APPS, TZ

APP_ORDER = (
    OPENAI_APP,
    "workbuddy",
    "workbuddy_ai",
    "codebuddy_ai",
    "qoder",
    "qoder_global",
    "trae",
    "trae_global",
    "minimax_code",
    "codearts",
    "monkeycode",
    "monkeycode_global",
    "zcode",
    "zcode_global",
    "dumate",
    "meoo",
    "modelscope",
    "newapi",
    "oneapi",
    "veloera",
    "donehub",
    "onehub",
    "anyrouter",
    "agentrouter",
    "voapi",
    "wong",
    "rixapi",
    "superapi",
    "shellapi",
    "sub2api",
)

APPS: dict[str, dict[str, Any]] = {
    OPENAI_APP: {
        "id": OPENAI_APP, "name": "OpenAI 官方 API", "short": "OpenAI",
        "region": "官方", "badge": "OA", "icon": "/static/icons/models/openai.svg",
        "credential_placeholder": "官方项目 API Key",
        "device_id": False, "login_mode": "api_key", "base_url": OPENAI_API_BASE,
        "checkin_supported": False, "test_supported": True,
    },
    "workbuddy": {
        "id": "workbuddy",
        "short": "WorkBuddy",
        "name": "WorkBuddy / CodeBuddy CN",
        "region": "CN",
        "badge": "W",
        "icon": "/static/icons/workbuddy.png",
        "credential_placeholder": "粘贴凭据 JSON",
        "device_id": False,
        "login_mode": "qr",
    },
    "workbuddy_ai": {
        "id": "workbuddy_ai",
        "short": "WorkBuddy AI",
        "name": "WorkBuddy AI 国际版",
        "region": "国际",
        "badge": "W",
        "icon": "/static/icons/workbuddy.png",
        "credential_placeholder": "粘贴凭据 JSON 或 Token",
        "device_id": False,
        "login_mode": "qr",
    },
    "codebuddy_ai": {
        "id": "codebuddy_ai",
        "short": "CodeBuddy AI",
        "name": "CodeBuddy 国际版",
        "region": "国际",
        "badge": "C",
        "icon": "/static/icons/codebuddy.png",
        "credential_placeholder": "粘贴凭据 JSON 或 Token",
        "device_id": False,
        "login_mode": "qr",
    },
    "qoder": {
        "id": "qoder",
        "short": "Qoder",
        "name": "Qoder CN",
        "region": "CN",
        "badge": "Q",
        "icon": "/static/icons/qoder.png",
        "credential_placeholder": "粘贴 Token 或 JSON",
        "device_id": False,
        "login_mode": "qr",
    },
    "qoder_global": {
        "id": "qoder_global",
        "short": "Qoder Global",
        "name": "Qoder 国际版",
        "region": "国际",
        "badge": "Q",
        "icon": "/static/icons/qoder.png",
        "credential_placeholder": "粘贴 Token 或 JSON",
        "device_id": False,
        "login_mode": "qr",
    },
    "trae": {
        "id": "trae",
        "short": "Trae",
        "name": "Trae CN",
        "region": "CN",
        "badge": "T",
        "icon": "/static/icons/trae.png",
        "credential_placeholder": "粘贴 storage.json 或 Token",
        "device_id": True,
        "login_mode": "callback",
    },
    "trae_global": {
        "id": "trae_global",
        "short": "Trae Global",
        "name": "Trae 国际版",
        "region": "国际",
        "badge": "T",
        "icon": "/static/icons/trae.png",
        "credential_placeholder": "粘贴存储凭据 JSON 或 Token",
        "device_id": True,
        "login_mode": "callback",
    },
    "minimax_code": {
        "id": "minimax_code",
        "short": "MiniMax Code",
        "name": "MiniMax Code（海螺）",
        "region": "CN",
        "badge": "M",
        "icon": "/static/icons/minimax.svg",
        "credential_placeholder": "粘贴 OAuth 凭据 JSON（含 refresh_token / access_token）",
        "device_id": False,
        "login_mode": "qr",
    },
    "codearts": {
        "id": "codearts",
        "short": "CodeArts",
        "name": "华为云码道（CodeArts）",
        "region": "CN",
        "badge": "华",
        "icon": "/static/icons/codearts.png",
        "credential_placeholder": "粘贴 CodeArts 凭据 JSON（含 AK/SK/STS 与可选 oauth_context）或 AK|SK|STS",
        "device_id": False,
        "login_mode": "manual",
        "login_url": "https://console.huaweicloud.com/",
    },
    "monkeycode": {
        "id": "monkeycode",
        "short": "MonkeyCode",
        "name": "长亭 MonkeyCode CN",
        "region": "CN",
        "badge": "猴",
        "icon": "/static/icons/monkeycode.png",
        "credential_placeholder": "粘贴 Cookie（含 monkeycode_ai_session）或 JSON",
        "device_id": False,
        "login_mode": "manual",
        "login_url": "https://monkeycode-ai.com/",
    },
    "monkeycode_global": {
        "id": "monkeycode_global",
        "short": "MonkeyCode Global",
        "name": "长亭 MonkeyCode 国际版",
        "region": "国际",
        "badge": "猴",
        "icon": "/static/icons/monkeycode.png",
        "credential_placeholder": "粘贴 Cookie（含 monkeycode_ai_session）或 JSON",
        "device_id": False,
        "login_mode": "manual",
        "login_url": "https://monkeycode-ai.net/",
    },
    "zcode": {
        "id": "zcode",
        "short": "ZCode",
        "name": "智谱 ZCode CN",
        "region": "CN",
        "badge": "Z",
        "icon": "/static/icons/zcode.svg",
        "credential_placeholder": "粘贴 ZCode 凭据 JSON（含 token / access_token）或 JWT",
        "device_id": False,
        "login_mode": "qr",
    },
    "zcode_global": {
        "id": "zcode_global",
        "short": "ZCode Global",
        "name": "ZCode（Z.ai 国际版）",
        "region": "国际",
        "badge": "Z",
        "icon": "/static/icons/zcode.svg",
        "credential_placeholder": "粘贴 Z.ai ZCode 凭据 JSON（含 token / access_token）或 JWT",
        "device_id": False,
        "login_mode": "qr",
    },
    "dumate": {
        "id": "dumate",
        "short": "百度搭子",
        "name": "百度搭子（DuMate）",
        "region": "CN",
        "badge": "百",
        "icon": "/static/icons/dumate.png",
        "credential_placeholder": "粘贴百度智能云 Cookie（含 BDUSS 与 bce-user-info）或 JSON",
        "device_id": False,
        "login_mode": "manual",
        "login_url": "https://console.bce.baidu.com/",
    },
    "meoo": {
        "id": "meoo",
        "short": "秒悟 Meoo",
        "name": "秒悟（Meoo）",
        "region": "CN",
        "badge": "悟",
        "icon": "/static/icons/meoo.png",
        "credential_placeholder": "粘贴 meoo.com 网页会话 Cookie 或 JSON",
        "device_id": False,
        "login_mode": "manual",
        "login_url": "https://www.meoo.com/",
    },
    "modelscope": {
        "id": "modelscope",
        "short": "魔搭 ModelScope",
        "name": "魔搭社区（ModelScope）",
        "region": "CN",
        "badge": "魔",
        "icon": "/static/icons/modelscope.png",
        "credential_placeholder": "粘贴 modelscope.cn 会话 Cookie、ms-... 令牌，或含 cookie + api_key 的 JSON",
        "device_id": False,
        "login_mode": "manual",
        "login_url": "https://modelscope.cn/",
    },
    "newapi": {
        "id": "newapi",
        "short": "New API",
        "name": "New API 中转站",
        "region": "中转",
        "badge": "N",
        "icon": "/static/icons/newapi.png",
        "credential_placeholder": "粘贴 JSON（站点地址 + Cookie/Token）",
        "device_id": False,
        "login_mode": "relay",
    },
    "oneapi": {
        "id": "oneapi",
        "short": "One API",
        "name": "One API 中转站",
        "region": "中转",
        "badge": "O",
        "icon": "/static/icons/oneapi.png",
        "credential_placeholder": "粘贴 JSON（站点地址 + Cookie/Token）",
        "device_id": False,
        "login_mode": "relay",
    },
    "veloera": {
        "id": "veloera",
        "short": "Veloera",
        "name": "Veloera 中转站",
        "region": "中转",
        "badge": "V",
        "icon": "/static/icons/veloera.png",
        "credential_placeholder": "粘贴 JSON（站点地址 + Cookie/Token）",
        "device_id": False,
        "login_mode": "relay",
    },
    "donehub": {
        "id": "donehub",
        "short": "Done-Hub",
        "name": "Done-Hub 中转站",
        "region": "中转",
        "badge": "D",
        "icon": "/static/icons/donehub.png",
        "credential_placeholder": "粘贴 JSON（站点地址 + Cookie/Token）",
        "device_id": False,
        "login_mode": "relay",
    },
    "onehub": {
        "id": "onehub",
        "short": "One-Hub",
        "name": "One-Hub 中转站",
        "region": "中转",
        "badge": "O",
        "icon": "/static/icons/onehub.png",
        "credential_placeholder": "粘贴 JSON（站点地址 + Cookie/Token）",
        "device_id": False,
        "login_mode": "relay",
    },
    "anyrouter": {
        "id": "anyrouter",
        "short": "AnyRouter",
        "name": "AnyRouter 中转站",
        "region": "中转",
        "badge": "A",
        "icon": "/static/icons/anyrouter.png",
        "credential_placeholder": "粘贴 JSON（站点地址 + Cookie/Token，默认 https://anyrouter.top）",
        "device_id": False,
        "login_mode": "relay",
        "default_base_url": "https://anyrouter.top",
    },
    "agentrouter": {
        "id": "agentrouter",
        "short": "AgentRouter",
        "name": "AgentRouter 中转站",
        "region": "中转",
        "badge": "A",
        "icon": "/static/icons/agentrouter.png",
        "credential_placeholder": "粘贴 JSON（站点地址 + Cookie/Token，默认 https://agentrouter.org）",
        "device_id": False,
        "login_mode": "relay",
        "default_base_url": "https://agentrouter.org",
    },
    "voapi": {
        "id": "voapi",
        "short": "VoAPI v2",
        "name": "VoAPI v2 中转站",
        "region": "中转",
        "badge": "V",
        "icon": "/static/icons/voapi.png",
        "credential_placeholder": "粘贴 JSON（base_url + VoAPI v2 会话 JWT token / api_key）",
        "device_id": False,
        "login_mode": "relay",
    },
    "wong": {
        "id": "wong",
        "short": "WONG 公益站",
        "name": "WONG 公益站",
        "region": "中转",
        "badge": "W",
        "icon": "/static/icons/wong.png",
        "credential_placeholder": "粘贴 JSON（站点地址 + Cookie/Token）",
        "device_id": False,
        "login_mode": "relay",
    },
    "rixapi": {
        "id": "rixapi",
        "short": "Rix-API",
        "name": "Rix-API 中转站",
        "region": "中转",
        "badge": "R",
        "icon": "/static/icons/rixapi.png",
        "credential_placeholder": "粘贴 JSON（站点地址 + Cookie/Token）",
        "device_id": False,
        "login_mode": "relay",
    },
    "superapi": {
        "id": "superapi",
        "short": "Super-API",
        "name": "Super-API 中转站",
        "region": "中转",
        "badge": "S",
        "icon": "/static/icons/superapi.png",
        "credential_placeholder": "粘贴 JSON（站点地址 + Cookie/Token）",
        "device_id": False,
        "login_mode": "relay",
    },
    "shellapi": {
        "id": "shellapi",
        "short": "Shell API",
        "name": "Shell API / API易",
        "region": "中转",
        "badge": "S",
        "icon": "/static/icons/shellapi.png",
        "credential_placeholder": "粘贴 JSON（站点地址 + Cookie/Token）",
        "device_id": False,
        "login_mode": "relay",
    },
    "sub2api": {
        "id": "sub2api",
        "short": "Sub2API",
        "name": "Sub2API 中转站",
        "region": "中转",
        "badge": "S",
        "icon": "/static/icons/sub2api.svg",
        "credential_placeholder": "粘贴 JSON（站点地址 + Token）",
        "device_id": False,
        "login_mode": "relay",
    },
}

_PROGRESS: contextvars.ContextVar[Any] = contextvars.ContextVar("odai_progress", default=None)
_PROXY: contextvars.ContextVar[str | None] = contextvars.ContextVar("odai_proxy", default=None)
_REQUEST_TIMEOUT: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "odai_timeout", default=None
)
_REQUEST_METRICS: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "odai_metrics", default=None
)


def _emit_progress(event: dict[str, Any]) -> None:
    callback = _PROGRESS.get()
    if callback is not None:
        try:
            callback(event)
        except Exception:
            pass


def set_http_context(
    proxy: str | None,
    timeout: float | None,
    progress: Any,
    metrics: dict[str, Any],
) -> tuple[Any, Any, Any, Any]:
    return (
        _PROXY.set(proxy),
        _REQUEST_TIMEOUT.set(timeout),
        _PROGRESS.set(progress),
        _REQUEST_METRICS.set(metrics),
    )


def reset_http_context(tokens: tuple[Any, Any, Any, Any]) -> None:
    _PROXY.reset(tokens[0])
    _REQUEST_TIMEOUT.reset(tokens[1])
    _PROGRESS.reset(tokens[2])
    _REQUEST_METRICS.reset(tokens[3])


class ProviderError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status: str = "failed",
        result: str = "ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.result = result
        self.details = details or {}


def _outcome(status: str, result: str, message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "status": status,
        "result": result,
        "message": message,
        "details": details or {},
    }


# ---------------------------------------------------------------------------
# 通用解析工具
# ---------------------------------------------------------------------------


def _clean_str(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list, bool)):
        return None
    text = str(value).strip()
    return text or None


def _mask_phone(value: Any) -> str | None:
    text = _clean_str(value)
    if not text:
        return None
    return re.sub(r"(^\d{3})\d{4}(\d{4}$)", r"\1****\2", text)


def _format_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")


def normalize_expiry(value: Any) -> tuple[str | None, float | None]:
    """把秒/毫秒时间戳或 ISO 时间转换为 (北京时间文本, unix 秒)。"""
    if value is None or value == "":
        return None, None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts > 10**12:
            ts /= 1000.0
        if ts <= 0:
            return None, None
        return _format_ts(ts), ts
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None, None
        try:
            num = float(text)
        except ValueError:
            pass
        else:
            return normalize_expiry(num)
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None, None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        ts = moment.timestamp()
        return _format_ts(ts), ts
    return None, None


def _decode_jwt_payload(token: str) -> dict[str, Any] | None:
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _as_headers(value: Any) -> dict[str, str]:
    if value in (None, ""):
        return {}
    if not isinstance(value, dict):
        raise ValueError("附加请求头必须是 JSON 对象，例如 {\"Cosy-MachineId\":\"...\"}")
    out: dict[str, str] = {}
    for key, raw in value.items():
        name = str(key).strip()
        if not re.fullmatch(r"[A-Za-z0-9-]+", name):
            raise ValueError(f"请求头名称无效：{name!r}")
        val = str(raw).strip()
        if "\r" in val or "\n" in val:
            raise ValueError(f"请求头 {name} 的值包含非法换行")
        if val:
            out[name] = val
    return out


def _merge_headers(*parts: Any) -> dict[str, str]:
    merged: dict[str, str] = {}
    for part in parts:
        if part:
            merged.update(_as_headers(part))
    return merged


def _check_expired(profile: dict[str, Any]) -> None:
    ts = profile.get("expires_ts")
    if isinstance(ts, (int, float)) and ts <= time.time():
        raise ProviderError(
            f"登录令牌已于 {profile.get('expires_at') or '此前'} 过期，请重新登录客户端获取新凭据",
            result="AUTH_REJECTED",
        )


def _short(value: Any, limit: int = 240) -> str:
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False)
        except Exception:
            text = repr(value)
    text = " ".join(text.split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _dig(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        if key in obj and obj[key] is not None:
            return obj[key]
        for wrapper in ("data", "result", "resp", "response"):
            nested = obj.get(wrapper)
            if isinstance(nested, dict):
                found = _dig(nested, key)
                if found is not None:
                    return found
    return None


def _is_true(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return False


def _amount_or_none(value: Any) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _sum_amounts(values: list[Any]) -> float | int | None:
    nums = [_amount_or_none(v) for v in values]
    present = [v for v in nums if v is not None]
    if not present:
        return None
    total = sum(present)
    return int(total) if float(total).is_integer() else total


def _fmt_amount(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, (int, float)) and float(value).is_integer():
        return str(int(value))
    return str(value)


_UNSET = object()


def _http(
    method: str,
    url: str,
    headers: dict[str, str],
    *,
    json_body: Any = _UNSET,
    content: bytes | None = None,
    timeout: float | None = None,
    relay: bool = False,
) -> tuple[int, Any, str]:
    if timeout is None:
        timeout = _REQUEST_TIMEOUT.get() or 20.0
    proxy = _PROXY.get()
    parsed = urlsplit(url)
    safe_url = f"{(parsed.hostname or '')}{parsed.path}"
    _emit_progress(
        {
            "type": "progress",
            "stage": "request",
            "message": f"→ {method} {safe_url}",
        }
    )
    if not any(k.lower() == "user-agent" for k in headers):
        headers = {**headers, "User-Agent": _WEB_UA}
    kwargs: dict[str, Any] = {}
    if json_body is not _UNSET:
        kwargs["json"] = json_body
    if content is not None:
        kwargs["content"] = content
    started = time.monotonic()
    try:
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(timeout, connect=min(8.0, timeout)),
            "follow_redirects": not relay,
            "trust_env": False,
        }
        if relay:
            client_kwargs["event_hooks"] = relay_http.request_hooks(proxy)
        else:
            mounts = codebuddy_proxy.mounts(url, proxy) if proxy else {}
            if mounts:
                client_kwargs["mounts"] = mounts
            else:
                client_kwargs["event_hooks"] = relay_http.request_hooks(proxy)
        if proxy:
            client_kwargs["proxy"] = proxy
        with httpx.Client(**client_kwargs) as client:
            resp = client.request(method, url, headers=headers, **kwargs)
    except httpx.TimeoutException as exc:
        _emit_progress({"type": "progress", "stage": "timeout", "message": "请求超时"})
        raise ProviderError(codebuddy_proxy.failure(exc, proxy), result="TIMEOUT") from None
    except httpx.HTTPError as exc:
        _emit_progress(
            {"type": "progress", "stage": "network", "message": f"网络异常（{type(exc).__name__}）"}
        )
        raise ProviderError(codebuddy_proxy.failure(exc, proxy), result="NETWORK") from None
    except ValueError as exc:
        raise ProviderError(f"请求地址无效：{exc}", result="ERROR") from None
    elapsed_ms = int((time.monotonic() - started) * 1000)
    body_bytes = resp.content or b""
    metrics = _REQUEST_METRICS.get()
    if isinstance(metrics, dict):
        metrics["requests"] = int(metrics.get("requests") or 0) + 1
        metrics["bytes"] = int(metrics.get("bytes") or 0) + len(body_bytes)
        metrics["tokens"] = int(round(metrics["bytes"] / 4))
        metrics["latency_ms"] = int(metrics.get("latency_ms") or 0) + elapsed_ms
    _emit_progress(
        {
            "type": "progress",
            "stage": "response",
            "message": f"← HTTP {resp.status_code} · {elapsed_ms}ms · {len(body_bytes)}B",
        }
    )
    try:
        data = resp.json()
    except ValueError:
        data = None
    if resp.status_code == 429:
        detail = ""
        if isinstance(data, dict):
            detail = str(data.get("message") or data.get("msg") or "")[:120]
        raise ProviderError(
            "触发上游限流（HTTP 429）" + (f"：{detail}" if detail else "，请稍后重试"),
            result="RATE_LIMITED",
            details={"http": 429, "retryable": True, "risk": True},
        )
    return resp.status_code, data, resp.text


# ---------------------------------------------------------------------------
# 凭据解析
# ---------------------------------------------------------------------------


def parse_credential(
    app: str,
    raw: str,
    *,
    relay_proxy: str | None = None,
    device_id: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """解析用户输入，返回 (存储用凭据, 用于展示的档案)。失败抛 ValueError。"""
    if app not in APPS:
        raise ValueError("不支持的应用")
    if app == OPENAI_APP:
        raise ValueError("请通过官方 API Key 专用表单添加")
    text = (raw or "").strip()
    if not text:
        raise ValueError("请填写凭据")
    if len(text) > 262144:
        raise ValueError("凭据内容过长")
    try:
        advanced = _as_headers(extra_headers)
    except ValueError as exc:
        raise ValueError(str(exc)) from None

    if app == "workbuddy":
        return _parse_workbuddy(text, advanced)
    if app == "workbuddy_ai":
        return _parse_workbuddy_global(text, advanced, "https://www.workbuddy.ai", "workbuddy_ai")
    if app == "codebuddy_ai":
        return _parse_workbuddy_global(text, advanced, "https://www.codebuddy.ai", "codebuddy_ai")
    if app == "qoder":
        return _parse_qoder(text, advanced)
    if app == "qoder_global":
        return _parse_qoder(text, advanced, default_base="https://openapi.qoder.sh")
    if app == "trae":
        return _parse_trae(text, advanced, device_id)
    if app == "trae_global":
        return _parse_trae(
            text,
            advanced,
            device_id,
            default_endpoint="https://grow-normal.trae.ai",
            region="global",
        )
    if app == "minimax_code":
        return _parse_minimax_code(text, advanced)
    if app == "codearts":
        return _parse_codearts(text, advanced)
    if app == "monkeycode":
        return _parse_monkeycode(text, advanced, "https://monkeycode-ai.com")
    if app == "monkeycode_global":
        return _parse_monkeycode(text, advanced, "https://monkeycode-ai.net")
    if app in ("zcode", "zcode_global"):
        return _parse_zcode(text, advanced, is_global=(app == "zcode_global"))
    if app == "dumate":
        return _parse_dumate(text, advanced)
    if app == "meoo":
        return _parse_cookie_site(text, advanced, "秒悟 Meoo", "https://meoo.com")
    if app == "modelscope":
        return _parse_modelscope(text, advanced)
    if app in NEWAPI_FAMILY_APPS:
        return _parse_newapi(text, advanced, relay_proxy)
    if app == "voapi":
        return _parse_voapi(text, advanced, relay_proxy)
    if app == "sub2api":
        return _parse_sub2api(text, advanced, relay_proxy)
    raise ValueError("不支持的应用")


def _parse_workbuddy(
    text: str,
    advanced: dict[str, str],
    *,
    default_endpoint: str = "https://copilot.tencent.com",
) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        data = json.loads(text)
    except ValueError:
        raise ValueError(
            "WorkBuddy 凭据需要粘贴凭据文件的完整 JSON 内容"
        ) from None
    if not isinstance(data, dict):
        raise ValueError("WorkBuddy 凭据 JSON 格式无效")
    auth = data.get("auth")
    account = data.get("account")
    if not isinstance(auth, dict) or not isinstance(account, dict):
        raise ValueError("凭据中缺少 auth 或 account 字段，请确认粘贴了完整的凭据 JSON")
    token = auth.get("accessToken")
    if auth.get("$wbEncrypted") or isinstance(token, dict):
        raise ValueError(
            "该 WorkBuddy 凭据为加密格式（$wbEncrypted），当前 Linux 服务器缺少客户端运行时无法解密；请提供明文 accessToken 凭据"
        )
    if not isinstance(token, str) or not token.strip():
        raise ValueError("凭据中缺少有效的 auth.accessToken")
    token = token.strip()
    uid = _clean_str(account.get("uid"))
    if not uid:
        raise ValueError("凭据中缺少 account.uid")
    raw_endpoint = _clean_str(auth.get("endpoint"))
    endpoint = raw_endpoint or default_endpoint
    parsed = urlsplit(endpoint)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("凭据中的 auth.endpoint 地址无效")
    if raw_endpoint:
        relay_http.public_address(parsed.hostname)
    enterprise = _clean_str(account.get("enterpriseId"))
    domain = _clean_str(auth.get("domain"))
    extra = _merge_headers(data.get("headers"), advanced)

    expires_raw = None
    for value in (
        auth.get("expiresAt"),
        auth.get("expiredAt"),
        auth.get("expireAt"),
        data.get("expiresAt"),
        account.get("expiresAt"),
    ):
        if value not in (None, ""):
            expires_raw = value
            break
    exp_text, exp_ts = normalize_expiry(expires_raw)

    credential: dict[str, Any] = {
        "accessToken": token,
        "uid": uid,
        "endpoint": endpoint.rstrip("/"),
        "headers": extra,
    }
    if enterprise:
        credential["enterpriseId"] = enterprise
    if domain:
        credential["domain"] = domain

    profile: dict[str, Any] = {"uid": uid, "endpoint": endpoint.rstrip("/")}
    host = (urlsplit(endpoint).hostname or "").lower()
    if host.endswith("workbuddy.ai") or host.endswith("codebuddy.ai"):
        profile["region"] = "global"
        credential["domain"] = domain or host
    nickname = _clean_str(account.get("nickname")) or _clean_str(account.get("name"))
    if nickname:
        profile["nickname"] = nickname
    if enterprise:
        profile["enterprise_id"] = enterprise
    phone = _mask_phone(account.get("phoneNumber"))
    if phone:
        profile["phone"] = phone
    if domain:
        profile["domain"] = domain
    if exp_text:
        profile["expires_at"] = exp_text
        profile["expires_ts"] = exp_ts
    refresh_token = _clean_str(auth.get("refreshToken")) or _clean_str(auth.get("refresh_token"))
    if refresh_token:
        credential["refreshToken"] = refresh_token
    return credential, profile


def _parse_workbuddy_global(
    text: str,
    advanced: dict[str, str],
    default_endpoint: str,
    app_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if text.startswith("{"):
        credential, profile = _parse_workbuddy(text, advanced, default_endpoint=default_endpoint)
        credential["endpoint"] = default_endpoint
        profile["endpoint"] = default_endpoint
        profile["region"] = "global"
        host = urlsplit(default_endpoint).hostname or ""
        credential["domain"] = credential.get("domain") or host
        profile["domain"] = credential["domain"]
        profile["login_app"] = app_id
        return credential, profile
    token = text.strip()
    if not token or any(ch.isspace() for ch in token):
        raise ValueError("令牌格式无效（不应包含空白字符）")
    payload = _decode_jwt_payload(token) or {}
    payload_data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    uid = (
        _clean_str(payload.get("sub"))
        or _clean_str(payload_data.get("user_id"))
        or _clean_str(payload_data.get("uid"))
        or _clean_str(payload.get("user_id"))
        or _clean_str(payload.get("uid"))
    )
    if not uid:
        raise ValueError("无法从令牌解析用户 ID，请使用一键登录或粘贴完整凭据 JSON")
    exp_text, exp_ts = normalize_expiry(payload.get("exp"))
    host = urlsplit(default_endpoint).hostname or ""
    credential: dict[str, Any] = {
        "accessToken": token,
        "uid": uid,
        "endpoint": default_endpoint,
        "domain": host,
        "headers": advanced,
    }
    profile: dict[str, Any] = {
        "uid": uid,
        "endpoint": default_endpoint,
        "region": "global",
        "domain": host,
        "login_app": app_id,
    }
    nickname = _clean_str(payload.get("name")) or _clean_str(payload.get("nickname"))
    if nickname:
        profile["nickname"] = nickname
    email = _clean_str(payload.get("email"))
    if email:
        profile["email"] = email
    if exp_text:
        profile["expires_at"] = exp_text
        profile["expires_ts"] = exp_ts
    return credential, profile


def _detect_qoder_base(ctx: Any) -> str | None:
    if isinstance(ctx, str):
        try:
            ctx = json.loads(ctx)
        except ValueError:
            return None
    if not isinstance(ctx, list):
        return None
    hosts: list[str] = []
    for item in ctx:
        if isinstance(item, str) and "//" in item:
            host = urlsplit(item).hostname
            if host:
                hosts.append(host)
    for host in hosts:
        if host.startswith("openapi."):
            return "https://" + host
    mapping = {
        "qoder.com": "https://openapi.qoder.sh",
        "www.qoder.com": "https://openapi.qoder.sh",
        "qoder.com.cn": "https://openapi.qoder.com.cn",
        "www.qoder.com.cn": "https://openapi.qoder.com.cn",
    }
    for host in hosts:
        if host in mapping:
            return mapping[host]
    return None


def _parse_qoder(
    text: str,
    advanced: dict[str, str],
    *,
    default_base: str = "https://openapi.qoder.com.cn",
) -> tuple[dict[str, Any], dict[str, Any]]:
    data: dict[str, Any] | None = None
    base_url: str | None = None
    embedded_headers: Any = None
    expires_raw: Any = None
    refresh_token: str | None = None
    if text.startswith("{"):
        try:
            loaded = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"凭据 JSON 解析失败：{exc}") from None
        if not isinstance(loaded, dict):
            raise ValueError("凭据 JSON 必须是对象")
        data = loaded
        token = (
            _clean_str(data.get("token"))
            or _clean_str(data.get("accessToken"))
            or _clean_str(data.get("access_token"))
        )
        if not token:
            raise ValueError("凭据 JSON 中缺少 token 字段")
        base_url = _clean_str(data.get("base_url")) or _clean_str(data.get("baseUrl"))
        if not base_url:
            base_url = _detect_qoder_base(data.get("authenticationContext"))
        embedded_headers = data.get("headers")
        expires_raw = data.get("expiresAt") or data.get("expiredAt") or data.get("expireAt")
        refresh_token = _clean_str(data.get("refresh_token")) or _clean_str(data.get("refreshToken"))
    else:
        token = text
    if not token or any(ch.isspace() for ch in token):
        raise ValueError("Qoder 令牌格式无效（不应包含空白字符）")

    raw_base_url = base_url
    base_url = (raw_base_url or default_base).rstrip("/")
    parsed = urlsplit(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Qoder base_url 格式无效")
    if raw_base_url:
        relay_http.public_address(parsed.hostname)
    extra = _merge_headers(embedded_headers, advanced)

    payload = _decode_jwt_payload(token) or {}
    payload_data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    if expires_raw in (None, "") and payload.get("exp") is not None:
        expires_raw = payload.get("exp")
    exp_text, exp_ts = normalize_expiry(expires_raw)

    host = (parsed.hostname or "").lower()
    is_global = host.endswith("qoder.sh")
    profile: dict[str, Any] = {
        "base_url": base_url,
        "region": "global" if is_global else "cn",
    }
    uid = (
        _clean_str(payload.get("sub"))
        or _clean_str(payload_data.get("user_id"))
        or _clean_str(payload_data.get("uid"))
        or _clean_str(payload.get("user_id"))
        or _clean_str(payload.get("uid"))
    )
    if uid:
        profile["uid"] = uid
    email = _clean_str(payload.get("email")) or _clean_str(payload_data.get("email"))
    if email:
        profile["email"] = email
    nickname = (
        _clean_str(payload.get("name"))
        or _clean_str(payload.get("nickname"))
        or _clean_str(payload.get("preferred_username"))
        or _clean_str(payload_data.get("name"))
    )
    if nickname:
        profile["nickname"] = nickname
    if exp_text:
        profile["expires_at"] = exp_text
        profile["expires_ts"] = exp_ts

    credential: dict[str, Any] = {
        "token": token,
        "base_url": base_url,
        "headers": extra,
    }
    if refresh_token:
        credential["refresh_token"] = refresh_token
    return credential, profile


# Trae storage.json 的 SS_AES 信封常量与盐表（与客户端 byteCrypto 协议一致）
SS_AES_HEADER = bytes([116, 99, 5, 16, 0, 0])
_GLE = bytes(
    [
        82, 9, 106, 213, 48, 54, 165, 56, 191, 64, 163, 158, 129, 243, 215, 251,
        124, 227, 57, 130, 155, 47, 255, 135, 52, 142, 67, 68, 196, 222, 233,
        203, 84, 123, 148, 50, 166, 194, 35, 61, 238, 76, 149, 11, 66, 250,
        195, 78, 8, 46, 161, 102, 40, 217, 36, 178, 118, 91, 162, 73, 109,
        139, 209, 37,
    ]
)
_ZLE = bytes(
    [
        31, 221, 168, 51, 136, 7, 199, 49, 177, 18, 16, 89, 39, 128, 236, 95,
        96, 81, 127, 169, 25, 181, 74, 13, 45, 229, 122, 159, 147, 201, 156,
        239, 160, 224, 59, 77, 174, 42, 245, 176, 200, 235, 187, 60, 131, 83,
        153, 97, 23, 43, 4, 126, 186, 119, 214, 38, 225, 105, 20, 99, 85, 33,
        12, 125,
    ]
)


def _sha512(data: bytes) -> bytes:
    return hashlib.sha512(data).digest()


def decrypt_ss_aes(encoded: str) -> dict[str, Any]:
    """解密 Trae storage.json 里的 iCubeAuthInfo:// 值。"""
    try:
        compact = "".join(encoded.split())
        raw = base64.b64decode(compact, validate=True)
    except Exception:
        raise ValueError("storage.json 登录态不是合法的 base64") from None
    if len(raw) < 6 + 32 + 16 or raw[:6] != SS_AES_HEADER:
        raise ValueError("storage.json 登录态信封格式不受支持（可能客户端版本已更新）")
    master = raw[6:38]
    salt = bytes(_GLE[i] ^ _ZLE[i] for i in range(64))
    digest = _sha512(_sha512(master) + salt) + b"\x00" * 64
    key, iv = digest[:16], digest[16:32]
    try:
        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        plain = dec.update(raw[38:]) + dec.finalize()
    except Exception:
        raise ValueError("storage.json 登录态解密失败") from None
    pad = plain[-1] if plain else 0
    if plain and 1 <= pad <= 16 and plain.endswith(bytes([pad]) * pad):
        plain = plain[:-pad]
    if len(plain) < 64 or plain[:64] != _sha512(plain[64:]):
        raise ValueError("storage.json 登录态校验失败（可能格式已更新）")
    try:
        info = json.loads(plain[64:].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ValueError("storage.json 登录态解密后不是合法 JSON") from None
    if not isinstance(info, dict):
        raise ValueError("storage.json 登录态内容格式异常")
    return info


def _trae_device_from_storage(data: dict[str, Any]) -> str:
    for key in data:
        if not isinstance(key, str) or not key.startswith("iCubeAuthInfo://icube-dc:"):
            continue
        candidate = key[len("iCubeAuthInfo://icube-dc:") :].strip()
        if candidate.isdigit() and 8 <= len(candidate) <= 20:
            return candidate
    fallback = _clean_str(data.get("telemetry.devDeviceId"))
    return fallback or ""


def _parse_trae(
    text: str,
    advanced: dict[str, str],
    device_id: str | None,
    *,
    default_endpoint: str = "https://api.trae.cn",
    region: str = "cn",
) -> tuple[dict[str, Any], dict[str, Any]]:
    data: dict[str, Any] | None = None
    info: dict[str, Any] = {}
    source = "token"
    expires_raw: Any = None
    version: str | None = None
    embedded_headers: Any = None
    provided_device = (device_id or "").strip()
    storage_device = ""
    endpoint = default_endpoint
    refresh_token: str | None = None
    machine_id = ""
    device_public_key = ""
    device_private_key = ""

    if text.startswith("{"):
        try:
            loaded = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"凭据 JSON 解析失败：{exc}") from None
        if not isinstance(loaded, dict):
            raise ValueError("凭据 JSON 必须是对象")
        data = loaded
        auth_keys = [k for k in data if isinstance(k, str) and k.startswith("iCubeAuthInfo://")]
        if auth_keys:
            preferred = "iCubeAuthInfo://icube.cloudide"
            key = preferred if preferred in data else auth_keys[0]
            enc = data.get(key)
            if not isinstance(enc, str) or not enc.strip():
                raise ValueError("storage.json 中登录态字段为空")
            info = decrypt_ss_aes(enc.strip())
            token = _clean_str(info.get("token"))
            if not token:
                raise ValueError("解密成功但登录态里没有 token")
            storage_device = _trae_device_from_storage(data)
            version = _clean_str(data.get("iCubeLastVersion"))
            expires_raw = (
                info.get("expiredAt")
                or info.get("expiresAt")
                or info.get("expireAt")
            )
            refresh_token = _clean_str(info.get("refreshToken")) or _clean_str(
                info.get("refresh_token")
            )
            source = "storage.json"
        else:
            token = (
                _clean_str(data.get("token"))
                or _clean_str(data.get("accessToken"))
                or _clean_str(data.get("access_token"))
            )
            if not token:
                raise ValueError("凭据 JSON 中缺少 token 字段")
            device_from_json = _clean_str(data.get("device_id")) or _clean_str(
                data.get("deviceId")
            )
            storage_device = device_from_json or ""
            version = _clean_str(data.get("app_version")) or _clean_str(data.get("appVersion"))
            expires_raw = data.get("expiredAt") or data.get("expiresAt")
            embedded_headers = data.get("headers")
            raw_endpoint = _clean_str(data.get("endpoint")) or _clean_str(data.get("base_url"))
            if raw_endpoint:
                endpoint = raw_endpoint
            refresh_token = _clean_str(data.get("refresh_token")) or _clean_str(data.get("refreshToken"))
            machine_id = _clean_str(data.get("machine_id")) or ""
            device_public_key = _clean_str(data.get("device_public_key")) or ""
            device_private_key = _clean_str(data.get("device_private_key")) or ""
    else:
        token = text
    if not token or any(ch.isspace() for ch in token):
        raise ValueError("Trae 令牌格式无效（不应包含空白字符）")
    if endpoint != default_endpoint:
        parsed_endpoint = urlsplit(endpoint)
        if parsed_endpoint.scheme not in ("http", "https") or not parsed_endpoint.hostname:
            raise ValueError("Trae endpoint 地址无效")
        relay_http.public_address(parsed_endpoint.hostname)

    final_device = provided_device or storage_device
    if final_device and any(ch.isspace() for ch in final_device):
        raise ValueError("设备 ID 格式无效")
    extra = _merge_headers(embedded_headers, advanced)

    payload = _decode_jwt_payload(token) or {}
    payload_data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    if expires_raw in (None, "") and payload.get("exp") is not None:
        expires_raw = payload.get("exp")
    exp_text, exp_ts = normalize_expiry(expires_raw)

    profile: dict[str, Any] = {"source": source, "region": region}
    uid = (
        _clean_str(payload_data.get("user_id"))
        or _clean_str(payload_data.get("userId"))
        or _clean_str(payload.get("sub"))
        or _clean_str(payload.get("user_id"))
        or _clean_str(info.get("user_id"))
        or _clean_str(info.get("uid"))
    )
    if uid:
        profile["uid"] = uid
    tenant = _clean_str(payload_data.get("tenant_id")) or _clean_str(
        payload.get("tenant_id")
    )
    if tenant:
        profile["tenant_id"] = tenant
    if exp_text:
        profile["expires_at"] = exp_text
        profile["expires_ts"] = exp_ts
    if final_device:
        tail = final_device[-4:] if len(final_device) >= 4 else final_device
        profile["device_hint"] = "••••" + tail
        profile["device_configured"] = True
    else:
        profile["device_configured"] = False
    if version:
        profile["app_version"] = version

    credential: dict[str, Any] = {
        "token": token,
        "device_id": final_device,
        "app_version": version or "",
        "endpoint": endpoint,
        "headers": extra,
    }
    if refresh_token:
        credential["refresh_token"] = refresh_token
    if machine_id:
        credential["machine_id"] = machine_id
    if device_public_key:
        credential["device_public_key"] = device_public_key
    if device_private_key:
        credential["device_private_key"] = device_private_key
    return credential, profile


def _parse_relay_base(data: dict[str, Any], proxy=None) -> str:
    raw = _clean_str(data.get("base_url")) or _clean_str(data.get("baseUrl")) or _clean_str(
        data.get("url")
    ) or _clean_str(data.get("site"))
    if not raw:
        raise ValueError("请输入站点地址")
    if len(raw) > 500 or re.search(r"[\s\\?#\x00-\x1f\x7f]", raw):
        raise ValueError("请输入有效的站点地址，不含空格、查询参数或锚点")
    if not re.match(r"^https?://", raw, re.IGNORECASE):
        raw = "https://" + raw
    try:
        parsed = urlsplit(raw)
        if not parsed.hostname or parsed.username is not None or parsed.netloc.endswith(":") or parsed.port == 0:
            raise ValueError
        host = parsed.hostname.encode("idna").decode("ascii")
        if ":" in host or re.fullmatch(r"[\d.]+", host):
            ipaddress.ip_address(host)
        elif ("." not in host or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in host.split(".")
        )):
            raise ValueError
    except (UnicodeError, ValueError):
        raise ValueError("请输入有效的站点地址，例如 https://example.com") from None
    relay_http.public_address(host, proxy)
    return re.sub(r"/v1$", "", raw.rstrip("/"), flags=re.I)


def normalize_api_key(value: str) -> str:
    key = re.sub(r"^Bearer\s+", "", value.strip(), flags=re.I)
    if not re.fullmatch(r"[!-~]{8,512}", key) or "*" in key or "..." in key:
        raise ValueError("请输入完整的 API Key，不能包含空格或遮挡符号")
    return key


def _parse_newapi(text: str, advanced: dict[str, str], proxy=None) -> tuple[dict[str, Any], dict[str, Any]]:
    if not text.startswith("{"):
        raise ValueError(
            "New API 手动凭据需要 JSON：{\"base_url\":\"https://站点\",\"cookie\":\"...\",\"token\":\"...\",\"user_id\":\"1\"}"
        )
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"凭据 JSON 解析失败：{exc}") from None
    if not isinstance(data, dict):
        raise ValueError("凭据 JSON 必须是对象")
    base_url = _parse_relay_base(data, proxy)
    cookie = _clean_str(data.get("cookie")) or _clean_str(data.get("cookies")) or ""
    token = (
        _clean_str(data.get("token"))
        or _clean_str(data.get("access_token"))
        or _clean_str(data.get("accessToken"))
        or ""
    )
    user_id = _clean_str(data.get("user_id")) or _clean_str(data.get("userId")) or _clean_str(
        data.get("uid")
    ) or ""
    if not cookie and not token:
        raise ValueError("New API 凭据至少需要 cookie 或 token 之一")
    if not user_id:
        raise ValueError("New API 凭据缺少 user_id（站点用户 ID）")
    extra = _merge_headers(data.get("headers"), advanced)
    credential: dict[str, Any] = {
        "base_url": base_url,
        "cookie": cookie,
        "token": token,
        "user_id": user_id,
        "headers": extra,
    }
    refresh_token = _clean_str(data.get("refresh_token"))
    if refresh_token:
        credential["refresh_token"] = refresh_token
    profile: dict[str, Any] = {"base_url": base_url, "uid": user_id, "site": urlsplit(base_url).hostname}
    for key in ("nickname", "username", "name", "email"):
        value = _clean_str(data.get(key))
        if value:
            profile["nickname" if key in ("nickname", "name") else key] = value
    return credential, profile


def _parse_sub2api(text: str, advanced: dict[str, str], proxy=None) -> tuple[dict[str, Any], dict[str, Any]]:
    if not text.startswith("{"):
        raise ValueError(
            "Sub2API 手动凭据需要 JSON：{\"base_url\":\"https://站点\",\"access_token\":\"...\",\"user_id\":\"1\"}"
        )
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"凭据 JSON 解析失败：{exc}") from None
    if not isinstance(data, dict):
        raise ValueError("凭据 JSON 必须是对象")
    base_url = _parse_relay_base(data, proxy)
    token = (
        _clean_str(data.get("access_token"))
        or _clean_str(data.get("accessToken"))
        or _clean_str(data.get("token"))
        or ""
    )
    if not token:
        raise ValueError("Sub2API 凭据缺少 access_token")
    refresh_token = _clean_str(data.get("refresh_token")) or _clean_str(data.get("refreshToken")) or ""
    user_id = _clean_str(data.get("user_id")) or _clean_str(data.get("userId")) or _clean_str(
        data.get("uid")
    ) or ""
    extra = _merge_headers(data.get("headers"), advanced)
    credential: dict[str, Any] = {
        "base_url": base_url,
        "access_token": token,
        "refresh_token": refresh_token,
        "user_id": user_id,
        "headers": extra,
    }
    profile: dict[str, Any] = {"base_url": base_url, "site": urlsplit(base_url).hostname}
    if user_id:
        profile["uid"] = user_id
    for key in ("nickname", "username", "name", "email"):
        value = _clean_str(data.get(key))
        if value:
            profile["nickname" if key in ("nickname", "name") else key] = value
    return credential, profile


# ---------------------------------------------------------------------------
# WorkBuddy / CodeBuddy
# ---------------------------------------------------------------------------


def _wb_headers(credential: dict[str, Any]) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Authorization": "Bearer " + str(credential.get("accessToken") or ""),
        "Content-Type": "application/json",
        "User-Agent": "WorkBuddy",
        "X-User-Id": str(credential.get("uid") or ""),
    }
    enterprise = credential.get("enterpriseId")
    if enterprise:
        headers["X-Enterprise-Id"] = str(enterprise)
        headers["X-Tenant-Id"] = str(enterprise)
    domain = credential.get("domain")
    if domain:
        headers["X-Domain"] = str(domain)
    headers.update(credential.get("headers") or {})
    return headers


def _wb_status(credential: dict[str, Any]) -> tuple[dict[str, Any], int, Any]:
    url = str(credential.get("endpoint") or "https://copilot.tencent.com").rstrip("/")
    code, body, text = _http(
        "POST", url + "/v2/billing/meter/checkin-activity-status", _wb_headers(credential)
    )
    if code == 401:
        raise ProviderError(
            "服务端拒绝认证（HTTP 401），请检查 WorkBuddy 登录状态或更新凭据",
            result="AUTH_REJECTED",
            details={"http": code},
        )
    if code == 403:
        raise ProviderError(
            "服务端拒绝操作（HTTP 403），请检查账号权限或活动条件",
            result="FORBIDDEN",
            details={"http": code},
        )
    if not 200 <= code < 300:
        raise ProviderError(
            f"查询签到状态失败（HTTP {code}）：{_short(body if body is not None else text)}",
            details={"http": code},
        )
    if not isinstance(body, dict):
        raise ProviderError(
            f"签到状态接口返回异常：{_short(text)}", details={"http": code}
        )
    return body, code, body


def _wb_metrics(body: dict[str, Any]) -> dict[str, Any]:
    checked = _dig(body, "today_checked_in")
    metrics: dict[str, Any] = {}
    active = _dig(body, "active")
    if active is not None:
        metrics["active"] = bool(active) if not isinstance(active, str) else _is_true(active)
    activity_name = _clean_str(_dig(body, "activity_name"))
    if activity_name:
        metrics["activity_name"] = activity_name
    if checked is not None:
        metrics["checked_in"] = _is_true(checked)
    today_credit = _dig(body, "today_credit")
    if today_credit is None:
        today_credit = _dig(body, "daily_credit")
    if today_credit is not None:
        metrics["today_credit"] = today_credit
    for key in ("streak_days", "total_credits", "is_streak_day", "next_streak_day"):
        value = _dig(body, key)
        if value is not None:
            metrics[key] = value
    return metrics


def _wb_status_text(metrics: dict[str, Any]) -> str:
    if metrics.get("active") is False:
        name = metrics.get("activity_name")
        return "签到活动未开启" + (f"（{name}）" if name else "")
    parts: list[str] = []
    checked = metrics.get("checked_in")
    if checked is True:
        parts.append("今日已签到")
    elif checked is False:
        parts.append("今日未签到")
    else:
        parts.append("状态查询成功")
    if metrics.get("today_credit") is not None:
        parts.append(f"今日 +{_fmt_amount(metrics['today_credit'])}")
    if metrics.get("streak_days") is not None:
        parts.append(f"连续 {metrics['streak_days']} 天")
    if metrics.get("total_credits") is not None:
        parts.append(f"累计 {_fmt_amount(metrics['total_credits'])} 积分")
    return "，".join(parts)


def _wb_try_status(credential: dict[str, Any]) -> dict[str, Any] | None:
    try:
        body, _, _ = _wb_status(credential)
        return _wb_metrics(body)
    except ProviderError:
        return None


def _workbuddy_test(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    _check_expired(profile)
    body, _, _ = _wb_status(credential)
    metrics = _wb_metrics(body)
    return _outcome("success", "OK", "连接正常；" + _wb_status_text(metrics), metrics)


def _workbuddy_checkin(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    _check_expired(profile)
    body, _, _ = _wb_status(credential)
    metrics = _wb_metrics(body)
    if metrics.get("active") is False:
        return _outcome("info", "INACTIVE", _wb_status_text(metrics), metrics)
    if metrics.get("checked_in") is True:
        return _outcome("already", "ALREADY", _wb_status_text(metrics), metrics)

    url = str(credential.get("endpoint") or "https://copilot.tencent.com").rstrip("/")
    code, cbody, ctext = _http(
        "POST", url + "/v2/billing/meter/daily-checkin", _wb_headers(credential)
    )
    if code == 401:
        raise ProviderError(
            "服务端拒绝认证（HTTP 401），请检查 WorkBuddy 登录状态或更新凭据",
            result="AUTH_REJECTED",
            details={"http": code},
        )
    if code == 403:
        raise ProviderError(
            "服务端拒绝操作（HTTP 403），请检查账号权限或活动条件",
            result="FORBIDDEN",
            details={"http": code},
        )

    already = code == 400 and isinstance(cbody, dict) and (
        cbody.get("code") == 10001 or "已签" in str(cbody.get("msg") or "")
    )
    if already or (
        200 <= code < 300
        and (
            cbody is None
            or (
                isinstance(cbody, dict)
                and (cbody.get("code") == 10001 or "已签" in str(cbody.get("msg") or ""))
            )
        )
    ):
        fresh = _wb_try_status(credential) or metrics
        return _outcome(
            "already",
            "ALREADY",
            "今日已签过（服务端判定已领取）；" + _wb_status_text(fresh),
            fresh,
        )

    if not 200 <= code < 300:
        msg = cbody.get("msg") if isinstance(cbody, dict) else None
        detail = _short(msg or cbody if cbody is not None else ctext)
        raise ProviderError(
            f"领取失败（HTTP {code}）：{detail}", details={"http": code}
        )

    credit = _dig(cbody, "credit") if isinstance(cbody, dict) else None
    if credit is None and isinstance(cbody, dict):
        credit = _dig(cbody, "today_credit")
    fresh = _wb_try_status(credential) or metrics
    fresh = {**fresh}
    if credit is not None:
        fresh["credit"] = credit
    if credit is not None:
        head = f"成功领取 {_fmt_amount(credit)} 积分"
    elif fresh.get("checked_in") is True:
        head = "领取成功"
    elif isinstance(cbody, dict) and cbody.get("code") in (0, "0"):
        head = "领取成功"
    elif isinstance(cbody, dict) and ("code" in cbody or "msg" in cbody):
        msg = cbody.get("msg") or f"code {cbody.get('code')}"
        raise ProviderError(f"领取失败：{msg}（HTTP {code}）", details={"http": code})
    else:
        raise ProviderError(
            f"未识别的领取返回：{_short(cbody if cbody is not None else ctext)}",
            details={"http": code},
        )
    return _outcome("success", "CLAIMED", head + "；" + _wb_status_text(fresh), fresh)


# ---------------------------------------------------------------------------
# WorkBuddy AI / CodeBuddy AI 国际版
# ---------------------------------------------------------------------------


def _wb_global_endpoint(credential: dict[str, Any], app: str) -> str:
    default = "https://www.codebuddy.ai" if app == "codebuddy_ai" else "https://www.workbuddy.ai"
    return str(credential.get("endpoint") or default).rstrip("/")


def _wb_global_headers(credential: dict[str, Any], app: str) -> dict[str, str]:
    endpoint = _wb_global_endpoint(credential, app)
    host = urlsplit(endpoint).hostname or ""
    token = str(credential.get("accessToken") or "")
    if app == "codebuddy_ai":
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": "Bearer " + token,
            "User-Agent": "WorkBuddy",
            "X-User-Id": str(credential.get("uid") or ""),
            "X-Domain": str(credential.get("domain") or host),
        }
    else:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": "Bearer " + token,
            "User-Agent": "WorkBuddy/5.5.2 WorkBuddy AI/5.5.2 CLI/2.137.1",
            "X-IDE-Type": "WorkBuddy",
            "X-IDE-Name": "WorkBuddy AI",
            "X-IDE-Version": "5.5.2",
            "X-Product": "WorkBuddy AI",
            "X-User-Id": str(credential.get("uid") or ""),
            "X-Domain": str(credential.get("domain") or host),
        }
    enterprise = credential.get("enterpriseId")
    if enterprise:
        headers["X-Enterprise-Id"] = str(enterprise)
        headers["X-Tenant-Id"] = str(enterprise)
    headers.update(credential.get("headers") or {})
    return headers


def _wb_global_packages_total(body: Any) -> int | float | None:
    data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body
    if not isinstance(data, dict):
        return None
    def number(value: Any) -> float | None:
        if isinstance(value, str) and re.fullmatch(r"-?\d+(?:\.\d+)?", value):
            value = float(value)
        return value if type(value) in (int, float) and math.isfinite(value) else None

    available = number(data.get("TotalCredits"))
    if available is not None:
        return round(available, 4)
    packages = data.get("Packages")
    if packages is None:
        packages = data.get("packages")
    if not isinstance(packages, list):
        return None
    total = 0.0
    found = False
    for package in packages:
        if not isinstance(package, dict):
            continue
        for key in ("CycleRemainCapacityPrecise", "CycleRemainCapacity"):
            if key in package:
                value = number(package.get(key))
                if value is not None:
                    total += float(value)
                    found = True
                    break
    if not found:
        return None
    return int(total) if total.is_integer() else round(total, 2)


def _wb_global_raise_for_status(
    code: int, body: Any, text: str, *, unauthorized_message: str = "服务端拒绝认证（HTTP 401），请重新登录 WorkBuddy AI"
) -> None:
    if code == 401:
        raise ProviderError(unauthorized_message, result="AUTH_REJECTED", details={"http": code})
    raw = body if body is not None else text
    blob = _short(raw, 400)
    lowered = blob.lower()
    biz_code = body.get("code") if isinstance(body, dict) else None
    if biz_code in (11140, 40100, 401) or "11140" in lowered or "account restricted" in lowered:
        raise ProviderError(
            "账号触发国际版风控限制，请检查账号状态或稍后再试",
            result="RISK_REJECTED",
            details={"code": biz_code or 11140, "risk": True, "terminal": True, "http": code},
        )
    if "11-128" in lowered or "unapproved channel" in lowered:
        raise ProviderError(
            "请求被国际版渠道风控拦截（11-128），请检查共享代理/出口环境",
            result="RISK_REJECTED",
            details={"code": "11-128", "risk": True, "terminal": False, "http": code},
        )
    if code == 403:
        raise ProviderError(
            f"服务端拒绝操作（HTTP 403）：{_short(raw, 160)}",
            result="FORBIDDEN",
            details={"http": code, "code": biz_code},
        )
    if code >= 500:
        raise ProviderError(
            f"上游服务异常（HTTP {code}）：{_short(raw, 120)}",
            details={"http": code, "retryable": True},
        )


def _wb_global_resource_summary(credential: dict[str, Any], app: str) -> dict[str, Any] | None:
    endpoint = (str(credential.get("endpoint") or "https://www.codebuddy.cn").rstrip("/")
                if app == "workbuddy" else _wb_global_endpoint(credential, app))
    headers = _wb_headers(credential) if app == "workbuddy" else _wb_global_headers(credential, app)
    for path in (
        "/billing/meter/get-user-resource-summary",
        "/v2/billing/meter/get-user-resource-summary",
    ):
        try:
            code, body, text = _http("POST", endpoint + path, headers, json_body={})
        except ProviderError:
            raise
        if code in (404, 405):
            continue
        _wb_global_raise_for_status(code, body, text)
        if not 200 <= code < 300:
            continue
        biz_code = body.get("code") if isinstance(body, dict) else None
        if biz_code not in (None, 0, "0", 200, "200"):
            continue
        return {
            "credits_total": _wb_global_packages_total(body),
            "raw": body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body,
        }
    return None


def _wb_global_status(credential: dict[str, Any], app: str) -> dict[str, Any]:
    endpoint = _wb_global_endpoint(credential, app)
    headers = _wb_global_headers(credential, app)
    first_error: tuple[int, Any, str] | None = None
    for path in (
        "/v2/billing/meter/checkin-activity-status",
        "/billing/meter/checkin-activity-status",
    ):
        code, body, text = _http("POST", endpoint + path, headers, json_body={})
        if code in (404, 405):
            if first_error is None:
                first_error = (code, body, text)
            continue
        _wb_global_raise_for_status(code, body, text)
        if not 200 <= code < 300:
            if first_error is None:
                first_error = (code, body, text)
            continue
        biz_code = body.get("code") if isinstance(body, dict) else None
        if biz_code not in (None, 0, "0", 200, "200"):
            if biz_code in (11140, 40100):
                _wb_global_raise_for_status(code, body, text)
            if first_error is None:
                first_error = (code, body, text)
            continue
        data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body
        metrics = _wb_metrics(body if isinstance(body, dict) else {})
        return {"available": True, "metrics": metrics, "raw": data}
    summary = _wb_global_resource_summary(credential, app)
    if summary is not None:
        return {
            "available": False,
            "metrics": {},
            "credits_total": summary.get("credits_total"),
            "raw": summary.get("raw"),
        }
    if first_error is not None:
        code, body, text = first_error
        detail = _short(body if body is not None else text, 200)
        raise ProviderError(
            f"查询国际版签到状态失败（HTTP {code}）：{detail}",
            details={"http": code},
        )
    raise ProviderError("查询国际版签到状态失败：未找到可用接口")


def _workbuddy_global_test(
    credential: dict[str, Any], profile: dict[str, Any], app: str = "workbuddy_ai"
) -> dict[str, Any]:
    _check_expired(profile)
    status = _wb_global_status(credential, app)
    if status["available"]:
        metrics = status["metrics"]
        return _outcome("success", "OK", "连接正常；" + _wb_status_text(metrics), metrics)
    metrics: dict[str, Any] = {}
    if status.get("credits_total") is not None:
        metrics["credits_total"] = status["credits_total"]
    tail = (
        f"，当前 {_fmt_amount(status['credits_total'])} Credits"
        if status.get("credits_total") is not None
        else ""
    )
    return _outcome(
        "success",
        "OK",
        "连接正常；国际版签到活动暂未开放" + tail,
        metrics,
    )


def _workbuddy_global_checkin(
    credential: dict[str, Any], profile: dict[str, Any], app: str = "workbuddy_ai"
) -> dict[str, Any]:
    _check_expired(profile)
    status = _wb_global_status(credential, app)
    if not status["available"]:
        metrics: dict[str, Any] = {}
        if status.get("credits_total") is not None:
            metrics["credits_total"] = status["credits_total"]
        return _outcome("info", "INACTIVE", "国际版签到活动暂未开放", metrics)
    metrics = status["metrics"]
    if metrics.get("active") is False:
        return _outcome("info", "INACTIVE", _wb_status_text(metrics), metrics)
    if metrics.get("checked_in") is True:
        return _outcome("already", "ALREADY", _wb_status_text(metrics), metrics)

    endpoint = _wb_global_endpoint(credential, app)
    headers = _wb_global_headers(credential, app)
    code, cbody, ctext = _http(
        "POST", endpoint + "/v2/billing/meter/daily-checkin", headers, json_body={}
    )
    _wb_global_raise_for_status(code, cbody, ctext)
    biz_code = cbody.get("code") if isinstance(cbody, dict) else None
    message = ""
    if isinstance(cbody, dict):
        message = str(cbody.get("msg") or cbody.get("message") or "")
    already = (biz_code == 10001) or any(
        marker in message for marker in ("已签", "已领", "already")
    )
    if already:
        fresh = _wb_global_status(credential, app)
        fresh_metrics = fresh.get("metrics") if fresh.get("available") else metrics
        return _outcome("already", "ALREADY", _wb_status_text(fresh_metrics or metrics), fresh_metrics or metrics)
    if biz_code in (41000, 40901):
        return _outcome(
            "info",
            "INACTIVE",
            str(cbody.get("message") or cbody.get("msg") or "当前不可领取"),
            metrics,
        )
    if not 200 <= code < 300:
        raise ProviderError(
            f"领取失败（HTTP {code}）：{_short(cbody if cbody is not None else ctext, 200)}",
            details={"http": code},
        )
    data = cbody.get("data") if isinstance(cbody, dict) and isinstance(cbody.get("data"), dict) else (
        cbody if isinstance(cbody, dict) else {}
    )
    credit = _dig(cbody, "credit") if isinstance(cbody, dict) else None
    if credit is None:
        credit = data.get("credits") or data.get("reward") or data.get("amount")
    if credit is not None:
        fresh = _wb_global_status(credential, app)
        fresh_metrics = dict(fresh.get("metrics") or metrics) if fresh.get("available") else dict(metrics)
        fresh_metrics["credit"] = credit
        return _outcome(
            "success",
            "CLAIMED",
            f"成功领取 {_fmt_amount(credit)} 积分；" + _wb_status_text(fresh_metrics),
            fresh_metrics,
        )
    if biz_code in (0, "0", 200, "200") or not isinstance(cbody, dict):
        fresh = _wb_global_status(credential, app)
        fresh_metrics = dict(fresh.get("metrics") or metrics) if fresh.get("available") else dict(metrics)
        return _outcome("success", "CLAIMED", "领取成功；" + _wb_status_text(fresh_metrics), fresh_metrics)
    raise ProviderError(
        f"领取失败：{message or ('code ' + str(biz_code))}（HTTP {code}）",
        details={"http": code, "code": biz_code},
    )


# ---------------------------------------------------------------------------
# Qoder CN / Qoder Global
# ---------------------------------------------------------------------------


def _derive_id(uid: str, salt: str) -> str:
    return hashlib.md5(f"{salt}:{uid}".encode("utf-8")).hexdigest()


def _qoder_base(credential: dict[str, Any]) -> str:
    return str(credential.get("base_url") or "https://openapi.qoder.com.cn").rstrip("/")


def _qoder_is_global(credential: dict[str, Any]) -> bool:
    host = (urlsplit(_qoder_base(credential)).hostname or "").lower()
    return host.endswith("qoder.sh")


def _qoder_uid(credential: dict[str, Any], profile: dict[str, Any] | None = None) -> str:
    if profile and _clean_str(profile.get("uid")):
        return str(_clean_str(profile.get("uid")))
    if _clean_str(credential.get("uid")):
        return str(_clean_str(credential.get("uid")))
    token = str(credential.get("token") or "")
    payload = _decode_jwt_payload(token) or {}
    payload_data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    uid = (
        _clean_str(payload.get("sub"))
        or _clean_str(payload_data.get("user_id"))
        or _clean_str(payload_data.get("uid"))
        or _clean_str(payload.get("user_id"))
        or _clean_str(payload.get("uid"))
    )
    if uid:
        return uid
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]


def _qoder_headers(
    credential: dict[str, Any], profile: dict[str, Any] | None = None
) -> dict[str, str]:
    base = _qoder_base(credential)
    is_global = _qoder_is_global(credential)
    uid = _qoder_uid(credential, profile)
    website = "https://qoder.com" if is_global else "https://qoder.com.cn"
    user_agent = "Qoder/1.1.64" if is_global else "QoderWork/1.1.64"
    request_id = f"{_derive_id(uid, 'req')}-{int(time.time() * 1000) % 1_000_000:06d}"
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "User-Agent": user_agent,
        "Cosy-ClientType": "10",
        "Authorization": "Bearer " + str(credential.get("token") or ""),
        "X-Request-ID": request_id,
        "X-Machine-ID": _derive_id(uid, "machine"),
        "X-Session-ID": _derive_id(uid, "session"),
        "Origin": website,
        "Referer": website + "/",
    }
    headers.update(credential.get("headers") or {})
    return headers


def _qoder_region_label(credential: dict[str, Any]) -> str:
    return "Qoder 国际版" if _qoder_is_global(credential) else "Qoder CN"


def _qoder_campaigns(
    credential: dict[str, Any], profile: dict[str, Any] | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    base = _qoder_base(credential)
    code, body, text = _http(
        "GET", base + "/sash/api/v1/me/campaigns", _qoder_headers(credential, profile)
    )
    if code == 401:
        raise ProviderError(
            f"登录态被拒绝（HTTP 401），请重新登录{_qoder_region_label(credential)}获取新令牌",
            result="AUTH_REJECTED",
            details={"http": code},
        )
    if code == 403:
        raise ProviderError(
            "请求被拒绝（HTTP 403），请确认账号资格后重试",
            result="FORBIDDEN",
            details={"http": code},
        )
    if code != 200:
        raise ProviderError(
            f"查询活动失败（HTTP {code}）：{_short(body if body is not None else text)}",
            details={"http": code},
        )
    if not isinstance(body, dict):
        raise ProviderError(f"活动接口返回异常：{_short(text)}", details={"http": code})
    rows = body.get("campaigns")
    if not isinstance(rows, list):
        nested = _dig(body, "campaigns")
        rows = nested if isinstance(nested, list) else []
    campaigns = [row for row in rows if isinstance(row, dict)]
    return body, campaigns


def _qoder_quota_usage(
    credential: dict[str, Any], profile: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    base = _qoder_base(credential)
    headers = _qoder_headers(credential, profile)
    code, body, _ = _http("GET", base + "/api/v2/quota/usage", headers)
    if code != 200 or not isinstance(body, dict):
        return None
    total_remaining = 0.0
    found = False
    for key in ("userQuota", "addOnQuota", "bonusQuota", "trialQuota"):
        bucket = body.get(key)
        if isinstance(bucket, dict):
            rem = _amount_or_none(bucket.get("remaining"))
            if rem is not None:
                total_remaining += rem
                found = True
    if not found:
        return None
    return {"credits_total": round(total_remaining, 2)}


def _qoder_daily_status(
    credential: dict[str, Any], profile: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    base = _qoder_base(credential)
    headers = _qoder_headers(credential, profile)
    code, body, text = _http(
        "GET", base + "/sash/api/v1/me/daily-check-in/status", headers
    )
    if code in (404, 405, 410):
        return None
    if code == 401:
        raise ProviderError(
            f"登录态被拒绝（HTTP 401），请重新登录{_qoder_region_label(credential)}获取新令牌",
            result="AUTH_REJECTED",
            details={"http": code},
        )
    if code != 200 or not isinstance(body, dict):
        return None
    payload = body.get("data") if isinstance(body.get("data"), dict) else body
    if not isinstance(payload, dict):
        return None
    status = str(payload.get("status") or "")
    last = _epoch(payload.get("lastClaimedAt")) or 0
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    last_day = (
        datetime.fromtimestamp(last, TZ).strftime("%Y-%m-%d") if last > 0 else ""
    )
    checked = status == "CLAIMED" and (last_day == today if last_day else True)
    active = status in ("CLAIMABLE", "CLAIMED")
    return {
        "status": status or "UNKNOWN",
        "active": active,
        "checked_in": checked,
        "claimable": status == "CLAIMABLE" and not checked,
        "reward_credits": _amount_or_none(payload.get("rewardCredits")),
        "total_reward_credits": _amount_or_none(payload.get("totalRewardCredits")),
        "streak_days": _amount_or_none(payload.get("currentStreakDays")),
        "total_claim_days": _amount_or_none(payload.get("totalClaimDays")),
        "reward_expires_at": _epoch(payload.get("rewardExpiresAt")),
        "raw": payload,
    }


def _qoder_daily_claim(
    credential: dict[str, Any], profile: dict[str, Any] | None = None
) -> dict[str, Any]:
    base = _qoder_base(credential)
    code, body, text = _http(
        "POST",
        base + "/sash/api/v1/me/daily-check-in/claim",
        _qoder_headers(credential, profile),
        json_body={},
    )
    if code == 401:
        raise ProviderError(
            f"登录态被拒绝（HTTP 401），请重新登录{_qoder_region_label(credential)}获取新令牌",
            result="AUTH_REJECTED",
            details={"http": code},
        )
    if code == 403:
        raise ProviderError(
            "领取被拒绝（HTTP 403），请确认账号资格后重试",
            result="FORBIDDEN",
            details={"http": code},
        )
    data = body if isinstance(body, dict) else {}
    if isinstance(data.get("data"), dict):
        data = data["data"]
    message = str(body.get("message") or body.get("msg") or "") if isinstance(body, dict) else ""
    if code != 200:
        if any(marker in message.lower() for marker in ("already", "已签", "已领")):
            return {"already": True, "message": message, "raw": body}
        raise ProviderError(
            f"每日签到领取失败（HTTP {code}）：{message or _short(body if body is not None else text, 160)}",
            details={"http": code},
        )
    if data.get("status") not in (None, "", "CLAIMED", "SUCCESS", "OK") or (
        isinstance(body, dict) and body.get("code") not in (None, 0, "0", 200, "200")
    ):
        if any(marker in message.lower() for marker in ("already", "已签", "已领")):
            return {"already": True, "message": message, "raw": body}
    credit = None
    for key in ("credit", "credits", "rewardCredits", "reward", "amount"):
        if key in data and data.get(key) is not None:
            credit = _amount_or_none(data.get(key))
            if credit is not None:
                break
    return {"already": False, "credit": credit, "message": message, "raw": data}


def _campaign_amount(campaign: dict[str, Any]) -> Any:
    benefit = campaign.get("benefit")
    return _amount_or_none(benefit.get("amount")) if isinstance(benefit, dict) else None


def _epoch(value: Any) -> float | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            ts = float(text)
        except ValueError:
            try:
                moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
            return moment.timestamp()
    else:
        return None
    if ts > 10**12:
        ts /= 1000.0
    return ts if ts > 0 else None


def _campaign_active(campaign: dict[str, Any], now: float) -> bool:
    start, end = _epoch(campaign.get("startAt")), _epoch(campaign.get("endAt"))
    if start is not None and now < start:
        return False
    return not (end is not None and now >= end)


def _campaign_ts(value: Any) -> str:
    ts = _epoch(value)
    if ts is None:
        return ""
    return datetime.fromtimestamp(ts, TZ).strftime("%m-%d %H:%M")


def _campaign_window(campaign: dict[str, Any]) -> str | None:
    start, end = _campaign_ts(campaign.get("startAt")), _campaign_ts(campaign.get("endAt"))
    if start and end:
        return f"{start} ~ {end}"
    if end:
        return f"截止 {end}"
    return None


def _campaign_key(campaign: dict[str, Any]) -> str:
    return str(campaign.get("campaignKey") or campaign.get("campaignId") or "?")


def _qoder_summary(campaigns: list[dict[str, Any]], now: float) -> dict[str, Any]:
    benefit = [c for c in campaigns if c.get("actionType") == "CLAIM_BENEFIT"]
    active = [c for c in benefit if _campaign_active(c, now)]
    claimable = [c for c in active if c.get("claimStatus") == "CLAIMABLE"]
    claimed = [c for c in active if c.get("claimStatus") == "CLAIMED"]
    others = [c for c in active if c not in claimable and c not in claimed]
    rows = []
    for campaign in campaigns[:30]:
        row: dict[str, Any] = {
            "id": _campaign_key(campaign),
            "action": campaign.get("actionType") or "?",
            "status": campaign.get("claimStatus") or "?",
            "active": _campaign_active(campaign, now),
        }
        amount = _campaign_amount(campaign)
        if amount is not None:
            row["amount"] = amount
        window = _campaign_window(campaign)
        if window:
            row["window"] = window
        rows.append(row)
    return {
        "campaign_count": len(campaigns),
        "active_count": len(active),
        "claimable_count": len(claimable),
        "claimed_count": len(claimed),
        "other_count": len(others),
        "claimable_credits": _sum_amounts([_campaign_amount(c) for c in claimable]),
        "claimed_credits": _sum_amounts([_campaign_amount(c) for c in claimed]),
        "campaigns": rows,
        "_claimable": claimable,
        "_claimed": claimed,
        "_others": others,
    }


def _qoder_public_summary(summary: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in summary.items() if not k.startswith("_")}


def _qoder_message(
    summary: dict[str, Any], prefix: str = "连接正常；", daily: dict[str, Any] | None = None
) -> str:
    claimable_count = summary["claimable_count"]
    claimed_count = summary["claimed_count"]
    if claimable_count:
        text = f"{prefix}可领取 {claimable_count} 个活动"
        if summary.get("claimable_credits") is not None:
            text += f"（共 {_fmt_amount(summary['claimable_credits'])} Credits）"
        if claimed_count:
            text += f"，已领取 {claimed_count} 个"
    elif claimed_count:
        text = f"{prefix}本周期已领取 {claimed_count} 个活动"
        if summary.get("claimed_credits") is not None:
            text += f"（共 {_fmt_amount(summary['claimed_credits'])} Credits）"
    elif summary.get("other_count"):
        text = f"{prefix}有 {summary['other_count']} 个活动当前不可领取"
    else:
        text = f"{prefix}当前没有可领取的 Credits 活动"
    if daily:
        reward = daily.get("reward_credits")
        reward_text = f"{_fmt_amount(reward)} Credits" if reward is not None else "Credits"
        if daily.get("claimable"):
            text += f"；每日签到可领 {reward_text}"
        elif daily.get("checked_in"):
            text += "；每日签到今日已签"
    return text


def _qoder_daily_details(daily: dict[str, Any] | None) -> dict[str, Any]:
    if not daily:
        return {}
    out: dict[str, Any] = {
        "daily_status": daily.get("status"),
        "daily_checked_in": daily.get("checked_in"),
    }
    if daily.get("reward_credits") is not None:
        out["daily_reward_credits"] = daily["reward_credits"]
    if daily.get("total_reward_credits") is not None:
        out["total_reward_credits"] = daily["total_reward_credits"]
    if daily.get("streak_days") is not None:
        out["daily_streak_days"] = daily["streak_days"]
    return out


def _qoder_test(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    _check_expired(profile)
    _, campaigns = _qoder_campaigns(credential, profile)
    summary = _qoder_summary(campaigns, time.time())
    daily: dict[str, Any] | None = None
    try:
        daily = _qoder_daily_status(credential, profile)
    except ProviderError as exc:
        if exc.result == "AUTH_REJECTED":
            raise
    details = _qoder_public_summary(summary)
    details.update(_qoder_daily_details(daily))
    return _outcome(
        "success", "OK", _qoder_message(summary, daily=daily), details
    )


def _qoder_checkin(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    _check_expired(profile)
    _, campaigns = _qoder_campaigns(credential, profile)
    summary = _qoder_summary(campaigns, time.time())
    details = _qoder_public_summary(summary)
    claimable = summary["_claimable"]
    claimed = summary["_claimed"]
    others = summary["_others"]

    if not claimable:
        daily: dict[str, Any] | None = None
        daily_error: str | None = None
        try:
            daily = _qoder_daily_status(credential, profile)
        except ProviderError as exc:
            if exc.result == "AUTH_REJECTED":
                raise
            daily_error = exc.message
        if daily:
            details.update(_qoder_daily_details(daily))
        if daily and daily.get("claimable"):
            claim_result = _qoder_daily_claim(credential, profile)
            if claim_result.get("already"):
                return _outcome(
                    "already", "ALREADY", "每日签到今日已签", details
                )
            credit = claim_result.get("credit")
            if credit is None:
                credit = daily.get("reward_credits")
            if credit is not None:
                details["credits"] = credit
                details["reward_credits"] = credit
                msg = f"每日签到成功，领取 {_fmt_amount(credit)} Credits"
            else:
                msg = "每日签到成功"
            return _outcome("success", "CLAIMED", msg, details)
        if claimed:
            msg = f"本周期已领取 {len(claimed)} 个活动"
            if summary.get("claimed_credits") is not None:
                msg += f"（共 {_fmt_amount(summary['claimed_credits'])} Credits）"
            return _outcome("already", "ALREADY", msg, details)
        if daily and daily.get("checked_in"):
            return _outcome("already", "ALREADY", "每日签到今日已签", details)
        if others:
            return _outcome(
                "info",
                "PENDING",
                f"活动存在但当前不可领取（{len(others)} 个）",
                details,
            )
        if daily_error:
            details["daily_error"] = daily_error
        return _outcome(
            "info", "INACTIVE", "当前没有可领取的 Credits 活动（活动可能已结束）", details
        )

    base = _qoder_base(credential)
    headers = _qoder_headers(credential, profile)
    claimed_keys: list[str] = []
    failures: list[str] = []
    total: Any = None
    for campaign in claimable:
        key = _campaign_key(campaign)
        campaign_id = campaign.get("campaignId") or campaign.get("campaignKey")
        if not campaign_id:
            failures.append(f"{key}: 缺少 campaignId")
            continue
        url = base + "/sash/api/v1/me/campaigns/" + quote(str(campaign_id), safe="") + "/claim"
        code, cbody, ctext = _http("POST", url, headers, content=b"")
        if code == 401:
            raise ProviderError(
                f"登录态被拒绝（HTTP 401），请重新登录{_qoder_region_label(credential)}获取新令牌",
                result="AUTH_REJECTED",
                details={"http": code},
            )
        if code == 403:
            raise ProviderError(
                "领取被拒绝（HTTP 403），请确认账号资格后重试",
                result="FORBIDDEN",
                details={"http": code},
            )
        data = (
            cbody.get("data")
            if isinstance(cbody, dict) and isinstance(cbody.get("data"), dict)
            else cbody
        )
        ok = code == 200 and isinstance(data, dict) and data.get("status") == "CLAIMED"
        if not ok:
            detail = _short(cbody if cbody is not None else ctext, 160)
            failures.append(f"{key}: HTTP {code} {detail}")
            continue
        amount = _campaign_amount(data) if isinstance(data, dict) else None
        if amount is None:
            amount = _campaign_amount(campaign)
        if amount is not None:
            total = amount if total is None else total + amount
        claimed_keys.append(key)

    details["claimed_keys"] = claimed_keys
    if total is not None:
        details["credits"] = total
    if failures:
        details["failures"] = failures
        if claimed_keys:
            amount_text = (
                f"共 {_fmt_amount(total)} Credits"
                if total is not None
                else f"{len(claimed_keys)} 个活动"
            )
            msg = (
                f"部分领取成功（{len(claimed_keys)} 个，{amount_text}），"
                f"失败：{'；'.join(failures)}"
            )
        else:
            msg = "领取失败：" + "；".join(failures)
        return _outcome("failed", "ERROR", msg, details)

    if total is not None:
        msg = f"成功领取 {_fmt_amount(total)} Credits（{'、'.join(claimed_keys)}）"
    else:
        msg = f"成功领取 {len(claimed_keys)} 个活动（{'、'.join(claimed_keys)}）"
    return _outcome("success", "CLAIMED", msg, details)


# ---------------------------------------------------------------------------
# Trae CN / Trae Global
# ---------------------------------------------------------------------------


def _trae_endpoint(credential: dict[str, Any], profile: dict[str, Any] | None = None) -> str:
    endpoint = _clean_str(credential.get("endpoint"))
    if endpoint:
        return endpoint.rstrip("/")
    if profile and profile.get("region") == "global":
        return "https://grow-normal.trae.ai"
    return "https://api.trae.cn"


def _trae_is_global(credential: dict[str, Any], profile: dict[str, Any] | None) -> bool:
    endpoint = _trae_endpoint(credential, profile)
    host = (urlsplit(endpoint).hostname or "").lower()
    return host.endswith("trae.ai")


def _trae_headers(
    credential: dict[str, Any], profile: dict[str, Any] | None = None
) -> dict[str, str]:
    token = str(credential.get("token") or "")
    version = _clean_str(credential.get("app_version")) or "3.3.65"
    payload = _decode_jwt_payload(token) or {}
    payload_data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    uid = (
        _clean_str(profile.get("uid") if profile else None)
        or _clean_str(payload_data.get("user_id"))
        or _clean_str(payload_data.get("userId"))
        or _clean_str(payload.get("sub"))
        or _clean_str(payload.get("user_id"))
        or ""
    )
    trace_id = secrets.token_hex(16)
    headers = {
        "Accept": "*/*",
        "Accept-Language": "zh-CN",
        "Content-Type": "application/json",
        "Authorization": "Cloud-IDE-JWT " + token,
        "User-Agent": "VSCode 1.107.1 (TRAE SOLO CN)",
        "x-market-client-id": "VSCode 1.107.1",
        "x-user-region": "CN",
        "x-lgw-req-sdk-type": "3",
        "package-type": "stable_cn",
        "x-request-id": str(uuid.uuid4()),
        "x-lscbd-aid": "787976",
        "x-lscbd-platform": "linux",
        "app-version": version,
        "x-app-version": version,
        "x-tt-trace-id": f"00-{trace_id[:16]}-01",
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "no-cors",
        "sec-fetch-site": "none",
    }
    if uid:
        headers["x-market-user-id"] = uid
        headers["vscode-sessionid"] = _derive_id(uid, "session")
    device_id = _clean_str(credential.get("device_id"))
    if device_id:
        headers["x-device-id"] = device_id
    headers.update(credential.get("headers") or {})
    return headers


def _trae_region_label(credential: dict[str, Any], profile: dict[str, Any] | None) -> str:
    return "Trae 国际版" if _trae_is_global(credential, profile) else "Trae CN"


def _trae_call(
    credential: dict[str, Any], profile: dict[str, Any] | None, path: str
) -> dict[str, Any]:
    endpoint = _trae_endpoint(credential, profile)
    code, data, text = _http(
        "POST",
        endpoint + path,
        _trae_headers(credential, profile),
        json_body={"req_source": 1},
    )
    label = _trae_region_label(credential, profile)
    if code == 401:
        raise ProviderError(
            f"登录态被拒绝（HTTP 401），请重新登录 {label} 获取新令牌",
            result="AUTH_REJECTED",
            details={"http": code},
        )
    if code == 403:
        raise ProviderError(
            "服务端拒绝操作（HTTP 403），请检查账号状态或稍后重试",
            result="FORBIDDEN",
            details={"http": code},
        )
    if not 200 <= code < 300:
        raise ProviderError(
            f"接口返回异常（HTTP {code}）：{_short(data if data is not None else text)}",
            details={"http": code},
        )
    if not isinstance(data, dict):
        raise ProviderError(f"接口返回不是 JSON：{_short(text)}", details={"http": code})
    return data


def _trae_business_error(
    data: dict[str, Any], profile: dict[str, Any] | None = None
) -> None:
    code = data.get("code")
    if code == 0:
        return
    label = "Trae 国际版" if profile and profile.get("region") == "global" else "Trae CN"
    if code == 1001:
        raise ProviderError(
            f"服务端无法认证（code 1001），请重新登录 {label} 客户端获取新令牌",
            result="AUTH_REJECTED",
            details={"code": code},
        )
    if code == 9074:
        raise ProviderError(
            "当前参与人数过多被限流（code 9074），已进入风控冷却，避免继续请求加重风控",
            status="failed",
            result="RISK_REJECTED",
            details={
                "code": code,
                "risk": True,
                "terminal": True,
                "retryable": False,
                "cooldown_reason": "Trae 风控限流（code 9074）",
            },
        )
    if code == 9004:
        raise ProviderError(
            "领取被拒绝（code 9004）：缺少有效设备 ID。请使用一键登录或在详情中重置设备",
            details={"code": code, "risk": True},
        )
    message = _clean_str(data.get("message")) or "无消息"
    raise ProviderError(
        f"业务失败 code={code}：{message}", result="ERROR", details={"code": code}
    )


def _trae_metrics(data: dict[str, Any]) -> dict[str, Any]:
    metrics: dict[str, Any] = {}
    if "checked_in" in data:
        metrics["checked_in"] = _is_true(data.get("checked_in"))
    for key in ("credits", "extra_credits", "enable"):
        if key in data and data.get(key) is not None:
            metrics[key] = data.get(key)
    if "did_checked_in" in data:
        metrics["did_checked_in"] = _is_true(data.get("did_checked_in"))
    return metrics


def _trae_message(metrics: dict[str, Any], prefix: str = "连接正常；") -> str:
    checked = metrics.get("checked_in")
    if checked is True:
        text = prefix + "今日已签到"
    elif checked is False:
        text = prefix + "今日尚未签到"
    else:
        text = prefix + "状态查询成功"
    if metrics.get("credits") is not None:
        text += f"，当前 {_fmt_amount(metrics['credits'])} Credits"
    if metrics.get("extra_credits") is not None:
        text += f"（额外 {_fmt_amount(metrics['extra_credits'])}）"
    return text


def _trae_test(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    _check_expired(profile)
    try:
        data = _trae_call(credential, profile, "/trae/api/v2/ug/checkin_credits/status")
    except ProviderError as exc:
        if _trae_is_global(credential, profile) and exc.details.get("http") in (404, 405):
            return _outcome(
                "info",
                "UNSUPPORTED",
                "连接正常；Trae 国际版暂未开放签到积分接口",
                {"region": "global", "checkin_supported": False},
            )
        raise
    if data.get("code") == 9095:
        return _outcome("success", "OK", "连接正常；今日已签到", {"checked_in": True})
    _trae_business_error(data, profile)
    metrics = _trae_metrics(data)
    return _outcome("success", "OK", _trae_message(metrics), metrics)


def _trae_checkin(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    _check_expired(profile)
    try:
        status = _trae_call(credential, profile, "/trae/api/v2/ug/checkin_credits/status")
    except ProviderError as exc:
        if _trae_is_global(credential, profile) and exc.details.get("http") in (404, 405):
            return _outcome(
                "info",
                "UNSUPPORTED",
                "Trae 国际版暂未开放签到积分接口",
                {"region": "global", "checkin_supported": False},
            )
        raise
    if status.get("code") == 9095:
        return _outcome("already", "ALREADY", "今日已签到（9095）", {"checked_in": True})
    _trae_business_error(status, profile)
    metrics = _trae_metrics(status)
    if metrics.get("checked_in") is True:
        return _outcome("already", "ALREADY", _trae_message(metrics), metrics)

    claim = _trae_call(credential, profile, "/trae/api/v2/ug/checkin_credits/claim")
    if claim.get("code") == 9095:
        return _outcome(
            "already",
            "ALREADY",
            "今日已签到（9095）；" + _trae_message(metrics, prefix=""),
            {**metrics, "checked_in": True},
        )
    _trae_business_error(claim, profile)
    claim_metrics = _trae_metrics(claim)
    confirmed = claim_metrics.get("checked_in") is True
    fresh_metrics: dict[str, Any] | None = None
    if not confirmed:
        for wait in (1.0, 2.0):
            time.sleep(wait)
            try:
                fresh = _trae_call(credential, profile, "/trae/api/v2/ug/checkin_credits/status")
                _trae_business_error(fresh, profile)
            except ProviderError:
                break
            fresh_metrics = _trae_metrics(fresh)
            if fresh_metrics.get("checked_in") is True:
                confirmed = True
                break

    if not confirmed:
        return _outcome(
            "info",
            "PENDING",
            "领取已提交但状态尚未确认，请稍后点击测试查看结果",
            {**metrics, **claim_metrics, "submitted": True},
        )

    details = dict(metrics)
    details.update({k: v for k, v in claim_metrics.items() if v is not None})
    if fresh_metrics:
        details.update({k: v for k, v in fresh_metrics.items() if v is not None})
        details["checked_in"] = True
    credit = claim_metrics.get("credits")
    head = f"成功领取 {_fmt_amount(credit)} Credits" if credit is not None else "领取成功"
    return _outcome("success", "CLAIMED", head + "；" + _trae_message(details, prefix=""), details)


# ---------------------------------------------------------------------------
# New API / Sub2API 中转站
# ---------------------------------------------------------------------------


def _relay_base(credential: dict[str, Any]) -> str:
    base = _clean_str(credential.get("base_url"))
    if not base:
        raise ProviderError("缺少站点地址", result="ERROR")
    return base.rstrip("/")


def relay_has_session(app: str, credential: dict[str, Any]) -> bool:
    """Whether a relay account has a logged-in web session (required for check-in)."""
    if app == OPENAI_APP:
        return False
    if app in NEWAPI_FAMILY_APPS:
        return bool(_clean_str(credential.get("cookie")) or _clean_str(credential.get("token")))
    if app == "voapi":
        return bool(_clean_str(credential.get("token")) or _clean_str(credential.get("access_token")))
    if app == "sub2api":
        return bool(_clean_str(credential.get("access_token")))
    return True


def _relay_key_headers(credential: dict[str, Any]) -> dict[str, str]:
    key = _clean_str(credential.get("api_key"))
    if not key:
        raise ProviderError("缺少 API Key", result="AUTH_REJECTED")
    headers = {
        "Accept": "application/json",
        "Authorization": "Bearer " + key,
        "User-Agent": _WEB_UA,
    }
    headers.update(credential.get("headers") or {})
    return headers


def _relay_key_test(credential: dict[str, Any]) -> dict[str, Any]:
    base = _relay_base(credential)
    code, body, text = _http("GET", base + "/v1/models", _relay_key_headers(credential), relay=True)
    if code in (401, 403):
        raise ProviderError(
            f"API Key 无效或已被拒绝（HTTP {code}）",
            result="AUTH_REJECTED",
            details={"http": code},
        )
    if code == 404:
        raise ProviderError("站点未提供 /v1/models 接口，请检查站点地址", details={"http": code})
    if code >= 400:
        raise ProviderError(f"模型接口返回异常（HTTP {code}）：{_short(body if body is not None else text, 160)}", details={"http": code})
    rows = body.get("data") if isinstance(body, dict) else body
    if not isinstance(rows, list) or not rows:
        raise ProviderError("模型列表为空，无法验证 API Key", details={"http": code})
    count = len(rows)
    details = {"api_key_only": True, "models_count": count, "key_multiplier": credential.get("key_multiplier")}
    return _outcome("success", "OK", f"连接正常；API Key 有效，共 {count} 个模型", details)


def _relay_cookie_from_response(response: httpx.Response) -> str:
    try:
        parts = [f"{key}={value}" for key, value in response.cookies.items()]
    except Exception:
        parts = []
    return "; ".join(parts)


_RELAY_VARIANT_SPECS: dict[str, dict[str, Any]] = {
    "newapi": {
        "label": "New API",
        "user_headers": ("New-Api-User",),
        "checkin_paths": ("/api/user/checkin",),
    },
    "oneapi": {
        "label": "One API",
        "user_headers": ("One-Api-User", "New-Api-User"),
        "checkin_paths": ("/api/user/checkin",),
    },
    "veloera": {
        "label": "Veloera",
        "user_headers": ("Veloera-User", "New-Api-User"),
        "checkin_paths": ("/api/user/check_in", "/api/user/checkin"),
    },
    "donehub": {
        "label": "Done-Hub",
        "user_headers": ("Rix-Api-User", "New-Api-User"),
        "checkin_paths": ("/api/user/checkin", "/api/user/check_in"),
    },
    "onehub": {
        "label": "One-Hub",
        "user_headers": ("New-Api-User", "One-Api-User"),
        "checkin_paths": ("/api/user/checkin",),
    },
    "anyrouter": {
        "label": "AnyRouter",
        "user_headers": ("New-Api-User",),
        "checkin_paths": ("/api/user/sign_in", "/api/user/checkin"),
    },
    "agentrouter": {
        "label": "AgentRouter",
        "user_headers": ("New-Api-User",),
        "checkin_paths": ("/api/user/sign_in", "/api/user/checkin"),
    },
    "wong": {
        "label": "WONG 公益站",
        "user_headers": ("New-Api-User",),
        "checkin_paths": ("/api/user/checkin",),
    },
    "rixapi": {
        "label": "Rix-API",
        "user_headers": ("Rix-Api-User", "New-Api-User"),
        "checkin_paths": ("/api/user/checkin",),
    },
    "superapi": {
        "label": "Super-API",
        "user_headers": ("New-Api-User",),
        "checkin_paths": ("/api/user/checkin",),
    },
    "shellapi": {
        "label": "Shell API",
        "user_headers": ("New-Api-User", "One-Api-User"),
        "checkin_paths": ("/api/user/checkin",),
    },
}


def _relay_variant_spec(app: str) -> dict[str, Any]:
    return _RELAY_VARIANT_SPECS.get(app) or _RELAY_VARIANT_SPECS["newapi"]


def _newapi_headers(credential: dict[str, Any], app: str = "newapi") -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": _WEB_UA,
    }
    cookie = _clean_str(credential.get("cookie"))
    if cookie:
        headers["Cookie"] = cookie
    token = _clean_str(credential.get("token"))
    if token:
        headers["Authorization"] = "Bearer " + token
    user_id = _clean_str(credential.get("user_id"))
    if user_id:
        for hdr in _relay_variant_spec(app)["user_headers"]:
            headers[hdr] = user_id
    headers.update(credential.get("headers") or {})
    return headers


def _newapi_parse(body: Any) -> tuple[bool, str, dict[str, Any]]:
    if not isinstance(body, dict):
        return False, "响应不是 JSON", {}
    success = body.get("success")
    if success is None:
        code = body.get("code")
        success = code in (None, 0, "0", 200, "200")
    message = str(body.get("message") or body.get("msg") or "")
    data = body.get("data")
    return bool(success), message, data if isinstance(data, dict) else {}


def _newapi_self(credential: dict[str, Any], app: str = "newapi") -> dict[str, Any]:
    base = _relay_base(credential)
    code, body, text = _http("GET", base + "/api/user/self", _newapi_headers(credential, app), relay=True)
    if code == 401:
        raise ProviderError(
            "New API 登录态已失效（HTTP 401），请重新登录站点",
            result="AUTH_REJECTED",
            details={"http": code},
        )
    if code == 403:
        raise ProviderError(
            f"New API 请求被拒绝（HTTP 403）：{_short(body if body is not None else text, 160)}",
            result="FORBIDDEN",
            details={"http": code},
        )
    if code != 200:
        raise ProviderError(
            f"查询 New API 账号失败（HTTP {code}）：{_short(body if body is not None else text, 200)}",
            details={"http": code},
        )
    ok, message, data = _newapi_parse(body)
    if not ok:
        if code == 401:
            raise ProviderError(f"New API 登录态已失效：{message}", result="AUTH_REJECTED")
        raise ProviderError(f"New API 返回失败：{message or _short(body, 160)}")
    return data


def _newapi_checkin_status(credential: dict[str, Any], app: str = "newapi") -> dict[str, Any] | None:
    base = _relay_base(credential)
    spec = _relay_variant_spec(app)
    path = spec["checkin_paths"][0]
    code, body, text = _http("GET", base + path, _newapi_headers(credential, app), relay=True)
    if code == 401:
        raise ProviderError(
            "New API 登录态已失效（HTTP 401），请重新登录站点",
            result="AUTH_REJECTED",
            details={"http": code},
        )
    if code in (404, 405):
        return None
    if code != 200:
        return None
    ok, message, data = _newapi_parse(body)
    if not ok:
        lowered = message.lower()
        if "not enabled" in lowered or "未开启" in message or "未开放" in message:
            return {"enabled": False, "message": message}
        return None
    stats = data.get("stats") if isinstance(data.get("stats"), dict) else {}
    checked = stats.get("checked_in_today")
    if checked is None:
        checked = data.get("checked_in_today")
    return {
        "enabled": data.get("enabled", True),
        "checked_in": _is_true(checked) if checked is not None else None,
        "min_quota": data.get("min_quota"),
        "max_quota": data.get("max_quota"),
        "total_checkins": stats.get("total_checkins"),
        "total_quota": stats.get("total_quota"),
        "message": message,
        "raw": data,
    }


def _newapi_test(credential: dict[str, Any], profile: dict[str, Any], app: str = "newapi") -> dict[str, Any]:
    self_data = _newapi_self(credential, app)
    status = _newapi_checkin_status(credential, app)
    details: dict[str, Any] = {}
    name = (
        _clean_str(self_data.get("display_name"))
        or _clean_str(self_data.get("username"))
        or _clean_str(profile.get("nickname"))
        or _clean_str(profile.get("uid"))
    )
    if name:
        details["username"] = name
    quota = self_data.get("quota")
    if isinstance(quota, (int, float)) and not isinstance(quota, bool):
        details["quota"] = quota
    if type(self_data.get("balance")) in (float, int):
        details["balance"] = self_data["balance"]
    message = "连接正常"
    if name:
        message += f"；账号 {name}"
    if isinstance(quota, (int, float)) and not isinstance(quota, bool):
        message += f"；余额 {_fmt_amount(quota)}"
    if status is not None:
        if status.get("enabled") is False:
            message += "；站点未开启签到"
            details["checkin_enabled"] = False
        elif status.get("checked_in") is True:
            message += "；今日已签到"
            details["checked_in"] = True
        elif status.get("checked_in") is False:
            message += "；今日尚未签到"
            details["checked_in"] = False
        if status.get("total_checkins") is not None:
            details["total_checkins"] = status["total_checkins"]
        if status.get("total_quota") is not None:
            details["total_checkin_quota"] = status["total_quota"]
    else:
        message += "；未检测到签到状态接口"
    return _outcome("success", "OK", message, details)


def _newapi_checkin(credential: dict[str, Any], profile: dict[str, Any], app: str = "newapi") -> dict[str, Any]:
    spec = _relay_variant_spec(app)
    label = spec["label"]
    status = _newapi_checkin_status(credential, app)
    details: dict[str, Any] = {}
    if status is None and app == "newapi":
        return _outcome(
            "info",
            "UNSUPPORTED",
            f"站点未提供 {label} 标准签到接口（{spec['checkin_paths'][0]}）",
            details,
        )
    if isinstance(status, dict) and status.get("enabled") is False:
        return _outcome("info", "INACTIVE", status.get("message") or "站点未开启签到功能", details)
    if isinstance(status, dict) and status.get("checked_in") is True:
        if status.get("total_checkins") is not None:
            details["total_checkins"] = status["total_checkins"]
        if status.get("total_quota") is not None:
            details["total_checkin_quota"] = status["total_quota"]
        return _outcome("already", "ALREADY", "今日已签到", details)

    base = _relay_base(credential)
    code, body, text = 404, None, ""
    for path in spec["checkin_paths"]:
        code, body, text = _http("POST", base + path, _newapi_headers(credential, app), json_body={}, relay=True)
        if code not in (404, 405):
            break
    if code in (404, 405):
        return _outcome(
            "info",
            "UNSUPPORTED",
            f"站点未提供 {label} 签到接口（{spec['checkin_paths'][0]}）",
            details,
        )
    if code == 401:
        raise ProviderError(
            f"{label} 登录态已失效（HTTP 401），请重新登录站点",
            result="AUTH_REJECTED",
            details={"http": code},
        )
    if code == 403:
        raise ProviderError(
            f"签到请求被拒绝（HTTP 403）：{_short(body if body is not None else text, 160)}",
            result="FORBIDDEN",
            details={"http": code},
        )
    ok, message, data = _newapi_parse(body)
    lowered = message.lower()
    if any(marker in lowered for marker in ("already checked", "already", "已签")) or any(
        marker in message for marker in ("已签", "已领")
    ):
        return _outcome("already", "ALREADY", message or "今日已签到", details)
    if not ok or not (200 <= code < 300):
        raise ProviderError(
            f"{label} 签到失败：{message or _short(body if body is not None else text, 200)}",
            details={"http": code},
        )
    quota = data.get("quota_awarded") if data.get("quota_awarded") is not None else data.get("quota")
    if isinstance(quota, (int, float)) and not isinstance(quota, bool):
        details["credits"] = quota
        details["quota_awarded"] = quota
    if data.get("checkin_date"):
        details["checkin_date"] = data.get("checkin_date")
    msg = (
        f"签到成功，获得 {_fmt_amount(quota)} 额度"
        if isinstance(quota, (int, float)) and not isinstance(quota, bool)
        else (message or "签到成功")
    )
    return _outcome("success", "CLAIMED", msg, details)


def _sub2api_headers(credential: dict[str, Any]) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": _WEB_UA,
        "Authorization": "Bearer " + str(credential.get("access_token") or ""),
    }
    headers.update(credential.get("headers") or {})
    return headers


def _sub2api_parse(body: Any) -> tuple[bool, str, dict[str, Any]]:
    if not isinstance(body, dict):
        return False, "响应不是 JSON", {}
    if "success" in body:
        ok = bool(body.get("success"))
        message = str(body.get("message") or body.get("msg") or "")
    else:
        code = body.get("code")
        ok = code in (0, "0", 200, "200")
        message = str(body.get("message") or body.get("msg") or body.get("reason") or "")
    data = body.get("data")
    if not isinstance(data, dict):
        data = body if body.get("data") is None else {}
    return ok, message, data


def _sub2api_request(
    credential: dict[str, Any], method: str, path: str, json_body: Any = None
) -> tuple[int, Any, str]:
    base = _relay_base(credential)
    kwargs: dict[str, Any] = {}
    if json_body is not None:
        kwargs["json_body"] = json_body
    return _http(method, base + path, _sub2api_headers(credential), relay=True, **kwargs)


def _sub2api_me(credential: dict[str, Any]) -> dict[str, Any]:
    last: tuple[int, Any, str] | None = None
    for path in ("/api/v1/auth/me", "/api/v1/user/profile"):
        code, body, text = _sub2api_request(credential, "GET", path)
        if code == 401:
            raise ProviderError(
                "Sub2API 登录态已失效（HTTP 401），请重新登录站点",
                result="AUTH_REJECTED",
                details={"http": code},
            )
        if code in (404, 405):
            last = (code, body, text)
            continue
        if code == 403:
            raise ProviderError(
                f"Sub2API 请求被拒绝（HTTP 403）：{_short(body if body is not None else text, 160)}",
                result="FORBIDDEN",
                details={"http": code},
            )
        if code != 200:
            raise ProviderError(
                f"查询 Sub2API 账号失败（HTTP {code}）：{_short(body if body is not None else text, 200)}",
                details={"http": code},
            )
        ok, message, data = _sub2api_parse(body)
        if not ok:
            raise ProviderError(f"Sub2API 返回失败：{message or _short(body, 160)}")
        user = data.get("user") if isinstance(data.get("user"), dict) else data
        return user
    code, body, text = last or (0, None, "")
    raise ProviderError(
        f"查询 Sub2API 账号失败（HTTP {code}）：{_short(body if body is not None else text, 160)}",
        details={"http": code},
    )


def _sub2api_test(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    user = _sub2api_me(credential)
    details: dict[str, Any] = {}
    email = _clean_str(user.get("email")) or _clean_str(profile.get("email"))
    username = _clean_str(user.get("username")) or _clean_str(user.get("name"))
    if email:
        details["email"] = email
    if username:
        details["username"] = username
    for key in ("balance", "quota", "credits", "remaining"):
        value = user.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            details[key] = value
            break
    msg = "连接正常"
    if username or email:
        msg += "；账号 " + (username or email or "")
    if "balance" in details:
        msg += f"；余额 {_fmt_amount(details['balance'])}"
    return _outcome("success", "OK", msg, details)


def _sub2api_checked_flag(data: Any) -> bool | None:
    if not isinstance(data, dict):
        return None
    for holder in (data, data.get("data") if isinstance(data.get("data"), dict) else {}, data.get("status") if isinstance(data.get("status"), dict) else {}):
        if not isinstance(holder, dict):
            continue
        for key in (
            "checked_in_today",
            "checkedInToday",
            "checked_in",
            "checkedIn",
            "checked_today",
            "already_checked_in",
            "alreadyCheckedIn",
        ):
            if key in holder:
                return _is_true(holder.get(key))
    return None


def _sub2api_checkin(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    tz = "Asia/Shanghai"
    protocols: list[dict[str, Any]] = [
        {
            "name": "sub2api-pro",
            "status": "/api/v1/redeem/checkin/status",
            "claim": "/api/v1/redeem/checkin",
            "claim_body": None,
        },
        {
            "name": "user-checkin-status",
            "status": f"/api/v1/user/checkin/status?timezone={tz}",
            "claim": "/api/v1/user/checkin",
            "claim_body": None,
        },
        {
            "name": "hiyo-checkin",
            "status": f"/api/v1/checkin?timezone={tz}",
            "claim": f"/api/v1/checkin?timezone={tz}",
            "claim_body": None,
        },
        {
            "name": "user-checkin",
            "status": f"/api/v1/user/checkin?timezone={tz}",
            "claim": f"/api/v1/user/checkin?timezone={tz}",
            "claim_body": None,
        },
        {
            "name": "ai-router-checkin",
            "status": f"/api/v1/user/daily-checkin?timezone={tz}",
            "claim": f"/api/v1/user/daily-checkin?timezone={tz}",
            "claim_body": None,
        },
    ]
    found_status: dict[str, Any] | None = None
    chosen: dict[str, Any] | None = None
    status_data: dict[str, Any] = {}
    for protocol in protocols:
        code, body, text = _sub2api_request(credential, "GET", protocol["status"])
        if code == 401:
            raise ProviderError(
                "Sub2API 登录态已失效（HTTP 401），请重新登录站点",
                result="AUTH_REJECTED",
                details={"http": code},
            )
        if code in (404, 405):
            continue
        if code != 200:
            continue
        ok, message, data = _sub2api_parse(body)
        if not ok:
            lowered = message.lower()
            if any(k in lowered for k in ("disabled", "not enabled", "未开启", "未开放")):
                return _outcome("info", "INACTIVE", message or "站点未开启签到", {"protocol": protocol["name"]})
            if any(k in lowered for k in ("role", "forbidden", "无权限")):
                return _outcome("info", "FORBIDDEN", message, {"protocol": protocol["name"]})
            continue
        chosen = protocol
        status_data = data
        found_status = {"ok": True, "message": message, "data": data}
        break
    if chosen is None or found_status is None:
        return _outcome(
            "info",
            "UNSUPPORTED",
            "未检测到可用的 Sub2API 签到接口（该站点可能未开启签到）",
        )
    enabled = status_data.get("enabled")
    if enabled is False:
        return _outcome("info", "INACTIVE", "站点未开启签到", {"protocol": chosen["name"]})
    checked = _sub2api_checked_flag(status_data)
    details: dict[str, Any] = {"protocol": chosen["name"]}
    if checked is True:
        return _outcome("already", "ALREADY", "今日已签到", details)
    reward_min = status_data.get("reward_min") or status_data.get("min_reward")
    reward_max = status_data.get("reward_max") or status_data.get("max_reward")
    if reward_min is not None and reward_max is not None:
        details["reward_range"] = f"{reward_min}–{reward_max}"

    claim_body = chosen["claim_body"]
    code, body, text = _sub2api_request(credential, "POST", chosen["claim"], json_body=claim_body)
    if code == 401:
        raise ProviderError(
            "Sub2API 登录态已失效（HTTP 401），请重新登录站点",
            result="AUTH_REJECTED",
            details={"http": code},
        )
    if code == 403:
        _, message, data = _sub2api_parse(body)
        reason = str(body.get("reason") if isinstance(body, dict) else "")
        if any(k in (reason + message).lower() for k in ("already", "disabled", "role", "forbidden")):
            if any(k in (reason + message).lower() for k in ("already", "done")):
                return _outcome("already", "ALREADY", message or "今日已签到", details)
            return _outcome("info", "INACTIVE", message or "当前账号不可签到", details)
        raise ProviderError(
            f"Sub2API 签到被拒绝（HTTP 403）：{message or _short(body if body is not None else text, 160)}",
            result="FORBIDDEN",
            details={"http": code},
        )
    _, message, data = _sub2api_parse(body)
    if not isinstance(body, dict):
        raise ProviderError(f"Sub2API 签到返回异常：{_short(text, 160)}", details={"http": code})
    reason = str(body.get("reason") or "")
    lowered = (reason + " " + message).lower()
    if any(k in lowered for k in ("already_checked", "already checked", "already_checked_today", "已签", "已领")):
        return _outcome("already", "ALREADY", message or "今日已签到", details)
    if code in (403, 409) and any(k in lowered for k in ("disabled", "role_forbidden", "role forbidden")):
        return _outcome("info", "INACTIVE", message or "当前账号不可签到", details)
    ok, _, _ = _sub2api_parse(body)
    if not ok or not (200 <= code < 300):
        raise ProviderError(
            f"Sub2API 签到失败：{message or _short(body, 200)}",
            details={"http": code},
        )
    reward = None
    for key in ("reward_amount", "rewardAmount", "reward", "credits", "amount"):
        if data.get(key) is not None:
            reward = _amount_or_none(data.get(key))
            if reward is not None:
                break
    if reward is None and isinstance(body.get("reward_amount"), (int, float)):
        reward = _amount_or_none(body.get("reward_amount"))
    if reward is not None:
        details["credits"] = reward
        details["reward_amount"] = reward
    for key in ("new_balance", "newBalance", "balance", "checked_in_at", "checkedInAt"):
        if data.get(key) is not None:
            details[key] = data[key]
    msg = (
        f"签到成功，获得 {_fmt_amount(reward)} 额度"
        if reward is not None
        else (message or "签到成功")
    )
    return _outcome("success", "CLAIMED", msg, details)


# ---------------------------------------------------------------------------
# 一键登录凭据构造
# ---------------------------------------------------------------------------


def _expiry_from(token_data: dict[str, Any], *, expires_keys: tuple[str, ...]) -> tuple[str | None, float | None, Any]:
    for key in expires_keys:
        value = token_data.get(key)
        if value not in (None, ""):
            text, ts = normalize_expiry(value)
            return text, ts, value
    for key in ("expiresIn", "expires_in", "expireIn"):
        value = token_data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            ts = time.time() + float(value)
            return _format_ts(ts), ts, ts
    return None, None, None


def workbuddy_login_credential(
    *,
    token: str,
    uid: str,
    refresh_token: str | None = None,
    token_data: dict[str, Any] | None = None,
    account_info: dict[str, Any] | None = None,
    endpoint: str = "https://www.codebuddy.cn",
    app_id: str = "workbuddy",
) -> tuple[dict[str, Any], dict[str, Any]]:
    token_data = token_data or {}
    info = account_info or {}
    endpoint = endpoint.rstrip("/")
    host = urlsplit(endpoint).hostname or ""
    is_global = host.endswith("workbuddy.ai") or host.endswith("codebuddy.ai")
    credential: dict[str, Any] = {
        "accessToken": token,
        "uid": uid,
        "endpoint": endpoint,
        "headers": {},
    }
    if refresh_token:
        credential["refreshToken"] = refresh_token
    enterprise = _clean_str(info.get("enterpriseId")) or _clean_str(token_data.get("enterpriseId"))
    if enterprise:
        credential["enterpriseId"] = enterprise
    domain = _clean_str(token_data.get("domain")) or _clean_str(info.get("domain"))
    if is_global:
        domain = host
    if domain:
        credential["domain"] = domain

    profile: dict[str, Any] = {
        "uid": uid,
        "endpoint": endpoint,
        "region": "global" if is_global else "cn",
    }
    if is_global:
        profile["login_app"] = app_id
    nickname = (
        _clean_str(info.get("nickname"))
        or _clean_str(info.get("name"))
        or _clean_str(info.get("screenName"))
    )
    if nickname:
        profile["nickname"] = nickname
    email = _clean_str(info.get("email")) or _clean_str(info.get("mail"))
    if email:
        profile["email"] = email
    phone = _mask_phone(info.get("phoneNumber") or info.get("phone"))
    if phone:
        profile["phone"] = phone
    if enterprise:
        profile["enterprise_id"] = enterprise
    enterprise_name = _clean_str(info.get("enterpriseName"))
    if enterprise_name:
        profile["enterprise_name"] = enterprise_name
    if domain:
        profile["domain"] = domain
    exp_text, exp_ts, _ = _expiry_from(
        token_data, expires_keys=("expiresAt", "expires_at", "expiredAt", "expireAt")
    )
    if exp_text is None:
        payload = _decode_jwt_payload(token) or {}
        if payload.get("exp") is not None:
            exp_text, exp_ts = normalize_expiry(payload.get("exp"))
    if exp_text:
        profile["expires_at"] = exp_text
        profile["expires_ts"] = exp_ts
    return credential, profile


def qoder_login_credential(
    *,
    token: str,
    userinfo: dict[str, Any],
    token_data: dict[str, Any] | None = None,
    refresh_token: str | None = None,
    base_url: str = "https://openapi.qoder.com.cn",
) -> tuple[dict[str, Any], dict[str, Any]]:
    token_data = token_data or {}
    base_url = base_url.rstrip("/")
    is_global = (urlsplit(base_url).hostname or "").lower().endswith("qoder.sh")
    credential: dict[str, Any] = {
        "token": token,
        "base_url": base_url,
        "headers": {},
    }
    if refresh_token:
        credential["refresh_token"] = refresh_token

    payload = _decode_jwt_payload(token) or {}
    payload_data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    uid = (
        _clean_str(userinfo.get("id"))
        or _clean_str(userinfo.get("uid"))
        or _clean_str(userinfo.get("userId"))
        or _clean_str(payload.get("sub"))
        or _clean_str(payload_data.get("user_id"))
        or ""
    )
    profile: dict[str, Any] = {
        "base_url": base_url,
        "region": "global" if is_global else "cn",
    }
    if uid:
        profile["uid"] = uid
    nickname = (
        _clean_str(userinfo.get("name"))
        or _clean_str(userinfo.get("nickname"))
        or _clean_str(userinfo.get("displayName"))
        or _clean_str(userinfo.get("preferred_username"))
    )
    if nickname:
        profile["nickname"] = nickname
    email = _clean_str(userinfo.get("email")) or _clean_str(userinfo.get("mail"))
    if email:
        profile["email"] = email
    if userinfo.get("phone"):
        phone = _mask_phone(userinfo.get("phone"))
        if phone:
            profile["phone"] = phone
    exp_text, exp_ts, _ = _expiry_from(
        token_data, expires_keys=("expires_at", "expiresAt", "expiredAt", "expireAt")
    )
    if exp_text is None and payload.get("exp") is not None:
        exp_text, exp_ts = normalize_expiry(payload.get("exp"))
    if exp_text:
        profile["expires_at"] = exp_text
        profile["expires_ts"] = exp_ts
    return credential, profile


def trae_login_credential(
    *,
    token: str,
    refresh_token: str,
    uid: str | None = None,
    nickname: str | None = None,
    expires_raw: Any = None,
    device: dict[str, Any],
    app_version: str = "3.3.65",
    endpoint: str = "https://api.trae.cn",
    region: str = "cn",
) -> tuple[dict[str, Any], dict[str, Any]]:
    endpoint = endpoint.rstrip("/")
    credential: dict[str, Any] = {
        "token": token,
        "refresh_token": refresh_token,
        "device_id": str(device.get("device_id") or ""),
        "machine_id": str(device.get("machine_id") or ""),
        "device_public_key": str(device.get("public_key_pem") or ""),
        "device_private_key": str(device.get("private_key_pem") or ""),
        "app_version": app_version,
        "endpoint": endpoint,
        "headers": {},
    }
    payload = _decode_jwt_payload(token) or {}
    payload_data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    final_uid = (
        _clean_str(uid)
        or _clean_str(payload_data.get("user_id"))
        or _clean_str(payload_data.get("userId"))
        or _clean_str(payload.get("sub"))
        or _clean_str(payload.get("user_id"))
        or ""
    )
    profile: dict[str, Any] = {"source": "oauth", "region": region}
    if final_uid:
        profile["uid"] = final_uid
    if nickname:
        profile["nickname"] = nickname
    tenant = _clean_str(payload_data.get("tenant_id")) or _clean_str(payload.get("tenant_id"))
    if tenant:
        profile["tenant_id"] = tenant
    if expires_raw in (None, "") and payload.get("exp") is not None:
        expires_raw = payload.get("exp")
    exp_text, exp_ts = normalize_expiry(expires_raw)
    if exp_text:
        profile["expires_at"] = exp_text
        profile["expires_ts"] = exp_ts
    device_id = credential["device_id"]
    if device_id:
        tail = device_id[-4:] if len(device_id) >= 4 else device_id
        profile["device_hint"] = "••••" + tail
        profile["device_configured"] = True
    else:
        profile["device_configured"] = False
    if app_version:
        profile["app_version"] = app_version
    return credential, profile


def _parse_minimax_code(text: str, advanced: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any]]:
    access_token = ""
    refresh_token = ""
    expires_raw: Any = None
    raw_obj: dict[str, Any] = {}
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            raise ValueError("MiniMax Code 凭据 JSON 格式错误") from None
        if not isinstance(parsed, dict):
            raise ValueError("MiniMax Code 凭据应为 JSON 对象")
        raw_obj = parsed
        access_token = (
            _clean_str(parsed.get("access_token"))
            or _clean_str(parsed.get("accessToken"))
            or _clean_str(parsed.get("token"))
            or ""
        )
        refresh_token = (
            _clean_str(parsed.get("refresh_token"))
            or _clean_str(parsed.get("refreshToken"))
            or ""
        )
        expires_raw = parsed.get("expires_at") or parsed.get("expiresAt")
    else:
        token = re.sub(r"^Bearer\s+", "", text.strip(), flags=re.I)
        access_token = token

    if not access_token and not refresh_token:
        raise ValueError("请提供 MiniMax Code 的 access_token 或 refresh_token")

    exp_str, exp_ts = normalize_expiry(expires_raw)
    jwt_claims: dict[str, Any] = {}
    if access_token.count(".") == 2:
        try:
            payload_b64 = access_token.split(".")[1]
            payload_b64 += "=" * (-len(payload_b64) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))
            if isinstance(decoded, dict):
                jwt_claims = decoded
                if exp_ts is None and decoded.get("exp"):
                    exp_str, exp_ts = normalize_expiry(decoded.get("exp"))
        except Exception:
            pass

    credential: dict[str, Any] = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": int(exp_ts) if exp_ts else 0,
    }
    if advanced:
        credential["headers"] = dict(advanced)

    profile: dict[str, Any] = {}
    uid = _clean_str(raw_obj.get("uid")) or _clean_str(jwt_claims.get("sub")) or _clean_str(jwt_claims.get("user_id"))
    email = _clean_str(raw_obj.get("email")) or _clean_str(jwt_claims.get("email"))
    nickname = _clean_str(raw_obj.get("nickname")) or _clean_str(jwt_claims.get("name"))
    if uid:
        profile["uid"] = uid
    if email:
        profile["email"] = email
    if nickname:
        profile["nickname"] = nickname
    if exp_str:
        profile["expires_at"] = exp_str
    return credential, profile


# ---------------------------------------------------------------------------
# MiniMax Code（海螺）
# ---------------------------------------------------------------------------

_MINIMAX_ACCOUNT_BASE = "https://account.minimax.cn"
_MINIMAX_SIGNIN_BASE = "https://agent.minimax.cn/minimax-cloud/api/v1/signin"
_MINIMAX_OAUTH_FORM = {
    "client_id": "mcode-public",
    "scope": "agent.default",
    "audience": "agent-backend",
}


def _minimax_ensure_token(credential: dict[str, Any]) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
    access_token = str(credential.get("access_token") or "").strip()
    refresh_token = str(credential.get("refresh_token") or "").strip()
    expires_at = float(credential.get("expires_at") or 0)
    if expires_at > 10**12:
        expires_at /= 1000.0
    now = time.time()
    if access_token and (expires_at <= 0 or expires_at - 120 > now):
        return access_token, None, None
    if not refresh_token:
        if access_token:
            return access_token, None, None
        raise ProviderError("未配置有效令牌，请重新授权 MiniMax Code", result="AUTH_EXPIRED")

    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        **_MINIMAX_OAUTH_FORM,
    }
    code, body, _text = _http(
        "POST",
        f"{_MINIMAX_ACCOUNT_BASE}/oauth2/token",
        {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        content=urlencode(form).encode("utf-8"),
    )
    if code != 200 or not isinstance(body, dict) or not isinstance(body.get("access_token"), str):
        err_msg = ""
        if isinstance(body, dict):
            err_msg = str(body.get("error_description") or body.get("error") or "")
        raise ProviderError(
            f"刷新 MiniMax 令牌失败：{err_msg or f'HTTP {code}'}",
            result="AUTH_EXPIRED",
            details={"http": code, "terminal": code in (400, 401)},
        )
    new_access = body["access_token"].strip()
    new_refresh = str(body.get("refresh_token") or "").strip() or refresh_token
    expires_in = int(body.get("expires_in") or 3600)
    new_exp = int(time.time()) + expires_in
    cred_patch = {
        "access_token": new_access,
        "refresh_token": new_refresh,
        "expires_at": new_exp,
    }
    prof_patch = {"expires_at": _format_ts(new_exp)}
    return new_access, cred_patch, prof_patch


def _minimax_call(action: str, token: str, credential: dict[str, Any]) -> dict[str, Any]:
    url = f"{_MINIMAX_SIGNIN_BASE}/{action}?timezone_id={quote('Asia/Shanghai', safe='')}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        **(credential.get("headers") or {}),
    }
    if action == "claim":
        code, body, _text = _http("POST", url, headers, json_body={})
    else:
        code, body, _text = _http("GET", url, headers)
    if code == 401:
        raise ProviderError("MiniMax 令牌已失效，请重新授权", result="AUTH_EXPIRED", details={"http": 401})
    if code == 429:
        raise ProviderError("请求过于频繁，请稍后重试", result="RATE_LIMITED", details={"http": 429, "retryable": True})
    if code != 200 or not isinstance(body, dict):
        raise ProviderError(f"MiniMax 签到接口异常（HTTP {code}）", result="ERROR", details={"http": code})
    base_resp = body.get("base_resp") if isinstance(body.get("base_resp"), dict) else {}
    if base_resp.get("code") not in (None, 0):
        raise ProviderError(
            f"MiniMax 拒绝请求（{base_resp.get('code')}）：{base_resp.get('msg') or '未知错误'}",
            result="ERROR",
            details={"code": base_resp.get("code")},
        )
    data = body.get("data")
    return data if isinstance(data, dict) else {}


def _minimax_summarize(data: dict[str, Any]) -> dict[str, Any]:
    days = data.get("days") if isinstance(data.get("days"), list) else []
    today = next((d for d in days if isinstance(d, dict) and d.get("is_today")), None)
    st = today.get("status") if isinstance(today, dict) else None
    claimed_total = sum(
        int(d.get("points") or 0) + int(d.get("bonus_points") or 0)
        for d in days
        if isinstance(d, dict) and d.get("status") == 1
    )
    return {
        "claimable": st == 2,
        "day_no": today.get("day_no") if isinstance(today, dict) else None,
        "today_status": st,
        "today_points": today.get("points") if isinstance(today, dict) else None,
        "bonus_points": today.get("bonus_points") if isinstance(today, dict) else None,
        "expire_at_ms": today.get("expire_at_ms") if isinstance(today, dict) else None,
        "total_reward_credits": claimed_total if days else None,
    }


def _minimax_test(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    token, cred_patch, prof_patch = _minimax_ensure_token(credential)
    data = _minimax_call("status", token, credential)
    summary = _minimax_summarize(data)
    state = "今日可签" if summary["claimable"] else "今日已签"
    pts = summary.get("today_points")
    msg = f"连接正常 · {state}" + (f"（今日 {pts} 积分）" if pts is not None else "")
    out = _outcome("success", "OK", msg, summary)
    if cred_patch:
        out["_credential_patch"] = cred_patch
    if prof_patch:
        out["_profile_patch"] = prof_patch
    return out


def _minimax_checkin(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    token, cred_patch, prof_patch = _minimax_ensure_token(credential)
    status_data = _minimax_call("status", token, credential)
    panel = _minimax_summarize(status_data)
    if not panel["claimable"]:
        pts = panel.get("today_points")
        msg = "今日已签到" + (f"（+{pts} 积分）" if pts is not None else "")
        out = _outcome("already", "ALREADY_CHECKED_IN", msg, panel)
    else:
        claim_data = _minimax_call("claim", token, credential)
        claim_result = claim_data.get("claim_result")
        pts = claim_data.get("points") if claim_data.get("points") is not None else panel.get("today_points")
        day_no = claim_data.get("day_no") if claim_data.get("day_no") is not None else panel.get("day_no")
        details = {
            **panel,
            "claim_result": claim_result,
            "reward_credits": pts,
            "day_no": day_no,
            "expire_at_ms": claim_data.get("expire_at_ms") or panel.get("expire_at_ms"),
        }
        if claim_result == 1:
            msg = f"签到成功，领取 +{pts} 积分" + (f"（第 {day_no} 天）" if day_no is not None else "")
            out = _outcome("success", "CLAIMED", msg, details)
        elif claim_result == 2:
            out = _outcome("already", "ALREADY_CHECKED_IN", "今日已签到", details)
        else:
            raise ProviderError(f"MiniMax 签到返回未确认状态（claim_result={claim_result}）", result="ERROR", details=details)
    if cred_patch:
        out["_credential_patch"] = cred_patch
    if prof_patch:
        out["_profile_patch"] = prof_patch
    return out


# ---------------------------------------------------------------------------
# 华为云码道（CodeArts）
# ---------------------------------------------------------------------------

_CODEARTS_API_BASE = "https://snap-access.cn-north-4.myhuaweicloud.com"
_CODEARTS_STS_URL = "https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens"
_CODEARTS_CLIENT_ID = "vscode-codebot"
_CODEARTS_SIGN_ALG = "SDK-HMAC-SHA256"
_CODEARTS_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def _parse_codearts(text: str, advanced: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_obj: dict[str, Any] = {}
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            raise ValueError("CodeArts 凭据 JSON 格式错误") from None
        if not isinstance(parsed, dict):
            raise ValueError("CodeArts 凭据应为 JSON 对象")
        raw_obj = parsed
    elif "|" in text:
        parts = [p.strip() for p in text.strip().split("|")]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            raise ValueError("简写格式需为 AK|SK 或 AK|SK|STS")
        raw_obj = {
            "access_key_id": parts[0],
            "secret_access_key": parts[1],
            "security_token": parts[2] if len(parts) >= 3 else "",
        }
    else:
        raise ValueError("请粘贴 CodeArts 凭据 JSON 或 AK|SK|STS")

    oauth = raw_obj.get("oauth_context") if isinstance(raw_obj.get("oauth_context"), dict) else {}
    pkce = oauth.get("pkce_pair") if isinstance(oauth.get("pkce_pair"), dict) else {}
    dpop = oauth.get("dpop_key_pair") if isinstance(oauth.get("dpop_key_pair"), dict) else {}
    jwk = dpop.get("private_key_jwk") if isinstance(dpop.get("private_key_jwk"), dict) else {}
    if not jwk and isinstance(raw_obj.get("dpop_jwk"), dict):
        jwk = raw_obj["dpop_jwk"]

    ak = _clean_str(raw_obj.get("access_key_id") or raw_obj.get("accessKeyId") or raw_obj.get("ak")) or ""
    sk = _clean_str(raw_obj.get("secret_access_key") or raw_obj.get("secretAccessKey") or raw_obj.get("sk")) or ""
    sts = _clean_str(raw_obj.get("security_token") or raw_obj.get("securityToken") or raw_obj.get("sts")) or ""
    if not ak or not sk:
        raise ValueError("CodeArts 凭据缺少 access_key_id 或 secret_access_key")

    refresh_token = _clean_str(raw_obj.get("refresh_token") or raw_obj.get("refreshToken")) or ""
    code_verifier = _clean_str(raw_obj.get("code_verifier") or pkce.get("code_verifier")) or ""
    client_id = _clean_str(raw_obj.get("client_id") or oauth.get("client_id")) or _CODEARTS_CLIENT_ID
    domain_id = _clean_str(raw_obj.get("domain_id") or raw_obj.get("domainId")) or ""
    exp_str, exp_ts = normalize_expiry(raw_obj.get("expires_at") or raw_obj.get("expiresAt"))

    credential: dict[str, Any] = {
        "access_key_id": ak,
        "secret_access_key": sk,
        "security_token": sts,
        "domain_id": domain_id,
        "expires_at": int(exp_ts) if exp_ts else 0,
        "refresh_token": refresh_token,
        "code_verifier": code_verifier,
        "client_id": client_id,
        "dpop_jwk": jwk if isinstance(jwk, dict) and jwk.get("d") else {},
    }
    if advanced:
        credential["headers"] = dict(advanced)

    profile: dict[str, Any] = {"uid": ak[:12]}
    if domain_id:
        profile["domain_id"] = domain_id
    if exp_str:
        profile["expires_at"] = exp_str
    return credential, profile


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _codearts_dpop_proof(jwk: dict[str, Any], method: str, url: str) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    scalar = int.from_bytes(_b64url_decode(str(jwk.get("d") or "")), "big")
    key = ec.derive_private_key(scalar, ec.SECP256R1())
    nums = key.public_key().public_numbers()
    header = {
        "alg": "ES256",
        "typ": "dpop+jwt",
        "jwk": {
            "kty": "EC",
            "crv": "P-256",
            "x": _b64url(nums.x.to_bytes(32, "big")),
            "y": _b64url(nums.y.to_bytes(32, "big")),
        },
    }
    payload = {
        "htm": method.upper(),
        "htu": url,
        "iat": int(time.time()),
        "jti": secrets.token_hex(32),
    }
    signing_input = (
        f"{_b64url(json.dumps(header, separators=(',', ':'), ensure_ascii=False).encode('utf-8'))}."
        f"{_b64url(json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode('utf-8'))}"
    )
    der = key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    r_val, s_val = decode_dss_signature(der)
    raw_sig = r_val.to_bytes(32, "big") + s_val.to_bytes(32, "big")
    return f"{signing_input}.{_b64url(raw_sig)}"


def _codearts_ensure_fresh(
    credential: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    exp = float(credential.get("expires_at") or 0)
    if exp > 10**12:
        exp /= 1000.0
    if exp <= 0 or exp - 300 > time.time():
        return credential, None, None
    refresh_token = str(credential.get("refresh_token") or "").strip()
    code_verifier = str(credential.get("code_verifier") or "").strip()
    jwk = credential.get("dpop_jwk") if isinstance(credential.get("dpop_jwk"), dict) else {}
    if not (refresh_token and code_verifier and jwk.get("d")):
        return credential, None, None

    proof = _codearts_dpop_proof(jwk, "POST", _CODEARTS_STS_URL)
    form = {
        "client_id": str(credential.get("client_id") or _CODEARTS_CLIENT_ID),
        "code_verifier": code_verifier,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    code, body, raw_text = _http(
        "POST",
        _CODEARTS_STS_URL,
        {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "DPoP": proof,
        },
        content=urlencode(form).encode("utf-8"),
    )
    if code < 200 or code >= 300 or not isinstance(body, dict):
        lower = (json.dumps(body, ensure_ascii=False) if isinstance(body, dict) else raw_text).lower()
        terminal = any(k in lower for k in ("sts5.1806", "refresh token has been used", "invalid_grant", "expiredrefreshtoken"))
        raise ProviderError(
            f"CodeArts 刷新凭据失败（HTTP {code}）",
            result="AUTH_EXPIRED",
            details={"http": code, "terminal": terminal},
        )
    cred_obj = body.get("credential") if isinstance(body.get("credential"), dict) else body
    new_ak = _clean_str(cred_obj.get("access_key_id") or cred_obj.get("access")) or credential["access_key_id"]
    new_sk = _clean_str(cred_obj.get("secret_access_key") or cred_obj.get("secret")) or credential["secret_access_key"]
    new_sts = _clean_str(cred_obj.get("security_token") or cred_obj.get("securitytoken")) or credential.get("security_token", "")
    new_rt = _clean_str(body.get("refresh_token") or cred_obj.get("refresh_token")) or refresh_token
    exp_str, exp_ts = normalize_expiry(cred_obj.get("expires_at") or body.get("expires_at"))
    if not exp_ts and body.get("expires_in"):
        exp_ts = time.time() + int(body["expires_in"])
        exp_str = _format_ts(exp_ts)
    cred_patch = {
        "access_key_id": new_ak,
        "secret_access_key": new_sk,
        "security_token": new_sts,
        "refresh_token": new_rt,
        "expires_at": int(exp_ts) if exp_ts else int(exp),
    }
    prof_patch = {"expires_at": exp_str} if exp_str else None
    merged = {**credential, **cred_patch}
    return merged, cred_patch, prof_patch


def _codearts_sign_headers(
    method: str,
    url: str,
    headers: dict[str, str],
    body_bytes: bytes,
    credential: dict[str, Any],
) -> dict[str, str]:
    ak = str(credential.get("access_key_id") or "").strip()
    sk = str(credential.get("secret_access_key") or "").strip()
    if not ak or not sk:
        raise ProviderError("CodeArts 凭据缺少 AK/SK", result="AUTH_EXPIRED")

    items: list[tuple[str, str]] = []

    def put(name: str, value: str) -> None:
        low = name.lower()
        for idx, (existing, _) in enumerate(items):
            if existing.lower() == low:
                items[idx] = (existing, value)
                return
        items.append((name, value))

    for k, v in headers.items():
        put(k, v)
    if not any(k.lower() == "user-agent" for k, _ in items):
        put("User-Agent", "huaweicloud-usdk-python/3.0")
    if credential.get("security_token"):
        put("X-Security-Token", str(credential["security_token"]))
    if credential.get("domain_id"):
        put("X-Domain-Id", str(credential["domain_id"]))
    if not any(k.lower() == "x-sdk-date" for k, _ in items):
        put("X-Sdk-Date", datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"))

    parsed = urlsplit(url)
    sdk_date = next(v for k, v in items if k.lower() == "x-sdk-date")
    canonical = sorted(((k.lower(), v.strip()) for k, v in items), key=lambda x: x[0])
    canonical_headers = "".join(f"{k}:{v}\n" for k, v in canonical)
    signed_headers = ";".join(k for k, _ in canonical)

    payload_hash = (
        hashlib.sha256(body_bytes).hexdigest()
        if method.upper() in ("PUT", "PATCH", "POST")
        else _CODEARTS_EMPTY_SHA256
    )
    path = parsed.path or "/"
    segments = [quote(seg, safe="-_.~") for seg in path.split("/")]
    canonical_uri = "/".join(segments)
    if not canonical_uri.endswith("/"):
        canonical_uri += "/"
    query_pairs = []
    if parsed.query:
        for part in parsed.query.split("&"):
            if not part:
                continue
            if "=" in part:
                qk, qv = part.split("=", 1)
            else:
                qk, qv = part, ""
            query_pairs.append((quote(qk, safe="-_.~"), quote(qv, safe="-_.~")))
    query_pairs.sort()
    canonical_query = "&".join(f"{qk}={qv}" for qk, qv in query_pairs)

    canonical_req = "\n".join(
        [method.upper(), canonical_uri, canonical_query, canonical_headers, signed_headers, payload_hash]
    )
    string_to_sign = "\n".join(
        [_CODEARTS_SIGN_ALG, sdk_date, hashlib.sha256(canonical_req.encode("utf-8")).hexdigest()]
    )
    sig = hmac.new(sk.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    put("Authorization", f"{_CODEARTS_SIGN_ALG} Access={ak}, SignedHeaders={signed_headers}, Signature={sig}")
    return {k: v for k, v in items}


def _codearts_request(
    credential: dict[str, Any],
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    url = f"{_CODEARTS_API_BASE}{path}"
    body_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8") if payload is not None else b""
    base_headers: dict[str, str] = {"Accept": "application/json", **(credential.get("headers") or {})}
    if payload is not None:
        base_headers["Content-Type"] = "application/json"
    if extra_headers:
        base_headers.update(extra_headers)
    signed = _codearts_sign_headers(method, url, base_headers, body_bytes, credential)
    code, body, _text = _http(method, url, signed, content=body_bytes if payload is not None else None)
    if code in (401, 403):
        raise ProviderError(f"CodeArts 鉴权失败（HTTP {code}），请更新 AK/SK/STS", result="AUTH_EXPIRED", details={"http": code})
    if code == 429:
        raise ProviderError("CodeArts 请求过于频繁，请稍后重试", result="RATE_LIMITED", details={"http": 429, "retryable": True})
    if code < 200 or code >= 300 or not isinstance(body, dict):
        raise ProviderError(f"CodeArts 接口异常（HTTP {code}）", result="ERROR", details={"http": code})
    return body


def _codearts_deliveries(credential: dict[str, Any]) -> list[dict[str, Any]]:
    data = _codearts_request(
        credential,
        "GET",
        "/v1/ops/delivery?channel=DESKTOP",
        extra_headers={"x-snap-traceid": str(uuid.uuid4())},
    )
    items = data.get("items")
    if not isinstance(items, list):
        raise ProviderError("CodeArts 福利接口未返回 items 字段", result="ERROR")
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        cid = item.get("campaignId")
        out.append(
            {
                "id": cid,
                "key": str(cid) if cid is not None else "",
                "type": str(item.get("type") or ""),
                "title": str(item.get("title") or ""),
                "claimable": item.get("claimable") is True,
                "status": str(item.get("status") or ""),
                "benefit_id": _clean_str(
                    item.get("userBenefitId")
                    or item.get("user_benefit_id")
                    or item.get("benefitId")
                    or item.get("benefit_id")
                ),
                "amount": item.get("benefitAmount") or 0,
                "unit": str(item.get("benefitUnit") or ""),
            }
        )
    return out


def _codearts_test(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    cred, cred_patch, prof_patch = _codearts_ensure_fresh(credential)
    items = _codearts_deliveries(cred)
    daily = [c for c in items if c["type"] == "USER_LOGIN" and c["unit"] == "CREDIT" and c["key"]]
    claimable = [c for c in daily if c["claimable"] or c["status"] == "CLAIMED"]
    confirmed_amount = sum(int(c["amount"] or 0) for c in daily if not c["claimable"] and c["status"] in ("CONFIRMED", "CONSUMED"))
    state = f"今日可领 {len(claimable)} 项" if claimable else "今日已签"
    details = {"daily_count": len(daily), "claimable_count": len(claimable), "total_reward_credits": confirmed_amount}
    out = _outcome("success", "OK", f"连接正常 · {state}", details)
    if cred_patch:
        out["_credential_patch"] = cred_patch
    if prof_patch:
        out["_profile_patch"] = prof_patch
    return out


def _codearts_checkin(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    cred, cred_patch, prof_patch = _codearts_ensure_fresh(credential)
    items = _codearts_deliveries(cred)
    daily = [c for c in items if c["type"] == "USER_LOGIN" and c["unit"] == "CREDIT" and c["key"]]
    if not daily:
        out = _outcome("already", "ALREADY_CHECKED_IN", "当前无每日登录积分活动", {"daily_count": 0})
    else:
        pending = [c for c in daily if c["claimable"] or c["status"] == "CLAIMED"]
        if not pending:
            confirmed = sum(int(c["amount"] or 0) for c in daily if c["status"] in ("CONFIRMED", "CONSUMED"))
            out = _outcome(
                "already",
                "ALREADY_CHECKED_IN",
                f"今日已签到（已确认 {confirmed} 积分）" if confirmed else "今日已签到",
                {"total_reward_credits": confirmed},
            )
        else:
            claimed_amount = 0
            for camp in pending:
                benefit_id = camp.get("benefit_id")
                if camp["claimable"]:
                    claim_resp = _codearts_request(
                        cred,
                        "POST",
                        "/v1/ops/claim",
                        {"campaignId": camp["id"], "idempotentKey": str(uuid.uuid4()), "channel": "DESKTOP"},
                    )
                    benefit_id = _clean_str(
                        claim_resp.get("userBenefitId")
                        or claim_resp.get("user_benefit_id")
                        or claim_resp.get("benefitId")
                        or claim_resp.get("benefit_id")
                        or claim_resp.get("id")
                    )
                if not benefit_id:
                    raise ProviderError("CodeArts 领取响应缺少 userBenefitId，无法确认到账", result="ERROR")
                _codearts_request(cred, "POST", "/v1/ops/confirm", {"userBenefitId": benefit_id})
                claimed_amount += int(camp["amount"] or 0)
            # 回读确认到账（绝不把 claim 成功等同于到账）
            after = _codearts_deliveries(cred)
            after_map = {c["key"]: c for c in after if c["key"]}
            unconfirmed = [
                c["key"]
                for c in pending
                if (after_map.get(c["key"]) or {}).get("status") not in ("CONFIRMED", "CONSUMED")
            ]
            if unconfirmed:
                raise ProviderError(
                    f"CodeArts 回读校验未确认到账（{', '.join(unconfirmed)}）",
                    result="ERROR",
                    details={"unconfirmed": unconfirmed},
                )
            out = _outcome(
                "success",
                "CLAIMED",
                f"签到成功并回读确认 +{claimed_amount} 积分",
                {"reward_credits": claimed_amount, "total_reward_credits": claimed_amount},
            )
    if cred_patch:
        out["_credential_patch"] = cred_patch
    if prof_patch:
        out["_profile_patch"] = prof_patch
    return out


# ---------------------------------------------------------------------------
# 长亭 MonkeyCode（CN / 国际版）
# ---------------------------------------------------------------------------

_MONKEYCODE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def _parse_monkeycode(
    text: str, advanced: dict[str, str], default_origin: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    cookie = ""
    origin = default_origin
    raw_origin = None
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            raise ValueError("MonkeyCode 凭据 JSON 格式错误") from None
        if not isinstance(parsed, dict):
            raise ValueError("MonkeyCode 凭据应为 JSON 对象")
        cookie = _clean_str(parsed.get("cookie") or parsed.get("Cookie")) or ""
        sess = _clean_str(parsed.get("monkeycode_ai_session") or parsed.get("session")) or ""
        if not cookie and sess:
            cookie = sess if "=" in sess else f"monkeycode_ai_session={sess}"
        raw_origin = _clean_str(parsed.get("origin") or parsed.get("base_url"))
        if raw_origin:
            origin = raw_origin.rstrip("/")
    else:
        raw = text.strip()
        if raw.lower().startswith("cookie:"):
            raw = raw.split(":", 1)[1].strip()
        cookie = raw if "=" in raw else f"monkeycode_ai_session={raw}"

    if not cookie or "monkeycode_ai_session=" not in cookie:
        raise ValueError("MonkeyCode 凭据缺少 monkeycode_ai_session Cookie")
    parsed_url = urlsplit(origin)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.hostname:
        raise ValueError("MonkeyCode 站点地址无效")
    if raw_origin:
        relay_http.public_address(parsed_url.hostname)

    credential: dict[str, Any] = {"cookie": cookie, "origin": origin}
    if advanced:
        credential["headers"] = dict(advanced)
    profile: dict[str, Any] = {"endpoint": origin}
    if origin.endswith(".net"):
        profile["region"] = "global"
    return credential, profile


def _monkeycode_headers(credential: dict[str, Any]) -> dict[str, str]:
    origin = str(credential.get("origin") or "https://monkeycode-ai.com").rstrip("/")
    return {
        "User-Agent": _MONKEYCODE_UA,
        "Accept": "application/json, text/plain, */*",
        "Origin": origin,
        "Referer": f"{origin}/",
        "Cookie": str(credential.get("cookie") or ""),
        **(credential.get("headers") or {}),
    }


def _monkeycode_unwrap(code: int, body: Any, *, envelope: bool) -> Any:
    if code in (401, 403):
        raise ProviderError("MonkeyCode 会话已过期，请更新 monkeycode_ai_session Cookie", result="AUTH_EXPIRED", details={"http": code})
    if code == 429:
        raise ProviderError("MonkeyCode 请求过于频繁，请稍后重试", result="RATE_LIMITED", details={"http": 429, "retryable": True})
    if code < 200 or code >= 300 or not isinstance(body, dict):
        raise ProviderError(f"MonkeyCode 接口异常（HTTP {code}）", result="ERROR", details={"http": code})
    if not envelope:
        return body
    if body.get("success") is False:
        err = body.get("error") or body.get("message") or body.get("msg") or "请求被拒绝"
        raise ProviderError(f"MonkeyCode 拒绝请求：{err}", result="ERROR")
    if "code" in body and body.get("code") not in (0, 200, None):
        err = body.get("message") or body.get("msg") or f"code={body.get('code')}"
        raise ProviderError(f"MonkeyCode 拒绝请求：{err}", result="ERROR")
    return body.get("data") if "data" in body else body


def _monkeycode_prng(seed: str, size: int) -> str:
    state = 2_166_136_261
    for byte in seed.encode("utf-8"):
        state = ((state ^ byte) * 16_777_619) & 0xFFFFFFFF
    out: list[str] = []
    while sum(len(part) for part in out) < size:
        state = (state ^ (state << 13)) & 0xFFFFFFFF
        state ^= state >> 17
        state = (state ^ (state << 5)) & 0xFFFFFFFF
        out.append(f"{state:08x}")
    return "".join(out)[:size]


def _monkeycode_solve_cap(challenge: dict[str, Any], *, max_hashes: int = 8_000_000) -> list[int]:
    inner = challenge.get("challenge")
    if not isinstance(inner, dict):
        raise ProviderError("MonkeyCode Cap challenge 格式异常", result="ERROR")
    count = int(inner.get("c") or 0)
    size = int(inner.get("s") or 0)
    difficulty = int(inner.get("d") or 0)
    token = str(challenge.get("token") or "")
    if not (1 <= count <= 100 and 1 <= size <= 64 and 1 <= difficulty <= 4 and token):
        raise ProviderError("MonkeyCode Cap challenge 参数超出范围", result="ERROR")
    expires = int(challenge.get("expires") or 0)
    expires_ms = expires * 1000 if 0 < expires < 100_000_000_000 else expires
    lifetime_ms = expires_ms - int(time.time() * 1000)
    if lifetime_ms <= 0:
        raise ProviderError("MonkeyCode Cap challenge 已过期", result="ERROR")
    deadline = time.monotonic() + min(lifetime_ms, 60_000) / 1000.0
    total_hashes = 0
    solutions: list[int] = []
    for idx in range(1, count + 1):
        seed = f"{token}{idx}"
        salt = _monkeycode_prng(seed, size)
        target = [int(ch, 16) for ch in _monkeycode_prng(seed + "d", difficulty)]
        found: int | None = None
        for nonce in range(4_000_000):
            total_hashes += 1
            if total_hashes > max_hashes:
                raise ProviderError("MonkeyCode Cap 计算超过预算", result="ERROR")
            if total_hashes % 4096 == 1 and time.monotonic() >= deadline:
                raise ProviderError("MonkeyCode Cap 计算超时", result="TIMEOUT")
            digest = hashlib.sha256((salt + str(nonce)).encode("utf-8")).digest()
            if all(
                ((digest[pos // 2] >> 4) if pos % 2 == 0 else (digest[pos // 2] & 0x0F)) == expected
                for pos, expected in enumerate(target)
            ):
                found = nonce
                break
        if found is None:
            raise ProviderError("MonkeyCode Cap 求解失败", result="ERROR")
        solutions.append(found)
    return solutions


def _monkeycode_status(credential: dict[str, Any]) -> dict[str, Any]:
    origin = str(credential.get("origin") or "https://monkeycode-ai.com").rstrip("/")
    code, body, _text = _http("GET", f"{origin}/api/v1/users/wallet/checkin", _monkeycode_headers(credential))
    data = _monkeycode_unwrap(code, body, envelope=True)
    if not isinstance(data, dict) or not isinstance(data.get("checked_in"), bool):
        raise ProviderError("MonkeyCode 签到状态缺少 checked_in 字段", result="ERROR")
    return data


def _monkeycode_test(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    status = _monkeycode_status(credential)
    state = "今日已签" if status["checked_in"] else "今日可签"
    details = {
        k: status[k]
        for k in ("checked_in", "checked_in_at", "next_checkin_at", "streak", "continuous_days", "reward", "points")
        if k in status
    }
    if isinstance(status.get("points"), (int, float)):
        details["total_reward_credits"] = status["points"]
    return _outcome("success", "OK", f"连接正常 · {state}", details)


def _monkeycode_checkin(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    origin = str(credential.get("origin") or "https://monkeycode-ai.com").rstrip("/")
    headers = _monkeycode_headers(credential)
    before = _monkeycode_status(credential)
    if before["checked_in"]:
        details = {k: before[k] for k in ("checked_in", "checked_in_at", "streak", "continuous_days", "reward", "points") if k in before}
        return _outcome("already", "ALREADY_CHECKED_IN", "今日已签到", details)

    c_code, c_body, _ = _http("POST", f"{origin}/api/v1/public/captcha/challenge", headers, json_body={})
    challenge = _monkeycode_unwrap(c_code, c_body, envelope=False)
    solutions = _monkeycode_solve_cap(challenge)

    r_code, r_body, _ = _http(
        "POST",
        f"{origin}/api/v1/public/captcha/redeem",
        headers,
        json_body={"token": challenge["token"], "solutions": solutions},
    )
    redeemed = _monkeycode_unwrap(r_code, r_body, envelope=False)
    captcha_token = redeemed.get("token") if isinstance(redeemed, dict) and redeemed.get("success") is True else None
    if not isinstance(captcha_token, str) or not captcha_token:
        raise ProviderError("MonkeyCode Cap 验证未通过", result="ERROR")

    s_code, s_body, _ = _http(
        "POST",
        f"{origin}/api/v1/users/wallet/checkin",
        headers,
        json_body={"captcha_token": captcha_token},
    )
    _monkeycode_unwrap(s_code, s_body, envelope=True)

    after = _monkeycode_status(credential)
    if not after.get("checked_in"):
        raise ProviderError("MonkeyCode 回读状态仍为未签到", result="ERROR")
    reward = after.get("reward") or after.get("points") or 100
    details = {
        k: after[k]
        for k in ("checked_in", "checked_in_at", "streak", "continuous_days", "reward", "points")
        if k in after
    }
    details["reward_credits"] = reward
    return _outcome("success", "CLAIMED", f"签到成功（+{reward} 积分）", details)


# ---------------------------------------------------------------------------
# 智谱 ZCode（CN / Z.ai 国际版）
# ---------------------------------------------------------------------------

_ZCODE_API_BASE = "https://zcode.z.ai"
_ZCODE_APP_VERSION = "3.14.3"


def _parse_zcode(
    text: str, advanced: dict[str, str], *, is_global: bool = False
) -> tuple[dict[str, Any], dict[str, Any]]:
    token = ""
    access_token = ""
    refresh_token = ""
    raw_obj: dict[str, Any] = {}
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            raise ValueError("ZCode 凭据 JSON 格式错误") from None
        if not isinstance(parsed, dict):
            raise ValueError("ZCode 凭据应为 JSON 对象")
        raw_obj = parsed
        token = _clean_str(parsed.get("token") or parsed.get("zcodejwttoken") or parsed.get("jwt")) or ""
        access_token = _clean_str(parsed.get("access_token") or parsed.get("accessToken") or parsed.get("apiKey")) or ""
        refresh_token = _clean_str(parsed.get("refresh_token") or parsed.get("refreshToken")) or ""
        if not token and access_token:
            token = access_token
    else:
        token = re.sub(r"^Bearer\s+", "", text.strip(), flags=re.I)

    if not token:
        raise ValueError("请提供 ZCode 的 token 或 access_token")

    credential: dict[str, Any] = {
        "token": token,
        "access_token": access_token or token,
        "refresh_token": refresh_token,
        "provider": "zai" if is_global else str(raw_obj.get("provider") or "bigmodel"),
    }
    if advanced:
        credential["headers"] = dict(advanced)

    profile: dict[str, Any] = {"endpoint": _ZCODE_API_BASE}
    if is_global:
        profile["region"] = "global"
    uid = _clean_str(raw_obj.get("uid") or raw_obj.get("user_id"))
    email = _clean_str(raw_obj.get("email"))
    nickname = _clean_str(raw_obj.get("nickname") or raw_obj.get("username"))
    if uid:
        profile["uid"] = uid
    if email:
        profile["email"] = email
    if nickname:
        profile["nickname"] = nickname
    try:
        at = credential.get("access_token") or ""
        if len(at.split(".")) == 3:
            payload = json.loads(base64.urlsafe_b64decode(at.split(".")[1] + "=" * (-len(at.split(".")[1]) % 4)))
            exp = payload.get("exp")
            if isinstance(exp, (int, float)):
                profile["session_expires_at"] = datetime.fromtimestamp(exp, TZ).strftime("%Y-%m-%d %H:%M")
    except Exception:
        pass
    return credential, profile


def _zcode_headers(credential: dict[str, Any]) -> dict[str, str]:
    tok = str(credential.get("token") or credential.get("access_token") or "").strip()
    return {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Client-Version": _ZCODE_APP_VERSION,
        "X-App-Version": _ZCODE_APP_VERSION,
        **(credential.get("headers") or {}),
    }


def _zcode_get(path: str, credential: dict[str, Any]) -> dict[str, Any]:
    code, body, _ = _http("GET", f"{_ZCODE_API_BASE}{path}", _zcode_headers(credential))
    if code in (401, 403):
        raise ProviderError("ZCode 登录态已失效，请重新授权", result="AUTH_EXPIRED", details={"http": code})
    if code == 429:
        raise ProviderError("ZCode 请求过于频繁，请稍后重试", result="RATE_LIMITED", details={"http": 429, "retryable": True})
    if code < 200 or code >= 300 or not isinstance(body, dict):
        raise ProviderError(f"ZCode 接口异常（HTTP {code}）", result="ERROR", details={"http": code})
    if body.get("code") not in (None, 0, 200):
        raise ProviderError(f"ZCode 返回失败（{body.get('code')}）：{body.get('msg') or body.get('message') or '未知错误'}", result="ERROR")
    data = body.get("data")
    return data if isinstance(data, dict) else body


def _zcode_extract_balance(data: dict[str, Any]) -> float | int | None:
    for key in ("available_balance", "availableBalance", "balance", "credits", "remaining_credits", "total_balance"):
        val = data.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return val
    return None


def _zcode_test(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    data = _zcode_get("/api/v1/zcode-plan/billing/current", credential)
    plans = data.get("plans") if isinstance(data.get("plans"), list) else []
    details: dict[str, Any] = {"plan_count": len(plans)}
    exp = profile.get("session_expires_at")
    msg = "连接正常" + (f"（会话有效期至 {exp}）" if exp else "")
    if not plans:
        msg += "；当前无可领取资源包"
    return _outcome("success", "OK", msg, details)


def _zcode_checkin(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    data = _zcode_get("/api/v1/zcode-plan/billing/current", credential)
    plans = data.get("plans") if isinstance(data.get("plans"), list) else []
    claimable = [
        p for p in plans
        if isinstance(p, dict) and (p.get("claimable") is True or p.get("can_claim") is True or p.get("status") in ("available", "claimable"))
    ]
    if not claimable:
        details = {"plan_count": len(plans)}
        return _outcome("already", "ALREADY_CHECKED_IN", "当前无可领取活动（今日已领或暂无活动）", details)

    claimed = 0
    captcha_needed = 0
    for plan in claimable:
        plan_id = plan.get("plan_id") or plan.get("planId") or plan.get("id")
        if plan_id is None:
            continue
        code, body, _ = _http(
            "POST",
            f"{_ZCODE_API_BASE}/api/v1/zcode-plan/billing/claim",
            _zcode_headers(credential),
            json_body={"plan_id": plan_id, "planId": plan_id},
        )
        if code in (401, 403):
            raise ProviderError("ZCode 登录态已失效，请重新授权", result="AUTH_EXPIRED", details={"http": code})
        msg_text = str((body or {}).get("msg") or (body or {}).get("message") or "") if isinstance(body, dict) else ""
        if code == 200 and isinstance(body, dict) and body.get("code") in (None, 0, 200):
            claimed += 1
        elif "captcha" in msg_text.lower() or "验证" in msg_text:
            captcha_needed += 1
    if claimed > 0:
        return _outcome("success", "CLAIMED", f"已领取 {claimed} 项 ZCode 免费活动", {"claimed_plans": claimed})
    if captcha_needed > 0:
        return _outcome("info", "CAPTCHA_REQUIRED", f"有 {captcha_needed} 项活动需图形验证码，请在客户端完成", {"captcha_plans": captcha_needed})
    return _outcome("already", "ALREADY_CHECKED_IN", "今日已领取或暂无可直领活动", {})


# ---------------------------------------------------------------------------
# 百度搭子（DuMate）/ 秒悟（Meoo）/ 魔搭（ModelScope）
# ---------------------------------------------------------------------------

_WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)


def _extract_cookie_string(text: str, label: str) -> str:
    raw = text.strip()
    if raw.startswith("{") or raw.startswith("["):
        try:
            parsed = json.loads(raw)
        except ValueError:
            raise ValueError(f"{label} 凭据 JSON 格式错误") from None
        if isinstance(parsed, list):
            parts = [f"{c['name']}={c.get('value', '')}" for c in parsed if isinstance(c, dict) and c.get("name")]
            cookie = "; ".join(parts)
        elif isinstance(parsed, dict):
            if isinstance(parsed.get("cookies"), list):
                parts = [f"{c['name']}={c.get('value', '')}" for c in parsed["cookies"] if isinstance(c, dict) and c.get("name")]
                cookie = "; ".join(parts)
            else:
                cookie = _clean_str(parsed.get("cookie") or parsed.get("Cookie")) or ""
        else:
            cookie = ""
    else:
        cookie = re.sub(r"^cookie\s*:\s*", "", raw, flags=re.I).strip()
    if not cookie or "=" not in cookie:
        raise ValueError(f"请提供有效的 {label} 会话 Cookie")
    return cookie


def _parse_cookie_site(
    text: str, advanced: dict[str, str], label: str, origin: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    cookie = _extract_cookie_string(text, label)
    credential: dict[str, Any] = {"cookie": cookie}
    if advanced:
        credential["headers"] = dict(advanced)
    return credential, {"endpoint": origin}


def _parse_modelscope(
    text: str, advanced: dict[str, str]
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = text.strip()
    if not raw:
        raise ValueError("请输入魔搭 ModelScope 会话 Cookie 或 ms-... 令牌")
    credential: dict[str, Any] = {}
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"魔搭凭据 JSON 格式错误：{exc}") from None
        if not isinstance(obj, dict):
            raise ValueError("魔搭凭据 JSON 须为对象")
        cookie = _clean_str(obj.get("cookie") or obj.get("Cookie")) or ""
        api_key = _clean_str(obj.get("api_key") or obj.get("apiKey") or obj.get("token")) or ""
        if cookie:
            credential["cookie"] = cookie
        if api_key:
            credential["api_key"] = api_key
        if not credential:
            raise ValueError("魔搭凭据 JSON 至少需包含 cookie 或 api_key（ms-...）")
    elif raw.startswith("ms-") and "=" not in raw and ";" not in raw:
        credential["api_key"] = raw
    else:
        credential["cookie"] = _extract_cookie_string(raw, "魔搭 ModelScope")
    if advanced:
        credential["headers"] = dict(advanced)
    return credential, {"endpoint": "https://modelscope.cn"}


def _parse_dumate(text: str, advanced: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any]]:
    cookie = _extract_cookie_string(text, "百度搭子 DuMate")
    if "BDUSS=" not in cookie:
        raise ValueError("百度搭子 Cookie 缺少 BDUSS 字段")
    csrf = ""
    m = re.search(r"(?:^|;\s*)bce-user-info=([^;]+)", cookie)
    if m:
        try:
            from urllib.parse import unquote
            info_raw = unquote(m.group(1)).strip().strip('"')
            if info_raw.startswith("{"):
                info_obj = json.loads(info_raw)
                csrf = _clean_str(info_obj.get("csrftoken") or info_obj.get("csrfToken") or info_obj.get("token")) or ""
            else:
                csrf = info_raw
        except Exception:
            csrf = ""
    credential: dict[str, Any] = {"cookie": cookie, "csrftoken": csrf}
    if advanced:
        credential["headers"] = dict(advanced)
    return credential, {"endpoint": "https://console.bce.baidu.com"}


def _dumate_headers(credential: dict[str, Any]) -> dict[str, str]:
    headers = {
        "User-Agent": _WEB_UA,
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://console.bce.baidu.com",
        "Referer": "https://console.bce.baidu.com/",
        "Cookie": str(credential.get("cookie") or ""),
        **(credential.get("headers") or {}),
    }
    if credential.get("csrftoken"):
        headers["csrftoken"] = str(credential["csrftoken"])
    return headers


def _dumate_check_resp(code: int, body: Any, text: str) -> dict[str, Any]:
    if code in (401, 403) or (isinstance(text, str) and "<html" in text.lower() and not isinstance(body, dict)):
        raise ProviderError("百度搭子会话已失效，请更新 Cookie", result="AUTH_EXPIRED", details={"http": code})
    if code < 200 or code >= 300 or not isinstance(body, dict):
        raise ProviderError(f"百度搭子接口异常（HTTP {code}）", result="ERROR", details={"http": code})
    msg = str(body.get("message") or body.get("msg") or "")
    if any(k in msg for k in ("过期", "登录", "未授权")):
        raise ProviderError(f"百度搭子会话已失效：{msg}", result="AUTH_EXPIRED")
    if body.get("success") is False or body.get("code") not in (None, 0, 200):
        raise ProviderError(f"百度搭子返回失败：{msg or body.get('code')}", result="ERROR")
    res = body.get("result") if isinstance(body.get("result"), dict) else body.get("data")
    return res if isinstance(res, dict) else body


def _dumate_test(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    headers = _dumate_headers(credential)
    c1, b1, t1 = _http("GET", "https://console.bce.baidu.com/api/dumate/app/token/get", headers)
    _dumate_check_resp(c1, b1, t1)
    details: dict[str, Any] = {}
    c2, b2, _ = _http("GET", "https://console.bce.baidu.com/api/dumate/points/quota_overview", headers)
    if c2 == 200 and isinstance(b2, dict):
        q = b2.get("result") if isinstance(b2.get("result"), dict) else b2.get("data")
        if isinstance(q, dict):
            for k in ("remaining", "available", "balance", "total", "points"):
                if isinstance(q.get(k), (int, float)) and not isinstance(q.get(k), bool):
                    details["total_reward_credits"] = q[k]
                    break
    return _outcome("success", "OK", "连接正常", details)


def _dumate_checkin(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    headers = _dumate_headers(credential)
    c, b, t = _http("POST", "https://console.bce.baidu.com/api/dumate/points/loginBonus", headers, json_body={})
    res = _dumate_check_resp(c, b, t)
    msg = str(b.get("message") or b.get("msg") or "") if isinstance(b, dict) else ""
    bonus = res.get("points") or res.get("amount") or res.get("bonus")
    details: dict[str, Any] = {}
    if isinstance(bonus, (int, float)) and not isinstance(bonus, bool):
        details["reward_credits"] = bonus
    if "已领" in msg or "already" in msg.lower():
        return _outcome("already", "ALREADY_CHECKED_IN", msg or "今日已领取登录积分", details)
    return _outcome("success", "CLAIMED", f"签到成功（+{bonus} 积分）" if bonus else "每日登录积分已领取", details)


_MEOO_AUTH_CODES = {"NEED_LOGIN", "LOGIN_INVALID", "LOGIN_REQUIRED", "NOT_LOGIN", "UNAUTHORIZED"}


def _meoo_get(path: str, credential: dict[str, Any]) -> dict[str, Any]:
    headers = {
        "Cookie": str(credential.get("cookie") or ""),
        "Referer": "https://meoo.com/",
        "Origin": "https://meoo.com",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": _WEB_UA,
        **(credential.get("headers") or {}),
    }
    code, body, _ = _http("GET", f"https://meoo.com{path}", headers)
    err_code = str((body or {}).get("errCode") or (body or {}).get("code") or "") if isinstance(body, dict) else ""
    data_obj = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else {}
    if code in (401, 403) or err_code in _MEOO_AUTH_CODES or data_obj.get("need_login") is True:
        raise ProviderError("秒悟 Meoo 会话已失效，请重新获取 Cookie", result="AUTH_EXPIRED", details={"http": code})
    if code < 200 or code >= 300 or not isinstance(body, dict) or body.get("success") is False:
        raise ProviderError(f"秒悟 Meoo 接口异常（HTTP {code}）", result="ERROR", details={"http": code})
    return data_obj if data_obj else body


def _meoo_balance(credential: dict[str, Any]) -> tuple[float | int | None, str]:
    ent = _meoo_get("/api/mc/entitlement/get", credential)
    acct = ((ent.get("userPointInfo") or {}).get("account") or {}) if isinstance(ent.get("userPointInfo"), dict) else {}
    bal = acct.get("availableBalance")
    plan = str(ent.get("planCode") or "")
    return (bal if isinstance(bal, (int, float)) and not isinstance(bal, bool) else None), plan


def _meoo_test(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    _meoo_get("/api/v1/user/me", credential)
    bal, plan = _meoo_balance(credential)
    details: dict[str, Any] = {}
    if bal is not None:
        details["total_reward_credits"] = bal
    if plan:
        details["plan"] = plan
    return _outcome("success", "OK", f"连接正常（余额 {bal} 积分）" if bal is not None else "连接正常", details)


def _meoo_checkin(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    init_data = _meoo_get("/api/mc/entitlement/init", credential)
    for wait_sec in (0.5, 1.0, 2.0):
        if init_data.get("initialized") is not False:
            break
        time.sleep(wait_sec)
        init_data = _meoo_get("/api/mc/entitlement/init", credential)
    bal, _ = _meoo_balance(credential)
    granted = init_data.get("dailyLoginGranted") is True
    amount = init_data.get("dailyLoginGrantAmount")
    details: dict[str, Any] = {}
    if bal is not None:
        details["total_reward_credits"] = bal
    if isinstance(amount, (int, float)) and not isinstance(amount, bool):
        details["reward_credits"] = amount
    if granted:
        return _outcome("success", "CLAIMED", f"每日首登积分已领取（+{amount or 0} 积分）", details)
    return _outcome("already", "ALREADY_CHECKED_IN", f"今日首登积分已领取（当前余额 {bal}）" if bal is not None else "今日首登积分已领取", details)


def _modelscope_headers(credential: dict[str, Any]) -> dict[str, str]:
    return {
        "Accept": "application/json, text/plain, */*",
        "Cookie": str(credential.get("cookie") or ""),
        "Referer": "https://modelscope.cn/magicube/usage?tab=earn",
        "User-Agent": _WEB_UA,
        **(credential.get("headers") or {}),
    }


def _modelscope_balance(credential: dict[str, Any]) -> float | int | None:
    headers = _modelscope_headers(credential)
    c1, b1, _ = _http("GET", "https://modelscope.cn/api/v1/users/login/info", headers)
    if c1 in (401, 403) or (isinstance(b1, dict) and b1.get("Success") is False):
        raise ProviderError("魔搭 ModelScope 会话已失效，请更新 Cookie", result="AUTH_EXPIRED", details={"http": c1})
    c2, b2, _ = _http("GET", "https://modelscope.cn/openapi/v1/magicubes/balance", headers)
    if c2 in (401, 403):
        raise ProviderError("魔搭 ModelScope 会话已失效，请更新 Cookie", result="AUTH_EXPIRED", details={"http": c2})
    if c2 < 200 or c2 >= 300 or not isinstance(b2, dict):
        raise ProviderError(f"魔搭魔粒余额接口异常（HTTP {c2}）", result="ERROR", details={"http": c2})
    d = b2.get("data") if isinstance(b2.get("data"), dict) else b2
    for key in ("total_balance", "totalBalance", "available_balance", "availableBalance", "balance"):
        val = d.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return round(float(val), 2)
    return None


def _modelscope_test(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    if not _clean_str(credential.get("cookie")) and _clean_str(credential.get("api_key")):
        key = str(credential["api_key"]).strip()
        code, body, _ = _http(
            "GET",
            "https://api-inference.modelscope.cn/v1/models",
            {"Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": _WEB_UA},
        )
        if code in (401, 403):
            raise ProviderError("魔搭 API-Inference 令牌无效", result="AUTH_EXPIRED", details={"http": code})
        if code < 200 or code >= 300:
            raise ProviderError(f"魔搭 API-Inference 接口异常（HTTP {code}）", result="ERROR", details={"http": code})
        rows = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), list) else []
        return _outcome("success", "OK", f"API-Inference 令牌有效（{len(rows)} 个模型）", {"models": len(rows)})
    bal = _modelscope_balance(credential)
    details = {"total_reward_credits": bal} if bal is not None else {}
    return _outcome("success", "OK", f"连接正常（魔粒余额 {bal}）" if bal is not None else "连接正常", details)


def _modelscope_checkin(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    bal = _modelscope_balance(credential)
    details = {"total_reward_credits": bal} if bal is not None else {}
    return _outcome(
        "success",
        "CLAIMED",
        f"登录态已刷新并同步每日魔粒（当前余额 {bal}）" if bal is not None else "登录态已刷新并同步每日魔粒",
        details,
    )


# ---------------------------------------------------------------------------
# VoAPI v2（独立协议：原始 JWT Authorization、/api/user/info、/api/check_in）
# ---------------------------------------------------------------------------


def _parse_voapi(text: str, advanced: dict[str, str], proxy=None) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        data = json.loads(text)
    except ValueError:
        raise ValueError("VoAPI v2 凭据需为 JSON（含 base_url 与 token/api_key）") from None
    if not isinstance(data, dict):
        raise ValueError("VoAPI v2 凭据应为 JSON 对象")
    base = _parse_relay_base(data, proxy)
    token = _clean_str(data.get("token") or data.get("access_token") or data.get("jwt")) or ""
    api_key = _clean_str(data.get("api_key") or data.get("apiKey")) or ""
    if not token and not api_key:
        raise ValueError("VoAPI v2 凭据缺少会话 token 或 api_key")
    credential: dict[str, Any] = {
        "base_url": base,
        "token": token,
        "api_key": api_key,
        "headers": _merge_headers(data.get("headers"), advanced),
    }
    profile: dict[str, Any] = {"base_url": base, "site": urlsplit(base).hostname or ""}
    uid = _clean_str(data.get("user_id") or data.get("id"))
    if uid:
        profile["uid"] = uid
    return credential, profile


def _voapi_headers(credential: dict[str, Any]) -> dict[str, str]:
    tok = _clean_str(credential.get("token") or credential.get("access_token")) or ""
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": _WEB_UA,
    }
    if tok:
        # VoAPI v2 使用原始 JWT 作为 Authorization，不加 Bearer 前缀
        headers["Authorization"] = tok
    headers.update(credential.get("headers") or {})
    return headers


def _voapi_user_info(credential: dict[str, Any]) -> dict[str, Any]:
    base = _relay_base(credential)
    code, body, text = _http("GET", base + "/api/user/info", _voapi_headers(credential), relay=True)
    if code == 401 or (isinstance(body, dict) and body.get("code") == 2):
        raise ProviderError("VoAPI v2 会话已失效，请更新令牌", result="AUTH_REJECTED", details={"http": code})
    if code != 200 or not isinstance(body, dict) or body.get("code") not in (None, 0):
        raise ProviderError(
            f"查询 VoAPI v2 账号失败（HTTP {code}）：{_short(body if body is not None else text, 160)}",
            details={"http": code},
        )
    data = body.get("data")
    return data if isinstance(data, dict) else {}


def _voapi_balance_value(info: dict[str, Any]) -> float | None:
    total = 0.0
    found = False
    for key in ("basicBalance", "bindBalance"):
        raw = info.get(key)
        if raw is None or raw == "":
            continue
        try:
            total += float(raw)
            found = True
        except (TypeError, ValueError):
            continue
    return round(total, 4) if found else None


def _voapi_test(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    info = _voapi_user_info(credential)
    bal = _voapi_balance_value(info)
    details: dict[str, Any] = {}
    if bal is not None:
        details["balance"] = bal
    if info.get("currency"):
        details["currency"] = info["currency"]
    msg = f"连接正常（余额 {bal}）" if bal is not None else "连接正常"
    return _outcome("success", "OK", msg, details)


def _voapi_checkin(credential: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    base = _relay_base(credential)
    headers = _voapi_headers(credential)
    code, body, text = _http("POST", base + "/api/check_in", headers, json_body={}, relay=True)
    if code == 401 or (isinstance(body, dict) and body.get("code") == 2):
        raise ProviderError("VoAPI v2 会话已失效，请更新令牌", result="AUTH_REJECTED", details={"http": code})
    if code in (404, 405):
        return _outcome("info", "UNSUPPORTED", "站点未开启 VoAPI v2 签到接口（/api/check_in）", {})
    if not isinstance(body, dict):
        raise ProviderError(f"VoAPI v2 签到响应异常（HTTP {code}）", details={"http": code})
    proto_code = body.get("code")
    msg = str(body.get("msg") or body.get("message") or "")
    if proto_code == 1 or "已签" in msg or "already" in msg.lower():
        return _outcome("already", "ALREADY", msg or "今日已签到", {})
    if proto_code != 0 or not (200 <= code < 300):
        raise ProviderError(f"VoAPI v2 签到失败：{msg or _short(text, 160)}", details={"http": code})
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    details: dict[str, Any] = {}
    for key in ("quota", "amount", "reward", "balance"):
        val = data.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            details["credits"] = val
            break
    return _outcome("success", "CLAIMED", msg or "VoAPI v2 签到成功", details)


# ---------------------------------------------------------------------------
# 调度入口
# ---------------------------------------------------------------------------


def read_balance(account: dict[str, Any], proxy: str | None) -> dict[str, Any]:
    """Read account metadata without claiming rewards or recording a synthetic test."""
    app = account["app"]
    if app == OPENAI_APP:
        return {}  # Project keys do not expose a wallet or transferable credit balance.
    credential = account["credential"]
    profile = account["profile"]
    context = set_http_context(proxy, 10, None, {})
    try:
        if app in ("workbuddy", "workbuddy_ai", "codebuddy_ai"):
            data = _wb_global_resource_summary(credential, app) or {}
            return {"credits_total": data.get("credits_total")}
        if app in ("qoder", "qoder_global"):
            out: dict[str, Any] = {}
            quota = _qoder_quota_usage(credential, profile) or {}
            if quota.get("credits_total") is not None:
                out["credits_total"] = quota["credits_total"]
            daily = _qoder_daily_status(credential, profile) or {}
            if daily.get("total_reward_credits") is not None:
                out["total_reward_credits"] = daily["total_reward_credits"]
            return out
        if app in ("trae", "trae_global"):
            return {"credits": _trae_test(credential, profile)["details"].get("credits")}
        if app == "minimax_code":
            token, cred_patch, prof_patch = _minimax_ensure_token(credential)
            if cred_patch:
                from . import db as _db
                _db.update_account(
                    account["id"],
                    credential={**credential, **cred_patch},
                    profile={**profile, **(prof_patch or {})},
                )
            summary = _minimax_summarize(_minimax_call("status", token, credential))
            return {"total_reward_credits": summary.get("total_reward_credits")}
        if app == "codearts":
            res = _codearts_test(credential, profile)
            if res.get("_credential_patch"):
                from . import db as _db
                _db.update_account(
                    account["id"],
                    credential={**credential, **res["_credential_patch"]},
                    profile={**profile, **(res.get("_profile_patch") or {})},
                )
            return {"total_reward_credits": res["details"].get("total_reward_credits")}
        if app in ("monkeycode", "monkeycode_global"):
            st = _monkeycode_status(credential)
            return {"total_reward_credits": st.get("points") or st.get("reward")}
        if app in ("zcode", "zcode_global"):
            current = _zcode_get("/api/v1/zcode-plan/billing/current", credential)
            out = {}
            if isinstance(current.get("plans"), list):
                out["plan_count"] = len(current["plans"])
            remaining = _zcode_extract_balance(current)
            if remaining is not None:
                out["credits_total"] = remaining
            return out
        if app == "dumate":
            val = _dumate_test(credential, profile)["details"].get("total_reward_credits")
            return {"total_reward_credits": val} if val is not None else {}
        if app == "meoo":
            bal, _ = _meoo_balance(credential)
            return {"total_reward_credits": bal} if bal is not None else {}
        if app == "modelscope":
            bal = _modelscope_balance(credential)
            return {"total_reward_credits": bal} if bal is not None else {}
        if app in RELAY_APPS:
            if not relay_has_session(app, credential):
                return {}
            if app == "voapi":
                bal = _voapi_balance_value(_voapi_user_info(credential))
                return {"balance": bal} if bal is not None else {}
            info = _newapi_self(credential, app) if app in NEWAPI_FAMILY_APPS else _sub2api_me(credential)
            values = {key: info[key] for key in ("balance", "quota", "credits", "remaining")
                      if type(info.get(key)) in (float, int)}
            if app in NEWAPI_FAMILY_APPS and "quota" in values:
                unit = profile.get("quota_per_unit")
                if not unit:
                    try:
                        code, status, _ = _http("GET", _relay_base(credential) + "/api/status", {"Accept": "application/json"}, relay=True)
                        if code == 200 and isinstance(status, dict):
                            data = status.get("data") if isinstance(status.get("data"), dict) else status
                            unit = data.get("quota_per_unit")
                    except ProviderError:
                        pass  # The raw quota is still meaningful if the conversion factor is unavailable.
                if type(unit) in (float, int) and unit > 0:
                    values["quota_per_unit"] = unit
            return values
        return {}
    finally:
        reset_http_context(context)


def run_provider(
    kind: str,
    app: str,
    credential: dict[str, Any],
    profile: dict[str, Any],
    *,
    progress: Any = None,
    proxy: str | None = None,
    timeout: float | None = None,
    metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if app == OPENAI_APP:
        return _outcome("info", "UNSUPPORTED", "OpenAI 不支持签到", {})
    tokens = set_http_context(proxy, timeout, progress, metrics if metrics is not None else {})
    try:
        if app in RELAY_APPS and not relay_has_session(app, credential):
            if kind == "test":
                return _relay_key_test(credential)
            if kind == "checkin":
                return _outcome(
                    "info",
                    "UNSUPPORTED",
                    "API Key 账户不支持签到，请使用账号密码登录添加",
                    {"api_key_only": True},
                )
        if kind == "test":
            if app == "workbuddy":
                return _workbuddy_test(credential, profile)
            if app == "workbuddy_ai":
                return _workbuddy_global_test(credential, profile, app)
            if app == "codebuddy_ai":
                return _workbuddy_global_test(credential, profile, app)
            if app in ("qoder", "qoder_global"):
                return _qoder_test(credential, profile)
            if app in ("trae", "trae_global"):
                return _trae_test(credential, profile)
            if app == "minimax_code":
                return _minimax_test(credential, profile)
            if app == "codearts":
                return _codearts_test(credential, profile)
            if app in ("monkeycode", "monkeycode_global"):
                return _monkeycode_test(credential, profile)
            if app in ("zcode", "zcode_global"):
                return _zcode_test(credential, profile)
            if app == "dumate":
                return _dumate_test(credential, profile)
            if app == "meoo":
                return _meoo_test(credential, profile)
            if app == "modelscope":
                return _modelscope_test(credential, profile)
            if app in NEWAPI_FAMILY_APPS:
                return _newapi_test(credential, profile, app)
            if app == "voapi":
                return _voapi_test(credential, profile)
            if app == "sub2api":
                return _sub2api_test(credential, profile)
        elif kind == "checkin":
            if app == "workbuddy":
                return _workbuddy_checkin(credential, profile)
            if app == "workbuddy_ai":
                return _workbuddy_global_checkin(credential, profile, app)
            if app == "codebuddy_ai":
                return _workbuddy_global_checkin(credential, profile, app)
            if app in ("qoder", "qoder_global"):
                return _qoder_checkin(credential, profile)
            if app in ("trae", "trae_global"):
                return _trae_checkin(credential, profile)
            if app == "minimax_code":
                return _minimax_checkin(credential, profile)
            if app == "codearts":
                return _codearts_checkin(credential, profile)
            if app in ("monkeycode", "monkeycode_global"):
                return _monkeycode_checkin(credential, profile)
            if app in ("zcode", "zcode_global"):
                return _zcode_checkin(credential, profile)
            if app == "dumate":
                return _dumate_checkin(credential, profile)
            if app == "meoo":
                return _meoo_checkin(credential, profile)
            if app == "modelscope":
                return _modelscope_checkin(credential, profile)
            if app in NEWAPI_FAMILY_APPS:
                return _newapi_checkin(credential, profile, app)
            if app == "voapi":
                return _voapi_checkin(credential, profile)
            if app == "sub2api":
                return _sub2api_checkin(credential, profile)
        raise ProviderError("不支持的运行类型或应用")
    finally:
        reset_http_context(tokens)
