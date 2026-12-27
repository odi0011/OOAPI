import importlib.metadata
import importlib.util
import io
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECK_SCRIPT = ROOT / "deploy" / "check_lock.py"
LOCK_PATH = ROOT / "requirements.lock"
REQUIREMENTS_PATH = ROOT / "requirements.txt"

PRODUCTION_VERSIONS = {
    "annotated-doc": "0.0.7",
    "annotated-types": "0.8.0",
    "anyio": "4.16.0",
    "certifi": "2026.11.20",
    "cffi": "2.1.1",
    "click": "8.5.1",
    "cryptography": "51.0.1",
    "fastapi": "0.168.1",
    "h11": "0.16.0",
    "httpcore": "1.0.9",
    "httpx": "0.29.0",
    "idna": "3.22",
    "opentelemetry-api": "1.46.1",
    "pycparser": "3.12",
    "pydantic": "2.14.4",
    "pydantic-core": "2.50.5",
    "qrcode": "8.2",
    "socksio": "1.0.0",
    "starlette": "1.10.0",
    "typing-inspection": "0.4.5",
    "typing-extensions": "4.16.0",
    "uvicorn": "0.57.0",
    "websockets": "16.1.1",
}


def load_check_lock():
    spec = importlib.util.spec_from_file_location("check_lock", CHECK_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeDistribution:
    def __init__(self, name, version):
        self.metadata = {"Name": name}
        self.version = version


class DependencyLockTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.check_lock = load_check_lock()

    def tearDown(self):
        self._tmp.cleanup()

    def write_lock(self, text):
        path = self.tmp / "requirements.lock"
        path.write_text(text, encoding="utf-8")
        return path

    def test_production_lock_contains_exact_versions(self):
        locked = self.check_lock.parse_lock(LOCK_PATH)
        self.assertEqual(locked, PRODUCTION_VERSIONS)

    def test_parse_lock_supports_comments_blank_lines_and_name_normalization(self):
        path = self.write_lock(
            "# header comment\n"
            "\n"
            "Typing_Extensions==4.16.0  # inline comment\n"
            "pydantic_core==2.50.5\n"
            "PyMuPDF==1.24.0\n"
        )
        locked = self.check_lock.parse_lock(path)
        self.assertEqual(
            locked,
            {
                "typing-extensions": "4.16.0",
                "pydantic-core": "2.50.5",
                "pymupdf": "1.24.0",
            },
        )

    def test_parse_lock_rejects_unsupported_lines_and_conflicts(self):
        for text in (
            "fastapi>=0.115\n",
            "not a requirement\n",
            "fastapi==0.168.1\nfastapi==0.168.2\n",
            "# only comments\n",
        ):
            with self.subTest(text=text):
                path = self.write_lock(text)
                with self.assertRaises(self.check_lock.LockError):
                    self.check_lock.parse_lock(path)

    def test_normalize_name_handles_case_separators_and_repeats(self):
        normalize = self.check_lock.normalize_name
        self.assertEqual(normalize("Requests"), "requests")
        self.assertEqual(normalize("pydantic_core"), "pydantic-core")
        self.assertEqual(normalize("zope.interface"), "zope-interface")
        self.assertEqual(normalize("foo__bar--baz"), "foo-bar-baz")
        self.assertEqual(normalize(" typing_extensions "), "typing-extensions")

    def test_consistent_versions_pass_and_extra_packages_are_ignored(self):
        path = self.write_lock("# test\nFastAPI==0.168.1\npydantic_core==2.50.5\n")
        fake = [
            FakeDistribution("fastapi", "0.168.1"),
            FakeDistribution("pydantic-core", "2.50.5"),
            FakeDistribution("pytest", "9.2.0"),
        ]
        out = io.StringIO()
        err = io.StringIO()
        code = self.check_lock.run_check(path, fake, out=out, err=err)
        self.assertEqual(code, 0)
        self.assertIn("dependency lock ok", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_version_mismatch_fails_with_diff(self):
        path = self.write_lock("fastapi==0.168.1\nuvicorn==0.57.0\n")
        fake = [
            FakeDistribution("fastapi", "0.168.5"),
            FakeDistribution("uvicorn", "0.57.0"),
        ]
        out = io.StringIO()
        err = io.StringIO()
        code = self.check_lock.run_check(path, fake, out=out, err=err)
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("mismatch: fastapi", err.getvalue())
        self.assertIn("0.168.1", err.getvalue())
        self.assertIn("0.168.5", err.getvalue())
        self.assertIn("1 mismatched", err.getvalue())

    def test_missing_package_fails_with_diff(self):
        path = self.write_lock("fastapi==0.168.1\nwebsockets==16.1.1\n")
        fake = [FakeDistribution("fastapi", "0.168.1")]
        out = io.StringIO()
        err = io.StringIO()
        code = self.check_lock.run_check(path, fake, out=out, err=err)
        self.assertEqual(code, 1)
        self.assertIn("missing: websockets==16.1.1", err.getvalue())
        self.assertIn("1 missing", err.getvalue())

    def test_missing_and_mismatched_both_reported(self):
        path = self.write_lock("fastapi==0.168.1\nhttpx==0.29.0\nqrcode==8.2\n")
        fake = [
            FakeDistribution("fastapi", "0.168.5"),
            FakeDistribution("httpx", "0.29.0"),
        ]
        out = io.StringIO()
        err = io.StringIO()
        code = self.check_lock.run_check(path, fake, out=out, err=err)
        self.assertEqual(code, 1)
        text = err.getvalue()
        self.assertIn("missing: qrcode==8.2", text)
        self.assertIn("mismatch: fastapi", text)
        self.assertIn("1 missing, 1 mismatched", text)

    def test_cli_uses_current_interpreter_installed_metadata(self):
        installed = list(importlib.metadata.distributions())
        if not installed:
            self.skipTest("current interpreter has no installed distributions")
        dist = installed[0]
        name = dist.metadata["Name"]
        version = dist.version
        path = self.write_lock("%s==%s\n" % (name, version))
        result = subprocess.run(
            [sys.executable, str(CHECK_SCRIPT), "--lock", str(path)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

        bad_path = self.write_lock("%s==0.0.0-not-installed\n" % name)
        bad = subprocess.run(
            [sys.executable, str(CHECK_SCRIPT), "--lock", str(bad_path)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(bad.returncode, 1)
        self.assertIn("mismatch", bad.stderr)

    def test_python_option_forwards_to_target_interpreter(self):
        installed = list(importlib.metadata.distributions())
        if not installed:
            self.skipTest("current interpreter has no installed distributions")
        dist = installed[0]
        path = self.write_lock("%s==%s\n" % (dist.metadata["Name"], dist.version))
        result = subprocess.run(
            [
                sys.executable,
                str(CHECK_SCRIPT),
                "--python",
                sys.executable,
                "--lock",
                str(path),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dependency lock ok", result.stdout)

    def test_every_direct_requirement_is_locked(self):
        locked = self.check_lock.parse_lock(LOCK_PATH)
        direct = []
        for line in REQUIREMENTS_PATH.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            name = re.split(r"[<>=!~\[; ]", line, 1)[0]
            direct.append(self.check_lock.normalize_name(name))
        self.assertEqual(
            set(direct),
            {"fastapi", "uvicorn", "httpx", "cryptography", "qrcode"},
        )
        for name in direct:
            self.assertIn(name, locked)


if __name__ == "__main__":
    unittest.main()
