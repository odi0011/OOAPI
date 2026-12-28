"""Health endpoint, schema version, scheduler heartbeat and rolling probe tests."""

import contextlib
import importlib.metadata
import json
import os
import platform
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import db, gateway_db, main, notices, platform_db, route_checks, scheduler, venv_health

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
if str(DEPLOY) not in sys.path:
    sys.path.insert(0, str(DEPLOY))
import rolling  # noqa: E402


class FakeThread:
    def __init__(self, alive=True):
        self.alive = alive

    def is_alive(self):
        return self.alive


class HealthzTestBase(unittest.TestCase):
    key_enabled = True

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.enterContext(
            patch.multiple(
                db, DATA_DIR=self.directory, DB_PATH=self.directory / "panel.db"
            )
        )
        self.enterContext(patch.object(main, "_balance_cache", {}))
        self.vault_key = Fernet.generate_key().decode("ascii")
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "ODAI_CREDENTIAL_KEY": self.vault_key if self.key_enabled else "",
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
        self.addCleanup(venv_health.clear_cache)
        venv_health.clear_cache()
        self.enterContext(
            patch.object(
                venv_health,
                "DEFAULT_LOCK_PATH",
                self.directory / "missing-requirements.lock",
            )
        )
        db.init_db()
        notices.init()
        route_checks.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        now = time.time()
        self.enterContext(patch.object(scheduler, "_thread", FakeThread(True)))
        self.enterContext(patch.object(scheduler, "last_tick_at", now - 5.0))
        self.enterContext(patch.object(scheduler, "last_tick_ok_at", now - 5.0))
        self.enterContext(patch.object(scheduler, "process_started_at", now - 120.0))
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def get_health(self):
        return self.client.get("/healthz")


class HealthzBasicsTests(HealthzTestBase):
    def test_healthy_response_shape_values_and_no_sensitive_data(self):
        response = self.get_health()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(
            set(body), {"status", "checks"}
        )
        checks = body["checks"]
        self.assertEqual(
            set(checks),
            {
                "db",
                "schema",
                "scheduler",
                "encryption",
                "backup",
                "integrity",
                "venv",
            },
        )
        self.assertEqual(
            checks["venv"],
            {
                "ok": None,
                "package_count": None,
                "mismatch_count": None,
                "python_version": platform.python_version(),
            },
        )
        self.assertEqual(checks["db"], {"ok": True})
        self.assertIsNone(checks["integrity"]["ok"])
        self.assertIsNone(checks["integrity"]["last_check_at"])
        self.assertEqual(checks["integrity"]["failures"], [])
        self.assertGreaterEqual(checks["integrity"]["wal_size_bytes"], 0)
        self.assertEqual(
            checks["schema"], {"ok": True, "version": db.SCHEMA_VERSION}
        )
        self.assertTrue(checks["scheduler"]["ok"])
        self.assertGreaterEqual(checks["scheduler"]["last_tick_age_sec"], 0.0)
        self.assertLess(checks["scheduler"]["last_tick_age_sec"], 60.0)
        self.assertEqual(checks["encryption"], {"ok": True})
        self.assertEqual(checks["backup"], {"ok": None, "age_sec": None})
        self.assertEqual(response.headers.get("cache-control"), "no-store")
        text = response.text
        self.assertNotIn(str(self.directory), text)
        self.assertNotIn("panel.db", text)
        self.assertNotIn(self.vault_key, text)

    def test_optional_release_version_is_emitted_when_configured(self):
        with patch.dict(os.environ, {"ODAI_RELEASE_VERSION": "rev-abc123"}):
            body = self.get_health().json()
        self.assertEqual(body["version"], "rev-abc123")

    def test_healthz_does_not_require_login(self):
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("detail", response.json())

    def test_healthz_before_init_returns_503_and_creates_no_database(self):
        missing = self.directory / "uninitialized" / "panel.db"
        with patch.object(db, "DB_PATH", missing):
            response = self.get_health()
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["status"], "error")
        self.assertEqual(
            body["checks"]["db"], {"ok": False, "detail": "db_unavailable"}
        )
        self.assertEqual(
            body["checks"]["schema"], {"ok": False, "version": 0}
        )
        self.assertFalse(missing.exists())
        self.assertNotIn(str(self.directory), response.text)
        self.assertNotIn("unable to open", response.text.lower())

    def test_unreadable_bad_db_path_is_coarse_and_never_leaks_path(self):
        sentinel = "SENSITIVE_PATH_SENTINEL"
        bad_path = self.directory / sentinel / "panel.db"
        with patch.object(db, "DB_PATH", bad_path):
            response = self.get_health()
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["status"], "error")
        self.assertEqual(
            body["checks"]["db"], {"ok": False, "detail": "db_unavailable"}
        )
        self.assertFalse(body["checks"]["schema"]["ok"])
        self.assertNotIn(sentinel, response.text)
        self.assertNotIn(str(self.directory), response.text)
        self.assertNotIn("sqlite", response.text.lower())
        self.assertNotIn("Error", response.text)

    def test_healthz_does_not_modify_existing_database_bytes(self):
        db_path = self.directory / "panel.db"
        before = db_path.read_bytes()
        for _ in range(3):
            self.assertEqual(self.get_health().status_code, 200)
        self.assertEqual(db_path.read_bytes(), before)


