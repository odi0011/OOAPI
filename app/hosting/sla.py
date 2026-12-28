"""Review queue SLA aggregation for the admin hosting management view.

Only aggregate timing numbers and an anonymous-ish oldest account id are
returned; owner names, emails, credentials and account profiles are never
included.  Wait starts are resolved from the existing submission/transition
timestamps without altering schema or account state.
"""

from __future__ import annotations

import sqlite3
import statistics
from datetime import datetime
from typing import Final
from zoneinfo import ZoneInfo

_TZ: Final = ZoneInfo("Asia/Shanghai")
_TIME_FORMAT: Final = "%Y-%m-%d %H:%M:%S"
DEFAULT_OVERDUE_HOURS: Final = 24


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    try:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            is not None
        )
    except sqlite3.Error:
        return False


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {
            str(row[1])
            for row in conn.execute(f"PRAGMA table_info({table})")
        }
    except sqlite3.Error:
        return set()


def _normalize_now(now: object) -> datetime:
    if now is None:
        return datetime.now(_TZ)
    if isinstance(now, datetime):
        moment = now
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_TZ)
        return moment.astimezone(_TZ)
    if isinstance(now, bool):
        return datetime.now(_TZ)
    if isinstance(now, (int, float)):
        try:
            return datetime.fromtimestamp(float(now), _TZ)
        except (OverflowError, OSError, ValueError):
            return datetime.now(_TZ)
    if isinstance(now, str):
        text = now.strip()
        for fmt in (_TIME_FORMAT, "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(
                    text[:19] if fmt != "%Y-%m-%d" else text[:10], fmt
                ).replace(tzinfo=_TZ)
            except ValueError:
                continue
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return datetime.now(_TZ)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_TZ)
        return moment.astimezone(_TZ)
    return datetime.now(_TZ)


def _parse_time(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_TZ)
        return moment.astimezone(_TZ)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), _TZ)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        for fmt in (_TIME_FORMAT, "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(
                    text[:19] if fmt != "%Y-%m-%d" else text[:10], fmt
                ).replace(tzinfo=_TZ)
            except ValueError:
                continue
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_TZ)
        return moment.astimezone(_TZ)
    return None


def _normalize_aids(aids) -> list[int]:
    result = []
    seen = set()
    for raw in aids or []:
        if isinstance(raw, bool):
            continue
        try:
            aid = int(raw)
        except (TypeError, ValueError):
            continue
        if aid <= 0 or aid in seen:
            continue
        seen.add(aid)
        result.append(aid)
    return result


def _query_rows(conn: sqlite3.Connection, sql: str, args) -> list:
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []


def _submitted_candidates(
    conn: sqlite3.Connection, aids: list[int]
) -> dict[int, tuple[int, str, str]]:
    """Return aid -> (priority, raw timestamp, source) for pending accounts."""
    if not aids:
        return {}
    candidates: dict[int, tuple[int, str, str]] = {}
    placeholders = ",".join("?" for _ in aids)

    def offer(aid, priority: int, value: object, source: str) -> None:
        if value is None:
            return
        text = str(value).strip()
        if not text:
            return
        if _parse_time(text) is None:
            return
        current = candidates.get(aid)
        if current is None or priority < current[0]:
            candidates[aid] = (priority, text, source)

    if _table_exists(conn, "hosting_accounts"):
        columns = _table_columns(conn, "hosting_accounts")
        wanted = [name for name in ("submitted_at", "updated_at", "created_at") if name in columns]
        if wanted and "aid" in columns:
            select = ", ".join(["aid", *wanted])
            rows = _query_rows(
                conn,
                f"SELECT {select} FROM hosting_accounts WHERE aid IN ({placeholders})",
                aids,
            )
            for row in rows:
                try:
                    aid = int(row[0])
                except (TypeError, ValueError):
                    continue
                for index, name in enumerate(wanted, start=1):
                    value = row[index] if index < len(row) else None
                    if name == "submitted_at":
                        offer(aid, 0, value, "hosting_accounts.submitted_at")
                    elif name == "created_at":
                        offer(aid, 2, value, "hosting_accounts.created_at")
                    else:
                        offer(aid, 4, value, "hosting_accounts.updated_at")

    if _table_exists(conn, "hosting_transitions"):
        columns = _table_columns(conn, "hosting_transitions")
        if {"aid", "to_state", "created_at"} <= columns:
            if "id" in columns:
                rows = _query_rows(
                    conn,
                    f"""SELECT t.aid, t.created_at
                          FROM hosting_transitions t
                          JOIN (
                              SELECT aid, MAX(id) AS mid
                                FROM hosting_transitions
                               WHERE aid IN ({placeholders})
                                 AND to_state = 'pending'
                               GROUP BY aid
                          ) latest ON latest.mid = t.id""",
                    aids,
                )
            else:
                rows = _query_rows(
                    conn,
                    f"""SELECT aid, MAX(created_at)
                          FROM hosting_transitions
                         WHERE aid IN ({placeholders}) AND to_state = 'pending'
                         GROUP BY aid""",
                    aids,
                )
            for row in rows:
                try:
                    aid = int(row[0])
                except (TypeError, ValueError):
                    continue
                offer(aid, 1, row[1], "hosting_transitions.pending")

    if _table_exists(conn, "accounts"):
        columns = _table_columns(conn, "accounts")
        id_col = "id" if "id" in columns else None
        wanted = [name for name in ("created_at", "updated_at") if name in columns]
        if id_col and wanted:
            select = ", ".join([id_col, *wanted])
            rows = _query_rows(
                conn,
                f"SELECT {select} FROM accounts WHERE id IN ({placeholders})",
                aids,
            )
            for row in rows:
                try:
                    aid = int(row[0])
                except (TypeError, ValueError):
                    continue
                for index, name in enumerate(wanted, start=1):
                    value = row[index] if index < len(row) else None
                    if name == "created_at":
                        offer(aid, 3, value, "accounts.created_at")
                    else:
                        offer(aid, 5, value, "accounts.updated_at")

    return candidates


