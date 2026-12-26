"""Daily budget holds and usage accounting for hosted accounts (phase T3).

This module is pure storage logic: callers own the transaction, and no
network/upstream calls are made here. Monetary values are stored as REAL to
match the SQLite schema and converted through 8-decimal ``Decimal`` values at
the boundaries. Days and audit timestamps use Asia/Shanghai time.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Final
from zoneinfo import ZoneInfo

HOLD_TTL_SECONDS: Final = 1200

_STEP: Final = Decimal("0.00000001")
_TZ: Final = ZoneInfo("Asia/Shanghai")
_ACTIVE_STATES: Final = frozenset({"active", "degraded"})
_DEFAULT_CONCURRENCY: Final = 3


class HostingBudgetError(ValueError):
    """Raised when a hosting budget operation violates a precondition."""


def _decimal(value: object, field: str) -> Decimal:
    if value is None:
        return Decimal(0)
    if isinstance(value, bool):
        raise HostingBudgetError(f"{field} 必须是数值")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise HostingBudgetError(f"{field} 必须是数值") from None
    if not result.is_finite():
        raise HostingBudgetError(f"{field} 必须是有限数值")
    return result


def _nonneg_money(value: object, field: str) -> Decimal:
    result = _decimal(value, field)
    if result < 0:
        raise HostingBudgetError(f"{field} 不得为负")
    return result.quantize(_STEP, rounding=ROUND_HALF_UP)


def _nonneg_int(value: object, field: str) -> int:
    result = _decimal(value, field)
    if result < 0:
        raise HostingBudgetError(f"{field} 不得为负")
    if result != result.to_integral_value():
        raise HostingBudgetError(f"{field} 必须是非负整数")
    return int(result)


def _stored_decimal(value: object) -> Decimal:
    if value is None:
        return Decimal(0)
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(0)
    return result if result.is_finite() else Decimal(0)


def _money_float(value: Decimal) -> float:
    return float(value.quantize(_STEP, rounding=ROUND_HALF_UP))


def _round_money(value: Decimal) -> Decimal:
    return value.quantize(_STEP, rounding=ROUND_HALF_UP)


def _normalize_now(now: object) -> int | float:
    if now is None:
        return time.time()
    if isinstance(now, bool):
        raise HostingBudgetError("时间戳无效")
    try:
        value = float(now)
    except (TypeError, ValueError):
        raise HostingBudgetError("时间戳无效") from None
    if not math.isfinite(value):
        raise HostingBudgetError("时间戳无效")
    return int(value) if value.is_integer() else value


def _day_for(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), _TZ).strftime("%Y-%m-%d")


def _today() -> str:
    return datetime.now(_TZ).strftime("%Y-%m-%d")


def _timestamp_for(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), _TZ).strftime("%Y-%m-%d %H:%M:%S")


def _flag(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no")
    return bool(value)


def _concurrency_limit(value: object) -> int:
    if value is None or isinstance(value, bool):
        return _DEFAULT_CONCURRENCY
    try:
        number = float(value)
    except (TypeError, ValueError):
        return _DEFAULT_CONCURRENCY
    if not math.isfinite(number):
        return _DEFAULT_CONCURRENCY
    return max(1, min(10, int(number)))


def _image_limit(value: object) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(number):
        return 0
    return max(0, int(number))


def _policy(conn: sqlite3.Connection) -> dict:
    from .policy import normalize_policy

    try:
        row = conn.execute(
            "SELECT value FROM hosting_policy WHERE id = 1"
        ).fetchone()
    except sqlite3.Error:
        row = None
    saved = {}
    if row is not None:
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


def _account_app(conn: sqlite3.Connection, aid: int) -> str | None:
    try:
        row = conn.execute(
            "SELECT app FROM accounts WHERE id = ?", (aid,)
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    app = row[0]
    return app if isinstance(app, str) and app else None


def _effective_max_concurrency(conn: sqlite3.Connection, aid: int) -> int | None:
    from .policy import app_policy

    try:
        app = _account_app(conn, aid)
        if not app:
            return None
        value = app_policy(_policy(conn), app).get("max_concurrency")
    except Exception:
        return None
    if type(value) is not int or not 1 <= value <= 10:
        return None
    return value


def _get_account(conn: sqlite3.Connection, aid: int):
    row = conn.execute(
        """SELECT owner, state, daily_budget_kind, daily_budget_value,
                  concurrency_limit, allow_self_use, image_daily_limit
             FROM hosting_accounts WHERE aid = ?""",
        (aid,),
    ).fetchone()
    if row is None:
        raise HostingBudgetError(f"托管账号不存在：{aid}")
    return row


def effective_daily_budget(
    conn: sqlite3.Connection, aid: int
) -> Decimal | None:
    """Return today's effective OD budget, or None for token budgets."""
    row = conn.execute(
        "SELECT daily_budget_kind, daily_budget_value FROM hosting_accounts WHERE aid = ?",
        (aid,),
    ).fetchone()
    if row is None:
        raise HostingBudgetError(f"托管账号不存在：{aid}")

    kind = row[0]
    value = _stored_decimal(row[1])
    if kind == "tokens":
        return None
    if kind == "od":
        return _round_money(value)
    if kind == "percent":
        snapshot = conn.execute(
            """SELECT amount FROM hosting_quota_snapshots
                WHERE aid = ?
                ORDER BY captured_at DESC, rowid DESC
                LIMIT 1""",
            (aid,),
        ).fetchone()
        if snapshot is None or snapshot[0] is None:
            return _round_money(Decimal(0))
        amount = _stored_decimal(snapshot[0])
        return _round_money(amount * value / Decimal(100))
    raise HostingBudgetError(f"未知的日预算类型：{kind}")


