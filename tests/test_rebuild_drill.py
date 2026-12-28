import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
BACKUP_SCRIPT = DEPLOY / "backup_db.py"
REBUILD_SCRIPT = DEPLOY / "rebuild_drill.py"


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


def make_fake_data(data_dir):
    init_script = """
import os
import sqlite3
from app import db
db.init_db()
panel_path = os.path.join(os.environ["SIGNIN_PANEL_DATA_DIR"], "panel.db")
panel = sqlite3.connect(panel_path)
panel.execute("CREATE TABLE IF NOT EXISTS drill_marker (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
panel.execute("INSERT OR REPLACE INTO drill_marker (k, v) VALUES ('source', 'local-fake-panel')")
panel.commit()
panel.close()
path = os.path.join(os.environ["SIGNIN_PANEL_DATA_DIR"], "community.sqlite")
conn = sqlite3.connect(path)
conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
conn.execute("INSERT OR REPLACE INTO kv (k, v) VALUES ('room2', 'local-fake-community')")
conn.commit()
conn.close()
"""
    result = subprocess.run(
        [sys.executable, "-c", init_script],
        cwd=str(ROOT),
        env=clean_env(SIGNIN_PANEL_DATA_DIR=data_dir),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr)


class RebuildDrillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._class_tmp = tempfile.TemporaryDirectory()
        cls.class_root = Path(cls._class_tmp.name)
        fake_data = cls.class_root / "fake-data"
        fake_data.mkdir()
        make_fake_data(fake_data)
        cls.backup_base = cls.class_root / "backups"
        result = subprocess.run(
            [
                sys.executable,
                str(BACKUP_SCRIPT),
                "--data-dir",
                str(fake_data),
                "--dest",
                str(cls.backup_base),
            ],
            env=clean_env(),
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr)
        dirs = [
            path
            for path in cls.backup_base.iterdir()
            if path.is_dir() and re.fullmatch(r"\d{8}-\d{6}", path.name)
        ]
        if len(dirs) != 1:
            raise RuntimeError("expected one fake backup directory")
        cls.backup_dir = dirs[0]

    @classmethod
    def tearDownClass(cls):
        cls._class_tmp.cleanup()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.prod_data = self.root / "prod-data"
        self.prod_data.mkdir()
        self.prod_sentinel = self.prod_data / "panel.db"
        self.prod_sentinel.write_bytes(b"PRODUCTION_SENTINEL_DO_NOT_TOUCH")

    def tearDown(self):
        self._tmp.cleanup()

    def run_rebuild(self, *args, env=None):
        return subprocess.run(
            [sys.executable, str(REBUILD_SCRIPT), *[str(arg) for arg in args]],
            capture_output=True,
            text=True,
            env=env or clean_env(),
        )

    def test_local_fake_data_rebuild_succeeds_with_timings_and_force(self):
        target = self.root / "target"
        target.mkdir()
        (target / "stale.txt").write_text("old-content", encoding="utf-8")
        report_path = self.root / "rebuild-report.json"
        backup_panel_before = (self.backup_dir / "panel.db").read_bytes()

        result = self.run_rebuild(
            "--backup-dir",
            self.backup_base,
            "--target-dir",
            target,
            "--data-dir",
            self.prod_data,
            "--report",
            report_path,
            "--force",
            "--startup-timeout",
            "30",
        )

        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("summary: status=ok", result.stdout)
        self.assertRegex(result.stdout, r"restore=\d+\.\d{3}s")
        self.assertRegex(result.stdout, r"startup=\d+\.\d{3}s")
        self.assertRegex(result.stdout, r"verify=\d+\.\d{3}s")
        self.assertRegex(result.stdout, r"total=\d+\.\d{3}s")
        self.assertFalse((target / "stale.txt").exists())
        self.assertTrue((target / "code" / "app" / "main.py").is_file())
        restored_panel = sqlite3.connect(str(target / "data" / "panel.db"))
        try:
            marker_row = restored_panel.execute(
                "SELECT v FROM drill_marker WHERE k='source'"
            ).fetchone()
        finally:
            restored_panel.close()
        self.assertEqual(marker_row[0], "local-fake-panel")
        restored_community = sqlite3.connect(
            str(target / "data" / "community.sqlite")
        )
        try:
            community_row = restored_community.execute(
                "SELECT v FROM kv WHERE k='room2'"
            ).fetchone()
        finally:
            restored_community.close()
        self.assertEqual(community_row[0], "local-fake-community")
        self.assertEqual(
            self.prod_sentinel.read_bytes(), b"PRODUCTION_SENTINEL_DO_NOT_TOUCH"
        )
        self.assertEqual(
            (self.backup_dir / "panel.db").read_bytes(), backup_panel_before
        )

        report_text = report_path.read_text(encoding="utf-8")
        report = json.loads(report_text)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["backup_timestamp"], self.backup_dir.name)
        self.assertEqual(
            set(report["files"]), {"panel.db", "community.sqlite"}
        )
        self.assertFalse(report["encrypted"])
        self.assertEqual(report["server"]["mode"], "uvicorn")
        self.assertEqual(report["interpreter"]["mode"], "reused")
        for key in ("healthz", "home", "auth"):
            self.assertTrue(report["checks"][key]["ok"], key)
        timings = report["timings"]
        for key in (
            "restore_sec",
            "startup_sec",
            "verify_sec",
            "total_sec",
        ):
            self.assertIn(key, timings)
            self.assertIsInstance(timings[key], (int, float))
            self.assertGreaterEqual(timings[key], 0.0)
        self.assertGreater(timings["total_sec"], 0.0)
        self.assertGreaterEqual(
            timings["total_sec"] + 1e-3,
            timings["restore_sec"]
            + timings["startup_sec"]
            + timings["verify_sec"],
        )

        env_file = target / "drill.env"
        self.assertTrue(env_file.is_file())
        self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)
        env_text = env_file.read_text(encoding="utf-8")
        self.assertIn("SYNTHETIC", env_text)
        self.assertIn("NOT PRODUCTION", env_text)
        credential_line = next(
            line
            for line in env_text.splitlines()
            if line.startswith("ODAI_CREDENTIAL_KEY=")
        )
        credential_key = credential_line.split("=", 1)[1]
        self.assertTrue(credential_key)
        combined = result.stdout + result.stderr + report_text
        self.assertNotIn(credential_key, combined)
        self.assertNotIn("drill-only-fake-password-not-production", combined)

    def test_rebuild_drill_refuses_data_dir_overlap_even_with_force(self):
        targets = [self.prod_data / "nested-target", self.prod_data]
        for index, target in enumerate(targets):
            with self.subTest(target=str(target)):
                result = self.run_rebuild(
                    "--backup-dir",
                    self.backup_dir,
                    "--target-dir",
                    target,
                    "--data-dir",
                    self.prod_data,
                    "--force",
                    "--startup-timeout",
                    "5",
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("refusing", result.stderr)
                self.assertNotIn("summary: status=ok", result.stdout)
                self.assertEqual(
                    self.prod_sentinel.read_bytes(),
                    b"PRODUCTION_SENTINEL_DO_NOT_TOUCH",
                )
                if index == 0:
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(
                        sorted(path.name for path in self.prod_data.iterdir()),
                        ["panel.db"],
                    )

    def test_rebuild_drill_refuses_non_empty_target_without_force(self):
        target = self.root / "existing-target"
        target.mkdir()
        keep = target / "keep.txt"
        keep.write_text("keep-me", encoding="utf-8")

        result = self.run_rebuild(
            "--backup-dir",
            self.backup_dir,
            "--target-dir",
            target,
            "--data-dir",
            self.prod_data,
            "--startup-timeout",
            "5",
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to overwrite non-empty target", result.stderr)
        self.assertTrue(keep.is_file())
        self.assertEqual(keep.read_text(encoding="utf-8"), "keep-me")
        self.assertFalse((target / "code").exists())
        self.assertEqual(
            self.prod_sentinel.read_bytes(), b"PRODUCTION_SENTINEL_DO_NOT_TOUCH"
        )


if __name__ == "__main__":
    unittest.main()