def pending_wait_details(
    conn: sqlite3.Connection,
    aids,
    *,
    now=None,
    overdue_hours: float = DEFAULT_OVERDUE_HOURS,
) -> dict[int, dict]:
    """Return wait details keyed by aid for the given pending account ids."""
    now_dt = _normalize_now(now)
    try:
        threshold = float(overdue_hours)
    except (TypeError, ValueError):
        threshold = float(DEFAULT_OVERDUE_HOURS)
    if threshold < 0:
        threshold = float(DEFAULT_OVERDUE_HOURS)
    aid_list = _normalize_aids(aids)
    candidates = _submitted_candidates(conn, aid_list)
    result: dict[int, dict] = {}
    for aid in aid_list:
        candidate = candidates.get(aid)
        submitted_at = candidate[1] if candidate else None
        source = candidate[2] if candidate else None
        moment = _parse_time(submitted_at) if submitted_at else None
        if moment is not None:
            wait_seconds = max(0.0, (now_dt - moment).total_seconds())
            wait_hours = wait_seconds / 3600.0
            overdue = wait_seconds > threshold * 3600.0
        else:
            wait_seconds = None
            wait_hours = None
            overdue = False
        result[aid] = {
            "aid": aid,
            "submitted_at": submitted_at,
            "submitted_source": source,
            "wait_seconds": (
                round(wait_seconds, 2) if wait_seconds is not None else None
            ),
            "wait_hours": (
                round(wait_hours, 4) if wait_hours is not None else None
            ),
            "overdue": bool(overdue),
        }
    return result


