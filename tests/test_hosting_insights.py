"""Hosting round-3 insights: forecast, budget advice, quality explanation,
degraded recovery guidance and review-queue SLA aggregation.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, notices, platform_db, sharing
from app.hosting import (
    budget_advice,
    degraded,
    ensure_schema,
    forecast,
    ledger,
    owner_forecast,
    owner_insights,
    quality,
    sla,
)

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 3, 15, 12, 0, 0, tzinfo=TZ)


def ts(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


class ForecastUnitTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        ensure_schema(self.conn)
        self.conn.execute(
            "CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT, balance_od REAL DEFAULT 0)"
        )
        self.conn.execute("INSERT INTO users VALUES(2, 'owner', 0)")
        self.conn.execute(
            "CREATE TABLE accounts(id INTEGER PRIMARY KEY, app TEXT, name TEXT, created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '')"
        )
        self.conn.execute(
            "INSERT INTO accounts(id, app, name, created_at) VALUES(1, 'workbuddy', 'acct', '2026-01-01 00:00:00')"
        )
        self.conn.execute(
            "CREATE TABLE hosting(aid INTEGER PRIMARY KEY, owner INTEGER, shared INTEGER DEFAULT 1)"
        )
        self.conn.execute("INSERT INTO hosting VALUES(1, 2, 1)")
        self.conn.execute(
            """INSERT INTO hosting_accounts(
                   aid, owner, state, daily_budget_kind, daily_budget_value,
                   concurrency_limit, allow_self_use, image_daily_limit,
                   created_at, updated_at
               ) VALUES(1, 2, 'active', 'od', 100, 3, 0, 0, '', '')"""
        )
        self.conn.execute(
            """CREATE TABLE gateway_usage_logs(
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   account_id INTEGER,
                   status_code INTEGER,
                   error TEXT NOT NULL DEFAULT '',
                   ttft_ms INTEGER,
                   created_at TEXT NOT NULL
               )"""
        )

    def _earn(
        self,
        log_id,
        *,
        income=10.0,
        charge=10.52631579,
        fee=0.52631579,
        state="available",
        created_at="2026-03-15 09:00:00",
        available_at=None,
    ):
        return ledger.record_earn(
            self.conn,
            aid=1,
            owner=2,
            usage_log_id=log_id,
            charge_od=charge,
            fee_rate=5,
            fee_od=fee,
            income_od=income,
            state=state,
            available_at=available_at or created_at,
            now=created_at,
        )

    def _log(self, status, count, *, error="", ttft=100, at="2026-03-15 11:00:00"):
        for _ in range(count):
            self.conn.execute(
                """INSERT INTO gateway_usage_logs(
                       account_id, status_code, error, ttft_ms, created_at
                   ) VALUES(1, ?, ?, ?, ?)""",
                (status, error, ttft, at),
            )

    def _usage(self, day, used_od):
        self.conn.execute(
            """INSERT INTO hosting_daily_usage(aid, day, used_od, calls, tokens, images)
               VALUES(1, ?, ?, 1, 0, 0)""",
            (day, used_od),
        )

    def test_no_data_forecast_and_advice_are_explicit(self):
        empty = sqlite3.connect(":memory:")
        self.addCleanup(empty.close)
        empty.row_factory = sqlite3.Row
        result = owner_forecast(empty, 2, now=NOW)
        self.assertEqual(result["status"], "no_data")
        self.assertFalse(result["has_data"])
        self.assertTrue(result["reason"])
        self.assertFalse(result["expected"]["available"])
        self.assertIsNone(result["expected"]["daily"]["low_od"])
        self.assertIsNone(result["avg_daily_7d_od"])
        self.assertIsNone(result["avg_daily_30d_od"])

        advice = budget_advice(empty, 2, now=NOW)
        self.assertEqual(advice["action"], "no_data")
        self.assertEqual(advice["status"], "no_data")
        self.assertTrue(advice["reason"])

    def test_forecast_uses_existing_earnings_caliber_and_pending_buckets(self):
        self._earn(1, income=10.0, created_at="2026-03-15 09:00:00")
        self._earn(
            2,
            income=20.0,
            state="pending",
            created_at="2026-03-14 09:00:00",
            available_at="2026-03-16 09:00:00",
        )
        # A refund of an available row nets out on 2026-03-15.
        refund_id = self._earn(3, income=4.0, created_at="2026-03-15 08:00:00")
        ledger.refund_earn(
            self.conn,
            refund_id,
            actor={"id": 1, "username": "admin"},
            reason="测试冲正",
            now="2026-03-15 10:00:00",
        )
        # Pending beyond 7 days and an overdue pending row.
        self._earn(
            4,
            income=5.0,
            state="pending",
            created_at="2026-03-13 09:00:00",
            available_at="2026-03-30 09:00:00",
        )
        self._earn(
            5,
            income=3.0,
            state="pending",
            created_at="2026-03-12 09:00:00",
            available_at="2026-03-14 09:00:00",
        )
        # Older than 30 days is outside the window.
        self._earn(6, income=99.0, created_at="2026-01-01 09:00:00")
        self._log(200, 10)
        self._log(401, 2)
        self._usage("2026-03-15", 10)

        result = owner_forecast(self.conn, 2, now=NOW)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["has_data"])
        expected_window_7 = 10.0 + 20.0 + 5.0 + 3.0
        self.assertAlmostEqual(
            result["windows"]["7d"]["income_od"], expected_window_7, places=8
        )
        self.assertAlmostEqual(
            result["avg_daily_7d_od"], expected_window_7 / 7, places=8
        )
        self.assertAlmostEqual(
            result["windows"]["30d"]["income_od"], expected_window_7, places=8
        )
        pending = result["pending"]
        self.assertAlmostEqual(pending["total_od"], 28.0, places=8)
        self.assertEqual(pending["entries"], 3)
        buckets = {item["key"]: item for item in pending["buckets"]}
        self.assertEqual(buckets["due"]["count"], 1)
        self.assertAlmostEqual(buckets["due"]["income_od"], 3.0, places=8)
        self.assertEqual(buckets["0_24h"]["count"], 1)
        self.assertEqual(buckets["gt_7d"]["count"], 1)
        self.assertAlmostEqual(pending["next_7d_od"], 23.0, places=8)
        self.assertAlmostEqual(pending["overdue_od"], 3.0, places=8)

        expected = result["expected"]
        self.assertTrue(expected["available"])
        daily = expected["daily"]
        self.assertLessEqual(daily["low_od"], daily["expected_od"])
        self.assertLessEqual(daily["expected_od"], daily["high_od"])
        self.assertLessEqual(
            daily["high_od"],
            result["budget"]["quality_adjusted_capacity_od"],
        )
        self.assertEqual(result["fee_policy"]["changed"], False)
        self.assertEqual(result["fee_policy"]["settlement_hours"], 24)
        self.assertTrue(result["explanation"])

    def test_quality_score_changes_forecast_range_under_same_budget(self):
        self._earn(1, income=10.0, created_at="2026-03-15 09:00:00")
        low = owner_forecast(self.conn, 2, now=NOW)
        # A better 24h quality score (neutral 70 vs high) should not lower forecast.
        self._log(200, 20)
        high = owner_forecast(self.conn, 2, now=NOW)
        self.assertGreaterEqual(
            high["expected"]["daily"]["expected_od"],
            low["expected"]["daily"]["expected_od"],
        )
        self.assertGreater(high["budget"]["quality_score"], low["budget"]["quality_score"])

    def test_budget_advice_increase_decrease_keep_and_percent(self):
        self._earn(1, income=10.0, created_at="2026-03-15 09:00:00")
        self._log(200, 20)
        # High utilization (>=85%) -> increase +20%.
        for offset in range(7):
            day = (NOW.date() - timedelta(days=offset)).isoformat()
            self._usage(day, 90)
        advice = budget_advice(self.conn, 2, now=NOW)
        self.assertEqual(advice["action"], "increase")
        self.assertEqual(advice["adjustment_percent"], 20)
        self.assertAlmostEqual(advice["suggested_daily_budget_od"], 120.0, places=8)
        self.assertTrue(advice["reasons"])

        # Replace usage with very low utilization -> decrease -20%.
        self.conn.execute("DELETE FROM hosting_daily_usage")
        for offset in range(7):
            day = (NOW.date() - timedelta(days=offset)).isoformat()
            self._usage(day, 5)
        advice = budget_advice(self.conn, 2, now=NOW)
        self.assertEqual(advice["action"], "decrease")
        self.assertEqual(advice["adjustment_percent"], -20)
        self.assertAlmostEqual(advice["suggested_daily_budget_od"], 80.0, places=8)

        # Mid utilization -> keep.
        self.conn.execute("DELETE FROM hosting_daily_usage")
        for offset in range(7):
            day = (NOW.date() - timedelta(days=offset)).isoformat()
            self._usage(day, 50)
        advice = budget_advice(self.conn, 2, now=NOW)
        self.assertEqual(advice["action"], "keep")
        self.assertEqual(advice["adjustment_percent"], 0)

        # Percent budget account returns a suggested percent value.
        self.conn.execute(
            "UPDATE hosting_accounts SET daily_budget_kind='percent', daily_budget_value=50 WHERE aid=1"
        )
        self.conn.execute(
            """INSERT INTO hosting_quota_snapshots(aid, captured_at, kind, amount, unit, raw_json)
               VALUES(1, '2026-03-15 08:00:00', 'amount', 200, '余额', '{}')"""
        )
        self.conn.execute("DELETE FROM hosting_daily_usage")
        for offset in range(7):
            day = (NOW.date() - timedelta(days=offset)).isoformat()
            self._usage(day, 90)
        advice = budget_advice(self.conn, 2, now=NOW)
        self.assertEqual(advice["action"], "increase")
        self.assertAlmostEqual(advice["suggested_percent"], 60.0, places=8)
        self.assertAlmostEqual(advice["suggested_daily_budget_od"], 120.0, places=8)

    def test_owner_insights_combines_forecast_and_advice_without_writes(self):
        self._earn(1, income=10.0, created_at="2026-03-15 09:00:00")
        before = self.conn.total_changes
        result = owner_insights(self.conn, 2, now=NOW)
        self.assertIn("forecast", result)
        self.assertIn("budget_advice", result)
        self.assertEqual(result["budget_advice"], result["budget_suggestion"])
        self.assertEqual(self.conn.total_changes, before)


class QualityExplanationUnitTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        ensure_schema(self.conn)
        self.conn.execute(
            """CREATE TABLE gateway_usage_logs(
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   account_id INTEGER,
                   status_code INTEGER,
                   error TEXT NOT NULL DEFAULT '',
                   ttft_ms INTEGER,
                   created_at TEXT NOT NULL
               )"""
        )
        self.conn.execute(
            """INSERT INTO hosting_accounts(
                   aid, owner, state, daily_budget_kind, daily_budget_value,
                   concurrency_limit, allow_self_use, image_daily_limit
               ) VALUES(1, 2, 'active', 'od', 100, 3, 0, 0)"""
        )
        created = ts(NOW - timedelta(minutes=10))
        rows = [
            (1, 200, "", 120, created),
            (1, 200, "", 180, created),
            (1, 401, "secret-error-text-never-expose", 0, created),
            (1, 500, "secret-upstream-error", 0, created),
            (1, 404, "secret-unknown-error", 0, created),
        ]
        self.conn.executemany(
            """INSERT INTO gateway_usage_logs(
                   account_id, status_code, error, ttft_ms, created_at
               ) VALUES(?, ?, ?, ?, ?)""",
            rows,
        )
        self.conn.execute(
            """INSERT INTO hosting_transitions(
                   aid, from_state, to_state, actor, reason, created_at
               ) VALUES(1, 'active', 'degraded', 'system', '近24h失败率过高', ?)""",
            (ts(NOW - timedelta(hours=1)),),
        )

    def test_quality_payload_and_explanation_expose_attribution_without_error_text(self):
        payload = quality.quality_score(self.conn, 1, now=NOW)
        explanation = payload["explanation"]
        self.assertEqual(explanation["faults"]["owner_faults_24h"], 1)
        self.assertEqual(explanation["faults"]["upstream_faults_24h"], 1)
        self.assertEqual(explanation["faults"]["unknown_faults_24h"], 1)
        self.assertEqual(explanation["sample_size"]["raw_24h"], 5)
        self.assertAlmostEqual(explanation["sample_size"]["effective"], 3.5, places=6)
        self.assertAlmostEqual(payload["success_rate"], 2 / 3.5, places=6)
        self.assertEqual(set(explanation["components"]), {
            "success_rate", "ttft", "budget", "concurrency",
        })
        self.assertIn("success_rate_formula", explanation)
        self.assertIn("recovery_condition", explanation)
        self.assertIn("demotion", explanation)
        serialized = json.dumps(explanation, ensure_ascii=False)
        self.assertNotIn("secret-error-text-never-expose", serialized)
        self.assertNotIn("secret-upstream-error", serialized)
        self.assertNotIn("secret-unknown-error", serialized)

    def test_quality_explanation_includes_degraded_reason_and_recovery_condition(self):
        record = quality.quality_explanation(self.conn, 1, now=NOW)
        self.assertIn("explanation", record)
        explanation = record["explanation"]
        self.assertIn("近24h失败率过高", explanation["demotion"]["reason"])
        self.assertIn("80%", explanation["recovery_condition"])
        self.assertIn("连续探测", explanation["recovery_condition"])
        self.assertEqual(explanation["recovery_thresholds"]["min_samples"], 10)

    def test_neutral_quality_is_explained_when_no_samples(self):
        empty = sqlite3.connect(":memory:")
        self.addCleanup(empty.close)
        empty.row_factory = sqlite3.Row
        payload = quality.neutral_quality(state="active")
        self.assertIn("explanation", payload)
        self.assertTrue(payload["explanation"]["neutral"])
        self.assertIn("中性值", payload["explanation"]["summary"])
        self.assertFalse(payload["explanation"]["has_effective_samples"])


class DegradedGuidanceUnitTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        ensure_schema(self.conn)
        self.conn.execute(
            """INSERT INTO hosting_accounts(
                   aid, owner, state, daily_budget_kind, daily_budget_value,
                   concurrency_limit, allow_self_use, image_daily_limit
               ) VALUES(1, 2, 'degraded', 'od', 100, 3, 0, 0)"""
        )

    def test_guidance_differs_by_reason(self):
        credential = degraded.recovery_guidance(
            self.conn, 1, reason="凭据失效：近24h 401/403 占比 0.6", state="degraded"
        )
        self.assertEqual(credential["code"], "reauthorize")
        self.assertIn("重新授权", credential["title"])
        self.assertTrue(credential["steps"])

        wait = degraded.recovery_guidance(
            self.conn, 1, reason="近24h失败率 0.6（failure_rate=0.6）", state="degraded"
        )
        self.assertEqual(wait["code"], "wait_observe")
        self.assertIn("等待观察", wait["title"])
        self.assertTrue(wait["wait_expected"])
        self.assertIn("恢复条件", "".join(wait["steps"]))

        ttft = degraded.recovery_guidance(
            self.conn, 1, reason="近24h TTFT中位数 20000ms", state="degraded"
        )
        self.assertEqual(ttft["code"], "wait_observe")

        balance = degraded.recovery_guidance(
            self.conn, 1, reason="余额长期为零", state="degraded"
        )
        self.assertEqual(balance["code"], "check_balance")

        admin = degraded.recovery_guidance(
            self.conn, 1, reason="管理员风控复核", state="degraded"
        )
        self.assertEqual(admin["code"], "contact_admin")

        unknown = degraded.recovery_guidance(
            self.conn, 1, reason="", state="degraded"
        )
        self.assertEqual(unknown["code"], "contact_admin")

    def test_non_degraded_account_has_no_recovery_guidance(self):
        result = degraded.recovery_guidance(self.conn, 1, state="active", reason="x")
        self.assertFalse(result["needed"])
        self.assertEqual(result["code"], "none")

    def test_guidance_uses_latest_degraded_transition_reason(self):
        self.conn.execute(
            """INSERT INTO hosting_transitions(
                   aid, from_state, to_state, actor, reason, created_at
               ) VALUES(1, 'active', 'degraded', 'system', '近24h失败率 0.6', '')"""
        )
        result = degraded.recovery_guidance(self.conn, 1)
        self.assertEqual(result["code"], "wait_observe")


class ReviewSlaUnitTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.conn.executescript(
            """
            CREATE TABLE hosting_accounts (
                aid INTEGER PRIMARY KEY, state TEXT, submitted_at TEXT,
                created_at TEXT, updated_at TEXT
            );
            CREATE TABLE accounts (
                id INTEGER PRIMARY KEY, pending_by INTEGER,
                created_at TEXT, updated_at TEXT
            );
            CREATE TABLE hosting_transitions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                aid INTEGER, from_state TEXT, to_state TEXT,
                actor TEXT, reason TEXT, created_at TEXT
            );
            """
        )

    def _pending(self, aid, submitted_at):
        self.conn.execute(
            "INSERT INTO hosting_accounts(aid, state, submitted_at, created_at, updated_at) "
            "VALUES(?, 'pending', ?, '', '')",
            (aid, submitted_at),
        )
        self.conn.execute(
            "INSERT INTO accounts(id, pending_by, created_at, updated_at) VALUES(?, 2, '', '')",
            (aid,),
        )

    def test_sla_aggregates_count_longest_average_median_and_overdue(self):
        self._pending(1, ts(NOW - timedelta(hours=1)))
        self._pending(2, ts(NOW - timedelta(hours=10)))
        self._pending(3, ts(NOW - timedelta(hours=30)))
        self._pending(4, ts(NOW - timedelta(hours=48)))
        result = sla.review_sla(self.conn, now=NOW)
        self.assertEqual(result["pending"], 4)
        self.assertEqual(result["pending_count"], 4)
        self.assertEqual(result["overdue"], 2)
        self.assertEqual(result["overdue_count"], 2)
        self.assertAlmostEqual(result["longest_wait_hours"], 48.0, places=4)
        self.assertAlmostEqual(result["average_wait_hours"], 22.25, places=4)
        self.assertAlmostEqual(result["median_wait_hours"], 20.0, places=4)
        self.assertEqual(result["buckets"]["under_1h"], 0)
        self.assertEqual(result["buckets"]["1h_to_6h"], 1)
        self.assertEqual(result["buckets"]["over_24h"], 2)
        self.assertEqual(result["oldest"]["aid"], 4)
        self.assertEqual(result["oldest_aid"], 4)
        # SLA payload must not include owner/account sensitive data.
        serialized = json.dumps(result, ensure_ascii=False)
        for forbidden in ("owner", "username", "email", "credential", "token"):
            self.assertNotIn(forbidden, serialized.lower())

    def test_sla_empty_and_missing_timestamps(self):
        empty = sla.review_sla(self.conn, now=NOW)
        self.assertEqual(empty["pending"], 0)
        self.assertEqual(empty["overdue"], 0)
        self.assertEqual(empty["longest_wait_seconds"], 0)
        self.assertEqual(empty["median_wait_seconds"], 0)
        self.assertIsNone(empty["oldest"])

        self.conn.execute(
            "INSERT INTO hosting_accounts(aid, state, submitted_at, created_at, updated_at) "
            "VALUES(9, 'pending', '', '', '')"
        )
        self.conn.execute(
            "INSERT INTO accounts(id, pending_by, created_at, updated_at) VALUES(9, 2, '', '')"
        )
        result = sla.review_sla(self.conn, now=NOW)
        self.assertEqual(result["pending"], 1)
        self.assertEqual(result["unknown_wait"], 1)
        self.assertEqual(result["overdue"], 0)
        self.assertEqual(result["buckets"]["unknown"], 1)

    def test_sla_supports_rows_scope_and_falls_back_to_account_created_at(self):
        self._pending(1, ts(NOW - timedelta(hours=30)))
        self.conn.execute(
            "INSERT INTO hosting_accounts(aid, state, submitted_at, created_at, updated_at) "
            "VALUES(2, 'pending', '', ?, '')",
            (ts(NOW - timedelta(hours=2)),),
        )
        self.conn.execute(
            "INSERT INTO accounts(id, pending_by, created_at, updated_at) VALUES(2, 2, ?, '')",
            (ts(NOW - timedelta(hours=2)),),
        )
        result = sla.review_sla(self.conn, now=NOW, rows=[{"aid": 2}])
        self.assertEqual(result["pending"], 1)
        self.assertEqual(result["oldest"]["aid"], 2)
        self.assertAlmostEqual(result["longest_wait_hours"], 2.0, places=2)
        # Old accounts.created_at fallback works when submitted_at is empty.
        missing_submitted = sla.review_sla(
            self.conn, now=NOW, aids=[2]
        )
        self.assertEqual(missing_submitted["pending"], 1)
        # Fallback did not use submitted_at because it is blank -> accounts.created_at.
        self.assertEqual(missing_submitted["unknown_wait"], 0)

    def test_sla_prefers_hosting_created_at_when_submitted_at_is_empty(self):
        created = ts(NOW - timedelta(hours=5))
        self.conn.execute(
            "INSERT INTO hosting_accounts(aid, state, submitted_at, created_at, updated_at) "
            "VALUES(1, 'pending', '', ?, ?)",
            (created, ts(NOW - timedelta(hours=2))),
        )
        self.conn.execute(
            "INSERT INTO accounts(id, pending_by, created_at, updated_at) "
            "VALUES(1, 2, ?, ?)",
            (ts(NOW - timedelta(hours=1)), ts(NOW - timedelta(minutes=30))),
        )
        details = sla.pending_wait_details(self.conn, [1], now=NOW)
        self.assertEqual(details[1]["submitted_at"], created)
        self.assertEqual(
            details[1]["submitted_source"], "hosting_accounts.created_at"
        )
        self.assertAlmostEqual(details[1]["wait_hours"], 5.0, places=4)

    def test_sla_falls_back_to_hosting_created_at_without_submitted_column(self):
        self.conn.executescript(
            """
            DROP TABLE hosting_accounts;
            CREATE TABLE hosting_accounts (
                aid INTEGER PRIMARY KEY, state TEXT,
                created_at TEXT, updated_at TEXT
            );
            """
        )
        created = ts(NOW - timedelta(hours=4))
        self.conn.execute(
            "INSERT INTO hosting_accounts(aid, state, created_at, updated_at) "
            "VALUES(1, 'pending', ?, ?)",
            (created, ts(NOW - timedelta(hours=1))),
        )
        self.conn.execute(
            "INSERT INTO accounts(id, pending_by, created_at, updated_at) "
            "VALUES(1, 2, ?, ?)",
            (ts(NOW - timedelta(hours=2)), ts(NOW - timedelta(minutes=30))),
        )
        details = sla.pending_wait_details(self.conn, [1], now=NOW)
        self.assertEqual(details[1]["submitted_at"], created)
        self.assertEqual(
            details[1]["submitted_source"], "hosting_accounts.created_at"
        )
        self.assertAlmostEqual(details[1]["wait_hours"], 4.0, places=4)
        result = sla.review_sla(self.conn, now=NOW)
        self.assertEqual(result["pending"], 1)
        self.assertAlmostEqual(result["longest_wait_hours"], 4.0, places=4)


class HostingInsightsApiTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.startPatch(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        db.init_db()
        notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.admin = {
            "id": 1,
            "username": "admin",
            "role": "superadmin",
            "permissions": ["accounts:read"],
        }
        self.owner = {
            "id": 2,
            "username": "owner",
            "role": "viewer",
            "permissions": ["accounts:read"],
        }
        self.other = {
            "id": 3,
            "username": "other",
            "role": "viewer",
            "permissions": ["accounts:read"],
        }
        with db.db() as c:
            for user in (self.admin, self.owner, self.other):
                c.execute(
                    "INSERT INTO users(id,username,role,permissions,password_hash,created_at,updated_at) "
                    "VALUES(?,?,?,?, '', '', '')",
                    (
                        user["id"],
                        user["username"],
                        user["role"],
                        json.dumps(user["permissions"]),
                    ),
                )
        sharing.save(dict(apps=["workbuddy"], fee=5, limit=0), self.admin)

    def startPatch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _client(self, user):
        token = auth.create_session(user["id"])
        return TestClient(main.app, headers={"authorization": "Bearer " + token})

    def _account(
        self,
        name,
        owner,
        *,
        state="active",
        kind="od",
        value=100,
        submitted_at=None,
        pending=False,
        email=None,
        credential=None,
    ):
        profile = {"uid": f"uid-{name}"}
        if email:
            profile["email"] = email
        aid = db.create_account(
            "workbuddy",
            name,
            credential or {"token": f"secret-{name}"},
            profile,
            applicant=owner,
        )
        with db.db() as c:
            c.execute("DELETE FROM hosting_drafts WHERE aid=?", (aid,))
            c.execute(
                """UPDATE hosting SET shared=1,owner=?,stopped=0,paused=0,percent=100
                   WHERE aid=?""",
                (owner["id"], aid),
            )
            c.execute(
                """UPDATE hosting_accounts
                      SET state=?, daily_budget_kind=?, daily_budget_value=?,
                          submitted_at=?
                    WHERE aid=?""",
                (state, kind, value, submitted_at, aid),
            )
            c.execute(
                "UPDATE accounts SET pending_by=? WHERE id=?",
                (owner["id"] if pending else None, aid),
            )
        return aid

    def _earn(self, aid, owner, log_id, *, income=10.0, state="available", now, available_at=None):
        with db.db() as c:
            ledger.record_earn(
                c,
                aid=aid,
                owner=owner,
                usage_log_id=log_id,
                charge_od=income / 0.95,
                fee_rate=5,
                fee_od=(income / 0.95) * 0.05,
                income_od=income,
                state=state,
                available_at=available_at or now,
                now=now,
            )

    def test_owner_earnings_embeds_forecast_and_advice_and_endpoints_are_owner_scoped(self):
        aid = self._account("mine", self.owner, value=100)
        self._account("other", self.other, value=200)
        now = db.now_str()
        self._earn(aid, self.owner["id"], 101, income=10.0, now=now)
        with db.db() as c:
            c.execute(
                """INSERT INTO hosting_daily_usage(aid, day, used_od, calls, tokens, images)
                   VALUES(?, ?, 90, 1, 0, 0)""",
                (aid, db.today_str()),
            )
        client = self._client(self.owner)
        res = client.get("/api/hosting/earnings")
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertIn("forecast", data)
        self.assertIn("budget_advice", data)
        self.assertEqual(data["forecast"], data["insights"]["forecast"])
        self.assertEqual(data["budget_advice"], data["budget_suggestion"])
        self.assertEqual(data["forecast"]["status"], "ok")
        serialized = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("secret-mine", serialized)
        self.assertNotIn("other", serialized.lower())

        forecast_res = client.get("/api/hosting/earnings/forecast?owner=3")
        self.assertEqual(forecast_res.status_code, 200, forecast_res.text)
        forecast_data = forecast_res.json()
        self.assertEqual(forecast_data["status"], "ok")
        self.assertIn("forecast", forecast_data)
        self.assertAlmostEqual(
            forecast_data["forecast"]["avg_daily_7d_od"],
            data["forecast"]["avg_daily_7d_od"],
            places=8,
        )

        advice_res = client.get("/api/hosting/earnings/advice")
        self.assertEqual(advice_res.status_code, 200, advice_res.text)
        self.assertIn("budget_advice", advice_res.json())
        alias_res = client.get("/api/hosting/earnings/budget-advice")
        self.assertEqual(alias_res.status_code, 200, alias_res.text)
        insights_res = client.get("/api/hosting/earnings/insights")
        self.assertEqual(insights_res.status_code, 200, insights_res.text)
        self.assertIn("forecast", insights_res.json())

    def test_quality_and_guidance_endpoints_enforce_owner_or_admin_access(self):
        aid = self._account("degraded-own", self.owner, state="degraded")
        now = db.now_str()
        with db.db() as c:
            c.execute(
                """INSERT INTO hosting_transitions(
                       aid, from_state, to_state, actor, reason, created_at
                   ) VALUES(?, 'active', 'degraded', 'system', '近24h失败率 0.6', ?)""",
                (aid, now),
            )
            c.execute(
                """INSERT INTO gateway_usage_logs(
                       account_id, status_code, error, ttft_ms, created_at
                   ) VALUES(?, 401, 'secret-error', 0, ?), (?, 200, '', 100, ?)""",
                (aid, now, aid, now),
            )

        owner_client = self._client(self.owner)
        own_quality = owner_client.get(f"/api/hosting/{aid}/quality")
        self.assertEqual(own_quality.status_code, 200, own_quality.text)
        quality_data = own_quality.json()
        self.assertIn("explanation", quality_data)
        self.assertIn("explanation", quality_data["quality"])
        self.assertIn("近24h失败率", quality_data["explanation"]["demotion"]["reason"])
        self.assertNotIn("secret-error", own_quality.text)

        own_guidance = owner_client.get(f"/api/hosting/{aid}/guidance")
        self.assertEqual(own_guidance.status_code, 200, own_guidance.text)
        self.assertEqual(own_guidance.json()["code"], "wait_observe")
        self.assertIn("recovery_guidance", own_guidance.json())

        other_client = self._client(self.other)
        other_quality = other_client.get(f"/api/hosting/{aid}/quality")
        self.assertEqual(other_quality.status_code, 404)
        other_guidance = other_client.get(f"/api/hosting/{aid}/guidance")
        self.assertEqual(other_guidance.status_code, 404)

        admin_client = self._client(self.admin)
        admin_quality = admin_client.get(f"/api/hosting/{aid}/quality")
        self.assertEqual(admin_quality.status_code, 200, admin_quality.text)

    def test_overview_exposes_explanation_guidance_for_owner_and_admin(self):
        aid = self._account(
            "degraded-overview", self.owner, state="degraded", email="hidden@example.com"
        )
        now = db.now_str()
        with db.db() as c:
            c.execute(
                """INSERT INTO hosting_transitions(
                       aid, from_state, to_state, actor, reason, created_at
                   ) VALUES(?, 'active', 'degraded', 'system', '近24h失败率 0.6', ?)""",
                (aid, now),
            )
        owner_payload = sharing.overview(user=self.owner)
        row = next(a for a in owner_payload["accounts"] if a["aid"] == aid)
        self.assertIn("explanation", row["quality"])
        self.assertIn("近24h失败率", row["quality"]["explanation"]["demotion"]["reason"])
        self.assertIn("recovery_guidance", row)
        self.assertEqual(row["recovery_guidance"]["code"], "wait_observe")
        self.assertEqual(owner_payload["queues"]["degraded"][0]["recovery_guidance"]["code"], "wait_observe")
        self.assertNotIn("hidden@example.com", json.dumps(owner_payload, ensure_ascii=False))

        admin_payload = sharing.overview(manage=True, user=self.admin)
        admin_row = next(a for a in admin_payload["accounts"] if a["aid"] == aid)
        self.assertIn("explanation", admin_row["quality"])
        self.assertIn("recovery_guidance", admin_row)
        self.assertNotIn("hidden@example.com", json.dumps(admin_payload, ensure_ascii=False))

    def test_manage_sla_summary_and_endpoint_permissions(self):
        submitted_old = ts(db.now_cn() - timedelta(hours=30))
        submitted_new = ts(db.now_cn() - timedelta(hours=2))
        aid_old = self._account(
            "pending-old", self.owner, state="pending", pending=True,
            submitted_at=submitted_old, email="pending-old@example.com",
        )
        aid_new = self._account(
            "pending-new", self.other, state="pending", pending=True,
            submitted_at=submitted_new, email="pending-new@example.com",
        )
        # Draft accounts must not count in the pending SLA.
        self._account("draft", self.owner, state="draft", pending=True)
        with db.db() as c:
            c.execute("UPDATE accounts SET pending_by=NULL WHERE id=(SELECT aid FROM hosting_accounts WHERE state='draft')")

        admin_client = self._client(self.admin)
        res = admin_client.get("/api/hosting?manage=true")
        self.assertEqual(res.status_code, 200, res.text)
        payload = res.json()
        sla_data = payload["summary"]["review_sla"]
        self.assertEqual(sla_data, payload["summary"]["sla"])
        self.assertEqual(sla_data["pending"], 2)
        self.assertEqual(sla_data["overdue"], 1)
        self.assertGreater(sla_data["longest_wait_hours"], 29)
        self.assertIn(sla_data["oldest_aid"], (aid_old, aid_new))
        pending_items = {item["aid"]: item for item in payload["queues"]["pending"]}
        self.assertTrue(pending_items[aid_old]["overdue"])
        self.assertIsNotNone(pending_items[aid_old]["wait_seconds"])
        self.assertFalse(pending_items[aid_new]["overdue"])

        owner_payload = self._client(self.owner).get("/api/hosting").json()
        self.assertNotIn("review_sla", owner_payload["summary"])
        self.assertNotIn("sla", owner_payload["summary"])

        owner_sla = self._client(self.owner).get("/api/hosting/review-sla")
        self.assertEqual(owner_sla.status_code, 403, owner_sla.text)
        admin_sla = admin_client.get("/api/hosting/review-sla")
        self.assertEqual(admin_sla.status_code, 200, admin_sla.text)
        admin_sla_data = admin_sla.json()
        self.assertEqual(admin_sla_data["pending"], 2)
        self.assertEqual(admin_sla_data["overdue"], 1)
        alias_sla = admin_client.get("/api/hosting/queue-sla")
        self.assertEqual(alias_sla.status_code, 200, alias_sla.text)
        for sensitive in (
            "pending-old@example.com",
            "pending-new@example.com",
            "secret-pending-old",
            "secret-pending-new",
            "owner",
            "other",
        ):
            self.assertNotIn(sensitive, json.dumps(admin_sla_data, ensure_ascii=False))

    def test_no_data_owner_endpoints_return_explicit_no_data(self):
        client = self._client(self.owner)
        res = client.get("/api/hosting/earnings")
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertEqual(data["forecast"]["status"], "no_data")
        self.assertEqual(data["budget_advice"]["action"], "no_data")
        forecast_res = client.get("/api/hosting/earnings/forecast")
        self.assertEqual(forecast_res.status_code, 200, forecast_res.text)
        self.assertEqual(forecast_res.json()["status"], "no_data")


if __name__ == "__main__":
    unittest.main()
