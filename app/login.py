"""一键登录：WorkBuddy / Qoder 设备授权流与 Trae 回调授权。

登录会话只保存在进程内存中，PKCE verifier、授权 state 等秘密不落盘、不返回前端。
登录成功后直接调用 db 写入账户，前端只会拿到公开的账户信息。
"""

from __future__ import annotations

import base64
import contextvars
import hashlib
import io
import json
import os
import re
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlencode, urlsplit

import httpx
import qrcode
import qrcode.image.svg
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import codebuddy_proxy, db, dot_bridge, openai_subscription, providers, relay_http, relay_keys as relay_util

SESSION_SECONDS = 600
TERMINAL_KEEP_SECONDS = 900

WORKBUDDY_BASE = "https://www.codebuddy.cn"
WORKBUDDY_PREFIX = "/v2/plugin"

QODER_WEB = "https://qoder.com.cn"
QODER_API = "https://openapi.qoder.com.cn"
QODER_CLIENT_ID = "1c5e33e1-364d-4ce6-b02c-acaa81274a5c"
QODER_REDIRECT_URI = "qoder-work-cn://"
QODER_USER_AGENT = "QoderWork/1.1.64"
QODER_GLOBAL_WEB = "https://qoder.com"
QODER_GLOBAL_API = "https://openapi.qoder.sh"
QODER_GLOBAL_CLIENT_ID = "e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb"
QODER_GLOBAL_USER_AGENT = "Qoder/1.1.64"

TRAE_WEB = "https://www.trae.cn"
TRAE_AUTH_HOST = "https://api.trae.cn"
TRAE_ICUBE_HOST = "https://api.trae.com.cn"
TRAE_GLOBAL_WEB = "https://www.trae.ai"
TRAE_GLOBAL_AUTH_HOST = "https://grow-normal.trae.ai"
TRAE_GLOBAL_ICUBE_HOST = "https://icube-normal.trae.ai"
TRAE_SOLO_CLIENT_ID = "en1oxy7wnw8j9n"
TRAE_IDE_CLIENT_ID = "ono9krqynydwx5"
TRAE_PLUGIN_VERSION = "2.3.87413"
TRAE_IDE_VERSION = "3.3.65"
TRAE_SOLO_VERSION = "0.1.64"
TRAE_BRAND = "ASUS TUF Gaming A15 FA507RM_FA507RM"
TRAE_CALLBACK_URL = "http://127.0.0.1:17388/authorize"
TRAE_EXCHANGE_PATH = "/trae/api/v3/oauth/ExchangeToken"
TRAE_EXCHANGE_LEGACY_PATH = "/cloudide/api/v3/trae/oauth/ExchangeToken"
TRAE_KNOWN_HOSTS = {
    "api.trae.cn",
    "api.trae.com.cn",
    "www.trae.cn",
    "www.trae.ai",
    "api.trae.ai",
    "grow-normal.trae.ai",
    "icube-normal.trae.ai",
    "console.enterprise.trae.cn",
}

_LOCK = threading.RLock()
_SESSIONS: dict[str, dict[str, Any]] = {}
_MACHINE_LOCK = threading.Lock()
_LOGIN_PROXY: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "odai_login_proxy", default=None
)


applicant = contextvars.ContextVar("account_applicant", default=None)
login_owner = contextvars.ContextVar("login_owner", default=None)


class LoginError(Exception):
    def __init__(self, message: str, *, status_code: int = 400, field: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.field = field


# ---------------------------------------------------------------------------
# 会话管理
# ---------------------------------------------------------------------------


def _prune_locked(now: float) -> None:
    for login_id in list(_SESSIONS):
        session = _SESSIONS[login_id]
        if session["status"] == "pending":
            if now >= session["expires_at"]:
                session["status"] = "error"
                session["message"] = "授权已超时，请重新发起登录"
                session["finished_at"] = now
        else:
            finished = session.get("finished_at") or session["created_at"]
            if now - finished > TERMINAL_KEEP_SECONDS:
                _SESSIONS.pop(login_id, None)
    if len(_SESSIONS) > 200:
        ordered = sorted(_SESSIONS.items(), key=lambda item: item[1]["created_at"])
        for login_id, session in ordered:
            if len(_SESSIONS) <= 150:
                break
            if session["status"] != "pending":
                _SESSIONS.pop(login_id, None)


def _public_session(session: dict[str, Any]) -> dict[str, Any]:
    now = time.time()
    remaining = max(0, int(session["expires_at"] - now)) if session["status"] == "pending" else 0
    view: dict[str, Any] = {
        "id": session["id"],
        "app": session["app"],
        "status": session["status"],
        "mode": session["mode"],
        "message": session["message"],
        "expires_in": remaining,
    }
    if session["auth_url"]:
        view["auth_url"] = session["auth_url"]
    if session.get("user_code"):
        view["user_code"] = session["user_code"]
    if session["status"] == "success":
        view["account"] = session["account"]
        view["updated"] = session["updated"]
    return view


def _get_public(login_id: str) -> dict[str, Any]:
    with _LOCK:
        _prune_locked(time.time())
        session = _SESSIONS.get(login_id)
        if session is None:
            raise LoginError("登录会话不存在或已过期，请重新发起", status_code=404)
        return _public_session(session)


def cancel_login(login_id: str) -> bool:
    with _LOCK:
        return _SESSIONS.pop(login_id, None) is not None


def qr_svg(login_id: str) -> str:
    with _LOCK:
        session = _SESSIONS.get(login_id)
        if session is None:
            raise LoginError("登录会话不存在或已过期，请重新发起", status_code=404)
        url = session["auth_url"]
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
        image_factory=qrcode.image.svg.SvgPathImage,
    )
    qr.add_data(url)
    qr.make(fit=True)
    image = qr.make_image()
    buffer = io.BytesIO()
    image.save(buffer)
    svg = buffer.getvalue().decode("utf-8")
    return re.sub(
        r'width="[^"]+" height="[^"]+"',
        'width="100%" height="100%"',
        svg,
        count=1,
    )


# ---------------------------------------------------------------------------
# 账户写入
# ---------------------------------------------------------------------------


def _clean_name(value: Any) -> str:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ""
    return " ".join(str(value).split())


def _account_base_name(profile: dict[str, Any], fallback: str) -> str:
    nickname = _clean_name(profile.get("nickname"))
    if nickname:
        return nickname[:48]
    email = _clean_name(profile.get("email"))
    if email:
        return email.split("@", 1)[0][:48]
    uid = _clean_name(profile.get("uid"))
    if uid:
        return uid[:48]
    return fallback


def _same_account(account: dict[str, Any], app: str, profile: dict[str, Any]) -> bool:
    saved = account.get("profile") or {}
    if account["app"] != app or not profile.get("uid") or str(saved.get("uid")) != str(profile["uid"]):
        return False
    # Relay user IDs are local to each deployment.
    return app not in db.RELAY_APPS or saved.get("base_url") == profile.get("base_url")


def _store_account(
    app: str, credential: dict[str, Any], profile: dict[str, Any], fallback_name: str
) -> tuple[dict[str, Any], bool]:
    accounts = db.list_accounts(reviewer=True)
    uid = profile.get("uid")
    if uid:
        for account in accounts:
            if _same_account(account, app, profile):
                if applicant.get() or account.get("pending"):
                    raise LoginError("账户已存在或正在审核",status_code=409)
                previous = account.get("profile") or {}
                if db.proxy_required(app, previous) and not db.proxy_required(app, profile):
                    raise LoginError("原账户绑定代理，请选择代理节点后重新登录", status_code=409)
                db.update_account(account["id"], credential=credential, profile=profile)
                return db.get_account(account["id"]), False
    names = {account["name"] for account in accounts if account["app"] == app}
    base = _account_base_name(profile, fallback_name) or fallback_name
    name = base
    index = 2
    while name in names:
        suffix = f" {index}"
        name = base[: 60 - len(suffix)] + suffix
        index += 1
    import sqlite3
    try:
        account_id = db.create_account(app, name, credential, profile, applicant=applicant.get())
    except sqlite3.IntegrityError:
        raise LoginError("账户重名",status_code=409) from None
    return db.get_account(account_id), True


# ---------------------------------------------------------------------------
# 通用请求工具
# ---------------------------------------------------------------------------


def _login_proxy_for(app: str, profile: dict[str, Any] | None = None) -> str | None:
    try:
        proxies = db.resolve_proxies(db.load_settings(), app, profile)
    except Exception:
        raise LoginError("代理配置读取失败") from None
    if not proxies and db.proxy_required(app, profile):
        raise LoginError("代理节点不可用，请重新选择")
    return proxies[0] if proxies else None


def _with_login_proxy(app: str, profile: dict[str, Any] | None = None):
    return _LOGIN_PROXY.set(_login_proxy_for(app, profile))


