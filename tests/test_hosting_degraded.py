"""Automatic degraded demotion/recovery and review flags (phase-three task 2)."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app import db, gateway_db, notices, platform_db, scheduler, sharing
from app.hosting import degraded
from app.hosting.degraded import (
    DEFAULT_THRESHOLDS,
    evaluate_account,
    evaluate_all,
    normalize_thresholds,
    review_flags,
)

TZ = ZoneInfo("Asia/Shanghai")


def epoch(year, month, day, hour=10, minute=0, second=0):
    return int(datetime(year, month, day, hour, minute, second, tzinfo=TZ).timestamp())


NOW = epoch(2026, 1, 1, 10, 0, 0)


def ts(epoch_value):
    return datetime.fromtimestamp(epoch_value, TZ).strftime("%Y-%m-%d %H:%M:%S")


class DegradedUnitTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        from app.hosting import ensure_schema

        ensure_schema(self.conn)
        self.conn.executescript(
            """
            CREATE TABLE gateway_usage_logs (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              account_id INTEGER,
              status_code INTEGER,
              error TEXT NOT NULL DEFAULT '',
              ttft_ms INTEGER,
              created_at TEXT NOT NULL
            );
            CREATE TABLE runs (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              account_id INTEGER,
              kind TEXT,
              status TEXT,
              created_at TEXT DEFAULT ''
            );
            CREATE TABLE notices (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              recipient INTEGER,
              kind TEXT NOT NULL,
              title TEXT NOT NULL,
              body TEXT NOT NULL,
              created INTEGER
            );
            CREATE TABLE users (
              id INTEGER PRIMARY KEY,
              role TEXT,
              enabled INTEGER DEFAULT 1
            );
            """
        )
        self.conn.execute(
            "INSERT INTO users(id, role, enabled) VALUES(1, 'superadmin', 1)"
        )
        self.conn.execute(
            "INSERT INTO users(id, role, enabled) VALUES(10, 'viewer', 1)"
        )

    def _account(self, aid, *, state="active", owner=10):
        self.conn.execute(
            """INSERT INTO hosting_accounts(
                   aid, owner, state, daily_budget_kind, daily_budget_value,
                   concurrency_limit, allow_self_use, image_daily_limit,
                   created_at, updated_at
               ) VALUES (?, ?, ?, 'od', 100, 3, 0, 0, '', '')""",
            (aid, owner, state),
        )
        return aid

    def _log(self, aid, status, ttft=100, at=None, error=""):
        self.conn.execute(
            """INSERT INTO gateway_usage_logs(
                   account_id, status_code, error, ttft_ms, created_at
               ) VALUES (?, ?, ?, ?, ?)""",
            (aid, status, error, ttft, ts(at if at is not None else NOW - 60)),
        )

    def _probe(self, aid, status, at=""):
        self.conn.execute(
            "INSERT INTO runs(account_id, kind, status, created_at) VALUES(?, 'chat', ?, ?)",
            (aid, status, at),
        )

    def _snapshot(self, aid, amount, captured_at):
        self.conn.execute(
            """INSERT INTO hosting_quota_snapshots(
                   aid, captured_at, kind, amount, unit, raw_json
               ) VALUES (?, ?, 'amount', ?, '余额', '{}')""",
            (aid, ts(captured_at) if isinstance(captured_at, int) else captured_at, amount),
        )

    def _state(self, aid):
        row = self.conn.execute(
            "SELECT state FROM hosting_accounts WHERE aid=?", (aid,)
        ).fetchone()
        return row[0] if row else None

    def _transitions(self, aid):
        return [
            tuple(row)
            for row in self.conn.execute(
                """SELECT from_state, to_state, actor, reason, created_at
                     FROM hosting_transitions WHERE aid=? ORDER BY id""",
                (aid,),
            )
        ]

    def _notices(self, recipient=None):
        if recipient is None:
            rows = self.conn.execute(
                "SELECT recipient, kind, title, body, created FROM notices ORDER BY id"
            ).fetchall()
        else:
            rows = self.conn.execute(
                """SELECT recipient, kind, title, body, created FROM notices
                    WHERE recipient=? ORDER BY id""",
                (recipient,),
            ).fetchall()
        return [tuple(row) for row in rows]

    def test_insufficient_samples_does_not_degrade(self):
        self._account(1)
        for _ in range(5):
            self._log(1, 401, 100)
        result = evaluate_account(self.conn, 1, now=NOW)
        self.assertEqual(result["action"], "none")
        self.assertEqual(result["reasons"], [])
        self.assertEqual(result["metrics"]["samples"], 5)
        self.assertEqual(evaluate_all(self.conn, now=NOW), [])
        self.assertEqual(self._state(1), "active")
        self.assertEqual(self._transitions(1), [])
        self.assertEqual(self._notices(), [])

    def test_failure_rate_degrades_with_audit_and_owner_notice(self):
        self._account(1)
        for _ in range(12):
            self._log(1, 400, 100, error="账号被封")
        for _ in range(8):
            self._log(1, 200, 100)
        result = evaluate_account(self.conn, 1, now=NOW)
        self.assertEqual(result["action"], "degrade")
        self.assertAlmostEqual(result["metrics"]["failure_rate"], 0.6, places=6)
        self.assertTrue(any("失败率" in reason for reason in result["reasons"]))

        changes = evaluate_all(self.conn, now=NOW)
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["aid"], 1)
        self.assertEqual(changes[0]["action"], "degrade")
        self.assertEqual(changes[0]["from_state"], "active")
        self.assertEqual(changes[0]["to_state"], "degraded")
        self.assertEqual(self._state(1), "degraded")
        transitions = self._transitions(1)
        self.assertEqual(len(transitions), 1)
        from_state, to_state, actor, reason, created_at = transitions[0]
        self.assertEqual((from_state, to_state, actor), ("active", "degraded", "system"))
        self.assertIn("失败率", reason)
        self.assertIn("0.6", reason)
        self.assertTrue(created_at)
        owner_notices = self._notices(10)
        self.assertEqual(len(owner_notices), 1)
        recipient, kind, title, body, created = owner_notices[0]
        self.assertEqual(recipient, 10)
        self.assertEqual(kind, "hosting")
        self.assertTrue("降权" in title or "探测恢复中" in title)
        self.assertIn("失败率", body)
        self.assertEqual(created, NOW)

    def test_ttft_median_degrades(self):
        self._account(1)
        for _ in range(20):
            self._log(1, 200, 20000)
        result = evaluate_account(self.conn, 1, now=NOW)
        self.assertEqual(result["action"], "degrade")
        self.assertEqual(result["metrics"]["ttft_median_ms"], 20000.0)
        self.assertTrue(any("TTFT" in reason or "ttft" in reason.lower() for reason in result["reasons"]))
        changes = evaluate_all(self.conn, now=NOW)
        self.assertEqual([c["action"] for c in changes], ["degrade"])
        self.assertEqual(self._state(1), "degraded")
        self.assertIn("TTFT", self._transitions(1)[0][3])

    def test_platform_account_and_non_active_states_untouched(self):
        for _ in range(25):
            self._log(999, 500, 100)
        result = evaluate_account(self.conn, 999, now=NOW)
        self.assertEqual(result["action"], "none")
        self.assertEqual(evaluate_all(self.conn, now=NOW), [])
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM hosting_transitions").fetchone()[0],
            0,
        )
        self.assertEqual(self._notices(), [])

        self._account(2, state="paused")
        for _ in range(25):
            self._log(2, 500, 100)
        result = evaluate_account(self.conn, 2, now=NOW)
        self.assertEqual(result["action"], "none")
        self.assertEqual(evaluate_all(self.conn, now=NOW), [])
        self.assertEqual(self._state(2), "paused")

    def test_degraded_recovers_by_success_rate(self):
        self._account(1, state="degraded")
        for _ in range(10):
            self._log(1, 200, 100)
        result = evaluate_account(self.conn, 1, now=NOW)
        self.assertEqual(result["action"], "recover")
        self.assertTrue(any("成功率" in reason for reason in result["reasons"]))
        changes = evaluate_all(self.conn, now=NOW)
        self.assertEqual(changes[0]["action"], "recover")
        self.assertEqual(changes[0]["to_state"], "active")
        self.assertEqual(self._state(1), "active")
        from_state, to_state, actor, reason, _ = self._transitions(1)[0]
        self.assertEqual((from_state, to_state, actor), ("degraded", "active", "system"))
        self.assertIn("成功率", reason)
        owner_notices = self._notices(10)
        self.assertEqual(len(owner_notices), 1)
        self.assertIn("恢复", owner_notices[0][2])

    def test_degraded_recovers_by_probe_success_streak(self):
        self._account(1, state="degraded")
        self._probe(1, "failed")
        self._probe(1, "success")
        self._probe(1, "already")
        self._probe(1, "success")
        result = evaluate_account(self.conn, 1, now=NOW)
        self.assertEqual(result["action"], "recover")
        self.assertEqual(result["metrics"]["probe_streak"], 3)
        self.assertTrue(
            any("probe" in reason.lower() or "探测" in reason for reason in result["reasons"])
        )
        changes = evaluate_all(self.conn, now=NOW)
        self.assertEqual([c["action"] for c in changes], ["recover"])
        self.assertEqual(self._state(1), "active")

        # Two successes then a failure is not a consecutive streak.
        self._account(2, state="degraded")
        self._probe(2, "failed")
        self._probe(2, "success")
        self._probe(2, "success")
        self.assertEqual(evaluate_account(self.conn, 2, now=NOW)["action"], "none")

    def test_no_flapping_at_boundary_or_after_ttft_degrade(self):
        self._account(1)
        # Unknown failures carry half weight: 20*0.5 + 10 successes = 20
        # attributed samples, failure_rate exactly 0.5.
        for _ in range(20):
            self._log(1, 400, 100)
        for _ in range(10):
            self._log(1, 200, 100)
        self.assertEqual(evaluate_account(self.conn, 1, now=NOW)["action"], "degrade")
        evaluate_all(self.conn, now=NOW)
        self.assertEqual(self._state(1), "degraded")
        # Success rate 0.5 is below the stricter recovery threshold 0.8.
        second = evaluate_account(self.conn, 1, now=NOW)
        self.assertEqual(second["action"], "none")
        self.assertEqual(evaluate_all(self.conn, now=NOW), [])
        self.assertEqual(self._state(1), "degraded")

        # TTFT-demoted accounts with high success rate must not flap back while
        # latency is still over the threshold.
        self._account(2)
        for _ in range(20):
            self._log(2, 200, 20000)
        self.assertEqual(evaluate_account(self.conn, 2, now=NOW)["action"], "degrade")
        evaluate_all(self.conn, now=NOW)
        self.assertEqual(evaluate_account(self.conn, 2, now=NOW)["action"], "none")
        self.assertEqual(evaluate_all(self.conn, now=NOW), [])
        self.assertEqual(self._state(2), "degraded")

    def test_credential_failure_flags_review_only_and_dedups_notices(self):
        self._account(1)
        for _ in range(20):
            self._log(1, 401, 100)
        result = evaluate_account(self.conn, 1, now=NOW)
        self.assertEqual(result["action"], "flag_review")
        self.assertTrue(any("401" in reason or "凭据" in reason for reason in result["reasons"]))
        changes = evaluate_all(self.conn, now=NOW)
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["action"], "flag_review")
        self.assertEqual(self._state(1), "active")
        self.assertEqual(self._transitions(1), [])
        notices_rows = self._notices()
        self.assertEqual(len(notices_rows), 1)
        recipient, kind, title, body, created = notices_rows[0]
        self.assertEqual(recipient, 1)  # superadmin
        self.assertEqual(kind, "hosting")
        self.assertIn("凭据", title)
        self.assertTrue("401" in body or "403" in body)
        self.assertEqual(created, NOW)

        # Same reason within 24h does not send another notice.
        evaluate_all(self.conn, now=NOW + 3600)
        self.assertEqual(len(self._notices()), 1)
        self.assertEqual(len(evaluate_all(self.conn, now=NOW + 3600)), 1)
        self.assertEqual(len(self._notices()), 1)
        # After 24h it may notify again (with fresh logs still in the 24h window).
        later = NOW + 24 * 3600 + 1
        for _ in range(20):
            self._log(1, 403, 100, at=later - 60)
        evaluate_all(self.conn, now=later)
        self.assertEqual(len(self._notices()), 2)
        # Flag is read-only and can be computed for overview.
        flags = review_flags(self.conn, [1], now=NOW)
        self.assertIn(1, flags)
        self.assertTrue(flags[1]["flagged"])

    def test_zero_balance_flags_review(self):
        self._account(1)
        self._snapshot(1, 0, NOW - 4 * 86400)
        result = evaluate_account(self.conn, 1, now=NOW)
        self.assertEqual(result["action"], "flag_review")
        self.assertTrue(any("余额" in reason for reason in result["reasons"]))
        changes = evaluate_all(self.conn, now=NOW)
        self.assertEqual([c["action"] for c in changes], ["flag_review"])
        self.assertEqual(self._state(1), "active")
        admin_notices = self._notices(1)
        self.assertEqual(len(admin_notices), 1)
        self.assertIn("余额", admin_notices[0][2])

        # Consecutive zero snapshots spanning the threshold also flag, even
        # when the latest snapshot is closer to now.
        self._account(2)
        self._snapshot(2, 0, NOW - 4 * 86400)
        self._snapshot(2, 0, NOW - 3600)
        result = evaluate_account(self.conn, 2, now=NOW)
        self.assertEqual(result["action"], "flag_review")
        self.assertGreaterEqual(result["metrics"]["zero_balance_days"], 3.0)

        # A recent zero snapshot or a non-zero latest snapshot does not flag.
        self._account(3)
        self._snapshot(3, 0, NOW - 3600)
        self.assertEqual(evaluate_account(self.conn, 3, now=NOW)["action"], "none")
        self._account(4)
        self._snapshot(4, 0, NOW - 4 * 86400)
        self._snapshot(4, 10, NOW - 60)
        self.assertEqual(evaluate_account(self.conn, 4, now=NOW)["action"], "none")

    def test_threshold_overrides_validate_and_fallback(self):
        self.assertEqual(DEFAULT_THRESHOLDS["min_samples"], 20)
        self.assertGreater(
            normalize_thresholds({"failure_rate": 0.2})["recover_success_rate"],
            1.0 - normalize_thresholds({"failure_rate": 0.2})["failure_rate"],
        )
        invalid = normalize_thresholds(
            {
                "min_samples": "bad",
                "failure_rate": 3,
                "ttft_median_ms": -1,
                "recover_success_rate": 0,
                "recover_min_samples": 0,
                "zero_balance_days": 0,
                "probe_success_streak": False,
            }
        )
        self.assertEqual(invalid, DEFAULT_THRESHOLDS)
        custom = normalize_thresholds(
            {
                "min_samples": 5,
                "failure_rate": 0.4,
                "ttft_median_ms": 5000,
                "recover_success_rate": 0.9,
                "recover_min_samples": 5,
                "zero_balance_days": 1,
                "probe_success_streak": 2,
            }
        )
        self.assertEqual(custom["min_samples"], 5)
        self.assertEqual(custom["failure_rate"], 0.4)
        self.assertEqual(custom["ttft_median_ms"], 5000)
        self.assertEqual(custom["recover_success_rate"], 0.9)

        self._account(1)
        for _ in range(5):
            self._log(1, 401, 100)
        # Default needs 20 samples; a valid override allows a 5-sample demotion.
        self.assertEqual(evaluate_account(self.conn, 1, now=NOW)["action"], "none")
        self.assertEqual(
            evaluate_account(
                self.conn, 1, thresholds={"min_samples": 5}, now=NOW
            )["action"],
            "degrade",
        )

    def test_missing_tables_do_not_raise_and_missing_notices_is_skipped(self):
        empty = sqlite3.connect(":memory:")
        self.addCleanup(empty.close)
        result = evaluate_account(empty, 1, now=NOW)
        self.assertEqual(result["action"], "none")
        self.assertEqual(result["reasons"], [])
        self.assertIsInstance(result["metrics"], dict)
        self.assertEqual(evaluate_all(empty, now=NOW), [])
        self.assertEqual(review_flags(empty, [1], now=NOW), {})

        # Notices table missing: transition still succeeds and no exception.
        self._account(1)
        for _ in range(20):
            self._log(1, 400, 100, error="账号被封")
        self.conn.execute("DROP TABLE notices")
        changes = evaluate_all(self.conn, now=NOW)
        self.assertEqual([c["action"] for c in changes], ["degrade"])
        self.assertEqual(self._state(1), "degraded")

    def test_pure_upstream_5xx_and_timeouts_do_not_degrade(self):
        self._account(1)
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
        for status, error in upstream_logs:
            for _ in range(3):
                self._log(1, status, 100, error=error)
        result = evaluate_account(self.conn, 1, now=NOW)
        self.assertEqual(result["action"], "none")
        self.assertEqual(result["metrics"]["raw_samples"], 30)
        self.assertEqual(result["metrics"]["attributed_samples"], 0.0)
        self.assertEqual(result["metrics"]["upstream_faults_24h"], 30)
        self.assertEqual(result["metrics"]["owner_faults_24h"], 0)
        self.assertIsNone(result["metrics"]["success_rate"])
        self.assertIsNone(result["metrics"]["failure_rate"])
        self.assertEqual(evaluate_all(self.conn, now=NOW), [])
        self.assertEqual(self._state(1), "active")

        # Upstream faults are excluded from the denominator even when there
        # are enough raw logs and successes.
        self._account(2)
        for _ in range(20):
            self._log(2, 200, 100)
            self._log(2, 500, 100)
        mixed = evaluate_account(self.conn, 2, now=NOW)
        self.assertEqual(mixed["action"], "none")
        self.assertEqual(mixed["metrics"]["raw_samples"], 40)
        self.assertEqual(mixed["metrics"]["attributed_samples"], 20.0)
        self.assertAlmostEqual(mixed["metrics"]["success_rate"], 1.0, places=6)
        self.assertAlmostEqual(mixed["metrics"]["failure_rate"], 0.0, places=6)

    def test_owner_401_403_counted_and_can_trigger_degrade(self):
        self._account(1)
        for index in range(10):
            status = 401 if index < 5 else 403
            self._log(1, status, 100)
        for _ in range(20):
            self._log(1, 400, 100)
        for _ in range(10):
            self._log(1, 200, 100)
        result = evaluate_account(self.conn, 1, now=NOW)
        self.assertEqual(result["action"], "degrade")
        self.assertEqual(result["metrics"]["owner_faults_24h"], 10)
        self.assertEqual(result["metrics"]["unknown_faults_24h"], 20)
        self.assertEqual(result["metrics"]["attributed_samples"], 30.0)
        self.assertAlmostEqual(result["metrics"]["failure_rate"], 20 / 30, places=6)
        self.assertTrue(any("失败率" in reason for reason in result["reasons"]))

        # 403 alone also degrades when the credential review threshold is not
        # reached (threshold override only, defaults unchanged).
        self._account(2)
        for _ in range(20):
            self._log(2, 403, 100)
        solo = evaluate_account(
            self.conn,
            2,
            thresholds={"credential_min_samples": 100},
            now=NOW,
        )
        self.assertEqual(solo["action"], "degrade")
        self.assertEqual(solo["metrics"]["owner_faults_24h"], 20)
        self.assertAlmostEqual(solo["metrics"]["failure_rate"], 1.0, places=6)

    def test_unknown_failures_use_half_weight_for_degraded(self):
        self._account(1)
        for _ in range(19):
            self._log(1, 400, 100)
        self._log(1, 200, 100)
        # 19 raw unknown failures -> 9.5 attributed + 1 success = 10.5 < 20.
        not_enough = evaluate_account(self.conn, 1, now=NOW)
        self.assertEqual(not_enough["metrics"]["raw_samples"], 20)
        self.assertEqual(not_enough["metrics"]["attributed_samples"], 10.5)
        self.assertEqual(not_enough["action"], "none")

        self._account(2)
        for _ in range(20):
            self._log(2, 400, 100)
        for _ in range(10):
            self._log(2, 200, 100)
        result = evaluate_account(self.conn, 2, now=NOW)
        self.assertEqual(result["metrics"]["attributed_samples"], 20.0)
        self.assertAlmostEqual(result["metrics"]["failure_rate"], 0.5, places=6)
        self.assertEqual(result["action"], "degrade")

    def test_credential_text_non_401_403_counts_owner_for_degraded(self):
        self._account(1)
        for _ in range(10):
            self._log(1, 400, 100, error="invalid api key")
        for _ in range(10):
            self._log(1, 500, 100, error="token expired")
        result = evaluate_account(self.conn, 1, now=NOW)
        self.assertEqual(result["action"], "degrade")
        self.assertEqual(result["metrics"]["credential_errors"], 0)
        self.assertEqual(result["metrics"]["owner_faults_24h"], 20)
        self.assertEqual(result["metrics"]["upstream_faults_24h"], 0)
        self.assertAlmostEqual(result["metrics"]["failure_rate"], 1.0, places=6)

    def test_recovery_uses_attributed_metrics(self):
        self._account(1, state="degraded")
        for _ in range(10):
            self._log(1, 200, 100)
        for _ in range(10):
            self._log(1, 503, 100)
        result = evaluate_account(self.conn, 1, now=NOW)
        self.assertEqual(result["action"], "recover")
        self.assertEqual(result["metrics"]["attributed_samples"], 10.0)
        self.assertAlmostEqual(result["metrics"]["success_rate"], 1.0, places=6)

        self._account(2, state="degraded")
        for _ in range(5):
            self._log(2, 200, 100)
        for _ in range(5):
            self._log(2, 503, 100)
        # Only 5 attributed samples, below recover_min_samples=10.
        self.assertEqual(evaluate_account(self.conn, 2, now=NOW)["action"], "none")

    def test_legacy_missing_error_column_does_not_raise(self):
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
                   concurrency_limit, allow_self_use, image_daily_limit,
                   created_at, updated_at
               ) VALUES (1, 10, 'active', 'od', 100, 3, 0, 0, '', '')"""
        )
        for _ in range(20):
            legacy.execute(
                """INSERT INTO gateway_usage_logs(
                       account_id, status_code, ttft_ms, created_at
                   ) VALUES (1, 500, 100, ?)""",
                (ts(NOW - 60),),
            )
        result = evaluate_account(legacy, 1, now=NOW)
        # Legacy fallback keeps original raw behavior and does not raise.
        self.assertEqual(result["action"], "degrade")
        self.assertEqual(result["metrics"]["attributed_samples"], 20.0)


class DegradedSchedulerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        patcher = patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        with db.db() as conn:
            conn.execute(
                "INSERT INTO users(id, username, password_hash, created_at, updated_at, role, enabled) "
                "VALUES(1, 'admin', '', '', '', 'superadmin', 1)"
            )
            conn.execute(
                "INSERT INTO users(id, username, password_hash, created_at, updated_at, role, enabled) "
                "VALUES(10, 'owner', '', '', '', 'viewer', 1)"
            )

    def _hosted(self, aid, state="active", owner=10):
        with db.db() as conn:
            conn.execute(
                """INSERT INTO hosting_accounts(
                       aid, owner, state, daily_budget_kind, daily_budget_value,
                       concurrency_limit, allow_self_use, image_daily_limit,
                       created_at, updated_at
                   ) VALUES (?, ?, ?, 'od', 100, 3, 0, 0, '', '')""",
                (aid, owner, state),
            )

    def _logs(self, aid, status, count, error=""):
        now_epoch = int(datetime.now(TZ).timestamp())
        with db.db() as conn:
            for i in range(count):
                conn.execute(
                    """INSERT INTO gateway_usage_logs(
                           account_id, status_code, error, ttft_ms, created_at
                       ) VALUES (?, ?, ?, 100, ?)""",
                    (aid, status, error, ts(now_epoch - 60 - i)),
                )

    def test_throttled_function_runs_once_per_interval(self):
        with patch.object(scheduler, "_last_degraded_eval", 0.0), patch.object(
            scheduler, "_run_degraded_evaluation", return_value=[{"aid": 1}]
        ) as run:
            first = scheduler._evaluate_degraded_throttled(now_ts=1000.0)
            self.assertEqual(first, [{"aid": 1}])
            self.assertEqual(
                scheduler._evaluate_degraded_throttled(now_ts=1100.0), []
            )
            self.assertEqual(run.call_count, 1)
            later = scheduler._evaluate_degraded_throttled(
                now_ts=1000.0 + scheduler.DEGRADED_EVAL_INTERVAL
            )
            self.assertEqual(later, [{"aid": 1}])
            self.assertEqual(run.call_count, 2)

    def test_scheduler_evaluation_migrates_and_failure_does_not_block_tick(self):
        self._hosted(1)
        self._logs(1, 400, 20, error="账号被封")
        with patch.object(scheduler, "_last_degraded_eval", 0.0):
            scheduler._evaluate_degraded_throttled(now_ts=1000.0)
        with db.db() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT state FROM hosting_accounts WHERE aid=1"
                ).fetchone()[0],
                "degraded",
            )

        with patch.object(scheduler, "_last_degraded_eval", 0.0), patch.object(
            scheduler, "_last_minute", None
        ), patch.object(scheduler, "_last_cleanup", 0.0), patch.object(
            scheduler, "_run_slots"
        ) as run_slots, patch.object(
            scheduler.hosting_degraded,
            "evaluate_all",
            side_effect=RuntimeError("boom"),
        ), patch.object(scheduler.time, "time", return_value=2000.0):
            with self.assertLogs("signin_panel.scheduler", level="WARNING") as logs:
                scheduler.tick(now=db.now_cn())
        self.assertTrue(run_slots.called)
        self.assertTrue(any("托管自动降权评估失败" in line for line in logs.output))


class DegradedOverviewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        patcher = patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.admin = dict(id=1, username="admin", role="superadmin")
        self.owner = dict(id=2, username="owner", role="viewer", permissions=["accounts:read"])
        with db.db() as c:
            for user in (self.admin, self.owner):
                c.execute(
                    "INSERT INTO users(id,username,role,password_hash,created_at,updated_at) "
                    "VALUES(:id,:username,:role,'','','')",
                    user,
                )
        sharing.save(dict(apps=["workbuddy"], fee=5, limit=0), self.admin)

    def _hosted(self, name, *, state="active"):
        aid = db.create_account(
            "workbuddy", name, {}, {"uid": f"uid-{name}"}, applicant=self.owner
        )
        with db.db() as c:
            c.execute("DELETE FROM hosting_drafts WHERE aid=?", (aid,))
            c.execute("UPDATE accounts SET pending_by=NULL WHERE id=?", (aid,))
            c.execute(
                """UPDATE hosting SET shared=1, owner=?, stopped=0, paused=0,
                          percent=100, total=100 WHERE aid=?""",
                (self.owner["id"], aid),
            )
            c.execute(
                "UPDATE hosting_accounts SET state=? WHERE aid=?", (state, aid)
            )
        return aid

    def _logs(self, aid, status, count, error=""):
        now_epoch = int(datetime.now(TZ).timestamp())
        with db.db() as c:
            for i in range(count):
                c.execute(
                    """INSERT INTO gateway_usage_logs(
                           account_id, status_code, error, ttft_ms, created_at
                       ) VALUES (?, ?, ?, 100, ?)""",
                    (aid, status, error, ts(now_epoch - 60 - i)),
                )

    def test_manage_overview_exposes_review_flag_and_degraded_reason(self):
        flagged = self._hosted("flagged")
        self._logs(flagged, 401, 20)
        degraded_aid = self._hosted("degraded")
        self._logs(degraded_aid, 400, 20, error="账号被封")
        with db.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            evaluate_all(conn)

        managed = sharing.overview(manage=True, user=self.admin)["accounts"]
        by_id = {row["aid"]: row for row in managed}
        self.assertTrue(by_id[flagged]["review_flag"])
        self.assertTrue(by_id[flagged]["review_reasons"])
        self.assertEqual(by_id[degraded_aid]["state"], "degraded")
        self.assertIn("失败率", by_id[degraded_aid]["degraded_reason"])
        self.assertFalse(by_id[degraded_aid]["review_flag"])

        with patch(
            "app.hosting.degraded.review_flags", side_effect=RuntimeError("boom")
        ):
            fallback = sharing.overview(manage=True, user=self.admin)
        row = next(a for a in fallback["accounts"] if a["aid"] == flagged)
        self.assertFalse(row["review_flag"])


if __name__ == "__main__":
    unittest.main()
