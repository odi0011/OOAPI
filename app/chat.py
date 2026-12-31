"""各平台真实模型目录与对话调用（流式）。

支持：
- WorkBuddy / CodeBuddy CN / 国际版（/v2/chat/completions）
- Qoder CN / Global（COSY 签名 + agent_chat_generation）
- Trae CN / Global（llm_raw_chat）
- New API / Sub2API（自动获取 API Key 后走 OpenAI 兼容接口）
"""

from __future__ import annotations

import base64
import contextvars
import hashlib
import json
import re
import secrets
import socket
import threading
import time
import uuid
from pathlib import Path
from contextlib import contextmanager
from typing import Any, Iterator
from urllib.parse import quote, urlsplit

import httpx
from . import usage as usage_meter, openai_provider, gateway_media
from cryptography.hazmat.primitives import hashes, padding as sym_padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import codebuddy_proxy, db, dot_bridge, login, providers, qoder_limits, relay_http, relay_keys as relay_util, wb_compat

APP_DIR = Path(__file__).resolve().parent
QODER_BASEPROMPT = APP_DIR / "qoder_baseprompt.json"

_CHAT_WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)
TRAE_CATALOG_CN = APP_DIR / "trae_catalog_cn.json"
TRAE_CATALOG_INTL = APP_DIR / "trae_catalog_intl.json"

_models_lock = threading.Lock()
_models_account_locks: dict[int, threading.RLock] = {}
_qoder_busy: set[int] = set()
_models_cache: dict[int, tuple[float, list[dict[str, Any]]]] = {}
# Official rows always go through revision-checked reads; never expose them to legacy cache readers.
_official_models_cache: dict[int, tuple[float, list[dict[str, Any]], str]] = {}
_relay_routes_cache: dict[int, tuple[float, dict[str, list[str]], tuple[tuple[str, Any], ...], dict]] = {}
_models_generation: dict[int, int] = {}
MODELS_TTL = 600
_job_transport = contextvars.ContextVar("odai_model_job_transport", default=None)


@contextmanager
def job_transport(proxy: str | None, timeout: float):
    token = _job_transport.set((proxy, timeout))
    try:
        yield
    finally:
        _job_transport.reset(token)