def _request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    data: Any = None,
    timeout: float = 15.0,
    relay: bool = False,
) -> httpx.Response:
    kwargs: dict[str, Any] = {}
    if json_body is not None:
        kwargs["json"] = json_body
    if data is not None:
        kwargs["data"] = data
    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(timeout, connect=min(8.0, timeout)),
        "follow_redirects": not relay,
        "trust_env": False,
    }
    proxy = _LOGIN_PROXY.get()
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
    hdrs = dict(headers or {})
    if not any(k.lower() == "user-agent" for k in hdrs):
        hdrs["User-Agent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/136.0.0.0 Safari/537.36"
        )
    with httpx.Client(**client_kwargs) as client:
        return client.request(method, url, headers=hdrs, **kwargs)


def _json_of(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _find_any(obj: Any, keys: tuple[str, ...], *, depth: int = 0) -> Any:
    if depth > 4 or not isinstance(obj, dict):
        return None
    for key in keys:
        value = obj.get(key)
        if value not in (None, ""):
            return value
    for wrapper in ("data", "Data", "result", "Result", "user", "account", "profile", "auth"):
        nested = obj.get(wrapper)
        if isinstance(nested, dict):
            found = _find_any(nested, keys, depth=depth + 1)
            if found is not None:
                return found
    return None


def _text_of(value: Any) -> str:
    if value is None or isinstance(value, (dict, list, bool)):
        return ""
    return str(value).strip()


def _first_text(obj: Any, keys: tuple[str, ...]) -> str:
    value = _find_any(obj, keys)
    return _text_of(value)


# ---------------------------------------------------------------------------
# WorkBuddy / CodeBuddy
# ---------------------------------------------------------------------------


def _workbuddy_base_for(app: str) -> str:
    if app == "workbuddy_ai":
        return "https://www.workbuddy.ai"
    if app == "codebuddy_ai":
        return "https://www.codebuddy.ai"
    return WORKBUDDY_BASE


def _workbuddy_ua_for(app: str) -> str:
    if app == "workbuddy_ai":
        return "WorkBuddy/5.5.2 WorkBuddy AI/5.5.2 CLI/2.137.1"
    return "WorkBuddy"


def _start_workbuddy(app: str = "workbuddy") -> tuple[str, dict[str, Any]]:
    base = _workbuddy_base_for(app)
    url = f"{base}{WORKBUDDY_PREFIX}/auth/state?platform=workbuddy"
    headers = {"Accept": "application/json", "User-Agent": _workbuddy_ua_for(app)}
    try:
        response = _request("POST", url, headers=headers, json_body={})
    except httpx.HTTPError as exc:
        raise LoginError(f"无法连接登录服务（{type(exc).__name__}）", status_code=502) from None
    body = _json_of(response)
    if not isinstance(body, dict):
        raise LoginError(f"登录服务返回异常（HTTP {response.status_code}）", status_code=502)
    code = body.get("code")
    if code not in (0, "0", 200, "200"):
        message = _first_text(body, ("msg", "message")) or f"code {code}"
        raise LoginError(f"获取授权链接失败：{message}", status_code=502)
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    state = _text_of(data.get("state"))
    if not state:
        raise LoginError("授权响应缺少 state", status_code=502)
    auth_url = (
        _text_of(data.get("authUrl"))
        or _text_of(data.get("auth_url"))
        or _text_of(data.get("url"))
        or f"{base}/login?state={quote(state)}"
    )
    return auth_url, {"state": state}


def _poll_workbuddy(app: str, secret: dict[str, Any]) -> dict[str, Any] | None:
    base = _workbuddy_base_for(app)
    state = secret["state"]
    ua = _workbuddy_ua_for(app)
    headers = {"Accept": "application/json", "User-Agent": ua}
    url = f"{base}{WORKBUDDY_PREFIX}/auth/token?state={quote(state)}"
    response = _request("GET", url, headers=headers)
    body = _json_of(response)
    if not isinstance(body, dict):
        if response.status_code >= 500:
            return None
        raise LoginError(f"轮询返回异常（HTTP {response.status_code}）", status_code=502)
    code = body.get("code")
    if code not in (0, "0", 200, "200"):
        return None
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    token = _first_text(data, ("accessToken", "access_token", "token"))
    if not token:
        return None
    refresh_token = _first_text(data, ("refreshToken", "refresh_token")) or None
    domain = _first_text(data, ("domain",))

    account_headers = {
        "Accept": "application/json",
        "User-Agent": ua,
        "Authorization": f"Bearer {token}",
    }
    if domain:
        account_headers["X-Domain"] = domain
    account_url = f"{base}{WORKBUDDY_PREFIX}/login/account?state={quote(state)}"
    account_info: dict[str, Any] = {}
    try:
        acc_response = _request("GET", account_url, headers=account_headers)
        acc_body = _json_of(acc_response)
        if isinstance(acc_body, dict):
            acc_data = acc_body.get("data")
            account_info = acc_data if isinstance(acc_data, dict) else acc_body
    except httpx.HTTPError:
        account_info = {}

    payload = providers._decode_jwt_payload(token) or {}
    payload_data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    uid = (
        _first_text(account_info, ("uid", "userId", "user_id", "id"))
        or _text_of(payload.get("sub"))
        or _text_of(payload_data.get("uid"))
        or _text_of(payload.get("uid"))
    )
    if not uid:
        raise LoginError("登录信息缺少用户 ID，无法导入账户")
    if not _first_text(account_info, ("nickname", "name")):
        nickname = _text_of(payload.get("name")) or _text_of(payload.get("nickname"))
        if nickname:
            account_info = {**account_info, "nickname": nickname}
    credential, profile = providers.workbuddy_login_credential(
        token=token,
        uid=uid,
        refresh_token=refresh_token,
        token_data=data,
        account_info=account_info,
        endpoint=base,
        app_id=app,
    )
    fallback = {
        "workbuddy_ai": "WorkBuddy AI 用户",
        "codebuddy_ai": "CodeBuddy 用户",
    }.get(app, "WorkBuddy 用户")
    return {
        "credential": credential,
        "profile": profile,
        "fallback_name": fallback,
    }


# ---------------------------------------------------------------------------
# Qoder CN
# ---------------------------------------------------------------------------


def _qoder_machine_id(global_region: bool = False) -> str:
    path = db.DATA_DIR / (
        "qoder_machine_id_global" if global_region else "qoder_machine_id"
    )
    with _MACHINE_LOCK:
        try:
            value = path.read_text(encoding="utf-8").strip()
            if value and len(value) <= 256:
                return value
        except OSError:
            pass
        value = str(uuid.uuid4())
        try:
            db.DATA_DIR.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(value + "\n")
            os.chmod(path, 0o600)
        except OSError:
            pass
        return value


def _pkce_chars(length: int = 64) -> str:
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _pkce_pair() -> tuple[str, str]:
    verifier = _pkce_chars(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _start_qoder(global_region: bool = False) -> tuple[str, dict[str, Any]]:
    verifier, challenge = _pkce_pair()
    if global_region:
        nonce = uuid.uuid4().hex
        machine_id = _qoder_machine_id(True)
        query = (
            f"challenge={challenge}&challenge_method=S256&nonce={nonce}"
            f"&client_id={QODER_GLOBAL_CLIENT_ID}&machine_id={machine_id}"
        )
        auth_url = f"{QODER_GLOBAL_WEB}/device/selectAccounts?{query}"
    else:
        nonce = str(uuid.uuid4())
        machine_id = _qoder_machine_id(False)
        query = (
            f"challenge={challenge}&challenge_method=S256&nonce={nonce}"
            f"&client_id={QODER_CLIENT_ID}&machine_id={machine_id}"
            f"&redirect_uri={QODER_REDIRECT_URI}"
        )
        auth_url = f"{QODER_WEB}/device/selectAccounts?{query}"
    return auth_url, {"nonce": nonce, "verifier": verifier}


def _poll_qoder(global_region: bool, secret: dict[str, Any]) -> dict[str, Any] | None:
    api = QODER_GLOBAL_API if global_region else QODER_API
    ua = QODER_GLOBAL_USER_AGENT if global_region else QODER_USER_AGENT
    label = "Qoder 国际版" if global_region else "Qoder"
    nonce = secret["nonce"]
    verifier = secret["verifier"]
    poll_url = (
        f"{api}/api/v1/deviceToken/poll"
        f"?nonce={quote(nonce)}&verifier={quote(verifier)}&challenge_method=S256"
    )
    headers = {
        "Accept": "application/json, text/plain, */*",
        "User-Agent": ua,
    }
    response = _request("GET", poll_url, headers=headers)
    if response.status_code in (202, 404):
        return None
    if response.status_code >= 400:
        detail = response.text[:160]
        raise LoginError(f"{label} 授权轮询失败（HTTP {response.status_code}）：{detail}", status_code=502)
    body = _json_of(response)
    if not isinstance(body, dict):
        raise LoginError(f"{label} 授权轮询返回了无法解析的响应", status_code=502)
    token = _first_text(body, ("token", "access_token", "device_token"))
    if not token:
        return None
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    refresh_token = _first_text(body, ("refresh_token", "refreshToken")) or None

    userinfo_url = f"{api}/api/v1/userinfo"
    userinfo: dict[str, Any] = {}
    try:
        info_response = _request(
            "GET",
            userinfo_url,
            headers={
                "Accept": "application/json, text/plain, */*",
                "User-Agent": ua,
                "Authorization": f"Bearer {token}",
            },
        )
    except httpx.HTTPError as exc:
        raise LoginError(f"拉取{label}账号身份失败（{type(exc).__name__}）", status_code=502) from None
    if info_response.status_code >= 400:
        raise LoginError(
            f"拉取{label}账号身份失败（HTTP {info_response.status_code}）", status_code=502
        )
    info_body = _json_of(info_response)
    if isinstance(info_body, dict):
        nested = info_body.get("data")
        userinfo = nested if isinstance(nested, dict) else info_body
    uid = _first_text(userinfo, ("id", "uid", "userId"))
    if not uid:
        raise LoginError(f"{label} 账号信息缺少用户 ID，已拒绝导入")
    credential, profile = providers.qoder_login_credential(
        token=token,
        userinfo=userinfo,
        token_data=data,
        refresh_token=refresh_token,
        base_url=api,
    )
    return {
        "credential": credential,
        "profile": profile,
        "fallback_name": "Qoder Global 用户" if global_region else "Qoder 用户",
    }


# ---------------------------------------------------------------------------
# Trae CN
# ---------------------------------------------------------------------------


def _new_trae_device() -> dict[str, str]:
    digits = [str(secrets.randbelow(9) + 1)]
    digits.extend(str(secrets.randbelow(10)) for _ in range(15))
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_pem = private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("ascii")
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    return {
        "device_id": "".join(digits),
        "machine_id": secrets.token_hex(16),
        "public_key_pem": public_pem,
        "private_key_pem": private_pem,
    }


def _start_trae(global_region: bool = False) -> tuple[str, dict[str, Any]]:
    device = _new_trae_device()
    trace_id = str(uuid.uuid4())
    verifier, challenge = _pkce_pair()
    params = [
        ("login_version", "1"),
        ("auth_from", "solo"),
        ("login_channel", "native_ide"),
        ("plugin_version", TRAE_PLUGIN_VERSION),
        ("auth_type", "local"),
        ("client_id", TRAE_SOLO_CLIENT_ID),
        ("redirect", "0"),
        ("login_trace_id", trace_id),
        ("auth_callback_url", TRAE_CALLBACK_URL),
        ("machine_id", device["machine_id"]),
        ("device_id", device["device_id"]),
        ("x_device_id", device["device_id"]),
        ("x_machine_id", device["machine_id"]),
        ("x_device_brand", TRAE_BRAND),
        ("x_device_type", "windows"),
        ("x_os_version", "Windows 10 Pro"),
        ("x_env", ""),
        ("x_app_version", TRAE_IDE_VERSION),
        ("x_app_type", "stable"),
        ("code_challenge", challenge),
        ("code_challenge_method", "S256"),
        ("channel_name", "common"),
        ("hide_saas_login", "true"),
    ]
    web = TRAE_GLOBAL_WEB if global_region else TRAE_WEB
    auth_url = f"{web}/authorization?{urlencode(params)}"
    return auth_url, {
        "device": device,
        "trace_id": trace_id,
        "verifier": verifier,
        "challenge": challenge,
        "global_region": global_region,
    }


def _parse_callback_query(raw: str) -> dict[str, str]:
    """容忍二次/三次 URL 编码的回调查询解析。"""
    params: dict[str, str] = {}
    for pair in raw.split("&"):
        if not pair:
            continue
        decoded = pair
        for _ in range(3):
            nxt = unquote(decoded)
            if nxt == decoded:
                break
            decoded = nxt
        if "=" in decoded:
            key, value = decoded.split("=", 1)
        else:
            key, value = decoded, ""
        params[key] = value
    return params


def _parse_json_param(value: str | None) -> dict[str, Any] | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    for _ in range(2):
        try:
            loaded = json.loads(text)
        except ValueError:
            break
        if isinstance(loaded, dict):
            return loaded
        if isinstance(loaded, str):
            text = loaded.strip()
            continue
        break
    try:
        loaded = json.loads(unquote(text))
    except ValueError:
        return None
    return loaded if isinstance(loaded, dict) else None


def _trae_extract_callback(callback_url: str, session: dict[str, Any]) -> dict[str, Any]:
    text = (callback_url or "").strip()
    if not text:
        raise LoginError("请粘贴授权完成后的回调链接")
    if len(text) > 8192:
        raise LoginError("回调链接过长")
    if "?" in text:
        raw_query = text.split("?", 1)[1]
        raw_query = raw_query.split("#", 1)[0]
    else:
        raw_query = text.split("#", 1)[0]
    # 允许直接粘贴查询串本身
    if "=" not in raw_query and "?" not in text:
        raw_query = text
    params = _parse_callback_query(raw_query)
    if not params:
        raise LoginError("链接中没有可识别的授权参数")

    callback_trace = params.get("loginTraceID") or params.get("login_trace_id")
    expected_trace = session["secret"].get("trace_id")
    if callback_trace and expected_trace and callback_trace != expected_trace:
        raise LoginError("回调链接与当前登录会话不匹配，请重新发起登录")

    user_info = _parse_json_param(params.get("userInfo") or params.get("user_info")) or {}
    uid = (
        _text_of(_find_any(user_info, ("UserID", "userId", "user_id", "uid")))
        or _text_of(params.get("userId"))
        or _text_of(params.get("user_id"))
        or ""
    )
    nickname = (
        _text_of(_find_any(user_info, ("ScreenName", "NickName", "nickname", "nickName", "name", "userName", "email")))
        or _text_of(params.get("userName"))
        or _text_of(params.get("nickname"))
        or ""
    )

    token = ""
    refresh_token = ""
    expires_raw: Any = None

    user_jwt = _parse_json_param(params.get("userJwt") or params.get("user_jwt"))
    if user_jwt:
        token = _first_text(user_jwt, ("Token", "token", "accessToken", "access_token"))
        refresh_token = _first_text(user_jwt, ("RefreshToken", "refreshToken", "refresh_token"))
        expires_raw = _find_any(user_jwt, ("TokenExpireAt", "tokenExpireAt", "expiresAt", "expires_at"))

    if not token:
        token = _text_of(params.get("accessToken") or params.get("access_token") or params.get("token"))
    if not refresh_token:
        refresh_token = _text_of(params.get("refreshToken") or params.get("refresh_token"))

    if not token:
        auth_code_info = _parse_json_param(params.get("authCodeInfo"))
        auth_code = _text_of((auth_code_info or {}).get("AuthCode")) or _text_of(params.get("code"))
        if auth_code:
            exchanged = _trae_exchange_auth_code(auth_code, params, session)
            token = exchanged["token"]
            refresh_token = exchanged.get("refresh_token") or ""
            expires_raw = exchanged.get("expires_raw") or expires_raw

    if not token:
        raise LoginError("回调链接中没有找到登录令牌，请确认已登录并完成授权")

    global_region = bool(session["secret"].get("global_region"))
    bound_token, bound_refresh, bound_expires = _trae_bind_device(
        token, refresh_token, session["secret"]["device"], global_region
    )
    if bound_token:
        token = bound_token
        if bound_refresh:
            refresh_token = bound_refresh
        if bound_expires not in (None, ""):
            expires_raw = bound_expires

    return {
        "token": token,
        "refresh_token": refresh_token,
        "expires_raw": expires_raw,
        "uid": uid,
        "nickname": nickname,
    }


def _trae_extract_exchange_result(body: Any) -> dict[str, Any]:
    token = _first_text(body, ("Token", "token", "accessToken", "access_token"))
    refresh_token = _first_text(body, ("RefreshToken", "refreshToken", "refresh_token"))
    expires_raw = _find_any(body, ("TokenExpireAt", "tokenExpireAt", "expiresAt", "expires_at"))
    return {"token": token, "refresh_token": refresh_token, "expires_raw": expires_raw}


def _trae_exchange_host(params: dict[str, str], global_region: bool = False) -> str:
    host = _text_of(params.get("host"))
    if host:
        host = host.rstrip("/")
        hostname = (urlsplit(host).hostname or "").lower()
        if hostname in TRAE_KNOWN_HOSTS:
            return host
    return TRAE_GLOBAL_AUTH_HOST if global_region else TRAE_AUTH_HOST


def _trae_device_info(device: dict[str, str], platform_code: str, client_version: str) -> dict[str, Any]:
    return {
        "DeviceID": device["device_id"],
        "MachineID": device["machine_id"],
        "PlatformCode": platform_code,
        "DeviceType": "PC",
        "DeviceName": "",
        "DeviceModel": "",
        "ClientVersion": client_version,
        "DevicePublicKey": device["public_key_pem"],
        "DeviceBrand": TRAE_BRAND,
        "DeviceCPU": "AMD",
        "OSInfo": "Windows",
        "OSVersion": "10.0.22631",
    }


def _trae_exchange_auth_code(auth_code: str, params: dict[str, str], session: dict[str, Any]) -> dict[str, Any]:
    device = session["secret"]["device"]
    verifier = session["secret"]["verifier"]
    global_region = bool(session["secret"].get("global_region"))
    client_id = TRAE_SOLO_CLIENT_ID
    host = _trae_exchange_host(params, global_region)
    icube_host = TRAE_GLOBAL_ICUBE_HOST if global_region else TRAE_ICUBE_HOST
    headers = {
        "Content-Type": "application/json",
        "Accept": "*/*",
        "x-device-id": device["device_id"],
        "x-app-id": "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8",
        "x-platform-code": "SOLO_PC",
        "x-cloudide-token": "",
    }
    payload = {
        "ClientID": client_id,
        "AuthCode": auth_code,
        "CodeVerifier": verifier,
        "DeviceInfo": _trae_device_info(device, "SOLO_PC", TRAE_IDE_VERSION),
        "IDEVersion": TRAE_IDE_VERSION,
    }
    errors: list[str] = []
    variants: list[tuple[str, dict[str, str], Any, bool]] = [
        (host + TRAE_EXCHANGE_PATH, headers, payload, True),
        (
            icube_host + TRAE_EXCHANGE_LEGACY_PATH,
            {k: v for k, v in headers.items() if k != "x-cloudide-token"},
            {
                "ClientID": client_id,
                "AuthCode": auth_code,
                "CodeVerifier": verifier,
                "DeviceID": device["device_id"],
                "PlatformCode": "SOLO_PC",
            },
            False,
        ),
        (
            icube_host + TRAE_EXCHANGE_LEGACY_PATH,
            {k: v for k, v in headers.items() if k != "x-cloudide-token"},
            {
                "ClientID": client_id,
                "Code": auth_code,
                "CodeVerifier": verifier,
                "DeviceID": device["device_id"],
                "PlatformCode": "SOLO_PC",
            },
            False,
        ),
    ]
    for url, req_headers, body, _ in variants:
        try:
            response = _request("POST", url, headers=req_headers, json_body=body, timeout=20.0)
        except httpx.HTTPError as exc:
            errors.append(f"{type(exc).__name__}")
            continue
        parsed = _json_of(response)
        result = _trae_extract_exchange_result(parsed)
        if 200 <= response.status_code < 300 and result["token"]:
            return result
        errors.append(f"HTTP {response.status_code} {response.text[:120]}")
    raise LoginError("Trae 授权码兑换失败：" + " | ".join(errors))


def _trae_bind_device(
    token: str, refresh_token: str, device: dict[str, str], global_region: bool = False
) -> tuple[str | None, str | None, Any]:
    if not refresh_token:
        return None, None, None
    auth_host = TRAE_GLOBAL_AUTH_HOST if global_region else TRAE_AUTH_HOST
    private_key = serialization.load_pem_private_key(
        device["private_key_pem"].encode("ascii"), password=None
    )
    clients = [
        (TRAE_SOLO_CLIENT_ID, "SOLO_PC", TRAE_SOLO_VERSION),
        (TRAE_IDE_CLIENT_ID, "IDE_PC", TRAE_IDE_VERSION),
    ]
    for client_id, platform_code, version in clients:
        ts = int(time.time())
        nonce = secrets.token_hex(16)
        sign_text = "\n".join(
            ["POST", TRAE_EXCHANGE_PATH, client_id, refresh_token, str(ts), nonce]
        )
        signature = base64.b64encode(
            private_key.sign(sign_text.encode("utf-8"), ec.ECDSA(hashes.SHA256()))
        ).decode("ascii")
        body = {
            "ClientID": client_id,
            "ClientSecret": "",
            "RefreshToken": refresh_token,
            "DeviceInfo": _trae_device_info(device, platform_code, version),
            "DeviceProof": {"Signature": signature, "Timestamp": ts, "Nonce": nonce},
            "IDEVersion": version,
        }
        headers = {"Content-Type": "application/json", "Authorization": f"Cloud-IDE-JWT {token}"}
        try:
            response = _request(
                "POST",
                auth_host + TRAE_EXCHANGE_PATH,
                headers=headers,
                json_body=body,
                timeout=20.0,
            )
            parsed = _json_of(response)
            result = _trae_extract_exchange_result(parsed)
            if 200 <= response.status_code < 300 and result["token"]:
                return (
                    result["token"],
                    result["refresh_token"] or refresh_token,
                    result["expires_raw"],
                )
        except httpx.HTTPError:
            continue
    return None, None, None


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------


def _start_minimax_code() -> tuple[str, dict[str, Any]]:
    code_verifier = secrets.token_urlsafe(48)
    code_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    resp = _request(
        "POST",
        "https://account.minimax.cn/oauth2/device/code",
        data={
            "client_id": "mcode-public",
            "scope": "agent.default",
            "audience": "agent-backend",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        },
        headers={"Accept": "application/json"},
    )
    body = _json_of(resp)
    if resp.status_code != 200 or not isinstance(body, dict) or not body.get("device_code"):
        desc = str(body.get("error_description") or body.get("error") or "") if isinstance(body, dict) else ""
        raise LoginError(f"获取 MiniMax Code 设备授权码失败{f'：{desc}' if desc else '，请稍后重试'}")
    auth_url = str(body.get("verification_uri_complete") or body.get("verification_uri") or "").strip()
    if not auth_url:
        raise LoginError("MiniMax Code 未返回授权链接")
    return auth_url, {
        "device_code": str(body["device_code"]),
        "user_code": str(body.get("user_code") or "").strip(),
        "code_verifier": code_verifier,
    }


def _poll_minimax_code(secret: dict[str, Any]) -> dict[str, Any] | None:
    device_code = str(secret.get("device_code") or "")
    if not device_code:
        raise LoginError("授权会话缺少 device_code")
    payload_data: dict[str, str] = {
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        "device_code": device_code,
        "client_id": "mcode-public",
        "scope": "agent.default",
        "audience": "agent-backend",
    }
    code_verifier = str(secret.get("code_verifier") or "")
    if code_verifier:
        payload_data["code_verifier"] = code_verifier
    resp = _request(
        "POST",
        "https://account.minimax.cn/oauth2/token",
        data=payload_data,
        headers={"Accept": "application/json"},
    )
    body = _json_of(resp)
    if resp.status_code == 200 and isinstance(body, dict) and isinstance(body.get("access_token"), str):
        payload = json.dumps(
            {
                "access_token": body["access_token"],
                "refresh_token": body.get("refresh_token") or "",
                "expires_at": int(time.time()) + int(body.get("expires_in") or 3600),
            }
        )
        credential, profile = providers.parse_credential("minimax_code", payload)
        return {
            "credential": credential,
            "profile": profile,
            "fallback_name": "MiniMax Code 用户",
        }
    err = str(body.get("error") or "") if isinstance(body, dict) else ""
    if err in ("authorization_pending", "slow_down"):
        return None
    if err == "expired_token":
        raise LoginError("MiniMax 授权码已过期，请重新发起")
    if err == "access_denied":
        raise LoginError("已拒绝 MiniMax 授权")
    desc = str(body.get("error_description") or err or f"HTTP {resp.status_code}") if isinstance(body, dict) else f"HTTP {resp.status_code}"
    raise LoginError(f"MiniMax 授权失败：{desc}")


def _start_zcode(is_global: bool) -> tuple[str, dict[str, Any]]:
    provider = "zai" if is_global else "bigmodel"
    poll_token = secrets.token_hex(32)
    resp = _request(
        "POST",
        "https://zcode.z.ai/api/v1/oauth/cli/init",
        json_body={"provider": provider},
        headers={"Authorization": f"Bearer {poll_token}", "Accept": "application/json"},
    )
    body = _json_of(resp)
    data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else {}
    flow_id = str(data.get("flow_id") or "").strip()
    auth_url = str(data.get("authorize_url") or "").strip()
    if resp.status_code != 200 or (isinstance(body, dict) and body.get("code") not in (None, 0)) or not flow_id or not auth_url.startswith("https://"):
        raise LoginError("获取 ZCode 授权链接失败，请稍后重试")
    return auth_url, {"provider": provider, "flow_id": flow_id, "poll_token": poll_token, "is_global": is_global}


def _poll_zcode(secret: dict[str, Any]) -> dict[str, Any] | None:
    flow_id = str(secret.get("flow_id") or "")
    poll_token = str(secret.get("poll_token") or "")
    provider = str(secret.get("provider") or "bigmodel")
    is_global = bool(secret.get("is_global"))
    resp = _request(
        "GET",
        f"https://zcode.z.ai/api/v1/oauth/cli/poll/{quote(flow_id, safe='')}",
        headers={"Authorization": f"Bearer {poll_token}", "Accept": "application/json"},
    )
    if resp.status_code in (408, 429) or resp.status_code >= 500:
        return None
    body = _json_of(resp)
    if resp.status_code != 200 or not isinstance(body, dict) or body.get("code") not in (None, 0):
        raise LoginError("ZCode 授权轮询失败，请重试")
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    st = str(data.get("status") or "")
    if st == "pending":
        return None
    if st == "failed":
        raise LoginError("ZCode 授权已取消或被拒绝")
    if st != "ready":
        raise LoginError(f"ZCode 授权返回未知状态：{st}")
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    sub = data.get("zai" if is_global else "bigmodel")
    sub = sub if isinstance(sub, dict) else {}
    access_token = str(sub.get("access_token") or sub.get("accessToken") or "").strip()
    refresh_token = str(sub.get("refresh_token") or sub.get("refreshToken") or "").strip()
    jwt_tok = str(data.get("token") or "").strip() or access_token
    if not jwt_tok:
        raise LoginError("ZCode 授权成功但未返回令牌")
    app_id = "zcode_global" if is_global else "zcode"
    payload = json.dumps(
        {
            "token": jwt_tok,
            "access_token": access_token or jwt_tok,
            "refresh_token": refresh_token,
            "provider": provider,
            "uid": user.get("user_id") or user.get("id") or "",
            "email": user.get("email") or "",
            "nickname": user.get("nickname") or user.get("username") or "",
        }
    )
    credential, profile = providers.parse_credential(app_id, payload)
    return {
        "credential": credential,
        "profile": profile,
        "fallback_name": "ZCode 用户",
    }


def start_login(app: str, proxy_id: str | None = None, account_id: int | None = None,
                name: str | None = None, dots_enabled: bool | None = None) -> dict[str, Any]:
    clean_proxy_id = str(proxy_id or "").strip()
    login_profile = {"proxy_id": clean_proxy_id} if clean_proxy_id else None
    token = _with_login_proxy(app, login_profile)
    try:
        if app in ("workbuddy", "workbuddy_ai", "codebuddy_ai"):
            auth_url, secret = _start_workbuddy(app)
            mode = "qr"
        elif app in ("qoder", "qoder_global"):
            auth_url, secret = _start_qoder(app == "qoder_global")
            mode = "qr"
        elif app in ("trae", "trae_global"):
            auth_url, secret = _start_trae(app == "trae_global")
            mode = "callback"
        elif app == "minimax_code":
            auth_url, secret = _start_minimax_code()
            mode = "qr"
        elif app in ("zcode", "zcode_global"):
            auth_url, secret = _start_zcode(app == "zcode_global")
            mode = "qr"
        elif app == db.OPENAI_APP:
            auth_url, secret = openai_subscription.start_auth()
            mode = "callback"
        else:
            raise LoginError("不支持的应用")
    finally:
        _LOGIN_PROXY.reset(token)
    now = time.time()
    login_id = secrets.token_urlsafe(18)
    session = {
        "id": login_id,
        "owner": login_owner.get(),
        "app": app,
        "proxy_id": clean_proxy_id,
        "account_id": account_id,
        "name": _clean_name(name)[:60] if app == db.OPENAI_APP else "",
        "dots_enabled": bool(dots_enabled) if app == db.OPENAI_APP and dots_enabled is not None else None,
        "status": "pending",
        "mode": mode,
        "auth_url": auth_url,
        "user_code": secret.get("user_code") or "",
        "secret": secret,
        "created_at": now,
        "expires_at": now + SESSION_SECONDS,
        "finished_at": None,
        "message": "等待授权",
        "account": None,
        "updated": False,
        "polling": False,
    }
    with _LOCK:
        _prune_locked(now)
        _SESSIONS[login_id] = session
        view = _public_session(session)
    if app in ("trae", "trae_global"):
        view["callback_hint"] = "授权后浏览器会跳转到 127.0.0.1 并提示无法访问，请复制地址栏的完整链接"
    elif app == db.OPENAI_APP:
        view["callback_hint"] = "授权后浏览器会跳转到 localhost:1455 并提示无法访问，请复制地址栏完整链接（包含 code 和 state）"
    return view


def poll_login(login_id: str) -> dict[str, Any]:
    now = time.time()
    with _LOCK:
        _prune_locked(now)
        session = _SESSIONS.get(login_id)
        if session is None:
            raise LoginError("登录会话不存在或已过期，请重新发起", status_code=404)
        if session["status"] != "pending":
            return _public_session(session)
        if session["polling"]:
            return _public_session(session)
        app = session["app"]
        if app in ("trae", "trae_global", db.OPENAI_APP):
            return _public_session(session)
        if now >= session["expires_at"]:
            session["status"] = "error"
            session["message"] = "授权已超时，请重新发起登录"
            session["finished_at"] = now
            return _public_session(session)
        session["polling"] = True
        secret = dict(session["secret"])
        proxy_id = str(session.get("proxy_id") or "")

    result: dict[str, Any] | None = None
    error_message: str | None = None
    token = _with_login_proxy(app, {"proxy_id": proxy_id} if proxy_id else None)
    try:
        if app in ("workbuddy", "workbuddy_ai", "codebuddy_ai"):
            result = _poll_workbuddy(app, secret)
            fallback_name = "WorkBuddy 用户"
        elif app == "minimax_code":
            result = _poll_minimax_code(secret)
            fallback_name = "MiniMax Code 用户"
        elif app in ("zcode", "zcode_global"):
            result = _poll_zcode(secret)
            fallback_name = "ZCode 用户"
        else:
            result = _poll_qoder(app == "qoder_global", secret)
            fallback_name = "Qoder 用户"
    except LoginError as exc:
        error_message = exc.message
    except httpx.HTTPError:
        result = None  # 网络抖动保持等待，由会话超时兜底
    except Exception:
        error_message = "登录过程中发生异常，请重试"
    finally:
        _LOGIN_PROXY.reset(token)

    with _LOCK:
        session = _SESSIONS.get(login_id)
        if session is None:
            raise LoginError("登录会话不存在或已过期，请重新发起", status_code=404)
        session["polling"] = False
        if error_message and session["status"] == "pending":
            session["status"] = "error"
            session["message"] = error_message
            session["finished_at"] = time.time()
        elif result and session["status"] == "pending":
            try:
                stored_profile = dict(result["profile"] or {})
                if proxy_id:
                    stored_profile["proxy_id"] = proxy_id
                account, created = _store_account(
                    app,
                    result["credential"],
                    stored_profile,
                    result.get("fallback_name") or "账户",
                )
            except Exception:
                session["status"] = "error"
                session["message"] = "登录成功但保存账户失败，请重试"
                session["finished_at"] = time.time()
            else:
                session["status"] = "success"
                session["account"] = account
                session["updated"] = not created
                session["message"] = "已更新凭据" if not created else "已导入账户"
                session["finished_at"] = time.time()
                session["secret"] = {}
        return _public_session(session)


def _store_openai_subscription(
    credential: dict[str, Any], profile: dict[str, Any], *, session: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    app = db.OPENAI_APP
    pending_applicant = applicant.get()
    target_id = session.get("account_id")
    if target_id:
        if pending_applicant:
            raise LoginError("账户已存在或正在审核", status_code=409)
        existing = db.get_account_secret(int(target_id))
        if not existing or existing["app"] != app:
            raise LoginError("要更新的 OpenAI 订阅账户不存在", status_code=404)
        old_cred = existing.get("credential") or {}
        old_profile = existing.get("profile") or {}
        if old_cred.get("auth_mode") != "chatgpt_oauth" and old_profile.get("official_auth_mode") != "chatgpt_oauth":
            raise LoginError("当前账户不是 ChatGPT 订阅账户", status_code=400)
        old_uid = str(old_profile.get("uid") or "")
        new_uid = str(profile.get("uid") or "")
        if old_uid and new_uid and old_uid != new_uid:
            raise LoginError("授权账号与当前账户不一致，请重新授权或新建账户", status_code=400)
        merged = {**old_profile, **profile}
        db.update_account(int(target_id), credential=credential, profile=merged)
        if session.get("dots_enabled") is True and not old_profile.get("dots_enabled"):
            try:
                dot_bridge.set_enabled(int(target_id), True)
            except dot_bridge.DotError as exc:
                raise LoginError(exc.message, status_code=exc.status_code) from None
        return db.get_account(int(target_id)), False
    accounts = db.list_accounts(reviewer=True)
    uid = str(profile.get("uid") or "")
    if uid:
        for account in accounts:
            saved = account.get("profile") or {}
            if (account["app"] == app and saved.get("official_auth_mode") == "chatgpt_oauth"
                    and str(saved.get("uid") or "") == uid):
                if pending_applicant or account.get("pending"):
                    raise LoginError("账户已存在或正在审核", status_code=409)
                merged = {**saved, **profile}
                db.update_account(account["id"], credential=credential, profile=merged)
                if session.get("dots_enabled") is True and not saved.get("dots_enabled"):
                    try:
                        dot_bridge.set_enabled(account["id"], True)
                    except dot_bridge.DotError as exc:
                        raise LoginError(exc.message, status_code=exc.status_code) from None
                return db.get_account(account["id"]), False
    names = {account["name"] for account in accounts if account["app"] == app}
    base = session.get("name") or _account_base_name(profile, "OpenAI 订阅") or "OpenAI 订阅"
    base = base[:60]
    name = base
    index = 2
    while name in names:
        suffix = f" {index}"
        name = base[: 60 - len(suffix)] + suffix
        index += 1
    enable_dots = session.get("dots_enabled") is True and not pending_applicant
    create_profile = {**profile, "dots_enabled": True} if enable_dots else profile
    import sqlite3
    try:
        account_id = db.create_account(app, name, credential, create_profile, applicant=pending_applicant)
    except sqlite3.IntegrityError:
        raise LoginError("已有同名 OpenAI 账户，请修改账户名称", status_code=409) from None
    if enable_dots:
        try:
            dot_bridge.set_enabled(account_id, True)
        except dot_bridge.DotError as exc:
            db.delete_account(account_id)
            raise LoginError(exc.message, status_code=exc.status_code) from None
    return db.get_account(account_id), True


def _submit_openai_callback(
    login_id: str, callback_url: str, snapshot: dict[str, Any], proxy_id: str
) -> dict[str, Any]:
    try:
        parsed = openai_subscription.parse_callback(callback_url, snapshot["secret"].get("state") or "")
    except openai_subscription.SubscriptionError as exc:
        raise LoginError(exc.message, status_code=400) from None
    proxy_url = _login_proxy_for(db.OPENAI_APP, {"proxy_id": proxy_id} if proxy_id else None)
    try:
        bundle = openai_subscription.exchange_code(parsed["code"], snapshot["secret"]["verifier"], proxy_url)
    except openai_subscription.SubscriptionError as exc:
        raise LoginError(exc.message, status_code=400 if exc.status_code in (400, 401) else exc.status_code) from None
    credential, profile = openai_subscription.credential_for_login(bundle)
    if proxy_id:
        profile["proxy_id"] = proxy_id
    with _LOCK:
        session = _SESSIONS.get(login_id)
        if session is None:
            raise LoginError("登录会话不存在或已过期，请重新发起", status_code=404)
        if session["status"] == "success":
            return _public_session(session)
        if session["status"] != "pending":
            raise LoginError("登录会话已结束，请重新发起")
        try:
            account, created = _store_openai_subscription(credential, profile, session=snapshot)
        except LoginError:
            raise
        except Exception:
            raise LoginError("保存账户失败，请重试") from None
        session["status"] = "success"
        session["account"] = account
        session["updated"] = not created
        session["message"] = "已更新凭据" if not created else "已导入账户"
        session["finished_at"] = time.time()
        session["secret"] = {}
        return _public_session(session)


def submit_trae_callback(login_id: str, callback_url: str) -> dict[str, Any]:
    with _LOCK:
        _prune_locked(time.time())
        session = _SESSIONS.get(login_id)
        if session is None:
            raise LoginError("登录会话不存在或已过期，请重新发起", status_code=404)
        if session["app"] not in ("trae", "trae_global", db.OPENAI_APP):
            raise LoginError("该登录会话不需要提交回调链接")
        if session["status"] == "success":
            return _public_session(session)
        if session["status"] != "pending":
            raise LoginError("登录会话已结束，请重新发起")
        if time.time() >= session["expires_at"]:
            session["status"] = "error"
            session["message"] = "授权已超时，请重新发起登录"
            session["finished_at"] = time.time()
            return _public_session(session)
        snapshot = {**session, "secret": dict(session["secret"])}
        app = session["app"]
        proxy_id = str(session.get("proxy_id") or "")
    if app == db.OPENAI_APP:
        return _submit_openai_callback(login_id, callback_url, snapshot, proxy_id)
    token = _with_login_proxy(app, {"proxy_id": proxy_id} if proxy_id else None)
    try:
        parsed = _trae_extract_callback(callback_url, snapshot)
    finally:
        _LOGIN_PROXY.reset(token)
    is_global = app == "trae_global"
    credential, profile = providers.trae_login_credential(
        token=parsed["token"],
        refresh_token=parsed.get("refresh_token") or "",
        uid=parsed.get("uid") or None,
        nickname=parsed.get("nickname") or None,
        expires_raw=parsed.get("expires_raw"),
        device=snapshot["secret"]["device"],
        app_version=TRAE_IDE_VERSION,
        endpoint=TRAE_GLOBAL_AUTH_HOST if is_global else TRAE_AUTH_HOST,
        region="global" if is_global else "cn",
    )
    with _LOCK:
        session = _SESSIONS.get(login_id)
        if session is None:
            raise LoginError("登录会话不存在或已过期，请重新发起", status_code=404)
        if session["status"] == "success":
            return _public_session(session)
        if session["status"] != "pending":
            raise LoginError("登录会话已结束，请重新发起")
        try:
            if proxy_id:
                profile = {**profile, "proxy_id": proxy_id}
            account, created = _store_account(
                app,
                credential,
                profile,
                "Trae Global 用户" if is_global else "Trae 用户",
            )
        except Exception:
            raise LoginError("保存账户失败，请重试") from None
        session["status"] = "success"
        session["account"] = account
        session["updated"] = not created
        session["message"] = "已更新凭据" if not created else "已导入账户"
        session["finished_at"] = time.time()
        session["secret"] = {}
        return _public_session(session)


# ---------------------------------------------------------------------------
# 中转站（New API / Sub2API）账号密码登录
# ---------------------------------------------------------------------------

RELAY_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _normalize_relay_base(value: str, proxy=None) -> str:
    try:
        return providers._parse_relay_base({"base_url": value}, proxy)
    except ValueError as exc:
        raise LoginError(str(exc), field="base_url") from None


def _relay_username(app: str, value: str) -> str:
    value = value.strip()
    if app == "sub2api":
        value = re.sub(r"[\u200b-\u200d\ufeff]", "", value).replace("＠", "@").replace("。", ".").replace("．", ".")
        user, _, domain = value.partition("@")
        if not (re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}", user)
                and not user.startswith(".") and not user.endswith(".") and ".." not in user
                and "." in domain and not domain.split(".")[-1].isdigit()
                and all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
                        for part in domain.split("."))):
            raise LoginError("请输入有效的邮箱地址，例如 name@example.com", field="username")
    if not value or len(value) > 200:
        raise LoginError("请输入用户名或邮箱（最多 200 个字符）", field="username")
    return value


def _relay_login_error(status: int, message: str) -> LoginError:
    if re.search(r"LoginRequest\.Email|invalid email (address|format)|validation for 'Email'", message, re.I):
        return LoginError("站点未接受该邮箱，请检查邮箱格式", field="username")
    if status in (404, 405):
        return LoginError("未找到登录接口，请检查站点地址及中转类型", field="base_url")
    if status == 429:
        return LoginError("登录请求过于频繁，请稍后再试")
    if status == 401 or re.search(r"password|invalid credentials|密码|账号或邮箱", message, re.I):
        return LoginError("账号或密码不正确，请重新输入", field="password")
    if re.search(r"turnstile|captcha|人机|验证码", message, re.I):
        return LoginError("站点要求人机验证，请使用 API Key 或手动凭据")
    return LoginError(f"站点拒绝登录（HTTP {status}），请检查账号和登录方式")


def _relay_json(response: httpx.Response) -> tuple[Any, str]:
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        message = str(body.get("message") or body.get("msg") or "")
    else:
        message = ""
    return body, message


def _relay_success(body: Any, response: httpx.Response) -> bool:
    if not 200 <= response.status_code < 300:
        return False
    if not isinstance(body, dict):
        return False
    if "success" in body:
        return bool(body.get("success"))
    code = body.get("code")
    if code is not None:
        return code in (0, "0", 200, "200")
    return True


def _newapi_encrypt_password(password: str, base_url: str, headers: dict[str, str]) -> dict[str, Any]:
    key_resp = _request("GET", base_url + "/api/user/login/encryption-key", headers=headers, relay=True)
    key_body = _json_of(key_resp)
    data = key_body.get("data") if isinstance(key_body, dict) else None
    if not isinstance(data, dict):
        raise LoginError("站点启用了密码加密登录，但未能获取加密公钥")
    kid = _text_of(data.get("kid"))
    public_pem = _text_of(data.get("public_key"))
    if not kid or not public_pem:
        raise LoginError("站点返回的登录加密公钥不完整")
    try:
        pem = public_pem
        if "BEGIN PUBLIC KEY" not in pem:
            pem = "-----BEGIN PUBLIC KEY-----\n" + pem + "\n-----END PUBLIC KEY-----\n"
        public_key = serialization.load_pem_public_key(pem.encode("utf-8"))
        if not isinstance(public_key, rsa.RSAPublicKey):
            raise ValueError("not RSA")
        plaintext = password.encode("utf-8")
        max_len = public_key.key_size // 8 - 66
        b64 = lambda raw: base64.b64encode(raw).decode("ascii")
        if len(plaintext) <= max_len:
            encrypted = b64(
                public_key.encrypt(
                    plaintext,
                    padding.OAEP(
                        mgf=padding.MGF1(algorithm=hashes.SHA256()),
                        algorithm=hashes.SHA256(),
                        label=None,
                    ),
                )
            )
        else:
            secret = os.urandom(32)
            nonce = os.urandom(12)
            wrapped = public_key.encrypt(
                secret,
                padding.OAEP(
                    mgf=padding.MGF1(algorithm=hashes.SHA256()),
                    algorithm=hashes.SHA256(),
                    label=b"password-v2",
                ),
            )
            ciphertext = AESGCM(secret).encrypt(
                nonce, plaintext, f"password-v2:{kid}".encode("utf-8")
            )
            encrypted = ".".join(["v2", b64(wrapped), b64(nonce), b64(ciphertext)])
    except LoginError:
        raise
    except Exception:
        raise LoginError("密码加密失败，请确认站点版本兼容或使用手动凭据") from None
    return {"password_encrypted": encrypted, "encryption_key_id": kid}


def _login_newapi(base_url: str, username: str, password: str) -> tuple[dict[str, Any], dict[str, Any], str]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": RELAY_UA,
    }
    try:
        status_resp = _request("GET", base_url + "/api/status", headers=headers, relay=True)
    except httpx.HTTPError as exc:
        raise LoginError(f"无法连接站点（{type(exc).__name__}）", status_code=502) from None
    status_body, _ = _relay_json(status_resp)
    if not 200 <= status_resp.status_code < 300:
        raise LoginError(
            f"站点状态接口返回异常（HTTP {status_resp.status_code}），请确认是 New API 站点"
        )
    status_data = status_body.get("data") if isinstance(status_body, dict) and isinstance(status_body.get("data"), dict) else status_body
    if not isinstance(status_data, dict):
        status_data = {}
    if status_data.get("password_login_enabled") is False:
        raise LoginError("该站点未开放密码登录，请使用手动凭据")
    if status_data.get("turnstile_check") is True:
        raise LoginError("该站点开启了 Turnstile 人机校验，请使用手动 Cookie/Token 凭据")
    payload: dict[str, Any] = {"username": username}
    if status_data.get("password_login_encryption_enabled") is True:
        payload.update(_newapi_encrypt_password(password, base_url, headers))
    else:
        payload["password"] = password
    try:
        login_resp = _request("POST", base_url + "/api/user/login", headers=headers, json_body=payload, relay=True)
    except httpx.HTTPError as exc:
        raise LoginError(f"登录请求失败（{type(exc).__name__}）", status_code=502) from None
    body, message = _relay_json(login_resp)
    if not _relay_success(body, login_resp):
        raise _relay_login_error(login_resp.status_code, message)
    data = body.get("data") if isinstance(body, dict) else {}
    if not isinstance(data, dict):
        data = {}
    if data.get("require_2fa") is True:
        raise LoginError("该账号启用了两步验证（2FA），暂不支持自动登录，请使用手动凭据")
    user = data.get("user") if isinstance(data.get("user"), dict) else data
    user_id = _text_of(user.get("id")) or _text_of(data.get("id"))
    if not user_id:
        raise LoginError("登录成功但未返回用户 ID")
    access_token = (
        _text_of(data.get("access_token"))
        or _text_of(data.get("token"))
        or _text_of(data.get("accessToken"))
    )
    cookie = _relay_cookie(login_resp)
    if not access_token and not cookie:
        raise LoginError("登录成功但未获得会话凭据（站点可能要求验证码或浏览器验证）")
    nickname = (
        _text_of(user.get("display_name"))
        or _text_of(user.get("username"))
        or _text_of(user.get("name"))
    )
    email = _text_of(user.get("email"))
    base_host = urlsplit(base_url).hostname or ""
    credential: dict[str, Any] = {
        "base_url": base_url,
        "cookie": cookie,
        "token": access_token,
        "user_id": user_id,
        "headers": {},
    }
    profile: dict[str, Any] = {"base_url": base_url, "uid": user_id, "site": base_host}
    if type(user.get("quota")) in (float, int):
        profile["quota"] = user["quota"]
    if type(status_data.get("quota_per_unit")) in (float, int) and status_data["quota_per_unit"] > 0:
        profile["quota_per_unit"] = status_data["quota_per_unit"]
    if nickname:
        profile["nickname"] = nickname
        profile["username"] = nickname
    if email:
        profile["email"] = email
    return credential, profile, nickname or email or username


