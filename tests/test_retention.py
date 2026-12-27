"""Tests for bounded data retention cleanup, scheduler wiring and admin API."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, chat, db, gateway_db, oauth, platform_db, retention, scheduler


ENV_KEYS = [env for _, env in retention.DAY_POLICIES.values()]


class RetentionBase(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            db, DATA_DIR=self.scratch, DB_PATH=self.scratch / "panel.db",
        ))
        self.enterContext(patch.object(chat, "_models_cache", {}))
        self.enterContext(patch.object(chat, "_models_generation", {}))
        self.enterContext(patch.object(retention, "_last_cleanup", None))
        saved = {key: os.environ.pop(key) for key in ENV_KEYS if key in os.environ}
        self.addCleanup(lambda: os.environ.update(saved))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        with db.db() as conn:
            oauth._ensure_oauth_tables(conn)
        db.save_settings({
            "auth": {"registration_enabled": True, "require_email_verification": False},
            "gateway": {
                "max_failover_attempts": 3, "request_timeout_sec": 120,
                "circuit_breaker_threshold": 3, "circuit_breaker_cooldown_sec": 60,
            },
        })
        self.now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=db.TZ)
        self._seq = 0

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def _user_id(self) -> int:
        with db.db() as conn:
            cur = conn.execute(
                "INSERT INTO users(username, password_hash, role, permissions, created_at, updated_at) "
                "VALUES(?, 'x', 'viewer', '[]', ?, ?)",
                (f"ret-user-{self._next()}", db.now_str(), db.now_str()),
            )
            return int(cur.lastrowid)

    def _insert_usage(self, created_at: str, count: int = 1) -> None:
        with db.db() as conn:
            conn.executemany(
                "INSERT INTO gateway_usage_logs(created_at) VALUES (?)",
                [(created_at,) for _ in range(count)],
            )

    def _insert_runs(self, created_at: str, count: int = 1) -> None:
        with db.db() as conn:
            conn.executemany(
                "INSERT INTO runs(account_id, kind, trigger, status, result, message, created_at) "
                "VALUES (1, 'test', 'manual', 'success', 'ok', 'ok', ?)",
                [(created_at,) for _ in range(count)],
            )

    def _insert_chats(self, created_at: str, count: int = 1) -> None:
        with db.db() as conn:
            conn.executemany(
                "INSERT INTO chats(account_id, created_at) VALUES (1, ?)",
                [(created_at,) for _ in range(count)],
            )

    def _insert_audit_logs(self, created_at: str, count: int = 1) -> None:
        with db.db() as conn:
            conn.executemany(
                "INSERT INTO audit_logs(created_at) VALUES (?)",
                [(created_at,) for _ in range(count)],
            )

    def _insert_session(self, expires_at: int) -> None:
        with db.db() as conn:
            conn.execute(
                "INSERT INTO sessions(token_hash, user_id, created_at, expires_at) VALUES (?,?,?,?)",
                (f"tok-{self._next()}", self._user_id(), db.now_str(), expires_at),
            )

    def _insert_email_code(self, expires_at: int) -> None:
        with db.db() as conn:
            conn.execute(
                "INSERT INTO email_codes(email, code, expires_at, created_at) VALUES (?,?,?,?)",
                (f"user{self._next()}@example.com", "hash", expires_at, db.now_str()),
            )

    def _insert_oauth_state(self, expires_at: int) -> None:
        with db.db() as conn:
            conn.execute(
                "INSERT INTO oauth_states(state_hash, provider, code_verifier, expires_at) VALUES (?,?,?,?)",
                (f"state-{self._next()}", "github", "verifier", expires_at),
            )

    def _insert_limit(self, until_ts: int) -> None:
        with db.db() as conn:
            conn.execute(
                "INSERT INTO request_limits(bucket, attempts, until_ts) VALUES (?,?,?)",
                (f"bucket-{self._next()}", 5, until_ts),
            )

    def _insert_rpm_event(self, ts: float) -> None:
        with db.db() as conn:
            conn.execute(
                "INSERT INTO gateway_rpm_events(bucket, ts) VALUES (?,?)",
                (f"rpm-{self._next()}", ts),
            )

    def _insert_trace(self, expires: int) -> int:
        with db.db() as conn:
            cur = conn.execute(
                "INSERT INTO gateway_usage_logs(created_at) VALUES (?)",
                (self.now.strftime("%Y-%m-%d %H:%M:%S"),),
            )
            log_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO test_traces(log_id, owner, expires, payload) VALUES (?,?,?,?)",
                (log_id, 1, expires, b"payload"),
            )
            return log_id

    def _insert_gateway_hold(self, request_id: str, expires_at: int) -> None:
        with db.db() as conn:
            if not conn.execute(
                "SELECT 1 FROM account_groups WHERE id=1"
            ).fetchone():
                conn.execute(
                    """INSERT INTO account_groups(id, name, description, visibility,
                       allowed_models, strategy, enabled, created_at, updated_at)
                       VALUES(1, 'retention-group', '', 'public', '[]', 'smart', 1,
                              '2026-01-01 00:00:00', '2026-01-01 00:00:00')"""
                )
            if not conn.execute(
                "SELECT 1 FROM users WHERE id=1"
            ).fetchone():
                conn.execute(
                    """INSERT INTO users(id, username, password_hash, role,
                       permissions, created_at, updated_at)
                       VALUES(1, 'retention-hold-user', 'x', 'viewer', '[]',
                              '2026-01-01 00:00:00', '2026-01-01 00:00:00')"""
                )
            if not conn.execute(
                "SELECT 1 FROM gateway_keys WHERE id=1"
            ).fetchone():
                conn.execute(
                    """INSERT INTO gateway_keys(id, user_id, group_id, name,
                       key_prefix, key_hash, allowed_ips, allowed_models, used_od,
                       enabled, created_at, updated_at)
                       VALUES(1, 1, 1, 'retention-key', 'sk-prefix', 'retention-hash',
                              '[]', '[]', 0, 1, '2026-01-01 00:00:00',
                              '2026-01-01 00:00:00')"""
                )
            conn.execute(
                """INSERT INTO gateway_charge_holds(request_id, key_id, user_id,
                   group_id, amount_od, expires_at)
                   VALUES(?, 1, 1, 1, 0.5, ?)""",
                (request_id, expires_at),
            )

    def _insert_hosting_hold(self, request_id: str, expires_at: int) -> None:
        with db.db() as conn:
            conn.execute(
                """INSERT INTO hosting_budget_holds(request_id, aid, amount_od,
                   expires_at, est_tokens, est_images)
                   VALUES(?, 1, 0.25, ?, 0, 0)""",
                (request_id, expires_at),
            )

    def _scalar(self, sql: str, params=()) -> int:
        with db.db() as conn:
            return int(conn.execute(sql, params).fetchone()[0])


class RetentionCleanupTests(RetentionBase):
    def test_default_policy_and_invalid_env_falls_back(self):
        policy = retention.policies()
        self.assertEqual(policy["gateway_usage_logs"]["days"], 180)
        self.assertEqual(policy["runs"]["days"], 90)
        self.assertEqual(policy["chats"]["days"], 90)
        self.assertEqual(policy["audit_logs"]["days"], 365)
        for table in retention.EXPIRY_TABLES:
            self.assertEqual(policy[table]["mode"], "expiry")

        invalid = {
            "ODAI_RETENTION_GATEWAY_USAGE_LOGS_DAYS": "abc",
            "ODAI_RETENTION_RUNS_DAYS": "1.5",
            "ODAI_RETENTION_CHATS_DAYS": "",
            "ODAI_RETENTION_AUDIT_LOGS_DAYS": "  ",
        }
        with patch.dict(os.environ, invalid):
            policy = retention.policies()
        self.assertEqual(policy["gateway_usage_logs"]["days"], 180)
        self.assertEqual(policy["runs"]["days"], 90)
        self.assertEqual(policy["chats"]["days"], 90)
        self.assertEqual(policy["audit_logs"]["days"], 365)

        with patch.dict(os.environ, {"ODAI_RETENTION_RUNS_DAYS": "30"}):
            self.assertEqual(retention.policies()["runs"]["days"], 30)

    def test_env_zero_or_negative_disables_day_cleanup(self):
        old = (self.now - timedelta(days=500)).strftime("%Y-%m-%d %H:%M:%S")
        self._insert_usage(old)
        self._insert_runs(old)
        for value in ("0", "-7"):
            with self.subTest(value=value), patch.dict(os.environ, {
                "ODAI_RETENTION_GATEWAY_USAGE_LOGS_DAYS": value,
                "ODAI_RETENTION_RUNS_DAYS": value,
            }):
                policy = retention.policies()
                self.assertEqual(policy["gateway_usage_logs"]["days"], 0)
                self.assertFalse(policy["gateway_usage_logs"]["enabled"])
                counts = retention.run_retention(now=self.now)
                self.assertEqual(counts["gateway_usage_logs"], 0)
                self.assertEqual(counts["runs"], 0)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM gateway_usage_logs"), 1)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM runs"), 1)

    def test_batches_over_1000_and_max_20_batches_per_run(self):
        old = (self.now - timedelta(days=200)).strftime("%Y-%m-%d %H:%M:%S")
        self._insert_runs(old, 1500)
        counts = retention.run_retention(now=self.now)
        self.assertEqual(counts["runs"], 1500)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM runs"), 0)

        self._insert_usage(old, 20500)
        self._insert_usage(self.now.strftime("%Y-%m-%d %H:%M:%S"), 5)
        counts = retention.run_retention(now=self.now)
        self.assertEqual(counts["gateway_usage_logs"], 20000)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM gateway_usage_logs"), 505)
        counts = retention.run_retention(now=self.now)
        self.assertEqual(counts["gateway_usage_logs"], 500)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM gateway_usage_logs"), 5)

    def test_created_at_cutoff_boundary_and_unexpired_rows_preserved(self):
        for table, days, insert in (
            ("gateway_usage_logs", 180, self._insert_usage),
            ("runs", 90, self._insert_runs),
            ("chats", 90, self._insert_chats),
            ("audit_logs", 365, self._insert_audit_logs),
        ):
            cutoff = self.now - timedelta(days=days)
            insert((cutoff - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S"))
            insert(cutoff.strftime("%Y-%m-%d %H:%M:%S"))
            insert((cutoff + timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S"))

        counts = retention.run_retention(now=self.now)
        for table in retention.DAY_POLICIES:
            with self.subTest(table=table):
                self.assertEqual(counts[table], 1)
                self.assertEqual(self._scalar(f"SELECT COUNT(*) FROM {table}"), 2)

    def test_expiry_tables_strict_and_inclusive_boundaries(self):
        now_ts = int(self.now.timestamp())
        self._insert_session(now_ts - 1)
        self._insert_session(now_ts)
        self._insert_session(now_ts + 1)
        self._insert_email_code(now_ts - 1)
        self._insert_email_code(now_ts)
        self._insert_email_code(now_ts + 1)
        self._insert_oauth_state(now_ts - 1)
        self._insert_oauth_state(now_ts)
        self._insert_oauth_state(now_ts + 1)
        self._insert_limit(now_ts - 1)
        self._insert_limit(now_ts)
        self._insert_limit(now_ts + 1)
        self._insert_rpm_event(now_ts - 3601)
        self._insert_rpm_event(now_ts - 3600)
        self._insert_rpm_event(now_ts - 3599)
        trace_old = self._insert_trace(now_ts)
        trace_live = self._insert_trace(now_ts + 1)

        counts = retention.run_retention(now=self.now)
        self.assertEqual(counts["sessions"], 1)
        self.assertEqual(counts["email_codes"], 1)
        self.assertEqual(counts["oauth_states"], 1)
        self.assertEqual(counts["request_limits"], 2)
        self.assertEqual(counts["gateway_rpm_events"], 1)
        self.assertEqual(counts["test_traces"], 1)

        self.assertEqual(self._scalar("SELECT COUNT(*) FROM sessions"), 2)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM email_codes"), 2)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM oauth_states"), 2)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM request_limits"), 1)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM gateway_rpm_events"), 2)
        with db.db() as conn:
            ids = [r["log_id"] for r in conn.execute("SELECT log_id FROM test_traces")]
        self.assertEqual(ids, [trace_live])
        self.assertNotIn(trace_old, ids)

    def test_expired_holds_cleanup_deletes_expired_and_keeps_active(self):
        now_ts = int(self.now.timestamp())
        self._insert_gateway_hold("gw-expired-before", now_ts - 1)
        self._insert_gateway_hold("gw-expired-boundary", now_ts)
        self._insert_gateway_hold("gw-active", now_ts + 1)
        self._insert_hosting_hold("hb-expired-before", now_ts - 1)
        self._insert_hosting_hold("hb-expired-boundary", now_ts)
        self._insert_hosting_hold("hb-active", now_ts + 1)

        counts = retention.cleanup_expired_holds(now=self.now)
        self.assertEqual(counts, {
            "gateway_charge_holds": 2,
            "hosting_budget_holds": 2,
        })
        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM gateway_charge_holds"), 1
        )
        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM hosting_budget_holds"), 1
        )
        with db.db() as conn:
            gateway_left = [
                row[0] for row in conn.execute(
                    "SELECT request_id FROM gateway_charge_holds"
                )
            ]
            hosting_left = [
                row[0] for row in conn.execute(
                    "SELECT request_id FROM hosting_budget_holds"
                )
            ]
        self.assertEqual(gateway_left, ["gw-active"])
        self.assertEqual(hosting_left, ["hb-active"])

        # The regular retention path also includes expired hold tables.
        self._insert_gateway_hold("gw-retention-old", now_ts - 10)
        self._insert_hosting_hold("hb-retention-old", now_ts - 10)
        counts = retention.run_retention(now=self.now)
        self.assertEqual(counts["gateway_charge_holds"], 1)
        self.assertEqual(counts["hosting_budget_holds"], 1)
        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM gateway_charge_holds"), 1
        )
        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM hosting_budget_holds"), 1
        )

    def test_expired_holds_cleanup_tolerates_missing_tables(self):
        with db.db() as conn:
            conn.execute("DROP TABLE gateway_charge_holds")
            conn.execute("DROP TABLE hosting_budget_holds")
        counts = retention.cleanup_expired_holds(now=self.now)
        self.assertEqual(counts, {
            "gateway_charge_holds": 0,
            "hosting_budget_holds": 0,
        })
        counts = retention.run_retention(now=self.now)
        self.assertEqual(counts["gateway_charge_holds"], 0)
        self.assertEqual(counts["hosting_budget_holds"], 0)

    def test_missing_tables_are_skipped_without_error(self):
        with db.db() as conn:
            conn.execute("DROP TABLE sessions")
            conn.execute("DROP TABLE oauth_states")
        old = (self.now - timedelta(days=200)).strftime("%Y-%m-%d %H:%M:%S")
        self._insert_usage(old)
        self._insert_email_code(int(self.now.timestamp()) - 1)

        counts = retention.run_retention(now=self.now)
        self.assertEqual(counts["sessions"], 0)
        self.assertEqual(counts["oauth_states"], 0)
        self.assertEqual(counts["gateway_usage_logs"], 1)
        self.assertEqual(counts["email_codes"], 1)

    def test_run_records_last_cleanup_state(self):
        self.assertIsNone(retention.last_cleanup())
        old = (self.now - timedelta(days=200)).strftime("%Y-%m-%d %H:%M:%S")
        self._insert_usage(old, 2)
        counts = retention.run_retention(now=self.now)
        last = retention.last_cleanup()
        self.assertEqual(last["at"], "2026-12-27 12:00:00")
        self.assertEqual(last["deleted"], counts)
        self.assertEqual(last["total"], sum(counts.values()))
        self.assertEqual(last["deleted"]["gateway_usage_logs"], 2)


class RetentionSchedulerTests(RetentionBase):
    def _tick(self, now):
        with (
            patch.object(scheduler, "time", type("Clock", (), {"time": staticmethod(lambda: 100000.0)})()),
            patch.object(scheduler, "_last_cleanup", 0.0),
            patch.object(scheduler, "_last_hold_cleanup", 0.0),
            patch.object(scheduler, "_last_minute", None),
            patch.object(scheduler, "_mature_pending", return_value=0),
            patch.object(scheduler, "_evaluate_degraded_throttled", return_value=[]),
            patch.object(scheduler, "_run_slots"),
            patch.object(scheduler.db, "load_settings", return_value={}),
        ):
            scheduler.tick(now=now)

    def test_scheduler_runs_retention_in_cleanup_slot(self):
        old = (self.now - timedelta(days=200)).strftime("%Y-%m-%d %H:%M:%S")
        self._insert_usage(old)
        self._tick(self.now)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM gateway_usage_logs"), 0)
        last = retention.last_cleanup()
        self.assertIsNotNone(last)
        self.assertEqual(last["deleted"]["gateway_usage_logs"], 1)

    def test_scheduler_retention_exception_only_warns_and_tick_succeeds(self):
        with patch.object(retention, "run_retention", side_effect=RuntimeError("retention boom")):
            with self.assertLogs("signin_panel.scheduler", level="WARNING") as logs:
                self._tick(self.now)
        self.assertTrue(any("数据保留清理失败" in line for line in logs.output))
        self.assertEqual(scheduler.last_tick_ok_at, 100000.0)

    def test_scheduler_runs_hourly_expired_hold_cleanup(self):
        now_ts = int(self.now.timestamp())
        self._insert_gateway_hold("gw-expired", now_ts - 5)
        self._insert_hosting_hold("hb-expired", now_ts - 5)
        with patch.object(retention, "run_retention", return_value={}):
            self._tick(self.now)
        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM gateway_charge_holds"), 0
        )
        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM hosting_budget_holds"), 0
        )

    def test_scheduler_hold_cleanup_exception_only_warns_and_tick_succeeds(self):
        with patch.object(
            retention,
            "cleanup_expired_holds",
            side_effect=RuntimeError("hold cleanup boom"),
        ):
            with self.assertLogs("signin_panel.scheduler", level="WARNING") as logs:
                self._tick(self.now)
        self.assertTrue(any("过期 hold 清理失败" in line for line in logs.output))
        self.assertEqual(scheduler.last_tick_ok_at, 100000.0)


class DataRetentionApiTests(RetentionBase):
    def setUp(self):
        super().setUp()
        self.admin = auth.register_user("retention-admin", "fixture-password-123")
        self.viewer = auth.register_user("retention-viewer", "fixture-password-123")
        self.admin_client = TestClient(
            main_app(), headers={"authorization": "Bearer " + auth.create_session(self.admin["id"])},
        )
        self.viewer_client = TestClient(
            main_app(), headers={"authorization": "Bearer " + auth.create_session(self.viewer["id"])},
        )
        self.anon_client = TestClient(main_app())
        self.addCleanup(self.admin_client.close)
        self.addCleanup(self.viewer_client.close)
        self.addCleanup(self.anon_client.close)

    def test_permissions_structure_and_no_row_content_leak(self):
        now_ts = int(self.now.timestamp())
        old = (self.now - timedelta(days=200)).strftime("%Y-%m-%d %H:%M:%S")
        self._insert_usage(old)
        self._insert_session(now_ts - 10)
        with db.db() as conn:
            conn.execute(
                "INSERT INTO chats(account_id, prompt, response, created_at) VALUES (1, ?, ?, ?)",
                ("SECRET_PROMPT_VALUE", "SECRET_RESPONSE_VALUE", self.now.strftime("%Y-%m-%d %H:%M:%S")),
            )
        retention.run_retention(now=self.now)

        self.assertEqual(self.anon_client.get("/api/admin/data-retention").status_code, 401)
        self.assertEqual(self.viewer_client.get("/api/admin/data-retention").status_code, 403)
        response = self.admin_client.get("/api/admin/data-retention")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(
            set(body),
            {"generated_at", "db", "tables", "policies", "last_cleanup"},
        )
        db_info = body["db"]
        for key in ("size_bytes", "page_count", "freelist_count", "page_size", "freelist_bytes"):
            self.assertIsInstance(db_info[key], int)
            self.assertGreaterEqual(db_info[key], 0)
        self.assertGreater(db_info["page_size"], 0)
        self.assertGreaterEqual(db_info["page_count"], 1)
        self.assertEqual(
            db_info["freelist_bytes"],
            db_info["freelist_count"] * db_info["page_size"],
        )
        self.assertEqual(set(body["tables"]), set(retention.MANAGED_TABLES))
        for table, info in body["tables"].items():
            self.assertIn("exists", info)
            if info["exists"]:
                self.assertIsInstance(info["rows"], int)
                self.assertTrue(info["bytes"] is None or isinstance(info["bytes"], int))
        self.assertEqual(body["policies"]["gateway_usage_logs"]["days"], 180)
        self.assertEqual(body["policies"]["runs"]["days"], 90)
        self.assertEqual(body["policies"]["chats"]["days"], 90)
        self.assertEqual(body["policies"]["audit_logs"]["days"], 365)
        self.assertEqual(body["policies"]["sessions"]["mode"], "expiry")
        self.assertEqual(body["last_cleanup"]["at"], "2026-12-27 12:00:00")
        self.assertEqual(body["last_cleanup"]["deleted"]["gateway_usage_logs"], 1)
        self.assertEqual(body["last_cleanup"]["deleted"]["sessions"], 1)
        raw = json.dumps(body, ensure_ascii=False)
        self.assertNotIn("SECRET_PROMPT_VALUE", raw)
        self.assertNotIn("SECRET_RESPONSE_VALUE", raw)
        self.assertNotIn("prompt", body["tables"])

    def test_dbstat_unavailable_returns_null_bytes_without_error(self):
        real_db = db.db

        class NoDbstatConnection:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, params=()):
                if "dbstat" in sql:
                    raise sqlite3.OperationalError("no such table: dbstat")
                return self._conn.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self._conn, name)

        @contextmanager
        def no_dbstat_db():
            with real_db() as conn:
                yield NoDbstatConnection(conn)

        with patch.object(retention.db, "db", side_effect=no_dbstat_db):
            report = retention.report()
        for table, info in report["tables"].items():
            if info["exists"]:
                self.assertIsNone(info["bytes"])
        response = self.admin_client.get("/api/admin/data-retention")
        self.assertEqual(response.status_code, 200)

    def test_missing_table_in_old_database_is_reported_without_error(self):
        with db.db() as conn:
            conn.execute("DROP TABLE chats")
        response = self.admin_client.get("/api/admin/data-retention")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["tables"]["chats"], {
            "exists": False, "rows": None, "bytes": None,
        })


# Imported lazily to avoid a module cycle during test collection in some environments.
def main_app():
    from app import main
    return main.app


if __name__ == "__main__":
    unittest.main()
