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
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Final
from zoneinfo import ZoneInfo

HOLD_TTL_SECONDS: Final = 1200

# Subscription quota snapshots have no monetary amount anchor (amount is NULL),
# so percent budgets must be derived from the remaining quota windows. The
# reference is the account's recent ledger earnings, falling back to a small
# conservative placeholder when no ledger history exists. Because neither value
# is a real balance, the derived daily budget is capped at 5 OD/day so a
# subscription account can never be drained without bound.
SUBSCRIPTION_DAILY_BUDGET_CAP_OD: Final = Decimal("5")
SUBSCRIPTION_REFERENCE_DEFAULT_OD: Final = Decimal("10")
SUBSCRIPTION_REFERENCE_DAYS: Final = 30
SUBSCRIPTION_DAY_SECONDS: Final = Decimal(86400)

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


def _subscription_windows(raw_json: object) -> list[tuple[Decimal, Decimal]] | None:
    """Parse snapshot windows, failing closed on malformed data."""
    if isinstance(raw_json, (bytes, bytearray)):
        try:
            raw_json = raw_json.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(raw_json, str):
        try:
            payload = json.loads(raw_json)
        except (TypeError, ValueError):
            return None
    else:
        payload = raw_json
    if not isinstance(payload, dict):
        return None
    raw_windows = payload.get("windows")
    if not isinstance(raw_windows, list) or not raw_windows:
        return None
    windows: list[tuple[Decimal, Decimal]] = []
    for item in raw_windows:
        if not isinstance(item, dict):
            return None
        remaining_raw = item.get("remaining")
        if isinstance(remaining_raw, bool) or not isinstance(
            remaining_raw, (int, float)
        ):
            return None
        try:
            remaining = Decimal(str(remaining_raw))
        except (InvalidOperation, TypeError, ValueError):
            return None
        if not remaining.is_finite():
            return None
        seconds_raw = item.get("seconds")
        seconds = Decimal(0)
        if isinstance(seconds_raw, (int, float)) and not isinstance(
            seconds_raw, bool
        ):
            try:
                candidate = Decimal(str(seconds_raw))
            except (InvalidOperation, TypeError, ValueError):
                candidate = Decimal(0)
            if candidate.is_finite():
                seconds = candidate
        windows.append((remaining, seconds))
    return windows


def _subscription_reference_od(conn: sqlite3.Connection, aid: int) -> Decimal:
    """Return the account's 30-day earn total, or the conservative default."""
    cutoff = (
        datetime.now(_TZ) - timedelta(days=SUBSCRIPTION_REFERENCE_DAYS)
    ).strftime("%Y-%m-%d %H:%M:%S")
    try:
        row = conn.execute(
            """SELECT SUM(income_od)
                 FROM hosting_ledger
                WHERE aid = ?
                  AND kind = 'earn'
                  AND state <> 'voided'
                  AND created_at >= ?""",
            (aid, cutoff),
        ).fetchone()
    except sqlite3.Error:
        return SUBSCRIPTION_REFERENCE_DEFAULT_OD
    if row is None or row[0] is None:
        return SUBSCRIPTION_REFERENCE_DEFAULT_OD
    return _stored_decimal(row[0])


