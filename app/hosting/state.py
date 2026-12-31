"""Hosting account state machine (phase T2, additive only).

The module only enforces legal state transitions and records an audit row in
``hosting_transitions``. It does not wire into any routes or notification code,
and it leaves transaction ownership to the caller.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Final
from zoneinfo import ZoneInfo

from .schema import ACCOUNT_STATES

ACTOR_ROLES: Final = ("owner", "admin", "system")

# from_state -> {to_state: required actor role}
LEGAL_TRANSITIONS: Final[dict[str, dict[str, str]]] = {
    "draft": {
        "pending": "owner",
        "withdrawn": "owner",
    },
    "pending": {
        "active": "admin",
        "rejected": "admin",
        "withdrawn": "owner",
        "draft": "owner",
    },
    "active": {
        "paused": "owner",
        "suspended": "admin",
        "degraded": "system",
        "withdrawn": "owner",
    },
    "paused": {
        "active": "owner",
        "suspended": "admin",
        "withdrawn": "owner",
    },
    "suspended": {
        "active": "admin",
        "withdrawn": "owner",
    },
    "degraded": {
        "active": "system",
        "paused": "owner",
        "suspended": "admin",
        "withdrawn": "owner",
    },
    "rejected": {
        "draft": "owner",
        "withdrawn": "owner",
    },
    "withdrawn": {
        "draft": "owner",
    },
}

_REASON_REQUIRED_STATES: Final = frozenset({"rejected", "suspended"})
_TZ: Final = ZoneInfo("Asia/Shanghai")


class HostingStateError(ValueError):
    """Raised when a hosting account transition is not allowed."""


def now_str() -> str:
    """Return the current timestamp in the same format as ``app.db.now_str``."""
    return datetime.now(_TZ).strftime("%Y-%m-%d %H:%M:%S")


def can_transition(from_state: str, to_state: str) -> bool:
    """Return whether ``from_state -> to_state`` is structurally legal."""
    if not isinstance(from_state, str) or not isinstance(to_state, str):
        return False
    return to_state in LEGAL_TRANSITIONS.get(from_state, {})


def _require_reason_text(reason: object) -> str | None:
    if reason is None:
        return None
    text = str(reason).strip()
    return text or None


def _actor_text(actor_id: object) -> str | None:
    if actor_id is None:
        return None
    text = str(actor_id).strip()
    return text or None


def transition(
    conn: sqlite3.Connection,
    aid: int,
    to_state: str,
    actor_id: object,
    actor_role: str,
    reason: str | None = None,
) -> str:
    """Apply a legal hosting account transition and write its audit row.

    Raises ``HostingStateError`` (a ``ValueError`` subclass) for a missing
    account, an illegal transition, a role/owner mismatch, or a missing reason
    for rejection/suspension. Failed validation never changes the account or
    inserts an audit row. The caller owns the transaction.
    """
    row = conn.execute(
        "SELECT owner, state FROM hosting_accounts WHERE aid = ?", (aid,)
    ).fetchone()
    if row is None:
        raise HostingStateError(f"托管账号不存在：{aid}")

    owner, from_state = row[0], row[1]
    required_role = LEGAL_TRANSITIONS.get(from_state, {}).get(to_state)
    if required_role is None:
        if to_state not in ACCOUNT_STATES:
            raise HostingStateError(
                f"非法状态迁移：未知的托管状态 {to_state}（{from_state} -> {to_state}）"
            )
        raise HostingStateError(f"非法状态迁移：{from_state} -> {to_state}")

    if actor_role not in ACTOR_ROLES:
        raise HostingStateError(f"无效的操作者角色：{actor_role}")
    # Superadmins can withdraw shared accounts on behalf of the owner. Audit
    # the real actor, and never permit a system job to perform this action.
    if actor_role != required_role and not (actor_role == "admin" and to_state == "withdrawn"):
        raise HostingStateError(
            f"权限不足：{from_state} -> {to_state} 需要 {required_role} 角色"
        )

    actor = _actor_text(actor_id)
    if actor is None:
        raise HostingStateError("权限不足：操作者标识不能为空")
    if actor_role == "owner":
        if owner is None or str(owner).strip() != actor:
            raise HostingStateError("权限不足：只有托管账号所有者本人可以执行该操作")

    reason_text = _require_reason_text(reason)
    if to_state in _REASON_REQUIRED_STATES and not reason_text:
        raise HostingStateError(f"状态迁移到 {to_state} 必须填写原因")

    timestamp = now_str()
    cursor = conn.execute(
        "UPDATE hosting_accounts SET state = ?, updated_at = ? "
        "WHERE aid = ? AND state = ?",
        (to_state, timestamp, aid, from_state),
    )
    if cursor.rowcount != 1:
        raise HostingStateError("状态迁移失败：账号状态已发生变化")

    conn.execute(
        """
        INSERT INTO hosting_transitions(
            aid, from_state, to_state, actor, reason, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (aid, from_state, to_state, actor, reason_text, timestamp),
    )
    return to_state
