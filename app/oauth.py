"""GitHub, Google & Gitee OAuth 2.0 and email verification-code authentication."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, Body, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from . import auth, db, gateway_router, platform_db, relay_http

router = APIRouter()
logger = logging.getLogger("signin_panel.oauth")

STATE_COOKIE = "odai_oauth_state"
STATE_TTL_SEC = 600
VALID_PROVIDERS = ("github", "google", "gitee")
PROVIDER_LABELS = {"github": "GitHub", "google": "Google", "gitee": "Gitee"}
_SAFE_ERROR_CODES = frozenset({
    "cancelled", "oauth_failed", "invalid_provider", "invalid_callback",
    "state_mismatch", "state_expired", "provider_disabled", "oauth_not_configured",
    "exchange_failed", "registration_closed", "account_disabled",
})
_CLEAN_USER_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _ensure_oauth_tables(conn) -> None:
    if getattr(conn, "postgres", False):
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_oauth_identities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            provider TEXT NOT NULL,
            provider_user_id TEXT NOT NULL,
            provider_username TEXT NOT NULL DEFAULT '',
            provider_email TEXT NOT NULL DEFAULT '',
            provider_avatar TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(provider, provider_user_id)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_oauth_identities_user ON user_oauth_identities(user_id)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS oauth_states (
            state_hash TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            code_verifier TEXT NOT NULL,
            expires_at INTEGER NOT NULL
        )
        """
    )


def _state_hash(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


_request_secure = auth.request_is_secure


def _public_base_url_setting(settings: dict[str, Any]) -> str:
    return str((settings.get("gateway") or {}).get("public_base_url") or "").strip()


def _configured_origin(settings: dict[str, Any]) -> str:
    """Return the explicit public origin; empty when unset or invalid."""
    configured = _public_base_url_setting(settings).rstrip("/")
    if not configured:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in configured):
        return ""
    try:
        parsed = urlsplit(configured)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        return ""
    if (parsed.scheme.lower() not in ("http", "https") or not hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment
            or "?" in configured or "#" in configured):
        return ""
    return configured


_HOST_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def _valid_hostname(hostname: str) -> bool:
    if not hostname or len(hostname) > 253 or "%" in hostname:
        return False
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass
    host = hostname[:-1] if hostname.endswith(".") else hostname
    if not host or host.startswith(".") or ".." in host:
        return False
    if all(label.isdigit() for label in host.split(".")):
        return False
    return all(_HOST_LABEL_RE.fullmatch(label) for label in host.split("."))


def _request_host(request: Request) -> str:
    """Validate the Host header without consulting X-Forwarded-Host."""
    raw_host = str(request.headers.get("host") or "")
    if not raw_host or len(raw_host) > 255:
        return ""
    if (raw_host != raw_host.strip()
            or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw_host)):
        return ""
    if any(ch in raw_host for ch in "/\\@?#,"):
        return ""
    try:
        parsed = urlsplit("//" + raw_host)
        hostname = parsed.hostname or ""
        parsed.port
    except ValueError:
        return ""
    if (not hostname or parsed.netloc != raw_host
            or parsed.username is not None or parsed.password is not None
            or parsed.path or parsed.query or parsed.fragment):
        return ""
    if not _valid_hostname(hostname):
        return ""
    return raw_host


def _public_origin(request: Request, settings: dict[str, Any]) -> str:
    if _public_base_url_setting(settings):
        # A configured public_base_url is authoritative. If it is malformed,
        # fail closed instead of falling back to a request-supplied Host.
        return _configured_origin(settings)
    # Fall back to the validated Host header only when public_base_url is unset
    # (development or deployments that have not configured it yet). Production
    # sets gateway.public_base_url, so invalid configuration never trusts Host.
    # X-Forwarded-Host is deliberately ignored to prevent header poisoning.
    host = _request_host(request)
    if not host:
        return ""
    scheme = "https" if _request_secure(request) else "http"
    return f"{scheme}://{host}".rstrip("/")


def _callback_url(request: Request, settings: dict[str, Any], provider: str) -> str:
    origin = _public_origin(request, settings)
    if not origin:
        return ""
    return f"{origin}/api/auth/oauth/{provider}/callback"


