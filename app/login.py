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

from . import db, providers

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


class LoginError(Exception):
    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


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


def _store_account(
    app: str, credential: dict[str, Any], profile: dict[str, Any], fallback_name: str
) -> tuple[dict[str, Any], bool]:
    accounts = db.list_accounts()
    uid = profile.get("uid")
    if uid:
        for account in accounts:
            if account["app"] == app and str((account.get("profile") or {}).get("uid") or "") == str(uid):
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
    account_id = db.create_account(app, name, credential, profile)
    return db.get_account(account_id), True


# ---------------------------------------------------------------------------
# 通用请求工具
# ---------------------------------------------------------------------------


def _login_proxy_for(app: str, profile: dict[str, Any] | None = None) -> str | None:
    try:
        proxies = db.resolve_proxies(db.load_settings(), app, profile)
    except Exception:
        return db.LOCAL_PROXY if db.is_international(app, profile) else None
    return proxies[0] if proxies else None


def _with_login_proxy(app: str):
    return _LOGIN_PROXY.set(_login_proxy_for(app))


def _request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    timeout: float = 15.0,
) -> httpx.Response:
    kwargs: dict[str, Any] = {}
    if json_body is not None:
        kwargs["json"] = json_body
    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(timeout, connect=min(8.0, timeout)),
        "follow_redirects": True,
        "trust_env": False,
    }
    proxy = _LOGIN_PROXY.get()
    if proxy:
        client_kwargs["proxy"] = proxy
    with httpx.Client(**client_kwargs) as client:
        return client.request(method, url, headers=headers or {}, **kwargs)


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


def start_login(app: str) -> dict[str, Any]:
    token = _with_login_proxy(app)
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
        else:
            raise LoginError("不支持的应用")
    finally:
        _LOGIN_PROXY.reset(token)
    now = time.time()
    login_id = secrets.token_urlsafe(18)
    session = {
        "id": login_id,
        "app": app,
        "status": "pending",
        "mode": mode,
        "auth_url": auth_url,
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
        if app in ("trae", "trae_global"):
            return _public_session(session)
        if now >= session["expires_at"]:
            session["status"] = "error"
            session["message"] = "授权已超时，请重新发起登录"
            session["finished_at"] = now
            return _public_session(session)
        session["polling"] = True
        secret = dict(session["secret"])

    result: dict[str, Any] | None = None
    error_message: str | None = None
    token = _with_login_proxy(app)
    try:
        if app in ("workbuddy", "workbuddy_ai", "codebuddy_ai"):
            result = _poll_workbuddy(app, secret)
            fallback_name = "WorkBuddy 用户"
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
                account, created = _store_account(
                    app,
                    result["credential"],
                    result["profile"],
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


def submit_trae_callback(login_id: str, callback_url: str) -> dict[str, Any]:
    with _LOCK:
        _prune_locked(time.time())
        session = _SESSIONS.get(login_id)
        if session is None:
            raise LoginError("登录会话不存在或已过期，请重新发起", status_code=404)
        if session["app"] not in ("trae", "trae_global"):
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

    token = _with_login_proxy(app)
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


def _normalize_relay_base(value: str) -> str:
    base = (value or "").strip()
    if not base:
        raise LoginError("请填写站点地址")
    if not re.match(r"^https?://", base, re.IGNORECASE):
        base = "https://" + base
    parsed = urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise LoginError("站点地址格式无效")
    return base.rstrip("/")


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
    key_resp = _request("GET", base_url + "/api/user/login/encryption-key", headers=headers)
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
        status_resp = _request("GET", base_url + "/api/status", headers=headers)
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
        login_resp = _request("POST", base_url + "/api/user/login", headers=headers, json_body=payload)
    except httpx.HTTPError as exc:
        raise LoginError(f"登录请求失败（{type(exc).__name__}）", status_code=502) from None
    body, message = _relay_json(login_resp)
    if not _relay_success(body, login_resp):
        raise LoginError(message or f"登录失败（HTTP {login_resp.status_code}）")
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
            headers=headers,
            json_body={"email": username, "password": password},
        )
    except httpx.HTTPError as exc:
        raise LoginError(f"无法连接站点（{type(exc).__name__}）", status_code=502) from None
    body, message = _relay_json(response)
    if not isinstance(body, dict):
        raise LoginError(f"站点返回异常（HTTP {response.status_code}），请确认是 Sub2API 站点")
    code = body.get("code")
    ok = (code in (0, "0", 200, "200") if code is not None else True) and 200 <= response.status_code < 300
    if not ok:
        raise LoginError(message or f"登录失败（HTTP {response.status_code}）")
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


def _fetch_relay_keys(app: str, base_url: str, credential: dict[str, Any]) -> list[dict[str, Any]]:
    """Fetch every active API key available to the logged-in relay account."""
    if app == "newapi":
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": RELAY_UA,
        }
        if credential.get("cookie"):
            headers["Cookie"] = str(credential["cookie"])
        if credential.get("token"):
            headers["Authorization"] = "Bearer " + str(credential["token"])
        if credential.get("user_id"):
            headers["New-Api-User"] = str(credential["user_id"])
        headers.update(credential.get("headers") or {})
        try:
            resp = _request("GET", base_url + "/api/token/?p=0&size=100", headers=headers)
            body = _json_of(resp)
        except httpx.HTTPError:
            return []
        if not isinstance(body, dict):
            return []
        data = body.get("data")
        if isinstance(data, dict):
            items = data.get("items") or data.get("data") or []
        else:
            items = data if isinstance(data, list) else []
        if not isinstance(items, list):
            return []
        groups: dict[str, Any] = {}
        try:
            group_resp = _request("GET", base_url + "/api/user/self/groups", headers=headers)
            group_body = _json_of(group_resp)
            if isinstance(group_body, dict) and isinstance(group_body.get("data"), dict):
                groups = group_body["data"]
        except httpx.HTTPError:
            pass
        keys: list[dict[str, Any]] = []
        for item in items[:80]:
            if not isinstance(item, dict):
                continue
            status = item.get("status", 1)
            if str(status).lower() not in ("1", "true", "active", "enabled"):
                continue
            token_id = item.get("id")
            if token_id is None:
                continue
            key = ""
            try:
                key_resp = _request("POST", base_url + f"/api/token/{token_id}/key", headers=headers, json_body={})
                key_body = _json_of(key_resp)
                key_data = key_body.get("data") if isinstance(key_body, dict) else {}
                key = str(key_data.get("key") or "").strip() if isinstance(key_data, dict) else ""
            except httpx.HTTPError:
                continue
            if not key:
                continue
            if not key.startswith("sk-"):
                key = "sk-" + key
            group = item.get("group") if isinstance(item.get("group"), str) else ""
            keys.append({
                "id": f"newapi-{token_id}",
                "name": str(item.get("name") or group or f"Key {len(keys) + 1}").strip()[:60],
                "key": key,
                "group": group,
                "multiplier": _key_factor(item, groups),
            })
        return keys

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": RELAY_UA,
        "Authorization": "Bearer " + str(credential.get("access_token") or ""),
    }
    headers.update(credential.get("headers") or {})
    try:
        response = _request("GET", base_url + "/api/v1/api-keys?page=1&page_size=100", headers=headers)
        body = _json_of(response)
    except httpx.HTTPError:
        return []
    if not isinstance(body, dict):
        return []
    data = body.get("data")
    if isinstance(data, dict):
        items = data.get("items") or data.get("data") or []
    else:
        items = data if isinstance(data, list) else []
    if not isinstance(items, list):
        return []
    keys = []
    for item in items[:100]:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "active").lower()
        if status not in ("active", "1", "true", "enabled"):
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        group = item.get("group")
        group_name = group.get("name") if isinstance(group, dict) else group if isinstance(group, str) else ""
        keys.append({
            "id": f"sub2api-{item.get('id', len(keys) + 1)}",
            "name": str(item.get("name") or group_name or f"Key {len(keys) + 1}").strip()[:60],
            "key": key,
            "group": group_name if isinstance(group_name, str) else "",
            "multiplier": _key_factor(item),
        })
    return keys