def _login_sub2api(base_url: str, username: str, password: str) -> tuple[dict[str, Any], dict[str, Any], str]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": RELAY_UA,
    }
    try:
        response = _request(
            "POST",
            base_url + "/api/v1/auth/login",
            relay=True,
            headers=headers,
            json_body={"email": username, "password": password},
        )
    except httpx.HTTPError as exc:
        raise LoginError(f"无法连接站点（{type(exc).__name__}）", status_code=502) from None
    body, message = _relay_json(response)
    if not isinstance(body, dict):
        raise LoginError(f"站点返回异常（HTTP {response.status_code}），请确认是 Sub2API 站点", field="base_url")
    if not _relay_success(body, response):
        raise _relay_login_error(response.status_code, message)
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    if data.get("requires_2fa") or data.get("requires2fa"):
        raise LoginError("该账号启用了二次验证（2FA），暂不支持自动登录，请使用手动 Token")
    access_token = _text_of(data.get("access_token")) or _text_of(data.get("accessToken"))
    if not access_token:
        raise LoginError("登录成功但未返回 access_token")
    refresh_token = _text_of(data.get("refresh_token")) or _text_of(data.get("refreshToken"))
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    user_id = (
        _text_of(user.get("id"))
        or _text_of(user.get("user_id"))
        or _text_of(data.get("user_id"))
        or _text_of(data.get("id"))
    )
    email = _text_of(user.get("email")) or username
    nickname = _text_of(user.get("username")) or _text_of(user.get("name")) or email
    credential: dict[str, Any] = {
        "base_url": base_url,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "user_id": user_id,
        "email": email,
        "headers": {},
    }
    profile: dict[str, Any] = {
        "base_url": base_url,
        "site": urlsplit(base_url).hostname or "",
        "nickname": nickname,
        "username": nickname,
        "email": email,
    }
    if user_id:
        profile["uid"] = user_id
    if type(user.get("balance")) in (float, int):
        profile["balance"] = user["balance"]
    return credential, profile, nickname or email


