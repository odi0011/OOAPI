"""用户认证、会话管理与细粒度权限控制。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any

from fastapi import Depends, HTTPException, Request, Response

from . import db, notice_events

COOKIE_NAME = "odai_session"
SESSION_TTL_SEC = int(os.environ.get("ODAI_SESSION_TTL_SEC", "604800"))
SESSION_LAST_SEEN_INTERVAL_SEC = 300
UNKNOWN_DEVICE = "未知设备"
UNKNOWN_IP = "未知"
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

PERMISSION_META: list[dict[str, str]] = [
    {"key": "accounts:read", "label": "查看账户"},
    {"key": "accounts:create", "label": "添加账户"},
    {"key": "accounts:update", "label": "编辑账户"},
    {"key": "accounts:delete", "label": "删除账户"},
    {"key": "accounts:execute", "label": "测试与签到"},
    {"key": "keys:manage", "label": "管理个人 API Key"},
    {"key": "settings:manage", "label": "系统设置"},
    {"key": "users:manage", "label": "用户与权限"},
]

ALL_PERMISSIONS: tuple[str, ...] = tuple(item["key"] for item in PERMISSION_META)
VALID_ROLES = ("superadmin", "viewer")

ROLE_DEFAULT_PERMISSIONS: dict[str, list[str]] = {
    "superadmin": list(ALL_PERMISSIONS),
    "viewer": ["accounts:read", "keys:manage"],
}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${base64.b64encode(salt).decode('ascii')}${base64.b64encode(digest).decode('ascii')}"


def verify_password(password: str, stored: str) -> bool:
    parts = (stored or "").split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    try:
        salt = base64.b64decode(parts[1])
        expected = base64.b64decode(parts[2])
    except Exception:
        return False
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=len(expected))
    return hmac.compare_digest(digest, expected)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def limit_attempts(request: Request, action: str, subject: str = "") -> None:
    """Shared counters across workers. Store neither account names nor attempted codes."""
    peer = request.client.host if request.client else "unknown"
    limits = {
        "login": (30, 8),
        "register": (12, 6),
        "send-code": (10, 4),
        "redeem": (30, 10),
        "profile-password": (20, 5),
        "verify-code": (20, 5),
    }
    ip_limit, subject_limit = limits[action]
    buckets = [(f"{action}:ip:{peer}", ip_limit)]
    if subject:
        buckets.append((f"{action}:subject:{subject.strip().casefold()}", subject_limit))
    now = int(time.time())
    with db.db() as conn:
        db.pg.lock_scope(conn, *[("ratelimit", b) for b, _ in buckets])
        conn.execute("DELETE FROM request_limits WHERE until_ts <= ?", (now,))
        for name, limit in buckets:
            key = _token_hash(name)
            row = conn.execute("SELECT attempts, until_ts FROM request_limits WHERE bucket=?", (key,)).fetchone()
            if row and row["attempts"] >= limit:
                wait = max(1, row["until_ts"] - now)
                raise HTTPException(status_code=429, detail=f"操作过于频繁，请在 {wait} 秒后重试",
                                    headers={"Retry-After": str(wait)})
            conn.execute("""INSERT INTO request_limits(bucket, attempts, until_ts) VALUES(?,1,?)
                            ON CONFLICT(bucket) DO UPDATE SET attempts=request_limits.attempts+1""", (key, now + 60))


def _normalize_permissions(role: str, raw: Any) -> list[str]:
    if role == "superadmin":
        return list(ALL_PERMISSIONS)
    if not isinstance(raw, list):
        return list(ROLE_DEFAULT_PERMISSIONS.get(role, ["accounts:read"]))
    valid = set(ALL_PERMISSIONS)
    cleaned: list[str] = []
    for item in raw:
        key = str(item).strip()
        if key in valid and key not in cleaned:
            cleaned.append(key)
    return cleaned


def _row_to_user(row: sqlite3.Row) -> dict[str, Any]:
    role = row["role"] if row["role"] in VALID_ROLES else "viewer"
    try:
        raw_perms = json.loads(row["permissions"] or "[]")
    except ValueError:
        raw_perms = []
    perms = _normalize_permissions(role, raw_perms)
    keys = row.keys()
    return {
        "id": int(row["id"]),
        "username": row["username"],
        "content_audit": row["content_audit"] if "content_audit" in keys else "off",
        "avatar": (row["avatar"] if "avatar" in keys else "") or "",
        "email": (row["email"] if "email" in keys else "") or "",
        "balance_od": round(float(row["balance_od"] or 0), 8) if "balance_od" in keys else 0.0,
        "role": role,
        "permissions": perms,
        "enabled": bool(row["enabled"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_active_at": (row["last_active_at"] if "last_active_at" in keys else "") or "",
    }


def public_auth_config(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = settings or db.load_settings()
    auth_cfg = cfg.get("auth") or db.DEFAULT_AUTH_SETTINGS
    smtp_cfg = cfg.get("smtp") or db.DEFAULT_SMTP_SETTINGS
    oauth_cfg = auth_cfg.get("oauth") if isinstance(auth_cfg.get("oauth"), dict) else {}
    gh = oauth_cfg.get("github") if isinstance(oauth_cfg.get("github"), dict) else {}
    gg = oauth_cfg.get("google") if isinstance(oauth_cfg.get("google"), dict) else {}
    gt = oauth_cfg.get("gitee") if isinstance(oauth_cfg.get("gitee"), dict) else {}
    smtp_ready = bool(smtp_cfg.get("enabled") and smtp_cfg.get("host"))
    library = list(auth_cfg.get("avatar_library") or db.DEFAULT_AVATARS)
    count = int(auth_cfg.get("avatar_choice_count") or 6)
    return {
        "registration_enabled": bool(auth_cfg.get("registration_enabled", True)),
        "require_email_verification": bool(auth_cfg.get("require_email_verification", False)),
        "email_login_enabled": bool(auth_cfg.get("email_login_enabled", True) and smtp_ready),
        "smtp_enabled": smtp_ready,
        "avatar_choice_count": count,
        "avatar_library": library,
        "oauth": {
            "github": bool(gh.get("enabled") and gh.get("client_id") and gh.get("client_secret")),
            "google": bool(gg.get("enabled") and gg.get("client_id") and gg.get("client_secret")),
            "gitee": bool(gt.get("enabled") and gt.get("client_id") and gt.get("client_secret")),
        },
    }


def has_users() -> bool:
    with db.db() as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
        return bool(row and row["cnt"] > 0)


def ensure_env_superadmin() -> None:
    username = os.environ.get("ODAI_SUPERADMIN_USERNAME", "").strip()
    password = os.environ.get("ODAI_SUPERADMIN_PASSWORD", "")
    if not username or not password:
        return
    with db.db() as conn:
        existing = conn.execute(
            "SELECT id FROM users WHERE role = 'superadmin' LIMIT 1"
        ).fetchone()
        if existing:
            return
        now = db.now_str()
        default_avatar = secrets.choice(db.DEFAULT_AVATARS)
        conn.execute(
            """
            INSERT OR IGNORE INTO users (username, password_hash, role, permissions, avatar, email, enabled, created_at, updated_at)
            VALUES (?, ?, 'superadmin', ?, ?, '', 1, ?, ?)
            """,
            (
                username,
                hash_password(password),
                json.dumps(list(ALL_PERMISSIONS)),
                default_avatar,
                now,
                now,
            ),
        )


def send_smtp_email(smtp_cfg: dict[str, Any], to_email: str, subject: str, body: str) -> None:
    host = str(smtp_cfg.get("host") or "").strip()
    if not host:
        raise ValueError("请先配置 SMTP 服务器地址")
    port = int(smtp_cfg.get("port") or 465)
    security = str(smtp_cfg.get("security") or "ssl").lower()
    username = str(smtp_cfg.get("username") or "").strip()
    password = str(smtp_cfg.get("password") or "")
    from_email = str(smtp_cfg.get("from_email") or username).strip()
    from_name = str(smtp_cfg.get("from_name") or "ODAI").strip() or "ODAI"
    if not from_email:
        raise ValueError("请先配置发件人邮箱")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((from_name, from_email))
    msg["To"] = to_email
    msg.set_content(body)

    try:
        if security == "ssl":
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(host, port, timeout=15, context=ctx) as client:
                if username:
                    client.login(username, password)
                client.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as client:
                if security == "starttls":
                    client.starttls(context=ssl.create_default_context())
                if username:
                    client.login(username, password)
                client.send_message(msg)
    except Exception as exc:
        raise ValueError(f"邮件发送失败：{exc}") from None


def send_register_code(email: str) -> None:
    addr = email.strip().lower()
    if not EMAIL_RE.fullmatch(addr) or len(addr) > 200:
        raise ValueError("请输入有效的邮箱地址")
    settings = db.load_settings()
    auth_cfg = settings["auth"]
    smtp_cfg = settings["smtp"]
    if has_users() and not auth_cfg["registration_enabled"]:
        raise ValueError("管理员已关闭新用户注册")
    if not smtp_cfg.get("enabled") or not smtp_cfg.get("host"):
        raise ValueError("尚未启用或配置 SMTP 邮件服务")

    now_ts = int(time.time())
    with db.db() as conn:
        dup_email = conn.execute("SELECT id FROM users WHERE email = ? LIMIT 1", (addr,)).fetchone()
        if dup_email:
            raise ValueError("该邮箱已被注册")
        recent = conn.execute(
            "SELECT expires_at FROM email_codes WHERE email = ? AND purpose = 'register' ORDER BY id DESC LIMIT 1",
            (addr,),
        ).fetchone()
        if recent and int(recent["expires_at"]) - 540 > now_ts:
            raise ValueError("发送过于频繁，请 60 秒后再试")
    code = f"{secrets.randbelow(1000000):06d}"
    send_smtp_email(
        smtp_cfg,
        addr,
        "ODAI 注册验证码",
        f"您的注册验证码为：{code}\n\n验证码 10 分钟内有效，如非本人操作请忽略。",
    )
    with db.db() as conn:
        conn.execute("DELETE FROM email_codes WHERE expires_at < ?", (now_ts,))
        conn.execute(
            """
            INSERT INTO email_codes (email, code, purpose, expires_at, used, created_at)
            VALUES (?, ?, 'register', ?, 0, ?)
            """,
            (addr, hash_password(code), now_ts + 600, db.now_str()),
        )


def send_login_code(email: str) -> None:
    addr = email.strip().lower()
    if not EMAIL_RE.fullmatch(addr) or len(addr) > 200:
        raise ValueError("请输入有效的邮箱地址")
    settings = db.load_settings()
    auth_cfg = settings["auth"]
    smtp_cfg = settings["smtp"]
    if not auth_cfg.get("email_login_enabled", True):
        raise ValueError("管理员已关闭邮箱验证码登录")
    if not smtp_cfg.get("enabled") or not smtp_cfg.get("host"):
        raise ValueError("尚未启用或配置 SMTP 邮件服务")

    now_ts = int(time.time())
    with db.db() as conn:
        user_row = conn.execute(
            "SELECT id, enabled FROM users WHERE LOWER(email) = LOWER(?) LIMIT 1",
            (addr,),
        ).fetchone()
        if not user_row:
            raise ValueError("该邮箱尚未绑定任何账号")
        if not user_row["enabled"]:
            raise ValueError("该账号已被禁用")
        recent = conn.execute(
            "SELECT expires_at FROM email_codes WHERE email = ? AND purpose = 'login' ORDER BY id DESC LIMIT 1",
            (addr,),
        ).fetchone()
        if recent and int(recent["expires_at"]) - 540 > now_ts:
            raise ValueError("发送过于频繁，请 60 秒后再试")
    code = f"{secrets.randbelow(1000000):06d}"
    send_smtp_email(
        smtp_cfg,
        addr,
        "ODAI 登录验证码",
        f"您的登录验证码为：{code}\n\n验证码 10 分钟内有效，如非本人操作请忽略。",
    )
    with db.db() as conn:
        conn.execute("DELETE FROM email_codes WHERE expires_at < ?", (now_ts,))
        conn.execute(
            """
            INSERT INTO email_codes (email, code, purpose, expires_at, used, created_at)
            VALUES (?, ?, 'login', ?, 0, ?)
            """,
            (addr, hash_password(code), now_ts + 600, db.now_str()),
        )


def authenticate_email_code(email: str, code: str) -> dict[str, Any]:
    addr = email.strip().lower()
    code_clean = code.strip()
    if not EMAIL_RE.fullmatch(addr) or len(addr) > 200:
        raise ValueError("请输入有效的邮箱地址")
    if not re.fullmatch(r"\d{6}", code_clean):
        raise ValueError("请输入 6 位数字验证码")
    settings = db.load_settings()
    auth_cfg = settings["auth"]
    smtp_cfg = settings["smtp"]
    if not auth_cfg.get("email_login_enabled", True):
        raise ValueError("管理员已关闭邮箱验证码登录")
    if not smtp_cfg.get("enabled") or not smtp_cfg.get("host"):
        raise ValueError("尚未启用或配置 SMTP 邮件服务")

    now_ts = int(time.time())
    with db.db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        code_row = conn.execute(
            """
            SELECT id, code, expires_at FROM email_codes
            WHERE email = ? AND purpose = 'login' AND used = 0
            ORDER BY id DESC LIMIT 1
            """,
            (addr,),
        ).fetchone()
        if not code_row or int(code_row["expires_at"]) < now_ts or not verify_password(code_clean, code_row["code"]):
            raise ValueError("邮箱验证码无效或已过期")
        user_row = conn.execute(
            "SELECT * FROM users WHERE LOWER(email) = LOWER(?) LIMIT 1",
            (addr,),
        ).fetchone()
        if not user_row:
            raise ValueError("该邮箱尚未绑定任何账号")
        if not user_row["enabled"]:
            raise ValueError("该账号已被禁用")
        conn.execute("UPDATE email_codes SET used = 1 WHERE id = ?", (code_row["id"],))
        return _row_to_user(user_row)


def test_smtp(to_email: str, smtp_override: dict[str, Any] | None = None) -> None:
    addr = to_email.strip()
    if not EMAIL_RE.fullmatch(addr) or len(addr) > 200:
        raise ValueError("请输入有效的测试收件邮箱")
    saved = db.load_settings()["smtp"]
    smtp_cfg = db._normalize_smtp_settings(smtp_override, existing=saved) if smtp_override is not None else saved
    send_smtp_email(
        smtp_cfg,
        addr,
        "ODAI SMTP 测试邮件",
        "这是一封来自 ODAI 面板的 SMTP 配置测试邮件，收到即表示邮件服务配置正常。",
    )


def register_user(
    username: str,
    password: str,
    *,
    avatar: str = "",
    email: str = "",
    email_code: str = "",
) -> dict[str, Any]:
    uname = username.strip()
    if not USERNAME_RE.fullmatch(uname):
        raise ValueError("用户名需为 3–32 位字母、数字或 _ . -")
    if len(password) < 6 or len(password) > 128:
        raise ValueError("密码长度需为 6–128 位")
    settings = db.load_settings()
    auth_cfg = settings["auth"]
    library = list(auth_cfg.get("avatar_library") or db.DEFAULT_AVATARS)
    chosen_avatar = avatar.strip()
    if chosen_avatar not in library:
        chosen_avatar = secrets.choice(library)

    clean_email = email.strip().lower()
    if clean_email and (not EMAIL_RE.fullmatch(clean_email) or len(clean_email) > 200):
        raise ValueError("请输入有效的邮箱地址")

    now = db.now_str()
    now_ts = int(time.time())
    pw_hash = hash_password(password)
    with db.db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        count = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]
        if count > 0 and not auth_cfg.get("registration_enabled", True):
            raise ValueError("管理员已关闭新用户注册")
        need_email = count > 0 and bool(auth_cfg.get("require_email_verification"))
        if need_email:
            if not clean_email:
                raise ValueError("请输入邮箱地址")
            code_clean = email_code.strip()
            if not code_clean:
                raise ValueError("请输入邮箱验证码")
            code_row = conn.execute(
                """
                SELECT id, code, expires_at FROM email_codes
                WHERE email = ? AND purpose = 'register' AND used = 0
                ORDER BY id DESC LIMIT 1
                """,
                (clean_email,),
            ).fetchone()
            if not code_row or int(code_row["expires_at"]) < now_ts or not verify_password(code_clean, code_row["code"]):
                raise ValueError("邮箱验证码无效或已过期")
            conn.execute("UPDATE email_codes SET used = 1 WHERE id = ?", (code_row["id"],))
        if clean_email:
            dup_email = conn.execute("SELECT id FROM users WHERE email = ? LIMIT 1", (clean_email,)).fetchone()
            if dup_email:
                raise ValueError("该邮箱已被注册")
        role = "superadmin" if count == 0 else "viewer"
        perms = ROLE_DEFAULT_PERMISSIONS[role]
        try:
            cur = conn.execute(
                """
                INSERT INTO users (username, password_hash, role, permissions, avatar, email, enabled, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (uname, pw_hash, role, json.dumps(perms), chosen_avatar, clean_email, now, now),
            )
        except sqlite3.IntegrityError:
            raise ValueError("用户名已存在") from None
        row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _row_to_user(row)


