"""Immutable income ledger for hosted accounts (phase T5, phase-two settlement).

The ledger records each settlement as an ``earn`` row with 8-decimal monetary
values. ``sharing.finish`` writes new earnings as ``state='pending'`` with an
``available_at`` settlement deadline; ``mature_pending`` moves due rows to
``state='available'`` and credits ``users.balance_od`` exactly once.

Refunds are append-only reversal rows (``kind='refund'``) with negated
``charge_od``/``fee_od``/``income_od`` values. A refund of a pending earn
voids the original row and records an equally voided reversal (no balance
movement). A refund of an available earn keeps the original row available and
writes an available reversal while deducting the owner's balance (which may
go negative). Because non-voided reversal amounts are negative,
``owner_summary`` nets them to zero without double counting, including fees.

Callers own the transaction: this module never commits or rolls back.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Final
from zoneinfo import ZoneInfo

from .. import notice_events

log = logging.getLogger("signin_panel.hosting.ledger")

_STEP: Final = Decimal("0.00000001")
_TZ: Final = ZoneInfo("Asia/Shanghai")
_TIME_FORMAT: Final = "%Y-%m-%d %H:%M:%S"
_STATES: Final = frozenset({"pending", "available", "voided"})
_MONEY_FIELDS: Final = ("charge_od", "fee_rate", "fee_od", "income_od")


class HostingLedgerError(ValueError):
    """Raised when a hosting ledger operation fails validation."""


class HostingLedgerNotFound(HostingLedgerError):
    """Raised when a requested hosting ledger row does not exist."""


def _decimal(value: object, field: str) -> Decimal:
    if value is None or isinstance(value, bool):
        raise HostingLedgerError(f"{field} 必须是数值")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise HostingLedgerError(f"{field} 必须是数值") from None
    if not number.is_finite():
        raise HostingLedgerError(f"{field} 必须是有限数值")
    return number


def _money(value: object, field: str, *, nonnegative: bool = True) -> float:
    number = _decimal(value, field)
    if nonnegative and number < 0:
        raise HostingLedgerError(f"{field} 不得为负")
    return float(number.quantize(_STEP, rounding=ROUND_HALF_UP))


def _round_money(value: object) -> float:
    if value is None:
        return 0.0
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        number = Decimal(0)
    if not number.is_finite():
        number = Decimal(0)
    return float(number.quantize(_STEP, rounding=ROUND_HALF_UP))


def _format_amount(value: object) -> str:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return str(value)
    if not number.is_finite():
        return str(value)
    text = format(number.quantize(_STEP, rounding=ROUND_HALF_UP), "f")
    text = text.rstrip("0").rstrip(".")
    return text or "0"


def _epoch_for(value: object) -> int | None:
    try:
        text = _timestamp(value, "created")
        return int(datetime.strptime(text, _TIME_FORMAT).replace(tzinfo=_TZ).timestamp())
    except Exception:
        return None


def _timestamp(value: object, field: str) -> str:
    """Normalize epoch seconds / Shanghai wall-clock text to a stored string."""
    if value is None:
        return datetime.now(_TZ).strftime(_TIME_FORMAT)
    if isinstance(value, bool):
        raise HostingLedgerError(f"{field} 时间无效")
    if isinstance(value, datetime):
        moment = value
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_TZ)
        return moment.astimezone(_TZ).strftime(_TIME_FORMAT)
    if isinstance(value, (int, float, Decimal)):
        try:
            epoch = float(value)
        except (TypeError, ValueError, OverflowError):
            raise HostingLedgerError(f"{field} 时间无效") from None
        if not math.isfinite(epoch):
            raise HostingLedgerError(f"{field} 时间无效")
        try:
            return datetime.fromtimestamp(epoch, _TZ).strftime(_TIME_FORMAT)
        except (OverflowError, OSError, ValueError):
            raise HostingLedgerError(f"{field} 时间无效") from None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise HostingLedgerError(f"{field} 时间无效")
        try:
            moment = datetime.strptime(text, _TIME_FORMAT)
        except ValueError:
            raise HostingLedgerError(f"{field} 时间格式无效") from None
        return moment.strftime(_TIME_FORMAT)
    raise HostingLedgerError(f"{field} 时间无效")


def settlement_available_at(now, settlement_hours) -> str:
    """Return the Shanghai wall-clock time when a pending earning matures."""
    hours = _decimal(settlement_hours, "settlement_hours")
    if hours < 0:
        raise HostingLedgerError("settlement_hours 不得为负")
    base = datetime.strptime(_timestamp(now, "now"), _TIME_FORMAT).replace(tzinfo=_TZ)
    try:
        seconds = float(hours * Decimal(3600))
        if not math.isfinite(seconds):
            raise OverflowError
        return (base + timedelta(seconds=seconds)).strftime(_TIME_FORMAT)
    except (OverflowError, OSError, ValueError):
        raise HostingLedgerError("settlement_hours 无效") from None


def _normalize_usage_log_id(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise HostingLedgerError("usage_log_id 无效")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            raise HostingLedgerError("usage_log_id 必须是整数") from None
    raise HostingLedgerError("usage_log_id 必须是整数")


def _detail_json(detail: object) -> str:
    if detail is None:
        return "{}"
    if isinstance(detail, str):
        text = detail.strip()
        if not text:
            return "{}"
        try:
            json.loads(text)
        except (TypeError, ValueError):
            return json.dumps({"detail": detail}, ensure_ascii=False)
        return text
    try:
        return json.dumps(detail, ensure_ascii=False)
    except (TypeError, ValueError):
        raise HostingLedgerError("detail 无法序列化") from None


def record_earn(
    conn: sqlite3.Connection,
    *,
    aid,
    owner,
    usage_log_id,
    charge_od,
    fee_rate,
    fee_od,
    income_od,
    state: str = "available",
    available_at=None,
    now=None,
    detail=None,
    notify_pending: bool = True,
) -> int | None:
    """Insert an ``earn`` ledger row, or return the existing row id.

    ``usage_log_id`` must be non-empty for idempotency; a missing value returns
    ``None`` without writing anything. The caller owns the transaction.
    """
    log_id = _normalize_usage_log_id(usage_log_id)
    if log_id is None:
        return None
    if state not in _STATES:
        raise HostingLedgerError(f"无效的账本状态：{state}")
    values = {}
    for field, raw in zip(
        _MONEY_FIELDS, (charge_od, fee_rate, fee_od, income_od)
    ):
        values[field] = _money(raw, field)
    created_at = _timestamp(now, "now")
    available_text = (
        created_at if available_at is None else _timestamp(available_at, "available_at")
    )

    existing = conn.execute(
        "SELECT id FROM hosting_ledger WHERE usage_log_id=? AND kind='earn'",
        (log_id,),
    ).fetchone()
    if existing is not None:
        return int(existing[0])

    try:
        cursor = conn.execute(
            """INSERT INTO hosting_ledger(
                   aid, owner, usage_log_id, kind, charge_od, fee_rate,
                   fee_od, income_od, state, available_at, created_at, detail_json
               ) VALUES (?, ?, ?, 'earn', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                aid,
                owner,
                log_id,
                values["charge_od"],
                values["fee_rate"],
                values["fee_od"],
                values["income_od"],
                state,
                available_text,
                created_at,
                _detail_json(detail),
            ),
        )
    except sqlite3.IntegrityError:
        existing = conn.execute(
            "SELECT id FROM hosting_ledger WHERE usage_log_id=? AND kind='earn'",
            (log_id,),
        ).fetchone()
        if existing is not None:
            return int(existing[0])
        raise
    new_id = int(cursor.lastrowid)
    if notify_pending and state == "pending":
        created_epoch = _epoch_for(created_at)
        notice_events.emit(
            conn,
            owner,
            "hosting",
            "托管收益待结算",
            f"托管账户 #{aid} 的收益 {_format_amount(values['income_od'])} 已进入待结算，"
            f"预计 {available_text} 入账。",
            created=created_epoch,
            dedup_key=f"earn_pending:{new_id}",
        )
    return new_id