def _hold_dict(row) -> dict:
    return {
        "request_id": row[0],
        "aid": row[1],
        "amount_od": _money_float(_stored_decimal(row[2])),
        "expires_at": row[3],
        "est_tokens": int(row[4] or 0),
        "est_images": int(row[5] or 0),
    }


def reserve(
    conn: sqlite3.Connection,
    request_id: str,
    aid: int,
    amount_od,
    *,
    est_tokens=0,
    est_images=0,
    requester_id=None,
    now=None,
    ttl=HOLD_TTL_SECONDS,
) -> dict:
    """Reserve budget/concurrency for one request, writing a budget hold."""
    now_value = _normalize_now(now)
    amount = _nonneg_money(amount_od, "amount_od")
    est_tokens_value = _nonneg_int(est_tokens, "est_tokens")
    est_images_value = _nonneg_int(est_images, "est_images")
    ttl_value = _decimal(ttl, "ttl")
    if ttl_value < 0:
        raise HostingBudgetError("ttl 不得为负")
    ttl_value = float(ttl_value)

    # Expired holds for this account no longer consume concurrency or budget.
    conn.execute(
        "DELETE FROM hosting_budget_holds WHERE aid = ? AND expires_at <= ?",
        (aid, now_value),
    )

    account = _get_account(conn, aid)
    owner, state, kind, budget_value, concurrency_raw, allow_self, image_raw = account

    existing = conn.execute(
        """SELECT request_id, aid, amount_od, expires_at, est_tokens, est_images
             FROM hosting_budget_holds WHERE request_id = ?""",
        (request_id,),
    ).fetchone()
    if existing is not None:
        existing_aid = existing[1]
        existing_amount = _round_money(_stored_decimal(existing[2]))
        if existing_aid == aid and existing_amount == amount:
            return _hold_dict(existing)
        raise HostingBudgetError(f"预留请求已存在且参数不一致：{request_id}")

    if state not in _ACTIVE_STATES:
        raise HostingBudgetError(f"托管账号当前状态不可预留：{state}")

    if (
        requester_id is not None
        and owner is not None
        and str(requester_id).strip() == str(owner).strip()
        and not _flag(allow_self)
    ):
        raise HostingBudgetError("托管账号未开启自用")

    concurrency_limit = _concurrency_limit(concurrency_raw)
    policy_limit = _effective_max_concurrency(conn, aid)
    if policy_limit is not None:
        concurrency_limit = min(concurrency_limit, policy_limit)
    in_flight_row = conn.execute(
        """SELECT COUNT(*), COALESCE(SUM(amount_od), 0),
                  COALESCE(SUM(est_tokens), 0), COALESCE(SUM(est_images), 0)
             FROM hosting_budget_holds
            WHERE aid = ? AND expires_at > ?""",
        (aid, now_value),
    ).fetchone()
    in_flight = int(in_flight_row[0] or 0)
    reserved_od = _round_money(_stored_decimal(in_flight_row[1]))
    reserved_tokens = int(in_flight_row[2] or 0)
    reserved_images = int(in_flight_row[3] or 0)

    if in_flight >= concurrency_limit:
        raise HostingBudgetError("托管账号并发已达上限")

    day = _day_for(now_value)
    usage = conn.execute(
        """SELECT used_od, calls, tokens, images
             FROM hosting_daily_usage WHERE aid = ? AND day = ?""",
        (aid, day),
    ).fetchone()
    if usage is None:
        used_od = Decimal(0)
        used_tokens = 0
        used_images = 0
    else:
        used_od = _round_money(_stored_decimal(usage[0]))
        used_tokens = int(usage[2] or 0)
        used_images = int(usage[3] or 0)

    if kind in ("od", "percent"):
        budget = effective_daily_budget(conn, aid)
        if budget is None:
            raise HostingBudgetError("日预算配置无效")
        if used_od + reserved_od + amount > budget:
            raise HostingBudgetError("超出日预算")
    elif kind == "tokens":
        budget = _stored_decimal(budget_value)
        if Decimal(used_tokens + reserved_tokens + est_tokens_value) > budget:
            raise HostingBudgetError("超出日 token 预算")
    else:
        raise HostingBudgetError(f"未知的日预算类型：{kind}")

    image_limit = _image_limit(image_raw)
    if (
        image_limit > 0
        and used_images + reserved_images + est_images_value > image_limit
    ):
        raise HostingBudgetError("超出图片日上限")

    expires_at = now_value + ttl_value
    conn.execute(
        """INSERT INTO hosting_budget_holds(
               request_id, aid, amount_od, expires_at, est_tokens, est_images
           ) VALUES (?, ?, ?, ?, ?, ?)""",
        (
            request_id,
            aid,
            _money_float(amount),
            expires_at,
            est_tokens_value,
            est_images_value,
        ),
    )
    return {
        "request_id": request_id,
        "aid": aid,
        "amount_od": _money_float(amount),
        "expires_at": expires_at,
        "est_tokens": est_tokens_value,
        "est_images": est_images_value,
    }


