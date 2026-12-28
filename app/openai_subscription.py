"""OpenAI ChatGPT/Codex subscription OAuth helpers.

Only the fixed OpenAI OAuth client is used. Tokens are opaque secrets to every
other module and must be stored through the official OpenAI vault (db.py).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from . import relay_http

CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
AUTHORIZE_URL = "https://auth.openai.com/oauth/authorize"
TOKEN_URL = "https://auth.openai.com/oauth/token"
REDIRECT_URI = "http://localhost:1455/auth/callback"
SCOPES = "openid profile email offline_access"
REFRESH_SCOPES = "openid profile email"
CODEX_ORIGIN = "https://chatgpt.com/backend-api/codex"
CLIENT_VERSION = "0.180.0"
ORIGINATOR = "codex_cli_rs"
USER_AGENT = f"{ORIGINATOR}/{CLIENT_VERSION} (Ubuntu 22.4.0; x86_64) xterm-256color"
SESSION_SECONDS = 600
REFRESH_SKEW_SECONDS = 300
MAX_TOKEN_LENGTH = 32768
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/=-]+$")
_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9._:-]{1,256}$")
_AUTH_CLAIM = "https://api.openai.com/auth"


class SubscriptionError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        code: str = "upstream_error",
        field: str | None = None,
        upstream_code: str = "",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.field = field
        self.upstream_code = upstream_code


class _JsonRequest(dict):
    """Marker for OAuth token calls that use JSON instead of form encoding."""


def start_auth() -> tuple[str, dict[str, str]]:
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "id_token_add_organizations": "true",
        "codex_cli_simplified_flow": "true",
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}", {
        "state": state,
        "verifier": verifier,
        "redirect_uri": REDIRECT_URI,
    }


def parse_callback(raw: str, expected_state: str) -> dict[str, str]:
    text = str(raw or "").strip()
    if not text:
        raise SubscriptionError("请粘贴授权完成后的回调链接或授权码", status_code=400, code="invalid_callback")
    if len(text) > 8192 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise SubscriptionError("回调链接格式无效", status_code=400, code="invalid_callback")
    code = ""
    state = ""
    if "://" in text or "?" in text or "#" in text or "code=" in text:
        if "://" in text:
            try:
                parsed = urlsplit(text)
            except ValueError:
                raise SubscriptionError("回调链接格式无效", status_code=400, code="invalid_callback") from None
            query = parsed.query
            if parsed.fragment and "code=" in parsed.fragment:
                query = parsed.fragment
            params = parse_qs(query, keep_blank_values=True)
            code = (params.get("code") or [""])[0].strip()
            state = (params.get("state") or [""])[0].strip()
        else:
            query = text.split("?", 1)[1] if "?" in text else text
            query = query.split("#", 1)[0]
            params = parse_qs(query, keep_blank_values=True)
            code = (params.get("code") or [""])[0].strip()
            state = (params.get("state") or [""])[0].strip()
    else:
        code = text
    if not code:
        raise SubscriptionError("回调链接中没有授权码", status_code=400, code="invalid_callback")
    if len(code) > 4096 or not _TOKEN_RE.fullmatch(code):
        raise SubscriptionError("授权码格式无效", status_code=400, code="invalid_callback")
    if state and expected_state and not secrets.compare_digest(state, expected_state):
        raise SubscriptionError("回调链接与当前登录会话不匹配，请重新发起登录", status_code=400, code="state_mismatch")
    return {"code": code, "state": state}


def _token_string(value: Any, name: str = "token") -> str:
    if not isinstance(value, str):
        raise SubscriptionError(f"凭据缺少有效的 {name}", status_code=400, code="invalid_credential", field="credential")
    token = value.strip()
    if not token or len(token) > MAX_TOKEN_LENGTH or not _TOKEN_RE.fullmatch(token):
        raise SubscriptionError(f"凭据中的 {name} 格式无效", status_code=400, code="invalid_credential", field="credential")
    return token


def _decode_jwt(token: str) -> dict[str, Any] | None:
    try:
        parts = token.split(".")
        if len(parts) != 3 or any(not part for part in parts):
            return None
        payload = parts[1]
        padding = "=" * (-len(payload) % 4)
        raw = base64.urlsafe_b64decode(payload + padding)
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _auth_claims(*tokens: str) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for token in tokens:
        if not token:
            continue
        claims = _decode_jwt(token)
        if not claims:
            continue
        auth = claims.get(_AUTH_CLAIM)
        if isinstance(auth, dict):
            for key in (
                "chatgpt_account_id",
                "chatgpt_user_id",
                "chatgpt_plan_type",
                "user_id",
                "poid",
                "chatgpt_subscription_active_until",
            ):
                value = auth.get(key)
                if value not in (None, "") and key not in merged:
                    merged[key] = value
        for key in ("chatgpt_account_id", "chatgpt_user_id", "chatgpt_plan_type", "chatgpt_subscription_active_until"):
            value = claims.get(key)
            if value not in (None, "") and key not in merged:
                merged[key] = value
        for key in ("email", "sub", "exp"):
            value = claims.get(key)
            if value not in (None, "") and key not in merged:
                merged[key] = value
    return merged


def _first_text(claims: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = claims.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _subscription_until(value: Any) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
        if seconds > 1_000_000_000_000:
            seconds /= 1000
        if 0 < seconds < 4102444800:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"\d{10,16}", text):
            return _subscription_until(int(text))
        return text[:64]
    return ""


def _token_request(form: dict[str, str], proxy: str | None, timeout: float = 20.0) -> dict[str, Any]:
    as_json = isinstance(form, _JsonRequest)
    headers = {
        "Content-Type": "application/json" if as_json else "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "originator": ORIGINATOR,
    }
    kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(timeout, connect=min(timeout, 10.0)),
        "trust_env": False,
        "follow_redirects": False,
        "verify": True,
        "headers": headers,
        "event_hooks": relay_http.request_hooks(
            proxy, allowed_hosts={"auth.openai.com"}, validate_proxy_dns=False),
    }
    if proxy:
        kwargs["proxy"] = proxy
    try:
        with httpx.Client(**kwargs) as client:
            if as_json:
                resp = client.post(TOKEN_URL, json=dict(form))
            else:
                resp = client.post(TOKEN_URL, data=form)
    except httpx.HTTPError:
        raise SubscriptionError("无法连接 OpenAI 授权服务，请检查网络或代理", status_code=502, code="upstream_retryable") from None
    if resp.is_redirect:
        raise SubscriptionError("OpenAI 授权服务返回重定向，已拒绝跟随", status_code=502, code="upstream_error")
    if resp.status_code != 200:
        code = ""
        reason = ""
        try:
            body = resp.json()
            if isinstance(body, dict):
                err = body.get("error")
                if isinstance(err, dict):
                    code = str(err.get("code") or err.get("type") or "")
                elif isinstance(err, str):
                    code = err
                code = code or str(body.get("code") or "")
                reason = str(body.get("error_reason") or "")
        except Exception:
            pass
        safe_code = code if re.fullmatch(r"[a-z][a-z0-9_.-]{0,62}", code.lower()) else ""
        safe_reason = reason if re.fullmatch(r"[a-z][a-z0-9_.-]{0,62}", reason.lower()) else ""
        detail = safe_reason or safe_code
        if safe_code in ("refresh_token_expired", "refresh_token_reused", "refresh_token_invalidated") or detail in (
                "refresh_token_reused", "refresh_token_invalidated") or resp.status_code in (400, 401, 403):
            message = "OpenAI 授权已失效，请重新授权或重新导入凭据"
            if detail:
                message += f"（{detail}）"
            raise SubscriptionError(message, status_code=401, code="subscription_reauth_required",
                                    upstream_code=detail or safe_code)
        if resp.status_code == 429:
            raise SubscriptionError("OpenAI 授权服务限流，请稍后重试", status_code=429, code="upstream_throttled",
                                    upstream_code=detail or safe_code)
        raise SubscriptionError(f"OpenAI 授权服务返回 HTTP {resp.status_code}", status_code=502, code="upstream_error",
                                upstream_code=detail or safe_code)
    try:
        data = resp.json()
    except ValueError:
        raise SubscriptionError("OpenAI 授权服务返回了无效响应", status_code=502, code="upstream_error") from None
    if not isinstance(data, dict) or not isinstance(data.get("access_token"), str) or not data["access_token"].strip():
        raise SubscriptionError("OpenAI 授权服务未返回有效令牌", status_code=502, code="upstream_error")
    return data


_LOGIN_KEYS = ("login_email", "login_password", "totp_secret")
_TOTP_RE = re.compile(r"^[A-Z2-7]{16,64}$")


def _normalize_login_value(key: str, value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise SubscriptionError("ChatGPT 自动登录凭据格式无效", status_code=400,
                                code="invalid_credential", field="credential")
    text = value.strip() if key != "login_password" else value
    if not text:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise SubscriptionError("ChatGPT 自动登录凭据包含无效字符", status_code=400,
                                code="invalid_credential", field="credential")
    if key == "login_email":
        if len(text) > 254 or "@" not in text or any(ch.isspace() for ch in text):
            raise SubscriptionError("ChatGPT 登录邮箱格式无效", status_code=400,
                                    code="invalid_credential", field="credential")
        return text
    if key == "login_password":
        if len(text) > 1024:
            raise SubscriptionError("ChatGPT 登录密码过长", status_code=400,
                                    code="invalid_credential", field="credential")
        return text
    cleaned = "".join(ch for ch in text.upper() if ch not in " -")
    cleaned = cleaned.rstrip("=")
    if not _TOTP_RE.fullmatch(cleaned):
        raise SubscriptionError("ChatGPT TOTP 密钥格式无效", status_code=400,
                                code="invalid_credential", field="credential")
    return cleaned


def validate_login_fields(fields: dict[str, Any]) -> dict[str, str]:
    """Validate optional ChatGPT browser login material before vault encryption."""
    result: dict[str, str] = {}
    for key in _LOGIN_KEYS:
        if key in fields:
            result[key] = _normalize_login_value(key, fields.get(key))
    return result


def _login_fields_from_json(value: dict[str, Any], tokens: dict[str, Any]) -> dict[str, str]:
    raw: dict[str, Any] = {}
    direct_aliases = {
        "login_email": ("login_email", "loginEmail", "chatgpt_login_email"),
        "login_password": ("login_password", "loginPassword", "chatgpt_login_password"),
        "totp_secret": ("totp_secret", "totpSecret", "totp", "chatgpt_totp_secret", "two_factor_secret"),
    }
    for key, aliases in direct_aliases.items():
        for source in (value, tokens):
            for alias in aliases:
                candidate = source.get(alias) if isinstance(source, dict) else None
                if isinstance(candidate, str) and candidate.strip():
                    raw[key] = candidate
                    break
            if key in raw:
                break
    for container in ("chatgpt_login", "browser_login", "login", "chatgptLogin", "browserLogin"):
        nested = value.get(container)
        if not isinstance(nested, dict):
            continue
        for key, aliases in {
            "login_email": ("email", "login_email", "username"),
            "login_password": ("password", "login_password"),
            "totp_secret": ("totp_secret", "totp", "secret", "two_factor_secret"),
        }.items():
            if key in raw:
                continue
            for alias in aliases:
                candidate = nested.get(alias)
                if isinstance(candidate, str) and candidate.strip():
                    raw[key] = candidate
                    break
    return validate_login_fields(raw)


def _bundle_from_response(
    data: dict[str, Any],
    *,
    previous: dict[str, Any] | None = None,
    allow_previous_expiry: bool = False,
) -> dict[str, Any]:
    previous = previous if isinstance(previous, dict) else {}
    access_token = _token_string(data.get("access_token"), "access_token")
    refresh_token = ""
    raw_refresh = data.get("refresh_token")
    if isinstance(raw_refresh, str) and raw_refresh.strip():
        refresh_token = _token_string(raw_refresh, "refresh_token")
    elif previous.get("refresh_token"):
        refresh_token = _token_string(previous.get("refresh_token"), "refresh_token")
    id_token = ""
    raw_id = data.get("id_token")
    if isinstance(raw_id, str) and raw_id.strip():
        id_token = _token_string(raw_id, "id_token")
    elif previous.get("id_token"):
        id_token = _token_string(previous.get("id_token"), "id_token")
    claims = _auth_claims(id_token, access_token)
    access_claims = _decode_jwt(access_token) or {}
    previous_account = str(previous.get("account_id") or "").strip()
    account_id = _first_text(claims, "chatgpt_account_id") or previous_account
    if not account_id:
        raise SubscriptionError("OpenAI 凭据缺少 ChatGPT 账号信息", status_code=400, code="invalid_credential", field="credential")
    if not _ACCOUNT_RE.fullmatch(account_id):
        raise SubscriptionError("OpenAI 账号标识格式无效", status_code=400, code="invalid_credential", field="credential")
    if previous_account and account_id != previous_account:
        raise SubscriptionError("刷新后的 OpenAI 账号与当前账户不一致", status_code=400, code="account_mismatch", field="credential")
    now = int(time.time())
    expires_at = 0
    try:
        expires_in = data.get("expires_in")
        if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool) and expires_in > 0:
            expires_at = now + int(expires_in)
    except Exception:
        expires_at = 0
    exp = access_claims.get("exp")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > 0:
        exp_int = int(exp)
        if not expires_at or exp_int < expires_at + 60:
            expires_at = exp_int
    if not expires_at and allow_previous_expiry and isinstance(previous.get("expires_at"), (int, float)):
        expires_at = int(previous["expires_at"])
    if not expires_at:
        expires_at = now + 3600
    user_id = _first_text(claims, "chatgpt_user_id", "user_id", "sub") or str(previous.get("user_id") or "")
    email = _first_text(claims, "email") or str(previous.get("email") or "")
    plan_type = _first_text(claims, "chatgpt_plan_type") or str(previous.get("plan_type") or "")
    subscription_until = _subscription_until(claims.get("chatgpt_subscription_active_until")) or str(
        previous.get("subscription_expires_at") or ""
    )
    earliest_raw = data.get("earliest_refresh_at")
    earliest = 0
    if isinstance(earliest_raw, (int, float)) and not isinstance(earliest_raw, bool) and 0 < earliest_raw < 4_102_444_800:
        earliest = int(earliest_raw)
    elif isinstance(earliest_raw, str):
        earliest = _parse_time(earliest_raw)
    if not earliest and isinstance(previous.get("earliest_refresh_at"), (int, float)):
        earliest = int(previous["earliest_refresh_at"])
    result = {
        "auth_mode": "chatgpt_oauth",
        "client_id": CLIENT_ID,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "id_token": id_token,
        "account_id": account_id,
        "user_id": user_id,
        "email": email,
        "plan_type": plan_type,
        "subscription_expires_at": subscription_until,
        "expires_at": int(expires_at),
        "last_refresh": now,
    }
    if earliest:
        result["earliest_refresh_at"] = int(earliest)
    for key in _LOGIN_KEYS:
        value = previous.get(key)
        if isinstance(value, str) and value:
            result[key] = value
    return result


def exchange_code(code: str, verifier: str, proxy: str | None = None) -> dict[str, Any]:
    form = {
        "grant_type": "authorization_code",
        "client_id": CLIENT_ID,
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "code_verifier": verifier,
    }
    data = _token_request(form, proxy)
    return _bundle_from_response(data)


def refresh_bundle(bundle: dict[str, Any], proxy: str | None = None, *, reason: str | None = None) -> dict[str, Any]:
    refresh_token = str(bundle.get("refresh_token") or "").strip()
    if not refresh_token:
        raise SubscriptionError("缺少 refresh token，无法刷新授权", status_code=401, code="subscription_reauth_required")
    form: dict[str, str] = _JsonRequest({
        "grant_type": "refresh_token",
        "client_id": CLIENT_ID,
        "refresh_token": refresh_token,
    })
    if reason:
        form["refresh_reason"] = reason
    data = _token_request(form, proxy)
    return _bundle_from_response(data, previous=bundle)


def credential_from_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    result = {
        "auth_mode": "chatgpt_oauth",
        "client_id": CLIENT_ID,
        "access_token": bundle["access_token"],
        "refresh_token": bundle.get("refresh_token") or "",
        "id_token": bundle.get("id_token") or "",
        "account_id": bundle["account_id"],
        "user_id": bundle.get("user_id") or "",
        "email": bundle.get("email") or "",
        "plan_type": bundle.get("plan_type") or "",
        "subscription_expires_at": bundle.get("subscription_expires_at") or "",
        "expires_at": int(bundle["expires_at"]),
        "last_refresh": int(bundle.get("last_refresh") or time.time()),
    }
    if isinstance(bundle.get("earliest_refresh_at"), (int, float)) and not isinstance(bundle.get("earliest_refresh_at"), bool):
        result["earliest_refresh_at"] = int(bundle["earliest_refresh_at"])
    for key in _LOGIN_KEYS:
        value = bundle.get(key)
        if isinstance(value, str) and value:
            result[key] = value
    return result


def profile_from_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    from . import db

    profile: dict[str, Any] = {
        "base_url": db.OPENAI_API_BASE,
        "official_auth_mode": "chatgpt_oauth",
        "uid": bundle["account_id"],
        "has_refresh_token": bool(bundle.get("refresh_token")),
    }
    if bundle.get("email"):
        profile["email"] = bundle["email"]
    if bundle.get("plan_type"):
        profile["plan_type"] = bundle["plan_type"]
    if bundle.get("subscription_expires_at"):
        profile["expires_at"] = bundle["subscription_expires_at"]
    return profile


def credential_for_login(bundle: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    return credential_from_bundle(bundle), profile_from_bundle(bundle)


def _looks_json(text: str) -> bool:
    return text.startswith("{") or text.startswith("[")


def _read_json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        raise SubscriptionError("凭据 JSON 格式无效", status_code=400, code="invalid_credential", field="credential") from None


def _dict_value(obj: Any, names: tuple[str, ...]) -> str:
    if not isinstance(obj, dict):
        return ""
    lowered = {str(key).lower(): value for key, value in obj.items()}
    for name in names:
        value = lowered.get(name.lower())
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _extract_json_candidate(value: Any) -> dict[str, Any]:
    if isinstance(value, list):
        if len(value) != 1:
            raise SubscriptionError("一次只能导入一个 OpenAI 账户", status_code=400, code="invalid_credential", field="credential")
        value = value[0]
    if isinstance(value, dict) and isinstance(value.get("accounts"), list):
        if len(value["accounts"]) != 1:
            raise SubscriptionError("一次只能导入一个 OpenAI 账户", status_code=400, code="invalid_credential", field="credential")
        value = value["accounts"][0]
    if not isinstance(value, dict):
        raise SubscriptionError("凭据 JSON 格式无效", status_code=400, code="invalid_credential", field="credential")
    layers: list[dict[str, Any]] = [value]
    for key in ("credentials", "tokens", "account", "user"):
        nested = value.get(key)
        if isinstance(nested, dict):
            layers.append(nested)
            for inner in ("credentials", "tokens"):
                sub = nested.get(inner)
                if isinstance(sub, dict):
                    layers.append(sub)
    tokens: dict[str, Any] = {}
    for layer in reversed(layers):
        tokens.update({k.lower(): v for k, v in layer.items()})
    access_token = _dict_value(tokens, ("access_token", "accesstoken", "accessToken"))
    refresh_token = _dict_value(tokens, ("refresh_token", "refreshtoken", "refreshToken"))
    id_token = _dict_value(tokens, ("id_token", "idtoken", "idToken"))
    account_id = _dict_value(tokens, ("chatgpt_account_id", "chatgptaccountid", "account_id", "accountid"))
    email = _dict_value(tokens, ("email",))
    plan_type = _dict_value(tokens, ("plan_type", "plantype"))
    expires_raw = tokens.get("expires_at") or tokens.get("expiresat") or tokens.get("expired")
    if not access_token and not refresh_token and _dict_value(tokens, ("openai_api_key", "openaiapikey", "api_key", "apikey")):
        raise SubscriptionError(
            "这是 OpenAI 项目 API Key 凭据，请改用项目 API Key 接入方式",
            status_code=400,
            code="invalid_credential",
            field="credential",
        )
    login_fields = _login_fields_from_json(value, tokens)
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "id_token": id_token,
        "account_id": account_id,
        "email": email,
        "plan_type": plan_type,
        "expires_raw": expires_raw if isinstance(expires_raw, (str, int, float)) else None,
        "login_fields": login_fields,
    }


def _parse_time(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 1_000_000_000_000:
            seconds /= 1000
        return int(seconds) if 0 < seconds < 4_102_444_800 else 0
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"\d{10,16}", text):
            return _parse_time(int(text))
        for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%d %H:%M:%S"):
            try:
                return int(time.mktime(time.strptime(text, fmt)))
            except ValueError:
                pass
    return 0


def _decode_access_token(access_token: str) -> tuple[str, dict[str, Any], int]:
    token = _token_string(access_token, "access_token")
    raw_claims = _decode_jwt(token)
    if raw_claims is None:
        return token, {}, 0
    exp = raw_claims.get("exp")
    expires_at = int(exp) if isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > 0 else 0
    return token, _auth_claims(token), expires_at


def import_credential(raw: str, *, proxy: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    text = str(raw or "").strip()
    if not text:
        raise SubscriptionError("请粘贴 refresh token、access token 或 Codex auth.json", status_code=400, code="invalid_credential", field="credential")
    if len(text) > 262144:
        raise SubscriptionError("凭据内容过长", status_code=400, code="invalid_credential", field="credential")
    fields: dict[str, Any]
    if _looks_json(text):
        fields = _extract_json_candidate(_read_json(text))
    else:
        if len(text) > MAX_TOKEN_LENGTH or not _TOKEN_RE.fullmatch(text):
            raise SubscriptionError("凭据格式无效", status_code=400, code="invalid_credential", field="credential")
        if text.count(".") == 2 and text.startswith("eyJ"):
            fields = {"access_token": text, "refresh_token": "", "id_token": "", "account_id": "", "email": "", "plan_type": "", "expires_raw": None}
        else:
            fields = {"access_token": "", "refresh_token": text, "id_token": "", "account_id": "", "email": "", "plan_type": "", "expires_raw": None}
    access_token = str(fields.get("access_token") or "").strip()
    refresh_token = str(fields.get("refresh_token") or "").strip()
    id_token = str(fields.get("id_token") or "").strip()
    account_id = str(fields.get("account_id") or "").strip()
    email = str(fields.get("email") or "").strip()
    plan_type = str(fields.get("plan_type") or "").strip()
    login_fields = fields.get("login_fields") if isinstance(fields.get("login_fields"), dict) else {}

    def finalize(bundle: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        credential, profile = credential_for_login(bundle)
        credential.update(login_fields)
        return credential, profile

    expires_override = _parse_time(fields.get("expires_raw"))
    if not access_token and not refresh_token:
        raise SubscriptionError("凭据中缺少 access_token 或 refresh_token", status_code=400, code="invalid_credential", field="credential")
    if account_id and not _ACCOUNT_RE.fullmatch(account_id):
        raise SubscriptionError("账号标识格式无效", status_code=400, code="invalid_credential", field="credential")
    if id_token:
        id_claims = _auth_claims(id_token)
        id_account = _first_text(id_claims, "chatgpt_account_id")
        if account_id and id_account and account_id != id_account:
            raise SubscriptionError("id_token 与账号标识不一致", status_code=400, code="account_mismatch", field="credential")
        if not account_id:
            account_id = id_account
        if not email:
            email = _first_text(id_claims, "email")
        if not plan_type:
            plan_type = _first_text(id_claims, "chatgpt_plan_type")
    if access_token:
        token, claims, expires_at = _decode_access_token(access_token)
        if not expires_at:
            expires_at = expires_override
        token_account = _first_text(claims, "chatgpt_account_id")
        if not account_id:
            account_id = token_account
        if token_account and account_id != token_account:
            raise SubscriptionError("access token 与账号标识不一致", status_code=400, code="account_mismatch", field="credential")
        if not email:
            email = _first_text(claims, "email")
        if not plan_type:
            plan_type = _first_text(claims, "chatgpt_plan_type")
        previous = {
            "account_id": account_id,
            "user_id": _first_text(claims, "chatgpt_user_id", "user_id", "sub"),
            "email": email,
            "plan_type": plan_type,
            "subscription_expires_at": _subscription_until(claims.get("chatgpt_subscription_active_until")),
            **login_fields,
        }
        if refresh_token:
            _token_string(refresh_token, "refresh_token")
        expired = expires_at <= int(time.time()) + REFRESH_SKEW_SECONDS
        if expired and refresh_token:
            bundle = refresh_bundle({
                **previous,
                "refresh_token": refresh_token,
                "id_token": id_token,
                "expires_at": expires_at,
            }, proxy=proxy, reason="forced")
        else:
            if not claims and not (account_id and expires_at > int(time.time())):
                raise SubscriptionError(
                    "无法解析 access token；请粘贴完整 Codex auth.json，或改用 refresh token",
                    status_code=400,
                    code="invalid_credential",
                    field="credential",
                )
            if not expires_at:
                raise SubscriptionError("access token 缺少过期时间", status_code=400, code="invalid_credential", field="credential")
            if expires_at <= int(time.time()) - 30:
                raise SubscriptionError(
                    "access token 已过期，请重新登录或导入 refresh token",
                    status_code=400,
                    code="credential_expired",
                    field="credential",
                )
            if not account_id:
                raise SubscriptionError("凭据缺少 ChatGPT 账号 ID", status_code=400, code="invalid_credential", field="credential")
            bundle = {
                **previous,
                "auth_mode": "chatgpt_oauth",
                "client_id": CLIENT_ID,
                "access_token": token,
                "refresh_token": refresh_token,
                "id_token": id_token,
                "account_id": account_id,
                "expires_at": expires_at,
                "last_refresh": int(time.time()),
            }
            if not bundle.get("subscription_expires_at") and id_token:
                bundle["subscription_expires_at"] = _subscription_until(_auth_claims(id_token).get("chatgpt_subscription_active_until"))
        return finalize(bundle)
    # refresh_token only
    if not refresh_token:
        raise SubscriptionError("凭据中缺少 refresh token", status_code=400, code="invalid_credential", field="credential")
    _token_string(refresh_token, "refresh_token")
    bundle = refresh_bundle({
        "refresh_token": refresh_token,
        "account_id": account_id,
        "email": email,
        "plan_type": plan_type,
        **login_fields,
    }, proxy=proxy, reason="forced")
    return finalize(bundle)


def ensure_fresh_credential(account_id: int, *, force: bool = False, proxy: str | None = None,
                             reason: str | None = None) -> dict[str, Any] | None:
    """Refresh a subscription credential once across workers and return the fresh secret."""
    from . import db

    secret = db.get_account_secret(account_id)
    if not secret or secret.get("app") != db.OPENAI_APP:
        return secret
    credential = secret.get("credential") or {}
    if credential.get("auth_mode") != "chatgpt_oauth":
        return secret
    now = time.time()
    expires_at = credential.get("expires_at")
    if not isinstance(expires_at, (int, float)):
        expires_at = 0
    earliest = credential.get("earliest_refresh_at")
    if not isinstance(earliest, (int, float)) or isinstance(earliest, bool):
        earliest = 0
    # Codex refreshes proactively inside the last five minutes of the JWT lifetime.
    # Do not rotate earlier than the server-provided earliest_refresh_at unless an
    # explicit 401 recovery requires it.
    needs = force or expires_at <= now + REFRESH_SKEW_SECONDS
    if needs and not force and earliest > now and expires_at > now + 30:
        needs = False
    if not needs:
        return secret
    if not credential.get("refresh_token"):
        if expires_at <= now + 1:
            raise SubscriptionError(
                "ChatGPT 订阅 access token 已过期，请重新授权或导入 refresh token",
                status_code=401,
                code="subscription_reauth_required",
            )
        return secret
    owner = secrets.token_hex(8)
    deadline = time.monotonic() + 12.0
    acquired = db.claim_official_oauth_refresh(account_id, owner, ttl=60)
    if not acquired:
        while time.monotonic() < deadline:
            time.sleep(0.2)
            current = db.get_account_secret(account_id)
            if not current:
                raise SubscriptionError("账户不存在", status_code=404, code="account_not_found")
            cur_cred = current.get("credential") or {}
            cur_exp = cur_cred.get("expires_at")
            if cur_cred.get("access_token") != credential.get("access_token") or (
                isinstance(cur_exp, (int, float)) and cur_exp > time.time() + 30
            ):
                return current
            if db.claim_official_oauth_refresh(account_id, owner, ttl=60):
                acquired = True
                break
        if not acquired:
            raise SubscriptionError("OpenAI 授权正在刷新，请稍后重试", status_code=503, code="credential_refresh_pending")
    try:
        secret = db.get_account_secret(account_id)
        if not secret:
            raise SubscriptionError("账户不存在", status_code=404, code="account_not_found")
        credential = secret.get("credential") or {}
        if credential.get("auth_mode") != "chatgpt_oauth":
            return secret
        expires_at = credential.get("expires_at")
        if not isinstance(expires_at, (int, float)):
            expires_at = 0
        if not force and expires_at > time.time() + REFRESH_SKEW_SECONDS:
            return secret
        refresh_reason = reason or ("forced" if force else "proactive_expiry")
        bundle = refresh_bundle(credential, proxy=proxy, reason=refresh_reason)
        stored_id = secret.get("_official_credential_id")
        updated = db.update_official_oauth_tokens(account_id, stored_id, bundle)
        if not updated:
            current = db.get_account_secret(account_id)
            current_cred = (current or {}).get("credential") or {}
            current_exp = current_cred.get("expires_at")
            if current and isinstance(current_exp, (int, float)) and current_exp > time.time() + 30:
                return current
            raise SubscriptionError("OpenAI 凭据已变更，请重试", status_code=503, code="credential_changed")
        return db.get_account_secret(account_id)
    finally:
        db.release_official_oauth_refresh(account_id, owner)
