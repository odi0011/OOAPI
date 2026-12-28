"""Read-only earnings forecast and budget advice for hosted account owners.

All numbers are derived from the existing hosting tables and keep the same
caliber as the earnings ledger:

* ``hosting_ledger`` non-voided net ``income_od`` (pending included, refunds are
  negative rows) grouped by Shanghai calendar day.
* ``hosting_budget.effective_daily_budget`` for current daily OD budgets
  (including percent and subscription snapshot conversion).
* ``hosting_quality.quality_score`` for the 24h attributed quality score.

Nothing in this module writes to the database or changes fees / settlement
periods.  When there is no earnings/usage data the payload says so explicitly
instead of inventing a number.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Final
from zoneinfo import ZoneInfo

from . import budget as hosting_budget
from . import quality as hosting_quality

_TZ: Final = ZoneInfo("Asia/Shanghai")
_TIME_FORMAT: Final = "%Y-%m-%d %H:%M:%S"
_STEP: Final = Decimal("0.00000001")
_ACTIVE_STATES: Final = frozenset({"active", "degraded"})
_EMPTY_BUDGET: Final = Decimal(0)


def _normalize_now(now: object) -> datetime:
    try:
        return hosting_quality._normalize_now(now)
    except Exception:
        return datetime.now(_TZ)


def _timestamp(value: datetime) -> str:
    return value.strftime(_TIME_FORMAT)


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


def _decimal(value: object) -> Decimal:
    if value is None or isinstance(value, bool):
        return Decimal(0)
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(0)
    return number if number.is_finite() else Decimal(0)


def _money(value: object) -> Decimal:
    return _decimal(value).quantize(_STEP, rounding=ROUND_HALF_UP)


def _money_float(value: Decimal | None) -> float | None:
    if value is None:
        return None
    return float(_money(value))


def _int(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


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
    if isinstance(value, (int, float, Decimal)):
        try:
            epoch = float(value)
            if not math.isfinite(epoch):
                return None
            return datetime.fromtimestamp(epoch, _TZ)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        for fmt in (_TIME_FORMAT, "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(text[:19] if fmt != "%Y-%m-%d" else text[:10], fmt).replace(tzinfo=_TZ)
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


def _read_policy(conn: sqlite3.Connection) -> dict:
    from .policy import normalize_policy

    saved = {}
    if _table_exists(conn, "hosting_policy"):
        try:
            row = conn.execute(
                "SELECT value FROM hosting_policy WHERE id = 1"
            ).fetchone()
        except sqlite3.Error:
            row = None
        if row is not None:
            import json

            value = row[0]
            try:
                parsed = (
                    json.loads(value)
                    if isinstance(value, (str, bytes, bytearray))
                    else value
                )
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                saved = parsed
    return normalize_policy(saved)


def _account_fee(
    conn: sqlite3.Connection, aid: int, policy_cfg: Mapping
) -> Decimal:
    from .policy import app_policy

    app = None
    if _table_exists(conn, "accounts"):
        try:
            row = conn.execute(
                "SELECT app FROM accounts WHERE id = ?", (aid,)
            ).fetchone()
            app = row[0] if row and isinstance(row[0], str) and row[0] else None
        except sqlite3.Error:
            app = None
    fee = policy_cfg.get("fee", 5)
    if app:
        try:
            fee = app_policy(dict(policy_cfg), app).get("fee", fee)
        except Exception:
            pass
    try:
        return _decimal(fee)
    except Exception:
        return Decimal(5)


def _owner_accounts(conn: sqlite3.Connection, owner) -> list[dict]:
    if not _table_exists(conn, "hosting_accounts"):
        return []
    try:
        rows = conn.execute(
            """SELECT aid, owner, state, daily_budget_kind, daily_budget_value,
                      concurrency_limit
                 FROM hosting_accounts
                WHERE owner = ?
                ORDER BY aid ASC""",
            (owner,),
        ).fetchall()
    except sqlite3.Error:
        return []
    accounts = []
    seen = set()
    for row in rows:
        try:
            aid = int(row[0])
        except (TypeError, ValueError):
            continue
        if aid in seen:
            continue
        seen.add(aid)
        accounts.append(
            {
                "aid": aid,
                "owner": row[1],
                "state": row[2],
                "budget_kind": row[3],
                "budget_value": row[4],
                "concurrency_limit": row[5],
            }
        )
    if accounts and _table_exists(conn, "hosting"):
        try:
            aids = [item["aid"] for item in accounts]
            placeholders = ",".join("?" for _ in aids)
            shared = {
                int(row[0]): row[1]
                for row in conn.execute(
                    f"SELECT aid, shared FROM hosting WHERE aid IN ({placeholders})",
                    aids,
                )
            }
            accounts = [
                item
                for item in accounts
                if shared.get(item["aid"]) in (None, 1)
            ]
        except sqlite3.Error:
            pass
    return accounts


def _ledger_daily_rows(
    conn: sqlite3.Connection, owner, start_day: str, end_day: str
) -> list[dict]:
    if not _table_exists(conn, "hosting_ledger"):
        return []
    try:
        rows = conn.execute(
            """SELECT substr(created_at, 1, 10) AS day,
                      COALESCE(SUM(CASE WHEN kind='earn' THEN income_od ELSE 0 END), 0),
                      COALESCE(SUM(CASE WHEN kind='refund' THEN income_od ELSE 0 END), 0),
                      COALESCE(SUM(income_od), 0),
                      COALESCE(SUM(charge_od), 0),
                      COALESCE(SUM(fee_od), 0),
                      COUNT(*),
                      COALESCE(SUM(CASE WHEN kind='earn' THEN 1 ELSE 0 END), 0),
                      COALESCE(SUM(CASE WHEN kind='refund' THEN 1 ELSE 0 END), 0)
                 FROM hosting_ledger
                WHERE owner = ?
                  AND state <> 'voided'
                  AND substr(created_at, 1, 10) >= ?
                  AND substr(created_at, 1, 10) <= ?
                GROUP BY day
                ORDER BY day ASC""",
            (owner, start_day, end_day),
        ).fetchall()
    except sqlite3.Error:
        return []
    result = []
    for row in rows:
        result.append(
            {
                "date": row[0],
                "earn_od": _money(row[1]),
                "refund_od": _money(row[2]),
                "income_od": _money(row[3]),
                "charge_od": _money(row[4]),
                "fee_od": _money(row[5]),
                "entries": _int(row[6]),
                "earn_entries": _int(row[7]),
                "refund_entries": _int(row[8]),
            }
        )
    return result


def _window_summary(rows: list[dict], days: int, start_day: str) -> dict:
    selected = [row for row in rows if row["date"] >= start_day]
    income = sum((row["income_od"] for row in selected), _EMPTY_BUDGET)
    earn = sum((row["earn_od"] for row in selected), _EMPTY_BUDGET)
    refund = sum((row["refund_od"] for row in selected), _EMPTY_BUDGET)
    charge = sum((row["charge_od"] for row in selected), _EMPTY_BUDGET)
    fee = sum((row["fee_od"] for row in selected), _EMPTY_BUDGET)
    entries = sum(row["entries"] for row in selected)
    active_days = sum(1 for row in selected if row["entries"] > 0)
    avg = income / Decimal(days)
    return {
        "days": days,
        "start_date": start_day,
        "end_date": rows[-1]["date"] if selected and rows else start_day,
        "income_od": _money_float(income),
        "avg_daily_od": _money_float(avg),
        "earn_od": _money_float(earn),
        "refund_od": _money_float(refund),
        "charge_od": _money_float(charge),
        "fee_od": _money_float(fee),
        "entries": entries,
        "active_days": active_days,
        "has_data": bool(selected),
        "_income": income,
    }


def _pending_info(conn: sqlite3.Connection, owner, now_dt: datetime) -> dict:
    bucket_meta = [
        ("due", "已到期"),
        ("0_24h", "24小时内"),
        ("1_3d", "1-3天"),
        ("3_7d", "3-7天"),
        ("gt_7d", "7天以上"),
        ("unknown", "时间未知"),
    ]
    buckets = {
        key: {"key": key, "label": label, "count": 0, "income_od": _EMPTY_BUDGET}
        for key, label in bucket_meta
    }
    result = {
        "total_od": 0.0,
        "entries": 0,
        "count": 0,
        "buckets": [],
        "by_date": [],
        "next_7d_od": 0.0,
        "due_within_7d_od": 0.0,
        "overdue_od": 0.0,
        "earliest_at": None,
        "latest_at": None,
        "has_data": False,
    }
    if not _table_exists(conn, "hosting_ledger"):
        result["buckets"] = [
            {
                "key": key,
                "label": label,
                "count": 0,
                "income_od": 0.0,
            }
            for key, label in bucket_meta
        ]
        return result
    try:
        rows = conn.execute(
            """SELECT income_od, available_at, created_at
                 FROM hosting_ledger
                WHERE owner = ? AND state = 'pending'
                ORDER BY available_at ASC, id ASC""",
            (owner,),
        ).fetchall()
    except sqlite3.Error:
        rows = []
    total = _EMPTY_BUDGET
    next_7d = _EMPTY_BUDGET
    overdue = _EMPTY_BUDGET
    by_date: dict[str, dict] = {}
    valid_times: list[datetime] = []
    week_end = now_dt + timedelta(days=7)
    for row in rows:
        amount = _money(row[0])
        total += amount
        due = _parse_time(row[1])
        if due is None:
            key = "unknown"
        else:
            valid_times.append(due)
            delta = (due - now_dt).total_seconds()
            if delta <= 0:
                key = "due"
                overdue += amount
            elif delta <= 86400:
                key = "0_24h"
            elif delta <= 3 * 86400:
                key = "1_3d"
            elif delta <= 7 * 86400:
                key = "3_7d"
            else:
                key = "gt_7d"
            if due <= week_end:
                next_7d += amount
        bucket = buckets[key]
        bucket["count"] += 1
        bucket["income_od"] += amount
        date_key = (
            due.strftime("%Y-%m-%d") if due is not None else "unknown"
        )
        day_entry = by_date.setdefault(
            date_key, {"date": date_key, "count": 0, "income_od": _EMPTY_BUDGET}
        )
        day_entry["count"] += 1
        day_entry["income_od"] += amount
    ordered_buckets = []
    for key, label in bucket_meta:
        item = buckets[key]
        ordered_buckets.append(
            {
                "key": item["key"],
                "label": item["label"],
                "count": item["count"],
                "income_od": _money_float(item["income_od"]),
            }
        )
    result.update(
        {
            "total_od": _money_float(total),
            "entries": len(rows),
            "count": len(rows),
            "buckets": ordered_buckets,
            "by_date": [
                {
                    "date": item["date"],
                    "count": item["count"],
                    "income_od": _money_float(item["income_od"]),
                }
                for item in sorted(by_date.values(), key=lambda x: x["date"])
            ],
            "next_7d_od": _money_float(next_7d),
            "due_within_7d_od": _money_float(next_7d),
            "overdue_od": _money_float(overdue),
            "earliest_at": (
                min(valid_times).strftime(_TIME_FORMAT) if valid_times else None
            ),
            "latest_at": (
                max(valid_times).strftime(_TIME_FORMAT) if valid_times else None
            ),
            "has_data": bool(rows),
        }
    )
    return result


def _usage_rows(
    conn: sqlite3.Connection,
    aids: list[int],
    start_day: str,
    end_day: str,
) -> list[dict]:
    if not aids or not _table_exists(conn, "hosting_daily_usage"):
        return []
    try:
        placeholders = ",".join("?" for _ in aids)
        rows = conn.execute(
            f"""SELECT aid, day, used_od, calls, tokens, images
                  FROM hosting_daily_usage
                 WHERE aid IN ({placeholders})
                   AND day >= ? AND day <= ?
                 ORDER BY day ASC, aid ASC""",
            [*aids, start_day, end_day],
        ).fetchall()
    except sqlite3.Error:
        return []
    return [
        {
            "aid": int(row[0]),
            "day": row[1],
            "used_od": _money(row[2]),
            "calls": _int(row[3]),
            "tokens": _int(row[4]),
            "images": _int(row[5]),
        }
        for row in rows
    ]


def _ledger_usage_by_aid(
    conn: sqlite3.Connection,
    owner,
    aids: list[int],
    start_day: str,
    end_day: str,
) -> dict[int, Decimal]:
    if not aids or not _table_exists(conn, "hosting_ledger"):
        return {}
    try:
        placeholders = ",".join("?" for _ in aids)
        rows = conn.execute(
            f"""SELECT aid, COALESCE(SUM(charge_od), 0)
                  FROM hosting_ledger
                 WHERE owner = ?
                   AND aid IN ({placeholders})
                   AND state <> 'voided'
                   AND substr(created_at, 1, 10) >= ?
                   AND substr(created_at, 1, 10) <= ?
                 GROUP BY aid""",
            [owner, *aids, start_day, end_day],
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {int(row[0]): _money(row[1]) for row in rows}


def _budget_context(
    conn: sqlite3.Connection, owner, now_dt: datetime
) -> dict:
    policy_cfg = _read_policy(conn)
    accounts = _owner_accounts(conn, owner)
    aids = [item["aid"] for item in accounts]
    active = [item for item in accounts if item["state"] in _ACTIVE_STATES]
    active_aids = [item["aid"] for item in active]
    quality_map = {}
    if aids:
        try:
            quality_map = hosting_quality.quality_scores(conn, aids, now=now_dt)
        except Exception:
            quality_map = {}
    today = now_dt.date()
    today_str = today.isoformat()
    start7 = (today - timedelta(days=6)).isoformat()
    usage_rows = _usage_rows(conn, aids, start7, today_str)
    usage_by_aid: dict[int, list[dict]] = {}
    for row in usage_rows:
        usage_by_aid.setdefault(row["aid"], []).append(row)
    ledger_charge = _ledger_usage_by_aid(conn, owner, aids, start7, today_str)
    holds_by_aid: dict[int, Decimal] = {}
    if active_aids and _table_exists(conn, "hosting_budget_holds"):
        try:
            placeholders = ",".join("?" for _ in active_aids)
            rows = conn.execute(
                f"""SELECT aid, COALESCE(SUM(amount_od), 0)
                      FROM hosting_budget_holds
                     WHERE aid IN ({placeholders}) AND expires_at > ?
                     GROUP BY aid""",
                [*active_aids, float(now_dt.timestamp())],
            ).fetchall()
            holds_by_aid = {int(row[0]): _money(row[1]) for row in rows}
        except sqlite3.Error:
            holds_by_aid = {}

    details: list[dict] = []
    has_usage_data = False
    for account in accounts:
        aid = account["aid"]
        kind = account["budget_kind"]
        budget_od = None
        if kind in ("od", "percent"):
            try:
                budget_od = hosting_budget.effective_daily_budget(conn, aid)
            except Exception:
                budget_od = None
        fee = _account_fee(conn, aid, policy_cfg)
        net_ratio = (Decimal(100) - fee) / Decimal(100)
        if net_ratio < 0:
            net_ratio = Decimal(0)
        quality_payload = quality_map.get(aid)
        if not isinstance(quality_payload, Mapping):
            quality_payload = hosting_quality.neutral_quality(state=account["state"])
        try:
            quality_score = float(quality_payload.get("score", 70.0))
        except (TypeError, ValueError):
            quality_score = 70.0
        if not math.isfinite(quality_score):
            quality_score = 70.0
        quality_factor = max(0.0, min(1.0, quality_score / 100.0))

        rows = usage_by_aid.get(aid) or []
        if rows:
            has_usage_data = True
            used_today = sum(
                (row["used_od"] for row in rows if row["day"] == today_str),
                _EMPTY_BUDGET,
            )
            used_7d = sum((row["used_od"] for row in rows), _EMPTY_BUDGET)
        else:
            used_today = _EMPTY_BUDGET
            used_7d = ledger_charge.get(aid, _EMPTY_BUDGET)
            if aid in ledger_charge:
                has_usage_data = True
        details.append(
            {
                **account,
                "active": account["state"] in _ACTIVE_STATES,
                "budget_od": budget_od,
                "used_today_od": used_today,
                "used_7d_od": used_7d,
                "reserved_od": holds_by_aid.get(aid, _EMPTY_BUDGET),
                "fee_rate": fee,
                "net_ratio": net_ratio,
                "quality_score": quality_score,
                "quality_factor": quality_factor,
                "quality": quality_payload,
                "current_percent": (
                    _decimal(account.get("budget_value"))
                    if kind == "percent"
                    else None
                ),
            }
        )

    od_active = [
        item
        for item in details
        if item["active"] and item["budget_kind"] in ("od", "percent")
    ]
    token_active = [
        item
        for item in details
        if item["active"] and item["budget_kind"] == "tokens"
    ]
    daily_budget = sum(
        (item["budget_od"] or _EMPTY_BUDGET for item in od_active), _EMPTY_BUDGET
    )
    budget_net = sum(
        ((item["budget_od"] or _EMPTY_BUDGET) * item["net_ratio"] for item in od_active),
        _EMPTY_BUDGET,
    )
    quality_capacity = sum(
        (
            (item["budget_od"] or _EMPTY_BUDGET)
            * item["net_ratio"]
            * Decimal(str(item["quality_factor"]))
            for item in od_active
        ),
        _EMPTY_BUDGET,
    )
    used_today = sum(
        (item["used_today_od"] for item in od_active), _EMPTY_BUDGET
    )
    reserved = sum(
        (item["reserved_od"] for item in od_active), _EMPTY_BUDGET
    )
    used_7d = sum((item["used_7d_od"] for item in od_active), _EMPTY_BUDGET)

    weighted_quality_items = [
        item for item in od_active if (item["budget_od"] or 0) > 0
    ]
    if weighted_quality_items:
        total_weight = sum(
            (item["budget_od"] for item in weighted_quality_items), _EMPTY_BUDGET
        )
        if total_weight > 0:
            average_quality = sum(
                (
                    Decimal(str(item["quality_score"])) * item["budget_od"]
                    for item in weighted_quality_items
                ),
                _EMPTY_BUDGET,
            ) / total_weight
        else:
            average_quality = Decimal(0)
        average_quality = float(average_quality)
    elif details:
        average_quality = sum(item["quality_score"] for item in details) / len(details)
    else:
        average_quality = None

    avg_daily_usage = (
        used_7d / Decimal(7) if has_usage_data else None
    )
    utilization = None
    if has_usage_data and daily_budget > 0:
        utilization = avg_daily_usage / daily_budget  # type: ignore[operator]

    return {
        "policy": policy_cfg,
        "accounts": details,
        "active_accounts": active,
        "od_accounts": len([x for x in od_active if x["budget_kind"] == "od"]),
        "percent_accounts": len(
            [x for x in od_active if x["budget_kind"] == "percent"]
        ),
        "token_accounts": len(token_active),
        "has_od_budget": bool(od_active),
        "daily_budget_od": daily_budget,
        "budget_net_od": budget_net,
        "quality_capacity_od": quality_capacity,
        "used_today_od": used_today,
        "reserved_od": reserved,
        "remaining_today_od": daily_budget - used_today - reserved,
        "avg_daily_usage_7d_od": avg_daily_usage,
        "utilization_7d": utilization,
        "has_usage_data": has_usage_data,
        "quality_score": average_quality,
        "quality_factor": (
            average_quality / 100.0 if average_quality is not None else None
        ),
    }


def _budget_public(conn: sqlite3.Connection, context: dict) -> dict:
    policy_cfg = context["policy"]
    accounts = context["accounts"]
    return {
        "available": bool(context["has_od_budget"]),
        "reason": (
            None
            if context["has_od_budget"]
            else "暂无启用中的 OD/percent 预算账户"
        ),
        "accounts": len(accounts),
        "active_accounts": len(
            [item for item in accounts if item["active"]]
        ),
        "od_accounts": context["od_accounts"],
        "percent_accounts": context["percent_accounts"],
        "token_accounts": context["token_accounts"],
        "daily_budget_od": _money_float(context["daily_budget_od"]),
        "budget_net_od": _money_float(context["budget_net_od"]),
        "quality_adjusted_capacity_od": _money_float(
            context["quality_capacity_od"]
        ),
        "used_today_od": _money_float(context["used_today_od"]),
        "reserved_od": _money_float(context["reserved_od"]),
        "remaining_today_od": _money_float(context["remaining_today_od"]),
        "avg_daily_usage_7d_od": _money_float(context["avg_daily_usage_7d_od"]),
        "utilization_7d": (
            round(float(context["utilization_7d"]), 6)
            if context["utilization_7d"] is not None
            else None
        ),
        "quality_score": (
            round(float(context["quality_score"]), 2)
            if context["quality_score"] is not None
            else None
        ),
        "quality_factor": (
            round(float(context["quality_factor"]), 6)
            if context["quality_factor"] is not None
            else None
        ),
        "settlement_hours": policy_cfg.get("settlement_hours", 24),
    }


def owner_forecast(
    conn: sqlite3.Connection,
    owner,
    *,
    now=None,
    days: int = 30,
) -> dict:
    """Return an explainable earnings forecast for one owner.

    The forecast uses the existing ledger income caliber (non-voided net
    ``income_od``) and current effective daily budgets / quality scores.  When
    there is no recent ledger data the result is explicitly marked ``no_data``
    with ``None`` estimates rather than fabricated zeros.
    """
    now_dt = _normalize_now(now)
    today = now_dt.date()
    start30 = (today - timedelta(days=29)).isoformat()
    start7 = (today - timedelta(days=6)).isoformat()
    end_day = today.isoformat()
    rows = _ledger_daily_rows(conn, owner, start30, end_day)
    w7 = _window_summary(rows, 7, start7)
    w30 = _window_summary(rows, 30, start30)
    pending = _pending_info(conn, owner, now_dt)
    context = _budget_context(conn, owner, now_dt)
    budget_info = _budget_public(conn, context)
    policy_cfg = context["policy"]

    has_recent_data = bool(rows) or bool(pending["entries"])
    if not has_recent_data:
        for window in (w7, w30):
            window["income_od"] = None
            window["avg_daily_od"] = None
            window["earn_od"] = None
            window["refund_od"] = None
            window["charge_od"] = None
            window["fee_od"] = None
            window["entries"] = 0
            window["active_days"] = 0
            window["has_data"] = False
        reason = "近30天暂无托管收益数据，无法生成收益预测"
        forecast_payload = {
            "status": "no_data",
            "has_data": False,
            "reason": reason,
            "windows": {"7d": _strip_internal(w7), "30d": _strip_internal(w30)},
            "avg_daily_7d_od": None,
            "avg_daily_30d_od": None,
            "daily_average": {"7d": None, "30d": None},
            "pending": pending,
            "budget": budget_info,
            "expected": {
                "available": False,
                "reason": reason,
                "daily": {
                    "low_od": None,
                    "expected_od": None,
                    "high_od": None,
                },
                "next_7d": {
                    "low_od": None,
                    "expected_od": None,
                    "high_od": None,
                },
                "next_30d": {
                    "low_od": None,
                    "expected_od": None,
                    "high_od": None,
                },
                "basis": None,
                "formula": None,
            },
            "explanation": [reason],
            "fee_policy": {
                "settlement_hours": policy_cfg.get("settlement_hours", 24),
                "fee_rate": policy_cfg.get("fee", 5),
                "changed": False,
                "note": "预测仅读取现行费率与结算周期，不修改费率或结算期。",
            },
            "disclaimer": "收益预测仅供参考，不构成收益承诺。",
        }
        return forecast_payload

    avg7 = w7["_income"] / Decimal(7)
    avg30 = w30["_income"] / Decimal(30)
    avg_7_float = _money_float(avg7)
    avg_30_float = _money_float(avg30)
    if w7["entries"] > 0:
        base_daily = avg7
        basis = "7d"
    elif w30["entries"] > 0:
        base_daily = avg30
        basis = "30d"
    else:
        base_daily = _EMPTY_BUDGET
        basis = "pending_only"

    quality_score = context["quality_score"]
    if quality_score is None:
        quality_multiplier = 1.0
        effective_quality = None
    else:
        quality_multiplier = max(0.0, float(quality_score) / 70.0)
        effective_quality = float(quality_score)

    raw_center = base_daily * Decimal(str(quality_multiplier))
    if raw_center < 0:
        raw_center = _EMPTY_BUDGET
    capacity_available = bool(context["has_od_budget"])
    capacity_cap = context["quality_capacity_od"]
    if capacity_available:
        low = min(raw_center * Decimal("0.7"), capacity_cap)
        high = min(raw_center * Decimal("1.3"), capacity_cap)
    else:
        low = raw_center * Decimal("0.7")
        high = raw_center * Decimal("1.3")
    if low < 0:
        low = _EMPTY_BUDGET
    if high < low:
        high = low
    center = raw_center
    if center < low:
        center = low
    if center > high:
        center = high

    # Build horizon ranges from the already bounded daily center so expected
    # stays inside budget/quality capacity.
    daily_range = {
        "low_od": _money_float(low),
        "expected_od": _money_float(center),
        "high_od": _money_float(high),
    }
    next_7d = {
        "low_od": _money_float(min(low * Decimal(7), capacity_cap * Decimal(7)) if capacity_available else low * Decimal(7)),
        "expected_od": _money_float(min(center * Decimal(7), capacity_cap * Decimal(7)) if capacity_available else center * Decimal(7)),
        "high_od": _money_float(min(high * Decimal(7), capacity_cap * Decimal(7)) if capacity_available else high * Decimal(7)),
    }
    next_30d = {
        "low_od": _money_float(min(low * Decimal(30), capacity_cap * Decimal(30)) if capacity_available else low * Decimal(30)),
        "expected_od": _money_float(min(center * Decimal(30), capacity_cap * Decimal(30)) if capacity_available else center * Decimal(30)),
        "high_od": _money_float(min(high * Decimal(30), capacity_cap * Decimal(30)) if capacity_available else high * Decimal(30)),
    }
    formula = (
        "base_daily = 7天日均（无7天数据时用30天日均）；"
        "quality_multiplier = 当前活跃账户质量分 / 70；"
        "expected_daily = base_daily × quality_multiplier；"
        "low/high = expected_daily × 0.7 / 1.3，并受当前日预算×净收益率×质量系数的上限约束。"
    )
    explanation = [
        (
            f"近7天账本净收益日均 {avg_7_float:.8f} OD币，"
            f"近30天账本净收益日均 {avg_30_float:.8f} OD币"
            f"（按非作废 income_od 净额，含待结算，冲正计入负向）。"
        ),
        (
            f"待结算共 {pending['entries']} 笔、合计 {pending['total_od']:.8f} OD币；"
            f"其中已到期 {pending['buckets'][0]['income_od']:.8f}，"
            f"7天内到期 {pending['next_7d_od']:.8f} OD币。"
        ),
    ]
    if capacity_available:
        explanation.append(
            f"当前活跃账户日预算合计 {float(context['daily_budget_od']):.8f} OD币，"
            f"质量分均值 {quality_score if quality_score is not None else 70:.2f}"
            f"（中性基准 70），按净收益率与质量系数折算的日承载上限约 "
            f"{float(capacity_cap):.8f} OD币。"
        )
    else:
        explanation.append("当前没有启用中的 OD/percent 预算账户，预测区间未应用预算上限约束。")
    explanation.append(
        f"预计每日净收益区间 {float(low):.8f} ~ {float(high):.8f} OD币"
        f"（中枢 {float(center):.8f}），7天约 {next_7d['expected_od']:.8f}，"
        f"30天约 {next_30d['expected_od']:.8f} OD币；基准为{basis}。"
    )
    explanation.append(
        "口径：与既有 earnings 账本一致，仅使用非作废 income_od 净收益；"
        "手续费与结算周期沿用现行配置，未做任何调整。"
    )

    return {
        "status": "ok",
        "has_data": True,
        "reason": None,
        "windows": {"7d": _strip_internal(w7), "30d": _strip_internal(w30)},
        "avg_daily_7d_od": avg_7_float,
        "avg_daily_30d_od": avg_30_float,
        "daily_average": {"7d": avg_7_float, "30d": avg_30_float},
        "pending": pending,
        "budget": budget_info,
        "expected": {
            "available": True,
            "reason": None,
            "basis": basis,
            "daily": daily_range,
            "next_7d": next_7d,
            "next_30d": next_30d,
            "formula": formula,
            "inputs": {
                "base_daily_od": _money_float(base_daily),
                "quality_score": effective_quality,
                "quality_multiplier": round(quality_multiplier, 6),
                "budget_quality_capacity_od": _money_float(capacity_cap),
                "capacity_applied": capacity_available,
            },
        },
        "explanation": explanation,
        "fee_policy": {
            "settlement_hours": policy_cfg.get("settlement_hours", 24),
            "fee_rate": policy_cfg.get("fee", 5),
            "changed": False,
            "note": "预测仅读取现行费率与结算周期，不修改费率或结算期。",
        },
        "disclaimer": "收益预测仅供参考，不构成收益承诺。",
    }


def _strip_internal(window: dict) -> dict:
    return {key: value for key, value in window.items() if not key.startswith("_")}


def _recommend_account(
    account: dict,
    *,
    has_usage_data: bool,
    has_earnings_data: bool,
) -> dict:
    kind = account["budget_kind"]
    state = account["state"]
    budget = account["budget_od"]
    quality = account["quality_score"]
    if kind == "tokens":
        return {
            "action": "keep",
            "adjustment_percent": 0,
            "reason": "Token 预算账户不适用 OD 日预算/比例调整建议，请按调用量单独评估。",
        }
    if not account["active"]:
        return {
            "action": "keep",
            "adjustment_percent": 0,
            "reason": f"账户当前状态为 {state}，不参与收益预测预算调整。",
        }
    if not has_usage_data and not has_earnings_data:
        return {
            "action": "no_data",
            "adjustment_percent": 0,
            "reason": "暂无收益与用量数据，暂不调整预算。",
        }
    if budget is None:
        return {
            "action": "keep",
            "adjustment_percent": 0,
            "reason": "日预算配置无法解析，建议先检查预算设置。",
        }
    if budget <= 0:
        target = max(account["used_7d_od"] / Decimal(7), Decimal(1))
        return {
            "action": "increase",
            "adjustment_percent": 100,
            "suggested_daily_budget_od": _money_float(target),
            "reason": "当前日预算为 0，无法产生托管收益，建议设置有效日预算。",
        }
    used_7d = account["used_7d_od"]
    if has_usage_data:
        utilization = used_7d / Decimal(7) / budget
    else:
        utilization = None
    if quality < 60:
        if utilization is not None and utilization <= Decimal("0.3"):
            return {
                "action": "decrease",
                "adjustment_percent": -20,
                "reason": (
                    "质量分低于 60 且近7天预算利用率偏低，建议下调预算并优先修复质量。"
                ),
            }
        return {
            "action": "keep",
            "adjustment_percent": 0,
            "reason": "质量分低于 60，建议先改善成功率/TTFT 等质量问题，暂不提高预算。",
        }
    if utilization is not None and utilization >= Decimal("0.85"):
        return {
            "action": "increase",
            "adjustment_percent": 20,
            "reason": "近7天预算利用率达到 85% 及以上且质量分正常，可适度提高日预算。",
        }
    if utilization is not None and utilization <= Decimal("0.25"):
        return {
            "action": "decrease",
            "adjustment_percent": -20,
            "reason": "近7天预算利用率不高于 25%，预算长期闲置，建议下调日预算。",
        }
    if utilization is None:
        return {
            "action": "keep",
            "adjustment_percent": 0,
            "reason": "有收益数据但暂无日用量记录，建议维持当前预算并观察。",
        }
    return {
        "action": "keep",
        "adjustment_percent": 0,
        "reason": "近7天预算利用率处于 25%-85% 的合理区间且质量分正常，建议维持当前预算。",
    }


def budget_advice(
    conn: sqlite3.Connection,
    owner,
    *,
    now=None,
    forecast: Mapping | None = None,
) -> dict:
    """Return an explainable daily budget / percent adjustment suggestion."""
    now_dt = _normalize_now(now)
    if forecast is None:
        forecast = owner_forecast(conn, owner, now=now_dt)
    context = _budget_context(conn, owner, now_dt)
    accounts = context["accounts"]
    policy_cfg = context["policy"]
    budget_info = _budget_public(conn, context)
    has_earnings_data = bool(forecast.get("has_data"))

    if not accounts or (not context["has_usage_data"] and not has_earnings_data):
        reason = "暂无托管账户或收益/用量数据，暂不生成预算调整建议"
        return {
            "status": "no_data",
            "has_data": False,
            "reason": reason,
            "action": "no_data",
            "suggested_percent": None,
            "suggested_daily_budget_od": None,
            "adjustment_percent": None,
            "reasons": [reason],
            "recommendation": {
                "action": "no_data",
                "title": "暂无数据",
                "reason": reason,
                "adjustment_percent": None,
                "suggested_percent": None,
                "suggested_daily_budget_od": None,
                "delta_daily_budget_od": None,
                "reasons": [reason],
                "confidence": "low",
            },
            "current": {
                **budget_info,
                "accounts": len(accounts),
                "by_kind": {
                    "od": context["od_accounts"],
                    "percent": context["percent_accounts"],
                    "tokens": context["token_accounts"],
                },
            },
            "accounts": [],
            "explanation": [reason],
            "fee_policy": {
                "settlement_hours": policy_cfg.get("settlement_hours", 24),
                "changed": False,
                "note": "预算建议仅提供参考，不自动修改费率或结算周期。",
            },
        }

    account_results = []
    for item in accounts:
        rec = _recommend_account(
            item,
            has_usage_data=context["has_usage_data"],
            has_earnings_data=has_earnings_data,
        )
        adjustment = rec["adjustment_percent"]
        current_percent = item["current_percent"]
        suggested_percent = None
        if (
            item["budget_kind"] == "percent"
            and isinstance(current_percent, Decimal)
            and adjustment is not None
        ):
            new_percent = current_percent * (
                Decimal(100) + Decimal(str(adjustment))
            ) / Decimal(100)
            suggested_percent = float(
                max(Decimal(0), min(Decimal(100), _money(new_percent)))
            )
        current_budget = item["budget_od"]
        suggested_budget = rec.get("suggested_daily_budget_od")
        if suggested_budget is None and current_budget is not None and adjustment is not None:
            suggested_budget = _money_float(
                current_budget * (Decimal(100) + Decimal(str(adjustment))) / Decimal(100)
            )
        delta_budget = None
        if suggested_budget is not None and current_budget is not None:
            delta_budget = _money_float(
                _decimal(suggested_budget) - current_budget
            )
        entry = {
            "aid": item["aid"],
            "state": item["state"],
            "budget_kind": item["budget_kind"],
            "current_percent": (
                float(current_percent) if current_percent is not None else None
            ),
            "current_budget_od": _money_float(current_budget),
            "used_today_od": _money_float(item["used_today_od"]),
            "used_7d_od": _money_float(item["used_7d_od"]),
            "quality_score": round(float(item["quality_score"]), 2),
            "quality": item["quality"],
            "action": rec["action"],
            "adjustment_percent": adjustment,
            "suggested_percent": suggested_percent,
            "suggested_daily_budget_od": suggested_budget,
            "delta_daily_budget_od": delta_budget,
            "reason": rec["reason"],
        }
        account_results.append(entry)

    active_results = [
        item
        for item in account_results
        if item["budget_kind"] in ("od", "percent")
        and item["action"] != "keep"
        and item["action"] != "no_data"
    ]
    active_results.sort(
        key=lambda item: (
            abs(item["adjustment_percent"] or 0),
            item["current_budget_od"] or 0,
        ),
        reverse=True,
    )
    if active_results:
        primary = active_results[0]
        action = primary["action"]
        adjustment = primary["adjustment_percent"]
    else:
        od_results = [
            item
            for item in account_results
            if item["budget_kind"] in ("od", "percent")
        ]
        if od_results:
            primary = sorted(
                od_results,
                key=lambda item: item["current_budget_od"] or 0,
                reverse=True,
            )[0]
            action = "keep"
            adjustment = 0
        else:
            primary = account_results[0]
            action = "keep"
            adjustment = 0

    total_budget = context["daily_budget_od"]
    suggested_total = (
        _money(total_budget * (Decimal(100) + Decimal(str(adjustment))) / Decimal(100))
        if adjustment is not None
        else total_budget
    )
    if action == "no_data":
        suggested_total = total_budget
    if action == "increase" and total_budget <= 0:
        positive = [
            item["suggested_daily_budget_od"]
            for item in account_results
            if item.get("suggested_daily_budget_od")
        ]
        if positive:
            suggested_total = _decimal(sum(positive))
    suggested_percent = None
    percent_items = [
        item for item in account_results if item["budget_kind"] == "percent"
    ]
    if len(percent_items) == 1:
        suggested_percent = percent_items[0].get("suggested_percent")
    elif percent_items:
        current_percent = percent_items[0].get("current_percent")
        if current_percent is not None and adjustment is not None:
            suggested_percent = round(
                max(
                    0.0,
                    min(
                        100.0,
                        float(current_percent)
                        * (100 + adjustment)
                        / 100,
                    ),
                ),
                8,
            )

    utilization = context["utilization_7d"]
    quality_score = context["quality_score"]
    if action == "no_data":
        title = "暂无数据"
        reason = primary["reason"]
        reasons = [reason]
    elif action == "increase":
        title = "建议提高预算"
        reason = primary["reason"]
        reasons = [
            reason,
            (
                f"近7天日均用量 {float(context['avg_daily_usage_7d_od'] or 0):.8f} OD币，"
                f"当前日预算 {float(total_budget):.8f} OD币"
                + (
                    f"，利用率 {float(utilization) * 100:.1f}%"
                    if utilization is not None
                    else ""
                )
                + "。"
            ),
        ]
    elif action == "decrease":
        title = "建议下调预算"
        reason = primary["reason"]
        reasons = [
            reason,
            (
                f"近7天日均用量 {float(context['avg_daily_usage_7d_od'] or 0):.8f} OD币，"
                f"当前日预算 {float(total_budget):.8f} OD币"
                + (
                    f"，利用率 {float(utilization) * 100:.1f}%"
                    if utilization is not None
                    else ""
                )
                + "。"
            ),
        ]
    elif context["has_od_budget"]:
        title = "建议维持当前预算"
        reason = primary["reason"]
        reasons = [
            reason,
            (
                f"当前活跃账户日预算合计 {float(total_budget):.8f} OD币，"
                f"质量分均值 {float(quality_score) if quality_score is not None else 70:.2f}"
                + (
                    f"，近7天平均利用率 {float(utilization) * 100:.1f}%"
                    if utilization is not None
                    else "，暂无日用量记录"
                )
                + "。"
            ),
        ]
    else:
        title = "暂不调整 OD 日预算"
        reason = primary["reason"]
        reasons = [reason, "当前账户使用 Token 预算，不生成 OD 比例/日预算调整。"]

    suggested_daily_budget_od = _money_float(suggested_total)
    delta_daily_budget = _money_float(suggested_total - total_budget)
    confidence = (
        "low"
        if not context["has_usage_data"] or utilization is None
        else ("high" if context["has_usage_data"] and len(accounts) >= 1 else "medium")
    )
    recommendation = {
        "action": action,
        "title": title,
        "reason": reason,
        "adjustment_percent": adjustment,
        "suggested_percent": suggested_percent,
        "suggested_daily_budget_od": suggested_daily_budget_od,
        "delta_daily_budget_od": delta_daily_budget,
        "reasons": reasons,
        "confidence": confidence,
    }
    current = {
        **budget_info,
        "accounts": len(accounts),
        "od_accounts": context["od_accounts"],
        "percent_accounts": context["percent_accounts"],
        "token_accounts": context["token_accounts"],
        "by_kind": {
            "od": context["od_accounts"],
            "percent": context["percent_accounts"],
            "tokens": context["token_accounts"],
        },
    }
    explanation = list(reasons)
    explanation.append(
        "调整幅度按近7天预算利用率与当前质量分给出（利用率≥85%且质量分正常时 +20%，"
        "利用率≤25%或质量分偏低且闲置时 -20%，其余维持）；不自动修改费率/结算期。"
    )
    return {
        "status": "ok",
        "has_data": True,
        "reason": None,
        "action": action,
        "recommendation": recommendation,
        "suggested_percent": suggested_percent,
        "suggested_daily_budget_od": suggested_daily_budget_od,
        "adjustment_percent": adjustment,
        "reasons": reasons,
        "current": current,
        "accounts": account_results,
        "explanation": explanation,
        "fee_policy": {
            "settlement_hours": policy_cfg.get("settlement_hours", 24),
            "changed": False,
            "note": "预算建议仅提供参考，不自动修改费率或结算周期。",
        },
    }


def owner_insights(
    conn: sqlite3.Connection, owner, *, now=None, days: int = 30
) -> dict:
    """Combined forecast + budget advice payload for one owner."""
    now_dt = _normalize_now(now)
    forecast = owner_forecast(conn, owner, now=now_dt, days=days)
    advice = budget_advice(conn, owner, now=now_dt, forecast=forecast)
    return {
        "generated_at": _timestamp(now_dt),
        "currency": "OD",
        "forecast": forecast,
        "budget_advice": advice,
        "budget_suggestion": advice,
    }


owner_earnings_forecast = owner_forecast
owner_budget_advice = budget_advice


__all__ = [
    "budget_advice",
    "owner_budget_advice",
    "owner_earnings_forecast",
    "owner_forecast",
    "owner_insights",
]
