import datetime
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "backup_db.py"
TIMESTAMP_RE = re.compile(r"^\d{8}-\d{6}$")


def create_db(path, value):
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO items (value) VALUES (?)", (value,))
        conn.commit()
    finally:
        conn.close()


def integrity_check(path):
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("PRAGMA integrity_check").fetchall()
    finally:
        conn.close()


class BackupDbTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.dest = self.root / "backups"

    def tearDown(self):
        self._tmp.cleanup()

    def run_backup(self, *args, env=None):
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--data-dir",
                str(self.data),
                "--dest",
                str(self.dest),
                *[str(arg) for arg in args],
            ],
            capture_output=True,
            text=True,
            env=env,
        )

    def backup_dirs(self):
        if not self.dest.exists():
            return []
        return sorted(
            path
            for path in self.dest.iterdir()
            if path.is_dir() and TIMESTAMP_RE.fullmatch(path.name)
        )

    def test_backup_creates_files_manifest_and_valid_integrity(self):
        create_db(self.data / "panel.db", "panel-value")
        create_db(self.data / "community.sqlite", "community-value")

        result = self.run_backup()

        self.assertEqual(result.returncode, 0, result.stderr)
        dirs = self.backup_dirs()
        self.assertEqual(len(dirs), 1)
        backup_dir = dirs[0]
        manifest_path = backup_dir / "manifest.json"
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertIn("created_at", manifest)
        self.assertEqual(manifest["timestamp"], backup_dir.name)
        entries = {entry["name"]: entry for entry in manifest["files"]}
        self.assertEqual(set(entries), {"panel.db", "community.sqlite"})
        for name, entry in entries.items():
            copy = backup_dir / name
            self.assertTrue(copy.is_file())
            data = copy.read_bytes()
            self.assertEqual(entry["size"], len(data))
            self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(integrity_check(copy), [("ok",)])

        conn = sqlite3.connect(str(backup_dir / "panel.db"))
        try:
            row = conn.execute("SELECT value FROM items").fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], "panel-value")
        self.assertIn("backup ok:", result.stdout)
        self.assertEqual(len(result.stdout.splitlines()), 1)

    def test_missing_database_is_skipped(self):
        create_db(self.data / "panel.db", "only-panel")

        result = self.run_backup()

        self.assertEqual(result.returncode, 0, result.stderr)
        dirs = self.backup_dirs()
        self.assertEqual(len(dirs), 1)
        backup_dir = dirs[0]
        self.assertTrue((backup_dir / "panel.db").is_file())
        self.assertFalse((backup_dir / "community.sqlite").exists())
        manifest = json.loads(
            (backup_dir / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            [entry["name"] for entry in manifest["files"]],
            ["panel.db"],
        )

    def test_retention_prunes_old_and_keeps_recent_and_non_timestamp_entries(self):
        create_db(self.data / "panel.db", "retention")
        now = datetime.datetime.now()
        old_1 = (now - datetime.timedelta(days=40)).strftime("%Y%m%d-%H%M%S")
        old_2 = (now - datetime.timedelta(days=30)).strftime("%Y%m%d-%H%M%S")
        recent = (now - datetime.timedelta(days=1)).strftime("%Y%m%d-%H%M%S")
        timestamp_names = (old_1, old_2, recent)
        for name in timestamp_names:
            path = self.dest / name
            path.mkdir(parents=True)
            (path / "marker.txt").write_text(name, encoding="utf-8")
        manual_dir = self.dest / "manual-archive"
        manual_dir.mkdir()
        (manual_dir / "marker.txt").write_text("keep", encoding="utf-8")
        manual_file = self.dest / "README.txt"
        manual_file.write_text("keep", encoding="utf-8")

        result = self.run_backup("--keep-days", "14", "--keep-min", "2")

        self.assertEqual(result.returncode, 0, result.stderr)
        dirs = self.backup_dirs()
        self.assertEqual(len(dirs), 2)
        new_dir = next(path for path in dirs if path.name not in timestamp_names)
        self.assertFalse((self.dest / old_1).exists())
        self.assertFalse((self.dest / old_2).exists())
        self.assertTrue((self.dest / recent).is_dir())
        self.assertTrue(new_dir.is_dir())
        self.assertTrue(manual_dir.is_dir())
        self.assertTrue(manual_file.is_file())
        self.assertIn("removed=2", result.stdout)

    def test_retention_always_keeps_newest_min_count(self):
        create_db(self.data / "panel.db", "keep-min")
        now = datetime.datetime.now()
        old_kept = (now - datetime.timedelta(days=40)).strftime("%Y%m%d-%H%M%S")
        old_removed = (now - datetime.timedelta(days=50)).strftime(
            "%Y%m%d-%H%M%S"
        )
        for name in (old_kept, old_removed):
            path = self.dest / name
            path.mkdir(parents=True)
            (path / "marker.txt").write_text(name, encoding="utf-8")

        result = self.run_backup("--keep-days", "14", "--keep-min", "2")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.dest / old_kept).is_dir())
        self.assertFalse((self.dest / old_removed).exists())
        self.assertEqual(len(self.backup_dirs()), 2)

    def test_corrupt_source_fails_and_removes_partial_backup(self):
        (self.data / "panel.db").write_bytes(
            b"definitely not a sqlite database " * 100
        )
        create_db(self.data / "community.sqlite", "valid")

        result = self.run_backup()

        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(result.stderr.strip())
        self.assertEqual(self.backup_dirs(), [])

    def test_successful_backup_writes_freshness_marker_without_paths(self):
        create_db(self.data / "panel.db", "panel-marker")
        create_db(self.data / "community.sqlite", "community-marker")

        result = self.run_backup()

        self.assertEqual(result.returncode, 0, result.stderr)
        marker_path = self.data / ".last-backup.json"
        self.assertTrue(marker_path.is_file())
        text = marker_path.read_text(encoding="utf-8")
        marker = json.loads(text)
        self.assertTrue(marker["timestamp"])
        self.assertTrue(marker["created_at"])
        self.assertEqual(
            [entry["name"] for entry in marker["files"]],
            ["panel.db", "community.sqlite"],
        )
        self.assertNotIn(str(self.dest), text)
        self.assertNotIn(str(self.data), text)
        self.assertEqual(marker_path.stat().st_mode & 0o777, 0o644)

    def test_created_at_is_timezone_aware_and_matches_between_manifest_and_marker(self):
        create_db(self.data / "panel.db", "tz-aware")
        before = time.time()

        result = self.run_backup()

        after = time.time()
        self.assertEqual(result.returncode, 0, result.stderr)
        backup_dir = self.backup_dirs()[0]
        manifest = json.loads(
            (backup_dir / "manifest.json").read_text(encoding="utf-8")
        )
        marker = json.loads(
            (self.data / ".last-backup.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["created_at"], marker["created_at"])
        created_at = datetime.datetime.fromisoformat(manifest["created_at"])
        self.assertIsNotNone(created_at.tzinfo)
        self.assertIsNotNone(created_at.utcoffset())
        self.assertGreaterEqual(created_at.timestamp(), before - 1)
        self.assertLessEqual(created_at.timestamp(), after + 1)

    def test_marker_path_env_override(self):
        create_db(self.data / "panel.db", "override")
        custom = self.root / "custom-marker.json"
        env = os.environ.copy()
        env["ODAI_BACKUP_MARKER"] = str(custom)

        result = self.run_backup(env=env)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(custom.is_file())
        self.assertFalse((self.data / ".last-backup.json").exists())

    def test_marker_write_failure_warns_without_failing_backup(self):
        create_db(self.data / "panel.db", "best-effort")
        blocker = self.root / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        env = os.environ.copy()
        env["ODAI_BACKUP_MARKER"] = str(blocker / ".last-backup.json")

        result = self.run_backup(env=env)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("backup ok:", result.stdout)
        self.assertIn("warning:", result.stderr.lower())
        self.assertEqual(len(self.backup_dirs()), 1)


if __name__ == "__main__":
    unittest.main()