def summarize_review_sla(
    details: dict[int, dict],
    *,
    now=None,
    overdue_hours: float = DEFAULT_OVERDUE_HOURS,
) -> dict:
    """Aggregate wait details into non-sensitive SLA statistics."""
    now_dt = _normalize_now(now)
    try:
        threshold = float(overdue_hours)
    except (TypeError, ValueError):
        threshold = float(DEFAULT_OVERDUE_HOURS)
    if threshold < 0:
        threshold = float(DEFAULT_OVERDUE_HOURS)

    items = []
    for aid, detail in sorted((details or {}).items()):
        if not isinstance(detail, dict):
            continue
        items.append((aid, detail))

    waits: list[tuple[int, float, dict]] = []
    unknown_wait = 0
    for aid, detail in items:
        raw = detail.get("wait_seconds")
        try:
            seconds = float(raw)
        except (TypeError, ValueError):
            seconds = None
        if seconds is None or seconds < 0:
            unknown_wait += 1
            continue
        waits.append((aid, seconds, detail))

    values = [seconds for _, seconds, _ in waits]
    count = len(items)
    overdue = sum(
        1 for _, seconds, _ in waits if seconds > threshold * 3600.0
    )
    if values:
        max_wait = max(values)
        avg_wait = sum(values) / len(values)
        median_wait = statistics.median(values)
        oldest_aid, oldest_seconds, oldest_detail = max(
            waits, key=lambda item: (item[1], -item[0])
        )
        oldest = {
            "aid": oldest_aid,
            "submitted_at": oldest_detail.get("submitted_at"),
            "wait_seconds": round(oldest_seconds, 2),
            "wait_hours": round(oldest_seconds / 3600.0, 4),
        }
    else:
        max_wait = avg_wait = median_wait = 0.0
        oldest = None

    def bucket(seconds: float | None) -> str:
        if seconds is None:
            return "unknown"
        if seconds < 3600:
            return "under_1h"
        if seconds < 6 * 3600:
            return "1h_to_6h"
        if seconds <= 24 * 3600:
            return "6h_to_24h"
        return "over_24h"

    buckets = {
        "under_1h": 0,
        "1h_to_6h": 0,
        "6h_to_24h": 0,
        "over_24h": 0,
        "unknown": 0,
    }
    for aid, detail in items:
        raw = detail.get("wait_seconds")
        try:
            seconds = float(raw)
        except (TypeError, ValueError):
            seconds = None
        buckets[bucket(seconds)] += 1

    return {
        "pending": count,
        "pending_count": count,
        "count": count,
        "overdue_hours": threshold,
        "overdue": overdue,
        "overdue_count": overdue,
        "longest_wait_seconds": round(max_wait, 2),
        "max_wait_seconds": round(max_wait, 2),
        "longest_wait_hours": round(max_wait / 3600.0, 4),
        "max_wait_hours": round(max_wait / 3600.0, 4),
        "average_wait_seconds": round(avg_wait, 2),
        "avg_wait_seconds": round(avg_wait, 2),
        "average_wait_hours": round(avg_wait / 3600.0, 4),
        "avg_wait_hours": round(avg_wait / 3600.0, 4),
        "median_wait_seconds": round(median_wait, 2),
        "median_wait_hours": round(median_wait / 3600.0, 4),
        "buckets": buckets,
        "oldest": oldest,
        "oldest_aid": oldest["aid"] if oldest else None,
        "unknown_wait": unknown_wait,
        "generated_at": now_dt.strftime(_TIME_FORMAT),
    }


def _pending_aids(conn: sqlite3.Connection) -> list[int]:
    aids: list[int] = []
    drafts: set[int] = set()
    if _table_exists(conn, "hosting_drafts"):
        rows = _query_rows(conn, "SELECT aid FROM hosting_drafts", ())
        drafts = {int(row[0]) for row in rows if row and row[0] is not None}
    if _table_exists(conn, "hosting_accounts"):
        columns = _table_columns(conn, "hosting_accounts")
        if {"aid", "state"} <= columns:
            rows = _query_rows(
                conn,
                "SELECT aid FROM hosting_accounts WHERE state = 'pending'",
                (),
            )
            for row in rows:
                try:
                    aid = int(row[0])
                except (TypeError, ValueError):
                    continue
                if aid not in drafts:
                    aids.append(aid)
    if _table_exists(conn, "accounts"):
        columns = _table_columns(conn, "accounts")
        if {"id", "pending_by"} <= columns:
            rows = _query_rows(
                conn,
                "SELECT id FROM accounts WHERE pending_by IS NOT NULL",
                (),
            )
            for row in rows:
                try:
                    aid = int(row[0])
                except (TypeError, ValueError):
                    continue
                if aid not in drafts:
                    aids.append(aid)
    return _normalize_aids(aids)


def review_sla(
    conn: sqlite3.Connection,
    *,
    now=None,
    overdue_hours: float = DEFAULT_OVERDUE_HOURS,
    rows=None,
    aids=None,
) -> dict:
    """Return review queue SLA aggregate for pending accounts.

    ``rows`` or ``aids`` may be supplied by the admin overview so the same
    account-pool perspective is used without re-querying membership.
    """
    if aids is not None:
        aid_list = _normalize_aids(aids)
    elif rows is not None:
        aid_list = _normalize_aids(
            [
                row.get("aid") if isinstance(row, dict) else row
                for row in (rows or [])
            ]
        )
    else:
        aid_list = _pending_aids(conn)
    details = pending_wait_details(
        conn, aid_list, now=now, overdue_hours=overdue_hours
    )
    return summarize_review_sla(
        details, now=now, overdue_hours=overdue_hours
    )


queue_sla = review_sla
summarize_sla = summarize_review_sla


__all__ = [
    "DEFAULT_OVERDUE_HOURS",
    "pending_wait_details",
    "queue_sla",
    "review_sla",
    "summarize_review_sla",
    "summarize_sla",
]