def settle(
    conn: sqlite3.Connection,
    request_id: str,
    actual_od,
    *,
    aid=None,
    tokens=0,
    images=0,
    now=None,
) -> dict:
    """Delete the hold (if any) and add actual usage to the day's totals."""
    now_value = _normalize_now(now)
    actual = _nonneg_money(actual_od, "actual_od")
    token_count = _nonneg_int(tokens, "tokens")
    image_count = _nonneg_int(images, "images")

    hold = conn.execute(
        "SELECT aid FROM hosting_budget_holds WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    if hold is not None:
        target_aid = hold[0]
    elif aid is not None:
        target_aid = aid
    else:
        raise HostingBudgetError(f"预留不存在且未提供托管账号：{request_id}")

    account = _get_account(conn, target_aid)
    if hold is not None:
        conn.execute(
            "DELETE FROM hosting_budget_holds WHERE request_id = ?",
            (request_id,),
        )

    day = _day_for(now_value)
    row = conn.execute(
        """SELECT used_od, calls, tokens, images
             FROM hosting_daily_usage WHERE aid = ? AND day = ?""",
        (target_aid, day),
    ).fetchone()
    if row is None:
        previous_used = Decimal(0)
        previous_calls = 0
        previous_tokens = 0
        previous_images = 0
    else:
        previous_used = _stored_decimal(row[0])
        previous_calls = int(row[1] or 0)
        previous_tokens = int(row[2] or 0)
        previous_images = int(row[3] or 0)

    new_used = _round_money(previous_used + actual)
    new_calls = previous_calls + 1
    new_tokens = previous_tokens + token_count
    new_images = previous_images + image_count
    if row is None:
        conn.execute(
            """INSERT INTO hosting_daily_usage(
                   aid, day, used_od, calls, tokens, images
               ) VALUES (?, ?, ?, ?, ?, ?)""",
            (
                target_aid,
                day,
                _money_float(new_used),
                new_calls,
                new_tokens,
                new_images,
            ),
        )
    else:
        conn.execute(
            """UPDATE hosting_daily_usage
                  SET used_od = ?, calls = ?, tokens = ?, images = ?
                WHERE aid = ? AND day = ?""",
            (
                _money_float(new_used),
                new_calls,
                new_tokens,
                new_images,
                target_aid,
                day,
            ),
        )

    owner, state, kind, budget_value, concurrency_raw, allow_self, image_raw = account
    if kind in ("od", "percent"):
        budget = effective_daily_budget(conn, target_aid)
        over_budget = budget is not None and new_used > budget
    elif kind == "tokens":
        over_budget = Decimal(new_tokens) > _stored_decimal(budget_value)
    else:
        over_budget = False

    auto_paused = False
    if over_budget and state in _ACTIVE_STATES:
        timestamp = _timestamp_for(now_value)
        cursor = conn.execute(
            """UPDATE hosting_accounts
                  SET state = 'paused', updated_at = ?
                WHERE aid = ? AND state IN ('active', 'degraded')""",
            (timestamp, target_aid),
        )
        if cursor.rowcount == 1:
            conn.execute(
                """INSERT INTO hosting_transitions(
                       aid, from_state, to_state, actor, reason, created_at
                   ) VALUES (?, ?, 'paused', 'system', 'daily_budget_exceeded', ?)""",
                (target_aid, state, timestamp),
            )
            auto_paused = True

    return {
        "aid": target_aid,
        "day": day,
        "used_od": _money_float(new_used),
        "calls": new_calls,
        "tokens": new_tokens,
        "images": new_images,
        "over_budget": bool(over_budget),
        "auto_paused": auto_paused,
    }


def release(conn: sqlite3.Connection, request_id: str) -> bool:
    """Delete a hold without recording usage. Idempotent."""
    cursor = conn.execute(
        "DELETE FROM hosting_budget_holds WHERE request_id = ?",
        (request_id,),
    )
    return cursor.rowcount > 0


def expire_holds(conn: sqlite3.Connection, now=None) -> int:
    """Delete every hold whose expiry is at or before ``now``."""
    now_value = _normalize_now(now)
    cursor = conn.execute(
        "DELETE FROM hosting_budget_holds WHERE expires_at <= ?",
        (now_value,),
    )
    return int(cursor.rowcount)


def daily_usage(
    conn: sqlite3.Connection, aid: int, day: str | None = None
) -> dict:
    """Return daily usage totals and current in-flight reservations."""
    day_value = _today() if day is None else str(day)
    row = conn.execute(
        """SELECT used_od, calls, tokens, images
             FROM hosting_daily_usage WHERE aid = ? AND day = ?""",
        (aid, day_value),
    ).fetchone()
    if row is None:
        used_od = Decimal(0)
        calls = 0
        tokens = 0
        images = 0
    else:
        used_od = _stored_decimal(row[0])
        calls = int(row[1] or 0)
        tokens = int(row[2] or 0)
        images = int(row[3] or 0)

    holds = conn.execute(
        """SELECT COUNT(*), COALESCE(SUM(amount_od), 0),
                  COALESCE(SUM(est_tokens), 0), COALESCE(SUM(est_images), 0)
             FROM hosting_budget_holds WHERE aid = ?""",
        (aid,),
    ).fetchone()
    return {
        "aid": aid,
        "day": day_value,
        "used_od": _money_float(_round_money(used_od)),
        "calls": calls,
        "tokens": tokens,
        "images": images,
        "reserved_od": _money_float(_round_money(_stored_decimal(holds[1]))),
        "reserved_tokens": int(holds[2] or 0),
        "reserved_images": int(holds[3] or 0),
        "in_flight": int(holds[0] or 0),
    }


def remaining_budget(
    conn: sqlite3.Connection, aid: int, now=None
) -> Decimal | None:
    """Return remaining OD budget (may be negative) or None for tokens."""
    now_value = _normalize_now(now)
    row = conn.execute(
        "SELECT daily_budget_kind FROM hosting_accounts WHERE aid = ?",
        (aid,),
    ).fetchone()
    if row is None:
        raise HostingBudgetError(f"托管账号不存在：{aid}")
    if row[0] == "tokens":
        return None

    budget = effective_daily_budget(conn, aid)
    if budget is None:
        return None
    day = _day_for(now_value)
    usage = conn.execute(
        "SELECT used_od FROM hosting_daily_usage WHERE aid = ? AND day = ?",
        (aid, day),
    ).fetchone()
    used = _round_money(_stored_decimal(usage[0])) if usage is not None else Decimal(0)
    reserved_row = conn.execute(
        """SELECT COALESCE(SUM(amount_od), 0)
             FROM hosting_budget_holds
            WHERE aid = ? AND expires_at > ?""",
        (aid, now_value),
    ).fetchone()
    reserved = (
        _round_money(_stored_decimal(reserved_row[0]))
        if reserved_row is not None
        else Decimal(0)
    )
    return _round_money(budget - used - reserved)