def _positive_id(value: object, field: str) -> int:
    if value is None or isinstance(value, bool):
        raise HostingLedgerError(f"{field} 无效")
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise HostingLedgerError(f"{field} 无效") from None
    if result <= 0:
        raise HostingLedgerError(f"{field} 无效")
    return result


def _actor_fields(actor: object) -> tuple[object | None, str]:
    if isinstance(actor, Mapping):
        raw_id = actor.get("id")
        name = actor.get("username") or actor.get("name") or ""
        label = str(name).strip() or (
            str(raw_id).strip() if raw_id is not None else ""
        )
        if not label:
            raise HostingLedgerError("操作者不能为空")
        return raw_id, label
    label = str(actor).strip() if actor is not None else ""
    if not label:
        raise HostingLedgerError("操作者不能为空")
    return None, label


def _refund_reason(reason: object) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise HostingLedgerError("冲正理由必填")
    text = reason.strip()
    if len(text) > 500:
        raise HostingLedgerError("冲正理由不能超过 500 字")
    return text


def _detail_object(raw: object) -> dict:
    try:
        value = json.loads(raw or "{}") if isinstance(raw, str) else {}
    except (TypeError, ValueError):
        value = {}
    return value if isinstance(value, dict) else {}


def _find_existing_refund(conn: sqlite3.Connection, usage_log_id, original_id):
    if usage_log_id is not None:
        return conn.execute(
            """SELECT id, state, charge_od, fee_rate, fee_od, income_od, detail_json
                 FROM hosting_ledger
                WHERE usage_log_id=? AND kind='refund'""",
            (usage_log_id,),
        ).fetchone()
    for row in conn.execute(
        """SELECT id, state, charge_od, fee_rate, fee_od, income_od, detail_json
             FROM hosting_ledger WHERE kind='refund'"""
    ).fetchall():
        if _detail_object(row[6]).get("refund_of") == original_id:
            return row
    return None


