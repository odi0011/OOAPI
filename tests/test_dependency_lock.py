import importlib.metadata
import importlib.util
import io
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
    "fastapi": "0.169.0",
    "h11": "0.16.0",
    "httpcore": "1.0.9",
    "httpcore2": "2.18.2",
    "httpx": "0.29.0",
    "httpx2": "2.18.2",
    "idna": "3.22",
    "opentelemetry-api": "1.46.2",
    "psycopg": "3.3.11",
    "psycopg-binary": "3.3.11",
    "psycopg-pool": "3.3.4",
    "pycparser": "3.12",
    "pydantic": "2.14.4",
    "pydantic-core": "2.50.5",
    "qrcode": "8.3.1",
    "socksio": "1.0.0",
    "starlette": "1.11.2",
    "truststore": "0.10.5",
    "typing-inspection": "0.4.5",
    "typing-extensions": "4.16.0",
    "uvicorn": "0.58.0",
    "websockets": "17.4",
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

    def write_requirements(self, text):
        path = self.tmp / "requirements.txt"
        path.write_text(text, encoding="utf-8")
        return path

    def test_production_lock_contains_exact_versions(self):
        locked = self.check_lock.parse_lock(LOCK_PATH)
        self.assertEqual(locked, PRODUCTION_VERSIONS)

    def test_httpx2_and_transitive_dependencies_are_locked_for_testclient(self):
        locked = self.check_lock.parse_lock(LOCK_PATH)
        self.assertEqual(locked["httpx2"], "2.18.2")
        self.assertEqual(locked["httpcore2"], "2.18.2")
        self.assertEqual(locked["truststore"], "0.10.5")
        # Production code still keeps httpx[socks] while TestClient uses httpx2.
        self.assertEqual(locked["httpx"], "0.29.0")
        self.assertEqual(locked["socksio"], "1.0.0")
        direct = self.check_lock.parse_requirements(REQUIREMENTS_PATH)
        self.assertIn("httpx2", direct)
        self.assertIn("httpx", direct)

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
        path = self.write_lock("fastapi==0.168.1\nwebsockets==17.4\n")
        fake = [FakeDistribution("fastapi", "0.168.1")]
        out = io.StringIO()
        err = io.StringIO()
        code = self.check_lock.run_check(path, fake, out=out, err=err)
        self.assertEqual(code, 1)
        self.assertIn("missing: websockets==17.4", err.getvalue())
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
        direct = self.check_lock.parse_requirements(REQUIREMENTS_PATH)
        self.assertEqual(
            set(direct),
            {"fastapi", "uvicorn", "httpx", "httpx2", "cryptography", "qrcode",
             "psycopg", "psycopg-binary", "psycopg-pool"},
        )
        for name in direct:
            self.assertIn(name, locked)
        missing, below = self.check_lock.compare_requirement_bounds(direct, locked)
        self.assertEqual(missing, [])
        self.assertEqual(below, [])

    def test_requirements_lower_bounds_satisfied_pass(self):
        lock_path = self.write_lock(
            "FastAPI==0.169.0\nuvicorn==0.58.0\nqrcode==8.3.1\n"
        )
        requirements_path = self.write_requirements(
            "# direct dependencies\n"
            "fastapi>=0.169  # inline comment\n"
            "uvicorn>=0.58\n"
            "qrcode>=8.3\n"
        )
        fake = [
            FakeDistribution("fastapi", "0.169.0"),
            FakeDistribution("uvicorn", "0.58.0"),
            FakeDistribution("qrcode", "8.3.1"),
        ]
        out = io.StringIO()
        err = io.StringIO()
        code = self.check_lock.run_check(
            lock_path,
            fake,
            out=out,
            err=err,
            requirements_path=requirements_path,
        )
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("dependency lock ok", out.getvalue())
        self.assertIn("dependency requirements ok", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_requirements_lock_below_lower_bound_fails(self):
        lock_path = self.write_lock("fastapi==0.168.1\n")
        requirements_path = self.write_requirements("fastapi>=0.169\n")
        fake = [FakeDistribution("fastapi", "0.168.1")]
        out = io.StringIO()
        err = io.StringIO()
        code = self.check_lock.run_check(
            lock_path,
            fake,
            out=out,
            err=err,
            requirements_path=requirements_path,
        )
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("requirement below minimum: fastapi", err.getvalue())
        self.assertIn("0.168.1", err.getvalue())
        self.assertIn(">=0.169", err.getvalue())
        self.assertIn("1 below minimum", err.getvalue())

    def test_requirements_lock_missing_package_fails(self):
        lock_path = self.write_lock("uvicorn==0.58.0\n")
        requirements_path = self.write_requirements(
            "uvicorn>=0.58\nfastapi>=0.169\n"
        )
        fake = [FakeDistribution("uvicorn", "0.58.0")]
        out = io.StringIO()
        err = io.StringIO()
        code = self.check_lock.run_check(
            lock_path,
            fake,
            out=out,
            err=err,
            requirements_path=requirements_path,
        )
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("requirement missing: fastapi>=0.169", err.getvalue())
        self.assertIn("1 missing", err.getvalue())

    def test_malformed_requirements_line_errors_with_exit_2(self):
        lock_path = self.write_lock("fastapi==0.169.0\n")
        requirements_path = self.write_requirements(
            "fastapi>=0.169\nnot a valid requirement line\n"
        )
        out = io.StringIO()
        err = io.StringIO()
        code = self.check_lock.run_check(
            lock_path,
            [FakeDistribution("fastapi", "0.169.0")],
            out=out,
            err=err,
            requirements_path=requirements_path,
        )
        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("error:", err.getvalue())
        self.assertIn(":2: expected 'name>=minimum-version'", err.getvalue())
        with self.assertRaises(self.check_lock.RequirementError):
            self.check_lock.parse_requirements(requirements_path)

    def test_version_comparison_boundaries(self):
        compare = self.check_lock.compare_versions
        self.assertEqual(compare("0.169", "0.169.0"), 0)
        self.assertEqual(compare("0.169.0", "0.169"), 0)
        self.assertEqual(compare("8.3", "8.3.1"), -1)
        self.assertEqual(compare("8.3.1", "8.3"), 1)
        self.assertEqual(compare("8.3.1", "8.3.1"), 0)
        self.assertEqual(compare("2026.11.20", "2026.11.9"), 1)
        self.assertEqual(compare("2026.11.20", "2026.11.20"), 0)
        # Non-numeric segments are handled conservatively: a suffix-bearing
        # version does not claim to satisfy the plain numeric floor.
        self.assertLess(compare("1.0rc1", "1.0"), 0)
        self.assertLess(compare("1.0.post1", "1.0"), 0)
        self.assertGreater(compare("1.0beta", "1.0alpha"), 0)

    def test_python_option_forwards_requirements(self):
        installed = list(importlib.metadata.distributions())
        if not installed:
            self.skipTest("current interpreter has no installed distributions")
        dist = installed[0]
        name = dist.metadata["Name"]
        version = dist.version
        lock_path = self.write_lock("%s==%s\n" % (name, version))
        requirements_path = self.write_requirements("%s>=%s\n" % (name, version))
        result = subprocess.run(
            [
                sys.executable,
                str(CHECK_SCRIPT),
                "--python",
                sys.executable,
                "--lock",
                str(lock_path),
                "--requirements",
                str(requirements_path),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dependency lock ok", result.stdout)
        self.assertIn("dependency requirements ok", result.stdout)

    def test_testclient_uses_httpx2_without_deprecation_warning(self):
        if importlib.util.find_spec("httpx2") is None:
            self.skipTest(
                "httpx2 not installed in this interpreter; install requirements.lock "
                "in an isolated venv to run the TestClient no-warning assertion"
            )
        code = (
            "import warnings\n"
            "from starlette.exceptions import StarletteDeprecationWarning\n"
            "warnings.simplefilter('error', StarletteDeprecationWarning)\n"
            "warnings.simplefilter('error', DeprecationWarning)\n"
            "from starlette.applications import Starlette\n"
            "from starlette.responses import PlainTextResponse\n"
            "from starlette.routing import Route\n"
            "from starlette.testclient import TestClient\n"
            "import starlette.testclient as testclient_module\n"
            "assert testclient_module.httpx.__name__ == 'httpx2'\n"
            "async def home(request):\n"
            "    return PlainTextResponse('ok')\n"
            "with TestClient(Starlette(routes=[Route('/', home)])) as client:\n"
            "    response = client.get('/')\n"
            "    assert response.status_code == 200\n"
            "    assert response.text == 'ok'\n"
        )
        result = subprocess.run(
            [sys.executable, "-W", "error::DeprecationWarning", "-c", code],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_release_script_warns_on_stage_requirements_diff_and_checks_lower_bounds(self):
        script = (ROOT / "deploy" / "release.sh").read_text(encoding="utf-8")
        self.assertIn(
            '"$dest/deploy/check_lock.py" --lock "$dest/requirements.lock" '
            '--requirements "$dest/requirements.txt"',
            script,
        )
        self.assertIn("if ! cmp -s", script)
        self.assertIn("Warning: requirements.txt differs", script)
        self.assertNotIn("\n    cmp \"$base/active/requirements.txt\"", script)


if __name__ == "__main__":
    unittest.main()