def _relay_factor(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"[x×]?\s*(\d+(?:\.\d+)?)\s*(?:[x×倍]|credits?)?", value.strip(), re.I)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _key_factor(item: dict[str, Any], groups: dict[str, Any] | None = None) -> float | None:
    for key in ("rate_multiplier", "rateMultiplier", "multiplier", "price_factor", "priceFactor", "ratio"):
        value = _relay_factor(item.get(key))
        if value is not None:
            return value
    group = item.get("group")
    if isinstance(group, dict):
        for key in ("ratio", "rate_multiplier", "rateMultiplier", "multiplier", "price_factor", "priceFactor"):
            value = _relay_factor(group.get(key))
            if value is not None:
                return value
    elif isinstance(group, str) and isinstance(groups, dict):
        entry = groups.get(group)
        if isinstance(entry, dict):
            return _key_factor(entry)
        return _relay_factor(entry)
    return None


def _active_key(item: dict[str, Any]) -> bool:
    if str(item.get("status", 1)).lower() not in ("active", "1", "true", "enabled"):
        return False
    group = item.get("group")
    if isinstance(group, dict) and group.get("status") in ("disabled", "inactive", "expired"):
        return False
    _, expires = providers.normalize_expiry(item.get("expires_at") or item.get("expired_time"))
    if expires and expires <= time.time():
        return False
    quota = _relay_factor(item.get("quota"))
    if quota and (_relay_factor(item.get("quota_used")) or 0) >= quota:
        return False
    return not (item.get("unlimited_quota") is False and _relay_factor(item.get("remain_quota")) == 0)