def _refund_result(
    conn: sqlite3.Connection,
    original_row,
    refund_row,
    *,
    already_refunded: bool,
    fallback_reason: str = "",
) -> dict:
    orig_id, orig_aid, orig_owner, orig_log_id, _kind, _charge, _rate, _fee, orig_income, orig_state = original_row
    refund_id, refund_state, charge, fee_rate, fee, income, raw_detail = refund_row
    detail = _detail_object(raw_detail)
    original_state = detail.get("original_state")
    if original_state not in ("pending", "available"):
        if orig_state == "available":
            original_state = "available"
        elif orig_state == "voided" and refund_state == "voided":
            original_state = "pending"
        else:
            original_state = orig_state
    balance_row = conn.execute(
        "SELECT balance_od FROM users WHERE id=?", (orig_owner,)
    ).fetchone() if orig_owner is not None else None
    return {
        "ledger_id": int(orig_id),
        "refund_id": int(refund_id),
        "usage_log_id": orig_log_id,
        "aid": orig_aid,
        "owner": orig_owner,
        "original_state": original_state,
        "state": orig_state,
        "refund_state": refund_state,
        "charge_od": _round_money(charge),
        "fee_rate": _round_money(fee_rate),
        "fee_od": _round_money(fee),
        "income_od": _round_money(income),
        "refunded_od": _round_money(orig_income),
        "balance_before": detail.get("balance_before"),
        "balance_after": (
            _round_money(balance_row[0]) if balance_row is not None
            else detail.get("balance_after")
        ),
        "already_refunded": already_refunded,
        "reason": detail.get("reason") or fallback_reason,
    }


