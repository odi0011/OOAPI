import json
import sqlite3
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.hosting import (
    SUBSCRIPTION_DAILY_BUDGET_CAP_OD,
    HostingBudgetError,
    effective_daily_budget,
    ensure_schema,
    reserve,
)

TZ = ZoneInfo("Asia/Shanghai")


class HostingSubscriptionBudgetTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        ensure_schema(self.conn)

    def _add_account(self, aid, *, kind="percent", value=50):
        self.conn.execute(
            """INSERT INTO hosting_accounts(
                   aid, owner, state, daily_budget_kind, daily_budget_value,
                   concurrency_limit, allow_self_use, image_daily_limit
               ) VALUES (?, 1001, 'active', ?, ?, 3, 0, 0)""",
            (aid, kind, value),
        )
        return aid

    def _add_snapshot(
        self, aid, captured_at, *, kind, amount=None, raw_json="{}"
    ):
        if not isinstance(raw_json, str):
            raw_json = json.dumps(raw_json, ensure_ascii=False)
        self.conn.execute(
            """INSERT INTO hosting_quota_snapshots(
                   aid, captured_at, kind, amount, unit, raw_json
               ) VALUES (?, ?, ?, ?, 'OD', ?)""",
            (aid, captured_at, kind, amount, raw_json),
        )

    def _add_ledger(
        self,
        aid,
        *,
        income_od,
        created_at,
        kind="earn",
        state="available",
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

    def test_protection_line_returns_zero(self):
        aid = self._add_account(1, value=50)
        cases = [
            [{"seconds": 18000, "remaining": 50}],
            [{"seconds": 18000, "remaining": 49.99}],
            [{"seconds": 86400, "remaining": 90}, {"seconds": 18000, "remaining": 50}],
        ]
        for index, windows in enumerate(cases):
            with self.subTest(windows=windows):
                self._add_snapshot(
                    aid,
                    f"2026-01-01 0{index}:00:00",
                    kind="subscription",
                    raw_json={"windows": windows},
                )
                self.assertEqual(
                    effective_daily_budget(self.conn, aid), Decimal("0.00000000")
                )
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "over-protection", aid, Decimal("0.01"))

    def test_normal_conversion_uses_default_reference(self):
        aid = self._add_account(1, value=50)
        self._add_snapshot(
            aid,
            "2026-01-01 00:00:00",
            kind="subscription",
            raw_json={
                "windows": [
                    {"seconds": 18000, "remaining": 90},
                    {"seconds": 86400, "remaining": 80},
                ]
            },
        )
        # share = 50/100 * (80-50)/100 = 0.15; proration = 1; reference = 10
        self.assertEqual(
            effective_daily_budget(self.conn, aid), Decimal("1.50000000")
        )

    def test_long_period_proration_uses_binding_window(self):
        aid = self._add_account(1, value=50)
        self._add_snapshot(
            aid,
            "2026-01-01 00:00:00",
            kind="subscription",
            raw_json={
                "windows": [
                    {"seconds": 604800, "remaining": 90},
                    {"seconds": 2592000, "remaining": 80},
                ]
            },
        )
        # Binding window is 30 days: share = 0.15, proration = 1/30,
        # reference = 10 -> 0.05 OD.
        self.assertEqual(
            effective_daily_budget(self.conn, aid), Decimal("0.05000000")
        )

    def test_subscription_daily_budget_capped_at_five_od(self):
        self.assertEqual(SUBSCRIPTION_DAILY_BUDGET_CAP_OD, Decimal("5"))
        aid = self._add_account(1, value=100)
        self._add_snapshot(
            aid,
            "2026-01-01 00:00:00",
            kind="subscription",
            raw_json={"windows": [{"seconds": 86400, "remaining": 100}]},
        )
        self.assertEqual(
            effective_daily_budget(self.conn, aid), Decimal("5.00000000")
        )
        reserve(self.conn, "req-cap", aid, Decimal("5"))
        with self.assertRaises(HostingBudgetError):
            reserve(self.conn, "req-over-cap", aid, Decimal("0.01"))

    def test_ledger_reference_uses_recent_earn_total(self):
        aid = self._add_account(1, value=50)
        other = self._add_account(2, value=50)
        now = datetime.now(TZ)
        self._add_ledger(
            aid,
            income_od=12,
            created_at=now - timedelta(days=1),
            usage_log_id=1,
        )
        self._add_ledger(
            aid,
            income_od=8,
            created_at=now - timedelta(days=29),
            usage_log_id=2,
        )
        # Old, voided, refund and other-account rows are excluded.
        self._add_ledger(
            aid,
            income_od=100,
            created_at=now - timedelta(days=31),
            usage_log_id=3,
        )
        self._add_ledger(
            aid,
            income_od=100,
            created_at=now - timedelta(days=1),
            state="voided",
            usage_log_id=4,
        )
        self._add_ledger(
            aid,
            income_od=100,
            created_at=now - timedelta(days=1),
            kind="refund",
            usage_log_id=5,
        )
        self._add_ledger(
            other,
            income_od=100,
            created_at=now - timedelta(days=1),
            usage_log_id=6,
        )
        self._add_snapshot(
            aid,
            "2026-01-01 00:00:00",
            kind="subscription",
            raw_json={"windows": [{"seconds": 86400, "remaining": 80}]},
        )
        # reference = 20, share = 0.15 -> 3 OD.
        self.assertEqual(
            effective_daily_budget(self.conn, aid), Decimal("3.00000000")
        )

    def test_missing_ledger_table_falls_back_to_default_reference(self):
        aid = self._add_account(1, value=50)
        self._add_snapshot(
            aid,
            "2026-01-01 00:00:00",
            kind="subscription",
            raw_json={"windows": [{"seconds": 86400, "remaining": 80}]},
        )
        self.conn.execute("DROP TABLE hosting_ledger")
        self.assertEqual(
            effective_daily_budget(self.conn, aid), Decimal("1.50000000")
        )

    def test_bad_raw_json_and_invalid_windows_return_zero(self):
        aid = self._add_account(1, value=50)
        bad_payloads = [
            "{not json",
            "{}",
            json.dumps({"windows": []}),
            json.dumps({"windows": "bad"}),
            json.dumps({"windows": ["bad"]}),
            json.dumps({"windows": [{"remaining": "50"}]}),
            json.dumps({"windows": [{"remaining": True}]}),
            json.dumps({"windows": [{"seconds": 3600}]}),
            json.dumps({"windows": [{"remaining": 80}, {"remaining": None}]}),
        ]
        for index, payload in enumerate(bad_payloads):
            with self.subTest(payload=payload):
                self._add_snapshot(
                    aid,
                    f"2026-01-01 00:{index:02d}:00",
                    kind="subscription",
                    raw_json=payload,
                )
                self.assertEqual(
                    effective_daily_budget(self.conn, aid), Decimal("0.00000000")
                )

    def test_amount_snapshot_keeps_original_formula(self):
        aid = self._add_account(1, value=50)
        self._add_snapshot(
            aid,
            "2026-01-01 00:00:00",
            kind="amount",
            amount=100,
            raw_json={},
        )
        self.assertEqual(
            effective_daily_budget(self.conn, aid), Decimal("50.00000000")
        )
        self._add_snapshot(
            aid,
            "2026-01-01 01:00:00",
            kind="amount",
            amount=300,
            raw_json={},
        )
        self.assertEqual(
            effective_daily_budget(self.conn, aid), Decimal("150.00000000")
        )
        # A subscription snapshot with a non-null amount still uses the old formula.
        self._add_snapshot(
            aid,
            "2026-01-01 02:00:00",
            kind="subscription",
            amount=100,
            raw_json={"windows": [{"seconds": 3600, "remaining": 10}]},
        )
        self.assertEqual(
            effective_daily_budget(self.conn, aid), Decimal("50.00000000")
        )

    def test_percent_100_boundary(self):
        aid = self._add_account(1, value=100)
        self._add_snapshot(
            aid,
            "2026-01-01 00:00:00",
            kind="subscription",
            raw_json={"windows": [{"seconds": 86400, "remaining": 0}]},
        )
        self.assertEqual(
            effective_daily_budget(self.conn, aid), Decimal("0.00000000")
        )
        self._add_snapshot(
            aid,
            "2026-01-01 01:00:00",
            kind="subscription",
            raw_json={"windows": [{"seconds": 86400, "remaining": 2}]},
        )
        # share = 2/100, proration = 1, reference = 10 -> 0.2 OD.
        self.assertEqual(
            effective_daily_budget(self.conn, aid), Decimal("0.20000000")
        )


if __name__ == "__main__":
    unittest.main()
