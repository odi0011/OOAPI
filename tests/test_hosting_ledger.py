"""Tests for the hosting income ledger and restored usage accounting (T5)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app import db, gateway_db, sharing
from app.hosting import (
    HostingLedgerError,
    ensure_schema,
    list_entries,
    mature_pending,
    owner_summary,
    record_earn,
)

TZ = ZoneInfo("Asia/Shanghai")


def epoch(year, month, day, hour=0, minute=0, second=0):
    return int(datetime(year, month, day, hour, minute, second, tzinfo=TZ).timestamp())


MINIMAL_REQUESTS_SCHEMA = """
CREATE TABLE hosting_requests (
    rid TEXT PRIMARY KEY,
    aid INTEGER,
    uid INTEGER,
    owner INTEGER,
    shared INTEGER,
    fee REAL,
    identity TEXT,
    expires INTEGER,
    log_id INTEGER UNIQUE,
    created_at TEXT,
    charge REAL,
    commission REAL,
    income REAL,
    detail TEXT
);
"""


class HostingLedgerTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        ensure_schema(self.conn)
        self.conn.execute(
            "CREATE TABLE users(id INTEGER PRIMARY KEY, balance_od REAL NOT NULL DEFAULT 0)"
        )
        self.conn.execute("INSERT INTO users(id, balance_od) VALUES(10, 1.0)")
        self.conn.execute("INSERT INTO users(id, balance_od) VALUES(20, 0.0)")

    # 1. record_earn fields, timestamp normalization, and idempotency.
    def test_record_earn_fields_and_idempotency(self):
        when = epoch(2026, 1, 2, 3, 4, 5)
        first = record_earn(
            self.conn,
            aid=5,
            owner=10,
            usage_log_id=501,
            charge_od=Decimal("10"),
            fee_rate=5,
            fee_od=Decimal("0.5"),
            income_od=Decimal("9.5"),
            state="available",
            now=when,
            detail={"rid": "req-1", "username": "alice"},
        )
        self.assertIsInstance(first, int)
        row = self.conn.execute(
            """SELECT aid, owner, usage_log_id, kind, charge_od, fee_rate,
                      fee_od, income_od, state, available_at, created_at, detail_json
                 FROM hosting_ledger WHERE id=?""",
            (first,),
        ).fetchone()
        self.assertEqual(row[:4], (5, 10, 501, "earn"))
        for actual, expected in zip(row[4:8], (10.0, 5.0, 0.5, 9.5)):
            self.assertAlmostEqual(actual, expected, places=8)
        self.assertEqual(row[8], "available")
        self.assertEqual(row[9], "2026-01-02 03:04:05")
        self.assertEqual(row[10], "2026-01-02 03:04:05")
        self.assertEqual(
            json.loads(row[11]), {"rid": "req-1", "username": "alice"}
        )

        # Repeated calls for the same usage log return the existing id and do
        # not insert another row or overwrite the original amounts.
        second = record_earn(
            self.conn,
            aid=5,
            owner=10,
            usage_log_id=501,
            charge_od=99,
            fee_rate=50,
            fee_od=49.5,
            income_od=49.5,
            state="pending",
            now="2026-01-03 00:00:00",
        )
        self.assertEqual(second, first)
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM hosting_ledger").fetchone()[0], 1
        )
        stored = self.conn.execute(
            "SELECT charge_od, income_od, state FROM hosting_ledger WHERE id=?", (first,)
        ).fetchone()
        self.assertEqual(tuple(stored), (10.0, 9.5, "available"))

        # Missing usage_log_id is skipped; invalid state is rejected.
        self.assertIsNone(
            record_earn(
                self.conn,
                aid=5,
                owner=10,
                usage_log_id=None,
                charge_od=1,
                fee_rate=5,
                fee_od=0.05,
                income_od=0.95,
            )
        )
        with self.assertRaises(HostingLedgerError):
            record_earn(
                self.conn,
                aid=5,
                owner=10,
                usage_log_id=502,
                charge_od=1,
                fee_rate=5,
                fee_od=0.05,
                income_od=0.95,
                state="unknown",
            )

    # 2. owner_summary aggregates pending/available and excludes voided.
    def test_owner_summary_pending_available_and_voided(self):
        record_earn(
            self.conn,
            aid=1,
            owner=10,
            usage_log_id=601,
            charge_od=10,
            fee_rate=5,
            fee_od=0.5,
            income_od=9.5,
            state="pending",
            now="2026-01-02 00:00:00",
        )
        record_earn(
            self.conn,
            aid=1,
            owner=10,
            usage_log_id=602,
            charge_od=4,
            fee_rate=5,
            fee_od=0.2,
            income_od=3.8,
            state="available",
            now="2026-01-02 00:00:00",
        )
        record_earn(
            self.conn,
            aid=1,
            owner=10,
            usage_log_id=603,
            charge_od=100,
            fee_rate=5,
            fee_od=5,
            income_od=95,
            state="voided",
            now="2026-01-02 00:00:00",
        )
        record_earn(
            self.conn,
            aid=2,
            owner=20,
            usage_log_id=604,
            charge_od=20,
            fee_rate=5,
            fee_od=1,
            income_od=19,
            state="available",
            now="2026-01-02 00:00:00",
        )
        summary = owner_summary(self.conn, 10)
        self.assertAlmostEqual(summary["pending_od"], 9.5, places=8)
        self.assertAlmostEqual(summary["available_od"], 3.8, places=8)
        self.assertAlmostEqual(summary["total_income_od"], 13.3, places=8)
        self.assertAlmostEqual(summary["total_fee_od"], 0.7, places=8)
        self.assertEqual(summary["entries"], 3)
        self.assertEqual(owner_summary(self.conn, 99)["entries"], 0)

        entries = list_entries(self.conn, owner=10, limit=2)
        self.assertEqual(len(entries), 2)
        self.assertGreater(entries[0]["id"], entries[1]["id"])
        self.assertTrue(all(entry["owner"] == 10 for entry in entries))

    # 3. mature_pending only credits due rows, exactly once.
    def test_mature_pending_due_once_and_future_untouched(self):
        due_id = record_earn(
            self.conn,
            aid=1,
            owner=10,
            usage_log_id=701,
            charge_od=5,
            fee_rate=5,
            fee_od=0.25,
            income_od=4.75,
            state="pending",
            available_at="2026-01-02 12:00:00",
            now="2026-01-02 00:00:00",
        )
        future_id = record_earn(
            self.conn,
            aid=1,
            owner=10,
            usage_log_id=702,
            charge_od=6,
            fee_rate=5,
            fee_od=0.3,
            income_od=5.7,
            state="pending",
            available_at="2026-01-03 12:00:00",
            now="2026-01-02 00:00:00",
        )

        before = epoch(2026, 1, 2, 11, 59, 59)
        self.assertEqual(mature_pending(self.conn, now=before), 0)
        self.assertAlmostEqual(
            self.conn.execute("SELECT balance_od FROM users WHERE id=10").fetchone()[0],
            1.0,
            places=8,
        )

        at_due = epoch(2026, 1, 2, 12, 0, 0)
        self.assertEqual(mature_pending(self.conn, now=at_due), 1)
        states = dict(
            self.conn.execute(
                "SELECT id, state FROM hosting_ledger"
            ).fetchall()
        )
        self.assertEqual(states[due_id], "available")
        self.assertEqual(states[future_id], "pending")
        self.assertAlmostEqual(
            self.conn.execute("SELECT balance_od FROM users WHERE id=10").fetchone()[0],
            5.75,
            places=8,
        )
        # Amounts are never modified by maturation.
        amounts = self.conn.execute(
            "SELECT charge_od, fee_od, income_od FROM hosting_ledger WHERE id=?",
            (due_id,),
        ).fetchone()
        self.assertAlmostEqual(amounts[0], 5.0, places=8)
        self.assertAlmostEqual(amounts[1], 0.25, places=8)
        self.assertAlmostEqual(amounts[2], 4.75, places=8)

        # Repeating at the same time or later does not double-credit.
        self.assertEqual(mature_pending(self.conn, now=at_due), 0)
        self.assertEqual(
            mature_pending(self.conn, now="2026-01-03 12:00:00"), 1
        )
        self.assertEqual(
            mature_pending(self.conn, now="2026-01-04 12:00:00"), 0
        )
        self.assertAlmostEqual(
            self.conn.execute("SELECT balance_od FROM users WHERE id=10").fetchone()[0],
            11.45,
            places=8,
        )


class SharingFinishLedgerTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            "CREATE TABLE users(id INTEGER PRIMARY KEY, balance_od REAL NOT NULL DEFAULT 0)"
        )
        self.conn.execute("INSERT INTO users(id, balance_od) VALUES(2, 1.0)")
        self.conn.execute(
            "CREATE TABLE hosting_policy(id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
        )
        self._set_policy()

    def _set_policy(self, hours=None):
        cfg = {"fee": 5, "limit": 0, "apps": []}
        if hours is not None:
            cfg["settlement_hours"] = hours
        self.conn.execute(
            "INSERT INTO hosting_policy(id,value) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value",
            (json.dumps(cfg),),
        )

    @staticmethod
    def _request(conn, rid="req-fin-1", *, log_id=None, uid=3, owner=2):
        conn.execute(
            """INSERT INTO hosting_requests(
                   rid, aid, uid, owner, shared, fee, identity, expires,
                   log_id, created_at, charge, commission, income, detail
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (rid, 5, uid, owner, 1, 10.0, "{}", 0, log_id, None, None, None, None, None),
        )

    def _balance(self, uid=2):
        return self.conn.execute(
            "SELECT balance_od FROM users WHERE id=?", (uid,)
        ).fetchone()[0]

    # 4. sharing.finish writes a pending earn row with default 24h settlement
    #    delay and does not credit balance until the row matures.
    def test_finish_writes_pending_ledger_with_default_24h(self):
        self.conn.executescript(MINIMAL_REQUESTS_SCHEMA)
        ensure_schema(self.conn)
        self._request(self.conn)
        when = "2026-01-02 03:04:05"
        sharing.finish(
            self.conn,
            "req-fin-1",
            901,
            when,
            (2, 9.0, 1.0),
            10.0,
            {"username": "alice", "group_name": "vip"},
        )
        row = self.conn.execute(
            """SELECT aid, owner, usage_log_id, kind, charge_od, fee_rate,
                      fee_od, income_od, state, available_at, created_at, detail_json
                 FROM hosting_ledger"""
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["aid"], 5)
        self.assertEqual(row["owner"], 2)
        self.assertEqual(row["usage_log_id"], 901)
        self.assertEqual(row["kind"], "earn")
        self.assertAlmostEqual(row["charge_od"], 10.0, places=8)
        self.assertAlmostEqual(row["fee_rate"], 10.0, places=8)
        self.assertAlmostEqual(row["fee_od"], 1.0, places=8)
        self.assertAlmostEqual(row["income_od"], 9.0, places=8)
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["available_at"], "2026-01-03 03:04:05")
        self.assertEqual(row["created_at"], when)
        detail = json.loads(row["detail_json"])
        self.assertEqual(detail["rid"], "req-fin-1")
        self.assertEqual(detail["username"], "alice")
        self.assertEqual(detail["group_name"], "vip")
        request = self.conn.execute(
            "SELECT log_id, charge, commission, income FROM hosting_requests"
        ).fetchone()
        self.assertEqual(tuple(request), (901, 10.0, 1.0, 9.0))
        self.assertAlmostEqual(self._balance(), 1.0, places=8)
        self.assertEqual(
            mature_pending(self.conn, now="2026-01-03 03:04:04"), 0
        )
        self.assertAlmostEqual(self._balance(), 1.0, places=8)
        self.assertEqual(
            mature_pending(self.conn, now="2026-01-03 03:04:05"), 1
        )
        self.assertAlmostEqual(self._balance(), 10.0, places=8)

    # 5. settle snap carries settlement_hours/available_at and never credits
    #    balance; finish uses the configured fractional settlement delay.
    def test_finish_custom_settlement_hours_and_snap(self):
        self._set_policy(12.5)
        self.conn.executescript(MINIMAL_REQUESTS_SCHEMA)
        ensure_schema(self.conn)
        self._request(self.conn)
        when = "2026-01-02 03:04:05"
        snap = {}
        split = sharing.settle(
            self.conn, "req-fin-1", 5, 3, 10.0, snap, {}, when
        )
        self.assertEqual(split, (2, 9.0, 1.0))
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM hosting_ledger").fetchone()[0], 0
        )
        self.assertAlmostEqual(self._balance(), 1.0, places=8)
        self.assertEqual(snap["sharing"]["rate"], 10)
        self.assertAlmostEqual(snap["sharing"]["fee"], 1.0, places=8)
        self.assertAlmostEqual(snap["sharing"]["income"], 9.0, places=8)
        self.assertEqual(snap["sharing"]["settlement_hours"], 12.5)
        self.assertEqual(snap["sharing"]["available_at"], "2026-01-02 15:34:05")

        sharing.finish(
            self.conn,
            "req-fin-1",
            905,
            when,
            split,
            10.0,
            {"username": "alice", "group_name": "vip"},
        )
        row = self.conn.execute(
            "SELECT state, available_at, income_od FROM hosting_ledger"
        ).fetchone()
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["available_at"], "2026-01-02 15:34:05")
        self.assertAlmostEqual(row["income_od"], 9.0, places=8)
        self.assertAlmostEqual(self._balance(), 1.0, places=8)

    # 6. Zero settlement delay writes pending at now and matures exactly once.
    def test_finish_zero_settlement_hours_credits_once(self):
        self._set_policy(0)
        self.conn.executescript(MINIMAL_REQUESTS_SCHEMA)
        ensure_schema(self.conn)
        self._request(self.conn)
        when = "2026-01-02 03:04:05"
        snap = {}
        split = sharing.settle(
            self.conn, "req-fin-1", 5, 3, 10.0, snap, {}, when
        )
        self.assertEqual(snap["sharing"]["settlement_hours"], 0)
        self.assertEqual(snap["sharing"]["available_at"], when)
        args = (
            self.conn,
            "req-fin-1",
            906,
            when,
            split,
            10.0,
            {"username": "alice", "group_name": "vip"},
        )
        sharing.finish(*args)
        row = self.conn.execute(
            "SELECT state, available_at, income_od FROM hosting_ledger"
        ).fetchone()
        self.assertEqual(row["state"], "available")
        self.assertEqual(row["available_at"], when)
        self.assertAlmostEqual(row["income_od"], 9.0, places=8)
        self.assertAlmostEqual(self._balance(), 10.0, places=8)

        sharing.finish(*args)
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM hosting_ledger").fetchone()[0], 1
        )
        self.assertEqual(mature_pending(self.conn, now=when), 0)
        self.assertAlmostEqual(self._balance(), 10.0, places=8)

    # 7. Repeated finish for the same log_id keeps a single ledger row and
    #    never double-credits before or after maturation.
    def test_finish_repeated_does_not_duplicate_ledger(self):
        self.conn.executescript(MINIMAL_REQUESTS_SCHEMA)
        ensure_schema(self.conn)
        self._request(self.conn)
        when = "2026-01-02 03:04:05"
        args = (
            self.conn,
            "req-fin-1",
            902,
            when,
            (2, 9.0, 1.0),
            10.0,
            {"username": "alice", "group_name": "vip"},
        )
        sharing.finish(*args)
        sharing.finish(*args)
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM hosting_ledger").fetchone()[0], 1
        )
        self.assertAlmostEqual(self._balance(), 1.0, places=8)
        self.assertEqual(
            mature_pending(self.conn, now="2026-01-03 03:04:05"), 1
        )
        self.assertAlmostEqual(self._balance(), 10.0, places=8)
        sharing.finish(*args)
        self.assertEqual(
            mature_pending(self.conn, now="2026-01-04 03:04:05"), 0
        )
        self.assertAlmostEqual(self._balance(), 10.0, places=8)
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM hosting_ledger").fetchone()[0], 1
        )

    # 8. Legacy phase-one available rows stay untouched and are not re-credited.
    def test_finish_legacy_available_row_not_recredited(self):
        self.conn.executescript(MINIMAL_REQUESTS_SCHEMA)
        ensure_schema(self.conn)
        legacy_id = record_earn(
            self.conn,
            aid=5,
            owner=2,
            usage_log_id=907,
            charge_od=10,
            fee_rate=10,
            fee_od=1,
            income_od=9,
            state="available",
            available_at="2026-01-01 00:00:00",
            now="2026-01-01 00:00:00",
        )
        self.conn.execute("UPDATE users SET balance_od=10.0 WHERE id=2")
        self._request(self.conn)
        sharing.finish(
            self.conn,
            "req-fin-1",
            907,
            "2026-01-02 03:04:05",
            (2, 9.0, 1.0),
            10.0,
            {"username": "alice", "group_name": "vip"},
        )
        rows = self.conn.execute(
            "SELECT id, state, available_at, income_od FROM hosting_ledger"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], legacy_id)
        self.assertEqual(rows[0]["state"], "available")
        self.assertEqual(rows[0]["available_at"], "2026-01-01 00:00:00")
        self.assertAlmostEqual(rows[0]["income_od"], 9.0, places=8)
        self.assertAlmostEqual(self._balance(), 10.0, places=8)
        self.assertEqual(
            mature_pending(self.conn, now="2026-02-01 00:00:00"), 0
        )
        self.assertAlmostEqual(self._balance(), 10.0, places=8)

    # 9. Missing income account raises without writing a ledger row.
    def test_missing_income_account_errors_without_ledger(self):
        self.conn.executescript(MINIMAL_REQUESTS_SCHEMA)
        ensure_schema(self.conn)
        when = "2026-01-02 03:04:05"
        self._request(self.conn, "req-missing-settle", uid=3, owner=999)
        with self.assertRaises(ValueError) as ctx:
            sharing.settle(
                self.conn, "req-missing-settle", 5, 3, 10.0, {}, {}, when
            )
        self.assertEqual(str(ctx.exception), "收益账户不存在")
        self._request(self.conn, "req-missing-finish", uid=3, owner=999)
        with self.assertRaises(ValueError) as ctx:
            sharing.finish(
                self.conn,
                "req-missing-finish",
                908,
                when,
                (999, 9.0, 1.0),
                10.0,
                {},
            )
        self.assertEqual(str(ctx.exception), "收益账户不存在")
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM hosting_ledger").fetchone()[0], 0
        )
        self.assertAlmostEqual(self._balance(), 1.0, places=8)

    # 10. Zero income does not create a meaningless ledger row or credit.
    def test_finish_zero_income_writes_no_ledger_row(self):
        self.conn.executescript(MINIMAL_REQUESTS_SCHEMA)
        ensure_schema(self.conn)
        self._request(self.conn)
        when = "2026-01-02 03:04:05"
        snap = {}
        split = sharing.settle(
            self.conn, "req-fin-1", 5, 3, 0.0, snap, {}, when
        )
        self.assertEqual(split, (2, 0.0, 0.0))
        self.assertAlmostEqual(snap["sharing"]["income"], 0.0, places=8)
        sharing.finish(
            self.conn,
            "req-fin-1",
            909,
            when,
            split,
            0.0,
            {"username": "alice", "group_name": "vip"},
        )
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM hosting_ledger").fetchone()[0], 0
        )
        self.assertAlmostEqual(self._balance(), 1.0, places=8)

    # 11. Self-use earnings follow the same pending path as any other owner.
    def test_self_use_income_is_pending(self):
        self.conn.executescript(MINIMAL_REQUESTS_SCHEMA)
        ensure_schema(self.conn)
        self._request(self.conn, uid=2, owner=2)
        when = "2026-01-02 03:04:05"
        snap = {}
        split = sharing.settle(
            self.conn, "req-fin-1", 5, 2, 10.0, snap, {}, when
        )
        self.assertEqual(split[0], 2)
        sharing.finish(
            self.conn,
            "req-fin-1",
            910,
            when,
            split,
            10.0,
            {"username": "alice", "group_name": "vip"},
        )
        row = self.conn.execute(
            "SELECT state, available_at FROM hosting_ledger"
        ).fetchone()
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["available_at"], "2026-01-03 03:04:05")
        self.assertAlmostEqual(self._balance(), 1.0, places=8)
        self.assertEqual(
            mature_pending(self.conn, now="2026-01-03 03:04:05"), 1
        )
        self.assertAlmostEqual(self._balance(), 10.0, places=8)

    def test_finish_tolerates_missing_ledger_table(self):
        self.conn.executescript(MINIMAL_REQUESTS_SCHEMA)
        self._request(self.conn)
        sharing.finish(
            self.conn,
            "req-fin-1",
            903,
            "2026-01-02 03:04:05",
            (2, 9.0, 1.0),
            10.0,
            {"username": "alice", "group_name": "vip"},
        )
        request = self.conn.execute(
            "SELECT log_id, charge, commission, income FROM hosting_requests"
        ).fetchone()
        self.assertEqual(tuple(request), (903, 10.0, 1.0, 9.0))


class SharedUsageAccountingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        for patcher in (
            patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        db.init_db()
        gateway_db.ensure_tables()
        with db.db() as c:
            for row in (
                (1, "admin", "superadmin"),
                (2, "owner", "viewer"),
                (3, "caller", "viewer"),
            ):
                c.execute(
                    "INSERT INTO users(id,username,role,password_hash,created_at,updated_at) "
                    "VALUES(?,?,?,'','','')",
                    row,
                )
            c.execute("UPDATE users SET balance_od=100 WHERE id=3")
            c.execute(
                "INSERT INTO hosting_policy(id,value) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value",
                (json.dumps({"fee": 10, "limit": 0, "apps": []}),),
            )
            c.execute(
                "INSERT INTO accounts(id,app,name,credential,profile,created_at,updated_at) "
                "VALUES(190,'workbuddy','shared-acct','{}','{}','','')"
            )
            c.execute(
                """INSERT INTO hosting(
                       aid, owner, shared, requested, percent, total,
                       stopped, paused, calls, tokens, images
                   ) VALUES(190, 2, 1, NULL, 100, 100, 0, 0, 0, 0, 0)"""
            )
        self.group = gateway_db.create_group(
            {"name": "shared-usage-group", "price_factor": 1.0}
        )
        self.key, _ = gateway_db.create_gateway_key(
            3, {"group_id": self.group["id"], "name": "shared-key"}
        )

    # 6. record_usage keeps real upstream cost and computes profit as fee-cost.
    def test_record_usage_shared_keeps_upstream_cost_and_ledger(self):
        gateway_db.reserve_charge("shared-1", self.key, 4.0, 190, False)
        log_id = gateway_db.record_usage(
            request_id="shared-1",
            key_id=self.key["id"],
            user_id=3,
            group_id=self.group["id"],
            account_id=190,
            protocol="openai",
            model="model-a",
            prompt_tokens=10,
            completion_tokens=5,
            cost_od=4.0,
            upstream_cost_od=0.25,
            profit_od=99.0,
            status_code=200,
            price_snapshot={"factor": 1.0},
        )
        with db.db() as c:
            log = c.execute(
                """SELECT id, cost_od, upstream_cost_od, profit_od, billing_mode,
                          price_snapshot, account_id
                     FROM gateway_usage_logs WHERE id=?""",
                (log_id,),
            ).fetchone()
            self.assertAlmostEqual(log["cost_od"], 4.0, places=8)
            self.assertAlmostEqual(log["upstream_cost_od"], 0.25, places=8)
            self.assertAlmostEqual(log["profit_od"], 0.15, places=8)
            self.assertEqual(log["billing_mode"], "shared")
            snapshot = json.loads(log["price_snapshot"])
            self.assertEqual(snapshot["sharing"]["rate"], 10)
            self.assertAlmostEqual(snapshot["sharing"]["fee"], 0.4, places=8)
            self.assertAlmostEqual(snapshot["sharing"]["income"], 3.6, places=8)
            self.assertEqual(snapshot["sharing"]["settlement_hours"], 24)
            self.assertEqual(snapshot["meter"]["mode"], "shared")

            ledger = c.execute(
                "SELECT * FROM hosting_ledger WHERE usage_log_id=?",
                (log_id,),
            ).fetchone()
            self.assertIsNotNone(ledger)
            self.assertEqual(ledger["kind"], "earn")
            self.assertEqual(ledger["state"], "pending")
            self.assertEqual(ledger["aid"], 190)
            self.assertEqual(ledger["owner"], 2)
            self.assertAlmostEqual(ledger["charge_od"], 4.0, places=8)
            self.assertAlmostEqual(ledger["fee_rate"], 10.0, places=8)
            self.assertAlmostEqual(ledger["fee_od"], 0.4, places=8)
            self.assertAlmostEqual(ledger["income_od"], 3.6, places=8)
            expected_available = (
                datetime.strptime(ledger["created_at"], "%Y-%m-%d %H:%M:%S")
                + timedelta(hours=24)
            ).strftime("%Y-%m-%d %H:%M:%S")
            self.assertEqual(ledger["available_at"], expected_available)
            self.assertEqual(snapshot["sharing"]["available_at"], expected_available)
            balance = c.execute(
                "SELECT balance_od FROM users WHERE id=2"
            ).fetchone()[0]
            self.assertAlmostEqual(balance, 0.0, places=8)

            self.assertEqual(
                mature_pending(c, now=ledger["available_at"]), 1
            )
            balance = c.execute(
                "SELECT balance_od FROM users WHERE id=2"
            ).fetchone()[0]
            self.assertAlmostEqual(balance, 3.6, places=8)
            self.assertEqual(
                c.execute(
                    "SELECT state FROM hosting_ledger WHERE id=?", (ledger["id"],)
                ).fetchone()[0],
                "available",
            )
            self.assertEqual(
                mature_pending(c, now=ledger["available_at"]), 0
            )
            self.assertAlmostEqual(
                c.execute(
                    "SELECT balance_od FROM users WHERE id=2"
                ).fetchone()[0],
                3.6,
                places=8,
            )


class HostingPolicyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        patcher = patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        gateway_db.ensure_tables()
        self.admin = {
            "id": 1,
            "username": "admin",
            "role": "superadmin",
            "permissions": [],
        }
        self.viewer = {
            "id": 2,
            "username": "viewer",
            "role": "viewer",
            "permissions": ["accounts:read"],
        }

    def _policy(self):
        with db.db() as c:
            return sharing.policy(c)

    def _saved_value(self):
        with db.db() as c:
            row = c.execute("SELECT value FROM hosting_policy WHERE id=1").fetchone()
            return json.loads(row[0]) if row else None

    def test_legacy_config_without_settlement_hours_defaults_to_24(self):
        with db.db() as c:
            c.execute(
                "INSERT INTO hosting_policy(id,value) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value",
                (json.dumps({"fee": 10, "limit": 0, "apps": []}),),
            )
        cfg = self._policy()
        self.assertEqual(cfg["fee"], 10)
        self.assertEqual(cfg["settlement_hours"], 24)

    def test_save_roundtrip_settlement_hours_including_fractional_and_zero(self):
        saved = sharing.save(
            dict(apps=[], fee=5, limit=0, settlement_hours=12.5), self.admin
        )
        self.assertEqual(saved["settlement_hours"], 12.5)
        self.assertEqual(self._policy()["settlement_hours"], 12.5)
        self.assertEqual(self._saved_value()["settlement_hours"], 12.5)

        self.assertEqual(
            sharing.save(
                dict(apps=[], fee=5, limit=0, settlement_hours=0), self.admin
            )["settlement_hours"],
            0,
        )
        self.assertEqual(self._policy()["settlement_hours"], 0)

        self.assertEqual(
            sharing.save(
                dict(apps=[], fee=5, limit=0, settlement_hours=720), self.admin
            )["settlement_hours"],
            720,
        )
        self.assertEqual(self._policy()["settlement_hours"], 720)

    def test_save_missing_settlement_hours_uses_default_24(self):
        saved = sharing.save(dict(apps=[], fee=5, limit=0), self.admin)
        self.assertEqual(saved["settlement_hours"], 24)
        self.assertEqual(self._policy()["settlement_hours"], 24)

    def test_save_rejects_invalid_settlement_hours(self):
        sharing.save(
            dict(apps=[], fee=5, limit=0, settlement_hours=7), self.admin
        )
        for bad in (
            -1,
            -0.01,
            720.01,
            721,
            "24",
            True,
            False,
            None,
            float("nan"),
            float("inf"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(sharing.HTTPException) as ctx:
                    sharing.save(
                        dict(apps=[], fee=5, limit=0, settlement_hours=bad),
                        self.admin,
                    )
                self.assertEqual(ctx.exception.status_code, 422)
                self.assertEqual(self._policy()["settlement_hours"], 7)

    def test_config_view_public_settlement_hours_without_private_details(self):
        sharing.save(
            dict(apps=[], fee=5, limit=0, settlement_hours=6), self.admin
        )
        public = sharing.config(self.viewer)
        self.assertEqual(public["settlement_hours"], 6)
        self.assertEqual(public["disabled"], [])
        self.assertEqual(public["choices"], [])
        self.assertEqual(public["available"], [])
        self.assertNotIn("groups", public)
        admin_view = sharing.config(self.admin)
        self.assertEqual(admin_view["settlement_hours"], 6)
        self.assertIn("choices", admin_view)


if __name__ == "__main__":
    unittest.main()
