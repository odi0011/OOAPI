import json
import sqlite3
import time
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.hosting import (
    HOLD_TTL_SECONDS,
    HostingBudgetError,
    budget_summary,
    daily_usage,
    effective_daily_budget,
    ensure_schema,
    expire_holds,
    release,
    remaining_budget,
    reserve,
    settle,
)
from app.hosting import budget as hosting_budget

TZ = ZoneInfo("Asia/Shanghai")


def epoch(year, month, day, hour=0, minute=0, second=0):
    return int(datetime(year, month, day, hour, minute, second, tzinfo=TZ).timestamp())


NOW = epoch(2026, 1, 1, 10, 0, 0)
DAY1 = "2026-01-01"
DAY2 = "2026-01-02"


class HostingBudgetTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        ensure_schema(self.conn)

    def _add_account(
        self,
        aid,
        *,
        owner=1001,
        state="active",
        kind="od",
        value=100,
        concurrency=3,
        self_use=0,
        images=0,
    ):
        self.conn.execute(
            """INSERT INTO hosting_accounts(
                   aid, owner, state, daily_budget_kind, daily_budget_value,
                   concurrency_limit, allow_self_use, image_daily_limit
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (aid, owner, state, kind, value, concurrency, self_use, images),
        )
        return aid

    def _set_account_app(self, aid, app="workbuddy"):
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS accounts (id INTEGER PRIMARY KEY, app TEXT)"
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO accounts(id, app) VALUES (?, ?)", (aid, app)
        )

    def _set_policy(self, payload):
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS hosting_policy(
                   id INTEGER PRIMARY KEY, value TEXT NOT NULL
               )"""
        )
        value = payload if isinstance(payload, str) else json.dumps(payload)
        self.conn.execute(
            "INSERT OR REPLACE INTO hosting_policy(id, value) VALUES (1, ?)",
            (value,),
        )

    def _add_snapshot(self, aid, captured_at, amount, kind="balance"):
        self.conn.execute(
            """INSERT INTO hosting_quota_snapshots(
                   aid, captured_at, kind, amount, unit, raw_json
               ) VALUES (?, ?, ?, ?, 'OD', '{}')""",
            (aid, captured_at, kind, amount),
        )

    def _hold_count(self, aid=None):
        if aid is None:
            return self.conn.execute(
                "SELECT count(*) FROM hosting_budget_holds"
            ).fetchone()[0]
        return self.conn.execute(
            "SELECT count(*) FROM hosting_budget_holds WHERE aid = ?", (aid,)
        ).fetchone()[0]

    def _usage_row(self, aid, day):
        return self.conn.execute(
            """SELECT used_od, calls, tokens, images
                 FROM hosting_daily_usage WHERE aid = ? AND day = ?""",
            (aid, day),
        ).fetchone()

    def test_constants_and_error_type(self):
        self.assertEqual(HOLD_TTL_SECONDS, 1200)
        self.assertTrue(issubclass(HostingBudgetError, ValueError))

    def test_od_budget_reserve_and_reject_without_hold(self):
        aid = self._add_account(1, value=100)

        hold = reserve(self.conn, "req-1", aid, Decimal("60"), now=NOW)
        self.assertEqual(hold["request_id"], "req-1")
        self.assertEqual(hold["aid"], aid)
        self.assertAlmostEqual(hold["amount_od"], 60.0, places=8)
        self.assertEqual(hold["expires_at"], NOW + HOLD_TTL_SECONDS)
        self.assertEqual(remaining_budget(self.conn, aid, now=NOW), Decimal("40.00000000"))

        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "req-over", aid, Decimal("40.00000001"), now=NOW)
        self.assertEqual(self._hold_count(aid), 1)
        self.assertIsNone(
            self.conn.execute(
                "SELECT 1 FROM hosting_budget_holds WHERE request_id = 'req-over'"
            ).fetchone()
        )

        # Exact boundary is allowed.
        reserve(self.conn, "req-exact", aid, Decimal("40"), now=NOW)
        self.assertEqual(remaining_budget(self.conn, aid, now=NOW), Decimal("0"))

        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "req-2", aid, Decimal("0.01"), now=NOW)
        self.assertEqual(self._hold_count(aid), 2)

    def test_concurrency_default_release_and_clamping(self):
        aid = self._add_account(1, value=1000)
        for index in range(3):
            reserve(self.conn, f"req-{index}", aid, 1, now=NOW)
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "req-3", aid, 1, now=NOW)
        self.assertEqual(self._hold_count(aid), 3)

        self.assertTrue(release(self.conn, "req-1"))
        reserve(self.conn, "req-3", aid, 1, now=NOW)
        self.assertEqual(self._hold_count(aid), 3)

        clamped_high = self._add_account(2, value=1000, concurrency=99)
        for index in range(10):
            reserve(self.conn, f"high-{index}", clamped_high, 1, now=NOW)
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "high-10", clamped_high, 1, now=NOW)

        clamped_low = self._add_account(3, value=1000, concurrency=0)
        reserve(self.conn, "low-0", clamped_low, 1, now=NOW)
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "low-1", clamped_low, 1, now=NOW)

        bad_value = self._add_account(4, value=1000)
        self.conn.execute(
            "UPDATE hosting_accounts SET concurrency_limit = 'bad' WHERE aid = ?",
            (bad_value,),
        )
        for index in range(3):
            reserve(self.conn, f"bad-{index}", bad_value, 1, now=NOW)
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "bad-3", bad_value, 1, now=NOW)

    def test_policy_max_concurrency_caps_reserve_below_account_limit(self):
        aid = self._add_account(1, value=1000, concurrency=5)
        self._set_account_app(aid, "workbuddy")
        self._set_policy({"apps_policy": {"workbuddy": {"max_concurrency": 2}}})

        reserve(self.conn, "policy-1", aid, 1, now=NOW)
        reserve(self.conn, "policy-2", aid, 1, now=NOW)
        with self.assertRaises(HostingBudgetError) as ctx:
            reserve(self.conn, "policy-3", aid, 1, now=NOW)
        self.assertIn("并发已达上限", str(ctx.exception))
        self.assertEqual(self._hold_count(aid), 2)

    def test_policy_max_concurrency_does_not_exceed_account_limit(self):
        aid = self._add_account(1, value=1000, concurrency=1)
        self._set_account_app(aid, "workbuddy")
        self._set_policy({"apps_policy": {"workbuddy": {"max_concurrency": 4}}})

        reserve(self.conn, "account-1", aid, 1, now=NOW)
        with self.assertRaises(HostingBudgetError) as ctx:
            reserve(self.conn, "account-2", aid, 1, now=NOW)
        self.assertIn("并发已达上限", str(ctx.exception))
        self.assertEqual(self._hold_count(aid), 1)

    def test_missing_policy_or_accounts_table_falls_back_to_account_limit(self):
        aid = self._add_account(1, value=1000, concurrency=2)
        self._set_account_app(aid, "workbuddy")
        self.assertIsNone(
            self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hosting_policy'"
            ).fetchone()
        )
        reserve(self.conn, "no-policy-1", aid, 1, now=NOW)
        reserve(self.conn, "no-policy-2", aid, 1, now=NOW)
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "no-policy-3", aid, 1, now=NOW)
        self.assertEqual(self._hold_count(aid), 2)

        # Restrictive policy exists, but a legacy database has no accounts table.
        self.conn.execute("DROP TABLE accounts")
        self._set_policy({"apps_policy": {"workbuddy": {"max_concurrency": 1}}})
        legacy = self._add_account(2, value=1000, concurrency=2)
        reserve(self.conn, "legacy-1", legacy, 1, now=NOW)
        reserve(self.conn, "legacy-2", legacy, 1, now=NOW)
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "legacy-3", legacy, 1, now=NOW)
        self.assertEqual(self._hold_count(legacy), 2)

        # An account row without an app cannot match an app policy either.
        self._set_account_app(3, None)
        no_app = self._add_account(3, value=1000, concurrency=2)
        reserve(self.conn, "no-app-1", no_app, 1, now=NOW)
        reserve(self.conn, "no-app-2", no_app, 1, now=NOW)
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "no-app-3", no_app, 1, now=NOW)
        self.assertEqual(self._hold_count(no_app), 2)

    def test_invalid_policy_max_concurrency_is_ignored(self):
        invalid_values = (0, 11, 2.5, "1", True, None)
        for index, invalid in enumerate(invalid_values, 10):
            with self.subTest(max_concurrency=invalid):
                aid = self._add_account(index, value=1000, concurrency=2)
                self._set_account_app(aid, "workbuddy")
                self._set_policy(
                    {"apps_policy": {"workbuddy": {"max_concurrency": invalid}}}
                )
                reserve(self.conn, f"invalid-{index}-1", aid, 1, now=NOW)
                reserve(self.conn, f"invalid-{index}-2", aid, 1, now=NOW)
                with self.assertRaises(HostingBudgetError):
                    reserve(self.conn, f"invalid-{index}-3", aid, 1, now=NOW)
                self.assertEqual(self._hold_count(aid), 2)

    def test_hold_expiry_releases_budget_and_concurrency(self):
        aid = self._add_account(1, value=5, concurrency=1)
        reserve(self.conn, "req-1", aid, 5, now=NOW, ttl=60)
        self.assertEqual(self._hold_count(aid), 1)
        self.assertEqual(expire_holds(self.conn, now=NOW + 59), 0)
        self.assertEqual(expire_holds(self.conn, now=NOW + 60), 1)
        self.assertEqual(self._hold_count(aid), 0)
        self.assertFalse(release(self.conn, "req-1"))

        # After global expiry, budget and concurrency are both free again.
        reserve(self.conn, "req-2", aid, 5, now=NOW + 60, ttl=60)
        self.assertEqual(self._hold_count(aid), 1)

        # reserve() automatically cleans expired holds for that account.
        hold = reserve(self.conn, "req-3", aid, 5, now=NOW + 121)
        self.assertEqual(hold["aid"], aid)
        self.assertEqual(self._hold_count(aid), 1)
        self.assertEqual(expire_holds(self.conn, now=NOW + 121), 0)

        aid2 = self._add_account(2, value=10)
        for index in range(3):
            reserve(self.conn, f"auto-{index}", aid2, 1, now=NOW, ttl=10)
        self.assertEqual(self._hold_count(aid2), 3)
        reserve(self.conn, "auto-new", aid2, 10, now=NOW + 11)
        self.assertEqual(self._hold_count(aid2), 1)
        self.assertEqual(remaining_budget(self.conn, aid2, now=NOW + 11), Decimal("0"))

    def test_settle_records_usage_and_over_budget_auto_pauses(self):
        aid = self._add_account(1, value=10)
        reserve(self.conn, "req-1", aid, 3, now=NOW)
        result = settle(
            self.conn,
            "req-1",
            4,
            tokens=100,
            images=1,
            now=NOW,
        )
        self.assertEqual(result["aid"], aid)
        self.assertEqual(result["day"], DAY1)
        self.assertAlmostEqual(result["used_od"], 4.0, places=8)
        self.assertFalse(result["over_budget"])
        self.assertFalse(result["auto_paused"])
        self.assertEqual(self._hold_count(), 0)
        self.assertEqual(self._usage_row(aid, DAY1), (4.0, 1, 100, 1))
        self.assertEqual(
            self.conn.execute(
                "SELECT state FROM hosting_accounts WHERE aid = ?", (aid,)
            ).fetchone()[0],
            "active",
        )

        reserve(self.conn, "req-2", aid, 5, now=NOW)
        result = settle(self.conn, "req-2", 8, now=NOW)
        self.assertAlmostEqual(result["used_od"], 12.0, places=8)
        self.assertTrue(result["over_budget"])
        self.assertTrue(result["auto_paused"])
        self.assertEqual(self._hold_count(), 0)
        self.assertEqual(self._usage_row(aid, DAY1), (12.0, 2, 100, 1))
        state, updated_at = self.conn.execute(
            "SELECT state, updated_at FROM hosting_accounts WHERE aid = ?", (aid,)
        ).fetchone()
        self.assertEqual(state, "paused")
        self.assertEqual(updated_at, "2026-01-01 10:00:00")
        audits = self.conn.execute(
            """SELECT from_state, to_state, actor, reason, created_at
                 FROM hosting_transitions WHERE aid = ? ORDER BY id""",
            (aid,),
        ).fetchall()
        self.assertEqual(
            audits,
            [("active", "paused", "system", "daily_budget_exceeded", "2026-01-01 10:00:00")],
        )

        # A degraded account also auto-pauses through the protection path.
        degraded = self._add_account(2, state="degraded", value=1)
        reserve(self.conn, "req-d", degraded, 1, now=NOW)
        result = settle(self.conn, "req-d", 2, now=NOW)
        self.assertTrue(result["over_budget"])
        self.assertTrue(result["auto_paused"])
        self.assertEqual(
            self.conn.execute(
                "SELECT state FROM hosting_accounts WHERE aid = ?", (degraded,)
            ).fetchone()[0],
            "paused",
        )
        self.assertEqual(
            self.conn.execute(
                """SELECT from_state, to_state, actor, reason
                     FROM hosting_transitions WHERE aid = ?""",
                (degraded,),
            ).fetchone(),
            ("degraded", "paused", "system", "daily_budget_exceeded"),
        )

    def test_settle_without_hold_needs_aid_and_records_usage(self):
        aid = self._add_account(1, value=100)
        reserve(self.conn, "req-expired", aid, 2, now=NOW, ttl=30)
        self.assertEqual(expire_holds(self.conn, now=NOW + 31), 1)

        result = settle(
            self.conn,
            "req-expired",
            3,
            aid=aid,
            tokens=5,
            images=1,
            now=NOW + 31,
        )
        self.assertEqual(result["day"], DAY1)
        self.assertAlmostEqual(result["used_od"], 3.0, places=8)
        self.assertFalse(result["over_budget"])
        self.assertEqual(self._usage_row(aid, DAY1), (3.0, 1, 5, 1))

        with self.assertRaises(HostingBudgetError):
            settle(self.conn, "never-existed", 2, now=NOW)
        self.assertEqual(self._usage_row(aid, DAY1), (3.0, 1, 5, 1))

        with self.assertRaises(HostingBudgetError):
            settle(self.conn, "never-existed", -1, aid=aid, now=NOW)

    def test_release_is_idempotent_and_records_no_usage(self):
        aid = self._add_account(1, value=100)
        reserve(self.conn, "req-1", aid, 10, now=NOW)
        self.assertTrue(release(self.conn, "req-1"))
        self.assertFalse(release(self.conn, "req-1"))
        self.assertEqual(self._hold_count(aid), 0)
        self.assertEqual(daily_usage(self.conn, aid, DAY1)["used_od"], 0.0)
        self.assertEqual(daily_usage(self.conn, aid, DAY1)["calls"], 0)
        self.assertEqual(remaining_budget(self.conn, aid, now=NOW), Decimal("100.00000000"))

    def test_cross_day_reset_uses_shanghai_date(self):
        aid = self._add_account(1, value=10)
        before_midnight = epoch(2026, 1, 1, 0, 5, 0)
        after_midnight = epoch(2026, 1, 2, 0, 5, 0)

        reserve(self.conn, "day1", aid, 6, now=before_midnight)
        settled = settle(self.conn, "day1", 6, now=before_midnight)
        self.assertEqual(settled["day"], DAY1)
        self.assertEqual(remaining_budget(self.conn, aid, now=before_midnight), Decimal("4.00000000"))

        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "day1-over", aid, 5, now=before_midnight)

        self.assertEqual(remaining_budget(self.conn, aid, now=after_midnight), Decimal("10.00000000"))
        reserve(self.conn, "day2", aid, 8, now=after_midnight)
        usage_day1 = daily_usage(self.conn, aid, DAY1)
        usage_day2 = daily_usage(self.conn, aid, DAY2)
        self.assertAlmostEqual(usage_day1["used_od"], 6.0, places=8)
        self.assertAlmostEqual(usage_day2["used_od"], 0.0, places=8)
        self.assertAlmostEqual(usage_day2["reserved_od"], 8.0, places=8)
        self.assertEqual(usage_day2["in_flight"], 1)

    def test_percent_budget_follows_latest_snapshot(self):
        aid = self._add_account(1, kind="percent", value=50)
        self.assertEqual(effective_daily_budget(self.conn, aid), Decimal("0.00000000"))
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "no-snap", aid, 1, now=NOW)
        self.assertEqual(self._hold_count(aid), 0)

        self._add_snapshot(aid, "2026-01-01 00:00:00", 100)
        self.assertEqual(effective_daily_budget(self.conn, aid), Decimal("50.00000000"))
        reserve(self.conn, "req-1", aid, 20, now=NOW)
        self.assertEqual(remaining_budget(self.conn, aid, now=NOW), Decimal("30.00000000"))

        self._add_snapshot(aid, "2026-01-01 01:00:00", 300)
        self.assertEqual(effective_daily_budget(self.conn, aid), Decimal("150.00000000"))
        self.assertEqual(remaining_budget(self.conn, aid, now=NOW), Decimal("130.00000000"))
        reserve(self.conn, "req-2", aid, 100, now=NOW)
        self.assertEqual(remaining_budget(self.conn, aid, now=NOW), Decimal("30.00000000"))
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "req-3", aid, Decimal("30.01"), now=NOW)

        self._add_snapshot(aid, "2026-01-01 02:00:00", None)
        self.assertEqual(effective_daily_budget(self.conn, aid), Decimal("0.00000000"))

        with self.assertRaises(HostingBudgetError):
            effective_daily_budget(self.conn, 999)

    def test_tokens_budget_reserve_and_over_budget_pause(self):
        aid = self._add_account(1, kind="tokens", value=1000)
        self.assertIsNone(effective_daily_budget(self.conn, aid))
        self.assertIsNone(remaining_budget(self.conn, aid, now=NOW))

        reserve(self.conn, "req-1", aid, 1, est_tokens=600, now=NOW)
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "req-2", aid, 1, est_tokens=500, now=NOW)
        self.assertEqual(self._hold_count(aid), 1)

        result = settle(self.conn, "req-1", 2, tokens=1200, now=NOW)
        self.assertEqual(result["tokens"], 1200)
        self.assertTrue(result["over_budget"])
        self.assertTrue(result["auto_paused"])
        self.assertEqual(
            self.conn.execute(
                "SELECT state FROM hosting_accounts WHERE aid = ?", (aid,)
            ).fetchone()[0],
            "paused",
        )
        self.assertEqual(
            self.conn.execute(
                """SELECT actor, reason FROM hosting_transitions
                    WHERE aid = ? ORDER BY id DESC LIMIT 1""",
                (aid,),
            ).fetchone(),
            ("system", "daily_budget_exceeded"),
        )

    def test_image_daily_limit(self):
        aid = self._add_account(1, value=100, images=2)
        reserve(self.conn, "req-1", aid, 1, est_images=1, now=NOW)
        reserve(self.conn, "req-2", aid, 1, est_images=1, now=NOW)
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "req-3", aid, 1, est_images=1, now=NOW)
        self.assertEqual(self._hold_count(aid), 2)

        settle(self.conn, "req-1", 1, images=2, now=NOW)
        release(self.conn, "req-2")
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "req-4", aid, 1, est_images=1, now=NOW)
        reserve(self.conn, "req-5", aid, 1, est_images=0, now=NOW)

        unlimited = self._add_account(2, value=100, images=0)
        reserve(self.conn, "no-limit", unlimited, 1, est_images=9999, now=NOW)

    def test_self_use_switch(self):
        aid = self._add_account(1, owner=1001, self_use=0)
        with self.assertRaises(HostingBudgetError):
            reserve(
                self.conn, "self-off", aid, 1, requester_id=1001, now=NOW
            )
        self.assertEqual(self._hold_count(aid), 0)
        reserve(self.conn, "other", aid, 1, requester_id=1002, now=NOW)
        reserve(self.conn, "anonymous", aid, 1, now=NOW)

        self.conn.execute(
            "UPDATE hosting_accounts SET allow_self_use = 1 WHERE aid = ?", (aid,)
        )
        reserve(self.conn, "self-on", aid, 1, requester_id=1001, now=NOW)
        self.assertEqual(self._hold_count(aid), 3)

    def test_non_active_states_reject_reserve(self):
        for index, state in enumerate(
            ("paused", "draft", "suspended", "pending", "rejected", "withdrawn"), 1
        ):
            aid = self._add_account(index, state=state)
            with self.assertRaises(HostingBudgetError):
                reserve(self.conn, f"req-{state}", aid, 1, now=NOW)
            self.assertEqual(self._hold_count(aid), 0)

        degraded = self._add_account(20, state="degraded")
        reserve(self.conn, "req-degraded", degraded, 1, now=NOW)

        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "missing", 999, 1, now=NOW)
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "negative", degraded, -1, now=NOW)
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "neg-tokens", degraded, 1, est_tokens=-1, now=NOW)
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "neg-images", degraded, 1, est_images=-1, now=NOW)
        self.assertEqual(self._hold_count(degraded), 1)

    def test_request_id_idempotency_and_conflict(self):
        aid = self._add_account(1, value=5)
        other = self._add_account(2, value=100)
        first = reserve(self.conn, "same", aid, 5, now=NOW)
        replay = reserve(
            self.conn, "same", aid, Decimal("5.00"), now=NOW + 50
        )
        self.assertEqual(replay, first)
        self.assertEqual(replay["expires_at"], NOW + HOLD_TTL_SECONDS)
        self.assertEqual(self._hold_count(aid), 1)

        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "same", aid, 4, now=NOW)
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "same", other, 5, now=NOW)
        self.assertEqual(self._hold_count(aid), 1)
        self.assertEqual(self._hold_count(other), 0)
        self.assertAlmostEqual(
            self.conn.execute(
                "SELECT amount_od FROM hosting_budget_holds WHERE request_id = 'same'"
            ).fetchone()[0],
            5.0,
            places=8,
        )

    def test_multiple_holds_cannot_exceed_budget(self):
        aid = self._add_account(1, value=10, concurrency=5)
        reserve(self.conn, "req-1", aid, 4, now=NOW)
        reserve(self.conn, "req-2", aid, 4, now=NOW)
        self.assertEqual(remaining_budget(self.conn, aid, now=NOW), Decimal("2.00000000"))

        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "req-3", aid, 3, now=NOW)
        self.assertEqual(self._hold_count(aid), 2)

        reserve(self.conn, "req-4", aid, 2, now=NOW)
        self.assertEqual(remaining_budget(self.conn, aid, now=NOW), Decimal("0"))
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "req-5", aid, Decimal("0.00000001"), now=NOW)

        total = self.conn.execute(
            "SELECT SUM(amount_od) FROM hosting_budget_holds WHERE aid = ?", (aid,)
        ).fetchone()[0]
        self.assertAlmostEqual(total, 10.0, places=8)
        usage = daily_usage(self.conn, aid, DAY1)
        self.assertAlmostEqual(usage["reserved_od"], 10.0, places=8)
        self.assertEqual(usage["in_flight"], 3)

    def test_ensure_schema_adds_hold_estimate_columns_idempotently(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute(
            """CREATE TABLE hosting_budget_holds (
                   request_id TEXT PRIMARY KEY,
                   aid INTEGER NOT NULL,
                   amount_od REAL NOT NULL DEFAULT 0,
                   expires_at INTEGER NOT NULL
               )"""
        )
        conn.execute(
            """INSERT INTO hosting_budget_holds(
                   request_id, aid, amount_od, expires_at
               ) VALUES ('old', 1, 2, 3)"""
        )
        ensure_schema(conn)
        ensure_schema(conn)
        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(hosting_budget_holds)")
        }
        self.assertIn("est_tokens", columns)
        self.assertIn("est_images", columns)
        row = conn.execute(
            "SELECT est_tokens, est_images FROM hosting_budget_holds WHERE request_id = 'old'"
        ).fetchone()
        self.assertEqual(row, (0, 0))


class HostingBudgetSummaryBatchTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        ensure_schema(self.conn)

    def _add_account(self, aid, kind, value):
        self.conn.execute(
            """INSERT INTO hosting_accounts(
                   aid, owner, state, daily_budget_kind, daily_budget_value,
                   concurrency_limit, allow_self_use, image_daily_limit
               ) VALUES (?, 1001, 'active', ?, ?, 3, 0, 0)""",
            (aid, kind, value),
        )
        return aid

    def _usage(self, aid, used_od=0, tokens=0, day=DAY1):
        self.conn.execute(
            """INSERT INTO hosting_daily_usage(
                   aid, day, used_od, calls, tokens, images
               ) VALUES (?, ?, ?, 1, ?, 0)""",
            (aid, day, used_od, tokens),
        )

    def _hold(self, request_id, aid, amount_od, expires_at, est_tokens=0):
        self.conn.execute(
            """INSERT INTO hosting_budget_holds(
                   request_id, aid, amount_od, expires_at, est_tokens, est_images
               ) VALUES (?, ?, ?, ?, ?, 0)""",
            (request_id, aid, amount_od, expires_at, est_tokens),
        )

    def _snapshot(self, aid, captured_at, kind, amount=None, raw_json="{}"):
        if not isinstance(raw_json, str):
            raw_json = json.dumps(raw_json, ensure_ascii=False)
        self.conn.execute(
            """INSERT INTO hosting_quota_snapshots(
                   aid, captured_at, kind, amount, unit, raw_json
               ) VALUES (?, ?, ?, ?, 'OD', ?)""",
            (aid, captured_at, kind, amount, raw_json),
        )

    def _ledger_earn(
        self,
        aid,
        income_od,
        created_at,
        *,
        state="available",
        kind="earn",
        usage_log_id,
    ):
        self.conn.execute(
            """INSERT INTO hosting_ledger(
                   aid, owner, usage_log_id, kind, charge_od, fee_rate,
                   fee_od, income_od, state, created_at, detail_json
               ) VALUES (?, 1001, ?, ?, 0, 0, 0, ?, ?, ?, '{}')""",
            (
                aid,
                usage_log_id,
                kind,
                income_od,
                state,
                created_at.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )

    def _legacy_budget_summary(self, conn, aids, now):
        """Per-account reference implementation matching the old aggregation."""
        try:
            aid_list = list(dict.fromkeys(int(aid) for aid in (aids or [])))
        except (TypeError, ValueError):
            aid_list = []
        now_value = hosting_budget._normalize_now(now)
        day = hosting_budget._day_for(now_value)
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
        stored = hosting_budget._stored_decimal
        rounded = hosting_budget._round_money
        used_od = budget_od = remaining_od = reserved_od = Decimal(0)
        token_used = token_budget = token_remaining = token_reserved = Decimal(0)
        token_accounts = 0
        od_accounts = 0
        unavailable = 0
        for aid in aid_list:
            try:
                row = conn.execute(
                    "SELECT daily_budget_kind, daily_budget_value FROM hosting_accounts WHERE aid = ?",
                    (aid,),
                ).fetchone()
            except sqlite3.Error:
                unavailable += 1
                continue
            if row is None:
                unavailable += 1
                continue
            kind = row[0]
            if kind == "tokens":
                try:
                    usage = daily_usage(conn, aid, day=day)
                except sqlite3.Error:
                    unavailable += 1
                    continue
                limit = stored(row[1])
                used_tokens = hosting_budget._decimal(usage.get("tokens"), "tokens")
                reserved_tokens = hosting_budget._decimal(
                    usage.get("reserved_tokens"), "reserved_tokens"
                )
                token_budget += limit
                token_used += used_tokens
                token_reserved += reserved_tokens
                token_remaining += limit - used_tokens - reserved_tokens
                token_accounts += 1
                continue
            try:
                budget = effective_daily_budget(conn, aid)
                if budget is None:
                    raise HostingBudgetError("缺少日预算")
                usage = daily_usage(conn, aid, day=day)
                remaining = remaining_budget(conn, aid, now=now_value)
            except (HostingBudgetError, sqlite3.Error):
                unavailable += 1
                continue
            if remaining is None:
                unavailable += 1
                continue
            used = rounded(stored(usage.get("used_od")))
            budget_value = rounded(budget)
            remaining_value = rounded(remaining)
            reserved = rounded(budget_value - used - remaining_value)
            budget_od += budget_value
            used_od += used
            remaining_od += remaining_value
            reserved_od += reserved
            od_accounts += 1
        result.update({
            "used_od": hosting_budget._money_float(used_od),
            "budget_od": hosting_budget._money_float(budget_od),
            "remaining_od": hosting_budget._money_float(remaining_od),
            "reserved_od": hosting_budget._money_float(reserved_od),
            "accounts": od_accounts,
            "unavailable": unavailable,
            "tokens": {
                "accounts": token_accounts,
                "used": hosting_budget._token_number(token_used),
                "budget": hosting_budget._token_number(token_budget),
                "remaining": hosting_budget._token_number(token_remaining),
                "reserved": hosting_budget._token_number(token_reserved),
            },
        })
        return result

    def test_mixed_dataset_matches_per_account_reference(self):
        wall_now = datetime.now(TZ)
        self.conn.execute("PRAGMA ignore_check_constraints = ON")

        # 1: OD with usage and active + expired holds.
        self._add_account(1, "od", 100)
        self._usage(1, used_od=30)
        self._hold("h1-active", 1, 10, NOW + 600)
        self._hold("h1-expired", 1, 5, NOW - 600)

        # 2: OD with dirty stored budget value -> _stored_decimal falls back to 0.
        self._add_account(2, "od", "not-a-number")
        self._usage(2, used_od=2.5)
        self._hold("h2-active", 2, 1.25, NOW + 600)
        self._hold("h2-expired", 2, 4, NOW - 600)

        # 3: percent/amount, latest snapshot chosen by captured_at DESC, rowid DESC.
        self._add_account(3, "percent", 50)
        self._snapshot(3, "2025-12-31 09:00:00", "amount", 300)
        self._snapshot(3, "2026-01-01 09:00:00", "amount", 250)
        self._snapshot(3, "2026-01-01 09:00:00", "amount", 200)
        self._usage(3, used_od=20)
        self._hold("h3-active", 3, 7, NOW + 600)
        self._hold("h3-expired", 3, 3, NOW - 600)

        # 4: percent/subscription using 30-day ledger earn total.
        self._add_account(4, "percent", 50)
        self._snapshot(
            4,
            "2026-01-01 09:00:00",
            "subscription",
            raw_json={"windows": [{"seconds": 86400, "remaining": 80}]},
        )
        self._ledger_earn(4, 12, wall_now - timedelta(days=1), usage_log_id=1)
        self._ledger_earn(4, 8, wall_now - timedelta(days=20), usage_log_id=2)
        self._ledger_earn(4, 100, wall_now - timedelta(days=31), usage_log_id=3)
        self._ledger_earn(
            4, 100, wall_now - timedelta(days=1), state="voided", usage_log_id=4
        )
        self._ledger_earn(
            4,
            100,
            wall_now - timedelta(days=1),
            kind="refund",
            usage_log_id=5,
        )
        self._usage(4, used_od=1)
        self._hold("h4-active", 4, 0.5, NOW + 600)
        self._hold("h4-expired", 4, 0.25, NOW - 600)

        # 5: percent without any snapshot -> zero budget, negative remaining allowed.
        self._add_account(5, "percent", 50)
        self._usage(5, used_od=0.5)
        self._hold("h5-active", 5, 0.2, NOW + 600)

        # 6: percent/subscription at protection line -> zero budget.
        self._add_account(6, "percent", 50)
        self._snapshot(
            6,
            "2026-01-01 09:00:00",
            "subscription",
            raw_json={"windows": [{"seconds": 86400, "remaining": 50}]},
        )

        # 7: percent snapshot without amount and non-subscription kind -> zero.
        self._add_account(7, "percent", 50)
        self._snapshot(7, "2026-01-01 09:00:00", "balance", amount=None)

        # 8: percent/subscription with no ledger rows -> default reference.
        self._add_account(8, "percent", 50)
        self._snapshot(
            8,
            "2026-01-01 09:00:00",
            "subscription",
            raw_json={"windows": [{"seconds": 86400, "remaining": 80}]},
        )
        self._hold("h8-active", 8, 0.5, NOW + 600)
        self._hold("h8-expired", 8, 2, NOW - 600)

        # 9: token account: reserved tokens include expired holds, no clamping.
        self._add_account(9, "tokens", 1000)
        self._usage(9, used_od=12, tokens=300)
        self._hold("h9-active", 9, 5, NOW + 600, est_tokens=50)
        self._hold("h9-expired", 9, 3, NOW - 600, est_tokens=25)

        # 10: token dirty stored limit and negative remaining.
        self._add_account(10, "tokens", "bad-limit")
        self._usage(10, tokens=10)
        self._hold("h10-active", 10, 0, NOW + 600, est_tokens=5)

        # 11: unknown kind is unavailable.
        self._add_account(11, "mystery", 50)

        # 12: long-period subscription proration.
        self._add_account(12, "percent", 50)
        self._snapshot(
            12,
            "2026-01-01 09:00:00",
            "subscription",
            raw_json={"windows": [{"seconds": 2592000, "remaining": 80}]},
        )

        aids = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 999, 1]
        expected = self._legacy_budget_summary(self.conn, aids, NOW)
        actual = budget_summary(self.conn, aids, now=NOW)
        self.assertEqual(actual, expected)
        self.assertEqual(actual["accounts"], 9)
        self.assertEqual(actual["unavailable"], 2)
        self.assertEqual(actual["tokens"]["accounts"], 2)
        self.assertEqual(actual["tokens"]["used"], 310)
        self.assertEqual(actual["tokens"]["budget"], 1000)
        self.assertEqual(actual["tokens"]["reserved"], 80)
        self.assertEqual(actual["tokens"]["remaining"], 610)
        self.assertNotEqual(actual["reserved_od"], 0)

    def test_batch_failures_degrade_like_per_account_queries(self):
        # Missing hosting_accounts table -> every aid unavailable.
        empty = sqlite3.connect(":memory:")
        self.addCleanup(empty.close)
        self.assertEqual(
            budget_summary(empty, [1, 2], now=NOW),
            self._legacy_budget_summary(empty, [1, 2], NOW),
        )

        # Missing quota snapshot table only disables percent accounts; od/token stay.
        self._add_account(1, "od", 100)
        self._usage(1, used_od=5)
        self._add_account(2, "percent", 50)
        self._snapshot(2, "2026-01-01 09:00:00", "amount", 200)
        self._add_account(3, "tokens", 100)
        self._usage(3, tokens=20)
        self.conn.execute("DROP TABLE hosting_quota_snapshots")
        expected = self._legacy_budget_summary(self.conn, [1, 2, 3], NOW)
        actual = budget_summary(self.conn, [1, 2, 3], now=NOW)
        self.assertEqual(actual, expected)
        self.assertEqual(actual["accounts"], 1)
        self.assertEqual(actual["unavailable"], 1)
        self.assertEqual(actual["tokens"]["accounts"], 1)

        # Missing ledger table falls back to the default subscription reference.
        self._add_account(4, "percent", 50)
        self.conn.execute("DROP TABLE hosting_ledger")
        # Recreate snapshots table dropped above for account 4's snapshot.
        self.conn.execute(
            """CREATE TABLE hosting_quota_snapshots (
                   aid INTEGER NOT NULL,
                   captured_at TEXT NOT NULL,
                   kind TEXT NOT NULL,
                   amount REAL,
                   unit TEXT,
                   raw_json TEXT NOT NULL DEFAULT '{}'
               )"""
        )
        self._snapshot(
            4,
            "2026-01-01 09:00:00",
            "subscription",
            raw_json={"windows": [{"seconds": 86400, "remaining": 80}]},
        )
        expected = self._legacy_budget_summary(self.conn, [4], NOW)
        actual = budget_summary(self.conn, [4], now=NOW)
        self.assertEqual(actual, expected)
        self.assertEqual(actual["accounts"], 1)
        self.assertAlmostEqual(actual["budget_od"], 1.5, places=8)

        # Usage/holds query failure makes affected accounts unavailable, no raise.
        self.conn.execute("DROP TABLE hosting_daily_usage")
        expected = self._legacy_budget_summary(self.conn, [1, 3, 4], NOW)
        actual = budget_summary(self.conn, [1, 3, 4], now=NOW)
        self.assertEqual(actual, expected)
        self.assertEqual(actual["accounts"], 0)
        self.assertEqual(actual["tokens"]["accounts"], 0)

    def test_500_account_pool_budget_summary_sql_is_bounded(self):
        aids = list(range(1, 501))
        wall_text = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
        self.conn.executemany(
            """INSERT INTO hosting_accounts(
                   aid, owner, state, daily_budget_kind, daily_budget_value,
                   concurrency_limit, allow_self_use, image_daily_limit
               ) VALUES (?, 1001, 'active', ?, ?, 3, 0, 0)""",
            [
                (
                    aid,
                    ("od", "percent", "percent", "tokens")[(aid - 1) % 4],
                    50 if (aid - 1) % 4 in (1, 2) else 100,
                )
                for aid in aids
            ],
        )
        self.conn.executemany(
            """INSERT INTO hosting_daily_usage(
                   aid, day, used_od, calls, tokens, images
               ) VALUES (?, ?, 1.5, 1, 10, 0)""",
            [(aid, DAY1) for aid in aids],
        )
        self.conn.executemany(
            """INSERT INTO hosting_budget_holds(
                   request_id, aid, amount_od, expires_at, est_tokens, est_images
               ) VALUES (?, ?, ?, ?, ?, 0)""",
            [
                (f"active-{aid}", aid, 0.25, NOW + 600, 2) for aid in aids
            ]
            + [
                (f"expired-{aid}", aid, 0.5, NOW - 600, 3) for aid in aids
            ],
        )
        snapshots = []
        ledger = []
        log_id = 0
        for aid in aids:
            cycle = (aid - 1) % 4
            if cycle == 1:
                snapshots.append(
                    (aid, "2026-01-01 09:00:00", "amount", 200, "{}")
                )
            elif cycle == 2:
                snapshots.append(
                    (
                        aid,
                        "2026-01-01 09:00:00",
                        "subscription",
                        None,
                        json.dumps(
                            {"windows": [{"seconds": 86400, "remaining": 80}]}
                        ),
                    )
                )
                log_id += 1
                ledger.append((aid, log_id, "earn", 20, "available", wall_text))
        self.conn.executemany(
            """INSERT INTO hosting_quota_snapshots(
                   aid, captured_at, kind, amount, unit, raw_json
               ) VALUES (?, ?, ?, ?, 'OD', ?)""",
            snapshots,
        )
        self.conn.executemany(
            """INSERT INTO hosting_ledger(
                   aid, owner, usage_log_id, kind, charge_od, fee_rate,
                   fee_od, income_od, state, created_at, detail_json
               ) VALUES (?, 1001, ?, ?, 0, 0, 0, ?, ?, ?, '{}')""",
            ledger,
        )

        statements = []
        self.conn.set_trace_callback(statements.append)
        started = time.perf_counter()
        summary = budget_summary(self.conn, aids, now=NOW)
        elapsed = time.perf_counter() - started
        self.conn.set_trace_callback(None)

        print(
            f"\nbudget_summary 500 accounts: {len(statements)} SQL statements, "
            f"{elapsed * 1000:.2f} ms",
            flush=True,
        )
        self.assertLessEqual(len(statements), 20)
        self.assertEqual(summary["accounts"], 375)
        self.assertEqual(summary["tokens"]["accounts"], 125)
        self.assertEqual(summary["unavailable"], 0)


if __name__ == "__main__":
    unittest.main()
