"""Tests for hosting earnings panels and admin summaries (phase-two item 4)."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, platform_db
from app.hosting import (
    admin_earnings,
    ensure_schema,
    list_detailed_entries,
    owner_daily,
    owner_earnings,
    owner_summary,
    record_earn,
    refund_earn,
)


class LedgerEarningsTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        ensure_schema(self.conn)
        self.conn.execute(
            "CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT, balance_od REAL NOT NULL DEFAULT 0)"
        )
        self.conn.execute("INSERT INTO users VALUES(10, 'owner-a', 1.0)")
        self.conn.execute("INSERT INTO users VALUES(20, 'owner-b', 4.0)")
        self.actor = {"id": 1, "username": "admin"}

    def _earn(
        self,
        log_id,
        *,
        owner=20,
        income=9.5,
        charge=10.0,
        fee=0.5,
        state="available",
        now="2026-03-15 09:00:00",
        available_at="2026-03-16 09:00:00",
    ):
        return record_earn(
            self.conn,
            aid=5,
            owner=owner,
            usage_log_id=log_id,
            charge_od=charge,
            fee_rate=5,
            fee_od=fee,
            income_od=income,
            state=state,
            available_at=available_at,
            now=now,
        )

    def _summary(self, owner):
        return owner_summary(self.conn, owner)

    def test_owner_daily_aggregates_net_earn_refund_and_window(self):
        # Today: one available earn and one pending earn.
        self._earn(101, owner=20, income=9.5, fee=0.5, now="2026-03-15 09:00:00")
        self._earn(
            102,
            owner=20,
            income=1.9,
            charge=2.0,
            fee=0.1,
            state="pending",
            now="2026-03-15 10:00:00",
        )
        # Yesterday: an available earn fully reversed by a refund row.
        refunded = self._earn(
            103,
            owner=20,
            income=4.75,
            charge=5.0,
            fee=0.25,
            now="2026-03-14 08:00:00",
        )
        refund_earn(
            self.conn, refunded, actor=self.actor, reason="退款",
            now="2026-03-14 09:00:00",
        )
        # A pending earn and its refund are both voided and must be ignored.
        pending = self._earn(
            104,
            owner=20,
            income=7.0,
            charge=7.5,
            fee=0.5,
            state="pending",
            now="2026-03-13 08:00:00",
        )
        refund_earn(
            self.conn, pending, actor=self.actor, reason="待结算退款",
            now="2026-03-13 09:00:00",
        )
        # Older than 30 days and another owner are excluded.
        self._earn(105, owner=20, income=99.0, now="2026-01-01 08:00:00")
        self._earn(106, owner=10, income=88.0, now="2026-03-15 08:00:00")

        daily = owner_daily(self.conn, 20, days=30, now="2026-03-15 12:00:00")
        self.assertEqual([item["date"] for item in daily], ["2026-03-15", "2026-03-14"])
        today = daily[0]
        self.assertAlmostEqual(today["earn_od"], 11.4, places=8)
        self.assertAlmostEqual(today["refund_od"], 0.0, places=8)
        self.assertAlmostEqual(today["income_od"], 11.4, places=8)
        self.assertAlmostEqual(today["fee_od"], 0.6, places=8)
        self.assertEqual(today["entries"], 2)
        self.assertEqual(today["earn_entries"], 2)
        self.assertEqual(today["refund_entries"], 0)
        yesterday = daily[1]
        self.assertAlmostEqual(yesterday["earn_od"], 4.75, places=8)
        self.assertAlmostEqual(yesterday["refund_od"], -4.75, places=8)
        self.assertAlmostEqual(yesterday["income_od"], 0.0, places=8)
        self.assertAlmostEqual(yesterday["fee_od"], 0.0, places=8)
        self.assertEqual(yesterday["entries"], 2)
        self.assertEqual(yesterday["refund_entries"], 1)

        payload = owner_earnings(self.conn, 20, days=30, now="2026-03-15 12:00:00")
        self.assertAlmostEqual(payload["summary"]["pending_od"], 1.9, places=8)
        # Summary totals are lifetime figures; only the daily breakdown is windowed.
        self.assertAlmostEqual(payload["summary"]["available_od"], 108.5, places=8)
        self.assertAlmostEqual(payload["summary"]["total_income_od"], 110.4, places=8)
        self.assertAlmostEqual(payload["summary"]["total_fee_od"], 1.1, places=8)
        self.assertEqual(payload["summary"]["entries"], 7)
        self.assertEqual(len(payload["daily"]), 2)
        self.assertEqual(len(payload["entries"]), 7)
        self.assertEqual(payload["recent"], payload["entries"])

    def test_detailed_entries_join_usage_and_tolerate_missing_table(self):
        self.conn.execute(
            """CREATE TABLE gateway_usage_logs(
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   model TEXT,
                   created_at TEXT,
                   status_code INTEGER
               )"""
        )
        self.conn.execute(
            "INSERT INTO gateway_usage_logs(id, model, created_at, status_code) "
            "VALUES(901, 'gpt-earn', '2026-03-15 08:55:00', 200)"
        )
        ledger_id = record_earn(
            self.conn,
            aid=7,
            owner=20,
            usage_log_id=901,
            charge_od=10.0,
            fee_rate=5,
            fee_od=0.5,
            income_od=9.5,
            state="available",
            now="2026-03-15 09:00:00",
        )
        items = list_detailed_entries(self.conn, owner=20, limit=10)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["id"], ledger_id)
        self.assertEqual(item["aid"], 7)
        self.assertEqual(item["kind"], "earn")
        self.assertEqual(item["state"], "available")
        self.assertEqual(item["usage_log_id"], 901)
        self.assertAlmostEqual(item["charge"], 10.0, places=8)
        self.assertAlmostEqual(item["fee"], 0.5, places=8)
        self.assertAlmostEqual(item["income"], 9.5, places=8)
        self.assertEqual(item["model"], "gpt-earn")
        self.assertEqual(item["usage_created_at"], "2026-03-15 08:55:00")
        self.assertEqual(item["usage"]["model"], "gpt-earn")

        # Without a usage table the ledger rows still return with null usage info.
        self.conn.execute("DROP TABLE gateway_usage_logs")
        fallback = list_detailed_entries(self.conn, owner=20, limit=10)
        self.assertEqual(len(fallback), 1)
        self.assertIsNone(fallback[0]["model"])
        self.assertIsNone(fallback[0]["usage_created_at"])
        self.assertEqual(fallback[0]["usage_log_id"], 901)

    def test_missing_ledger_table_returns_zero_structure(self):
        old = sqlite3.connect(":memory:")
        old.row_factory = sqlite3.Row
        self.addCleanup(old.close)
        self.assertEqual(owner_summary(old, 20)["entries"], 0)
        payload = owner_earnings(old, 20, now="2026-03-15 12:00:00")
        self.assertEqual(
            payload["summary"],
            {
                "pending_od": 0.0,
                "available_od": 0.0,
                "total_income_od": 0.0,
                "total_fee_od": 0.0,
                "entries": 0,
            },
        )
        self.assertEqual(payload["daily"], [])
        self.assertEqual(payload["entries"], [])
        admin_payload = admin_earnings(old)
        self.assertEqual(admin_payload["summary"]["total_fee_od"], 0.0)
        self.assertEqual(admin_payload["refunds"], [])
        self.assertEqual(admin_payload["top_owners"], [])

    def test_admin_platform_summary_nets_voided_and_refunds(self):
        first = self._earn(201, owner=20, income=9.5, fee=0.5)
        self._earn(
            202, owner=20, income=1.9, charge=2.0, fee=0.1, state="pending"
        )
        self._earn(203, owner=10, income=3.8, charge=4.0, fee=0.2)
        refund_earn(
            self.conn, first, actor=self.actor, reason="已入账退款",
            now="2026-03-15 10:00:00",
        )
        # Voided pending pair contributes nothing to financial totals.
        pending_id = self._earn(
            204,
            owner=10,
            income=7.0,
            charge=7.5,
            fee=0.5,
            state="pending",
        )
        refund_earn(
            self.conn, pending_id, actor=self.actor, reason="待结算退款",
            now="2026-03-15 11:00:00",
        )

        payload = admin_earnings(self.conn)
        summary = payload["summary"]
        self.assertAlmostEqual(summary["pending_od"], 1.9, places=8)
        self.assertAlmostEqual(summary["available_od"], 3.8, places=8)
        self.assertAlmostEqual(summary["total_income_od"], 5.7, places=8)
        self.assertAlmostEqual(summary["total_fee_od"], 0.3, places=8)
        self.assertEqual(summary["total_fee_od"], payload["platform_fee_od"])
        self.assertEqual(summary["entries"], 6)
        self.assertEqual(payload["pending_od"], summary["pending_od"])
        self.assertEqual(payload["available_od"], summary["available_od"])
        self.assertEqual(len(payload["refunds"]), 2)
        self.assertEqual(payload["refund_records"], payload["refunds"])
        latest = payload["refunds"][0]
        self.assertEqual(latest["state"], "voided")
        self.assertEqual(latest["reason"], "待结算退款")
        available_refund = payload["refunds"][1]
        self.assertAlmostEqual(available_refund["income_od"], -9.5, places=8)
        self.assertAlmostEqual(available_refund["fee_od"], -0.5, places=8)
        self.assertEqual(available_refund["username"], "owner-b")
        self.assertEqual(
            [row["owner"] for row in payload["top_owners"]], [10, 20]
        )


class EarningsApiTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        patcher = patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.admin = {
            "id": 1,
            "username": "admin",
            "role": "superadmin",
            "permissions": [],
        }
        self.owner = {
            "id": 2,
            "username": "owner-a",
            "role": "viewer",
            "permissions": ["accounts:read"],
        }
        self.other = {
            "id": 3,
            "username": "owner-b",
            "role": "viewer",
            "permissions": ["accounts:read"],
        }
        with db.db() as c:
            for user in (self.admin, self.owner, self.other):
                c.execute(
                    "INSERT INTO users(id,username,role,password_hash,created_at,updated_at,balance_od) "
                    "VALUES(?,?,?,'','','',?)",
                    (
                        user["id"],
                        user["username"],
                        user["role"],
                        0.0 if user is self.admin else 4.0,
                    ),
                )
        self.user = self.owner
        patcher = patch.dict(
            main.app.dependency_overrides,
            {auth.get_current_user: lambda: self.user},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def _earn(
        self,
        log_id,
        *,
        owner=2,
        aid=5,
        income=9.5,
        charge=10.0,
        fee=0.5,
        state="available",
        now=None,
        available_at="2026-12-30 00:00:00",
    ):
        now = now or db.now_str()
        with db.db() as c:
            return record_earn(
                c,
                aid=aid,
                owner=owner,
                usage_log_id=log_id,
                charge_od=charge,
                fee_rate=5,
                fee_od=fee,
                income_od=income,
                state=state,
                available_at=available_at,
                now=now,
            )

    def test_owner_sees_only_own_earnings_ignoring_owner_params(self):
        self._earn(501, owner=2, aid=5, income=9.5, fee=0.5)
        self._earn(601, owner=3, aid=6, income=19.0, charge=20.0, fee=1.0)
        self.user = self.owner
        res = self.client.get(
            "/api/hosting/earnings?owner=3&uid=3&user_id=3&id=3"
        )
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertAlmostEqual(data["summary"]["available_od"], 9.5, places=8)
        self.assertAlmostEqual(data["summary"]["total_income_od"], 9.5, places=8)
        self.assertAlmostEqual(data["summary"]["total_fee_od"], 0.5, places=8)
        self.assertEqual(data["summary"]["entries"], 1)
        self.assertEqual(len(data["entries"]), 1)
        self.assertEqual(data["entries"][0]["usage_log_id"], 501)
        self.assertEqual(data["entries"][0]["aid"], 5)
        self.assertTrue(
            all(item["usage_log_id"] != 601 for item in data["entries"])
        )
        self.assertEqual(data["recent"], data["entries"])

    def test_earnings_daily_and_usage_details(self):
        now = db.now_str()
        today = now[:10]
        self._earn(701, owner=2, income=9.5, fee=0.5, now=now)
        self._earn(
            702,
            owner=2,
            income=1.9,
            charge=2.0,
            fee=0.1,
            state="pending",
            now=now,
        )
        old_day = (db.now_cn() - timedelta(days=45)).strftime("%Y-%m-%d 10:00:00")
        self._earn(703, owner=2, income=88.0, now=old_day)

        with db.db() as c:
            cursor = c.execute(
                "INSERT INTO gateway_usage_logs(model, created_at, status_code) "
                "VALUES(?,?,?)",
                ("gpt-earnings", now, 200),
            )
            log_id = cursor.lastrowid
            record_earn(
                c,
                aid=5,
                owner=2,
                usage_log_id=log_id,
                charge_od=2.0,
                fee_rate=5,
                fee_od=0.1,
                income_od=1.9,
                state="available",
                available_at=now,
                now=now,
            )

        self.user = self.owner
        data = self.client.get("/api/hosting/earnings").json()
        self.assertEqual(len(data["daily"]), 1)
        day = data["daily"][0]
        self.assertEqual(day["date"], today)
        self.assertAlmostEqual(day["income_od"], 9.5 + 1.9 + 1.9, places=8)
        self.assertAlmostEqual(day["fee_od"], 0.5 + 0.1 + 0.1, places=8)
        self.assertEqual(day["entries"], 3)
        self.assertEqual(day["earn_entries"], 3)
        self.assertEqual(day["refund_entries"], 0)
        entry = next(
            item for item in data["entries"] if item["usage_log_id"] == log_id
        )
        self.assertEqual(entry["model"], "gpt-earnings")
        self.assertEqual(entry["usage_created_at"], now)
        for key in (
            "id",
            "aid",
            "kind",
            "state",
            "charge",
            "fee",
            "income",
            "available_at",
            "created_at",
            "usage_log_id",
        ):
            self.assertIn(key, entry)

    def test_admin_summary_offsets_refunds_and_requires_superadmin(self):
        first = self._earn(801, owner=2, income=9.5, fee=0.5)
        self._earn(
            802,
            owner=2,
            income=1.9,
            charge=2.0,
            fee=0.1,
            state="pending",
            available_at="2099-01-01 00:00:00",
        )
        self._earn(803, owner=3, income=3.8, charge=4.0, fee=0.2)
        with db.db() as c:
            refund_earn(
                c, first, actor=self.admin, reason="口径验证",
                now=db.now_str(),
            )

        self.user = self.other
        forbidden = self.client.get("/api/hosting/earnings/admin")
        self.assertEqual(forbidden.status_code, 403, forbidden.text)

        self.user = self.admin
        res = self.client.get("/api/hosting/earnings/admin")
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        summary = data["summary"]
        self.assertAlmostEqual(summary["pending_od"], 1.9, places=8)
        self.assertAlmostEqual(summary["available_od"], 3.8, places=8)
        self.assertAlmostEqual(summary["total_income_od"], 5.7, places=8)
        self.assertAlmostEqual(summary["total_fee_od"], 0.3, places=8)
        self.assertEqual(summary["entries"], 4)
        self.assertEqual(len(data["refunds"]), 1)
        self.assertEqual(data["refunds"][0]["reason"], "口径验证")
        self.assertAlmostEqual(data["refunds"][0]["income_od"], -9.5, places=8)
        self.assertTrue(data["top_owners"])

    def test_empty_and_legacy_missing_table_responses(self):
        self.user = self.owner
        empty = self.client.get("/api/hosting/earnings")
        self.assertEqual(empty.status_code, 200, empty.text)
        payload = empty.json()
        self.assertEqual(payload["summary"]["pending_od"], 0.0)
        self.assertEqual(payload["summary"]["available_od"], 0.0)
        self.assertEqual(payload["summary"]["total_income_od"], 0.0)
        self.assertEqual(payload["summary"]["total_fee_od"], 0.0)
        self.assertEqual(payload["summary"]["entries"], 0)
        self.assertEqual(payload["daily"], [])
        self.assertEqual(payload["entries"], [])

        self.user = self.admin
        empty_admin = self.client.get("/api/hosting/earnings/admin")
        self.assertEqual(empty_admin.status_code, 200, empty_admin.text)
        admin_payload = empty_admin.json()
        self.assertEqual(admin_payload["summary"]["entries"], 0)
        self.assertEqual(admin_payload["refunds"], [])
        self.assertEqual(admin_payload["top_owners"], [])

        # Simulate an old database that has not created the ledger table.
        with db.db() as c:
            c.execute("DROP TABLE hosting_ledger")
        self.user = self.owner
        legacy = self.client.get("/api/hosting/earnings")
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(legacy.json()["summary"]["entries"], 0)
        self.assertEqual(legacy.json()["entries"], [])
        self.user = self.admin
        legacy_admin = self.client.get("/api/hosting/earnings/admin")
        self.assertEqual(legacy_admin.status_code, 200, legacy_admin.text)
        self.assertEqual(legacy_admin.json()["summary"]["total_fee_od"], 0.0)
        self.assertEqual(legacy_admin.json()["refunds"], [])


if __name__ == "__main__":
    unittest.main()