def _provider_config(settings: dict[str, Any], provider: str) -> dict[str, Any] | None:
    if provider not in VALID_PROVIDERS:
        return None
    oauth_cfg = (settings.get("auth") or {}).get("oauth") or {}
    cfg = oauth_cfg.get(provider)
    if not isinstance(cfg, dict):
        return None
    if not cfg.get("enabled") or not cfg.get("client_id") or not cfg.get("client_secret"):
        return None
    return cfg


def _error_redirect(code: str, detail: str = "") -> RedirectResponse:
    # Never reflect exception/provider details into the browser URL or logs.
    del detail
    safe_code = code if code in _SAFE_ERROR_CODES else "oauth_failed"
    params = {"auth_error": safe_code}
    resp = RedirectResponse(url="/?" + urlencode(params), status_code=302)
    resp.delete_cookie(key=STATE_COOKIE, path="/", samesite="lax")
    return resp


def _make_unique_username(conn, preferred: str, provider: str, provider_uid: str) -> str:
    base = _CLEAN_USER_RE.sub("", str(preferred or "").strip())
    if len(base) < 3:
        prefix = {"github": "gh", "google": "gg", "gitee": "gt"}.get(provider, "u")
        tail = re.sub(r"[^A-Za-z0-9]", "", str(provider_uid))[-6:] or secrets.token_hex(3)
        base = f"{prefix}_{tail}"
    base = base[:26]
    if not auth.USERNAME_RE.fullmatch(base):
        base = f"user_{secrets.token_hex(3)}"
    candidate = base
    for n in range(1, 200):
        row = conn.execute("SELECT id FROM users WHERE username = ? LIMIT 1", (candidate,)).fetchone()
        if not row:
            return candidate
        suffix = f"_{n + 1}" if n < 20 else f"_{secrets.token_hex(2)}"
        candidate = f"{base[: 32 - len(suffix)]}{suffix}"
    return f"u_{secrets.token_hex(6)}"


def _exchange_github(cfg: dict[str, Any], code: str, redirect_uri: str, verifier: str) -> dict[str, Any]:
    with httpx.Client(
        timeout=15.0, trust_env=False, follow_redirects=False,
        event_hooks=relay_http.request_hooks(None),
    ) as client:
        tok_resp = client.post(
            "https://github.com/login/oauth/access_token",
            headers={"Accept": "application/json"},
            data={
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
        )
        tok_resp.raise_for_status()
        tok_data = tok_resp.json()
        access_token = str(tok_data.get("access_token") or "").strip()
        if not access_token:
            raise ValueError(tok_data.get("error_description") or tok_data.get("error") or "GitHub 未返回访问令牌")

        api_headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "ODAI-OAuth/1.0",
        }
        u_resp = client.get("https://api.github.com/user", headers=api_headers)
        u_resp.raise_for_status()
        profile = u_resp.json()
        uid = str(profile.get("id") or "").strip()
        if not uid:
            raise ValueError("GitHub 未返回用户 ID")

        email = ""
        email_verified = False
        try:
            e_resp = client.get("https://api.github.com/user/emails", headers=api_headers)
            if e_resp.status_code == 200:
                emails = e_resp.json()
                if isinstance(emails, list):
                    primary = next((e for e in emails if isinstance(e, dict) and e.get("primary") and e.get("verified")), None)
                    any_ver = next((e for e in emails if isinstance(e, dict) and e.get("verified")), None)
                    chosen = primary or any_ver
                    if chosen and chosen.get("email"):
                        email = str(chosen["email"]).strip().lower()
                        email_verified = True
        except Exception:
            pass

        return {
            "provider_user_id": uid,
            "username": str(profile.get("login") or "").strip(),
            "email": email,
            "email_verified": email_verified,
            "avatar": str(profile.get("avatar_url") or "").strip(),
        }


