import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "restore_drill.py"
SECRET_PANEL = "SECRET_PANEL_ROW_SHOULD_NOT_BE_PRINTED"
SECRET_COMMUNITY = "SECRET_COMMUNITY_ROW_SHOULD_NOT_BE_PRINTED"
SECRET_SETTING = "SECRET_SETTING_SHOULD_NOT_BE_PRINTED"


def create_panel(path, marker="fresh"):
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT);
            CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, user_id INTEGER);
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            """
        )
        conn.execute("INSERT INTO users (username) VALUES (?)", (SECRET_PANEL,))
        conn.execute(
            "INSERT INTO accounts (name) VALUES (?)", (SECRET_PANEL,)
        )
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id) VALUES (?, ?)",
            (SECRET_PANEL, 1),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            ("drill_marker", marker),
        )
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)", ("secret", SECRET_SETTING))
        conn.commit()
    finally:
        conn.close()


def create_community(path):
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO kv (k, v) VALUES (?, ?)", ("room2", SECRET_COMMUNITY)
        )
        conn.commit()
    finally:
        conn.close()


def write_manifest(backup_dir, timestamp=None):
    files = []
    for name in ("panel.db", "community.sqlite"):
        path = backup_dir / name
        if not path.is_file():
            continue
        data = path.read_bytes()
        files.append(
            {
                "name": name,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    manifest = {
        "timestamp": timestamp or backup_dir.name,
        "created_at": "2026-01-01T00:00:00",
        "files": files,
    }
    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    return manifest


def make_backup(root, name="20260101-010101", marker="fresh", community=True):
    backup_dir = root / name
    backup_dir.mkdir(parents=True, exist_ok=True)
    create_panel(backup_dir / "panel.db", marker)
    if community:
        create_community(backup_dir / "community.sqlite")
    write_manifest(backup_dir)
    return backup_dir


class RestoreDrillTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.production = self.data / "panel.db"
        self.production.write_bytes(b"PRODUCTION_SENTINEL_DO_NOT_OVERWRITE")

    def tearDown(self):
        self._tmp.cleanup()

    def run_drill(self, *args, env=None):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *[str(arg) for arg in args]],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_normal_drill_passes_and_does_not_touch_production(self):
        backup = make_backup(self.root / "backups")
        work = self.root / "work"
        backup_panel_before = (backup / "panel.db").read_bytes()

        result = self.run_drill(
            "--backup-dir",
            backup,
            "--work-dir",
            work,
            "--data-dir",
            self.data,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout + result.stderr
        self.assertIn("summary: status=ok", result.stdout)
        self.assertRegex(
            result.stdout, r"step resolve-backup: ok \(\d+\.\d{3}s\)"
        )
        self.assertRegex(result.stdout, r"step checksum: ok \(\d+\.\d{3}s\)")
        self.assertRegex(result.stdout, r"step integrity: ok \(\d+\.\d{3}s\)")
        self.assertRegex(result.stdout, r"step tables: ok \(\d+\.\d{3}s\)")
        self.assertIn("tables panel.db:", result.stdout)
        self.assertIn("users=1", result.stdout)
        self.assertIn("accounts=1", result.stdout)
        self.assertIn("sessions=1", result.stdout)
        self.assertIn("settings=2", result.stdout)
        self.assertIn("tables community.sqlite:", result.stdout)
        self.assertIn("kv=1", result.stdout)
        for secret in (SECRET_PANEL, SECRET_COMMUNITY, SECRET_SETTING):
            self.assertNotIn(secret, output)
        self.assertEqual(
            (work / "panel.db").read_bytes(),
            (backup / "panel.db").read_bytes(),
        )
        self.assertEqual(
            (work / "community.sqlite").read_bytes(),
            (backup / "community.sqlite").read_bytes(),
        )
        self.assertEqual(work.stat().st_mode & 0o777, 0o700)
        self.assertEqual((backup / "panel.db").read_bytes(), backup_panel_before)
        self.assertEqual(
            self.production.read_bytes(),
            b"PRODUCTION_SENTINEL_DO_NOT_OVERWRITE",
        )

    def test_sha256_mismatch_fails(self):
        backup = make_backup(self.root / "backups")
        data = bytearray((backup / "panel.db").read_bytes())
        data[-1] ^= 0xFF
        (backup / "panel.db").write_bytes(bytes(data))
        work = self.root / "work"

        result = self.run_drill(
            "--backup-dir",
            backup,
            "--work-dir",
            work,
            "--data-dir",
            self.data,
        )

        self.assertNotEqual(result.returncode, 0)
        output = result.stdout + result.stderr
        self.assertIn("sha256", output)
        self.assertIn("summary: status=failed", result.stdout)
        self.assertFalse((work / "panel.db").exists())
        self.assertEqual(
            self.production.read_bytes(),
            b"PRODUCTION_SENTINEL_DO_NOT_OVERWRITE",
        )

    def test_integrity_failure_fails(self):
        backup = make_backup(self.root / "backups")
        (backup / "panel.db").write_bytes(b"not a sqlite database " * 100)
        write_manifest(backup)
        work = self.root / "work"

        result = self.run_drill(
            "--backup-dir",
            backup,
            "--work-dir",
            work,
            "--data-dir",
            self.data,
        )

        self.assertNotEqual(result.returncode, 0)
        output = result.stdout + result.stderr
        self.assertIn("step integrity: failed", result.stdout)
        self.assertIn("status=failed", result.stdout)
        self.assertIn("panel.db", output)

    def test_missing_panel_table_fails_and_is_reported(self):
        backup = make_backup(self.root / "backups")
        conn = sqlite3.connect(str(backup / "panel.db"))
        try:
            conn.execute("DROP TABLE users")
            conn.commit()
        finally:
            conn.close()
        write_manifest(backup)

        result = self.run_drill(
            "--backup-dir",
            backup,
            "--work-dir",
            self.root / "work",
            "--data-dir",
            self.data,
        )

        self.assertNotEqual(result.returncode, 0)
        output = result.stdout + result.stderr
        self.assertIn("missing key tables", output)
        self.assertIn("users", output)

    def test_missing_community_table_fails_and_is_reported(self):
        backup = make_backup(self.root / "backups")
        conn = sqlite3.connect(str(backup / "community.sqlite"))
        try:
            conn.execute("DROP TABLE kv")
            conn.commit()
        finally:
            conn.close()
        write_manifest(backup)

        result = self.run_drill(
            "--backup-dir",
            backup,
            "--work-dir",
            self.root / "work",
            "--data-dir",
            self.data,
        )

        self.assertNotEqual(result.returncode, 0)
        output = result.stdout + result.stderr
        self.assertIn("missing key tables", output)
        self.assertIn("kv", output)
        self.assertIn("community.sqlite", output)

    def test_work_dir_inside_data_dir_is_refused(self):
        backup = make_backup(self.root / "backups")
        work = self.data / "restore-drill"

        result = self.run_drill(
            "--backup-dir",
            backup,
            "--work-dir",
            work,
            "--data-dir",
            self.data,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(work.exists())
        self.assertIn("refusing", result.stderr)
        self.assertEqual(
            self.production.read_bytes(),
            b"PRODUCTION_SENTINEL_DO_NOT_OVERWRITE",
        )

    def test_work_dir_equal_to_backup_dir_is_refused(self):
        backup = make_backup(self.root / "backups")
        before = (backup / "panel.db").read_bytes()

        result = self.run_drill(
            "--backup-dir",
            backup,
            "--work-dir",
            backup,
            "--data-dir",
            self.data,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing", result.stderr)
        self.assertEqual((backup / "panel.db").read_bytes(), before)

    def test_work_dir_inside_data_dir_from_environment_is_refused(self):
        backup = make_backup(self.root / "backups")
        work = self.data / "nested" / "restore"
        env = os.environ.copy()
        env["SIGNIN_PANEL_DATA_DIR"] = str(self.data)

        result = self.run_drill(
            "--backup-dir",
            backup,
            "--work-dir",
            work,
            env=env,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(work.exists())
        self.assertIn("refusing", result.stderr)

    def test_latest_valid_timestamp_backup_is_selected(self):
        base = self.root / "auto"
        base.mkdir()
        make_backup(base, "20260101-010101", marker="old")
        newest = make_backup(base, "20261231-235959", marker="new")
        make_backup(base, "not-a-timestamp", marker="ignored")
        make_backup(base, "20269999-999999", marker="invalid-date")
        work = self.root / "work"

        result = self.run_drill(
            "--backup-dir",
            base,
            "--work-dir",
            work,
            "--data-dir",
            self.data,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("20261231-235959", result.stdout)
        conn = sqlite3.connect(str(work / "panel.db"))
        try:
            row = conn.execute(
                "SELECT value FROM settings WHERE key='drill_marker'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], "new")
        self.assertEqual(
            (work / "panel.db").read_bytes(),
            (newest / "panel.db").read_bytes(),
        )


if __name__ == "__main__":
    unittest.main()