def update_profile(
    user_id: int,
    *,
    avatar: str | None = None,
    username: str | None = None,
    email: str | None = None,
    current_password: str | None = None,
    new_password: str | None = None,
) -> dict[str, Any]:
    with db.db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise KeyError("用户不存在")
        updates: list[str] = []
        params: list[Any] = []

        if avatar is not None and avatar != "":
            library = list((db.load_settings(conn).get("auth") or {}).get("avatar_library") or db.DEFAULT_AVATARS)
            chosen = avatar.strip()
            if chosen not in library:
                raise ValueError("请选择头像库中的有效头像")
            updates.append("avatar = ?")
            params.append(chosen)

        if username is not None and username.strip() != row["username"]:
            uname = username.strip()
            if not USERNAME_RE.match(uname):
                raise ValueError("用户名需为 3–32 位字母、数字、点、横线或下划线")
            dup = conn.execute("SELECT id FROM users WHERE username = ? AND id != ?", (uname, user_id)).fetchone()
            if dup:
                raise ValueError("该用户名已被占用")
            updates.append("username = ?")
            params.append(uname)

        if email is not None:
            em = email.strip().lower()
            if em and (len(em) > 200 or not EMAIL_RE.fullmatch(em)):
                raise ValueError("邮箱格式无效")
            if em:
                dup = conn.execute("SELECT id FROM users WHERE LOWER(email) = ? AND id != ?", (em, user_id)).fetchone()
                if dup:
                    raise ValueError("该邮箱已被其他账号绑定")
            updates.append("email = ?")
            params.append(em)

        if new_password:
            if len(new_password) < 6 or len(new_password) > 128:
                raise ValueError("新密码长度需在 6–128 位之间")
            if not current_password or not verify_password(current_password, row["password_hash"]):
                raise ValueError("原密码不正确")
            updates.append("password_hash = ?")
            params.append(hash_password(new_password))

        if updates:
            updates.append("updated_at = ?")
            params.append(db.now_str())
            params.append(user_id)
            if new_password:
                params.append(row["password_hash"])
            guard = " AND password_hash = ?" if new_password else ""
            updated = conn.execute(f"UPDATE users SET {', '.join(updates)} WHERE id = ?{guard}", params)
            if new_password:
                if not updated.rowcount:
                    raise ValueError("密码已变更，请重新登录")
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))

        updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _row_to_user(updated)