class SchemaVersionTests(HealthzTestBase):
    def test_init_sets_user_version_and_is_idempotent(self):
        with db.db() as conn:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0],
                db.SCHEMA_VERSION,
            )
        db.save_settings({"chat_prompt": "healthz-marker-kept"})
        db.init_db()
        db.init_db()
        with db.db() as conn:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0],
                db.SCHEMA_VERSION,
            )
        self.assertEqual(
            db.load_settings()["chat_prompt"], "healthz-marker-kept"
        )

    def test_legacy_zero_user_version_is_set_after_init(self):
        with db.db() as conn:
            conn.execute("PRAGMA user_version = 0")
        with db.db() as conn:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0], 0
            )
        db.init_db()
        with db.db() as conn:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0],
                db.SCHEMA_VERSION,
            )
        self.assertEqual(self.get_health().status_code, 200)

    def test_old_schema_version_returns_503(self):
        with db.db() as conn:
            conn.execute("PRAGMA user_version = 0")
        response = self.get_health()
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["status"], "error")
        self.assertEqual(
            body["checks"]["schema"], {"ok": False, "version": 0}
        )
        self.assertTrue(body["checks"]["db"]["ok"])

    def test_future_schema_version_is_accepted_and_not_downgraded(self):
        future = db.SCHEMA_VERSION + 5
        with db.db() as conn:
            conn.execute(f"PRAGMA user_version = {future}")
        response = self.get_health()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["checks"]["schema"],
            {"ok": True, "version": future},
        )
        db.init_db()
        with db.db() as conn:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0], future
            )

    def test_missing_key_table_is_schema_mismatch(self):
        raw = sqlite3.connect(self.directory / "panel.db")
        try:
            raw.execute("DROP TABLE gateway_keys")
            raw.commit()
        finally:
            raw.close()
        response = self.get_health()
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["status"], "error")
        self.assertTrue(body["checks"]["db"]["ok"])
        self.assertFalse(body["checks"]["schema"]["ok"])
        self.assertEqual(
            body["checks"]["schema"]["version"], db.SCHEMA_VERSION
        )