def refund_earn(
    conn: sqlite3.Connection,
    ledger_id: int | None = None,
    *,
    usage_log_id=None,
    actor,
    reason,
    now=None,
) -> dict:
    """Reverse an ``earn`` row and return the resulting refund status.

    Pending earnings are voided in place and an additional ``voided`` refund
    row is appended without touching the owner's balance. Available earnings
    stay ``available`` and an ``available`` refund row with negated amounts is
    appended; the owner's ``balance_od`` is reduced by the original income and
    may become negative. Repeated calls for an already-refunded row are
    idempotent and return the existing refund without moving money again.
    Non-earn, already-voided-without-refund, missing rows, blank reasons and
    missing actors raise ``HostingLedgerError``; missing rows use
    ``HostingLedgerNotFound``. Callers own the transaction.
    """
    actor_id, actor_label = _actor_fields(actor)
    reason_text = _refund_reason(reason)
    target_id = None
    requested_log_id = None
    if usage_log_id is not None:
        requested_log_id = _normalize_usage_log_id(usage_log_id)
        if requested_log_id is None:
            raise HostingLedgerError("usage_log_id 无效")
    if ledger_id is not None:
        target_id = _positive_id(ledger_id, "ledger_id")
    elif requested_log_id is None:
        raise HostingLedgerError("请指定 ledger_id 或 usage_log_id")

    columns = """id, aid, owner, usage_log_id, kind, charge_od, fee_rate,
                 fee_od, income_od, state"""
    if target_id is not None:
        original = conn.execute(
            f"SELECT {columns} FROM hosting_ledger WHERE id=?", (target_id,)
        ).fetchone()
        if original is None:
            raise HostingLedgerNotFound(f"账本行不存在：{target_id}")
        if requested_log_id is not None and original[3] != requested_log_id:
            raise HostingLedgerError("ledger_id 与 usage_log_id 不一致")
    else:
        original = conn.execute(
            f"SELECT {columns} FROM hosting_ledger WHERE usage_log_id=? AND kind='earn'",
            (requested_log_id,),
        ).fetchone()
        if original is None:
            raise HostingLedgerNotFound(f"收益账本行不存在：{requested_log_id}")

    orig_id, orig_aid, orig_owner, orig_log_id, orig_kind, *orig_values = original
    orig_charge, orig_rate, orig_fee, orig_income, orig_state = orig_values
    if orig_kind != "earn":
        raise HostingLedgerError("只能冲正收益（earn）账本行")

    existing = _find_existing_refund(conn, orig_log_id, int(orig_id))
    if existing is not None:
        return _refund_result(
            conn, original, existing, already_refunded=True,
            fallback_reason=reason_text,
        )

    if orig_state == "voided":
        raise HostingLedgerError(f"账本行已作废，无法冲正：{orig_id}")
    if orig_state not in ("pending", "available"):
        raise HostingLedgerError(f"不支持的账本状态：{orig_state}")
    if orig_owner is None:
        raise HostingLedgerError(f"账本行缺少收益账户：{orig_id}")
    charge = _money(orig_charge, "charge_od")
    fee_rate = _money(orig_rate, "fee_rate")
    fee = _money(orig_fee, "fee_od")
    income = _money(orig_income, "income_od")

    created_at = _timestamp(now, "now")
    refund_state = "voided" if orig_state == "pending" else "available"
    owner_row = conn.execute(
        "SELECT balance_od FROM users WHERE id=?", (orig_owner,)
    ).fetchone()
    if orig_state == "available" and owner_row is None:
        raise HostingLedgerError(f"收益账户不存在：{orig_owner}")
    balance_before = _round_money(owner_row[0]) if owner_row is not None else None

    if orig_state == "pending":
        cursor = conn.execute(
            "UPDATE hosting_ledger SET state='voided' WHERE id=? AND state='pending'",
            (orig_id,),
        )
        if cursor.rowcount != 1:
            raise HostingLedgerError("账本行状态已变化，请重试")

    refund_charge, refund_fee, refund_income = -charge, -fee, -income
    detail = {
        "refund_of": int(orig_id),
        "original_state": orig_state,
        "usage_log_id": orig_log_id,
        "aid": orig_aid,
        "owner": orig_owner,
        "actor": actor_label,
        "actor_id": actor_id,
        "reason": reason_text,
        "reversed_charge_od": charge,
        "reversed_fee_od": fee,
        "reversed_income_od": income,
        "balance_before": balance_before,
        "balance_after": None,
    }
    try:
        cursor = conn.execute(
            """INSERT INTO hosting_ledger(
                   aid, owner, usage_log_id, kind, charge_od, fee_rate,
                   fee_od, income_od, state, available_at, created_at, detail_json
               ) VALUES (?, ?, ?, 'refund', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                orig_aid,
                orig_owner,
                orig_log_id,
                refund_charge,
                fee_rate,
                refund_fee,
                refund_income,
                refund_state,
                created_at,
                created_at,
                json.dumps(detail, ensure_ascii=False),
            ),
        )
    except sqlite3.IntegrityError:
        existing = _find_existing_refund(conn, orig_log_id, int(orig_id))
        if existing is not None:
            original_after = (
                *tuple(original)[:9],
                "voided" if orig_state == "pending" else orig_state,
            )
            return _refund_result(
                conn, original_after, existing, already_refunded=True,
                fallback_reason=reason_text,
            )
        raise HostingLedgerError(f"账本行已冲正：{orig_id}") from None
    refund_id = int(cursor.lastrowid)

    balance_after = balance_before
    if orig_state == "available":
        from .. import wallet_journal
        wallet_journal.tag(conn, "hosting_refund", refund_id)
        deducted = conn.execute(
            "UPDATE users SET balance_od=round(balance_od+?,8) WHERE id=?",
            (-income, orig_owner),
        )
        if deducted.rowcount != 1:
            raise HostingLedgerError(f"收益账户不存在：{orig_owner}")
    owner_row = conn.execute(
        "SELECT balance_od FROM users WHERE id=?", (orig_owner,)
    ).fetchone()
    if owner_row is not None:
        balance_after = _round_money(owner_row[0])
    detail["balance_after"] = balance_after
    conn.execute(
        "UPDATE hosting_ledger SET detail_json=? WHERE id=?",
        (json.dumps(detail, ensure_ascii=False), refund_id),
    )
    if orig_owner is not None:
        state_text = "待结算收益已作废" if orig_state == "pending" else "已入账收益已扣回"
        notice_events.emit(
            conn,
            orig_owner,
            "hosting",
            "托管收益已冲正",
            f"托管账户 #{orig_aid} 的收益 {_format_amount(income)} 已冲正"
            f"（{state_text}），原因：{reason_text}。",
            created=_epoch_for(created_at),
            dedup_key=f"earn_refund:{refund_id}",
        )

    original_row = tuple(original)
    state_after = "voided" if orig_state == "pending" else orig_state
    original_after = (*original_row[:9], state_after)
    refund_row = (
        refund_id, refund_state, refund_charge, fee_rate, refund_fee,
        refund_income, json.dumps(detail, ensure_ascii=False),
    )
    return _refund_result(
        conn, original_after, refund_row, already_refunded=False,
        fallback_reason=reason_text,
    )


def _empty_summary() -> dict:
    return {
        "pending_od": 0.0,
        "available_od": 0.0,
        "total_income_od": 0.0,
        "total_fee_od": 0.0,
        "entries": 0,
    }


def _has_ledger_table(conn: sqlite3.Connection) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hosting_ledger'"
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {
            str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")
        }
    except sqlite3.OperationalError:
        return set()


def _bounded_limit(
    limit: object, *, default: int = 50, maximum: int = 500
) -> int:
    if limit is None:
        return default
    if isinstance(limit, bool):
        raise HostingLedgerError("limit 无效")
    try:
        value = int(limit)
    except (TypeError, ValueError):
        raise HostingLedgerError("limit 无效") from None
    if value < 0:
        raise HostingLedgerError("limit 不得为负")
    return min(value, maximum)


def _usernames(conn: sqlite3.Connection, owners) -> dict:
    ids = {int(owner) for owner in owners if owner is not None}
    if not ids:
        return {}
    if not {"id", "username"} <= _table_columns(conn, "users"):
        return {}
    placeholders = ",".join("?" for _ in ids)
    try:
        rows = conn.execute(
            f"SELECT id, username FROM users WHERE id IN ({placeholders})",
            tuple(ids),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {int(row[0]): row[1] for row in rows}


def owner_summary(conn: sqlite3.Connection, owner) -> dict:
    """Summarize an owner's ledger. Voided rows count as entries only.

    Available/pending refund rows carry negative amounts, so summing all
    non-voided rows nets a refunded earning (and its fee) back to zero without
    double counting. Pending refunds void both the earn and the reversal, so
    they are excluded entirely. ``total_fee_od`` is the reversed platform fee
    as well, matching the income reversal.
    """
    if not _has_ledger_table(conn):
        return _empty_summary()
    row = conn.execute(
        """SELECT
               COALESCE(SUM(CASE WHEN state='pending' THEN income_od ELSE 0 END), 0),
               COALESCE(SUM(CASE WHEN state='available' THEN income_od ELSE 0 END), 0),
               COALESCE(SUM(CASE WHEN state<>'voided' THEN income_od ELSE 0 END), 0),
               COALESCE(SUM(CASE WHEN state<>'voided' THEN fee_od ELSE 0 END), 0),
               COUNT(*)
             FROM hosting_ledger WHERE owner=?""",
        (owner,),
    ).fetchone()
    return {
        "pending_od": _round_money(row[0]),
        "available_od": _round_money(row[1]),
        "total_income_od": _round_money(row[2]),
        "total_fee_od": _round_money(row[3]),
        "entries": int(row[4] or 0),
    }


def owner_daily(
    conn: sqlite3.Connection,
    owner,
    *,
    days: int = 30,
    now=None,
) -> list[dict]:
    """Aggregate an owner's non-voided ledger rows by day within a window.

    Refund rows carry negated amounts, so ``income_od``/``fee_od``/``charge_od``
    are net figures and ``earn_od``/``refund_od`` expose the two directions.
    Missing ledger tables return an empty list for legacy databases.
    """
    if isinstance(days, bool):
        raise HostingLedgerError("days 无效")
    try:
        day_count = int(days)
    except (TypeError, ValueError):
        raise HostingLedgerError("days 无效") from None
    if day_count <= 0:
        raise HostingLedgerError("days 必须为正数")
    if not _has_ledger_table(conn):
        return []
    now_text = _timestamp(now, "now")
    today = datetime.strptime(now_text, _TIME_FORMAT).date()
    start = (today - timedelta(days=day_count - 1)).isoformat()
    end = today.isoformat()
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
            WHERE owner=?
              AND state<>'voided'
              AND substr(created_at, 1, 10)>=?
              AND substr(created_at, 1, 10)<=?
            GROUP BY day
            ORDER BY day DESC""",
        (owner, start, end),
    ).fetchall()
    return [
        {
            "date": row[0],
            "earn_od": _round_money(row[1]),
            "refund_od": _round_money(row[2]),
            "income_od": _round_money(row[3]),
            "charge_od": _round_money(row[4]),
            "fee_od": _round_money(row[5]),
            "entries": int(row[6] or 0),
            "earn_entries": int(row[7] or 0),
            "refund_entries": int(row[8] or 0),
        }
        for row in rows
    ]