def _refresh_sub2api(base: str, credential: dict[str, Any]) -> None:
    response = _request("POST", base + "/api/v1/auth/refresh", headers={"User-Agent": RELAY_UA}, relay=True,
                        json_body={"refresh_token": credential["refresh_token"]})
    body = _json_of(response)
    data = body.get("data") if _relay_success(body, response) else None
    if not isinstance(data, dict) or not data.get("access_token"):
        raise LoginError("Sub2API 登录已失效，请重新登录")
    credential["access_token"] = data["access_token"]
    if data.get("refresh_token"):
        credential["refresh_token"] = data["refresh_token"]


def _fetch_relay_keys(app: str, base_url: str, credential: dict[str, Any]) -> list[dict[str, Any]]:
    """Read all pages before replacing bindings. An upstream error is not an empty list."""
    if app == "voapi":
        raise LoginError("VoAPI v2 暂不支持自动同步 Key，请直接绑定 API Key")
    sub = app == "sub2api"
    label = "Sub2API" if sub else providers._relay_variant_spec(app)["label"]
    headers = providers._sub2api_headers(credential) if sub else providers._newapi_headers(credential, app)
    headers["User-Agent"] = RELAY_UA
    refreshed = False

    def request(path: str, payload: dict | None = None) -> Any:
        nonlocal refreshed

        def send():
            return _request("GET" if payload is None else "POST", base_url + path, headers=headers, json_body=payload, relay=True)

        try:
            resp = send()
            if resp.status_code == 401 and sub and not refreshed and credential.get("refresh_token"):
                _refresh_sub2api(base_url, credential)
                refreshed = True
                headers["Authorization"] = "Bearer " + credential["access_token"]
                resp = send()
        except httpx.HTTPError as exc:
            raise LoginError(f"同步 {label} Key 失败（{type(exc).__name__}），请稍后重试", status_code=502) from None
        body = _json_of(resp)
        if resp.status_code == 401:
            raise LoginError(f"{label} 登录已失效，请重新登录")
        if not _relay_success(body, resp) or "data" not in body:
            raise LoginError(f"{label} 未能返回 Key 数据（HTTP {resp.status_code}），请检查站点和读取权限",
                             status_code=resp.status_code if resp.status_code in (404, 405) else 502)
        return body["data"]

    items: dict[str, dict[str, Any]] = {}
    for page in range(1, 101):
        path = f"/api/v1/keys?page={page}&page_size=100" if sub else f"/api/token/?p={page}&page_size=100"
        data = request(path)
        rows = data.get("items", data.get("data")) if isinstance(data, dict) else data
        if not isinstance(rows, list) or any(not isinstance(r, dict) or not r.get("id") for r in rows):
            raise LoginError(f"{label} 返回的 Key 列表格式无效")
        before = len(items)
        items.update((str(r["id"]), r) for r in rows)
        if not isinstance(data, dict):
            break
        try:
            total, pages = int(data.get("total") or 0), int(data.get("pages") or 0)
        except (TypeError, ValueError):
            raise LoginError(f"{label} 返回的分页信息无效") from None
        if (total and len(items) >= total) or (not total and page >= pages):
            break
        if len(items) == before or (pages and page >= pages):
            raise LoginError(f"{label} 未返回完整的 Key 列表，请重新同步")
    else:
        raise LoginError("Key 列表超过 100 页，未更新绑定")

    active = {kid: item for kid, item in items.items() if _active_key(item)}
    if not active:
        return []
    try:
        groups = request("/api/v1/groups/rates" if sub else "/api/user/self/groups")
    except LoginError:
        groups = None  # A site may not expose account-specific rates.
    groups = groups if isinstance(groups, dict) else {}
    secrets_by_id = {}
    if not sub:
        ids = list(active)
        if not all(kid.isdecimal() for kid in ids):
            raise LoginError("New API 令牌 ID 无效")
        for start in range(0, len(ids), 100):
            batch = ids[start:start + 100]
            try:
                data = request("/api/token/batch/keys", {"ids": list(map(int, batch))})
                if isinstance(data, dict) and isinstance(data.get("keys"), dict):
                    secrets_by_id.update(data["keys"])
            except LoginError as exc:
                if exc.status_code not in (404, 405):
                    raise
            for kid in batch:
                if not secrets_by_id.get(kid):
                    data = request(f"/api/token/{kid}/key", {})
                    secrets_by_id[kid] = data.get("key") if isinstance(data, dict) else None
    keys = []
    for kid, item in active.items():
        key = _text_of(item.get("key") if sub else secrets_by_id[kid])
        if not key or not key.isascii() or re.search(r"[\s*]|\.\.\.", key):
            raise LoginError(f"{label} 未提供完整的 Key，请检查读取权限或手动添加")
        if not sub and not key.startswith("sk-"):
            key = "sk-" + key
        group = item.get("group")
        info = group if isinstance(group, dict) else {}
        group_name = _text_of(info.get("name") or group)
        rate = _relay_factor(groups.get(str(item.get("group_id") or info.get("id")))) if sub else None
        keys.append({
            "id": f"{app}-{kid}", "key": key,
            "name": (_text_of(item.get("name")) or group_name or f"Key {len(keys) + 1}")[:60],
            "group": group_name, "platform": _text_of(info.get("platform")),
            "multiplier": rate if rate is not None else _key_factor(item, groups),
        })
    return keys