class SchedulerHeartbeatTests(HealthzTestBase):
    def test_fresh_heartbeat_ok(self):
        response = self.get_health()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["checks"]["scheduler"]["ok"])

    def test_stale_heartbeat_returns_503_error(self):
        now = time.time()
        with (
            patch.object(scheduler, "last_tick_at", now - 61.0),
            patch.object(scheduler, "last_tick_ok_at", now - 61.0),
            patch.object(scheduler, "process_started_at", now - 120.0),
        ):
            response = self.get_health()
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["status"], "error")
        self.assertFalse(body["checks"]["scheduler"]["ok"])
        self.assertGreaterEqual(
            body["checks"]["scheduler"]["last_tick_age_sec"], 60.0
        )

    def test_missing_tick_within_startup_grace_is_ok(self):
        now = time.time()
        with (
            patch.object(scheduler, "last_tick_at", None),
            patch.object(scheduler, "last_tick_ok_at", None),
            patch.object(scheduler, "process_started_at", now - 10.0),
        ):
            response = self.get_health()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body["checks"]["scheduler"]["ok"])
        self.assertIsNone(body["checks"]["scheduler"]["last_tick_age_sec"])

    def test_missing_tick_past_startup_grace_is_503_error(self):
        now = time.time()
        with (
            patch.object(scheduler, "last_tick_at", None),
            patch.object(scheduler, "last_tick_ok_at", None),
            patch.object(scheduler, "process_started_at", now - 31.0),
        ):
            response = self.get_health()
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["status"], "error")
        self.assertFalse(body["checks"]["scheduler"]["ok"])
        self.assertIsNone(body["checks"]["scheduler"]["last_tick_age_sec"])

    def test_dead_scheduler_thread_returns_503_error(self):
        with patch.object(scheduler, "_thread", FakeThread(False)):
            response = self.get_health()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "error")
        self.assertFalse(response.json()["checks"]["scheduler"]["ok"])

    def test_scheduler_status_reports_ages(self):
        with (
            patch.object(scheduler, "_thread", FakeThread(True)),
            patch.object(scheduler, "last_tick_at", 100.0),
            patch.object(scheduler, "last_tick_ok_at", 70.0),
        ):
            status = scheduler.scheduler_status(now=115.0)
        self.assertEqual(
            status,
            {
                "alive": True,
                "last_tick_age_sec": 15.0,
                "last_ok_age_sec": 45.0,
            },
        )

    def test_tick_updates_attempt_and_success_heartbeats(self):
        clock = [1000.0]
        fixed_now = datetime(2026, 1, 1, 12, 0, tzinfo=db.TZ)
        with (
            patch.object(scheduler, "time", types.SimpleNamespace(time=lambda: clock[0])),
            patch.object(scheduler, "last_tick_at", None),
            patch.object(scheduler, "last_tick_ok_at", None),
            patch.object(scheduler, "_last_cleanup", 1000.0),
            patch.object(scheduler, "_last_minute", None),
            patch.object(scheduler, "_mature_pending", return_value=0),
            patch.object(scheduler, "_evaluate_degraded_throttled", return_value=[]),
            patch.object(scheduler, "_run_slots"),
            patch.object(scheduler.db, "load_settings", return_value={}),
        ):
            scheduler.tick(now=fixed_now)
            self.assertEqual(scheduler.last_tick_at, 1000.0)
            self.assertEqual(scheduler.last_tick_ok_at, 1000.0)

            clock[0] = 1100.0
            with patch.object(
                scheduler.db, "load_settings", side_effect=RuntimeError("tick boom")
            ):
                with self.assertRaises(RuntimeError):
                    scheduler.tick(now=fixed_now)
            self.assertEqual(scheduler.last_tick_at, 1100.0)
            self.assertEqual(scheduler.last_tick_ok_at, 1000.0)


class EncryptionDegradedTests(HealthzTestBase):
    key_enabled = False

    def test_missing_key_is_degraded_but_http_200(self):
        response = self.get_health()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["checks"]["encryption"], {"ok": False})
        self.assertTrue(body["checks"]["db"]["ok"])
        self.assertTrue(body["checks"]["schema"]["ok"])
        self.assertTrue(body["checks"]["scheduler"]["ok"])

    def test_invalid_key_also_degraded_200(self):
        with patch.dict(os.environ, {"ODAI_CREDENTIAL_KEY": "not-a-fernet-key"}):
            response = self.get_health()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "degraded")
        self.assertFalse(response.json()["checks"]["encryption"]["ok"])

    def test_degraded_encryption_does_not_mask_critical_failure(self):
        with patch.object(scheduler, "last_tick_at", time.time() - 120.0):
            response = self.get_health()
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["status"], "error")
        self.assertFalse(body["checks"]["encryption"]["ok"])
        self.assertFalse(body["checks"]["scheduler"]["ok"])