def list_entries(
    conn: sqlite3.Connection, *, owner=None, aid=None, limit: int = 100
) -> list[dict]:
    """List ledger rows newest-first, optionally filtered by owner/account."""
    if not _has_ledger_table(conn):
        return []
    clauses: list[str] = []
    args: list[object] = []
    if owner is not None:
        clauses.append("owner=?")
        args.append(owner)
    if aid is not None:
        clauses.append("aid=?")
        args.append(aid)
    if isinstance(limit, bool):
        raise HostingLedgerError("limit 无效")
    try:
        limit_value = int(limit)
    except (TypeError, ValueError):
        raise HostingLedgerError("limit 无效") from None
    if limit_value < 0:
        raise HostingLedgerError("limit 不得为负")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    cursor = conn.execute(
        f"SELECT * FROM hosting_ledger{where} ORDER BY id DESC LIMIT ?",
        (*args, limit_value),
    )
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def list_detailed_entries(
    conn: sqlite3.Connection, *, owner=None, limit: int = 50
) -> list[dict]:
    """List recent ledger rows with optional gateway usage details.

    Old databases may not have ``gateway_usage_logs`` (or the redesigned
    ledger table) yet; missing tables simply yield null usage fields or an
    empty list instead of failing.
    """
    limit_value = _bounded_limit(limit, default=50)
    if not _has_ledger_table(conn):
        return []
    usage_columns = _table_columns(conn, "gateway_usage_logs")
    has_usage = {"id", "model", "created_at"} <= usage_columns
    status_column = (
        "l.status_code"
        if has_usage and "status_code" in usage_columns
        else "NULL"
    )
    if has_usage:
        from_sql = (
            "hosting_ledger h LEFT JOIN gateway_usage_logs l "
            "ON l.id=h.usage_log_id"
        )
        usage_select = f"l.model, l.created_at, {status_column}"
    else:
        from_sql = "hosting_ledger h"
        usage_select = "NULL, NULL, NULL"
    clauses: list[str] = []
    args: list[object] = []
    if owner is not None:
        clauses.append("h.owner=?")
        args.append(owner)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"""SELECT h.id, h.aid, h.owner, h.usage_log_id, h.kind, h.state,
                   h.charge_od, h.fee_rate, h.fee_od, h.income_od,
                   h.available_at, h.created_at, h.detail_json,
                   {usage_select}
              FROM {from_sql}{where}
             ORDER BY h.id DESC LIMIT ?""",
        (*args, limit_value),
    ).fetchall()
    result: list[dict] = []
    for row in rows:
        charge = _round_money(row[6])
        fee = _round_money(row[8])
        income = _round_money(row[9])
        usage_log_id = row[3]
        model = row[13]
        usage_created_at = row[14]
        status_code = row[15]
        detail = _detail_object(row[12])
        result.append(
            {
                "id": int(row[0]),
                "aid": row[1],
                "owner": row[2],
                "usage_log_id": usage_log_id,
                "kind": row[4],
                "state": row[5],
                "charge_od": charge,
                "fee_od": fee,
                "income_od": income,
                "fee_rate": _round_money(row[7]),
                "charge": charge,
                "fee": fee,
                "income": income,
                "available_at": row[10],
                "created_at": row[11],
                "model": model,
                "usage_model": model,
                "usage_created_at": usage_created_at,
                "status_code": status_code,
                "detail": detail,
                "usage": (
                    {
                        "id": usage_log_id,
                        "model": model,
                        "created_at": usage_created_at,
                        "status_code": status_code,
                    }
                    if usage_log_id is not None
                    else None
                ),
            }
        )
    return result