def authenticate(username: str, password: str) -> dict[str, Any]:
    uname = username.strip()
    with db.db() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
    if not row or not verify_password(password, row["password_hash"]):
        raise ValueError("用户名或密码错误")
    if not row["enabled"]:
        raise ValueError("该账号已被禁用")
    return _row_to_user(row)


def summarize_user_agent(user_agent: Any) -> str:
    """Return a short browser/OS label without retaining the raw user agent."""
    ua = str(user_agent or "")[:1024].lower()
    if not ua.strip():
        return UNKNOWN_DEVICE
    if "edg/" in ua or "edga/" in ua or "edgios/" in ua:
        browser = "Edge"
    elif "opr/" in ua or "opera" in ua:
        browser = "Opera"
    elif "chrome/" in ua or "crios/" in ua:
        browser = "Chrome"
    elif "firefox/" in ua or "fxios/" in ua:
        browser = "Firefox"
    elif "safari/" in ua:
        browser = "Safari"
    else:
        browser = ""
    if "iphone" in ua:
        system = "iPhone"
    elif "ipad" in ua:
        system = "iPad"
    elif "android" in ua:
        system = "Android"
    elif "windows" in ua:
        system = "Windows"
    elif "mac os x" in ua or "macintosh" in ua:
        system = "macOS"
    elif "linux" in ua:
        system = "Linux"
    else:
        system = ""
    if browser and system:
        return f"{browser}/{system}"
    return UNKNOWN_DEVICE