@contextlib.contextmanager
def temporary_timezone(name):
    old = os.environ.get("TZ")
    os.environ["TZ"] = name
    if hasattr(time, "tzset"):
        time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        if hasattr(time, "tzset"):
            time.tzset()


class BackupFreshnessTests(HealthzTestBase):
    def write_marker(self, payload, path=None):
        target = path or (self.directory / ".last-backup.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload), encoding="utf-8")
        return target

    def test_fresh_marker_is_ok(self):
        now = datetime.now(timezone.utc)
        self.write_marker(
            {
                "timestamp": now.strftime("%Y%m%d-%H%M%S"),
                "created_at": now.isoformat(timespec="seconds"),
                "files": ["panel.db"],
            }
        )
        response = self.get_health()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        backup = body["checks"]["backup"]
        self.assertTrue(backup["ok"])
        self.assertGreaterEqual(backup["age_sec"], 0.0)
        self.assertLess(backup["age_sec"], 60.0)
        self.assertNotIn(str(self.directory), response.text)
        self.assertNotIn(".last-backup.json", response.text)

    def test_naive_utc_marker_is_fresh_in_non_utc_process_timezone(self):
        with temporary_timezone("Asia/Shanghai"):
            now = datetime.now(timezone.utc)
            self.write_marker(
                {
                    "timestamp": now.strftime("%Y%m%d-%H%M%S"),
                    "created_at": now.replace(tzinfo=None).isoformat(
                        timespec="seconds"
                    ),
                    "files": ["panel.db"],
                }
            )
            response = self.get_health()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        backup = body["checks"]["backup"]
        self.assertTrue(backup["ok"])
        self.assertGreaterEqual(backup["age_sec"], 0.0)
        self.assertLess(backup["age_sec"], 60.0)

    def test_plus_eight_offset_marker_age_is_correct_in_non_utc_process_timezone(self):
        with temporary_timezone("Asia/Shanghai"):
            now = datetime.now(timezone.utc)
            shanghai_tz = timezone(timedelta(hours=8))
            fresh = now.astimezone(shanghai_tz)
            self.write_marker(
                {
                    "timestamp": fresh.strftime("%Y%m%d-%H%M%S"),
                    "created_at": fresh.isoformat(timespec="seconds"),
                    "files": ["panel.db"],
                }
            )
            fresh_backup = self.get_health().json()["checks"]["backup"]
            old = (now - timedelta(hours=37)).astimezone(shanghai_tz)
            self.write_marker(
                {
                    "timestamp": old.strftime("%Y%m%d-%H%M%S"),
                    "created_at": old.isoformat(timespec="seconds"),
                    "files": ["panel.db"],
                }
            )
            old_response = self.get_health()
        self.assertTrue(fresh_backup["ok"])
        self.assertGreaterEqual(fresh_backup["age_sec"], 0.0)
        self.assertLess(fresh_backup["age_sec"], 60.0)
        self.assertEqual(old_response.status_code, 200)
        old_body = old_response.json()
        self.assertEqual(old_body["status"], "degraded")
        old_backup = old_body["checks"]["backup"]
        self.assertFalse(old_backup["ok"])
        self.assertGreaterEqual(old_backup["age_sec"], 36 * 3600)

    def test_expired_marker_degrades_but_returns_200(self):
        old = datetime.now(timezone.utc) - timedelta(hours=37)
        self.write_marker(
            {
                "timestamp": old.strftime("%Y%m%d-%H%M%S"),
                "created_at": old.isoformat(timespec="seconds"),
                "files": ["panel.db"],
            }
        )
        response = self.get_health()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "degraded")
        backup = body["checks"]["backup"]
        self.assertFalse(backup["ok"])
        self.assertGreaterEqual(backup["age_sec"], 36 * 3600)

    def test_missing_marker_does_not_degrade(self):
        response = self.get_health()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(
            body["checks"]["backup"], {"ok": None, "age_sec": None}
        )

    def test_unreadable_or_invalid_marker_is_unknown_without_leaking_path(self):
        marker = self.directory / ".last-backup.json"
        marker.write_text("{not-json", encoding="utf-8")
        response = self.get_health()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(
            body["checks"]["backup"], {"ok": None, "age_sec": None}
        )
        self.assertNotIn(str(self.directory), response.text)
        self.assertNotIn(".last-backup.json", response.text)

    def test_marker_path_env_override(self):
        custom = self.directory / "custom-marker.json"
        self.write_marker(
            {"timestamp": time.time(), "files": []}, path=custom
        )
        with patch.dict(os.environ, {"ODAI_BACKUP_MARKER": str(custom)}):
            response = self.get_health()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["checks"]["backup"]["ok"])
        self.assertNotIn(str(custom), response.text)

    def test_expired_backup_does_not_mask_critical_failure(self):
        old = time.time() - 48 * 3600
        self.write_marker({"timestamp": old, "files": []})
        with patch.object(scheduler, "last_tick_at", time.time() - 120.0):
            response = self.get_health()
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["status"], "error")
        self.assertFalse(body["checks"]["backup"]["ok"])
        self.assertFalse(body["checks"]["scheduler"]["ok"])


