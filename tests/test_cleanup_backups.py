import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "cleanup_backups.py"


def timestamp_name(index):
    return "202612%02d-%02d0000" % ((index % 28) + 1, index % 24)


def make_backup(base, index, payload_size=16):
    path = base / timestamp_name(index)
    path.mkdir()
    (path / "payload.bin").write_bytes(b"x" * payload_size)
    return path


class BackupCleanupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.base = root / "odai-backups"
        self.base.mkdir()
        self.root = root

    def tearDown(self):
        self._tmp.cleanup()

    def run_cleanup(self, *args, base=None):
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--base",
                str(self.base if base is None else base),
                *[str(arg) for arg in args],
            ],
            capture_output=True,
            text=True,
        )

    def test_keeps_newest_n_and_removes_older(self):
        for i in range(1, 13):
            make_backup(self.base, i)

        result = self.run_cleanup("--keep", "3")

        self.assertEqual(result.returncode, 0, result.stderr)
        for i in range(10, 13):
            self.assertTrue((self.base / timestamp_name(i)).is_dir())
        for i in range(1, 10):
            self.assertFalse((self.base / timestamp_name(i)).exists())
        output = result.stdout.splitlines()
        self.assertIn("kept %s" % (self.base / timestamp_name(12)), output)
        self.assertIn("removed %s" % (self.base / timestamp_name(1)), output)
        summary = output[-1]
        self.assertIn("kept=3", summary)
        self.assertIn("removed=9", summary)
        self.assertIn("freed_bytes=%d" % (9 * 16), summary)

    def test_non_timestamp_entries_are_not_removed(self):
        old = make_backup(self.base, 1)
        new = make_backup(self.base, 2)
        auto = self.base / "auto"
        auto.mkdir()
        (auto / "keep.txt").write_text("auto", encoding="utf-8")
        bak = self.base / "old.bak"
        bak.mkdir()
        (bak / "keep.txt").write_text("bak", encoding="utf-8")
        invalid = self.base / "20261301-000000"
        invalid.mkdir()
        timestamp_file = self.base / timestamp_name(3)
        timestamp_file.write_text("not a directory", encoding="utf-8")

        result = self.run_cleanup("--keep", "1")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(new.is_dir())
        self.assertTrue(auto.is_dir())
        self.assertTrue((auto / "keep.txt").is_file())
        self.assertTrue(bak.is_dir())
        self.assertTrue((bak / "keep.txt").is_file())
        self.assertTrue(invalid.is_dir())
        self.assertTrue(timestamp_file.is_file())

    def test_symlinks_are_not_followed_or_removed(self):
        victim = self.root / "victim"
        victim.mkdir()
        (victim / "important.txt").write_bytes(b"do not touch")

        old = make_backup(self.base, 1)
        (old / "link-out").symlink_to(victim, target_is_directory=True)
        make_backup(self.base, 2)

        timestamp_link = self.base / timestamp_name(0)
        timestamp_link.symlink_to(victim, target_is_directory=True)

        result = self.run_cleanup("--keep", "1")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(timestamp_link.is_symlink())
        self.assertTrue(victim.is_dir())
        self.assertEqual(
            (victim / "important.txt").read_bytes(), b"do not touch"
        )
        self.assertNotIn(
            "removed %s" % timestamp_link, result.stdout.splitlines()
        )

    def test_dry_run_does_not_delete(self):
        for i in range(1, 6):
            make_backup(self.base, i)

        result = self.run_cleanup("--keep", "2", "--dry-run")

        self.assertEqual(result.returncode, 0, result.stderr)
        for i in range(1, 6):
            self.assertTrue((self.base / timestamp_name(i)).is_dir())
        output = result.stdout.splitlines()
        self.assertIn(
            "would-remove %s" % (self.base / timestamp_name(1)), output
        )
        self.assertIn("kept %s" % (self.base / timestamp_name(5)), output)
        self.assertFalse(any(line.startswith("removed ") for line in output))
        summary = output[-1]
        self.assertIn("kept=2", summary)
        self.assertIn("removed=0", summary)
        self.assertIn("would_remove=3", summary)
        self.assertIn("freed_bytes=%d" % (3 * 16), summary)

    def test_missing_base_fails(self):
        missing = self.root / "does-not-exist"

        result = self.run_cleanup(base=missing)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not exist", result.stderr)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