def owner_earnings(
    conn: sqlite3.Connection,
    owner,
    *,
    days: int = 30,
    limit: int = 50,
    now=None,
) -> dict:
    """Return the complete owner earnings payload for the panel/API."""
    from .forecast import owner_insights

    insights = owner_insights(conn, owner, now=now, days=days)
    if not _has_ledger_table(conn):
        return {
            "summary": _empty_summary(),
            "daily": [],
            "entries": [],
            "recent": [],
            "forecast": insights["forecast"],
            "budget_advice": insights["budget_advice"],
            "budget_suggestion": insights["budget_advice"],
            "insights": insights,
        }
    summary = owner_summary(conn, owner)
    daily = owner_daily(conn, owner, days=days, now=now)
    entries = list_detailed_entries(conn, owner=owner, limit=limit)
    return {
        "summary": summary,
        "daily": daily,
        "entries": entries,
        "recent": entries,
        "forecast": insights["forecast"],
        "budget_advice": insights["budget_advice"],
        "budget_suggestion": insights["budget_advice"],
        "insights": insights,
    }


def platform_summary(conn: sqlite3.Connection) -> dict:
    """Platform-wide totals using the same semantics as owner_summary()."""
    if not _has_ledger_table(conn):
        return _empty_summary()
    row = conn.execute(
        """SELECT
               COALESCE(SUM(CASE WHEN state='pending' THEN income_od ELSE 0 END), 0),
               COALESCE(SUM(CASE WHEN state='available' THEN income_od ELSE 0 END), 0),
               COALESCE(SUM(CASE WHEN state<>'voided' THEN income_od ELSE 0 END), 0),
               COALESCE(SUM(CASE WHEN state<>'voided' THEN fee_od ELSE 0 END), 0),
               COUNT(*)
             FROM hosting_ledger"""
    ).fetchone()
    return {
        "pending_od": _round_money(row[0]),
        "available_od": _round_money(row[1]),
        "total_income_od": _round_money(row[2]),
        "total_fee_od": _round_money(row[3]),
        "entries": int(row[4] or 0),
    }