class VenvHealthTests(HealthzTestBase):
    def write_lock_and_health(self, text):
        lock = self.directory / "requirements.lock"
        lock.write_text(text, encoding="utf-8")
        venv_health.clear_cache()
        with patch.object(venv_health, "DEFAULT_LOCK_PATH", lock):
            return self.get_health()

    def test_matching_lock_reports_ok_with_counts_and_python_version(self):
        version = importlib.metadata.version("fastapi")
        response = self.write_lock_and_health(
            "# lock\nfastapi==%s\n" % version
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(
            body["checks"]["venv"],
            {
                "ok": True,
                "package_count": 1,
                "mismatch_count": 0,
                "python_version": platform.python_version(),
            },
        )

    def test_mismatched_lock_degrades_without_503_or_detail_leaks(self):
        version = importlib.metadata.version("fastapi")
        response = self.write_lock_and_health(
            "fastapi==0.0.0-wrong\nour-secret-package==1.2.3\nmissing-pkg==%s\n"
            % version
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(
            body["checks"]["venv"],
            {
                "ok": False,
                "package_count": 3,
                "mismatch_count": 3,
                "python_version": platform.python_version(),
            },
        )
        self.assertEqual(
            set(body["checks"]["venv"]),
            {"ok", "package_count", "mismatch_count", "python_version"},
        )
        text = response.text
        for forbidden in (
            "fastapi",
            "our-secret-package",
            "missing-pkg",
            str(self.directory),
            "requirements.lock",
        ):
            self.assertNotIn(forbidden, text)

    def test_malformed_or_missing_lock_is_unknown_and_does_not_degrade(self):
        for text in ("not a valid lock line\n", "# only comments\n"):
            with self.subTest(text=text):
                response = self.write_lock_and_health(text)
                self.assertEqual(response.status_code, 200)
                body = response.json()
                self.assertEqual(body["status"], "ok")
                self.assertEqual(
                    body["checks"]["venv"],
                    {
                        "ok": None,
                        "package_count": None,
                        "mismatch_count": None,
                        "python_version": platform.python_version(),
                    },
                )
                self.assertNotIn(str(self.directory), response.text)
                self.assertNotIn("requirements.lock", response.text)
        missing = self.directory / "missing.lock"
        venv_health.clear_cache()
        with patch.object(venv_health, "DEFAULT_LOCK_PATH", missing):
            response = self.get_health()
        self.assertEqual(response.json()["status"], "ok")
        self.assertIsNone(response.json()["checks"]["venv"]["ok"])

    def test_lock_parse_and_result_are_cached_between_requests(self):
        version = importlib.metadata.version("fastapi")
        lock = self.directory / "requirements.lock"
        lock.write_text("fastapi==%s\n" % version, encoding="utf-8")
        venv_health.clear_cache()
        with patch.object(
            venv_health,
            "_read_lock_file",
            wraps=venv_health._read_lock_file,
        ) as read_lock:
            with patch.object(
                venv_health,
                "_installed_versions",
                wraps=venv_health._installed_versions,
            ) as installed:
                first = venv_health.health_status(lock_path=lock)
                second = venv_health.health_status(lock_path=lock)
                self.assertEqual(first, second)
                self.assertEqual(read_lock.call_count, 1)
                self.assertEqual(installed.call_count, 1)
                lock.write_text(
                    "fastapi==0.0.0-changed-version\n", encoding="utf-8"
                )
                refreshed = venv_health.health_status(lock_path=lock)
                self.assertFalse(refreshed["ok"])
                self.assertEqual(refreshed["mismatch_count"], 1)
                self.assertEqual(read_lock.call_count, 2)
                self.assertEqual(installed.call_count, 2)

    def test_venv_mismatch_does_not_mask_critical_failure(self):
        lock = self.directory / "requirements.lock"
        lock.write_text("missing-pkg==1.0\n", encoding="utf-8")
        venv_health.clear_cache()
        with patch.object(venv_health, "DEFAULT_LOCK_PATH", lock):
            response = self.get_health()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "degraded")
            with patch.object(scheduler, "last_tick_at", time.time() - 120.0):
                response = self.get_health()
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["status"], "error")
        self.assertFalse(body["checks"]["venv"]["ok"])
        self.assertFalse(body["checks"]["scheduler"]["ok"])


