"""DB hardening tests: slow-query logs, query-plan indexes and maintenance."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import (
    db,
    db_maintenance,
    gateway_db,
    main,
    notices,
    platform_db,
    route_checks,
    scheduler,
    sqlite_utils,
    venv_health,
)


class SlowQueryLoggingTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.multiple(
                db,
                DATA_DIR=self.scratch,
                DB_PATH=self.scratch / "panel.db",
            )
        )
        db.init_db()

    def test_normalization_removes_literals_parameters_and_comments(self):
        sql = (
            "SELECT * FROM accounts WHERE name = 'alice@example.com' "
            "AND api_key = \"sk-secret-value\" AND id = 42 AND x = X'DEADBEEF' "
            "AND n = -12.5e3 AND y = 'it''s hidden' -- trailing secret\n"
            "AND z = :named_secret /* block secret */ LIMIT 10"
        )
        normalized = sqlite_utils.normalize_sql(sql)
        for secret in (
            "alice@example.com",
            "sk-secret-value",
            "DEADBEEF",
            "12.5e3",
            "it''s hidden",
            "named_secret",
            "block secret",
            "trailing secret",
        ):
            self.assertNotIn(secret, normalized)
        self.assertIn("name = ?", normalized)
        self.assertIn("api_key = ?", normalized)
        self.assertIn("id = ?", normalized)
        self.assertIn("LIMIT ?", normalized)
        self.assertTrue(normalized.startswith("SELECT * FROM accounts"))

    def test_threshold_env_parsing_default_and_disable(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ODAI_SLOW_QUERY_MS", None)
            self.assertEqual(
                sqlite_utils.slow_query_threshold_ms(),
                sqlite_utils.DEFAULT_SLOW_QUERY_MS,
            )
        for raw, expected in (("0", 0.0), ("-5", 0.0), ("12.5", 12.5), ("bad", 200.0)):
            with self.subTest(raw=raw), patch.dict(
                os.environ, {"ODAI_SLOW_QUERY_MS": raw}
            ):
                self.assertEqual(sqlite_utils.slow_query_threshold_ms(), expected)

    def test_slow_query_log_has_module_and_never_leaks_params_or_literals(self):
        with patch.dict(os.environ, {"ODAI_SLOW_QUERY_MS": "0.000001"}):
            with self.assertLogs("signin_panel.db.slow", level="WARNING") as logs:
                with db.db() as conn:
                    row = conn.execute(
                        "SELECT ? AS lookup, 'literal-secret' AS literal",
                        ("bound-secret-123",),
                    ).fetchone()
                self.assertEqual(row["lookup"], "bound-secret-123")
            output = "\n".join(logs.output)
            self.assertIn("slow_query", output)
            self.assertIn("module=unknown", output)
            self.assertIn("SELECT ? AS lookup, ? AS literal", output)
            self.assertNotIn("bound-secret-123", output)
            self.assertNotIn("literal-secret", output)

            with self.assertLogs("signin_panel.db.slow", level="WARNING") as app_logs:
                db.save_settings({"chat_prompt": "prompt-slow-secret"})
                db.load_settings()
            app_output = "\n".join(app_logs.output)
            self.assertIn("module=app.db", app_output)
            self.assertIn("sql=SELECT value FROM settings WHERE key = ?", app_output)
            self.assertNotIn("prompt-slow-secret", app_output)

    def test_disabled_threshold_returns_plain_connection_without_logging(self):
        with patch.dict(os.environ, {"ODAI_SLOW_QUERY_MS": "0"}):
            with self.assertNoLogs("signin_panel.db.slow", level="WARNING"):
                with db.db() as conn:
                    self.assertIs(type(conn), sqlite3.Connection)
                    self.assertEqual(
                        conn.execute("SELECT 'disabled-secret'").fetchone()[0],
                        "disabled-secret",
                    )


class IndexPlanTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.multiple(
                db,
                DATA_DIR=self.scratch,
                DB_PATH=self.scratch / "panel.db",
            )
        )
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        now = datetime(2026, 1, 1)
        with db.db() as conn:
            rows = []
            for i in range(1200):
                created = (now + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
                rows.append(
                    (
                        i % 5 + 1,
                        i % 3 + 1,
                        i % 4 + 1,
                        i % 7 + 1,
                        f"model-{i % 10}",
                        created,
                        429 if i % 20 == 0 else 200,
                        10,
                        20,
                    )
                )
            conn.executemany(
                "INSERT INTO gateway_usage_logs("
                "user_id,group_id,key_id,account_id,model,created_at,status_code,"
                "prompt_tokens,completion_tokens"
                ") VALUES(?,?,?,?,?,?,?,?,?)",
                rows,
            )
            ledger_rows = []
            for i in range(600):
                created = (now + timedelta(hours=i)).strftime("%Y-%m-%d %H:%M:%S")
                kind = "refund" if i % 17 == 0 else "earn"
                state = "voided" if i % 11 == 0 else (
                    "pending" if i % 3 == 0 else "available"
                )
                ledger_rows.append(
                    (
                        i % 4 + 1,
                        i % 3 + 1,
                        i + 1,
                        kind,
                        1.0,
                        0.1,
                        0.1,
                        0.9,
                        state,
                        created,
                        created,
                    )
                )
            conn.executemany(
                "INSERT INTO hosting_ledger("
                "aid,owner,usage_log_id,kind,charge_od,fee_rate,fee_od,income_od,"
                "state,available_at,created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ledger_rows,
            )

    def _plan(self, conn: sqlite3.Connection, sql: str, args=()) -> str:
        return " | ".join(
            str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, args)
        )

    def test_new_gateway_indexes_are_idempotent_and_used(self):
        conn = self._conn()
        self.addCleanup(conn.close)
        gateway_db.init_gateway_tables(conn)
        gateway_db.init_gateway_tables(conn)
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='gateway_usage_logs'"
            )
        }
        expected = {
            "idx_gw_logs_user_id",
            "idx_gw_logs_group_id",
            "idx_gw_logs_key_id",
            "idx_gw_logs_time_id",
            "idx_gw_logs_user_time_id",
            "idx_gw_logs_account_tokens",
        }
        self.assertTrue(expected <= names, expected - names)
        queries = {
            "user": (
                "SELECT * FROM gateway_usage_logs WHERE user_id=? ORDER BY id DESC LIMIT 10",
                (1,),
                "idx_gw_logs_user_id",
            ),
            "group": (
                "SELECT * FROM gateway_usage_logs WHERE group_id=? ORDER BY id DESC LIMIT 10",
                (1,),
                "idx_gw_logs_group_id",
            ),
            "key": (
                "SELECT * FROM gateway_usage_logs WHERE key_id=? ORDER BY id DESC LIMIT 10",
                (1,),
                "idx_gw_logs_key_id",
            ),
            "time": (
                "SELECT * FROM gateway_usage_logs WHERE created_at>=? AND created_at<=? "
                "ORDER BY created_at ASC, id ASC",
                ("2026-01-01 00:00:00", "2026-01-01 05:00:00"),
                "idx_gw_logs_time_id",
            ),
            "user_time": (
                "SELECT * FROM gateway_usage_logs WHERE user_id=? AND created_at>=? "
                "AND created_at<=? ORDER BY created_at ASC, id ASC",
                (1, "2026-01-01 00:00:00", "2026-01-01 05:00:00"),
                "idx_gw_logs_user_time_id",
            ),
            "account_totals": (
                "SELECT account_id, COUNT(*), COALESCE(SUM(prompt_tokens+completion_tokens), 0) "
                "FROM gateway_usage_logs WHERE account_id IS NOT NULL GROUP BY account_id",
                (),
                "idx_gw_logs_account_tokens",
            ),
        }
        for name, (sql, args, index) in queries.items():
            with self.subTest(name=name):
                plan = self._plan(conn, sql, args)
                self.assertIn(index, plan)
                self.assertNotIn("TEMP B-TREE", plan)

    def test_new_hosting_ledger_indexes_are_idempotent_and_used(self):
        db.init_db()
        db.init_db()
        conn = self._conn()
        self.addCleanup(conn.close)
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='hosting_ledger'"
            )
        }
        self.assertIn("idx_hosting_ledger_owner_day", names)
        self.assertIn("idx_hosting_ledger_refund_id", names)
        owner_plan = self._plan(
            conn,
            "SELECT substr(created_at, 1, 10) AS day, "
            "COALESCE(SUM(CASE WHEN kind='earn' THEN income_od ELSE 0 END), 0), COUNT(*) "
            "FROM hosting_ledger WHERE owner=? AND state<>'voided' "
            "AND substr(created_at, 1, 10)>=? AND substr(created_at, 1, 10)<=? "
            "GROUP BY day ORDER BY day DESC",
            (1, "2025-12-01", "2026-12-31"),
        )
        self.assertIn("idx_hosting_ledger_owner_day", owner_plan)
        self.assertNotIn("TEMP B-TREE", owner_plan)
        refund_plan = self._plan(
            conn,
            "SELECT id FROM hosting_ledger WHERE kind='refund' ORDER BY id DESC LIMIT 50",
        )
        self.assertIn("idx_hosting_ledger_refund_id", refund_plan)
        self.assertNotIn("TEMP B-TREE", refund_plan)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(db.DB_PATH)
        conn.row_factory = sqlite3.Row
        return conn


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.multiple(
                db,
                DATA_DIR=self.scratch,
                DB_PATH=self.scratch / "panel.db",
            )
        )
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()

    def test_checkpoint_truncates_wal_and_returns_bounded_result(self):
        holder = sqlite3.connect(db.DB_PATH)
        self.addCleanup(holder.close)
        holder.execute("PRAGMA wal_autocheckpoint=0")
        holder.execute("CREATE TABLE wal_fixture (value TEXT)")
        holder.executemany(
            "INSERT INTO wal_fixture(value) VALUES(?)",
            [("x" * 1000,) for _ in range(120)],
        )
        holder.commit()
        before = db_maintenance.wal_size_bytes()
        self.assertGreater(before, 0)
        result = db_maintenance.checkpoint_wal()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["busy"], 0)
        self.assertLess(db_maintenance.wal_size_bytes(), before)
        self.assertLessEqual(db_maintenance.CHECKPOINT_TIMEOUT_SEC, 1.0)

    def test_checkpoint_failure_only_logs_and_never_raises(self):
        with (
            patch.object(db_maintenance, "wal_size_bytes", return_value=4096),
            patch.object(
                db_maintenance,
                "sqlite_connect",
                side_effect=RuntimeError("checkpoint boom"),
            ),
        ):
            with self.assertLogs("signin_panel.db_maintenance", level="WARNING") as logs:
                result = db_maintenance.checkpoint_wal()
        self.assertFalse(result["ok"])
        self.assertIn("WAL checkpoint", "\n".join(logs.output))
        self.assertNotIn("checkpoint boom", "\n".join(logs.output))

    def test_scheduler_tick_runs_checkpoint_and_integrity_slots(self):
        fixed_now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=db.TZ)
        with (
            patch.object(scheduler, "time", type("Clock", (), {"time": staticmethod(lambda: 100000.0)})()),
            patch.object(scheduler, "_last_cleanup", 100000.0),
            patch.object(scheduler, "_last_minute", None),
            patch.object(scheduler, "_last_wal_checkpoint", 0.0),
            patch.object(scheduler, "_last_integrity_check", 0.0),
            patch.object(scheduler, "_mature_pending", return_value=0),
            patch.object(scheduler, "_evaluate_degraded_throttled", return_value=[]),
            patch.object(scheduler, "_run_slots"),
            patch.object(scheduler.db, "load_settings", return_value={}),
            patch.object(
                scheduler.db_maintenance,
                "checkpoint_all_wals",
                return_value={"main": {"ok": True, "busy": 0}},
            ) as checkpoint,
        ):
            scheduler.tick(now=fixed_now)
            self.assertEqual(scheduler._last_wal_checkpoint, 100000.0)
            self.assertEqual(scheduler._last_integrity_check, 100000.0)
        checkpoint.assert_called_once()
        cached = db_maintenance.cached_integrity_result()
        self.assertIsNotNone(cached)
        self.assertTrue(cached["ok"])
        self.assertEqual(cached["checked_at"], "2026-12-27 12:00:00")


class IntegrityHealthzTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.multiple(
                db,
                DATA_DIR=self.scratch,
                DB_PATH=self.scratch / "panel.db",
            )
        )
        self.enterContext(patch.object(main, "_balance_cache", {}))
        self.addCleanup(venv_health.clear_cache)
        venv_health.clear_cache()
        self.enterContext(
            patch.object(
                venv_health,
                "DEFAULT_LOCK_PATH",
                self.scratch / "missing-requirements.lock",
            )
        )
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "ODAI_CREDENTIAL_KEY": Fernet.generate_key().decode("ascii"),
                    "ODAI_OPENAI_CREDENTIAL_KEY": "",
                    "ODAI_OPENAI_KEY_ENABLED": "",
                    "ODAI_RELEASE_VERSION": "",
                    "ODAI_VERSION": "",
                    "ODAI_BACKUP_MARKER": "",
                    "ODAI_BACKUP_MARKER_PATH": "",
                },
                clear=False,
            )
        )
        db.init_db()
        notices.init()
        route_checks.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        now = time.time()
        self.enterContext(patch.object(scheduler, "_thread", type("T", (), {"is_alive": lambda self: True})()))
        self.enterContext(patch.object(scheduler, "last_tick_at", now - 5.0))
        self.enterContext(patch.object(scheduler, "last_tick_ok_at", now - 5.0))
        self.enterContext(patch.object(scheduler, "process_started_at", now - 120.0))
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def get_health(self):
        return self.client.get("/healthz")

    def test_never_checked_is_null_ok_without_degrading(self):
        response = self.get_health()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        integrity = body["checks"]["integrity"]
        self.assertIsNone(integrity["ok"])
        self.assertIsNone(integrity["last_check_at"])
        self.assertEqual(integrity["failures"], [])
        self.assertIsNone(integrity["detail"])
        self.assertGreaterEqual(integrity["wal_size_bytes"], 0)

    def test_integrity_result_is_cached_and_healthz_reads_cache_only(self):
        result = db_maintenance.run_integrity_check(
            now=datetime(2026, 12, 27, 12, 0, 0, tzinfo=db.TZ)
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["checked_at"], "2026-12-27 12:00:00")
        with db.db() as conn:
            row = conn.execute(
                "SELECT value FROM health_cache WHERE key='integrity'"
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertTrue(json.loads(row[0])["ok"])
        # Drop the in-process copy so /healthz must read the persisted cache.
        db_maintenance._last_result = None
        db_maintenance._last_result_path = None
        with patch.object(
            db_maintenance,
            "_check_file_integrity",
            side_effect=AssertionError("healthz must not run integrity check"),
        ):
            response = self.get_health()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        integrity = body["checks"]["integrity"]
        self.assertTrue(integrity["ok"])
        self.assertEqual(integrity["last_check_at"], "2026-12-27 12:00:00")
        self.assertEqual(integrity["failures"], [])
        self.assertIsNone(integrity["detail"])

    def test_foreign_key_violation_degrades_healthz_without_503(self):
        raw = sqlite3.connect(db.DB_PATH)
        try:
            raw.execute("PRAGMA foreign_keys = OFF")
            raw.execute(
                "INSERT INTO sessions(token_hash, user_id, created_at, expires_at) "
                "VALUES('bad-token', 999999, '2026-01-01 00:00:00', 999)"
            )
            raw.commit()
        finally:
            raw.close()
        result = db_maintenance.run_integrity_check(
            now=datetime(2026, 12, 27, 12, 0, 0, tzinfo=db.TZ)
        )
        self.assertFalse(result["ok"])
        self.assertTrue(
            any("foreign_key" in item for item in result["failures"]),
            result["failures"],
        )
        response = self.get_health()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "degraded")
        self.assertTrue(body["checks"]["db"]["ok"])
        self.assertTrue(body["checks"]["schema"]["ok"])
        self.assertTrue(body["checks"]["scheduler"]["ok"])
        integrity = body["checks"]["integrity"]
        self.assertFalse(integrity["ok"])
        self.assertEqual(integrity["last_check_at"], "2026-12-27 12:00:00")
        self.assertTrue(integrity["failures"])
        self.assertIn("foreign_key", integrity["detail"])
        self.assertNotIn(str(self.scratch), response.text)
        self.assertNotIn("panel.db", response.text)

    def test_community_database_is_checked_when_present(self):
        community = self.scratch / "community.sqlite"
        conn = sqlite3.connect(community)
        try:
            conn.execute("CREATE TABLE kv(k TEXT PRIMARY KEY, v TEXT NOT NULL)")
            conn.execute("INSERT INTO kv VALUES('salt', 'x')")
            conn.commit()
        finally:
            conn.close()
        result = db_maintenance.run_integrity_check()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["databases"]["community"], "ok")
        health = self.get_health().json()
        self.assertTrue(health["checks"]["integrity"]["ok"])


class PlatformTablesMigrationTests(unittest.TestCase):
    def test_legacy_redeem_schema_migrates_before_batch_index_and_is_idempotent(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript(
            """
            CREATE TABLE redeem_codes (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                code        TEXT    NOT NULL UNIQUE,
                name        TEXT    NOT NULL DEFAULT '',
                amount_od   REAL    NOT NULL DEFAULT 0,
                max_uses    INTEGER NOT NULL DEFAULT 1,
                used_count  INTEGER NOT NULL DEFAULT 0,
                expires_at  TEXT,
                enabled     INTEGER NOT NULL DEFAULT 1,
                note        TEXT    NOT NULL DEFAULT '',
                created_by  INTEGER,
                created_at  TEXT    NOT NULL,
                updated_at  TEXT    NOT NULL
            );
            INSERT INTO redeem_codes(code, name, created_at, updated_at)
            VALUES('legacy-code', 'legacy', '2026-01-01 00:00:00', '2026-01-01 00:00:00');
            """
        )

        platform_db.init_platform_tables(conn)
        platform_db.init_platform_tables(conn)

        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(redeem_codes)")
        }
        self.assertTrue({"code_hash", "batch_label"} <= columns, columns)

        indexes = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type='index' AND tbl_name='redeem_codes'"
            )
        }
        for name in (
            "idx_redeem_codes_enabled",
            "idx_redeem_codes_batch",
            "idx_redeem_codes_code_hash",
        ):
            self.assertIn(name, indexes)
        self.assertIn("UNIQUE", str(indexes["idx_redeem_codes_code_hash"]).upper())
        self.assertIn("batch_label", indexes["idx_redeem_codes_batch"])

        legacy = conn.execute(
            "SELECT code_hash, batch_label FROM redeem_codes WHERE code='legacy-code'"
        ).fetchone()
        self.assertEqual(tuple(legacy), (None, ""))


if __name__ == "__main__":
    unittest.main()
