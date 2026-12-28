import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
BACKUP_SCRIPT = DEPLOY / "backup_db.py"
RESTORE_SCRIPT = DEPLOY / "restore_drill.py"
if str(DEPLOY) not in sys.path:
    sys.path.insert(0, str(DEPLOY))
import backup_db  # noqa: E402


def clean_env(**overrides):
    env = os.environ.copy()
    for name in (
        "ODAI_BACKUP_MARKER",
        "ODAI_BACKUP_MARKER_PATH",
        "ODAI_BACKUP_ENCRYPTION_KEY_FILE",
        "ODAI_BACKUP_OFFSITE_DIR",
        "ODAI_BACKUP_OFFSITE_TARGET",
        "SIGNIN_PANEL_DATA_DIR",
    ):
        env.pop(name, None)
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = str(value)
    return env


def create_panel(path, marker="fake-panel"):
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
        conn.execute("INSERT INTO users (username) VALUES (?)", ("drill_user",))
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            ("marker", marker),
        )
        conn.commit()
    finally:
        conn.close()


def create_community(path, marker="fake-community"):
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        conn.execute("INSERT INTO kv (k, v) VALUES (?, ?)", ("room2", marker))
        conn.commit()
    finally:
        conn.close()


def write_key(path, key=None, mode=0o600):
    key = key or Fernet.generate_key()
    path.write_bytes(key)
    os.chmod(path, mode)
    return key.decode("ascii")


class BackupEncryptionOffsiteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.dest = self.root / "backups"
        self.work = self.root / "work"
        create_panel(self.data / "panel.db", "panel-secret-value")
        create_community(self.data / "community.sqlite", "community-secret-value")

    def tearDown(self):
        self._tmp.cleanup()

    def run_backup(self, *args, env=None):
        return subprocess.run(
            [
                sys.executable,
                str(BACKUP_SCRIPT),
                "--data-dir",
                str(self.data),
                "--dest",
                str(self.dest),
                *[str(arg) for arg in args],
            ],
            capture_output=True,
            text=True,
            env=env or clean_env(),
        )

    def run_restore(self, *args, env=None):
        return subprocess.run(
            [
                sys.executable,
                str(RESTORE_SCRIPT),
                "--data-dir",
                str(self.data),
                *[str(arg) for arg in args],
            ],
            capture_output=True,
            text=True,
            env=env or clean_env(),
        )

    def backup_dirs(self, base=None):
        base = base or self.dest
        if not base.is_dir():
            return []
        return sorted(path for path in base.iterdir() if path.is_dir())

    def test_encrypted_backup_roundtrip_with_restore_drill_and_no_key_leak(self):
        key_file = self.root / "backup.fernet.key"
        key_text = write_key(key_file)
        env = clean_env(ODAI_BACKUP_ENCRYPTION_KEY_FILE=key_file)

        result = self.run_backup(env=env)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("backup ok:", result.stdout)
        self.assertIn("encrypted=fernet", result.stdout)
        self.assertNotIn(key_text, result.stdout + result.stderr)
        backup_dir = self.backup_dirs()[0]
        manifest_text = (backup_dir / "manifest.json").read_text(encoding="utf-8")
        manifest = json.loads(manifest_text)
        self.assertTrue(manifest["encrypted"])
        self.assertEqual(manifest["encryption"], "fernet")
        self.assertNotIn(key_text, manifest_text)
        marker_text = (self.data / ".last-backup.json").read_text(encoding="utf-8")
        self.assertTrue(json.loads(marker_text)["encrypted"])
        self.assertNotIn(key_text, marker_text)
        for name in ("panel.db", "community.sqlite"):
            stored = (backup_dir / name).read_bytes()
            self.assertFalse(stored.startswith(b"SQLite format 3\x00"))
            self.assertNotIn(b"panel-secret-value", stored)
            self.assertNotIn(b"community-secret-value", stored)
            entry = next(
                item for item in manifest["files"] if item["name"] == name
            )
            self.assertEqual(entry["sha256"], hashlib.sha256(stored).hexdigest())
            self.assertEqual(entry["size"], len(stored))

        restore = self.run_restore(
            "--backup-dir", backup_dir, "--work-dir", self.work, env=env
        )

        self.assertEqual(restore.returncode, 0, restore.stderr)
        self.assertIn("summary: status=ok", restore.stdout)
        self.assertNotIn(key_text, restore.stdout + restore.stderr)
        self.assertTrue((self.work / "panel.db").read_bytes().startswith(
            b"SQLite format 3\x00"
        ))
        conn = sqlite3.connect(str(self.work / "panel.db"))
        try:
            row = conn.execute(
                "SELECT value FROM settings WHERE key='marker'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], "panel-secret-value")
        conn = sqlite3.connect(str(self.work / "community.sqlite"))
        try:
            row = conn.execute("SELECT v FROM kv WHERE k='room2'").fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], "community-secret-value")

    def test_encrypted_backup_fails_with_wrong_or_missing_key(self):
        key_file = self.root / "backup.fernet.key"
        write_key(key_file)
        env = clean_env(ODAI_BACKUP_ENCRYPTION_KEY_FILE=key_file)
        backup = self.run_backup(env=env)
        self.assertEqual(backup.returncode, 0, backup.stderr)
        backup_dir = self.backup_dirs()[0]
        before = (backup_dir / "panel.db").read_bytes()

        wrong_key = self.root / "wrong.fernet.key"
        wrong_text = write_key(wrong_key)
        wrong = self.run_restore(
            "--backup-dir",
            backup_dir,
            "--work-dir",
            self.work,
            env=clean_env(ODAI_BACKUP_ENCRYPTION_KEY_FILE=wrong_key),
        )
        self.assertNotEqual(wrong.returncode, 0)
        output = wrong.stdout + wrong.stderr
        self.assertIn("decrypt", output.lower())
        self.assertNotIn(wrong_text, output)
        self.assertFalse((self.work / "panel.db").exists())

        missing = self.run_restore(
            "--backup-dir",
            backup_dir,
            "--work-dir",
            self.root / "work-missing",
            env=clean_env(),
        )
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("ODAI_BACKUP_ENCRYPTION_KEY_FILE", missing.stderr)
        self.assertEqual((backup_dir / "panel.db").read_bytes(), before)

    def test_key_file_permission_warning_is_emitted_without_leaking_key(self):
        key_file = self.root / "wide.fernet.key"
        key_text = write_key(key_file, mode=0o644)
        result = self.run_backup(
            env=clean_env(ODAI_BACKUP_ENCRYPTION_KEY_FILE=key_file)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("permissions are too open", result.stderr)
        self.assertNotIn(key_text, result.stdout + result.stderr)
        manifest = json.loads(
            (self.backup_dirs()[0] / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertTrue(manifest["encrypted"])

    def test_unconfigured_encryption_behavior_is_unchanged(self):
        result = self.run_backup(env=clean_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("encrypted=", result.stdout)
        backup_dir = self.backup_dirs()[0]
        manifest = json.loads(
            (backup_dir / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertNotIn("encrypted", manifest)
        self.assertNotIn("encryption", manifest)
        marker = json.loads(
            (self.data / ".last-backup.json").read_text(encoding="utf-8")
        )
        self.assertNotIn("encrypted", marker)
        self.assertNotIn("offsite", marker)
        self.assertTrue(
            (backup_dir / "panel.db").read_bytes().startswith(
                b"SQLite format 3\x00"
            )
        )
        restore = self.run_restore(
            "--backup-dir",
            backup_dir,
            "--work-dir",
            self.work,
            env=clean_env(),
        )
        self.assertEqual(restore.returncode, 0, restore.stderr)
        self.assertIn("summary: status=ok", restore.stdout)

    def test_offsite_copy_verifies_sha256_and_records_success_in_marker(self):
        offsite = self.root / "offsite"
        env = clean_env(ODAI_BACKUP_OFFSITE_DIR=offsite)
        result = self.run_backup(env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("offsite=ok", result.stdout)
        primary = self.backup_dirs()[0]
        copies = self.backup_dirs(offsite)
        self.assertEqual([path.name for path in copies], [primary.name])
        copy_dir = copies[0]
        self.assertEqual((copy_dir / "panel.db").read_bytes(), (primary / "panel.db").read_bytes())
        self.assertEqual(
            (copy_dir / "community.sqlite").read_bytes(),
            (primary / "community.sqlite").read_bytes(),
        )
        self.assertEqual(
            (copy_dir / "manifest.json").read_bytes(),
            (primary / "manifest.json").read_bytes(),
        )
        manifest = json.loads(
            (copy_dir / "manifest.json").read_text(encoding="utf-8")
        )
        for entry in manifest["files"]:
            data = (copy_dir / entry["name"]).read_bytes()
            self.assertEqual(len(data), entry["size"])
            self.assertEqual(hashlib.sha256(data).hexdigest(), entry["sha256"])
        marker_text = (self.data / ".last-backup.json").read_text(encoding="utf-8")
        marker = json.loads(marker_text)
        offsite_status = marker["offsite"]
        self.assertTrue(offsite_status["configured"])
        self.assertTrue(offsite_status["ok"])
        self.assertIsNone(offsite_status["last_error"])
        self.assertEqual(
            offsite_status["last_success_at"],
            offsite_status["last_attempt_at"],
        )
        self.assertNotIn(str(offsite), marker_text)
        self.assertNotIn(str(self.dest), marker_text)
        self.assertEqual(copy_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual((copy_dir / "panel.db").stat().st_mode & 0o777, 0o600)

    def test_offsite_failure_does_not_fail_primary_and_preserves_last_success(self):
        blocker = self.root / "offsite-blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        previous_success = "2026-01-02T03:04:05+00:00"
        marker_path = self.data / ".last-backup.json"
        marker_path.write_text(
            json.dumps(
                {
                    "timestamp": "20260102-030405",
                    "created_at": previous_success,
                    "files": [],
                    "offsite": {
                        "configured": True,
                        "ok": True,
                        "last_attempt_at": previous_success,
                        "last_success_at": previous_success,
                        "last_error": None,
                    },
                }
            ),
            encoding="utf-8",
        )
        result = self.run_backup(
            env=clean_env(ODAI_BACKUP_OFFSITE_DIR=blocker)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("backup ok:", result.stdout)
        self.assertIn("offsite=failed", result.stdout)
        self.assertIn("warning: offsite copy failed", result.stderr)
        self.assertEqual(len(self.backup_dirs()), 1)
        primary = self.backup_dirs()[0]
        self.assertTrue((primary / "panel.db").is_file())
        self.assertEqual(self.backup_dirs(blocker), [])
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        status = marker["offsite"]
        self.assertFalse(status["ok"])
        self.assertTrue(status["last_error"])
        self.assertEqual(status["last_success_at"], previous_success)
        self.assertNotIn(str(blocker), marker_path.read_text(encoding="utf-8"))

    def test_offsite_checksum_mismatch_fails_and_cleans_partial_copy(self):
        backup_dir = self.root / "manual-backup"
        backup_dir.mkdir()
        source = backup_dir / "panel.db"
        source.write_bytes(b"not a real database but hashed")
        digest, size = backup_db._sha256_and_size(source)
        manifest_files = [
            {
                "name": "panel.db",
                "size": size,
                "sha256": ("0" * 64),
            }
        ]
        (backup_dir / "manifest.json").write_text(
            json.dumps({"timestamp": "20260101-010101", "files": manifest_files}),
            encoding="utf-8",
        )
        offsite = self.root / "offsite-bad"
        with self.assertRaises(RuntimeError) as caught:
            backup_db._copy_offsite(
                backup_dir, offsite, "20260101-010101", manifest_files
            )
        self.assertIn("sha256", str(caught.exception))
        self.assertFalse((offsite / "20260101-010101").exists())
        self.assertEqual(list(offsite.iterdir()), [])
        self.assertEqual(backup_db._sha256_and_size(source)[0], digest)


if __name__ == "__main__":
    unittest.main()
