"""Integrity cache writes belong only to the configured primary database."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app import db, db_maintenance as maintenance


class IntegrityCachePathTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.primary = self.root / "panel.db"
        self.alternate = self.root / "alternate.db"
        self.enterContext(patch.multiple(db, DATA_DIR=self.root, DB_PATH=self.primary))
        self.enterContext(patch.multiple(maintenance, _last_result=None, _last_result_path=None))
        for path in (self.primary, self.alternate):
            with closing(sqlite3.connect(path)) as conn:
                conn.executescript(
                    "CREATE TABLE parents (id INTEGER PRIMARY KEY);"
                    "CREATE TABLE children (parent_id INTEGER REFERENCES parents(id));"
                )

    def corrupt_fkey(self, path):
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("INSERT INTO children(parent_id) VALUES(999)")
            conn.commit()

    def persisted(self):
        with closing(sqlite3.connect(self.primary)) as conn:
            raw = conn.execute("SELECT value FROM health_cache WHERE key='integrity'").fetchone()
        return json.loads(raw[0])

    def clear_memory(self):
        with maintenance._state_lock:
            maintenance._last_result = None
            maintenance._last_result_path = None

    def test_alternate_failure_keeps_primary_cache_and_alternate_bytes(self):
        primary = maintenance.run_integrity_check(now="2026-01-01 01:00:00")
        self.assertTrue(primary["ok"])
        self.assertEqual(self.persisted(), primary)
        self.corrupt_fkey(self.alternate)
        alternate_before = self.alternate.read_bytes()
        alternate = maintenance.run_integrity_check(
            path=self.alternate, now="2026-01-01 02:00:00"
        )
        self.assertFalse(alternate["ok"])
        self.assertTrue(any("foreign_key" in f for f in alternate["failures"]))
        self.assertEqual(alternate["databases"], {"main": "failed", "community": "not_present"})
        self.assertEqual(maintenance.cached_integrity_result(self.alternate), alternate)
        self.assertEqual(self.alternate.read_bytes(), alternate_before)
        self.assertEqual(self.persisted(), primary)
        self.assertTrue(maintenance.integrity_status()["ok"])
        self.assertEqual(maintenance.integrity_status()["last_check_at"], primary["checked_at"])
        self.clear_memory()
        self.assertIsNone(maintenance.cached_integrity_result(self.alternate))
        self.assertTrue(maintenance.integrity_status()["ok"])
        self.assertEqual(maintenance.integrity_status()["last_check_at"], primary["checked_at"])

    def test_default_and_canonical_path_aliases_still_persist(self):
        alias = self.root / ".." / self.root.name / self.primary.name
        for idx, path in enumerate((None, "", self.primary, alias)):
            with self.subTest(path=path):
                result = maintenance.run_integrity_check(
                    path=path, now=f"2026-01-01 0{idx}:00:00"
                )
                self.assertTrue(result["ok"])
                self.assertEqual(self.persisted(), result)
                self.clear_memory()
                self.assertEqual(maintenance.integrity_status()["last_check_at"], result["checked_at"])
        self.corrupt_fkey(self.primary)
        result = maintenance.run_integrity_check(path=alias, now="2026-01-01 05:00:00")
        self.assertFalse(result["ok"])
        self.assertEqual(self.persisted(), result)

    def test_missing_and_memory_path_do_not_replace_primary_cache(self):
        for path in (self.root / "missing.db", ":memory:"):
            with self.subTest(path=path):
                primary = maintenance.run_integrity_check(now="2026-01-01 01:00:00")
                self.assertTrue(primary["ok"])
                result = maintenance.run_integrity_check(path=path, now="2026-01-01 02:00:00")
                self.assertFalse(result["ok"])
                self.assertIn("database file missing", result["failures"][0])
                self.assertEqual(maintenance.cached_integrity_result(path), result)
                self.assertFalse(Path(path).is_file())
                self.assertEqual(self.persisted(), primary)

    def test_primary_persistence_failure_keeps_in_memory_result(self):
        with (
            patch.object(db, "db", side_effect=sqlite3.OperationalError("synthetic")),
            self.assertLogs("signin_panel.db_maintenance", level="WARNING") as emitted,
        ):
            result = maintenance.run_integrity_check(now="2026-01-01 01:00:00")
        self.assertTrue(result["ok"])
        self.assertEqual(maintenance.cached_integrity_result(), result)
        self.assertIn("integrity cache save failed", "\n".join(emitted.output))
        self.assertNotIn("synthetic", "\n".join(emitted.output))
