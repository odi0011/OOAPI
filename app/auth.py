"""用户认证、会话管理与细粒度权限控制。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from typing import Any

from fastapi import Depends, HTTPException, Request, Response

from . import db

COOKIE_NAME = "odai_session"
SESSION_TTL_SEC = int(os.environ.get("ODAI_SESSION_TTL_SEC", "604800"))
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")

PERMISSION_META: list[dict[str, str]] = [
    {"key": "accounts:read", "label": "查看账户"},
    {"key": "accounts:create", "label": "添加账户"},
    {"key": "accounts:update", "label": "编辑账户"},
    {"key": "accounts:delete", "label": "删除账户"},
    {"key": "accounts:execute", "label": "测试与签到"},
    {"key": "settings:manage", "label": "系统设置"},
    {"key": "users:manage", "label": "用户与权限"},
]

ALL_PERMISSIONS: tuple[str, ...] = tuple(item["key"] for item in PERMISSION_META)
VALID_ROLES = ("superadmin", "viewer")

ROLE_DEFAULT_PERMISSIONS: dict[str, list[str]] = {
    "superadmin": list(ALL_PERMISSIONS),
    "viewer": ["accounts:read"],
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
    return {
        "id": int(row["id"]),
        "username": row["username"],
        "role": role,
        "permissions": perms,
        "enabled": bool(row["enabled"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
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
        conn.execute(
            """
            INSERT OR IGNORE INTO users (username, password_hash, role, permissions, enabled, created_at, updated_at)
            VALUES (?, ?, 'superadmin', ?, 1, ?, ?)
            """,
            (
                username,
                hash_password(password),
                json.dumps(list(ALL_PERMISSIONS)),
                now,
                now,
            ),
        )


def register_user(username: str, password: str) -> dict[str, Any]:
    uname = username.strip()
    if not USERNAME_RE.fullmatch(uname):
        raise ValueError("用户名需为 3–32 位字母、数字或 _ . -")
    if len(password) < 6 or len(password) > 128:
        raise ValueError("密码长度需为 6–128 位")
    now = db.now_str()
    pw_hash = hash_password(password)
    with db.db() as conn:
        count = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]
        role = "superadmin" if count == 0 else "viewer"
        perms = ROLE_DEFAULT_PERMISSIONS[role]
        try:
            cur = conn.execute(
                """
                INSERT INTO users (username, password_hash, role, permissions, enabled, created_at, updated_at)
                VALUES (?, ?, ?, ?, 1, ?, ?)
                """,
                (uname, pw_hash, role, json.dumps(perms), now, now),
            )
        except sqlite3.IntegrityError:
            raise ValueError("用户名已存在") from None
        row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _row_to_user(row)


def authenticate(username: str, password: str) -> dict[str, Any]:
    uname = username.strip()
    with db.db() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
    if not row or not verify_password(password, row["password_hash"]):
        raise ValueError("用户名或密码错误")
    if not row["enabled"]:
        raise ValueError("该账号已被禁用")
    return _row_to_user(row)


def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = db.now_str()
    expires_at = int(time.time()) + max(300, SESSION_TTL_SEC)
    with db.db() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (int(time.time()),))
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (_token_hash(token), user_id, now, expires_at),
        )
    return token


def delete_session(token: str | None) -> None:
    if not token:
        return
    with db.db() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))


def get_user_by_token(token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    now_ts = int(time.time())
    with db.db() as conn:
        row = conn.execute(
            """
            SELECT u.*, s.expires_at
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ?
            """,
            (_token_hash(token),),
        ).fetchone()
        if not row:
            return None
        if int(row["expires_at"]) < now_ts:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
            return None
        if not row["enabled"]:
            return None
        return _row_to_user(row)


def list_users() -> list[dict[str, Any]]:
    with db.db() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
        return [_row_to_user(row) for row in rows]


def update_user(
    user_id: int,
    *,
    role: str | None = None,
    permissions: list[str] | None = None,
    enabled: bool | None = None,
) -> dict[str, Any]:
    with db.db() as conn:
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
        if not new_enabled:
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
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


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=max(300, SESSION_TTL_SEC),
        httponly=True,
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
        raise HTTPException(status_code=401, detail="请先登录")
    return user


def require_permission(permission: str):
    def _dep(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
        if not has_permission(user, permission):
            raise HTTPException(status_code=403, detail="无权执行此操作")
        return user

    return _dep