def apply_relay_keys(credential: dict[str, Any], keys: list[dict[str, Any]],
                     key_ids: list[str] | None = None, active_id: str | None = None) -> None:
    available = {str(item["id"]): item for item in keys if isinstance(item, dict) and item.get("key")}
    if key_ids is None:
        key_ids = credential.get("bound_key_ids") or []
        if not key_ids and credential.get("api_key"):
            key_ids = [k["id"] for k in keys if k.get("key") == credential["api_key"]]
    bound = list(dict.fromkeys(str(k) for k in key_ids if str(k) in available)) or list(available)[:1]
    preferred = str(credential.get("active_key_id") or "") or None
    if active_id is not None and str(active_id) in bound:
        chosen = str(active_id)
    else:
        chosen = relay_util.cheapest_active_id(keys, bound, preferred=preferred)
    current = available.get(chosen or "", {})
    credential.update(relay_keys=keys, bound_key_ids=bound, active_key_id=chosen,
                      api_key=current.get("key", ""), key_multiplier=current.get("multiplier"))


def _sync_keys(app: str, credential: dict[str, Any]) -> None:
    try:
        keys = _fetch_relay_keys(app, credential["base_url"], credential)
    except LoginError as exc:
        credential["key_sync_error"] = exc.message
        raise
    credential.pop("key_sync_error", None)
    known = {item["key"] for item in keys}
    keys.extend(k for k in credential.get("relay_keys", []) if k["id"].startswith("manual-") and k["key"] not in known)
    apply_relay_keys(credential, keys)