class RollingProbeTests(unittest.TestCase):
    def test_accepts_200_with_ok_or_degraded_status(self):
        self.assertTrue(rolling.health_response_ok(200, b'{"status":"ok"}'))
        self.assertTrue(
            rolling.health_response_ok(200, '{"status":"degraded"}')
        )
        self.assertTrue(
            rolling.health_response_ok(
                200, {"status": "ok", "checks": {}}
            )
        )

    def test_rejects_bad_status_code_payload_or_health_state(self):
        cases = [
            (503, b'{"status":"error"}'),
            (500, b'{"status":"ok"}'),
            (200, b'{"status":"error"}'),
            (200, b'{"status":"unknown"}'),
            (200, b'{"checks":{}}'),
            (200, b"not json"),
            (200, b""),
            (200, b"[]"),
            (200, b"\xff\xfe"),
            (404, b'{"status":"ok"}'),
        ]
        for status, body in cases:
            with self.subTest(status=status, body=body):
                self.assertFalse(rolling.health_response_ok(status, body))

    def test_probe_target_and_retry_budget(self):
        self.assertEqual(rolling.HEALTH_PATH, "/healthz")
        self.assertLessEqual(rolling.HEALTH_TIMEOUT_SEC, 8.0)
        self.assertIn(rolling.HEALTH_ATTEMPTS, (2, 3))
        worst_case = (
            rolling.HEALTH_ATTEMPTS * rolling.HEALTH_TIMEOUT_SEC
            + (rolling.HEALTH_ATTEMPTS - 1) * rolling.HEALTH_RETRY_INTERVAL_SEC
        )
        self.assertLess(worst_case, rolling.CANDIDATE_TIMEOUT_SEC)


class ReleaseScriptHintTests(unittest.TestCase):
    def test_publish_prints_healthz_and_copyable_rollback_hints(self):
        script = (ROOT / "deploy" / "release.sh").read_text(encoding="utf-8")
        self.assertIn("/healthz", script)
        self.assertIn("bash deploy/release.sh publish $prev_rev", script)
        self.assertIn("Not rolling back automatically", script)
        self.assertIn("prev_rev=$(basename", script)


if __name__ == "__main__":
    unittest.main()