def recent_refunds(conn: sqlite3.Connection, *, limit: int = 50) -> list[dict]:
    """List recent refund reversal rows, newest first."""
    limit_value = _bounded_limit(limit, default=50)
    if not _has_ledger_table(conn):
        return []
    rows = conn.execute(
        """SELECT id, aid, owner, usage_log_id, kind, charge_od, fee_rate,
                  fee_od, income_od, state, available_at, created_at, detail_json
             FROM hosting_ledger
            WHERE kind='refund'
            ORDER BY id DESC LIMIT ?""",
        (limit_value,),
    ).fetchall()
    names = _usernames(conn, [row[2] for row in rows])
    result: list[dict] = []
    for row in rows:
        charge = _round_money(row[5])
        fee = _round_money(row[7])
        income = _round_money(row[8])
        detail = _detail_object(row[12])
        reversed_income = detail.get("reversed_income_od")
        refunded_od = (
            _round_money(reversed_income)
            if reversed_income is not None
            else _round_money(-income)
        )
        owner = row[2]
        result.append(
            {
                "id": int(row[0]),
                "aid": row[1],
                "owner": owner,
                "username": names.get(owner) if owner is not None else None,
                "usage_log_id": row[3],
                "kind": row[4],
                "state": row[9],
                "charge_od": charge,
                "fee_od": fee,
                "income_od": income,
                "fee_rate": _round_money(row[6]),
                "charge": charge,
                "fee": fee,
                "income": income,
                "refunded_od": refunded_od,
                "available_at": row[10],
                "created_at": row[11],
                "detail": detail,
                "reason": detail.get("reason"),
                "actor": detail.get("actor"),
                "actor_id": detail.get("actor_id"),
                "refund_of": detail.get("refund_of"),
                "original_state": detail.get("original_state"),
            }
        )
    return result


def owner_totals(conn: sqlite3.Connection, *, limit: int = 10) -> list[dict]:
    """Return per-owner totals ordered by net income, highest first."""
    limit_value = _bounded_limit(limit, default=10, maximum=100)
    if not _has_ledger_table(conn):
        return []
    rows = conn.execute(
        """SELECT owner,
                  COALESCE(SUM(CASE WHEN state='pending' THEN income_od ELSE 0 END), 0),
                  COALESCE(SUM(CASE WHEN state='available' THEN income_od ELSE 0 END), 0),
                  COALESCE(SUM(CASE WHEN state<>'voided' THEN income_od ELSE 0 END), 0),
                  COALESCE(SUM(CASE WHEN state<>'voided' THEN fee_od ELSE 0 END), 0),
                  COUNT(*)
             FROM hosting_ledger
            WHERE owner IS NOT NULL
            GROUP BY owner
            ORDER BY 4 DESC, owner ASC
            LIMIT ?""",
        (limit_value,),
    ).fetchall()
    names = _usernames(conn, [row[0] for row in rows])
    return [
        {
            "owner": row[0],
            "username": names.get(row[0]),
            "pending_od": _round_money(row[1]),
            "available_od": _round_money(row[2]),
            "total_income_od": _round_money(row[3]),
            "total_fee_od": _round_money(row[4]),
            "entries": int(row[5] or 0),
        }
        for row in rows
    ]