def mask_ip(value: Any) -> str:
    """Mask IPv4 to a.b.*.* and IPv6 to its first two hextets; never keep raw IP."""
    raw = str(value or "").strip()
    if not raw or len(raw) > 64:
        return UNKNOWN_IP
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return UNKNOWN_IP
    if isinstance(address, ipaddress.IPv4Address):
        parts = str(address).split(".")
        return f"{parts[0]}.{parts[1]}.*.*"
    if isinstance(address, ipaddress.IPv6Address):
        first_two = [
            format(int(part, 16), "x")
            for part in address.exploded.split(":")[:2]
        ]
        return ":".join(first_two + ["*"] * 6)
    return UNKNOWN_IP


def request_client_ip(request: Request) -> str:
    """Return the validated ASGI peer address, ignoring X-Forwarded-For.

    The ASGI server alone handles configured trusted reverse proxies, so
    headers such as X-Forwarded-For must not be trusted here.
    """
    try:
        candidate = str(request.client.host if request.client else "").strip()
    except Exception:
        candidate = ""
    if not candidate or len(candidate) > 64:
        return ""
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return ""


_PG_SESSION_COLUMNS = frozenset({
    "token_hash", "user_id", "created_at", "expires_at",
    "last_seen_at", "device_label", "ip_masked",
})
_session_touch_lock = threading.Lock()
_session_touch_cache: dict[tuple[str, str], tuple[int | None, int]] = {}


