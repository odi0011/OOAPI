"""Batched data retention cleanup and read-only storage reporting.

Deletion is intentionally bounded: each batch deletes at most ``BATCH_SIZE``
rows in its own short transaction opened through :func:`db.db`, and one run
handles at most ``MAX_BATCHES`` batches per table. ``schedule_marks`` stays on
its existing ``db.cleanup_marks`` path and is not duplicated here.

Day-based policies are configured through environment variables. Invalid
values fall back to the default, and values ``<= 0`` disable that cleanup.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import db

log = logging.getLogger("signin_panel.retention")

BATCH_SIZE = 1000
MAX_BATCHES = 20

DAY_POLICIES: dict[str, tuple[int, str]] = {
    "gateway_usage_logs": (180, "ODAI_RETENTION_GATEWAY_USAGE_LOGS_DAYS"),
    "runs": (90, "ODAI_RETENTION_RUNS_DAYS"),
    "chats": (90, "ODAI_RETENTION_CHATS_DAYS"),
    "audit_logs": (365, "ODAI_RETENTION_AUDIT_LOGS_DAYS"),
}

HOLD_EXPIRY_TABLES: tuple[str, ...] = (
    "gateway_charge_holds",
    "hosting_budget_holds",
)

EXPIRY_TABLES: tuple[str, ...] = (
    "sessions",
    "email_codes",
    "oauth_states",
    "request_limits",
    "gateway_rpm_events",
    "test_traces",
    "hosting_requests",
    *HOLD_EXPIRY_TABLES,
)

MANAGED_TABLES: tuple[str, ...] = (*DAY_POLICIES.keys(), *EXPIRY_TABLES)

_state_lock = threading.Lock()
_last_cleanup: dict[str, Any] | None = None


def _parse_days(raw: str | None, default: int) -> int:
    if raw is None:
        return default
    text = str(raw).strip()
    if not text:
        return default
    try:
        value = int(text)
    except (TypeError, ValueError, OverflowError):
        return default
    return 0 if value <= 0 else value


def _policy_days(env_name: str, default: int) -> int:
    return _parse_days(os.getenv(env_name), default)


def policies() -> dict[str, dict[str, Any]]:
    """Return the effective retention policy for every managed table."""
    result: dict[str, dict[str, Any]] = {}
    for table, (default, env_name) in DAY_POLICIES.items():
        days = _policy_days(env_name, default)
        result[table] = {"mode": "days", "days": days, "enabled": days > 0}
    for table in EXPIRY_TABLES:
        result[table] = {"mode": "expiry", "days": None, "enabled": True}
    return result


def _normalize_now(now: datetime | None) -> datetime:
    current = now or db.now_cn()
    if current.tzinfo is None:
        current = current.replace(tzinfo=db.TZ)
    return current


def _expiry_query(table: str, now: datetime) -> tuple[str, tuple[Any, ...]]:
    now_ts = now.timestamp()
    if table in ("sessions", "email_codes", "oauth_states"):
        return "expires_at < ?", (int(now_ts),)
    if table == "request_limits":
        return "until_ts <= ?", (int(now_ts),)
    if table == "gateway_rpm_events":
        return "ts < ?", (now_ts - 3600.0,)
    if table == "test_traces":
        return "expires <= ?", (int(now_ts),)
    if table == "hosting_requests":
        return "log_id IS NULL AND expires <= ?", (int(now_ts),)
    if table in HOLD_EXPIRY_TABLES:
        return "expires_at <= ?", (int(now_ts),)
    raise ValueError(f"unknown expiry table: {table}")


def _table_exists(table: str) -> bool:
    with db.db() as conn:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
    return row is not None


def _delete_batched(
    table: str,
    condition: str,
    params: tuple[Any, ...],
    *,
    key_column: str,
) -> int:
    if not _table_exists(table):
        return 0
    if key_column == "rowid" and db.pg.configured():
        key_column = "ctid"
    sql = (
        f'DELETE FROM "{table}" WHERE {key_column} IN ('
        f'SELECT {key_column} FROM "{table}" WHERE {condition} LIMIT ?)'
    )
    total = 0
    # db.db() yields a fresh connection per batch and commits when the context
    # exits, so each DELETE is its own short transaction and releases its lock.
    for _ in range(MAX_BATCHES):
        with db.db() as conn:
            cur = conn.execute(sql, (*params, BATCH_SIZE))
            deleted = max(0, int(cur.rowcount or 0))
        total += deleted
        if deleted < BATCH_SIZE:
            break
    return total


def cleanup_expired_holds(now: datetime | None = None) -> dict[str, int]:
    """Delete expired gateway/hosting holds in bounded short transactions.

    Hosting budget/concurrency checks and gateway charge checks already ignore
    expired holds (``expires_at > now``); deleting them only reclaims stale rows.
    Missing tables and per-table SQLite errors are tolerated.
    """
    current = _normalize_now(now)
    counts: dict[str, int] = {}
    for table in HOLD_EXPIRY_TABLES:
        condition, params = _expiry_query(table, current)
        try:
            counts[table] = _delete_batched(
                table, condition, params, key_column="rowid"
            )
        except sqlite3.Error as exc:
            log.warning("过期 hold 清理失败 %s: %s", table, type(exc).__name__)
            counts[table] = 0
    return counts


def _last_cleanup_copy() -> dict[str, Any] | None:
    with _state_lock:
        if _last_cleanup is None:
            return None
        return {
            "at": _last_cleanup["at"],
            "deleted": dict(_last_cleanup["deleted"]),
            "total": _last_cleanup["total"],
        }


def last_cleanup() -> dict[str, Any] | None:
    """Return the most recent cleanup summary held in this process."""
    return _last_cleanup_copy()


def run_retention(now: datetime | None = None) -> dict[str, int]:
    """Delete expired/over-retention rows in bounded batches.

    Returns a dict with one deletion count per managed table. Missing tables
    (older databases) are skipped and report zero.
    """
    global _last_cleanup
    current = _normalize_now(now)
    timestamp = current.strftime("%Y-%m-%d %H:%M:%S")
    policy = policies()
    counts: dict[str, int] = {table: 0 for table in MANAGED_TABLES}

    for table in DAY_POLICIES:
        days = int(policy[table]["days"])
        if days <= 0:
            continue
        cutoff = (current - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        counts[table] = _delete_batched(
            table, "created_at < ?", (cutoff,), key_column="id"
        )

    for table in EXPIRY_TABLES:
        condition, params = _expiry_query(table, current)
        counts[table] = _delete_batched(
            table, condition, params, key_column="rowid"
        )

    summary = {
        "at": timestamp,
        "deleted": dict(counts),
        "total": sum(counts.values()),
    }
    with _state_lock:
        _last_cleanup = summary
    return counts


def _db_stats() -> dict[str, int]:
    if db.pg.configured():
        with db.db() as conn:
            size, block = conn.execute("SELECT pg_database_size(current_database()),current_setting('block_size')::int").fetchone()
        return {"size_bytes": size, "page_count": size // block, "page_size": block,
                "freelist_count": 0, "freelist_bytes": 0, "backend": "postgresql"}
    size_bytes = 0
    try:
        size_bytes = int(Path(db.DB_PATH).stat().st_size)
    except OSError:
        pass
    with db.db() as conn:
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
        freelist_count = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 0)
    return {
        "size_bytes": size_bytes,
        "page_count": page_count,
        "freelist_count": freelist_count,
        "page_size": page_size,
        "freelist_bytes": freelist_count * page_size,
    }


def _table_stats() -> dict[str, dict[str, Any]]:
    with db.db() as conn:
        existing = {
            str(row["name"])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if db.pg.configured():
            result = {}
            for table in MANAGED_TABLES:
                rows, size = (None, None)
                if table in existing:
                    rows, size = conn.execute(f'SELECT COUNT(*), pg_total_relation_size(?::regclass) FROM "{table}"', (table,)).fetchone()
                result[table] = {"exists": table in existing, "rows": rows, "bytes": size}
            return result
        dbstat = True
        try:
            conn.execute(
                "SELECT sum(pgsize) FROM dbstat WHERE name=?",
                ("sqlite_master",),
            ).fetchone()
        except sqlite3.Error:
            dbstat = False

        result: dict[str, dict[str, Any]] = {}
        for table in MANAGED_TABLES:
            if table not in existing:
                result[table] = {"exists": False, "rows": None, "bytes": None}
                continue
            rows = int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            size: int | None = None
            if dbstat:
                try:
                    row = conn.execute(
                        "SELECT sum(pgsize) FROM dbstat WHERE name=?", (table,)
                    ).fetchone()
                    size = int(row[0] or 0) if row else 0
                except sqlite3.Error:
                    dbstat = False
                    size = None
            result[table] = {"exists": True, "rows": rows, "bytes": size}
    return result


def report() -> dict[str, Any]:
    """Read-only storage and retention overview for the admin API."""
    return {
        "generated_at": db.now_str(),
        "db": _db_stats(),
        "tables": _table_stats(),
        "policies": policies(),
        "last_cleanup": last_cleanup(),
    }
