"""Schema for the redesigned hosting tables.

Only creates new tables/indexes; it never touches legacy hosting tables.
Monetary columns use REAL to match the rest of the SQLite schema; callers use
Decimal + 8-decimal rounding at the boundaries, as in sharing.py/platform_db.py.
"""

from __future__ import annotations

import sqlite3
from typing import Final

ACCOUNT_STATES: Final = (
    "draft",
    "pending",
    "active",
    "paused",
    "suspended",
    "degraded",
    "rejected",
    "withdrawn",
)
DAILY_BUDGET_KINDS: Final = ("od", "tokens", "percent")
LEDGER_KINDS: Final = ("earn", "fee", "refund", "adjust")
LEDGER_STATES: Final = ("pending", "available", "voided")

_ACCOUNT_STATE_SQL = ",".join(f"'{value}'" for value in ACCOUNT_STATES)
_DAILY_BUDGET_KIND_SQL = ",".join(f"'{value}'" for value in DAILY_BUDGET_KINDS)
_LEDGER_KIND_SQL = ",".join(f"'{value}'" for value in LEDGER_KINDS)
_LEDGER_STATE_SQL = ",".join(f"'{value}'" for value in LEDGER_STATES)

_STATEMENTS: Final = (
    f"""
    CREATE TABLE IF NOT EXISTS hosting_accounts (
      aid INTEGER PRIMARY KEY,
      owner INTEGER,
      state TEXT NOT NULL DEFAULT 'draft'
        CHECK (state IN ({_ACCOUNT_STATE_SQL})),
      daily_budget_kind TEXT NOT NULL DEFAULT 'od'
        CHECK (daily_budget_kind IN ({_DAILY_BUDGET_KIND_SQL})),
      daily_budget_value REAL NOT NULL DEFAULT 0,
      concurrency_limit INTEGER NOT NULL DEFAULT 3,
      allow_self_use INTEGER NOT NULL DEFAULT 0,
      image_daily_limit INTEGER NOT NULL DEFAULT 0,
      fee_rate_snapshot REAL,
      submitted_at TEXT,
      reviewed_by INTEGER,
      review_reason TEXT,
      created_at TEXT NOT NULL DEFAULT '',
      updated_at TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hosting_accounts_owner ON hosting_accounts(owner)",
    "CREATE INDEX IF NOT EXISTS idx_hosting_accounts_state ON hosting_accounts(state)",
    """
    CREATE TABLE IF NOT EXISTS hosting_budget_holds (
      request_id TEXT PRIMARY KEY,
      aid INTEGER NOT NULL,
      amount_od REAL NOT NULL DEFAULT 0,
      expires_at INTEGER NOT NULL,
      est_tokens INTEGER NOT NULL DEFAULT 0,
      est_images INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hosting_budget_holds_aid ON hosting_budget_holds(aid)",
    "CREATE INDEX IF NOT EXISTS idx_hosting_budget_holds_expires ON hosting_budget_holds(expires_at)",
    """
    CREATE TABLE IF NOT EXISTS hosting_daily_usage (
      aid INTEGER NOT NULL,
      day TEXT NOT NULL,
      used_od REAL NOT NULL DEFAULT 0,
      calls INTEGER NOT NULL DEFAULT 0,
      tokens INTEGER NOT NULL DEFAULT 0,
      images INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY (aid, day)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hosting_daily_usage_day ON hosting_daily_usage(day)",
    f"""
    CREATE TABLE IF NOT EXISTS hosting_ledger (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      aid INTEGER NOT NULL,
      owner INTEGER,
      usage_log_id INTEGER,
      kind TEXT NOT NULL CHECK (kind IN ({_LEDGER_KIND_SQL})),
      charge_od REAL NOT NULL DEFAULT 0,
      fee_rate REAL NOT NULL DEFAULT 0,
      fee_od REAL NOT NULL DEFAULT 0,
      income_od REAL NOT NULL DEFAULT 0,
      state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ({_LEDGER_STATE_SQL})),
      available_at TEXT,
      created_at TEXT NOT NULL DEFAULT '',
      detail_json TEXT NOT NULL DEFAULT '{{}}',
      UNIQUE (usage_log_id, kind)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hosting_ledger_aid ON hosting_ledger(aid, id)",
    "CREATE INDEX IF NOT EXISTS idx_hosting_ledger_owner ON hosting_ledger(owner, id)",
    "CREATE INDEX IF NOT EXISTS idx_hosting_ledger_state_available ON hosting_ledger(state, available_at)",
    "CREATE INDEX IF NOT EXISTS idx_hosting_ledger_owner_day "
    "ON hosting_ledger(owner, substr(created_at, 1, 10)) WHERE state <> 'voided'",
    "CREATE INDEX IF NOT EXISTS idx_hosting_ledger_refund_id "
    "ON hosting_ledger(id DESC) WHERE kind = 'refund'",
    """
    CREATE TABLE IF NOT EXISTS hosting_quota_snapshots (
      aid INTEGER NOT NULL,
      captured_at TEXT NOT NULL,
      kind TEXT NOT NULL,
      amount REAL,
      unit TEXT,
      raw_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hosting_quota_snapshots_aid ON hosting_quota_snapshots(aid, captured_at)",
    f"""
    CREATE TABLE IF NOT EXISTS hosting_transitions (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      aid INTEGER NOT NULL,
      from_state TEXT CHECK (from_state IS NULL OR from_state IN ({_ACCOUNT_STATE_SQL})),
      to_state TEXT NOT NULL CHECK (to_state IN ({_ACCOUNT_STATE_SQL})),
      actor TEXT,
      reason TEXT,
      created_at TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hosting_transitions_aid ON hosting_transitions(aid, id)",
    """
    CREATE TABLE IF NOT EXISTS hosting_prechecks (
      aid INTEGER PRIMARY KEY,
      checked_at TEXT NOT NULL DEFAULT '',
      passed INTEGER NOT NULL DEFAULT 0,
      detail_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
)


_HOLD_EXTRA_COLUMNS: Final = (
    ("est_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("est_images", "INTEGER NOT NULL DEFAULT 0"),
)


def ensure_schema(conn: sqlite3.Connection) -> None:
    if getattr(conn, "postgres", False):
        return
    """Create the new hosting schema. Safe to call repeatedly."""
    for statement in _STATEMENTS:
        conn.execute(statement)
    columns = {
        str(row[1])
        for row in conn.execute("PRAGMA table_info(hosting_budget_holds)")
    }
    for name, definition in _HOLD_EXTRA_COLUMNS:
        if name not in columns:
            conn.execute(
                f"ALTER TABLE hosting_budget_holds ADD COLUMN {name} {definition}"
            )
