"""Immutable income ledger for hosted accounts (phase T5, phase-two settlement).

The ledger records each settlement as an ``earn`` row with 8-decimal monetary
values. ``sharing.finish`` writes new earnings as ``state='pending'`` with an
``available_at`` settlement deadline; ``mature_pending`` moves due rows to
``state='available'`` and credits ``users.balance_od`` exactly once.

Callers own the transaction: this module never commits or rolls back.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Final
from zoneinfo import ZoneInfo

log = logging.getLogger("signin_panel.hosting.ledger")

_STEP: Final = Decimal("0.00000001")
_TZ: Final = ZoneInfo("Asia/Shanghai")
_TIME_FORMAT: Final = "%Y-%m-%d %H:%M:%S"
_STATES: Final = frozenset({"pending", "available", "voided"})
_MONEY_FIELDS: Final = ("charge_od", "fee_rate", "fee_od", "income_od")


class HostingLedgerError(ValueError):
    """Raised when a hosting ledger operation fails validation."""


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
    return int(cursor.lastrowid)


def owner_summary(conn: sqlite3.Connection, owner) -> dict:
    """Summarize an owner's ledger. Voided rows count as entries only."""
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


def list_entries(
    conn: sqlite3.Connection, *, owner=None, aid=None, limit: int = 100
) -> list[dict]:
    """List ledger rows newest-first, optionally filtered by owner/account."""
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


def mature_pending(conn: sqlite3.Connection, now=None, *, ledger_id=None) -> int:
    """Move due pending rows to available and credit owner balances once.

    Each row is validated before any write. A malformed row (missing owner,
    unknown owner, invalid amount or settlement timestamp) is skipped and left
    ``pending`` so it can never block or lose money for the rest of the batch.
    """
    cutoff = _timestamp(now, "now")
    query = """SELECT id, owner, income_od, available_at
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
            credited = conn.execute(
                "UPDATE users SET balance_od=round(balance_od+?,8) WHERE id=?",
                (income, owner),
            )
            if credited.rowcount != 1:
                raise HostingLedgerError(f"收益账户不存在：{owner}")
        except Exception as exc:
            # Do not leave a row available without crediting its owner.
            conn.execute(
                "UPDATE hosting_ledger SET state='pending' WHERE id=? AND state='available'",
                (ledger_id,),
            )
            log.warning("跳过异常托管账本行 %s: %s", ledger_id, exc)
            continue
        processed += 1
    return processed
