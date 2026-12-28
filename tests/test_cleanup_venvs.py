import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "cleanup_venvs.py"


def load_cleanup_module():
    spec = importlib.util.spec_from_file_location("cleanup_venvs", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class VenvCleanupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.base = self.root / "signin-panel"
        self.base.mkdir()
        self.proc_root = self.root / "proc"
        self.proc_root.mkdir()

    def make_venv(self, name, mtime):
        path = self.base / name
        path.mkdir()
        (path / "marker.txt").write_text(name, encoding="utf-8")
        os.utime(path, (mtime, mtime))
        return path

    def set_current(self, name):
        link = self.base / ".venv"
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(name)

    def fake_process(self, pid, argv=None, exe=None, env=None):
        proc = self.proc_root / str(pid)
        proc.mkdir()
        if argv is not None:
            (proc / "cmdline").write_bytes(
                b"\0".join(arg.encode("utf-8") for arg in argv) + b"\0"
            )
        if exe is not None:
            (proc / "exe").symlink_to(exe)
        if env is not None:
            (proc / "environ").write_bytes(
                b"\0".join(item.encode("utf-8") for item in env) + b"\0"
            )
        return proc

    def run_cleanup(self, *args):
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--base",
                str(self.base),
                "--proc-root",
                str(self.proc_root),
                *[str(arg) for arg in args],
            ],
            capture_output=True,
            text=True,
        )

    def test_default_is_dry_run_and_keeps_current_plus_configured_old(self):
        for index, name in enumerate(
            (
                ".venv-20261225",
                ".venv-20261226",
                ".venv-20261227",
                ".venv-20261228",
                ".venv-20261228b",
            ),
            1,
        ):
            self.make_venv(name, 1_000 + index)
        self.set_current(".venv-20261228b")
        self.make_venv(".venv-20261228c", 1_100)
        self.set_current(".venv-20261228c")

        result = self.run_cleanup()

        self.assertEqual(result.returncode, 0, result.stderr)
        for entry in self.base.iterdir():
            if entry.name != ".venv":
                self.assertTrue(entry.is_dir(), entry)
        output = result.stdout.splitlines()
        self.assertIn(
            "kept %s (current .venv target)" % (self.base / ".venv-20261228c"),
            output,
        )
        # Default --keep 2 keeps the next two newest old venvs.
        self.assertIn("kept %s (keep 2)" % (self.base / ".venv-20261228b"), output)
        self.assertIn("kept %s (keep 2)" % (self.base / ".venv-20261228"), output)
        self.assertIn("would-remove %s" % (self.base / ".venv-20261227"), output)
        self.assertFalse(any(line.startswith("removed ") for line in output))
        self.assertIn("mode=dry-run", output[-1])
        self.assertIn("removed=0", output[-1])

    def test_apply_removes_only_unprotected_old_venvs(self):
        for index, name in enumerate(
            (
                ".venv-20261225",
                ".venv-20261226",
                ".venv-20261227",
                ".venv-20261228",
                ".venv-20261228b",
                ".venv-20261228c",
            ),
            1,
        ):
            self.make_venv(name, 1_000 + index)
        self.set_current(".venv-20261228c")
        nonmatching_dir = self.base / "old-venv"
        nonmatching_dir.mkdir()
        nonmatching_file = self.base / ".venv-not-a-dir"
        nonmatching_file.write_text("file", encoding="utf-8")
        victim = self.root / "victim"
        victim.mkdir()
        (victim / "important.txt").write_text("keep", encoding="utf-8")
        symlink_candidate = self.base / ".venv-symlink"
        symlink_candidate.symlink_to(victim, target_is_directory=True)

        result = self.run_cleanup("--apply", "--keep", "2")

        self.assertEqual(result.returncode, 0, result.stderr)
        for name in (
            ".venv-20261228c",
            ".venv-20261228b",
            ".venv-20261228",
            "old-venv",
        ):
            self.assertTrue((self.base / name).is_dir(), name)
        for name in (
            ".venv-20261225",
            ".venv-20261226",
            ".venv-20261227",
        ):
            self.assertFalse((self.base / name).exists(), name)
        self.assertTrue((self.base / ".venv").is_symlink())
        self.assertEqual(os.readlink(self.base / ".venv"), ".venv-20261228c")
        self.assertTrue(nonmatching_file.is_file())
        self.assertTrue(symlink_candidate.is_symlink())
        self.assertTrue((victim / "important.txt").is_file())
        self.assertIn("skipping symlink candidate", result.stderr)
        output = result.stdout.splitlines()
        self.assertIn("removed %s" % (self.base / ".venv-20261225"), output)
        self.assertIn("mode=apply", output[-1])
        self.assertIn("removed=3", output[-1])

    def test_process_referenced_venv_is_protected(self):
        self.make_venv(".venv-20261225", 1_000)
        self.make_venv(".venv-20261226", 1_001)
        self.make_venv(".venv-20261227", 1_002)
        self.make_venv(".venv-20261228", 1_003)
        self.set_current(".venv-20261228")
        referenced = self.base / ".venv-20261225"
        self.fake_process(101, exe=referenced / "bin" / "python")
        self.fake_process(
            102,
            argv=["/opt/python", "-m", "uvicorn"],
            env=["VIRTUAL_ENV=%s" % (self.base / ".venv-20261226")],
        )

        result = self.run_cleanup("--apply", "--keep", "1")

        self.assertEqual(result.returncode, 0, result.stderr)
        for name in (
            ".venv-20261228",
            ".venv-20261227",
            ".venv-20261226",
            ".venv-20261225",
        ):
            self.assertTrue((self.base / name).is_dir(), name)
        output = result.stdout.splitlines()
        self.assertIn(
            "protected %s (referenced by pid 101)" % referenced,
            output,
        )
        self.assertIn(
            "protected %s (referenced by pid 102)" % (self.base / ".venv-20261226"),
            output,
        )

    def test_apply_requires_valid_current_venv_symlink(self):
        self.make_venv(".venv-20261225", 1_000)
        self.make_venv(".venv-20261226", 1_001)
        self.make_venv(".venv-20261227", 1_002)
        broken = self.base / ".venv"
        broken.symlink_to(".venv-missing")

        result = self.run_cleanup("--apply", "--keep", "1")

        self.assertEqual(result.returncode, 1)
        self.assertIn("refusing to delete anything", result.stderr)
        for name in (".venv-20261225", ".venv-20261226", ".venv-20261227"):
            self.assertTrue((self.base / name).is_dir(), name)
        self.assertTrue(broken.is_symlink())

        dry = self.run_cleanup("--keep", "1")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("Warning:", dry.stderr)
        self.assertIn("would-remove", dry.stdout)

    def test_invalid_keep_and_conflicting_modes_fail_without_deleting(self):
        self.make_venv(".venv-20261225", 1_000)
        self.make_venv(".venv-20261226", 1_001)
        self.set_current(".venv-20261226")

        for value in ("0", "-1"):
            result = self.run_cleanup("--apply", "--keep", value)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("--keep", result.stderr)
        conflict = self.run_cleanup("--apply", "--dry-run")
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn("cannot be combined", conflict.stderr)
        self.assertTrue((self.base / ".venv-20261225").is_dir())

    def test_removal_guardrails_reject_symlink_file_outside_and_bad_name(self):
        cleanup = load_cleanup_module()
        base_real = os.path.realpath(self.base)
        good = self.make_venv(".venv-good", 1_000)
        cleanup._validate_removal_target(str(good), base_real)

        victim = self.root / "victim"
        victim.mkdir()
        link = self.base / ".venv-link"
        link.symlink_to(victim, target_is_directory=True)
        with self.assertRaises(ValueError):
            cleanup._validate_removal_target(str(link), base_real)

        plain_file = self.base / ".venv-file"
        plain_file.write_text("x", encoding="utf-8")
        with self.assertRaises(ValueError):
            cleanup._validate_removal_target(str(plain_file), base_real)

        nested = self.base / "nested" / ".venv-nested"
        nested.mkdir(parents=True)
        with self.assertRaises(ValueError):
            cleanup._validate_removal_target(str(nested), base_real)

        bad_name = self.base / "bad-name"
        bad_name.mkdir()
        with self.assertRaises(ValueError):
            cleanup._validate_removal_target(str(bad_name), base_real)

        with self.assertRaises(ValueError):
            cleanup._validate_removal_target(self.base, base_real)


if __name__ == "__main__":
    unittest.main()