_relay_locks = [threading.RLock() for _ in range(32)]


def relay_lock(account_id: int):
    return _relay_locks[account_id % len(_relay_locks)]


def sync_relay_keys(account_id: int, *, initial: bool = False) -> dict[str, Any]:
    """Internal only: the returned credential must never be serialized to the client."""
    with relay_lock(account_id):
        secret = db.get_account_secret(account_id)
        if not secret:
            raise LoginError("账户不存在", status_code=404)
        app, credential = secret["app"], secret["credential"]
        if app not in db.RELAY_APPS or not db.relay_has_session(app, credential):
            raise LoginError("请先使用账号密码登录中转站")
        if initial and (credential.get("api_key") or "relay_keys" in credential or credential.get("key_sync_error")):
            return credential
        token = _LOGIN_PROXY.set(_login_proxy_for(app, secret["profile"]))
        try:
            _sync_keys(app, credential)
        finally:
            _LOGIN_PROXY.reset(token)
            # Keep rotated refresh tokens even if a later page fails.
            db.update_account(account_id, credential=credential)
        return credential


def _relay_cookie(response: httpx.Response) -> str:
    try:
        return "; ".join(f"{key}={value}" for key, value in response.cookies.items())
    except Exception:
        return ""


def relay_login(app: str, base_url: str, username: str, password: str, *, proxy_id: str | None = None) -> dict[str, Any]:
    if app not in db.RELAY_APPS:
        raise LoginError("该应用不需要中转站登录")
    username = _relay_username(app, username)
    if not password.strip() or len(password) > 500:
        raise LoginError("请输入密码（最多 500 个字符）", field="password")
    route = {"proxy_id": proxy_id.strip()} if proxy_id and proxy_id.strip() else {}
    base = _normalize_relay_base(base_url, _login_proxy_for(app, route))
    # Before authentication the relay UID is unknown. Never send a possible
    # re-login directly if a saved account on this site requires a proxy.
    if not route:
        for saved in db.list_accounts(reviewer=True):
            previous = saved.get("profile") or {}
            if (saved["app"] == app and previous.get("base_url") == base
                    and db.proxy_required(app, previous)):
                raise LoginError("该站点已绑定代理，请选择代理节点", field="proxy_id")
    token = _with_login_proxy(app, route)
    try:
        if app in db.NEWAPI_FAMILY_APPS:
            credential, profile, fallback = _login_newapi(base, username.strip(), password)
        elif app == "voapi":
            raise LoginError("VoAPI v2 请通过 API Key 或 JSON 凭据（含会话 JWT token）添加")
        else:
            credential, profile, fallback = _login_sub2api(base, username.strip(), password)
        profile.update(route)
        for existing in db.list_accounts():
            if _same_account(existing, app, profile):
                if applicant.get():
                    raise LoginError("该账户已存在",status_code=409)
                old = db.get_account_secret(existing["id"])
                if old:
                    for field in ("relay_keys", "bound_key_ids", "active_key_id", "api_key", "key_multiplier"):
                        if field in old["credential"]:
                            credential[field] = old["credential"][field]
                break
        try:
            _sync_keys(app, credential)
        except LoginError:
            pass  # The login succeeded. Expose the sync error separately and allow retry.
        account, created = _store_account(app, credential, profile, fallback)
    finally:
        _LOGIN_PROXY.reset(token)
    return {
        "id": "",
        "app": app,
        "status": "success",
        "mode": "relay",
        "message": "已更新凭据" if not created else "已导入账户",
        "expires_in": 0,
        "account": account,
        "updated": not created,
        "keys": (account or {}).get("keys") or [],
    }