def _session_columns(conn: sqlite3.Connection) -> set[str]:
    if getattr(conn, "postgres", False):
        return set(_PG_SESSION_COLUMNS)
    try:
        return {str(row[1]) for row in conn.execute("PRAGMA table_info(sessions)")}
    except sqlite3.Error:
        return set()


def touch_user_active(
    conn: sqlite3.Connection,
    user_id: int | None,
    at: str | None = None,
) -> None:
    """Monotonically record a user's latest activity timestamp (Asia/Shanghai)."""
    if not user_id:
        return
    stamp = (at or db.now_str()).strip()
    if not stamp:
        return
    try:
        conn.execute(
            """
            UPDATE users
            SET last_active_at = ?
            WHERE id = ? AND (last_active_at IS NULL OR last_active_at = '' OR last_active_at < ?)
            """,
            (stamp, int(user_id), stamp),
        )
    except sqlite3.Error:
        return


def create_session(
    user_id: int,
    user_agent: str | None = None,
    client_ip: str | None = None,
) -> str:
    token = secrets.token_urlsafe(32)
    now = db.now_str()
    now_ts = int(time.time())
    expires_at = now_ts + max(300, SESSION_TTL_SEC)
    with db.db() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now_ts,))
        columns = _session_columns(conn)
        record: dict[str, Any] = {
            "token_hash": _token_hash(token),
            "user_id": user_id,
            "created_at": now,
            "expires_at": expires_at,
        }
        for name, value in (
            ("last_seen_at", now_ts),
            ("device_label", summarize_user_agent(user_agent)),
            ("ip_masked", mask_ip(client_ip)),
        ):
            if name in columns:
                record[name] = value
        names = list(record)
        conn.execute(
            f"INSERT INTO sessions ({', '.join(names)}) VALUES ({', '.join('?' for _ in names)})",
            tuple(record[name] for name in names),
        )
        touch_user_active(conn, user_id, now)
    return token