def _relay_cookie(response: httpx.Response) -> str:
    try:
        return "; ".join(f"{key}={value}" for key, value in response.cookies.items())
    except Exception:
        return ""


def relay_login(app: str, base_url: str, username: str, password: str) -> dict[str, Any]:
    if app not in ("newapi", "sub2api"):
        raise LoginError("该应用不需要中转站登录")
    if not (username or "").strip() or not password:
        raise LoginError("请填写账号和密码")
    base = _normalize_relay_base(base_url)
    token = _LOGIN_PROXY.set(_login_proxy_for(app, {"base_url": base}))
    try:
        if app == "newapi":
            credential, profile, fallback = _login_newapi(base, username.strip(), password)
        else:
            credential, profile, fallback = _login_sub2api(base, username.strip(), password)
        keys = _fetch_relay_keys(app, base, credential)
        if keys:
            existing_credential: dict[str, Any] = {}
            if profile.get("uid"):
                for existing in db.list_accounts():
                    if (
                        existing["app"] == app
                        and str((existing.get("profile") or {}).get("uid") or "") == str(profile.get("uid"))
                    ):
                        existing_secret = db.get_account_secret(existing["id"])
                        if existing_secret:
                            existing_credential = existing_secret.get("credential") or {}
                        break
            valid_ids = {str(item["id"]) for item in keys}
            bound = [
                str(item) for item in (existing_credential.get("bound_key_ids") or [])
                if str(item) in valid_ids
            ]
            if not bound:
                bound = [keys[0]["id"]]
            previous_active = str(existing_credential.get("active_key_id") or "")
            active = previous_active if previous_active in bound else bound[0]
            active_entry = next((item for item in keys if item["id"] == active), keys[0])
            credential["relay_keys"] = keys
            credential["bound_key_ids"] = bound
            credential["active_key_id"] = active
            credential["api_key"] = active_entry["key"]
            credential["key_multiplier"] = active_entry.get("multiplier")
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
