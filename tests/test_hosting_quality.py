"""Quality score calculation, routing weight integration, and owner API."""

import sqlite3
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app import db, gateway_db, gateway_router, notices, platform_db, pricing, sharing
from app.hosting import budget as hosting_budget
from app.hosting.quality import classify_usage, quality_score, quality_scores

TZ = ZoneInfo("Asia/Shanghai")


def epoch(year, month, day, hour=0, minute=0, second=0):
    return int(datetime(year, month, day, hour, minute, second, tzinfo=TZ).timestamp())


NOW = epoch(2026, 1, 1, 10, 0, 0)
NOW_TEXT = datetime.fromtimestamp(NOW, TZ).strftime("%Y-%m-%d %H:%M:%S")


def ts(epoch_value):
    return datetime.fromtimestamp(epoch_value, TZ).strftime("%Y-%m-%d %H:%M:%S")


class HostingQualityScoreTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        from app.hosting import ensure_schema

        ensure_schema(self.conn)
        self.conn.execute(
            """CREATE TABLE gateway_usage_logs (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   account_id INTEGER,
                   status_code INTEGER,
                   error TEXT NOT NULL DEFAULT '',
                   ttft_ms INTEGER,
                   created_at TEXT NOT NULL
               )"""
        )

    def _add_account(
        self,
        aid,
        *,
        state="active",
        kind="od",
        value=100,
        concurrency=3,
    ):
        self.conn.execute(
            """INSERT INTO hosting_accounts(
                   aid, owner, state, daily_budget_kind, daily_budget_value,
                   concurrency_limit, allow_self_use, image_daily_limit
               ) VALUES (?, 1001, ?, ?, ?, ?, 0, 0)""",
            (aid, state, kind, value, concurrency),
        )
        return aid

    def _log(self, aid, status, ttft, created_at, error=""):
        self.conn.execute(
            """INSERT INTO gateway_usage_logs(
                   account_id, status_code, error, ttft_ms, created_at
               ) VALUES (?, ?, ?, ?, ?)""",
            (aid, status, error, ttft, created_at),
        )

    def _hold(self, request_id, aid, amount, expires_at):
        self.conn.execute(
            """INSERT INTO hosting_budget_holds(
                   request_id, aid, amount_od, expires_at
               ) VALUES (?, ?, ?, ?)""",
            (request_id, aid, amount, expires_at),
        )

    def _usage(self, aid, day, used_od):
        self.conn.execute(
            """INSERT INTO hosting_daily_usage(
                   aid, day, used_od, calls, tokens, images
               ) VALUES (?, ?, ?, 1, 0, 0)""",
            (aid, day, used_od),
        )

    def test_no_samples_is_neutral_and_does_not_punish_new_account(self):
        self._add_account(1, value=100)
        self._usage(1, "2026-01-01", 99)
        self._hold("busy", 1, 1, NOW + 60)
        q = quality_score(self.conn, 1, now=NOW)
        self.assertEqual(q["score"], 70.0)
        self.assertEqual(q["samples"], 0)
        self.assertEqual(q["selected_24h"], 0)
        self.assertIsNone(q["success_rate"])
        self.assertIsNone(q["ttft_median_ms"])
        self.assertIn("components", q)
        self.assertEqual(q["in_flight"], 1)
        self.assertEqual(q["concurrency_limit"], 3)

    def test_success_rate_uses_24h_shanghai_window_and_200_299(self):
        self._add_account(1, value=100)
        self._log(1, 200, 100, ts(NOW - 3600))
        self._log(1, 201, 100, ts(NOW - 7200))
        self._log(1, 299, 100, ts(NOW - 10800))
        self._log(1, 429, 100, ts(NOW - 14400))
        # Outside the 24h window must not count.
        self._log(1, 500, 100, ts(NOW - 25 * 3600))
        q = quality_score(self.conn, 1, now=NOW)
        self.assertEqual(q["samples"], 4)
        self.assertEqual(q["selected_24h"], 4)
        # 429 without attribution text is an unknown failure at half weight:
        # 3 / (3 + 0.5) = 0.857143.
        self.assertAlmostEqual(q["success_rate"], 3 / 3.5, places=6)
        self.assertEqual(q["unknown_faults_24h"], 1)
        self.assertEqual(q["attributed_samples"], 3.5)
        self.assertGreaterEqual(q["score"], 0.0)
        self.assertLessEqual(q["score"], 100.0)

    def test_ttft_median_only_successful_positive_samples(self):
        self._add_account(1, value=100)
        self._log(1, 200, 100, ts(NOW - 600))
        self._log(1, 200, 300, ts(NOW - 500))
        self._log(1, 200, 500, ts(NOW - 400))
        self._log(1, 200, 0, ts(NOW - 300))
        self._log(1, 500, 9999, ts(NOW - 200))
        q = quality_score(self.conn, 1, now=NOW)
        self.assertEqual(q["ttft_median_ms"], 300.0)
        self.assertEqual(q["samples"], 5)
        # The 500 is attributed to upstream, so it is excluded from the
        # effective success rate denominator.
        self.assertAlmostEqual(q["success_rate"], 1.0, places=6)
        self.assertEqual(q["upstream_faults_24h"], 1)
        self.assertEqual(q["attributed_samples"], 4.0)

    def test_budget_remaining_ratio_and_legacy_none(self):
        self._add_account(1, value=100)
        self._usage(1, "2026-01-01", 40)
        self._hold("reserved", 1, 10, NOW + 60)
        self._hold("expired", 1, 30, NOW - 1)
        self._log(1, 200, 100, ts(NOW - 10))
        q = quality_score(self.conn, 1, now=NOW)
        self.assertAlmostEqual(q["budget_remaining_ratio"], 0.5, places=6)

        tokens = self._add_account(2, kind="tokens", value=100)
        self.assertIsNone(
            quality_score(self.conn, tokens, now=NOW)["budget_remaining_ratio"]
        )
        self._add_account(3, value=0)
        self.assertIsNone(quality_score(self.conn, 3, now=NOW)["budget_remaining_ratio"])
        # Legacy account without a hosting_accounts row stays neutral on budget.
        legacy = quality_score(self.conn, 999, now=NOW)
        self.assertIsNone(legacy["budget_remaining_ratio"])
        self.assertEqual(legacy["score"], 70.0)

    def test_concurrency_in_flight_excludes_expired_holds(self):
        self._add_account(1, value=100, concurrency=4)
        self._hold("live", 1, 1, NOW + 60)
        self._hold("expired", 1, 1, NOW - 1)
        self._log(1, 200, 100, ts(NOW - 10))
        q = quality_score(self.conn, 1, now=NOW)
        self.assertEqual(q["in_flight"], 1)
        self.assertEqual(q["concurrency_limit"], 4)
        self.assertAlmostEqual(q["components"]["concurrency"]["value"], 0.25, places=6)
        self.assertAlmostEqual(
            q["components"]["concurrency"]["component"], 0.75, places=6
        )

    def test_missing_tables_return_neutral_without_raising(self):
        empty = sqlite3.connect(":memory:")
        self.addCleanup(empty.close)
        q = quality_score(empty, 1, now=NOW)
        self.assertEqual(q["score"], 70.0)
        self.assertEqual(q["samples"], 0)
        self.assertEqual(q["selected_24h"], 0)
        batch = quality_scores(empty, [1, 2], now=NOW)
        self.assertEqual(set(batch), {1, 2})
        self.assertEqual(batch[1]["score"], 70.0)

    def test_batch_quality_scores_aggregates_usage_in_single_pass(self):
        self._add_account(1, value=100)
        self._add_account(2, value=100)
        self._log(1, 200, 100, ts(NOW - 10))
        self._log(2, 500, 0, ts(NOW - 10))
        executed = []
        self.conn.set_trace_callback(executed.append)
        try:
            result = quality_scores(self.conn, [1, 2], now=NOW)
        finally:
            self.conn.set_trace_callback(None)
        self.assertEqual(set(result), {1, 2})
        self.assertAlmostEqual(result[1]["success_rate"], 1.0, places=6)
        # Account 2 only has an upstream 500, so it has no effective samples.
        self.assertIsNone(result[2]["success_rate"])
        self.assertEqual(result[2]["upstream_faults_24h"], 1)
        self.assertEqual(result[2]["attributed_samples"], 0.0)
        self.assertEqual(result[2]["score"], 70.0)
        self.assertEqual(result[1]["ttft_median_ms"], 100.0)
        log_queries = [
            sql for sql in executed
            if "gateway_usage_logs" in sql and "SELECT account_id" in sql
        ]
        self.assertLessEqual(len(log_queries), 2)
        self.assertEqual(
            quality_score(self.conn, 1, now=NOW)["score"],
            result[1]["score"],
        )

    def test_classify_usage_attribution_keywords(self):
        cases = [
            (200, "", "success"),
            (204, "upstream error", "success"),
            (401, "", "owner"),
            (403, "", "owner"),
            (400, "invalid_api_key", "owner"),
            (400, "Token Expired", "owner"),
            (400, "authentication failed", "owner"),
            (400, "凭据失效", "owner"),
            (400, "登录失效", "owner"),
            (400, "账号被封", "owner"),
            (400, "账号禁用", "owner"),
            (500, "invalid api key", "owner"),
            (429, "账号限流", "owner"),
            (429, "额度不足", "owner"),
            (429, "insufficient_quota", "owner"),
            (500, "", "upstream"),
            (502, "", "upstream"),
            (503, "", "upstream"),
            (504, "", "upstream"),
            (400, "request timed out", "upstream"),
            (400, "连接超时", "upstream"),
            (400, "upstream error", "upstream"),
            (400, "上游故障", "upstream"),
            (400, "Service Unavailable", "upstream"),
            (429, "upstream rate limit", "upstream"),
            (429, "上游限流", "upstream"),
            (504, "timeout", "upstream"),
            (400, "", "unknown"),
            (404, "", "unknown"),
            (429, "", "unknown"),
            (429, "rate limit exceeded", "unknown"),
            (None, "", "unknown"),
        ]
        for status, error, expected in cases:
            with self.subTest(status=status, error=error):
                self.assertEqual(classify_usage(status, error), expected)

    def test_pure_upstream_5xx_timeout_is_neutral_and_not_penalized(self):
        self._add_account(1, value=100)
        upstream_logs = [
            (500, ""),
            (502, ""),
            (503, ""),
            (504, ""),
            (400, "request timeout"),
            (400, "连接超时"),
            (400, "upstream error"),
            (400, "上游故障"),
            (400, "服务不可用"),
            (429, "upstream rate limit"),
        ]
        for index, (status, error) in enumerate(upstream_logs):
            self._log(
                1, status, 0, ts(NOW - 60 - index), error=error
            )
        q = quality_score(self.conn, 1, now=NOW)
        self.assertEqual(q["samples"], len(upstream_logs))
        self.assertEqual(q["owner_faults_24h"], 0)
        self.assertEqual(q["upstream_faults_24h"], len(upstream_logs))
        self.assertEqual(q["unknown_faults_24h"], 0)
        self.assertEqual(q["attributed_samples"], 0.0)
        self.assertIsNone(q["success_rate"])
        self.assertEqual(q["score"], 70.0)

        # Mixed successes + upstream faults: upstream logs do not dilute the
        # success rate or lower the score compared with the same successes.
        self._add_account(2, value=100)
        for index in range(4):
            self._log(2, 200, 100, ts(NOW - 60 - index))
        baseline = quality_score(self.conn, 2, now=NOW)
        for index in range(6):
            self._log(2, 503, 0, ts(NOW - 120 - index))
        mixed = quality_score(self.conn, 2, now=NOW)
        self.assertEqual(mixed["samples"], 10)
        self.assertEqual(mixed["upstream_faults_24h"], 6)
        self.assertEqual(mixed["attributed_samples"], 4.0)
        self.assertAlmostEqual(mixed["success_rate"], 1.0, places=6)
        self.assertEqual(mixed["score"], baseline["score"])

    def test_owner_401_403_lowers_score_and_counts_owner(self):
        self._add_account(1, value=100)
        for index in range(15):
            status = 401 if index % 2 == 0 else 403
            self._log(1, status, 0, ts(NOW - 60 - index))
        for index in range(5):
            self._log(1, 200, 100, ts(NOW - 120 - index))
        q = quality_score(self.conn, 1, now=NOW)
        self.assertEqual(q["samples"], 20)
        self.assertEqual(q["owner_faults_24h"], 15)
        self.assertEqual(q["upstream_faults_24h"], 0)
        self.assertEqual(q["attributed_samples"], 20.0)
        self.assertAlmostEqual(q["success_rate"], 0.25, places=6)
        self.assertLess(q["score"], 70.0)

    def test_unknown_failures_count_half_weight(self):
        self._add_account(1, value=100)
        self._log(1, 200, 100, ts(NOW - 60))
        self._log(1, 400, 100, ts(NOW - 120))
        self._log(1, 404, 100, ts(NOW - 180))
        self._log(1, 429, 100, ts(NOW - 240))
        q = quality_score(self.conn, 1, now=NOW)
        self.assertEqual(q["samples"], 4)
        self.assertEqual(q["owner_faults_24h"], 0)
        self.assertEqual(q["upstream_faults_24h"], 0)
        self.assertEqual(q["unknown_faults_24h"], 3)
        self.assertEqual(q["attributed_samples"], 2.5)
        self.assertAlmostEqual(q["success_rate"], 0.4, places=6)

    def test_mixed_scenario_effective_success_rate(self):
        self._add_account(1, value=100)
        for index in range(6):
            self._log(1, 200, 100, ts(NOW - 60 - index))
        for index in range(2):
            self._log(1, 401, 0, ts(NOW - 70 - index))
        for index in range(4):
            self._log(1, 404, 0, ts(NOW - 80 - index))
        for index in range(8):
            self._log(1, 503, 0, ts(NOW - 90 - index))
        q = quality_score(self.conn, 1, now=NOW)
        self.assertEqual(q["samples"], 20)
        self.assertEqual(q["selected_24h"], 20)
        self.assertEqual(q["owner_faults_24h"], 2)
        self.assertEqual(q["unknown_faults_24h"], 4)
        self.assertEqual(q["upstream_faults_24h"], 8)
        # 6 / (6 owner 2 + 0.5*4 unknown) = 6 / 10 = 0.6
        self.assertEqual(q["attributed_samples"], 10.0)
        self.assertAlmostEqual(q["success_rate"], 0.6, places=6)

    def test_429_owner_vs_upstream_attribution(self):
        self._add_account(1, value=100)
        self._log(1, 200, 100, ts(NOW - 60))
        for index in range(4):
            self._log(
                1,
                429,
                100,
                ts(NOW - 70 - index),
                error="账号限流" if index < 2 else "额度不足",
            )
        for index in range(2):
            self._log(
                1,
                429,
                100,
                ts(NOW - 80 - index),
                error="upstream rate limit",
            )
        self._log(1, 429, 100, ts(NOW - 90), error="rate limit exceeded")
        q = quality_score(self.conn, 1, now=NOW)
        self.assertEqual(q["owner_faults_24h"], 4)
        self.assertEqual(q["upstream_faults_24h"], 2)
        self.assertEqual(q["unknown_faults_24h"], 1)
        self.assertEqual(q["attributed_samples"], 5.5)
        self.assertAlmostEqual(q["success_rate"], 1 / 5.5, places=6)

    def test_credential_error_text_non_401_403_counts_owner(self):
        self._add_account(1, value=100)
        for index in range(5):
            self._log(
                1,
                400,
                100,
                ts(NOW - 60 - index),
                error="invalid api key",
            )
        for index in range(5):
            self._log(
                1,
                500,
                100,
                ts(NOW - 70 - index),
                error="token expired",
            )
        q = quality_score(self.conn, 1, now=NOW)
        self.assertEqual(q["samples"], 10)
        self.assertEqual(q["owner_faults_24h"], 10)
        self.assertEqual(q["upstream_faults_24h"], 0)
        self.assertEqual(q["attributed_samples"], 10.0)
        self.assertAlmostEqual(q["success_rate"], 0.0, places=6)

    def test_legacy_missing_error_column_falls_back_without_raising(self):
        legacy = sqlite3.connect(":memory:")
        legacy.row_factory = sqlite3.Row
        self.addCleanup(legacy.close)
        from app.hosting import ensure_schema

        ensure_schema(legacy)
        legacy.execute(
            """CREATE TABLE gateway_usage_logs (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   account_id INTEGER,
                   status_code INTEGER,
                   ttft_ms INTEGER,
                   created_at TEXT NOT NULL
               )"""
        )
        legacy.execute(
            """INSERT INTO hosting_accounts(
                   aid, owner, state, daily_budget_kind, daily_budget_value,
                   concurrency_limit, allow_self_use, image_daily_limit
               ) VALUES (1, 1001, 'active', 'od', 100, 3, 0, 0)"""
        )
        legacy.execute(
            """INSERT INTO gateway_usage_logs(
                   account_id, status_code, ttft_ms, created_at
               ) VALUES (1, 200, 100, ?), (1, 500, 100, ?)""",
            (ts(NOW - 60), ts(NOW - 120)),
        )
        q = quality_score(legacy, 1, now=NOW)
        self.assertEqual(q["samples"], 2)
        # Legacy fallback keeps the original raw 2xx/all-logs behavior.
        self.assertAlmostEqual(q["success_rate"], 0.5, places=6)
        self.assertEqual(q["owner_faults_24h"], 1)
        self.assertEqual(q["upstream_faults_24h"], 0)
        self.assertEqual(q["attributed_samples"], 2.0)


class HostingQualityIntegrationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.startPatch(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        db.init_db()
        notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.admin = dict(id=1, username="admin", role="superadmin")
        self.owner = dict(id=2, username="owner", role="viewer", permissions=["accounts:read"])
        self.caller = dict(id=3, username="caller", role="viewer", permissions=["accounts:read"])
        with db.db() as c:
            for user in (self.admin, self.owner, self.caller):
                c.execute(
                    "INSERT INTO users(id,username,role,password_hash,created_at,updated_at) "
                    "VALUES(:id,:username,:role,'','','')",
                    user,
                )
        sharing.save(dict(apps=["workbuddy"], fee=5, limit=0), self.admin)
        self.startPatch(
            patch.object(pricing, "_account_cached_models_map", return_value={})
        )
        self.startPatch(patch.object(pricing, "resolve_model_price", return_value={}))

    def startPatch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _add_hosted_account(
        self,
        name,
        *,
        owner=None,
        state="active",
        value=100.0,
        concurrency=3,
    ):
        owner = owner or self.owner
        aid = db.create_account(
            "workbuddy", name, {}, {"uid": f"uid-{name}"}, applicant=owner
        )
        with db.db() as c:
            c.execute("DELETE FROM hosting_drafts WHERE aid=?", (aid,))
            c.execute("UPDATE accounts SET pending_by=NULL WHERE id=?", (aid,))
            c.execute(
                """UPDATE hosting SET shared=1, owner=?, stopped=0, paused=0,
                          percent=100, total=100 WHERE aid=?""",
                (owner["id"], aid),
            )
            c.execute(
                """UPDATE hosting_accounts
                      SET state=?, daily_budget_kind='od', daily_budget_value=?,
                          concurrency_limit=?
                    WHERE aid=?""",
                (state, value, concurrency, aid),
            )
        return aid

    def _add_legacy_account(self, name, *, owner=None):
        owner = owner or self.owner
        aid = db.create_account(
            "workbuddy", name, {}, {"uid": f"legacy-{name}"}, applicant=owner
        )
        with db.db() as c:
            c.execute("DELETE FROM hosting_drafts WHERE aid=?", (aid,))
            c.execute("UPDATE accounts SET pending_by=NULL WHERE id=?", (aid,))
            c.execute(
                """UPDATE hosting SET shared=1, owner=?, stopped=0, paused=0,
                          percent=100, total=100 WHERE aid=?""",
                (owner["id"], aid),
            )
            c.execute("DELETE FROM hosting_accounts WHERE aid=?", (aid,))
        return aid

    def _log(self, aid, status, ttft=100, created_at=None, error=""):
        with db.db() as c:
            c.execute(
                """INSERT INTO gateway_usage_logs(
                       account_id, status_code, error, ttft_ms, created_at
                   ) VALUES (?, ?, ?, ?, ?)""",
                (aid, status, error, ttft, created_at or db.now_str()),
            )

    def test_candidates_attach_quality_without_hard_filtering_low_score(self):
        high = self._add_hosted_account("high")
        low = self._add_hosted_account("low")
        legacy = self._add_legacy_account("legacy")
        for _ in range(4):
            self._log(high, 200, 100)
            self._log(low, 401, 100)
        result = sharing.candidates(
            [dict(account_id=high), dict(account_id=low), dict(account_id=legacy)],
            self.caller["id"],
        )
        by_id = {m["account_id"]: m for m in result}
        # Low quality is still a candidate: quality is weight-only, not a filter.
        self.assertEqual(set(by_id), {high, low, legacy})
        self.assertIn("_quality_score", by_id[high])
        self.assertIn("_quality", by_id[high])
        self.assertIn("_quality_score", by_id[low])
        self.assertGreater(by_id[high]["_quality_score"], by_id[low]["_quality_score"])
        self.assertEqual(by_id[high]["_quality_score"], by_id[high]["_quality"]["score"])
        self.assertNotIn("_quality_score", by_id[legacy])
        self.assertNotIn("_quality", by_id[legacy])

    def test_degraded_remains_candidate_but_weight_is_lower(self):
        active = self._add_hosted_account("active-acct", state="active")
        degraded = self._add_hosted_account("degraded-acct", state="degraded")
        for aid in (active, degraded):
            for _ in range(3):
                self._log(aid, 200, 100)
        members = [
            dict(
                account_id=aid,
                app="workbuddy",
                weight=100,
                priority=1,
                enabled=True,
                model_routes={"model": "original"},
            )
            for aid in (active, degraded)
        ]
        self.startPatch(
            patch.object(
                gateway_db, "get_group", return_value=dict(
                    enabled=True, strategy="smart", members=members
                )
            )
        )
        self.startPatch(
            patch.object(
                db, "load_settings", return_value={"gateway": {"max_failover_attempts": 3}}
            )
        )
        self.startPatch(
            patch.object(gateway_router, "health_tracker", gateway_router.HealthTracker())
        )
        result = gateway_router.select_candidates(
            1, model="model", caller=self.caller["id"]
        )
        by_id = {m["account_id"]: m for m in result}
        self.assertIn(active, by_id)
        self.assertIn(degraded, by_id)
        self.assertEqual(by_id[degraded]["_quality"]["state"], "degraded")
        self.assertLess(
            by_id[degraded]["_quality_factor"],
            by_id[active]["_quality_factor"],
        )
        self.assertLess(by_id[degraded]["weight"], by_id[active]["weight"])
        self.assertAlmostEqual(
            by_id[degraded]["_quality_factor"],
            by_id[active]["_quality_factor"] * 0.3,
            places=6,
        )
        self.assertEqual([m["account_id"] for m in result][0], active)

    def test_overview_and_manage_include_quality_and_failure_is_best_effort(self):
        aid = self._add_hosted_account("owner-acct")
        self._log(aid, 200, 120)
        self._log(aid, 200, 180)

        accounts = sharing.overview(user=self.owner)["accounts"]
        row = next(a for a in accounts if a["aid"] == aid)
        quality = row["quality"]
        for key in ("score", "success_rate", "selected_24h", "ttft_median_ms"):
            self.assertIn(key, quality)
        self.assertAlmostEqual(quality["success_rate"], 1.0, places=6)
        self.assertEqual(quality["selected_24h"], 2)
        self.assertEqual(quality["ttft_median_ms"], 150.0)
        self.assertGreater(quality["score"], 70.0)

        managed = sharing.overview(manage=True, user=self.admin)["accounts"]
        managed_row = next(a for a in managed if a["aid"] == aid)
        for key in ("score", "success_rate", "selected_24h", "ttft_median_ms"):
            self.assertIn(key, managed_row["quality"])
        self.assertEqual(managed_row["quality"]["selected_24h"], 2)

        with patch(
            "app.hosting.quality.quality_scores", side_effect=RuntimeError("boom")
        ):
            fallback = sharing.overview(user=self.owner)
            fallback_manage = sharing.overview(manage=True, user=self.admin)
        for payload in (fallback, fallback_manage):
            row = next(a for a in payload["accounts"] if a["aid"] == aid)
            self.assertEqual(row["quality"]["score"], 70.0)
            self.assertIn("success_rate", row["quality"])
            self.assertIn("selected_24h", row["quality"])
            self.assertIn("ttft_median_ms", row["quality"])


if __name__ == "__main__":
    unittest.main()