def delete_session(token: str | None) -> None:
    if not token:
        return
    with db.db() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))


def list_sessions(user_id: int, current_token: str | None) -> list[dict[str, Any]]:
    """List a user's unexpired sessions without exposing full token hashes."""
    now_ts = int(time.time())
    current_hash = _token_hash(current_token) if current_token else None
    with db.db() as conn:
        columns = _session_columns(conn)
        extra = [
            f", {name}" if name in columns else f", NULL AS {name}"
            for name in ("last_seen_at", "device_label", "ip_masked")
        ]
        rows = conn.execute(
            f"""
            SELECT token_hash, created_at, expires_at{''.join(extra)}
            FROM sessions
            WHERE user_id = ? AND expires_at >= ?
            ORDER BY created_at DESC, token_hash DESC
            """,
            (user_id, now_ts),
        ).fetchall()
    sessions: list[dict[str, Any]] = []
    for row in rows:
        token_hash = str(row["token_hash"])
        raw_last_seen = row["last_seen_at"]
        try:
            last_seen_at = int(raw_last_seen) if raw_last_seen not in (None, "") else None
        except (TypeError, ValueError):
            last_seen_at = None
        sessions.append({
            "id": token_hash[:16],
            "created_at": row["created_at"],
            "expires_at": int(row["expires_at"]),
            "current": bool(current_hash and hmac.compare_digest(token_hash, current_hash)),
            "last_seen_at": last_seen_at,
            "device_label": str(row["device_label"] or "").strip() or UNKNOWN_DEVICE,
            "ip_masked": str(row["ip_masked"] or "").strip() or UNKNOWN_IP,
        })
    return sessions


def revoke_session(user_id: int, session_id: str) -> bool:
    """Delete one user-owned session by a non-ambiguous hash prefix (>=8 hex chars)."""
    if not isinstance(session_id, str):
        return False
    sid = session_id.strip().lower()
    if len(sid) < 8 or not re.fullmatch(r"[0-9a-f]+", sid):
        return False
    with db.db() as conn:
        rows = conn.execute(
            "SELECT token_hash FROM sessions WHERE user_id = ? AND substr(token_hash, 1, ?) = ?",
            (user_id, len(sid), sid),
        ).fetchall()
        if len(rows) != 1:
            return False
        target = rows[0]["token_hash"]
        deleted = conn.execute(
            "DELETE FROM sessions WHERE token_hash = ? AND user_id = ?",
            (target, user_id),
        )
        return deleted.rowcount > 0


def revoke_other_sessions(user_id: int, current_token: str | None) -> int:
    """Delete all sessions for a user except the one identified by current_token."""
    with db.db() as conn:
        if current_token:
            deleted = conn.execute(
                "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                (user_id, _token_hash(current_token)),
            )
        else:
            deleted = conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        return int(deleted.rowcount or 0)


def revoke_all_sessions() -> int:
    """Revoke every active session (global logout / rotation drill)."""
    with db.db() as conn:
        deleted = conn.execute("DELETE FROM sessions")
        return int(deleted.rowcount or 0)


def _touch_session_last_seen(
    token_hash: str,
    previous: Any,
    now_ts: int,
    user_id: int | None = None,
) -> None:
    try:
        last = int(previous) if previous not in (None, "") else None
    except (TypeError, ValueError):
        last = None
    if last is not None and last > now_ts - SESSION_LAST_SEEN_INTERVAL_SEC:
        return
    cache_key = (str(db.pg.config_dir()), token_hash)
    with _session_touch_lock:
        claimed = _session_touch_cache.get(cache_key)
        if claimed is not None and claimed[0] == last and abs(now_ts - claimed[1]) < 30:
            return
        if len(_session_touch_cache) >= 4096:
            _session_touch_cache.clear()
        _session_touch_cache[cache_key] = (last, now_ts)
    cutoff = now_ts - SESSION_LAST_SEEN_INTERVAL_SEC + 1
    try:
        with db.db() as conn:
            conn.execute(
                """
                UPDATE sessions SET last_seen_at = ?
                WHERE token_hash = ? AND (last_seen_at IS NULL OR last_seen_at < ?)
                """,
                (now_ts, token_hash, cutoff),
            )
            touch_user_active(conn, user_id, db.ts_to_cn_str(now_ts))
    except Exception:
        with _session_touch_lock:
            if _session_touch_cache.get(cache_key) == (last, now_ts):
                _session_touch_cache.pop(cache_key, None)
        # Activity tracking is best-effort; never fail or slow down authentication.
        return


