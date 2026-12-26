"""Tests for the hosting income ledger and restored usage accounting (T5)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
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

    @staticmethod
    def _request(conn, rid="req-fin-1", *, log_id=None):
        conn.execute(
            """INSERT INTO hosting_requests(
                   rid, aid, uid, owner, shared, fee, identity, expires,
                   log_id, created_at, charge, commission, income, detail
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (rid, 5, 3, 2, 1, 10.0, "{}", 0, log_id, None, None, None, None, None),
        )

    # 4. sharing.finish writes an available earn row with archive detail.
    def test_finish_writes_ledger(self):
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
        self.assertEqual(row["state"], "available")
        self.assertEqual(row["available_at"], when)
        self.assertEqual(row["created_at"], when)
        detail = json.loads(row["detail_json"])
        self.assertEqual(detail["rid"], "req-fin-1")
        self.assertEqual(detail["username"], "alice")
        self.assertEqual(detail["group_name"], "vip")
        request = self.conn.execute(
            "SELECT log_id, charge, commission, income FROM hosting_requests"
        ).fetchone()
        self.assertEqual(tuple(request), (901, 10.0, 1.0, 9.0))

    # 5. Repeated finish for the same log_id keeps a single ledger row.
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
                "INSERT OR REPLACE INTO hosting_policy(id,value) VALUES(1,?)",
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
            self.assertEqual(snapshot["meter"]["mode"], "shared")

            ledger = c.execute(
                "SELECT * FROM hosting_ledger WHERE usage_log_id=?",
                (log_id,),
            ).fetchone()
            self.assertIsNotNone(ledger)
            self.assertEqual(ledger["kind"], "earn")
            self.assertEqual(ledger["state"], "available")
            self.assertEqual(ledger["aid"], 190)
            self.assertEqual(ledger["owner"], 2)
            self.assertAlmostEqual(ledger["charge_od"], 4.0, places=8)
            self.assertAlmostEqual(ledger["fee_rate"], 10.0, places=8)
            self.assertAlmostEqual(ledger["fee_od"], 0.4, places=8)
            self.assertAlmostEqual(ledger["income_od"], 3.6, places=8)
            balance = c.execute(
                "SELECT balance_od FROM users WHERE id=2"
            ).fetchone()[0]
            self.assertAlmostEqual(balance, 3.6, places=8)


if __name__ == "__main__":
    unittest.main()