def admin_earnings(
    conn: sqlite3.Connection,
    *,
    refund_limit: int = 50,
    top_limit: int = 10,
) -> dict:
    """Return the platform-wide earnings summary for superadmins."""
    summary = platform_summary(conn)
    refunds = recent_refunds(conn, limit=refund_limit)
    top_owners = owner_totals(conn, limit=top_limit)
    return {
        "summary": summary,
        "pending_od": summary["pending_od"],
        "available_od": summary["available_od"],
        "total_income_od": summary["total_income_od"],
        "total_fee_od": summary["total_fee_od"],
        "platform_fee_od": summary["total_fee_od"],
        "entries": summary["entries"],
        "refunds": refunds,
        "refund_records": refunds,
        "top_owners": top_owners,
    }


def mature_pending(conn: sqlite3.Connection, now=None, *, ledger_id=None) -> int:
    """Move due pending rows to available and credit owner balances once.

    Each row is validated before any write. A malformed row (missing owner,
    unknown owner, invalid amount or settlement timestamp) is skipped and left
    ``pending`` so it can never block or lose money for the rest of the batch.
    """
    cutoff = _timestamp(now, "now")
    query = """SELECT id, owner, income_od, available_at, aid
             FROM hosting_ledger
            WHERE state='pending'
              AND available_at IS NOT NULL
              AND available_at<>''
              AND available_at<=?"""
    args: list[object] = [cutoff]
    if ledger_id is not None:
        if isinstance(ledger_id, bool):
            raise HostingLedgerError("ledger_id 无效")
        try:
            target_id = int(ledger_id)
        except (TypeError, ValueError):
            raise HostingLedgerError("ledger_id 无效") from None
        query += " AND id=?"
        args.append(target_id)
    query += " ORDER BY id"
    rows = conn.execute(query, args).fetchall()
    processed = 0
    for row in rows:
        ledger_id, owner, income_raw, available_raw = row[0], row[1], row[2], row[3]
        aid = row[4] if len(row) > 4 else None
        try:
            if not isinstance(available_raw, str):
                raise HostingLedgerError("available_at 时间无效")
            available_text = _timestamp(available_raw, "available_at")
            if available_text > cutoff:
                continue
            income = _money(income_raw, "income_od", nonnegative=False)
            if owner is None:
                raise HostingLedgerError(f"账本行缺少收益账户：{ledger_id}")
            if not conn.execute(
                "SELECT 1 FROM users WHERE id=?", (owner,)
            ).fetchone():
                raise HostingLedgerError(f"收益账户不存在：{owner}")
        except Exception as exc:
            log.warning("跳过异常托管账本行 %s: %s", ledger_id, exc)
            continue
        cursor = conn.execute(
            "UPDATE hosting_ledger SET state='available' WHERE id=? AND state='pending'",
            (ledger_id,),
        )
        if cursor.rowcount != 1:
            continue
        try:
            from .. import wallet_journal
            wallet_journal.tag(conn, "hosting_income", ledger_id)
            credited = conn.execute(
                "UPDATE users SET balance_od=round(balance_od+?,8) WHERE id=?",
                (income, owner),
            )
            if credited.rowcount != 1:
                raise HostingLedgerError(f"收益账户不存在：{owner}")
        except sqlite3.Error:
            raise
        except Exception as exc:
            # Do not leave a row available without crediting its owner.
            conn.execute(
                "UPDATE hosting_ledger SET state='pending' WHERE id=? AND state='available'",
                (ledger_id,),
            )
            log.warning("跳过异常托管账本行 %s: %s", ledger_id, exc)
            continue
        notice_events.emit(
            conn,
            owner,
            "hosting",
            "托管收益已入账",
            f"托管账户 #{aid} 的收益 {_format_amount(income)} 已到期入账至余额。",
            created=_epoch_for(cutoff),
            dedup_key=f"earn_mature:{ledger_id}",
        )
        processed += 1
    return processed