def get_user_by_token(token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    now_ts = int(time.time())
    token_hash = _token_hash(token)
    with db.db() as conn:
        columns = _session_columns(conn)
        has_last_seen = "last_seen_at" in columns
        last_seen_expr = "s.last_seen_at" if has_last_seen else "NULL AS last_seen_at"
        row = conn.execute(
            f"""
            SELECT u.*, s.expires_at, {last_seen_expr}
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ?
            """,
            (token_hash,),
        ).fetchone()
        if not row:
            return None
        if int(row["expires_at"]) < now_ts:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            return None
        if not row["enabled"]:
            return None
        user = _row_to_user(row)
        previous_last_seen = row["last_seen_at"]
    if has_last_seen:
        _touch_session_last_seen(token_hash, previous_last_seen, now_ts, user_id=user["id"])
    return user


def _max_timestamp(*values: str | None) -> str:
    best = ""
    for raw in values:
        text = str(raw or "").strip()
        if text and text > best:
            best = text
    return best


def list_users(*, include_stats: bool = False) -> list[dict[str, Any]]:
    with db.db() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
        users = [_row_to_user(row) for row in rows]
        if not include_stats or not users:
            return users

        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        today_start = f"{db.today_str()} 00:00:00"
        usage_map: dict[int, dict[str, Any]] = {}
        if "gateway_usage_logs" in tables:
            for r in conn.execute(
                """
                SELECT
                    user_id,
                    COUNT(*) AS total_requests,
                    COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS total_tokens,
                    COALESCE(SUM(prompt_tokens), 0) AS total_prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS total_completion_tokens,
                    COALESCE(SUM(cache_read_tokens), 0) AS total_cache_read_tokens,
                    COALESCE(SUM(cost_od), 0) AS total_cost_od,
                    SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS today_requests,
                    COALESCE(SUM(CASE WHEN created_at >= ? THEN prompt_tokens + completion_tokens ELSE 0 END), 0) AS today_tokens,
                    COALESCE(SUM(CASE WHEN created_at >= ? THEN cost_od ELSE 0 END), 0) AS today_cost_od,
                    MAX(created_at) AS last_api_at
                FROM gateway_usage_logs
                WHERE user_id IS NOT NULL
                GROUP BY user_id
                """,
                (today_start, today_start, today_start),
            ).fetchall():
                usage_map[int(r["user_id"])] = {
                    "total_requests": int(r["total_requests"] or 0),
                    "total_tokens": int(r["total_tokens"] or 0),
                    "total_prompt_tokens": int(r["total_prompt_tokens"] or 0),
                    "total_completion_tokens": int(r["total_completion_tokens"] or 0),
                    "total_cache_read_tokens": int(r["total_cache_read_tokens"] or 0),
                    "total_cost_od": round(float(r["total_cost_od"] or 0.0), 8),
                    "today_requests": int(r["today_requests"] or 0),
                    "today_tokens": int(r["today_tokens"] or 0),
                    "today_cost_od": round(float(r["today_cost_od"] or 0.0), 8),
                    "last_api_at": str(r["last_api_at"] or ""),
                }

        session_map: dict[int, str] = {}
        if "sessions" in tables:
            sess_cols = _session_columns(conn)
            seen_expr = "MAX(last_seen_at) AS max_seen" if "last_seen_at" in sess_cols else "NULL AS max_seen"
            for r in conn.execute(
                f"SELECT user_id, {seen_expr}, MAX(created_at) AS max_created FROM sessions GROUP BY user_id"
            ).fetchall():
                uid = int(r["user_id"])
                session_map[uid] = _max_timestamp(
                    db.ts_to_cn_str(r["max_seen"]),
                    str(r["max_created"] or ""),
                )

        key_map: dict[int, tuple[int, str]] = {}
        if "gateway_keys" in tables:
            for r in conn.execute(
                "SELECT user_id, COUNT(*) AS cnt, MAX(last_used_at) AS last_used FROM gateway_keys GROUP BY user_id"
            ).fetchall():
                key_map[int(r["user_id"])] = (int(r["cnt"] or 0), str(r["last_used"] or ""))

        audit_map: dict[int, str] = {}
        if "audit_logs" in tables:
            for r in conn.execute(
                "SELECT user_id, MAX(created_at) AS last_at FROM audit_logs WHERE user_id IS NOT NULL GROUP BY user_id"
            ).fetchall():
                audit_map[int(r["user_id"])] = str(r["last_at"] or "")

        for user in users:
            uid = user["id"]
            u = usage_map.get(uid) or {}
            last_login_at = session_map.get(uid, "")
            key_count, last_key_at = key_map.get(uid, (0, ""))
            last_api_at = u.get("last_api_at", "")
            last_active_at = _max_timestamp(
                user.get("last_active_at"),
                last_login_at,
                last_api_at,
                last_key_at,
                audit_map.get(uid, ""),
            )
            user.update({
                "last_active_at": last_active_at,
                "last_api_at": last_api_at,
                "last_login_at": last_login_at,
                "today_requests": u.get("today_requests", 0),
                "today_tokens": u.get("today_tokens", 0),
                "today_cost_od": u.get("today_cost_od", 0.0),
                "total_requests": u.get("total_requests", 0),
                "total_tokens": u.get("total_tokens", 0),
                "total_prompt_tokens": u.get("total_prompt_tokens", 0),
                "total_completion_tokens": u.get("total_completion_tokens", 0),
                "total_cache_read_tokens": u.get("total_cache_read_tokens", 0),
                "total_cost_od": u.get("total_cost_od", 0.0),
                "key_count": key_count,
            })
        return users


def get_user(user_id: int) -> dict[str, Any] | None:
    with db.db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _row_to_user(row) if row else None


def update_user(
    user_id: int,
    *,
    role: str | None = None,
    permissions: list[str] | None = None,
    enabled: bool | None = None,
    content_audit: str | None = None,
) -> dict[str, Any]:
    with db.db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise KeyError("用户不存在")
        current = _row_to_user(row)
        new_role = current["role"] if role is None else role
        if new_role not in VALID_ROLES:
            raise ValueError("无效的角色")
        new_enabled = current["enabled"] if enabled is None else bool(enabled)
        if current["role"] == "superadmin" and (new_role != "superadmin" or not new_enabled):
            active_admins = conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE role = 'superadmin' AND enabled = 1 AND id != ?",
                (user_id,),
            ).fetchone()["cnt"]
            if active_admins < 1:
                raise ValueError("至少需要保留一个启用的超级管理员")
        if new_role == "superadmin":
            new_perms = list(ALL_PERMISSIONS)
        elif permissions is not None:
            new_perms = _normalize_permissions(new_role, permissions)
        elif role is not None and role != current["role"]:
            new_perms = list(ROLE_DEFAULT_PERMISSIONS[new_role])
        else:
            new_perms = current["permissions"]
        conn.execute(
            "UPDATE users SET role = ?, permissions = ?, enabled = ?, updated_at = ? WHERE id = ?",
            (new_role, json.dumps(new_perms), 1 if new_enabled else 0, db.now_str(), user_id),
        )
        if content_audit is not None:
            if content_audit not in ("off", "pending", "active"):
                raise ValueError("无效的审计状态")
            conn.execute("UPDATE users SET content_audit=? WHERE id=?", (content_audit,user_id))
        if not new_enabled:
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        if current["enabled"] != new_enabled:
            if new_enabled:
                notice_events.emit(
                    conn, user_id, "account", "账号已恢复启用",
                    "您的账号已被管理员恢复启用，可以重新登录使用。",
                )
            else:
                notice_events.emit(
                    conn, user_id, "account", "账号已被停用",
                    "您的账号已被管理员停用，暂时无法登录和使用面板。",
                )
        if current["role"] != new_role:
            notice_events.emit(
                conn, user_id, "account", "账号权限已变更",
                f"您的账号角色已由 {current['role']} 调整为 {new_role}。",
            )
        elif new_perms != current["permissions"]:
            notice_events.emit(
                conn, user_id, "account", "账号权限已更新",
                "您的账号权限已由管理员更新。",
            )
        updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _row_to_user(updated)


def has_permission(user: dict[str, Any], permission: str) -> bool:
    if user.get("role") == "superadmin":
        return True
    return permission in (user.get("permissions") or [])


def extract_token(request: Request) -> str | None:
    token = request.cookies.get(COOKIE_NAME)
    if token:
        return token
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("bearer "):
        return header[7:].strip() or None
    return None


def request_is_secure(request: Request) -> bool:
    xf = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return xf == "https" or request.url.scheme == "https"


def set_session_cookie(response: Response, token: str, *, secure: bool = False) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=max(300, SESSION_TTL_SEC),
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=COOKIE_NAME, path="/", samesite="lax")


def get_current_user_optional(request: Request) -> dict[str, Any] | None:
    return get_user_by_token(extract_token(request))


def get_current_user(request: Request) -> dict[str, Any]:
    user = get_current_user_optional(request)
    if not user:
        raise HTTPException(status_code=401, detail="请先登录",
                            headers={"X-ODAI-Session": "invalid", "Cache-Control": "no-store"})
    return user


def require_permission(permission: str):
    def _dep(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
        if not has_permission(user, permission):
            raise HTTPException(status_code=403, detail="无权执行此操作")
        return user

    return _dep