class ChatError(Exception):
    def __init__(self, message: str, *, field: str | None = None, result: str = 'ERROR',
                 details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.field = field
        self.result = result
        self.details = details or {}


def _clean(value: Any) -> str:
    if value is None or isinstance(value, (dict, list, bool)):
        return ""
    return str(value).strip()


def _proxy_for(app: str, profile: dict[str, Any] | None = None) -> str | None:
    try:
        proxies = db.resolve_proxies(db.load_settings(), app, profile)
    except Exception:
        raise ChatError("代理配置读取失败") from None
    if not proxies and db.proxy_required(app, profile):
        raise ChatError("代理节点不可用，请重新选择")
    return proxies[0] if proxies else None


def _multiplier(item: dict[str, Any]) -> float | None:
    for key in ("price_factor", "priceFactor", "consumption_rate", "rate_multiplier", "multiplier", "billing_multiplier",
                "credit_multiplier", "group_ratio", "groupRatio", "ratio", "credits"):
        value = _clean(item.get(key))
        if key == "credits" and not re.search(r"[×x]", value, re.I):
            continue
        match = re.fullmatch(r"[x×]?\s*(\d+(?:\.\d+)?)\s*(?:[x×倍]|credits?)?", value, re.I)
        if match and len(match[1]) <= 16:
            return float(match[1])
    return None


def _parse_factor(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"[x×]?\s*(\d+(?:\.\d+)?)\s*(?:[x×倍]|credits?)?", value.strip(), re.I)
    if not match or len(match.group(1)) > 16:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _number_value(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and re.fullmatch(r"-?\d+(?:\.\d+)?", value.strip()):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _scan_key_meta(payload: Any) -> dict[str, Any]:
    """Read key-level multiplier and balance from a relay response, ignoring secret strings."""
    result: dict[str, Any] = {
        "values": {}, "multiplier": None, "group": None, "quota_per_unit": None, "ratios": {},
    }
    seen: set[int] = set()

    def visit(node: Any, depth: int = 0) -> None:
        if not isinstance(node, dict) or depth > 3 or id(node) in seen:
            return
        seen.add(id(node))
        for key in ("effective_rate_multiplier", "resolved_rate_multiplier", "user_rate_multiplier", "group_rate_multiplier",
                    "rate_multiplier", "rateMultiplier", "key_multiplier", "keyMultiplier", "multiplier", "price_factor", "priceFactor"):
            if key in node and result["multiplier"] is None:
                val = _parse_factor(node.get(key))
                if val is not None:
                    result["multiplier"] = val
        group = node.get("group")
        if isinstance(group, str) and group.strip() and result["group"] is None:
            result["group"] = group.strip()
        elif isinstance(group, dict):
            if result["group"] is None and group.get("name"):
                result["group"] = str(group["name"])
            if result["multiplier"] is None:
                for key in ("rate_multiplier", "rateMultiplier", "multiplier", "price_factor", "priceFactor", "ratio"):
                    val = _parse_factor(group.get(key))
                    if val is not None:
                        result["multiplier"] = val
                        break
        for ratio_key in ("group_ratio", "groupRatio", "group_ratios"):
            mapping = node.get(ratio_key)
            if isinstance(mapping, dict):
                for name, raw_val in mapping.items():
                    val = None
                    if isinstance(raw_val, dict):
                        for k in ("ratio", "rate_multiplier", "price_factor", "multiplier"):
                            val = _parse_factor(raw_val.get(k))
                            if val is not None:
                                break
                    else:
                        val = _parse_factor(raw_val)
                    if val is not None:
                        result["ratios"][str(name)] = val
        for key in ("quota_per_unit", "quotaPerUnit"):
            val = _number_value(node.get(key))
            if val is not None and val > 0 and result["quota_per_unit"] is None:
                result["quota_per_unit"] = val
        for key in ("balance", "remaining"):
            val = _number_value(node.get(key))
            if val is not None:
                result["values"].setdefault("balance", val)
        if "credits" in node:
            val = _number_value(node.get("credits"))
            if val is not None:
                result["values"].setdefault("balance", val)
        if isinstance(node.get("user_quota"), dict):
            visit(node["user_quota"], depth + 1)
        for key in (() if node.get("unlimited_quota") else ("quota", "total_available")):
            val = _number_value(node.get(key))
            if val is not None:
                result["values"].setdefault("quota", val)
        for key in ("data", "result", "token", "key_info", "keyInfo", "user", "account", "token_info"):
            child = node.get(key)
            if isinstance(child, dict):
                visit(child, depth + 1)

    visit(payload)
    if result["multiplier"] is None and result["group"] and result["group"] in result["ratios"]:
        result["multiplier"] = result["ratios"][result["group"]]
    return result


def probe_relay_key_meta(
    app: str, base_url: str, key: str, extra_headers: dict[str, Any] | None = None, proxy: str | None = None
) -> dict[str, Any]:
    """Best-effort lookup of the key multiplier and available balance using an API key."""
    headers = {
        "Accept": "application/json",
        "Authorization": "Bearer " + key,
        "User-Agent": _CHAT_WEB_UA,
    }
    headers.update(extra_headers or {})
    if app in db.NEWAPI_FAMILY_APPS:
        paths = ("/api/usage/token/", "/api/status", "/api/pricing")
    elif app == "voapi":
        paths = ("/api/user/info",)
    else:
        paths = ("/v1/sub2api/billing", "/v1/usage")
    merged: dict[str, Any] = {
        "values": {}, "multiplier": None, "group": None, "quota_per_unit": None, "ratios": {},
    }
    with _client(4.0, proxy, relay=True) as client:
        for path in paths:
            try:
                resp = client.get(base_url + path, headers=headers)
            except httpx.HTTPError:
                continue
            if resp.status_code != 200:
                continue
            try:
                payload = resp.json()
            except ValueError:
                continue
            part = _scan_key_meta(payload)
            merged["ratios"].update(part["ratios"])
            if merged["multiplier"] is None:
                merged["multiplier"] = part["multiplier"]
            if not merged["group"]:
                merged["group"] = part["group"]
            if merged["quota_per_unit"] is None:
                merged["quota_per_unit"] = part["quota_per_unit"]
            for k, v in part["values"].items():
                merged["values"].setdefault(k, v)
            if merged["multiplier"] is not None and merged["values"]:
                break
    if merged["multiplier"] is None and merged["group"] and merged["group"] in merged["ratios"]:
        merged["multiplier"] = merged["ratios"][merged["group"]]
    if merged["values"].get("quota") is not None and merged["quota_per_unit"]:
        merged["values"]["quota_per_unit"] = merged["quota_per_unit"]
    return {"values": merged["values"], "key_multiplier": merged["multiplier"]}


def _catalog_limits(item):
    limits = {}
    for name, fields in {
        "max_output_tokens": ("max_output_tokens", "maxOutputTokens", "max_completion_tokens"),
        "shared_context_tokens": ("shared_context_tokens", "max_total_tokens", "maxTotalTokens", "total_context_window"),
    }.items():
        for field in fields:
            value = item.get(field)
            if type(value) is int and value > 0:
                limits[name] = value
                break
    return limits


def _relay_model_rows(body: Any) -> list[dict[str, Any]]:
    rows = body.get("data") if isinstance(body, dict) else body
    if not isinstance(rows, list):
        return []
    models: list[dict[str, Any]] = []
    for item in rows:
        if isinstance(item, str):
            if item.strip():
                models.append({"id": item.strip(), "name": item.strip()})
        elif isinstance(item, dict):
            mid = _clean(item.get("id") or item.get("name"))
            if mid:
                models.append({
                    "id": mid,
                    "name": _clean(item.get("display_name")) or _clean(item.get("name")) or mid,
                    **_catalog_limits(item),
                    **gateway_media.declarations(item),
                    "context_length": item.get("max_input_tokens") or item.get("context_length") or item.get("context_window"),
                })
    return models


def validate_relay_key(
    app: str, base_url: str, api_key: str, extra_headers: dict[str, Any] | None = None,
    *, proxy_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if app not in db.RELAY_APPS:
        raise ChatError("仅中转站支持 API Key 添加")
    proxy = _proxy_for(app, proxy_profile)
    try:
        base = providers._parse_relay_base({"base_url": base_url}, proxy)
    except ValueError as exc:
        raise ChatError(str(exc), field="base_url") from None
    try:
        key = providers.normalize_api_key(api_key)
    except ValueError as exc:
        raise ChatError(str(exc), field="api_key") from None
    credential: dict[str, Any] = {
        "base_url": base,
        "api_key": key,
        "headers": dict(extra_headers or {}),
    }
    profile: dict[str, Any] = {"base_url": base, "site": urlsplit(base).hostname or ""}
    headers = _relay_headers(credential)
    headers["Authorization"] = "Bearer " + key
    try:
        with _client(20.0, proxy, relay=True) as client:
            resp = client.get(base + "/v1/models", headers=headers)
    except httpx.HTTPError as exc:
        raise ChatError(f"连接站点失败（{type(exc).__name__}）", field="base_url") from None
    if resp.status_code in (401, 403):
        raise ChatError(f"API Key 无效或已被拒绝（HTTP {resp.status_code}）", field="api_key")
    if resp.status_code == 404:
        raise ChatError("站点未提供 /v1/models 接口，请检查站点地址", field="base_url")
    if resp.status_code >= 400:
        raise ChatError(f"连接站点失败（HTTP {resp.status_code}）")
    try:
        body = resp.json()
    except ValueError:
        raise ChatError("模型列表返回不是 JSON，请检查站点地址", field="base_url") from None
    models = _relay_model_rows(body)
    if not models:
        raise ChatError("模型列表为空，未获取到可用模型")
    meta = probe_relay_key_meta(app, base, key, credential["headers"], proxy)
    if meta["key_multiplier"] is not None:
        credential["key_multiplier"] = meta["key_multiplier"]
    return {"credential": credential, "profile": profile, "models_count": len(models), "meta": meta}


def probe_account_key(account_id: int) -> dict[str, Any]:
    secret = db.get_account_secret(account_id)
    if not secret or secret["app"] not in db.RELAY_APPS:
        return {"values": {}, "key_multiplier": None}
    credential = secret["credential"]
    key = _clean(credential.get("api_key"))
    if not key:
        return {"values": {}, "key_multiplier": None}
    base = str(credential.get("base_url") or "").rstrip("/")
    if not base:
        return {"values": {}, "key_multiplier": None}
    proxy = _proxy_for(secret["app"], secret["profile"])
    meta = probe_relay_key_meta(secret["app"], base, key, credential.get("headers"), proxy)
    with login.relay_lock(account_id):
        latest = db.get_account_secret(account_id)
        if not latest or latest["credential"].get("api_key") != key:
            return {"values": {}, "key_multiplier": None}
        credential = latest["credential"]
        if meta["key_multiplier"] is None or credential.get("key_multiplier") == meta["key_multiplier"]:
            return meta
        credential["key_multiplier"] = meta["key_multiplier"]
        active_id = str(credential.get("active_key_id") or "")
        for item in credential.get("relay_keys") or []:
            if isinstance(item, dict) and str(item.get("id")) == active_id:
                item["multiplier"] = meta["key_multiplier"]
        db.update_account(account_id, credential=credential)
    return meta


def _client(timeout: float = 60.0, proxy: str | None = None, *, relay: bool = False, target: str = '') -> httpx.Client:
    transport = _job_transport.get()
    if transport is not None:
        job_proxy, timeout = transport
        proxy = job_proxy or proxy
    kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(timeout, connect=min(10.0, timeout)),
        "follow_redirects": False,
        "trust_env": False,
    }
    if proxy:
        kwargs["proxy"] = proxy
    if relay:
        kwargs["event_hooks"] = relay_http.request_hooks(proxy)
    else:
        mounts = codebuddy_proxy.mounts(target, proxy) if proxy else {}
        if mounts:
            kwargs["mounts"] = mounts
        else:
            kwargs["event_hooks"] = relay_http.request_hooks(proxy)
    return httpx.Client(**kwargs)


def _origin_for(app: str, credential: dict[str, Any]) -> str:
    if app == "workbuddy":
        return "https://www.codebuddy.cn"
    if app == "workbuddy_ai":
        return "https://www.workbuddy.ai"
    if app == "codebuddy_ai":
        return "https://www.codebuddy.ai"
    return ""


# ---------------------------------------------------------------------------
# WorkBuddy / CodeBuddy
# ---------------------------------------------------------------------------


def _wb_chat_base(app: str, credential: dict[str, Any]) -> str:
    if app == "workbuddy":
        return "https://copilot.tencent.com"
    if app == "workbuddy_ai":
        return "https://www.workbuddy.ai"
    if app == "codebuddy_ai":
        return "https://www.codebuddy.ai"
    return str(credential.get("endpoint") or "").rstrip("/")


def _wb_billing_base(app: str, credential: dict[str, Any]) -> str:
    if app == "workbuddy":
        return "https://www.codebuddy.cn"
    return _wb_chat_base(app, credential)


def _wb_chat_headers(
    app: str,
    credential: dict[str, Any],
    *,
    accept: str = "application/json",
    ids: dict[str, str] | None = None,
) -> dict[str, str]:
    del accept
    if ids is None:
        ids = wb_compat.trace_ids(app, credential, [])
    return wb_compat.chat_headers(app, credential, ids)


WB_APPS = frozenset(("workbuddy", "workbuddy_ai", "codebuddy_ai"))


def _wb_limits(item):
    """Only retain documented per-model controls; missing declarations are unknown."""
    raw = item.get("reasoning")
    raw = raw if isinstance(raw, dict) else {}
    levels = raw.get("supportedEfforts")
    valid = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")
    cap = {}
    if isinstance(levels, list):
        levels = [x for x in levels if x in valid]
        if levels:
            cap["levels"] = levels
    default = raw.get("defaultEffort")
    if default in valid:
        cap["default"] = default
    if isinstance(raw.get("canDisableThinking"), bool):
        cap["switch"] = raw["canDisableThinking"]
    result = {"wb_reasoning": cap, **_catalog_limits(item)}
    for key, field in (("supportsToolCall","supports_tools"), ("supportsImages","supports_images"),
                       ("supportsReasoning","supports_reasoning")):
        if isinstance(item.get(key), bool):
            result[field] = item[key]
    maximum = item.get("maxOutputTokens")
    if type(maximum) is int and maximum > 0:
        result["max_output_tokens"] = maximum
    return result


def wb_options(options, meta, requested="", *, smart_adapt=False):
    """Convert an explicit thinking toggle to one supported control, never invent an effort."""
    opts = dict(options or {})
    cap = meta.get("wb_reasoning") or {}
    levels = cap.get("levels", [])
    thinking = (opts.get("thinking") or {}).get("type")
    effort = opts.get("reasoning_effort")
    if thinking == "disabled":
        if cap.get("switch") is False:
            if not smart_adapt:
                raise ValueError("该上游模型不允许关闭思考")
            opts.pop("thinking", None)
            opts.pop("reasoning_effort", None)
            default_effort = cap.get("default")
            if default_effort and (not levels or default_effort in levels):
                opts["reasoning_effort"] = default_effort
            return opts
        opts.pop("reasoning_effort", None)
    elif effort or thinking == "enabled":
        if meta.get("supports_reasoning") is False:
            if not smart_adapt:
                raise ValueError("该上游模型未开放推理")
            opts.pop("thinking", None)
            opts.pop("reasoning_effort", None)
            return opts
        if effort and requested and requested in levels:
            effort = requested
        if not effort and thinking == "enabled" and cap.get("default") in levels:
            effort = cap["default"]
        if levels and effort and effort not in levels:
            if not smart_adapt:
                raise ValueError("该上游模型支持的推理强度为 " + " / ".join(levels))
            default_effort = cap.get("default")
            effort = default_effort if default_effort in levels else None
            if not effort:
                opts.pop("reasoning_effort", None)
                if thinking == "enabled":
                    opts.pop("thinking", None)
        if effort:
            opts["reasoning_effort"] = effort
            if thinking == "enabled" and effort in levels:
                opts.pop("thinking", None)
    return opts


def wb_catalog_fresh(aid):
    with _models_lock:
        cached = _models_cache.get(aid)
    return bool(cached and time.time() - cached[0] <= MODELS_TTL)


def wb_cached_meta(aid, model):
    with _models_lock:
        cached = _models_cache.get(aid)
    if not cached or time.time() - cached[0] > MODELS_TTL:
        return {}
    return next((m for m in cached[1] if m.get("id")==model), {})


def _wb_models(
    app: str, credential: dict[str, Any], profile: dict[str, Any], settings: dict[str, Any]
) -> list[dict[str, Any]]:
    global_region = app != "workbuddy"
    base = _wb_chat_base(app, credential)
    path = "/v3/config" if global_region else "/console/enterprises/personal/models"
    billing = _wb_billing_base(app, credential)
    headers = {
        "Authorization": "Bearer " + str(credential.get("accessToken") or ""),
        "Accept": "application/json",
        "Origin": billing,
        "Referer": billing + "/",
        "User-Agent": (
            "WorkBuddyAI/5.5.2" if global_region else "CLI/2.63.2 CodeBuddy/2.63.2"
        ),
    }
    if global_region:
        headers["X-Requested-With"] = "XMLHttpRequest"
        headers["X-Product"] = "SaaS"
    proxies = db.resolve_proxies(settings, app, profile)
    if not proxies and db.proxy_required(app, profile):
        raise ChatError("代理节点不可用，请重新选择", result="NETWORK")
    for attempt in range(2 if global_region else 1):
        proxy = proxies[attempt % len(proxies)] if proxies else None
        try:
            with _client(30, proxy, target=base) as client:
                resp = client.get(base + path, headers=headers)
            if not global_region or resp.status_code not in (502, 503, 504) or attempt:
                break
        except httpx.HTTPError as exc:
            if not global_region or attempt:
                raise ChatError("模型目录：" + codebuddy_proxy.failure(exc, proxy), result="NETWORK") from None
        time.sleep(0.35)
    if resp.status_code == 401:
        raise ChatError("登录态已失效（HTTP 401），请重新登录")
    if resp.status_code >= 400:
        raise ChatError(f"获取模型清单失败（HTTP {resp.status_code}）：{resp.text[:200]}")
    try:
        body = resp.json()
    except ValueError:
        raise ChatError("模型清单返回不是 JSON") from None
    if not isinstance(body, dict):
        raise ChatError("模型清单格式异常")
    if body.get("code") not in (None, 0, "0", 200, "200"):
        raise ChatError(str(body.get("msg") or body.get("message") or "获取模型清单失败"))
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    raw_models = data.get("models") if isinstance(data.get("models"), list) else []
    agents = data.get("agents") if isinstance(data.get("agents"), list) else []
    cli_ids: list[str] | None = None
    for agent in agents:
        if isinstance(agent, dict) and agent.get("name") == "cli" and isinstance(agent.get("models"), list):
            cli_ids = [str(x) for x in agent["models"] if isinstance(x, str)]
            break
    by_id: dict[str, dict[str, Any]] = {}
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        mid = _clean(item.get("id"))
        if not mid or item.get("disabled") is True:
            continue
        by_id[mid] = {
            **_wb_limits(item),
            "id": mid,
            "name": _clean(item.get("name")) or mid,
            "multiplier": _multiplier(item),
            "context_length": item.get("maxInputTokens") or item.get("contextWindow", {}).get("defaultLength")
            if isinstance(item.get("contextWindow"), dict)
            else item.get("maxInputTokens"),
        }
    if cli_ids:
        models = [by_id[mid] for mid in cli_ids if mid in by_id]
    else:
        models = list(by_id.values())
    if not models:
        raise ChatError("模型清单为空")
    return models


def _wb_chat_options(options: dict[str, Any] | None) -> dict[str, Any]:
    opts = dict(options or {})
    choice = opts.get('tool_choice')
    if isinstance(choice, dict) and choice.get('type') == 'function':
        fn = choice.get('function') if isinstance(choice.get('function'), dict) else {}
        name = fn.get('name') or choice.get('name')
        if isinstance(name, str) and name.strip():
            name = name.strip()
            tools = opts.get('tools')
            if isinstance(tools, list):
                selected = [t for t in tools if isinstance(t, dict)
                            and isinstance(t.get('function'), dict)
                            and t['function'].get('name') == name]
                if selected:
                    opts['tools'] = selected
            opts['tool_choice'] = 'required'
        else:
            opts.pop('tool_choice', None)
    elif isinstance(choice, str):
        if choice not in ('auto', 'none', 'required'):
            opts.pop('tool_choice', None)
    elif choice is not None:
        opts.pop('tool_choice', None)
    return opts


def _advisory_text(text: str) -> bool:
    if not text:
        return False
    return ("send it again" in text.lower()
            or "重新发送" in text or "重新發送" in text or "重新傳送" in text)


def _advisory_body(body: Any) -> bool:
    try:
        return _advisory_text(json.dumps(body, ensure_ascii=False))
    except (TypeError, ValueError):
        return _advisory_text(str(body))


def _is_11128_error(exc: ChatError) -> bool:
    return (exc.result == "UPSTREAM_REJECTED"
            and str((exc.details or {}).get("code") or "") == "11128")


def _wb_chat_stream(
    app: str,
    credential: dict[str, Any],
    profile: dict[str, Any],
    settings: dict[str, Any],
    model: str,
    messages: list[dict[str, Any]],
    options: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    opts = _wb_chat_options(options)
    payload, ids, realm = wb_compat.prepare_chat_payload(app, credential, model, messages, opts)
    headers = _wb_chat_headers(app, credential, ids=ids)
    url = _wb_chat_base(app, credential) + "/v2/chat/completions"
    proxy = _proxy_for(app, profile)
    key = wb_compat.rescue_key(payload, realm, model)
    applied: list[int] = []
    if key:
        for step in wb_compat.rescue_lookup(key):
            if wb_compat.apply_rescue_step(payload, step):
                applied.append(step)
    remembered = bool(applied)
    stage = applied[-1] if applied else 0
    advisory_left = 2
    while True:
        emitted = False
        try:
            for event in _stream_openai_sse(url, headers, payload, proxy, on_reasoning=True):
                if event.get("type") in ("delta", "reasoning", "tool_calls"):
                    emitted = True
                yield event
            if applied and key:
                wb_compat.rescue_remember(key, applied)
            return
        except ChatError as exc:
            if emitted or not _is_11128_error(exc):
                raise
            if remembered and key:
                wb_compat.rescue_forget(key)
                remembered = False
            if exc.details.get("advisory") and advisory_left > 0:
                delay = 0.4 if advisory_left == 2 else 0.8
                advisory_left -= 1
                time.sleep(delay)
                continue
            progressed = False
            while stage < 3:
                stage += 1
                if wb_compat.apply_rescue_step(payload, stage):
                    applied.append(stage)
                    progressed = True
                    break
            if not progressed:
                raise


def relay_balance_exhausted(body) -> bool:
    """Recognize explicit provider billing errors only. Never scan assistant content."""
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return False
    if not isinstance(body, dict):
        return False
    err = body.get("error", body)
    if not isinstance(err, dict):
        return False
    code = _clean(err.get("code")).lower()
    kind = _clean(err.get("type")).lower()
    if code == "insufficient_balance":
        return True
    return (not code and kind == "billing_error" and
            _clean(err.get("message")).lower().rstrip(".") in ("insufficient balance", "insufficient account balance"))


def _check_upstream_policy(body, status=400, request_id=None, advisory=None):
    if not isinstance(body, dict):
        return
    if advisory is None:
        advisory = _advisory_body(body)
    rid = body.get('requestId') or body.get('request_id')
    if isinstance(rid,str) and re.fullmatch(r'[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}',rid):
        request_id = rid
    err = body.get('error')
    if isinstance(err, dict):
        _check_upstream_policy(err, status, request_id, advisory)
    code = str(body.get('code', ''))
    policy = body.get('retry_policy')
    if code == '11148':
        raise ChatError('工具调用与返回结果不匹配（11148）',result='INVALID_TOOLS',details={'terminal':True})
    if code == '11128' or (isinstance(policy,dict) and policy.get('retry') is False):
        reason = '渠道未经上游授权（11128），请检查渠道授权' if code=='11128' else '上游明确拒绝重试'
        details = {'terminal':True,'status_code':status,'code':code,'request_id':request_id}
        if code == '11128':
            details['advisory'] = bool(advisory)
        raise ChatError(reason,result='UPSTREAM_REJECTED',details=details)


class StreamCancellation:
    """Only interrupt the socket of the current private synchronous HTTP stream."""
    def __init__(self):
        self.cancelled = threading.Event()
        self.lock = threading.Lock()
        self.socket = None

    def cancel(self):
        self.cancelled.set()
        with self.lock:
            if self.socket is not None:
                try:
                    self.socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    @contextmanager
    def bind(self, response):
        stream = getattr(response, "extensions", {}).get("network_stream")
        with self.lock:
            if self.cancelled.is_set():
                raise ChatError("客户端已断开")
            self.socket = stream.get_extra_info("socket") if stream else None
        try:
            yield
        finally:
            with self.lock:
                self.socket = None


stream_cancellation = contextvars.ContextVar("stream_cancellation", default=None)


@contextmanager
def _http_stream(client, *args, **kwargs):
    stop = stream_cancellation.get()
    if stop and stop.cancelled.is_set():
        raise ChatError("客户端已断开")
    with client.stream(*args, **kwargs) as response:
        if stop is None:
            yield response
        else:
            with stop.bind(response):
                yield response


def _stream_openai_sse(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    proxy: str | None,
    *,
    on_reasoning: bool = False,
    relay: bool = False,
) -> Iterator[dict[str, Any]]:
    usage: dict[str, Any] = {}
    reasoning_sent = ""
    finished = False
    with _client(120, proxy, relay=relay, target=url) as client:
        try:
            yield {"type": "request"}
            with _http_stream(client, "POST", url, headers=headers, json=payload) as resp:
                if resp.status_code >= 400:
                    body_text = resp.read().decode("utf-8", "replace")
                    raw = _redact_upstream(body_text, headers)
                    advisory = _advisory_text(body_text)
                    try:
                        parsed = resp.json()
                    except ValueError:
                        parsed = None
                    if isinstance(parsed, dict):
                        _check_upstream_policy(parsed, resp.status_code, advisory=advisory)
                    elif "11128" in body_text:
                        raise ChatError(
                            '渠道未经上游授权（11128），请检查渠道授权',
                            result='UPSTREAM_REJECTED',
                            details={'terminal': True, 'status_code': resp.status_code,
                                     'code': '11128', 'request_id': None, 'advisory': advisory},
                        )
                    if resp.status_code == 401:
                        raise ChatError("登录态已失效（HTTP 401），请重新登录")
                    if relay and resp.status_code == 403 and relay_balance_exhausted(parsed):
                        raise ChatError("上游余额不足（HTTP 403）", result="NO_ENTITLEMENT",
                                        details={"code": "upstream_balance", "status_code": 403,
                                                 "retry_after_sec": qoder_limits._seconds(resp.headers.get("Retry-After"))})
                    if resp.status_code == 429:
                        wait = qoder_limits._seconds(resp.headers.get('Retry-After'))
                        raise ChatError('请求被限流（HTTP 429）', result='RATE_LIMITED',
                                        details={'retry_after_sec': wait} if wait else None)
                    if resp.status_code == 400 and ('11148' in raw or 'tool calls and tool results do not match' in raw):
                        raise ChatError('工具调用与返回结果不匹配（11148），请核对工具调用 ID', result='INVALID_TOOLS', details={'terminal': True})
                    raise ChatError(f"上游返回 HTTP {resp.status_code}：{raw[:240]}")
                if resp.is_success:
                    yield {"type": "connected"}
                for line in resp.iter_lines():
                    if not line:
                        continue
                    text = line.strip()
                    if text.startswith(":"):
                        continue
                    if text.startswith("data:"):
                        text = text[5:].strip()
                    if not text:
                        continue
                    if text == "[DONE]":
                        finished = True
                        break
                    try:
                        chunk = json.loads(text)
                    except ValueError:
                        if line.strip().startswith("data:"):
                            raise ChatError("上游流数据损坏") from None
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    _check_upstream_policy(chunk)
                    if chunk.get("error"):
                        if relay and relay_balance_exhausted(chunk):
                            raise ChatError("上游余额不足", result="NO_ENTITLEMENT")
                        err = chunk.get("error")
                        msg = err.get("message") if isinstance(err, dict) else str(err)
                        raise ChatError(f"上游错误：{_redact_upstream(str(msg), headers)}")
                    if isinstance(chunk.get("usage"), dict):
                        usage_meter.merge(usage,chunk["usage"])
                    for choice in chunk.get("choices") or []:
                        if not isinstance(choice, dict):
                            continue
                        if choice.get('finish_reason'):
                            finished = True
                            yield {'type':'finish','reason':choice['finish_reason']}
                        delta = choice.get("delta") or {}
                        if not isinstance(delta, dict):
                            continue
                        if delta.get('tool_calls'):
                            yield {'type': 'tool_calls', 'calls': delta['tool_calls']}
                        if on_reasoning:
                            frag = delta.get("reasoning_content") or delta.get("reasoning")
                            if isinstance(frag, str) and frag:
                                if frag.startswith(reasoning_sent) and len(frag) >= len(reasoning_sent):
                                    piece = frag[len(reasoning_sent):]
                                    reasoning_sent = frag
                                elif reasoning_sent.startswith(frag):
                                    piece = ""
                                else:
                                    piece = frag
                                    reasoning_sent += frag
                                if piece:
                                    yield {"type": "reasoning", "text": piece}
                        content = delta.get("content")
                        if isinstance(content, str) and content:
                            yield {"type": "delta", "text": content}
        except httpx.HTTPError as exc:
            raise ChatError(codebuddy_proxy.failure(exc, proxy), result="NETWORK") from None
    if not finished:
        raise ChatError("上游流提前断开，未收到结束标记")
    from . import reconciliation
    receipt = reconciliation.ref(getattr(resp,"headers",{})) if relay else None
    extracted = usage_meter.extract(usage)
    total = int(usage.get("total_tokens") or (extracted["prompt_tokens"] + extracted["completion_tokens"]))
    credits = usage.get('credits', usage.get('credit'))
    yield {
        "type": "usage",
        "tokens": total,
        **extracted,
        "credits": credits,
        "receipt": receipt,
    }


# ---------------------------------------------------------------------------
# Qoder COSY
# ---------------------------------------------------------------------------

QODER_CUSTOM_ALPHABET = "_doRTgHZBKcGVjlvpC,@aFSx#DPuNJme&i*MzLOEn)sUrthbf%Y^w.(kIQyXqWA!"
QODER_STD_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
QODER_SERVER_PUB_PEM = """-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDA8iMH5c02LilrsERw9t6Pv5Nc
4k6Pz1EaDicBMpdpxKduSZu5OANqUq8er4GM95omAGIOPOh+Nx0spthYA2BqGz+l
6HRkPJ7S236FZz73In/KVuLnwI8JJ2CbuJap8kvheCCZpmAWpb/cPx/3Vr/J6I17
XcW+ML9FoCI6AOvOzwIDAQAB
-----END PUBLIC KEY-----"""


def _qoder_encode(plain: bytes) -> str:
    std = base64.b64encode(plain).decode("ascii")
    n = len(std)
    a = n // 3
    rearranged = std[n - a :] + std[a : n - a] + std[:a]
    out = []
    for ch in rearranged:
        if ch == "=":
            out.append("$")
        else:
            idx = QODER_STD_ALPHABET.find(ch)
            out.append(QODER_CUSTOM_ALPHABET[idx] if idx >= 0 else ch)
    return "".join(out)


def _qoder_sorted_compact(obj: dict[str, Any]) -> bytes:
    parts = []
    for key in sorted(obj):
        value = obj[key]
        if value is None:
            encoded = '""'
        else:
            encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        parts.append(json.dumps(key, ensure_ascii=False) + ":" + encoded)
    return ("{" + ",".join(parts) + "}").encode("utf-8")


def _qoder_derive_id(uid: str, salt: str) -> str:
    return hashlib.md5(f"{salt}:{uid}".encode("utf-8")).hexdigest()


class QoderCosy:
    def __init__(
        self,
        uid: str,
        nickname: str,
        access_token: str,
        refresh_token: str,
        user_type: str = "personal_professional_trial",
        machine_id: str = "",
    ) -> None:
        self.uid = uid
        self.machine_id = _clean(machine_id) or _qoder_derive_id(uid, "machine")
        raw = hashlib.sha512(f"machinetoken:{uid}".encode("utf-8")).digest()
        self.machine_token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")[:43]
        self.machine_type = _qoder_derive_id(uid, "machinetype")[:18]
        temp_key = uuid.uuid4().hex[:16].encode("ascii")
        pub = serialization.load_pem_public_key(QODER_SERVER_PUB_PEM.encode("ascii"))
        wrapped = pub.encrypt(temp_key, asym_padding.PKCS1v15())
        self.cosy_key = base64.b64encode(wrapped).decode("ascii")
        identity = {
            "name": nickname or "",
            "aid": uid,
            "uid": uid,
            "yx_uid": "",
            "organization_id": "",
            "organization_name": "",
            "user_type": user_type,
            "security_oauth_token": access_token,
            "refresh_token": refresh_token or "",
        }
        plain = _qoder_sorted_compact(identity)
        padder = sym_padding.PKCS7(128).padder()
        padded = padder.update(plain) + padder.finalize()
        cipher = Cipher(algorithms.AES(temp_key), modes.CBC(temp_key)).encryptor()
        encrypted = cipher.update(padded) + cipher.finalize()
        self.info = base64.b64encode(encrypted).decode("ascii")

    def headers(
        self,
        body: str,
        raw_path: str,
        model_key: str | None = None,
        *,
        sse: bool = False,
    ) -> dict[str, str]:
        payload_obj = {
            "cosyVersion": "1.1.64",
            "ideVersion": "",
            "info": self.info,
            "requestId": str(uuid.uuid4()),
            "version": "v1",
        }
        payload_b64 = base64.b64encode(_qoder_sorted_compact(payload_obj)).decode("ascii")
        date = str(int(time.time()))
        path = raw_path[5:] if raw_path.startswith("/algo") else raw_path
        sig = hashlib.md5(
            "\n".join([payload_b64, self.cosy_key, date, body, path]).encode("utf-8")
        ).hexdigest()
        headers = {
            "cosy-data-policy": "AGREE",
            "content-type": "application/json",
            "cosy-machinetype": self.machine_type,
            "cosy-clienttype": "5",
            "cosy-date": date,
            "cosy-user": self.uid,
            "cosy-key": self.cosy_key,
            "accept": "text/event-stream" if sse else "application/json",
            "cosy-clientip": "169.254.198.161",
            "authorization": f"Bearer COSY.{payload_b64}.{sig}",
            "accept-encoding": "identity",
            "cosy-version": "1.1.64",
            "cosy-machineid": self.machine_id,
            "cosy-machinetoken": self.machine_token,
            "login-version": "v2",
            "user-agent": "Go-http-client/2.0",
        }
        if sse:
            headers["cache-control"] = "no-cache"
        if model_key:
            headers["x-model-key"] = model_key
            headers["x-model-source"] = "system"
        return headers


def _qoder_is_global(credential: dict[str, Any], profile: dict[str, Any]) -> bool:
    if profile.get("region") == "global":
        return True
    host = (urlsplit(str(credential.get("base_url") or "")).hostname or "").lower()
    return host.endswith("qoder.sh")


def _qoder_gateway_hosts(global_region: bool) -> list[str]:
    if global_region:
        return ["https://api1.qoder.sh", "https://api2.qoder.sh", "https://api3.qoder.sh"]
    return ["https://gateway.qoder.com.cn"]


def _qoder_cosy(
    app: str, credential: dict[str, Any], profile: dict[str, Any]
) -> QoderCosy:
    uid = providers._qoder_uid(credential, profile)
    nickname = _clean(profile.get("nickname")) or _clean(profile.get("username")) or uid
    token = str(credential.get("token") or "")
    refresh = str(credential.get("refresh_token") or "")
    machine_id = (_clean(credential.get("machine_id")) or _clean(profile.get("machine_id"))
                  or login._qoder_machine_id(_qoder_is_global(credential, profile)))
    return QoderCosy(uid, nickname, token, refresh, machine_id=machine_id)


def _qoder_check(payload: Any, status: int, retry_after: str | None = None) -> None:
    notice = qoder_limits.classify(payload, status, retry_after)
    if notice:
        raise ChatError(notice.message, result=notice.result, details=notice.details)


def _qoder_models(
    app: str, credential: dict[str, Any], profile: dict[str, Any], settings: dict[str, Any]
) -> list[dict[str, Any]]:
    global_region = _qoder_is_global(credential, profile)
    cosy = _qoder_cosy(app, credential, profile)
    body = _qoder_encode(b"{}")
    headers = cosy.headers(body, "/algo/api/v2/model/list", None, sse=False)
    proxy = _proxy_for(app, profile)
    last_error = ""
    for host in _qoder_gateway_hosts(global_region):
        url = host + "/algo/api/v2/model/list?Encode=1"
        try:
            with _client(30, proxy) as client:
                resp = client.request("GET", url, headers=headers, content=body)
        except httpx.HTTPError as exc:
            last_error = f"{type(exc).__name__}"
            continue
        if 400 <= resp.status_code < 500:
            _qoder_check(resp.text, resp.status_code, resp.headers.get('Retry-After'))
        if not resp.is_success:
            last_error = f"HTTP {resp.status_code}"
            continue
        try:
            payload = resp.json()
        except ValueError:
            last_error = "模型清单不是 JSON"
            continue
        _qoder_check(payload, resp.status_code)
        rows = payload.get("chat") if isinstance(payload, dict) else None
        models = []
        if isinstance(rows, list):
            for entry in rows:
                if not isinstance(entry, dict):
                    continue
                key = _clean(entry.get("key"))
                if not key:
                    continue
                models.append(
                    {
                        "id": key,
                        "name": _clean(entry.get("display_name")) or key,
                        "multiplier": _multiplier(entry),
                        "is_reasoning": bool(entry.get("is_reasoning")),
                        **_catalog_limits(entry),
                        "context_length": entry.get("max_input_tokens") or entry.get("context_length"),
                    }
                )
        if models:
            return models
        last_error = "模型清单为空"
    raise ChatError(f"获取 Qoder 模型清单失败：{last_error or '未知错误'}")


def _qoder_build_chat_body(
    model_key: str,
    meta: dict[str, Any],
    messages: list[dict[str, Any]],
) -> dict[str, Any]:
    template = json.loads(QODER_BASEPROMPT.read_text(encoding="utf-8"))
    norm: list[dict[str, Any]] = []
    system_text: str | None = None
    for message in messages:
        role = str(message.get("role") or "user")
        if role == "developer":
            role = "system"
        content = message.get("content")
        if isinstance(content, list):
            text = "".join(
                str(part.get("text") or "") for part in content if isinstance(part, dict)
            )
        else:
            text = str(content or "")
        if role == "system":
            if system_text is None and text:
                system_text = text
            continue
        if role not in ("user", "assistant"):
            role = "user"
        norm.append({"role": role, "content": text})
    prompt = ""
    for message in reversed(norm):
        if message["role"] == "user" and message["content"]:
            prompt = message["content"]
            break
    if system_text is not None:
        final_messages = [{"role": "system", "content": system_text}, *norm]
    else:
        # The bundled template system message is the full Qoder CLI agent prompt
        # (~12KB, instructs TodoWrite/tool usage). With `tools: []` the agentic
        # models leak raw <tool_call>/special-token markup into plain content and
        # burn ~2.4k prompt tokens per call, so plain chat falls back to a minimal
        # assistant prompt; callers can still override with their own system turn.
        fallback = {"role": "system", "content": "You are a helpful assistant."}
        final_messages = [fallback, *norm]
    request_id = str(uuid.uuid4())
    display_name = _clean(meta.get("display_name")) or _clean(meta.get("name")) or model_key
    model_config = {
        "key": model_key,
        "display_name": display_name,
        "model": "",
        "format": "openai",
        "is_vl": bool(meta.get("is_vl")),
        "is_reasoning": bool(meta.get("is_reasoning")),
        "api_key": "",
        "url": "",
        "source": "system",
        "max_input_tokens": int(meta.get("max_input_tokens") or 180000),
    }
    template["request_id"] = request_id
    template["chat_record_id"] = request_id
    template["request_set_id"] = str(uuid.uuid4())
    template["session_id"] = str(uuid.uuid4())
    template["stream"] = True
    template["agent_id"] = "agent_common"
    template["aliyun_user_type"] = "personal_professional_trial"
    template["model_config"] = model_config
    template["messages"] = final_messages
    template["tools"] = []
    context = template.setdefault("chat_context", {})
    if isinstance(context.get("text"), dict):
        context["text"]["text"] = prompt
    extra = context.setdefault("extra", {})
    if isinstance(extra.get("originalContent"), dict):
        extra["originalContent"]["text"] = prompt
    extra["modelConfig"] = model_config
    params = template.setdefault("parameters", {})
    params.pop("max_tokens", None)
    business = template.setdefault("business", {})
    business["id"] = str(uuid.uuid4())
    business["begin_at"] = int(time.time() * 1000)
    business["name"] = prompt[:30] if prompt else "chat"
    business.setdefault("product", "cli")
    business.setdefault("type", "agent")
    business.setdefault("stage", "start")
    return template


def _qoder_chat_stream(
    app: str,
    credential: dict[str, Any],
    profile: dict[str, Any],
    settings: dict[str, Any],
    model: str,
    messages: list[dict[str, Any]], max_tokens: int | None = None,
) -> Iterator[dict[str, Any]]:
    global_region = _qoder_is_global(credential, profile)
    cosy = _qoder_cosy(app, credential, profile)
    account_id = profile.get('_account_id')
    with _models_lock:
        cached = _models_cache.get(account_id)
    if cached and time.time() - cached[0] >= MODELS_TTL:
        cached = None
    # A known model does not require an extra catalog request for each probe.
    meta = next((m for m in cached[1] if m.get('id') == model), {}) if cached else {}
    meta = {**meta, 'max_input_tokens': meta.get('context_length') or 180000}
    body_obj = _qoder_build_chat_body(model, meta, messages)
    if max_tokens:
        body_obj["parameters"]["max_tokens"] = max_tokens
    raw_json = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":"))
    encoded = _qoder_encode(raw_json.encode("utf-8"))
    raw_path = "/algo/api/v2/service/pro/sse/agent_chat_generation"
    headers = cosy.headers(encoded, raw_path, model, sse=True)
    proxy = _proxy_for(app, profile)
    usage: dict[str, Any] = {}
    sent_reasoning = ""
    last_error = ""
    # Only fail over on pre-connect errors. Never replay an accepted generation.
    for host in _qoder_gateway_hosts(global_region)[:2]:
        url = host + "/algo/api/v2/service/pro/sse/agent_chat_generation?Encode=1"
        try:
            with _client(180, proxy) as client:
                yield {"type": "request"}
                with _http_stream(client, "POST", url, headers=headers, content=encoded) as resp:
                    retry_after = resp.headers.get('Retry-After')
                    if not resp.is_success:
                        _qoder_check(resp.read().decode('utf-8', 'replace'), resp.status_code, retry_after)
                        raise ChatError(f'Qoder 返回 HTTP {resp.status_code}', details={'terminal': True})
                    yield {"type": "connected"}
                    error_event = False
                    for line in resp.iter_lines():
                        if not line:
                            continue
                        text = line.strip()
                        if text.startswith("event:"):
                            error_event = text[6:].strip().startswith('error')
                            continue
                        if not text or text.startswith(":"):
                            continue
                        if text.startswith("data:"):
                            text = text[5:].strip()
                            while text.startswith("data:"):
                                text = text[5:].strip()
                        if not text:
                            continue
                        try:
                            outer = json.loads(text)
                        except ValueError:
                            continue
                        if not isinstance(outer, dict):
                            continue
                        inner_raw = outer.get('body', outer)
                        if inner_raw is None:
                            _qoder_check(outer, 200, retry_after)
                            continue
                        if inner_raw == "[DONE]":
                            break
                        try:
                            inner = json.loads(inner_raw) if isinstance(inner_raw, str) else inner_raw
                        except ValueError:
                            _qoder_check(outer, 200, retry_after)
                            continue
                        if not isinstance(inner, dict):
                            continue
                        if error_event or outer.get('statusCodeValue') not in (None, 200, '200') or not inner.get('choices') or inner.get('error'):
                            _qoder_check({**outer, 'body': inner}, 200, retry_after)
                            if error_event or outer.get('statusCodeValue') not in (None, 200, '200'):
                                raise ChatError('Qoder 上游返回错误事件', details={'terminal': True})
                        if isinstance(inner.get("usage"), dict):
                            usage_meter.merge(usage, inner["usage"])
                        for choice in inner.get("choices") or []:
                            if not isinstance(choice, dict):
                                continue
                            delta = choice.get("delta") or {}
                            if not isinstance(delta, dict):
                                continue
                            frag = delta.get("reasoning_content")
                            if isinstance(frag, str) and frag:
                                if frag.startswith(sent_reasoning) and len(frag) >= len(sent_reasoning):
                                    piece = frag[len(sent_reasoning):]
                                    sent_reasoning = frag
                                elif sent_reasoning.startswith(frag):
                                    piece = ""
                                else:
                                    piece = frag
                                    sent_reasoning += frag
                                if piece:
                                    yield {"type": "reasoning", "text": piece}
                            content = delta.get("content")
                            if isinstance(content, str) and content:
                                yield {"type": "delta", "text": content}
                    if error_event:
                        raise ChatError('Qoder 上游返回错误事件', details={'terminal': True})
            break
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last_error = f"{type(exc).__name__}"
            continue
        except httpx.HTTPError as exc:
            raise ChatError(f'Qoder 对话中断（{type(exc).__name__}）', result='NETWORK', details={'terminal': True}) from None
    else:
        raise ChatError(f'Qoder 连接失败（{last_error}）', result='NETWORK', details={'terminal': True})
    extracted = usage_meter.extract(usage)
    total = int(usage.get("total_tokens") or (extracted["prompt_tokens"] + extracted["completion_tokens"]))
    credits = usage.get('credits', usage.get('credit', usage.get('original_credits')))
    yield {
        "type": "usage",
        "tokens": total,
        **extracted,
        "credits": credits,
    }


# ---------------------------------------------------------------------------
# Trae
# ---------------------------------------------------------------------------


def _trae_is_global(credential: dict[str, Any], profile: dict[str, Any]) -> bool:
    if profile.get("region") == "global":
        return True
    return "trae.ai" in str(credential.get("endpoint") or "")


def _trae_uid(credential: dict[str, Any], profile: dict[str, Any]) -> str:
    uid = _clean(profile.get("uid")) or _clean(credential.get("uid"))
    if uid:
        return uid
    payload = providers._decode_jwt_payload(str(credential.get("token") or "")) or {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    return _clean(payload.get("sub")) or _clean(data.get("user_id")) or "anonymous"


def _trae_derive_id(uid: str, salt: str) -> str:
    return hashlib.md5(f"{salt}:{uid or 'anonymous'}".encode("utf-8")).hexdigest()


def _trae_device_id(uid: str) -> str:
    raw = str(uid or "").strip()
    if raw.isdigit():
        return raw
    digest = int(hashlib.sha256(f"trae-device:{raw or 'anonymous'}".encode()).hexdigest()[:16], 16)
    return str(10**18 + digest % (9 * 10**18))


def _trae_headers(
    app: str, credential: dict[str, Any], profile: dict[str, Any], *, chat: bool = False
) -> dict[str, str]:
    token = str(credential.get("token") or "")
    uid = _trae_uid(credential, profile)
    global_region = _trae_is_global(credential, profile)
    machine_id = hashlib.sha256(f"trae-machine:{uid}".encode()).hexdigest()
    device_id = _trae_device_id(uid)
    headers = {
        "X-App-Id": "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8",
        "x-plugin-channel": "icube-ai",
        "x-ide-token": token,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Device-Cpu": "Intel",
        "X-Device-Id": device_id,
        "X-Machine-Id": machine_id,
        "X-Device-Brand": quote("ASUS TUF Gaming A15", safe=""),
        "X-Device-Type": "windows",
        "X-Os-Version": quote("Windows 10 Pro", safe=""),
        "X-Request-Id": str(uuid.uuid4()),
    }
    if global_region:
        headers.update(
            {
                "Authorization": "Bearer " + token,
                "x-ide-version-code": "20260924",
                "x-ide-version": "3.6.2",
                "x-app-version": "3.6.2",
                "x-app-version-code": "20260924",
                "User-Agent": "TraeClient/TTNet",
                "store-country-code": "us",
            }
        )
    else:
        headers.update(
            {
                "x-ide-version-code": "20260212",
                "Authorization": "Cloud-IDE-JWT " + token,
                "User-Agent": "Trae CN/3.4.3",
            }
        )
    credential_device = _clean(credential.get("device_id"))
    if credential_device:
        headers["X-Device-Id"] = credential_device
    credential_machine = _clean(credential.get("machine_id"))
    if credential_machine:
        headers["X-Machine-Id"] = credential_machine
    if chat:
        headers["Accept"] = "text/event-stream"
        headers["Cache-Control"] = "no-cache"
    headers.update(credential.get("headers") or {})
    return headers


def _trae_hosts(global_region: bool) -> list[str]:
    if global_region:
        return [
            "https://core-normal.traeapi.us",
            "https://core-normal.trae.ai",
            "https://coresg-normal.trae.ai",
        ]
    return ["https://trae-api-cn.mchost.guru"]


def _trae_catalog_models(global_region: bool) -> list[dict[str, Any]]:
    path = TRAE_CATALOG_INTL if global_region else TRAE_CATALOG_CN
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    models = []
    for item in data.get("models") or []:
        if not isinstance(item, dict):
            continue
        name = _clean(item.get("name"))
        if not name or item.get("status") is False:
            continue
        models.append(
            {
                "id": name,
                "name": _clean(item.get("display_name")) or name,
                "multiplier": _multiplier(item),
                **_catalog_limits(item),
                "context_length": (
                    item.get("context_window_size", {}).get("max")
                    if isinstance(item.get("context_window_size"), dict)
                    else None
                ),
            }
        )
    return models


def _trae_models(
    app: str, credential: dict[str, Any], profile: dict[str, Any], settings: dict[str, Any]
) -> list[dict[str, Any]]:
    global_region = _trae_is_global(credential, profile)
    proxy = _proxy_for(app, profile)
    if not global_region:
        headers = _trae_headers(app, credential, profile)
        for host in _trae_hosts(False):
            try:
                with _client(30, proxy) as client:
                    resp = client.post(
                        host + "/api/ide/v1/model_list", headers=headers, json={"type": "chat"}
                    )
            except httpx.HTTPError:
                continue
            if resp.status_code >= 400:
                continue
            try:
                payload = resp.json()
            except ValueError:
                continue
            rows = []
            if isinstance(payload, dict):
                rows = payload.get("model_configs") or payload.get("models") or []
            elif isinstance(payload, list):
                rows = payload
            models = []
            for item in rows:
                if not isinstance(item, dict):
                    continue
                name = _clean(item.get("name") or item.get("model_name") or item.get("config_name"))
                if not name:
                    continue
                models.append(
                    {
                        "id": name,
                        "name": _clean(item.get("display_name")) or _clean(item.get("label")) or name,
                        "multiplier": _multiplier(item),
                        **_catalog_limits(item),
                        "context_length": item.get("context_window")
                        or item.get("context_window_size", {}).get("default")
                        if isinstance(item.get("context_window_size"), dict)
                        else item.get("context_window"),
                    }
                )
            if models:
                return models
    models = _trae_catalog_models(global_region)
    if not models:
        raise ChatError("无法获取 Trae 模型清单")
    return models


def _trae_chat_stream(
    app: str,
    credential: dict[str, Any],
    profile: dict[str, Any],
    settings: dict[str, Any],
    model: str,
    messages: list[dict[str, Any]], max_tokens: int | None = None,
) -> Iterator[dict[str, Any]]:
    global_region = _trae_is_global(credential, profile)
    normalized = []
    for message in messages:
        role = str(message.get("role") or "user")
        if role == "developer":
            role = "system"
        if role not in ("system", "user", "assistant"):
            role = "user"
        content = message.get("content")
        if isinstance(content, list):
            parts = [
                {"type": "text", "text": str(part.get("text") or "")}
                for part in content
                if isinstance(part, dict)
            ]
        else:
            parts = [{"type": "text", "text": str(content or "")}]
        normalized.append({"role": role, "content": parts or [{"type": "text", "text": ""}]})
    payload = {
        "model_name": model,
        "messages": normalized,
        "stream": True,
        **({"max_tokens": max_tokens} if max_tokens else {}),
    }
    headers = _trae_headers(app, credential, profile, chat=True)
    proxy = _proxy_for(app, profile)
    state_trae_usage = {}
    last_error = ""
    for host in _trae_hosts(global_region):
        url = host + "/api/ide/v1/llm_raw_chat"
        try:
            with _client(180, proxy) as client:
                yield {"type": "request"}
                with _http_stream(client, "POST", url, headers=headers, json=payload) as resp:
                    if resp.status_code >= 400:
                        raw = resp.read().decode("utf-8", "replace")
                        if resp.status_code == 401:
                            raise ChatError("Trae 登录态已失效（HTTP 401），请重新登录")
                        raise ChatError(f"Trae 上游返回 HTTP {resp.status_code}：{raw[:240]}")
                    if resp.is_success:
                        yield {"type": "connected"}
                    event = None
                    data_lines: list[str] = []
                    for raw_line in resp.iter_lines():
                        if raw_line is None:
                            continue
                        line = raw_line.strip()
                        if not line:
                            if data_lines:
                                yield from _trae_dispatch(event, "\n".join(data_lines), state_trae_usage)
                                event = None
                                data_lines = []
                            continue
                        if line.startswith(":"):
                            continue
                        field, _, value = line.partition(":")
                        if value.startswith(" "):
                            value = value[1:]
                        if field == "event":
                            event = value.strip()
                        elif field == "data":
                            data_lines.append(value)
                    if data_lines:
                        yield from _trae_dispatch(event, "\n".join(data_lines), state_trae_usage)
            break
        except httpx.HTTPError as exc:
            if state_trae_usage:
                raise ChatError("Trae 上游流中断") from exc
            last_error = f"{type(exc).__name__}"
            continue
        except ChatError as exc:
            if state_trae_usage or "登录态" in exc.message:
                raise
            last_error = exc.message
            continue
    else:
        raise ChatError(f"Trae 对话请求失败：{last_error or '连接失败'}")
    yield {"type": "usage", **state_trae_usage.get("last_usage", {"tokens":0})}





def _trae_dispatch(event: str | None, raw: str, state_trae_usage) -> Iterator[dict[str, Any]]:
    text = raw.strip()
    if text == "[DONE]":
        return
    try:
        payload = json.loads(text)
    except ValueError:
        payload = raw
    if event == "error":
        raise ChatError(f"Trae 上游错误：{str(payload)[:240]}")
    if event == "output" and isinstance(payload, dict):
        state_trae_usage["started"] = True
        response = payload.get("response")
        if isinstance(response, str) and response:
            yield {"type": "delta", "text": response}
        reasoning = payload.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning:
            yield {"type": "reasoning", "text": reasoning}
    elif event == "token_usage" and isinstance(payload, dict):
        extracted = usage_meter.extract(payload)
        total = int(payload.get("total_tokens") or (extracted["prompt_tokens"] + extracted["completion_tokens"]))
        credit = payload.get("credit") or payload.get("credits") or payload.get("extra_credits")
        state_trae_usage["last_usage"] = dict(tokens=total, credits=credit, **extracted)


# ---------------------------------------------------------------------------
# New API / Sub2API（OpenAI 兼容）
# ---------------------------------------------------------------------------


def _relay_headers(credential: dict[str, Any]) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": _CHAT_WEB_UA,
    }
    headers.update(credential.get("headers") or {})
    return headers


def _redact_upstream(text: str, headers: dict[str, str]) -> str:
    from .gateway_errors import redact_text
    for header, value in headers.items():
        if header.lower() in ("authorization", "x-api-key", "cookie", "x-token") and value:
            secret = value.split(" ")[-1]
            if secret:
                text = text.replace(secret, "••••")
    text = re.sub(r"(?<![A-Za-z0-9])sk-[\w.-]{8,}", "••••", text)
    return redact_text(text)[:240]


def _relay_candidates(app: str, credential: dict[str, Any], account_id: int | None = None) -> list[dict[str, Any]]:
    if not credential.get("api_key") and account_id and db.relay_has_session(app, credential):
        try:
            credential.update(login.sync_relay_keys(account_id, initial=True))
        except login.LoginError as exc:
            raise ChatError(exc.message) from None
    candidates = relay_util.sorted_candidates(credential)
    if not candidates:
        raise ChatError(credential.get("key_sync_error") or "未绑定 Key，请在账户详情中同步或添加 API Key")
    return candidates


def _relay_request_base(credential: dict[str, Any], candidate: dict[str, Any]) -> tuple[str, dict[str, str]]:
    base = str(credential.get("base_url") or "").rstrip("/")
    if not base:
        raise ChatError("缺少站点地址")
    headers = _relay_headers(credential)
    headers["Authorization"] = "Bearer " + candidate["key"]
    return base, headers


def _relay_fingerprint(candidates: list[dict[str, Any]]) -> tuple[tuple[str, Any], ...]:
    return tuple((str(item.get("id")), item.get("multiplier")) for item in candidates)


def _cached_relay_routes(account_id: int, candidates: list[dict[str, Any]], *,
                         generation: int | None = None) -> dict[str, list[str]] | None:
    with _models_lock:
        if generation is not None and generation != _models_generation.get(account_id, 0):
            return None
        cached = _relay_routes_cache.get(account_id)
    if not cached or time.time() - cached[0] >= MODELS_TTL or cached[2] != _relay_fingerprint(candidates):
        return None
    return cached[1]


def _fetch_relay_key_models(base: str, headers: dict[str, str], proxy: str | None) -> list[dict[str, Any]]:
    try:
        with _client(30, proxy, relay=True) as client:
            resp = client.get(base + "/v1/models", headers=headers)
    except httpx.HTTPError as exc:
        raise ChatError(f"获取模型清单失败（{type(exc).__name__}）") from None
    if resp.status_code == 401:
        raise ChatError("API Key 被拒绝（HTTP 401），请重新登录或检查站点 API Key")
    if resp.status_code >= 400:
        raise ChatError(f"获取模型清单失败（HTTP {resp.status_code}）：{_redact_upstream(resp.text, headers)}")
    try:
        body = resp.json()
    except ValueError:
        raise ChatError("模型清单返回不是 JSON") from None
    models = _relay_model_rows(body)
    if not models:
        raise ChatError("模型清单为空")
    return models


def _relay_models_for_account(
    app: str,
    credential: dict[str, Any],
    profile: dict[str, Any],
    settings: dict[str, Any],
    account_id: int | None,
    *,
    generation: int | None = None,
) -> list[dict[str, Any]]:
    if generation is None and account_id is not None:
        with _models_lock:
            generation = _models_generation.get(account_id, 0)
    candidates = _relay_candidates(app, credential, account_id)
    base = str(credential.get("base_url") or "").rstrip("/")
    if not base:
        raise ChatError("缺少站点地址")
    proxy = _proxy_for(app, profile)
    per_key: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    last_error: ChatError | None = None
    for candidate in candidates:
        headers = _relay_headers(credential)
        headers["Authorization"] = "Bearer " + candidate["key"]
        try:
            rows = _fetch_relay_key_models(base, headers, proxy)
        except ChatError as exc:
            last_error = exc
            continue
        per_key.append((candidate, rows))
    if not per_key:
        raise last_error or ChatError("模型清单为空")
    models, routes, _ = relay_util.merge_model_catalog(per_key, candidates)
    if urlsplit(base).hostname == "api.tokenrouter.com":
        for model in models:
            model["_tokenrouter"] = True
    if account_id is not None:
        with _models_lock:
            if generation == _models_generation.get(account_id, 0):
                _models_cache[account_id] = (time.time(), models)
                capabilities = {
                    (str(candidate["id"]), row["id"].lower()): gateway_media.declarations(row)
                    for candidate, entries in per_key for row in entries if row.get("id")
                }
                _relay_routes_cache[account_id] = (time.time(), routes, _relay_fingerprint(candidates), capabilities)
    return models


def _relay_model_candidates(
    app: str,
    credential: dict[str, Any],
    profile: dict[str, Any],
    settings: dict[str, Any],
    model: str,
    account_id: int | None,
    *,
    generation: int | None = None,
) -> list[dict[str, Any]]:
    # Callers with an account capture this epoch before reading its secret.
    # An invalidated in-flight snapshot may finish, but must not populate
    # or consult a different generation's catalogue.
    if generation is None and account_id is not None:
        with _models_lock:
            generation = _models_generation.get(account_id, 0)
    candidates = _relay_candidates(app, credential, account_id)
    routes = _cached_relay_routes(account_id, candidates, generation=generation) if account_id is not None else None
    if account_id is not None and routes is None:
        # Share the account's existing model-fetch lock with prefetch and
        # panel calls. Recheck after acquiring it: a sibling may have filled
        # this exact catalogue while we waited. Never lock model generation.
        with _account_models_lock(account_id):
            routes = _cached_relay_routes(account_id, candidates, generation=generation)
            if routes is None:
                try:
                    _relay_models_for_account(app, credential, profile, settings, account_id, generation=generation)
                except ChatError:
                    routes = None
                else:
                    routes = _cached_relay_routes(account_id, candidates, generation=generation)
    key = (model or "").strip().lower()
    if routes and key in routes:
        allowed = set(routes[key])
        matched = [item for item in candidates if str(item.get("id")) in allowed]
        if matched:
            return matched
    return candidates


def relay_route_candidates(account_id: int, model: str) -> list[dict[str, Any]]:
    """Internal route list for gateway calls; never serialize the included key values."""
    with _account_models_lock(account_id):
        # Read only after acquiring the catalogue lock, and capture the
        # epoch before the database snapshot. Do not hold _models_lock
        # while loading settings or performing remote discovery.
        with _models_lock:
            generation = _models_generation.get(account_id, 0)
        secret = db.get_account_secret(account_id)
        if not secret or secret["app"] not in db.RELAY_APPS:
            return []
        app = secret["app"]
        credential = secret["credential"]
        profile = secret.get("profile") or {}
        settings = db.load_settings()
        try:
            candidates = _relay_model_candidates(app, credential, profile, settings, model, account_id, generation=generation)
        except ChatError:
            return []
        base = str(credential.get("base_url") or "").rstrip("/")
        if not base:
            return []
        common_headers = _relay_headers(credential)
        with _models_lock:
            entry = _relay_routes_cache.get(account_id)
            caps = (entry[3] if entry and len(entry) > 3 and time.time()-entry[0] < MODELS_TTL
                    and generation == _models_generation.get(account_id, 0) else {})
        return [
            {
                "id": candidate["id"],
                "key": candidate["key"],
                "multiplier": candidate.get("multiplier"),
                "group": candidate.get("group") or "",
                "base_url": base,
                "headers": common_headers,
                **caps.get((str(candidate["id"]), model.lower()), {}),
            }
            for candidate in candidates
        ]


def compact_endpoint(app: str, protocol: str | None = None) -> str:
    native = protocol == "native" if protocol else app == "sub2api"
    return "/v1/responses" if native else "/v1/responses/compact"


def _compact_events(resp: httpx.Response) -> Iterator[dict[str, Any]]:
    if "text/event-stream" not in resp.headers.get("content-type", ""):
        resp.read()
        yield resp.json()
        return
    for line in resp.iter_lines():
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if raw == "[DONE]":
            return
        if raw:
            yield json.loads(raw)


def compact_probe(account_id: int, model: str, prompt: str, protocol: str | None = None) -> Iterator[dict[str, Any]]:
    """Verify an actual compaction output across selected keys, never exposing encrypted content."""
    with _models_lock:
        generation = _models_generation.get(account_id, 0)
    account = db.get_account_secret(account_id)
    if not account or account["app"] not in db.RELAY_APPS:
        raise ChatError("该应用未提供 Responses 压缩接口")
    app = account["app"]
    credential = account["credential"]
    profile = account.get("profile") or {}
    settings = db.load_settings()
    path = compact_endpoint(app, protocol)
    native = path == "/v1/responses"
    payload: dict[str, Any] = {"model": model, "input": [{"type": "message", "role": "user", "content": prompt}]}
    if native:
        payload.update(stream=True, store=False, instructions="You are a helpful coding assistant.")
        payload["input"].append({"type": "compaction_trigger"})
    candidates = _relay_model_candidates(app, credential, profile, settings, model, account_id, generation=generation)
    proxy = _proxy_for(app, profile)
    last_error: ChatError | None = None
    for candidate in candidates:
        base, headers = _relay_request_base(credential, candidate)
        if native:
            headers.update({"Accept": "text/event-stream", "x-codex-beta-features": "remote_compaction_v2"})
        found = False
        usage: dict[str, Any] = {}
        try:
            yield {"type": "request"}
            with _client(90, proxy, relay=True) as client:
                with _http_stream(client, "POST", base + path, headers=headers, json=payload) as resp:
                    if resp.status_code in (404, 405, 501):
                        raise ChatError(f"当前站点或分组未提供 {path}（HTTP {resp.status_code}）")
                    if not resp.is_success:
                        raw = _redact_upstream(resp.read().decode("utf-8", "replace"), headers)
                        raise ChatError(f"Compact 请求被拒绝（HTTP {resp.status_code}）：{raw}")
                    yield {"type": "connected"}
                    yield {"type": "progress", "message": "正在校验压缩结果…"}
                    for event in _compact_events(resp):
                        if not isinstance(event, dict):
                            continue
                        data = event.get("response") if isinstance(event.get("response"), dict) else event
                        error = event.get("error") or data.get("error")
                        if error or event.get("type") in ("error", "response.failed", "response.incomplete") or data.get("status") in ("failed", "incomplete"):
                            msg = error.get("message") if isinstance(error, dict) else error or event.get("message")
                            raise ChatError(_redact_upstream(str(msg or "上游未完成压缩"), headers))
                        if not native and data.get("object") != "response.compaction":
                            raise ChatError("接口返回了普通响应，未收到 response.compaction")
                        if isinstance(data.get("usage"), dict):
                            usage_meter.merge(usage, data["usage"])
                        items = list(data["output"]) if isinstance(data.get("output"), list) else []
                        if event.get("type") in ("response.output_item.done", "response.output_item.added"):
                            items.append(event.get("item"))
                        found |= any(isinstance(item, dict) and item.get("type") == "compaction"
                                     and isinstance(item.get("encrypted_content"), str) and item["encrypted_content"].strip()
                                     for item in items)
            if not found:
                raise ChatError("未收到有效的 compaction 压缩项，请检查模型分组或切换压缩协议")
            yield {"type": "delta", "text": "已收到并验证加密压缩项（compaction）。"}
            yield {"type": "usage", "tokens": usage.get("total_tokens") or 0}
            return
        except httpx.HTTPError as exc:
            last_error = ChatError(f"Compact 请求失败（{type(exc).__name__}）")
        except ValueError:
            last_error = ChatError("无法解析 Compact 响应，请检查协议与站点地址")
        except ChatError as exc:
            last_error = exc
    if last_error:
        raise last_error
    raise ChatError("没有可用的调度渠道")


def _relay_chat_stream(
    app: str,
    credential: dict[str, Any],
    profile: dict[str, Any],
    settings: dict[str, Any],
    model: str,
    messages: list[dict[str, Any]],
    options: dict[str, Any] | None = None,
    *,
    generation: int | None = None,
) -> Iterator[dict[str, Any]]:
    account_id = profile.get("_account_id")
    candidates = _relay_model_candidates(app, credential, profile, settings, model, account_id, generation=generation)
    payload = {
        "model": model,
        "messages": messages,
        "stream": True,
        **(options or {}),
    }
    proxy = _proxy_for(app, profile)
    last_error: ChatError | None = None
    for candidate in candidates:
        base, headers = _relay_request_base(credential, candidate)
        headers["Accept"] = "text/event-stream"
        emitted = False
        try:
            for event in _stream_openai_sse(
                base + "/v1/chat/completions", headers, payload, proxy, on_reasoning=True, relay=True
            ):
                if event.get("type") in ("delta", "reasoning", "tool_calls"):
                    emitted = True
                yield event
            return
        except ChatError as exc:
            last_error = exc
            if emitted or exc.details.get("terminal"):
                raise
    if last_error:
        raise last_error
    raise ChatError("没有可用的调度渠道")


# ---------------------------------------------------------------------------
# Public APIs
# ---------------------------------------------------------------------------


def _zcode_credential_patcher(account_id: int, secret: dict[str, Any]):
    def _patch(update: dict[str, Any]) -> None:
        if not isinstance(update, dict) or not update:
            return
        update = dict(update)
        prof_update = update.pop("_profile", None)
        fresh = db.get_account_secret(account_id)
        base = (fresh or secret).get("credential") if (fresh or secret) else secret.get("credential")
        base_prof = (fresh or secret).get("profile") if (fresh or secret) else secret.get("profile")
        next_cred = {**(base or {}), **update}
        next_prof = {**(base_prof or {}), **prof_update} if isinstance(prof_update, dict) else (base_prof or {})
        db.update_account(account_id, credential=next_cred, profile=next_prof)
        secret["credential"] = next_cred
        secret["profile"] = next_prof
    return _patch


def _zcode_chat_stream(
    app: str, credential: dict[str, Any], profile: dict[str, Any], settings: dict[str, Any],
    model: str, messages: list[dict[str, Any]],
    *, max_tokens: int | None = None,
) -> Iterator[dict[str, Any]]:
    from . import zcode_relay
    proxy = _proxy_for(app, profile)
    account_id = int(profile.get("_account_id") or 0)
    try:
        yield from zcode_relay.chat_stream(
            account_id, credential, profile, model, messages, proxy, max_tokens=max_tokens,
            on_credential=_zcode_credential_patcher(account_id, {"credential": credential, "profile": profile}) if account_id else None,
        )
    except zcode_relay.ZcodeError as exc:
        if exc.code == "relogin":
            raise ChatError(str(exc)) from None
        raise ChatError(str(exc)) from None


def _zcode_models(
    app: str, credential: dict[str, Any], profile: dict[str, Any], settings: dict[str, Any]
) -> list[dict[str, Any]]:
    from . import zcode_relay
    proxy = _proxy_for(app, profile)
    account_id = int(profile.get("_account_id") or 0)
    try:
        return zcode_relay.list_models(
            account_id, credential, profile, proxy,
            on_credential=_zcode_credential_patcher(account_id, {"credential": credential, "profile": profile}) if account_id else None,
        )
    except zcode_relay.ZcodeError as exc:
        raise ChatError(str(exc)) from None


def _extra_patcher(account_id: int, secret: dict[str, Any]):
    base_patch = _zcode_credential_patcher(account_id, secret)

    def _patch(cred_patch: dict[str, Any], prof_patch: dict[str, Any] | None = None) -> None:
        merged = dict(cred_patch or {})
        if isinstance(prof_patch, dict) and prof_patch:
            merged["_profile"] = prof_patch
        if merged:
            base_patch(merged)

    return _patch


def _extra_models(
    app: str, credential: dict[str, Any], profile: dict[str, Any]
) -> list[dict[str, Any]]:
    from . import extra_chat

    proxy = _proxy_for(app, profile)
    account_id = int(profile.get("_account_id") or 0)
    patcher = _extra_patcher(account_id, {"credential": credential, "profile": profile}) if account_id else None
    try:
        if app == "minimax_code":
            return extra_chat.minimax_models(credential, proxy, patcher)
        if app == "codearts":
            return extra_chat.codearts_models(credential, proxy)
        if app == "dumate":
            return extra_chat.dumate_models(credential, proxy)
        if app in ("monkeycode", "monkeycode_global"):
            return extra_chat.monkeycode_models(app, credential, proxy)
        if app == "modelscope":
            return extra_chat.modelscope_models(credential, proxy)
    except extra_chat.ExtraChatError as exc:
        raise ChatError(exc.message) from None
    raise ChatError("该应用暂不支持模型对话")


def _extra_chat_stream(
    app: str,
    credential: dict[str, Any],
    profile: dict[str, Any],
    model: str,
    messages: list[dict[str, Any]],
    *, max_tokens: int | None = None,
) -> Iterator[dict[str, Any]]:
    from . import extra_chat

    proxy = _proxy_for(app, profile)
    account_id = int(profile.get("_account_id") or 0)
    patcher = _extra_patcher(account_id, {"credential": credential, "profile": profile}) if account_id else None
    try:
        if app == "minimax_code":
            yield from extra_chat.minimax_chat_stream(credential, proxy, model, messages, patcher, max_tokens=max_tokens)
            return
        if app == "codearts":
            yield from extra_chat.codearts_chat_stream(credential, proxy, model, messages, max_tokens=max_tokens)
            return
        if app == "dumate":
            yield from extra_chat.dumate_chat_stream(credential, proxy, model, messages, max_tokens=max_tokens)
            return
        if app in ("monkeycode", "monkeycode_global"):
            yield from extra_chat.monkeycode_chat_stream(app, credential, proxy, model, messages, patcher, max_tokens=max_tokens)
            return
        if app == "modelscope":
            yield from extra_chat.modelscope_chat_stream(credential, proxy, model, messages, max_tokens=max_tokens)
            return
    except extra_chat.ExtraChatError as exc:
        raise ChatError(exc.message) from None
    raise ChatError("该应用暂不支持模型对话")


_EXTRA_CHAT_APPS = frozenset({
    "minimax_code",
    "codearts",
    "dumate",
    "monkeycode",
    "monkeycode_global",
    "modelscope",
})


def cached_official_catalog(account_id: int, *, include_hidden=False) -> tuple[str, list[dict[str, Any]]] | None:
    """Return one verified snapshot, including a successful but empty list."""
    with _models_lock:
        cached = _official_models_cache.get(account_id)
    if cached is None or not 0 <= time.time() - cached[0] < MODELS_TTL:
        return None
    # SQLite access must stay outside the in-process cache lock. Other workers do
    # not see invalidate_models(), but they do see the committed key revision.
    if db.official_credential_revision(account_id) != cached[2]:
        return None
    return cached[2], [row for row in cached[1] if include_hidden or not row.get("upstream_hidden")]


def official_gateway_catalog(account_id):
    snapshot = cached_official_catalog(account_id, include_hidden=True)
    if snapshot is None:
        return None
    revision, rows = snapshot
    if any(row.get("_subscription_images") for row in rows):
        rows = [r for r in rows if r["id"] not in openai_provider.IMAGE_TEST_MODELS]
        rows.extend({"id": mid, "name": label, "kind": "image", "_official_openai": True}
                    for mid, label in openai_provider.IMAGE_TEST_MODELS.items())
    return revision, rows


_OFFICIAL_REAUTH_COOLDOWN = 300.0


def _reauth_delay(profile):
    count = profile.get("official_reauth_failures", 1)
    return min(3600, _OFFICIAL_REAUTH_COOLDOWN * 2 ** max(0, min(5, int(count)) - 1))


_OFFICIAL_REVOKED_CODES = frozenset({
    "token_revoked", "refresh_token_invalidated", "refresh_token_reused", "refresh_token_expired",
})


def _safe_upstream_code(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if re.fullmatch(r"[a-z][a-z0-9_.-]{0,62}", text) else ""


def adopt_official_secret(secret: dict[str, Any], fresh: dict[str, Any]) -> None:
    """Update an in-flight account secret after token rotation or browser relogin."""
    if not isinstance(secret, dict) or not isinstance(fresh, dict):
        return
    for key in ("credential", "profile", "_official_revision", "_official_credential_id"):
        if key in fresh:
            secret[key] = fresh[key]


def _browser_reauth_official(account_id: int, *, proxy: str | None, reason: str) -> dict[str, Any]:
    from . import openai_browser

    import logging
    logger = logging.getLogger("signin_panel.reauth")
    safe_reason = _safe_upstream_code(reason) or "token_revoked"
    secret = db.get_account_secret(account_id)
    if not secret or secret["app"] != db.OPENAI_APP:
        raise ChatError("账户不存在", details={"status_code": 404, "code": "account_not_found"})
    credential = secret.get("credential") or {}
    if credential.get("auth_mode") != "chatgpt_oauth":
        raise ChatError("仅 ChatGPT 订阅账户支持自动重新登录",
                        details={"status_code": 400, "code": "browser_login_unavailable"})
    profile = secret.get("profile") or {}
    failed_at = profile.get("official_reauth_failed_at")
    if profile.get("official_reauth_required") and isinstance(failed_at, (int, float)) and not isinstance(failed_at, bool):
        if 0 <= time.time() - failed_at < _reauth_delay(profile):
            raise ChatError(
                "ChatGPT 订阅授权已失效，需要重新登录；自动重登冷却中，请稍后重试或补充登录凭据",
                details={"status_code": 401, "code": "subscription_reauth_required",
                         "upstream_code": safe_reason},
            )
    if db.proxy_required(db.OPENAI_APP, profile):
        proxy = _official_proxy(secret)
    # Mark before launching the browser so a crash cannot repeatedly consume refresh tokens.
    db.set_official_reauth_state(account_id, True, reason=safe_reason)
    if not (str(credential.get("login_email") or credential.get("email") or "").strip()
            and credential.get("login_password") and credential.get("totp_secret")):
        raise ChatError(
            f"ChatGPT 订阅授权已失效，且账户未配置完整的自动登录凭据，请补充登录邮箱、密码与 TOTP 或重新授权（{safe_reason}）",
            details={"status_code": 401, "code": "subscription_reauth_required",
                     "upstream_code": safe_reason, "browser_code": "browser_login_unavailable"},
        )
    if not openai_browser.browser_available():
        raise ChatError(
            f"ChatGPT 订阅授权已失效，需要重新登录；当前环境未启用持久登录浏览器（{safe_reason}）",
            details={"status_code": 401, "code": "subscription_reauth_required",
                     "upstream_code": safe_reason, "browser_code": "browser_unavailable"},
        )
    try:
        logger.info("reauth start account=%s", account_id)
        fresh = openai_browser.reauthenticate_account(account_id, proxy=proxy)
    except openai_browser.BrowserAuthError as exc:
        logger.warning("reauth account=%s result=%s", account_id, _safe_upstream_code(exc.code))
        if exc.code == "credential_refresh_pending":
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                time.sleep(0.5)
                current = db.get_account_secret(account_id)
                if not current:
                    break
                current_profile = current.get("profile") or {}
                if not current_profile.get("official_reauth_required"):
                    return current
                failed = current_profile.get("official_reauth_failed_at")
                if isinstance(failed, (int, float)) and not isinstance(failed, bool):
                    if 0 <= time.time() - failed < _reauth_delay(current_profile):
                        break
        retryable_setup = exc.code in (
            "browser_login_unavailable", "browser_unavailable", "proxy_unavailable",
            "credential_refresh_pending", "browser_auth_busy", "browser_busy",
        )
        if not retryable_setup:
            db.set_official_reauth_state(account_id, True, reason=safe_reason, failed_at=time.time())
        message = "ChatGPT 订阅授权已失效，自动重新登录失败"
        if exc.code == "browser_login_unavailable":
            message = "ChatGPT 订阅授权已失效，且账户未配置完整的自动登录凭据，请补充登录邮箱、密码与 TOTP 或重新授权"
        elif exc.code == "browser_unavailable":
            message = "ChatGPT 订阅授权已失效，需要重新登录；服务器未安装 Chrome/Xvfb"
        elif exc.code in ("browser_auth_busy", "browser_busy", "credential_refresh_pending"):
            message = "ChatGPT 订阅授权正在由其他任务重新登录，请稍后重试"
        raise ChatError(
            f"{message}（{safe_reason}）" if safe_reason else message,
            details={"status_code": 401, "code": "subscription_reauth_required",
                     "upstream_code": safe_reason, "browser_code": exc.code},
        ) from None
    except Exception:
        db.set_official_reauth_state(account_id, True, reason=safe_reason, failed_at=time.time())
        raise ChatError(
            "ChatGPT 订阅授权已失效，自动重新登录异常，请稍后重试或重新授权",
            details={"status_code": 401, "code": "subscription_reauth_required",
                     "upstream_code": safe_reason, "browser_code": "browser_auth_failed"},
        ) from None
    logger.info("reauth success account=%s", account_id)
    db.set_official_reauth_state(account_id, False)
    fresh = db.get_account_secret(account_id) or fresh
    return fresh


def recover_official_credential(account_id: int, upstream_code: str = "", *, proxy: str | None = None) -> dict[str, Any]:
    """Handle one upstream 401 safely: refresh only on token_expired, relogin on revoked."""
    from . import openai_subscription

    secret = db.get_account_secret(account_id)
    if not secret:
        raise ChatError("账户不存在", details={"status_code": 404, "code": "account_not_found"})
    credential = secret.get("credential") or {}
    if secret["app"] != db.OPENAI_APP or credential.get("auth_mode") != "chatgpt_oauth":
        return secret
    code = _safe_upstream_code(upstream_code)
    profile = secret.get("profile") or {}
    if code in _OFFICIAL_REVOKED_CODES or profile.get("official_reauth_required"):
        # Never call refresh_token for a revoked family: rotating an invalidated RT
        # cannot succeed and risks tripping reuse detection on sibling tokens.
        return _browser_reauth_official(account_id, proxy=proxy, reason=code or str(
            profile.get("official_reauth_reason") or "token_revoked"
        ))
    resolved_proxy = proxy
    if resolved_proxy is None:
        resolved_proxy = _official_proxy(secret)
    try:
        fresh = openai_subscription.ensure_fresh_credential(
            account_id, force=True, proxy=resolved_proxy, reason="unauthorized_recovery"
        )
    except openai_subscription.SubscriptionError as exc:
        if exc.code == "subscription_reauth_required":
            return _browser_reauth_official(account_id, proxy=resolved_proxy,
                                            reason=exc.upstream_code or code or "refresh_invalidated")
        raise ChatError(
            exc.message,
            details={"status_code": exc.status_code, "code": exc.code, "upstream_code": exc.upstream_code},
        ) from None
    return fresh or secret


def ensure_official_credential(account_id: int, *, force: bool = False) -> dict[str, Any] | None:
    secret = db.get_account_secret(account_id)
    if secret is None:
        raise ChatError("账户不存在")
    credential = secret.get("credential") or {}
    if secret["app"] != db.OPENAI_APP or credential.get("auth_mode") != "chatgpt_oauth":
        return secret
    from . import openai_subscription
    profile = secret.get("profile") or {}
    reauth_reason = _safe_upstream_code(profile.get("official_reauth_reason")) or "token_revoked"
    if profile.get("official_reauth_required"):
        failed_at = profile.get("official_reauth_failed_at")
        proxy = _official_proxy(secret)
        if isinstance(failed_at, (int, float)) and not isinstance(failed_at, bool):
            if 0 <= time.time() - failed_at < _reauth_delay(profile):
                raise ChatError(
                    "ChatGPT 订阅授权已失效，需要重新登录；自动重登冷却中，请稍后重试或补充登录凭据",
                    details={"status_code": 401, "code": "subscription_reauth_required",
                             "upstream_code": reauth_reason},
                )
        return _browser_reauth_official(account_id, proxy=proxy, reason=reauth_reason)
    try:
        fresh = openai_subscription.ensure_fresh_credential(
            account_id, force=force, proxy=_proxy_for(db.OPENAI_APP, secret.get("profile"))
        )
    except openai_subscription.SubscriptionError as exc:
        if exc.code == "subscription_reauth_required":
            proxy = _official_proxy(secret)
            return _browser_reauth_official(account_id, proxy=proxy,
                                            reason=exc.upstream_code or "refresh_invalidated")
        raise ChatError(
            exc.message,
            details={"status_code": exc.status_code, "code": exc.code, "upstream_code": exc.upstream_code},
        ) from None
    return fresh or secret


def _official_proxy(secret: dict[str, Any]) -> str | None:
    profile = secret.get("profile") or {}
    if not db.proxy_required(db.OPENAI_APP, profile):
        return None
    proxies = db.resolve_proxies(db.load_settings(), db.OPENAI_APP, profile)
    if not proxies:
        raise ChatError("代理节点不可用，请重新选择", details={"status_code":503,"code":"proxy_unavailable"})
    return proxies[0]


def _fetch_official_models(account_id: int, secret: dict[str, Any], generation: int,
                           starting_cache: tuple[float, list[dict[str, Any]], str] | None) -> list[dict[str, Any]]:
    revision = secret.get("_official_revision")
    if not revision:
        raise ChatError("OpenAI 官方凭据不可用", details={"status_code": 503, "code": "credential_unavailable"})
    proxy = _official_proxy(secret)
    try:
        rows = []
        for attempt in range(2):
            try:
                rows = (openai_provider.list_models(secret["credential"], proxy=proxy) if proxy
                        else openai_provider.list_models(secret["credential"]))
                break
            except openai_provider.OpenAIError as exc:
                if attempt == 0 and exc.status_code == 401:
                    fresh = recover_official_credential(account_id, exc.upstream_code, proxy=proxy)
                    adopt_official_secret(secret, fresh)
                    proxy = _official_proxy(secret)
                    continue
                raise
        models = [dict(row, _official_openai=True) for row in rows]
        if proxy and secret["credential"].get("auth_mode") == "chatgpt_oauth":
            models = [dict(row, _subscription_images=True) for row in models]
    except ChatError as exc:
        with _models_lock:
            if generation == _models_generation.get(account_id, 0):
                latest = _official_models_cache.get(account_id)
                if latest is starting_cache and latest and latest[2] == revision:
                    _official_models_cache.pop(account_id, None)
        raise
    except openai_provider.OpenAIError as exc:
        with _models_lock:
            if generation == _models_generation.get(account_id, 0):
                latest = _official_models_cache.get(account_id)
                if latest is starting_cache and latest and latest[2] == revision:
                    _official_models_cache.pop(account_id, None)
        raise ChatError(str(exc), details={"status_code": exc.status_code, "code": exc.code,
                                           "upstream_code": exc.upstream_code}) from None
    current = db.official_credential_revision(account_id)
    with _models_lock:
        latest = _official_models_cache.get(account_id)
        if (current != revision or generation != _models_generation.get(account_id, 0)
                or (latest is not None and latest is not starting_cache and latest[2] != revision)):
            raise ChatError("OpenAI 凭据已变更，请重新读取模型",
                            details={"status_code": 503, "code": "catalog_unavailable"})
        _official_models_cache[account_id] = (time.time(), models, revision)
    return models


def _with_dot_model(account_id: int, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Append the local Dot model only when the account explicitly enabled it."""
    out = [dict(row) for row in rows if not row.get("upstream_hidden")]
    if dot_bridge.is_enabled(account_id) and not any(
        str(row.get("id") or "").strip().lower() == dot_bridge.MODEL for row in out
    ):
        out.append(dot_bridge.model_row())
    return out


def _account_models_lock(account_id: int) -> threading.RLock:
    with _models_lock:
        lock = _models_account_locks.get(account_id)
        if lock is None:
            lock = threading.RLock()
            _models_account_locks[account_id] = lock
        return lock


def fetch_models_for_account(account_id: int, *, force: bool = False) -> list[dict[str, Any]]:
    # Serialize cold cache loads per account so concurrent requests share one
    # upstream catalogue fetch instead of stampeding it.
    with _account_models_lock(account_id):
        now = time.time()
        with _models_lock:
            generation = _models_generation.get(account_id, 0)
            starting_cache = _official_models_cache.get(account_id)
            cached = _models_cache.get(account_id)
            if cached and not force and now - cached[0] < MODELS_TTL:
                return cached[1]
        if starting_cache is not None and not force:
            official = cached_official_catalog(account_id)
            if official is not None:
                return _with_dot_model(account_id, official[1])
        secret = db.get_account_secret(account_id)
        if secret is None:
            raise ChatError("账户不存在")
        app = secret["app"]
        if app == db.OPENAI_APP:
            secret = ensure_official_credential(account_id)
            return _with_dot_model(account_id, _fetch_official_models(account_id, secret, generation, starting_cache))
        credential = secret["credential"]
        profile = {**(secret.get("profile") or {}), "_account_id": account_id}
        settings = db.load_settings()
        if app in ("workbuddy", "workbuddy_ai", "codebuddy_ai"):
            try:
                models = _wb_models(app, credential, profile, settings)
            except ChatError as exc:
                db.note_chat_auth_error(account_id, exc)
                raise
        elif app in ("qoder", "qoder_global"):
            models = _qoder_models(app, credential, profile, settings)
        elif app in ("trae", "trae_global"):
            models = _trae_models(app, credential, profile, settings)
        elif app in ("zcode", "zcode_global"):
            models = _zcode_models(app, credential, profile, settings)
        elif app in _EXTRA_CHAT_APPS:
            models = _extra_models(app, credential, profile)
        elif app in db.RELAY_APPS:
            models = _relay_models_for_account(app, credential, profile, settings, account_id, generation=generation)
        else:
            raise ChatError("该应用暂不支持模型对话")
        if not models:
            raise ChatError("模型清单为空")
        with _models_lock:
            if generation == _models_generation.get(account_id, 0):
                _models_cache[account_id] = (time.time(), models)
        return models


def _guarded_qoder(secret: dict[str, Any], profile: dict[str, Any], settings: dict[str, Any],
                   model: str, messages: list[dict[str, Any]], max_tokens: int | None = None,
) -> Iterator[dict[str, Any]]:
    aid, app = secret['id'], secret['app']
    with _models_lock:
        if aid in _qoder_busy:
            raise ChatError('Qoder 已有对话进行中，请稍后再试', result='BUSY', details={'terminal': True})
        _qoder_busy.add(aid)
    try:
        hold = db.model_backoff(aid, model)
        if hold:
            left = max(1, int(hold['until_ts'] - time.time()))
            raise ChatError(f"{hold['reason']}；对话冷却剩余 {left} 秒", result='COOLDOWN',
                            details={'terminal': True, 'cooldown_until': hold['until_ts']})
        try:
            received = False
            for event in _qoder_chat_stream(app, secret['credential'], profile, settings, model, messages, **({'max_tokens':max_tokens} if max_tokens else {})):
                received |= event['type'] == 'delta' and bool(event.get('text'))
                yield event
            if not received:
                raise ChatError('Qoder 未返回对话内容', details={'terminal': True})
            db.clear_model_backoff(aid, model)
        except ChatError as exc:
            risk = db.resolve_risk(settings, app)
            risk.update(db.effective_rule(settings, secret, 'test').get('risk') or {})
            until = db.defer_model(aid, exc.result, exc.message, risk['cooldown_sec'], exc.details.get('retry_after_sec', 0), model)
            if until:
                end = time.strftime('%m-%d %H:%M', time.gmtime(until + 8 * 3600))
                exc.details.update(cooldown_until=until, recovery=f'已暂停模型请求至 {end}（北京时间），签到不受影响')
            raise
    finally:
        with _models_lock:
            _qoder_busy.discard(aid)


def chat_stream_for_account_messages(
    account_id: int, model: str, messages: list[dict[str, Any]], *, options: dict[str, Any] | None = None
) -> Iterator[dict[str, Any]]:
    with _models_lock:
        generation = _models_generation.get(account_id, 0)
    secret = db.get_account_secret(account_id)
    if secret is None:
        raise ChatError("账户不存在")
    app = secret["app"]
    if app == db.OPENAI_APP and str(model or "").strip().lower() == dot_bridge.MODEL:
        raise ChatError("Dot 模型请通过统一 API 网关调用")
    if app == db.OPENAI_APP:
        secret = ensure_official_credential(account_id)
    credential = secret["credential"]
    profile = {**(secret.get("profile") or {}), "_account_id": account_id}
    settings = db.load_settings()
    if app in ("workbuddy", "workbuddy_ai", "codebuddy_ai"):
        yield from _wb_chat_stream(app, credential, profile, settings, model, messages, options)
    elif app in ("qoder", "qoder_global"):
        yield from _guarded_qoder(secret, profile, settings, model, messages, max_tokens=(options or {}).get("max_tokens"))
    elif app in ("trae", "trae_global"):
        yield from _trae_chat_stream(app, credential, profile, settings, model, messages, max_tokens=(options or {}).get("max_tokens"))
    elif app in ("zcode", "zcode_global"):
        yield from _zcode_chat_stream(app, credential, profile, settings, model, messages, max_tokens=(options or {}).get("max_tokens"))
    elif app in _EXTRA_CHAT_APPS:
        yield from _extra_chat_stream(app, credential, profile, model, messages, max_tokens=(options or {}).get("max_tokens"))
    elif app == 'openai':
        from . import gateway_protocols as proto
        options = dict(options or {})
        args = {k: options[k] for k in ("max_tokens","temperature","top_p","tools","tool_choice","stop") if k in options}
        req = proto.CanonicalRequest("openai", model, messages, stream=True, **args)
        proxy = _official_proxy(secret)
        for attempt in range(2):
            started = False
            pending_request: dict[str, Any] | None = None
            try:
                events = (openai_provider.panel_stream(req, credential, proxy=proxy) if proxy
                          else openai_provider.panel_stream(req, credential))
                for ev in events:
                    if not started:
                        if ev.get("type") == "request":
                            pending_request = ev
                            continue
                        if pending_request is not None:
                            yield pending_request
                            pending_request = None
                        if ev.get("type") == "connected":
                            started = True
                    yield ev
                if pending_request is not None:
                    yield pending_request
                break
            except openai_provider.OpenAIError as exc:
                if attempt == 0 and not started and exc.status_code == 401:
                    fresh = recover_official_credential(account_id, exc.upstream_code, proxy=proxy)
                    adopt_official_secret(secret, fresh)
                    credential = secret["credential"]
                    proxy = _official_proxy(secret)
                    continue
                raise ChatError(str(exc), details={
                    'status_code': exc.status_code, 'code': exc.code, 'upstream_code': exc.upstream_code,
                }) from None
    elif app in db.RELAY_APPS:
        yield from _relay_chat_stream(app, credential, profile, settings, model, messages, options,
                                      generation=generation)
    else:
        raise ChatError("该应用暂不支持模型对话")


def chat_stream_for_account(
    account_id: int, model: str, prompt: str
) -> Iterator[dict[str, Any]]:
    yield from chat_stream_for_account_messages(
        account_id, model, [{"role": "user", "content": prompt}]
    )


def invalidate_models(account_id: int) -> None:
    with _models_lock:
        _models_generation[account_id] = _models_generation.get(account_id, 0) + 1
        _models_cache.pop(account_id, None)
        _official_models_cache.pop(account_id, None)
        _relay_routes_cache.pop(account_id, None)


def cached_model_ids(account_id: int) -> set[str] | None:
    """Non-blocking O(1) lookup of an account's cached model IDs for model-affinity routing."""
    with _models_lock:
        cached = _models_cache.get(account_id)
    if not cached or time.time() - cached[0] >= MODELS_TTL:
        return None
    return {str(m.get("id") or "").strip().lower() for m in cached[1] if isinstance(m, dict) and m.get("id")} or None