def _subscription_daily_budget(
    conn: sqlite3.Connection,
    aid: int,
    percent: Decimal,
    raw_json: object,
    *,
    reference_od: Decimal | None = None,
) -> Decimal:
    # Fail closed: malformed snapshots, empty windows or non-numeric remaining
    # values produce a zero budget instead of guessing.
    windows = _subscription_windows(raw_json)
    if not windows:
        return _round_money(Decimal(0))

    # Protection line matches the sharing gate: stop allocating whenever any
    # window's remaining percentage is at or below (100 - percent). For
    # percent=100 this is remaining <= 0.
    protection_line = Decimal(100) - percent
    if any(remaining <= protection_line for remaining, _ in windows):
        return _round_money(Decimal(0))

    # The tightest remaining window binds. On ties prefer the longer period so
    # proration stays conservative.
    binding_remaining, binding_seconds = min(
        windows, key=lambda window: (window[0], -window[1])
    )
    share = (percent / Decimal(100)) * (
        (binding_remaining - protection_line) / Decimal(100)
    )
    if binding_seconds > SUBSCRIPTION_DAY_SECONDS:
        proration = SUBSCRIPTION_DAY_SECONDS / binding_seconds
        if proration > 1:
            proration = Decimal(1)
    else:
        proration = Decimal(1)
    reference = (
        _subscription_reference_od(conn, aid)
        if reference_od is None
        else reference_od
    )
    budget = reference * share * proration
    if budget > SUBSCRIPTION_DAILY_BUDGET_CAP_OD:
        budget = SUBSCRIPTION_DAILY_BUDGET_CAP_OD
    return _round_money(budget)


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
            """SELECT amount, kind, raw_json FROM hosting_quota_snapshots
                WHERE aid = ?
                ORDER BY captured_at DESC, rowid DESC
                LIMIT 1""",
            (aid,),
        ).fetchone()
        if snapshot is None:
            return _round_money(Decimal(0))
        if snapshot[0] is not None:
            amount = _stored_decimal(snapshot[0])
            return _round_money(amount * value / Decimal(100))
        if snapshot[1] == "subscription":
            return _subscription_daily_budget(conn, aid, value, snapshot[2])
        return _round_money(Decimal(0))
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
        if aid is not None and int(hold[0]) != int(aid):
            raise HostingBudgetError("预留账户与结算账户不一致")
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
    conn: sqlite3.Connection, aid: int, day: str | None = None, *, now=None
) -> dict:
    """Return daily usage totals and in-flight reservations.

    When ``now`` is provided, expired holds are excluded from in-flight
    concurrency/budget counts (used by routing admission). Omitting ``now``
    keeps the legacy diagnostic totals including all stored holds.
    """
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

    if now is None:
        holds = conn.execute(
            """SELECT COUNT(*), COALESCE(SUM(amount_od), 0),
                      COALESCE(SUM(est_tokens), 0), COALESCE(SUM(est_images), 0)
                 FROM hosting_budget_holds WHERE aid = ?""",
            (aid,),
        ).fetchone()
    else:
        holds = conn.execute(
            """SELECT COUNT(*), COALESCE(SUM(amount_od), 0),
                      COALESCE(SUM(est_tokens), 0), COALESCE(SUM(est_images), 0)
                 FROM hosting_budget_holds
                WHERE aid = ? AND expires_at > ?""",
            (aid, _normalize_now(now)),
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


_BATCH_QUERY_CHUNK: Final = 400


def _token_number(value: Decimal) -> int | float:
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def budget_summary(
    conn: sqlite3.Connection,
    aids,
    *,
    now=None,
) -> dict:
    """Aggregate today's effective budgets and usage across ``aids``.

    OD and percent budgets reuse ``effective_daily_budget`` /
    ``remaining_budget`` so percent snapshots and subscription derivation keep
    the exact module semantics. Token-budget accounts are reported separately
    (there is no OD figure for them). Missing/invalid accounts are counted as
    unavailable instead of aborting the aggregate.
    """
    try:
        aid_list = list(dict.fromkeys(int(aid) for aid in (aids or [])))
    except (TypeError, ValueError):
        aid_list = []
    now_value = _normalize_now(now)
    day = _day_for(now_value)
    result = {
        "day": day,
        "used_od": 0.0,
        "budget_od": 0.0,
        "remaining_od": 0.0,
        "reserved_od": 0.0,
        "accounts": 0,
        "unavailable": 0,
        "tokens": {
            "accounts": 0,
            "used": 0,
            "budget": 0,
            "remaining": 0,
            "reserved": 0,
        },
    }
    if not aid_list:
        return result
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hosting_accounts'"
        ).fetchone()
    except sqlite3.OperationalError:
        exists = None
    if exists is None:
        result["unavailable"] = len(aid_list)
        return result

    def chunks(items):
        for start in range(0, len(items), _BATCH_QUERY_CHUNK):
            yield items[start : start + _BATCH_QUERY_CHUNK]

    def placeholders(count):
        return ",".join("?" for _ in range(count))

    account_rows: dict[int, tuple[object, object]] = {}
    for chunk in chunks(aid_list):
        try:
            rows = conn.execute(
                f"""SELECT aid, daily_budget_kind, daily_budget_value
                      FROM hosting_accounts
                     WHERE aid IN ({placeholders(len(chunk))})""",
                chunk,
            ).fetchall()
        except sqlite3.Error:
            continue
        for aid, kind, value in rows:
            account_rows[aid] = (kind, value)
    candidate_aids = [aid for aid in aid_list if aid in account_rows]

    usage_rows: dict[int, tuple] = {}
    usage_failed: set[int] = set()
    for chunk in chunks(candidate_aids):
        try:
            rows = conn.execute(
                f"""SELECT aid, used_od, calls, tokens, images
                      FROM hosting_daily_usage
                     WHERE day = ? AND aid IN ({placeholders(len(chunk))})""",
                [day, *chunk],
            ).fetchall()
        except sqlite3.Error:
            usage_failed.update(chunk)
            continue
        for aid, used_raw, calls, tokens, images in rows:
            usage_rows[aid] = (used_raw, calls, tokens, images)

    hold_rows: dict[int, tuple] = {}
    holds_failed: set[int] = set()
    for chunk in chunks(candidate_aids):
        try:
            rows = conn.execute(
                f"""SELECT aid,
                           COALESCE(SUM(est_tokens), 0),
                           COALESCE(SUM(CASE WHEN expires_at > ?
                                             THEN amount_od END), 0)
                      FROM hosting_budget_holds
                     WHERE aid IN ({placeholders(len(chunk))})
                     GROUP BY aid""",
                [now_value, *chunk],
            ).fetchall()
        except sqlite3.Error:
            holds_failed.update(chunk)
            continue
        for aid, total_tokens, active_amount in rows:
            hold_rows[aid] = (total_tokens, active_amount)

    percent_aids = [
        aid for aid in candidate_aids if account_rows[aid][0] == "percent"
    ]
    snapshots: dict[int, tuple] = {}
    snapshot_failed: set[int] = set()
    for chunk in chunks(percent_aids):
        try:
            rows = conn.execute(
                f"""SELECT aid, amount, kind, raw_json
                      FROM (
                            SELECT aid, amount, kind, raw_json,
                                   ROW_NUMBER() OVER (
                                       PARTITION BY aid
                                       ORDER BY captured_at DESC, rowid DESC
                                   ) AS rn
                              FROM hosting_quota_snapshots
                             WHERE aid IN ({placeholders(len(chunk))})
                      )
                     WHERE rn = 1""",
                chunk,
            ).fetchall()
        except sqlite3.Error:
            snapshot_failed.update(chunk)
            continue
        for aid, amount, kind, raw_json in rows:
            snapshots[aid] = (amount, kind, raw_json)

    subscription_aids = []
    for aid in percent_aids:
        if aid in snapshot_failed:
            continue
        snapshot = snapshots.get(aid)
        if (
            snapshot is not None
            and snapshot[0] is None
            and snapshot[1] == "subscription"
        ):
            subscription_aids.append(aid)
    references: dict[int, Decimal] = {}
    if subscription_aids:
        cutoff = (
            datetime.now(_TZ) - timedelta(days=SUBSCRIPTION_REFERENCE_DAYS)
        ).strftime("%Y-%m-%d %H:%M:%S")
        for chunk in chunks(subscription_aids):
            try:
                rows = conn.execute(
                    f"""SELECT aid, SUM(income_od)
                          FROM hosting_ledger
                         WHERE aid IN ({placeholders(len(chunk))})
                           AND kind = 'earn'
                           AND state <> 'voided'
                           AND created_at >= ?
                         GROUP BY aid""",
                    [*chunk, cutoff],
                ).fetchall()
            except sqlite3.Error:
                continue
            for aid, total in rows:
                if total is not None:
                    references[aid] = _stored_decimal(total)

    used_od = budget_od = remaining_od = reserved_od = Decimal(0)
    token_used = token_budget = token_remaining = token_reserved = Decimal(0)
    token_accounts = 0
    od_accounts = 0
    unavailable = 0
    for aid in aid_list:
        row = account_rows.get(aid)
        if row is None:
            unavailable += 1
            continue
        if aid in usage_failed or aid in holds_failed:
            unavailable += 1
            continue
        kind, value_raw = row
        if kind == "tokens":
            usage_row = usage_rows.get(aid)
            raw_tokens = usage_row[2] if usage_row is not None else None
            hold_row = hold_rows.get(aid)
            raw_reserved_tokens = hold_row[0] if hold_row is not None else None
            limit = _stored_decimal(value_raw)
            used_tokens = _decimal(int(raw_tokens or 0), "tokens")
            reserved_tokens = _decimal(
                int(raw_reserved_tokens or 0), "reserved_tokens"
            )
            token_budget += limit
            token_used += used_tokens
            token_reserved += reserved_tokens
            token_remaining += limit - used_tokens - reserved_tokens
            token_accounts += 1
            continue
        if kind == "od":
            budget = _round_money(_stored_decimal(value_raw))
        elif kind == "percent":
            if aid in snapshot_failed:
                unavailable += 1
                continue
            snapshot = snapshots.get(aid)
            if snapshot is None:
                budget = _round_money(Decimal(0))
            else:
                amount_raw, snapshot_kind, raw_json = snapshot
                if amount_raw is not None:
                    amount = _stored_decimal(amount_raw)
                    budget = _round_money(
                        amount * _stored_decimal(value_raw) / Decimal(100)
                    )
                elif snapshot_kind == "subscription":
                    budget = _subscription_daily_budget(
                        conn,
                        aid,
                        _stored_decimal(value_raw),
                        raw_json,
                        reference_od=references.get(
                            aid, SUBSCRIPTION_REFERENCE_DEFAULT_OD
                        ),
                    )
                else:
                    budget = _round_money(Decimal(0))
        else:
            unavailable += 1
            continue

        usage_row = usage_rows.get(aid)
        raw_used = usage_row[0] if usage_row is not None else None
        used_for_remaining = _round_money(_stored_decimal(raw_used))
        hold_row = hold_rows.get(aid)
        active_hold = hold_row[1] if hold_row is not None else None
        reserved_for_remaining = _round_money(_stored_decimal(active_hold))
        remaining = _round_money(
            budget - used_for_remaining - reserved_for_remaining
        )
        daily_used_float = _money_float(_round_money(_stored_decimal(raw_used)))
        used = _round_money(_stored_decimal(daily_used_float))
        budget_value = _round_money(budget)
        remaining_value = _round_money(remaining)
        reserved = _round_money(budget_value - used - remaining_value)
        budget_od += budget_value
        used_od += used
        remaining_od += remaining_value
        reserved_od += reserved
        od_accounts += 1

    result.update({
        "used_od": _money_float(used_od),
        "budget_od": _money_float(budget_od),
        "remaining_od": _money_float(remaining_od),
        "reserved_od": _money_float(reserved_od),
        "accounts": od_accounts,
        "unavailable": unavailable,
        "tokens": {
            "accounts": token_accounts,
            "used": _token_number(token_used),
            "budget": _token_number(token_budget),
            "remaining": _token_number(token_remaining),
            "reserved": _token_number(token_reserved),
        },
    })
    return result
