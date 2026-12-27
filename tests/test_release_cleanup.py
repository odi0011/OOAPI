import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "cleanup_releases.py"


def release_name(index):
    return "%040x" % index


def make_release(base, index, mtime):
    path = base / release_name(index)
    path.mkdir()
    (path / "marker.txt").write_text(str(index), encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


class ReleaseCleanupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def run_cleanup(self, *args):
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--base",
                str(self.base),
                *[str(arg) for arg in args],
            ],
            capture_output=True,
            text=True,
        )

    def test_keeps_newest_n_and_removes_older(self):
        for i in range(1, 13):
            make_release(self.base, i, 1_000 + i)
        (self.base / "active").symlink_to(self.base / release_name(12))

        result = self.run_cleanup("--keep", "3")

        self.assertEqual(result.returncode, 0, result.stderr)
        for i in range(10, 13):
            self.assertTrue((self.base / release_name(i)).is_dir())
        for i in range(1, 10):
            self.assertFalse((self.base / release_name(i)).exists())
        output = result.stdout.splitlines()
        self.assertEqual(len(output), 12)
        self.assertIn("kept %s" % (self.base / release_name(12)), output)
        self.assertIn("removed %s" % (self.base / release_name(1)), output)

    def test_never_removes_active_or_candidate_targets(self):
        for i in range(1, 9):
            make_release(self.base, i, 1_000 + i)
        (self.base / "active").symlink_to(self.base / release_name(1))
        (self.base / "candidate").symlink_to(self.base / release_name(2))

        result = self.run_cleanup("--keep", "2")

        self.assertEqual(result.returncode, 0, result.stderr)
        for i in (1, 2, 7, 8):
            self.assertTrue((self.base / release_name(i)).is_dir())
        for i in (3, 4, 5, 6):
            self.assertFalse((self.base / release_name(i)).exists())
        self.assertTrue((self.base / "active").is_symlink())
        self.assertTrue((self.base / "candidate").is_symlink())
        self.assertEqual(
            os.path.realpath(self.base / "active"),
            os.path.realpath(self.base / release_name(1)),
        )
        self.assertIn(
            "kept %s" % (self.base / release_name(1)),
            result.stdout.splitlines(),
        )

    def test_dry_run_does_not_delete(self):
        for i in range(1, 6):
            make_release(self.base, i, 1_000 + i)
        (self.base / "active").symlink_to(self.base / release_name(5))

        result = self.run_cleanup("--keep", "2", "--dry-run")

        self.assertEqual(result.returncode, 0, result.stderr)
        for i in range(1, 6):
            self.assertTrue((self.base / release_name(i)).is_dir())
        output = result.stdout.splitlines()
        self.assertIn("would-remove %s" % (self.base / release_name(1)), output)
        self.assertIn("would-remove %s" % (self.base / release_name(3)), output)
        self.assertIn("kept %s" % (self.base / release_name(5)), output)
        self.assertFalse(any(line.startswith("removed ") for line in output))

    def test_non_hex_entries_and_files_are_left_alone(self):
        old = make_release(self.base, 1, 1_000)
        make_release(self.base, 2, 2_000)
        (self.base / "active").symlink_to(self.base / release_name(2))

        non_hex_dir = self.base / "not-a-release"
        non_hex_dir.mkdir()
        short_hex = self.base / ("a" * 39)
        short_hex.mkdir()
        long_hex = self.base / ("b" * 41)
        long_hex.mkdir()
        hex_file = self.base / ("c" * 40)
        hex_file.write_text("file", encoding="utf-8")
        hex_symlink = self.base / ("d" * 40)
        hex_symlink.symlink_to(non_hex_dir)

        result = self.run_cleanup("--keep", "1")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(non_hex_dir.is_dir())
        self.assertTrue(short_hex.is_dir())
        self.assertTrue(long_hex.is_dir())
        self.assertTrue(hex_file.is_file())
        self.assertTrue(hex_symlink.is_symlink())
        self.assertTrue(hex_symlink.is_dir())

    def test_invalid_keep_fails_without_deleting(self):
        for i in range(1, 4):
            make_release(self.base, i, 1_000 + i)

        for value in ("0", "-1"):
            result = self.run_cleanup("--keep", value)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("--keep", result.stderr)
            for i in range(1, 4):
                self.assertTrue((self.base / release_name(i)).is_dir())


if __name__ == "__main__":
    unittest.main()
