import importlib.metadata
import io
import os
import platform
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
if str(DEPLOY) not in sys.path:
    sys.path.insert(0, str(DEPLOY))

import check_release  # noqa: E402
import check_venv  # noqa: E402

CHECK_VENV_SCRIPT = DEPLOY / "check_venv.py"


def sample_distribution():
    for dist in importlib.metadata.distributions():
        try:
            name = dist.metadata["Name"]
        except (KeyError, TypeError):
            continue
        version = str(dist.version)
        if name and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+!-]*", version):
                return name, version
    raise unittest.SkipTest("no installed distribution available")


def make_fake_venv(base, target_name=".venv-20261228c", link_name=".venv"):
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    target = base / target_name
    (target / "bin").mkdir(parents=True, exist_ok=True)
    python = target / "bin" / "python"
    python.write_text(
        "#!/bin/sh\nexec %s \"$@\"\n" % shlex.quote(sys.executable),
        encoding="utf-8",
    )
    python.chmod(0o755)
    link = base / link_name
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(target_name)
    return link, target


class CheckVenvTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.link, self.target = make_fake_venv(self.base)
        self.name, self.version = sample_distribution()
        self.lock = self.base / "requirements.lock"
        self.lock.write_text("%s==%s\n" % (self.name, self.version), encoding="utf-8")
        self.requirements = self.base / "requirements.txt"
        self.requirements.write_text("%s>=0\n" % self.name, encoding="utf-8")

    def run_check_venv(self, *args):
        env = dict(os.environ)
        env.pop("ODAI_VENV_DIR", None)
        env.pop("ODAI_VENV_PYTHON", None)
        return subprocess.run(
            [sys.executable, str(CHECK_VENV_SCRIPT), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )

    def base_args(self):
        return [
            "--venv",
            str(self.link),
            "--lock",
            str(self.lock),
            "--requirements",
            str(self.requirements),
            "--checker",
            str(DEPLOY / "check_lock.py"),
            "--label",
            "publish",
        ]

    def test_valid_symlink_records_target_python_version_and_lock_result(self):
        result = self.run_check_venv(*self.base_args())
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn("venv check [publish]: symlink %s -> .venv-20261228c" % self.link, out)
        self.assertIn("resolved %s" % self.target, out)
        self.assertIn("Python %s" % platform.python_version(), out)
        self.assertIn("lock ok", out)
        self.assertIn("1 packages, 0 mismatches", out)
        self.assertIn("dependency lock ok", out)
        self.assertIn("dependency requirements ok", out)

    def test_missing_venv_fails_closed_unless_allow_missing(self):
        missing = self.base / "does-not-exist" / ".venv"
        args = [
            "--venv",
            str(missing),
            "--lock",
            str(self.lock),
            "--checker",
            str(DEPLOY / "check_lock.py"),
        ]
        failed = self.run_check_venv(*args)
        self.assertEqual(failed.returncode, 1)
        self.assertIn("does not exist", failed.stderr)

        allowed = self.run_check_venv(*args, "--allow-missing")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn("Warning", allowed.stderr)
        self.assertIn("local/no-venv mode", allowed.stderr)

    def test_non_symlink_fails_closed_unless_explicitly_allowed(self):
        real_venv = self.base / ".venv-real"
        make_fake_venv(self.base, target_name=".venv-real", link_name=".venv-other")
        args = [
            "--venv",
            str(real_venv),
            "--lock",
            str(self.lock),
            "--checker",
            str(DEPLOY / "check_lock.py"),
        ]
        failed = self.run_check_venv(*args)
        self.assertEqual(failed.returncode, 1)
        self.assertIn("not a symlink", failed.stderr)

        allowed = self.run_check_venv(*args, "--allow-non-symlink")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn("not a symlink", allowed.stderr)
        self.assertIn("lock ok", allowed.stdout)

    def test_broken_symlink_fails_closed(self):
        broken = self.base / ".venv-broken-link"
        broken.symlink_to(".venv-missing-target")
        result = self.run_check_venv(
            "--venv",
            str(broken),
            "--lock",
            str(self.lock),
            "--checker",
            str(DEPLOY / "check_lock.py"),
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not point to an existing directory", result.stderr)

    def test_missing_python_in_venv_fails_closed(self):
        empty_target = self.base / ".venv-empty"
        (empty_target / "bin").mkdir(parents=True)
        link = self.base / ".venv-empty-link"
        link.symlink_to(".venv-empty")
        result = self.run_check_venv(
            "--venv",
            str(link),
            "--lock",
            str(self.lock),
            "--checker",
            str(DEPLOY / "check_lock.py"),
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("python executable not found", result.stderr)

    def test_lock_mismatch_reports_failure_without_silently_passing(self):
        self.lock.write_text("%s==0.0.0-wrong\n" % self.name, encoding="utf-8")
        result = self.run_check_venv(*self.base_args())
        self.assertEqual(result.returncode, 1)
        self.assertIn("mismatch:", result.stderr)
        self.assertIn("lock FAILED", result.stderr)
        self.assertIn("1 mismatches", result.stderr)
        self.assertNotIn("lock ok", result.stdout)

    def test_missing_lock_fails_closed(self):
        self.lock.unlink()
        result = self.run_check_venv(*self.base_args())
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot read lock", result.stderr)


class ReleaseGateVenvTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "release"
        self.root.mkdir()
        self.venv_link, self.venv_target = make_fake_venv(self.base)
        self.name, self.version = sample_distribution()
        self.lock = self.root / "requirements.lock"
        self.lock.write_text("%s==%s\n" % (self.name, self.version), encoding="utf-8")

    def test_verify_venv_uses_configured_venv_and_lock(self):
        env = {
            "ODAI_VENV_DIR": str(self.venv_link),
        }
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("ODAI_VENV_PYTHON", None)
            os.environ.pop("ODAI_RELEASE_VENV_CHECKED", None)
            ok = check_release.verify_venv(self.root, out, err)
        self.assertTrue(ok, err.getvalue())
        self.assertIn("venv check [gate]", out.getvalue())
        self.assertIn("Python %s" % platform.python_version(), out.getvalue())
        self.assertIn("lock ok", out.getvalue())
        self.assertEqual(err.getvalue(), "")

        self.lock.write_text("%s==0.0.0-wrong\n" % self.name, encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("ODAI_VENV_PYTHON", None)
            os.environ.pop("ODAI_RELEASE_VENV_CHECKED", None)
            ok = check_release.verify_venv(self.root, out, err)
        self.assertFalse(ok)
        self.assertIn("lock FAILED", err.getvalue())

    def test_verify_venv_skips_local_no_venv_without_error(self):
        missing_parent = self.base / "no-such-dir"
        out, err = io.StringIO(), io.StringIO()
        env = dict(os.environ)
        for name in ("ODAI_VENV_DIR", "ODAI_VENV_PYTHON", "ODAI_RELEASE_VENV_CHECKED"):
            env.pop(name, None)
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(
                check_release,
                "DEFAULT_VENV_DIR",
                str(missing_parent / ".venv"),
            ):
                ok = check_release.verify_venv(self.root, out, err)
        self.assertTrue(ok)
        self.assertIn("local/no-venv mode", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_verify_venv_respects_already_checked_flag(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(
            os.environ, {"ODAI_RELEASE_VENV_CHECKED": "1"}, clear=False
        ):
            ok = check_release.verify_venv(self.root, out, err)
        self.assertTrue(ok)
        self.assertIn("already checked by release.sh", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_run_gate_stops_before_frontend_when_venv_check_fails(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(check_release, "verify_venv", return_value=False):
            with mock.patch.object(check_release, "verify_frontend") as frontend:
                rc = check_release.run_gate(self.root, skip_tests=True, out=out, err=err)
        self.assertEqual(rc, 1)
        frontend.assert_not_called()

    def test_release_script_has_venv_checks_and_rollback_guidance(self):
        script = (DEPLOY / "release.sh").read_text(encoding="utf-8")
        for fragment in (
            "deploy/check_venv.py",
            "--allow-missing",
            "--allow-non-symlink",
            "ODAI_RELEASE_VENV_CHECKED=1",
            "Rollback blocked",
            "sudo systemctl restart signin-panel.service",
            "rollback venv:",
        ):
            self.assertIn(fragment, script)
        syntax = subprocess.run(
            ["bash", "-n", str(DEPLOY / "release.sh")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)


if __name__ == "__main__":
    unittest.main()