def _exchange_google(cfg: dict[str, Any], code: str, redirect_uri: str, verifier: str) -> dict[str, Any]:
    with httpx.Client(
        timeout=15.0, trust_env=False, follow_redirects=False,
        event_hooks=relay_http.request_hooks(None),
    ) as client:
        tok_resp = client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "code": code,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "code_verifier": verifier,
            },
        )
        tok_resp.raise_for_status()
        tok_data = tok_resp.json()
        access_token = str(tok_data.get("access_token") or "").strip()
        if not access_token:
            raise ValueError(tok_data.get("error_description") or tok_data.get("error") or "Google 未返回访问令牌")

        u_resp = client.get(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        u_resp.raise_for_status()
        profile = u_resp.json()
        uid = str(profile.get("sub") or "").strip()
        if not uid:
            raise ValueError("Google 未返回用户标识")

        email = str(profile.get("email") or "").strip().lower()
        email_verified = bool(profile.get("email_verified") is True and email)
        preferred = (email.split("@", 1)[0] if email else "") or str(profile.get("name") or "")
        return {
            "provider_user_id": uid,
            "username": preferred,
            "email": email if email_verified else "",
            "email_verified": email_verified,
            "avatar": str(profile.get("picture") or "").strip(),
        }


def _exchange_gitee(cfg: dict[str, Any], code: str, redirect_uri: str, verifier: str = "") -> dict[str, Any]:
    headers = {"Accept": "application/json", "User-Agent": "ODAI-OAuth/1.0"}
    with httpx.Client(
        timeout=15.0, trust_env=False, follow_redirects=False,
        event_hooks=relay_http.request_hooks(None),
    ) as client:
        tok_resp = client.post(
            "https://gitee.com/oauth/token",
            headers=headers,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
        )
        tok_resp.raise_for_status()
        tok_data = tok_resp.json()
        access_token = str(tok_data.get("access_token") or "").strip()
        if not access_token:
            raise ValueError(tok_data.get("error_description") or tok_data.get("error") or "Gitee 未返回访问令牌")

        api_headers = {**headers, "Authorization": f"Bearer {access_token}"}
        u_resp = client.get("https://gitee.com/api/v5/user", headers=api_headers)
        u_resp.raise_for_status()
        profile = u_resp.json()
        uid = str(profile.get("id") or "").strip()
        if not uid:
            raise ValueError("Gitee 未返回用户 ID")

        email = ""
        email_verified = False
        try:
            e_resp = client.get("https://gitee.com/api/v5/emails", headers=api_headers)
            if e_resp.status_code == 200:
                emails = e_resp.json()
                if isinstance(emails, list):
                    confirmed = [
                        e for e in emails
                        if isinstance(e, dict)
                        and e.get("email")
                        and (str(e.get("state") or "").lower() == "confirmed" or e.get("verified") is True)
                    ]
                    real = [e for e in confirmed if not str(e["email"]).strip().lower().endswith(".noreply.gitee.com")]
                    pool = real or confirmed
                    primary = next(
                        (
                            e for e in pool
                            if e.get("primary") is True
                            or (isinstance(e.get("scope"), list) and "primary" in e["scope"])
                        ),
                        None,
                    )
                    chosen = primary or (pool[0] if pool else None)
                    if chosen and chosen.get("email"):
                        email = str(chosen["email"]).strip().lower()
                        email_verified = True
        except Exception:
            pass

        return {
            "provider_user_id": uid,
            "username": str(profile.get("login") or profile.get("name") or "").strip(),
            "email": email,
            "email_verified": email_verified,
            "avatar": str(profile.get("avatar_url") or "").strip(),
        }


def resolve_or_create_oauth_user(
    provider: str,
    identity: dict[str, Any],
    *,
    settings: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Find linked user, link verified-email existing user, or register a new user.

    Returns (user_dict, is_new_user).
    Raises ValueError with an error code string ('account_disabled' | 'registration_closed').
    """
    cfg = settings or db.load_settings()
    auth_cfg = cfg.get("auth") or db.DEFAULT_AUTH_SETTINGS
    p_uid = str(identity["provider_user_id"]).strip()
    p_user = str(identity.get("username") or "").strip()[:80]
    p_email = str(identity.get("email") or "").strip().lower()[:200]
    p_verified = bool(identity.get("email_verified")) and bool(p_email)
    p_avatar = str(identity.get("avatar") or "").strip()[:500]
    now = db.now_str()

    with db.db() as conn:
        _ensure_oauth_tables(conn)
        conn.execute("BEGIN IMMEDIATE")

        linked = conn.execute(
            """
            SELECT u.* FROM user_oauth_identities oi
            JOIN users u ON u.id = oi.user_id
            WHERE oi.provider = ? AND oi.provider_user_id = ?
            LIMIT 1
            """,
            (provider, p_uid),
        ).fetchone()
        if linked:
            if not linked["enabled"]:
                raise ValueError("account_disabled")
            conn.execute(
                """
                UPDATE user_oauth_identities
                SET provider_username = ?, provider_email = ?, provider_avatar = ?, updated_at = ?
                WHERE provider = ? AND provider_user_id = ?
                """,
                (p_user, p_email, p_avatar, now, provider, p_uid),
            )
            return auth._row_to_user(linked), False

        # Safe auto-link only when provider verified the email address
        if p_verified:
            by_email = conn.execute(
                "SELECT * FROM users WHERE LOWER(email) = LOWER(?) LIMIT 1",
                (p_email,),
            ).fetchone()
            if by_email:
                if not by_email["enabled"]:
                    raise ValueError("account_disabled")
                conn.execute(
                    """
                    INSERT INTO user_oauth_identities
                        (user_id, provider, provider_user_id, provider_username, provider_email, provider_avatar, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (by_email["id"], provider, p_uid, p_user, p_email, p_avatar, now, now),
                )
                return auth._row_to_user(by_email), False

        # New user registration via OAuth
        existing_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]
        if existing_cnt > 0 and not auth_cfg.get("registration_enabled", True):
            raise ValueError("registration_closed")

        role = "superadmin" if existing_cnt == 0 else "viewer"
        perms = auth.ROLE_DEFAULT_PERMISSIONS[role]
        username = _make_unique_username(conn, p_user, provider, p_uid)
        library = list(auth_cfg.get("avatar_library") or db.DEFAULT_AVATARS)
        chosen_avatar = secrets.choice(library) if library else db.DEFAULT_AVATARS[0]
        random_pw = auth.hash_password(secrets.token_urlsafe(32))

        cur = conn.execute(
            """
            INSERT INTO users (username, password_hash, role, permissions, avatar, email, enabled, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (username, random_pw, role, json.dumps(perms), chosen_avatar, p_email if p_verified else "", now, now),
        )
        new_uid = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO user_oauth_identities
                (user_id, provider, provider_user_id, provider_username, provider_email, provider_avatar, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (new_uid, provider, p_uid, p_user, p_email, p_avatar, now, now),
        )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (new_uid,)).fetchone()
        return auth._row_to_user(row), True


@router.get("/api/auth/oauth/{provider}/start")
def api_oauth_start(provider: str, request: Request):
    prov = provider.strip().lower()
    if prov not in VALID_PROVIDERS:
        raise HTTPException(404, "不支持的第三方登录渠道")
    settings = db.load_settings()
    cfg = _provider_config(settings, prov)
    if not cfg:
        return _error_redirect("provider_disabled")

    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = _pkce_challenge(verifier)
    now_ts = int(time.time())
    with db.db() as conn:
        _ensure_oauth_tables(conn)
        conn.execute("DELETE FROM oauth_states WHERE expires_at < ?", (now_ts,))
        conn.execute(
            "INSERT INTO oauth_states (state_hash, provider, code_verifier, expires_at) VALUES (?, ?, ?, ?)",
            (_state_hash(state), prov, verifier, now_ts + STATE_TTL_SEC),
        )

    redirect_uri = _callback_url(request, settings, prov)
    if not redirect_uri:
        return _error_redirect("oauth_not_configured")
    if prov == "github":
        auth_url = "https://github.com/login/oauth/authorize?" + urlencode({
            "client_id": cfg["client_id"],
            "redirect_uri": redirect_uri,
            "scope": "read:user user:email",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
    elif prov == "google":
        auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": cfg["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "prompt": "select_account",
        })
    else:
        auth_url = "https://gitee.com/oauth/authorize?" + urlencode({
            "client_id": cfg["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "user_info emails",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })

    resp = RedirectResponse(url=auth_url, status_code=302)
    resp.set_cookie(
        key=STATE_COOKIE,
        value=state,
        max_age=STATE_TTL_SEC,
        httponly=True,
        secure=_request_secure(request),
        samesite="lax",
        path="/",
    )
    return resp


@router.get("/api/auth/oauth/{provider}/callback")
def api_oauth_callback(
    provider: str,
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
):
    prov = provider.strip().lower()
    if prov not in VALID_PROVIDERS:
        return _error_redirect("invalid_provider")
    if error:
        return _error_redirect("cancelled" if error == "access_denied" else "oauth_failed")
    if not code or not state:
        return _error_redirect("invalid_callback")

    cookie_state = request.cookies.get(STATE_COOKIE) or ""
    if not cookie_state or not secrets.compare_digest(cookie_state, state):
        return _error_redirect("state_mismatch")

    now_ts = int(time.time())
    verifier = ""
    with db.db() as conn:
        _ensure_oauth_tables(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT provider, code_verifier, expires_at FROM oauth_states WHERE state_hash = ?",
            (_state_hash(state),),
        ).fetchone()
        conn.execute("DELETE FROM oauth_states WHERE state_hash = ? OR expires_at < ?", (_state_hash(state), now_ts))
        if not row or row["provider"] != prov or int(row["expires_at"]) < now_ts:
            return _error_redirect("state_expired")
        verifier = str(row["code_verifier"])

    settings = db.load_settings()
    cfg = _provider_config(settings, prov)
    if not cfg:
        return _error_redirect("provider_disabled")

    redirect_uri = _callback_url(request, settings, prov)
    if not redirect_uri:
        return _error_redirect("oauth_not_configured")
    try:
        if prov == "github":
            identity = _exchange_github(cfg, code, redirect_uri, verifier)
        elif prov == "google":
            identity = _exchange_google(cfg, code, redirect_uri, verifier)
        else:
            identity = _exchange_gitee(cfg, code, redirect_uri, verifier)
    except Exception as exc:
        logger.warning("oauth exchange failed provider=%s error_type=%s", prov, type(exc).__name__)
        return _error_redirect("exchange_failed")

    try:
        user, is_new = resolve_or_create_oauth_user(prov, identity, settings=settings)
    except ValueError as exc:
        code = str(exc)
        return _error_redirect(code if code in ("account_disabled", "registration_closed") else "oauth_failed")

    token = auth.create_session(
        user["id"],
        user_agent=request.headers.get("user-agent"),
        client_ip=auth.request_client_ip(request),
    )
    resp = RedirectResponse(url="/", status_code=302)
    resp.delete_cookie(key=STATE_COOKIE, path="/", samesite="lax")
    auth.set_session_cookie(resp, token, secure=_request_secure(request))

    label = PROVIDER_LABELS.get(prov, prov)
    ip = gateway_router.extract_client_ip(request.headers, request.client.host if request.client else "")
    platform_db.log_audit(
        user_id=user["id"],
        username=user["username"],
        category="auth",
        action="oauth_register" if is_new else "oauth_login",
        target_type="user",
        target_id=user["id"],
        summary=f"用户 {user['username']} 通过 {label} {'注册并登录' if is_new else '登录系统'}",
        ip=ip,
    )
    return resp


# ---------------------------------------------------------------------------
# 邮箱验证码登录
# ---------------------------------------------------------------------------


@router.post("/api/auth/login/send-code")
def api_auth_send_login_code(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    email = str(body.get("email") or "").strip()
    auth.limit_attempts(request, "send-code", email)
    try:
        auth.send_login_code(email)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True}


@router.post("/api/auth/login/email")
def api_auth_login_email(
    request: Request,
    response: Response,
    body: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    email = str(body.get("email") or "").strip()
    code = str(body.get("code") or "").strip()
    auth.limit_attempts(request, "login", email)
    auth.limit_attempts(request, "verify-code", email)
    try:
        user = auth.authenticate_email_code(email, code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    token = auth.create_session(
        user["id"],
        user_agent=request.headers.get("user-agent"),
        client_ip=auth.request_client_ip(request),
    )
    auth.set_session_cookie(response, token, secure=_request_secure(request))
    ip = gateway_router.extract_client_ip(request.headers, request.client.host if request.client else "")
    platform_db.log_audit(
        user_id=user["id"],
        username=user["username"],
        category="auth",
        action="email_login",
        target_type="user",
        target_id=user["id"],
        summary=f"用户 {user['username']} 通过邮箱验证码登录系统",
        ip=ip,
    )
    return {"user": user}
