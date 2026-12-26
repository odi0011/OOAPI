"""Idempotent legacy-data migration for the redesigned hosting tables.

Only reads legacy tables and inserts into the new hosting_* tables. Existing
new rows are never overwritten, so this can be rerun safely during rollout.
Legacy settled requests are recorded as historical available ledger entries;
their owner balances were already credited by the old settlement path and are
not touched here.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from .schema import ACCOUNT_STATES, ensure_schema

STEP = Decimal("0.00000001")
DEFAULT_CONCURRENCY_LIMIT = 3
DEFAULT_ALLOW_SELF_USE = 0


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _truthy(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no")
    return bool(value)


def _number(value) -> Decimal:
    if value is None or isinstance(value, bool):
        return Decimal(0)
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(0)
    return result if result.is_finite() else Decimal(0)


def _money(value: Decimal) -> float:
    return float(value.quantize(STEP, rounding=ROUND_HALF_UP))


def _account_states(conn: sqlite3.Connection) -> dict[str, int]:
    draft_aids: set[int] = set()
    if _table_exists(conn, "hosting_drafts"):
        draft_aids = {
            row[0] for row in conn.execute("SELECT aid FROM hosting_drafts")
        }

    active_group_aids: set[int] = set()
    group_columns = _columns(conn, "account_groups")
    member_columns = _columns(conn, "account_group_members")
    if (
        "id" in group_columns
        and {"group_id", "account_id"} <= member_columns
    ):
        member_enabled = (
            "COALESCE(m.enabled, 1) != 0"
            if "enabled" in member_columns
            else "1"
        )
        group_enabled = (
            "COALESCE(g.enabled, 1) != 0"
            if "enabled" in group_columns
            else "1"
        )
        active_group_aids = {
            row[0]
            for row in conn.execute(
                f"""SELECT DISTINCT m.account_id
                    FROM account_group_members m
                    JOIN account_groups g ON g.id = m.group_id
                    WHERE {member_enabled} AND {group_enabled}"""
            )
        }

    account_columns = _columns(conn, "accounts")
    account_info: dict[int, tuple[object, object, object]] = {}
    if "id" in account_columns:
        pending_expr = "pending_by" if "pending_by" in account_columns else "NULL"
        created_expr = "created_at" if "created_at" in account_columns else "NULL"
        updated_expr = "updated_at" if "updated_at" in account_columns else "NULL"
        for row in conn.execute(
            f"SELECT id, {pending_expr}, {created_expr}, {updated_expr} FROM accounts"
        ):
            account_info[row[0]] = (row[1], row[2], row[3])

    hosting_columns = _columns(conn, "hosting")
    if not {"aid"} <= hosting_columns:
        return {}

    def column(name: str, default: str = "NULL") -> str:
        return f"h.{name}" if name in hosting_columns else default

    rows = conn.execute(
        f"""SELECT h.aid, {column('owner')}, {column('shared', '0')},
                   {column('stopped', '0')}, {column('paused', '0')},
                   {column('percent', '0')}, {column('total', '0')},
                   {column('images', '0')}
            FROM hosting h ORDER BY h.aid"""
    ).fetchall()

    stats = {state: 0 for state in ACCOUNT_STATES}
    for row in rows:
        aid, owner, shared, stopped, paused, percent, total, images = (
            row[index] for index in range(8)
        )
        if aid is None:
            continue

        pending_by, account_created, account_updated = account_info.get(
            aid, (None, None, None)
        )
        percent_value = _number(percent)
        total_value = _number(total)
        is_draft = aid in draft_aids
        is_pending = pending_by is not None and str(pending_by).strip() != ""
        is_shared = _truthy(shared)

        if not is_shared and not is_draft and not is_pending:
            # Non-shared platform accounts are tracked by platform_ownership;
            # only hosting_* applications in progress belong in hosting_accounts.
            continue

        if is_draft:
            state = "draft"
        elif is_pending:
            state = "pending"
        elif _truthy(stopped):
            state = "suspended"
        elif _truthy(paused):
            state = "paused"
        elif aid in active_group_aids and percent_value > 0:
            state = "active"
        elif is_shared:
            state = "paused"
        else:
            # Unreachable: non-shared rows without draft/pending were skipped.
            state = "active"

        if percent_value > 0 and total_value > 0:
            budget_kind = "percent"
            budget_value = float(percent_value)
        else:
            budget_kind = "od"
            budget_value = 0.0

        image_limit = max(0, int(_number(images)))
        created_at = "" if account_created is None else str(account_created)
        updated_at = (
            str(account_updated) if account_updated is not None else ""
        ) or created_at

        cursor = conn.execute(
            """INSERT INTO hosting_accounts(
                   aid, owner, state, daily_budget_kind, daily_budget_value,
                   concurrency_limit, allow_self_use, image_daily_limit,
                   fee_rate_snapshot, submitted_at, reviewed_by, review_reason,
                   created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(aid) DO NOTHING""",
            (
                aid,
                owner,
                state,
                budget_kind,
                budget_value,
                DEFAULT_CONCURRENCY_LIMIT,
                DEFAULT_ALLOW_SELF_USE,
                image_limit,
                None,
                None,
                None,
                None,
                created_at,
                updated_at,
            ),
        )
        if cursor.rowcount:
            stats[state] += 1
    return stats


def _migrate_ledger(conn: sqlite3.Connection) -> int:
    request_columns = _columns(conn, "hosting_requests")
    if "log_id" not in request_columns or "aid" not in request_columns:
        return 0

    def column(name: str, default: str = "NULL") -> str:
        return f"r.{name}" if name in request_columns else default

    rows = conn.execute(
        f"""SELECT {column('log_id')}, {column('aid')}, {column('owner')},
                   {column('fee')}, {column('created_at')},
                   {column('charge')}, {column('commission')},
                   {column('income')}, {column('detail')}
            FROM hosting_requests r
            WHERE {column('log_id')} IS NOT NULL
            ORDER BY {column('log_id')}"""
    ).fetchall()

    owner_by_aid = {
        row[0]: row[1]
        for row in conn.execute("SELECT aid, owner FROM hosting_accounts")
    }
    inserted = 0
    for row in rows:
        (
            usage_log_id,
            aid,
            owner,
            fee_rate_raw,
            created_at_raw,
            charge_raw,
            commission_raw,
            income_raw,
            detail_raw,
        ) = (row[index] for index in range(9))
        if usage_log_id is None or aid is None:
            continue

        charge = _number(charge_raw)
        fee_rate = _number(fee_rate_raw)
        if commission_raw is not None:
            fee = _number(commission_raw)
        elif charge and fee_rate:
            fee = (charge * fee_rate / Decimal(100)).quantize(
                STEP, rounding=ROUND_HALF_UP
            )
        else:
            fee = Decimal(0)
        if income_raw is not None:
            income = _number(income_raw)
        else:
            income = (charge - fee).quantize(STEP, rounding=ROUND_HALF_UP)

        created_at = "" if created_at_raw is None else str(created_at_raw)
        available_at = created_at or None
        if detail_raw is None or str(detail_raw).strip() == "":
            detail_json = "{}"
        else:
            detail_text = str(detail_raw)
            try:
                json.loads(detail_text)
            except (TypeError, ValueError):
                detail_json = json.dumps(
                    {"legacy_detail": detail_text}, ensure_ascii=False
                )
            else:
                detail_json = detail_text

        ledger_owner = owner if owner is not None else owner_by_aid.get(aid)
        cursor = conn.execute(
            """INSERT INTO hosting_ledger(
                   aid, owner, usage_log_id, kind, charge_od, fee_rate,
                   fee_od, income_od, state, available_at, created_at,
                   detail_json
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(usage_log_id, kind) DO NOTHING""",
            (
                aid,
                ledger_owner,
                usage_log_id,
                "earn",
                _money(charge),
                float(fee_rate),
                _money(fee),
                _money(income),
                "available",
                available_at,
                created_at,
                detail_json,
            ),
        )
        if cursor.rowcount:
            inserted += 1
    return inserted


def migrate_legacy(conn: sqlite3.Connection) -> dict[str, int]:
    """Migrate legacy hosting rows into the new schema.

    Returns counts of rows inserted by this call: one key per account state
    plus ``ledger`` for historical settled requests recorded as available.
    A second identical call inserts nothing and reports zeroes.
    """
    ensure_schema(conn)
    stats = _account_states(conn)
    result = {state: stats.get(state, 0) for state in ACCOUNT_STATES}
    result["ledger"] = _migrate_ledger(conn)
    return result
