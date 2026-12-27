import io
import json
import os
import shutil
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

import check_bundle_budget  # noqa: E402
import check_release  # noqa: E402
import frontend_fingerprint  # noqa: E402
import rolling  # noqa: E402

CHECK_RELEASE_SCRIPT = DEPLOY / "check_release.py"
BUILD_MANIFEST_MODULE = ROOT / "frontend" / "build-manifest.mjs"

SAMPLE_FILES = {
    "package.json": b'{"name":"sample-frontend","private":true}\n',
    "package-lock.json": b'{"name":"sample-frontend","lockfileVersion":3}\n',
    "vite.config.js": b'export default { build: { outDir: "../static/app" } };\n',
    "index.html": b'<!doctype html>\r\n<html><body><div id="root"></div></body></html>\n',
    "src/config.js": b"export const config = { value: 1 };\n",
    "src/nested/theme.css": b".card { color: #123456; }\r\n",
    "src/nested/raw.bin": bytes(range(256)),
    "src/\u4e2d\u6587.txt": "\u591a\u5b57\u8282\u5185\u5bb9\n".encode("utf-8"),
}
SAMPLE_FINGERPRINT = "f31bc10a4b2f80003d0b0b7ed6b5d2d80de45ef0999bc9c8116806bee7329d59"


def write_frontend(frontend_dir):
    for relpath, content in SAMPLE_FILES.items():
        path = Path(frontend_dir) / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def make_release(root):
    root = Path(root)
    write_frontend(root / "frontend")
    app_dir = root / "app"
    app_dir.mkdir(parents=True)
    (app_dir / "__init__.py").write_text("", encoding="utf-8")
    (app_dir / "main.py").write_text("VALUE = 1\n", encoding="utf-8")

    static_app = root / "static" / "app"
    assets = static_app / "assets"
    assets.mkdir(parents=True)
    (assets / "index-abc.js").write_text("console.log('ok');\n", encoding="utf-8")
    (assets / "index-abc.css").write_text("body {}\n", encoding="utf-8")
    (static_app / "index.html").write_text(
        '<script type="module" src="/static/app/assets/index-abc.js"></script>\n'
        '<link rel="stylesheet" href="/static/app/assets/index-abc.css">\n',
        encoding="utf-8",
    )
    manifest = {
        "fingerprint": frontend_fingerprint.compute_fingerprint(root / "frontend"),
        "assets": ["assets/index-abc.css", "assets/index-abc.js"],
    }
    (static_app / "build-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )
    return root


def run_check_release(root, *extra, env=None):
    proc_env = dict(os.environ)
    proc_env.pop("ODAI_GATE_PYTHON", None)
    if env:
        proc_env.update(env)
    return subprocess.run(
        [
            sys.executable,
            str(CHECK_RELEASE_SCRIPT),
            "--root",
            str(root),
            *extra,
        ],
        capture_output=True,
        text=True,
        env=proc_env,
        timeout=60,
    )


class FrontendFingerprintTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        write_frontend(self.root)

    def test_python_fixed_fingerprint_vector(self):
        self.assertEqual(
            frontend_fingerprint.compute_fingerprint(self.root),
            SAMPLE_FINGERPRINT,
        )
        files = frontend_fingerprint.collect_fingerprint_files(self.root)
        self.assertIn("package-lock.json", files)
        self.assertIn("src/nested/raw.bin", files)
        self.assertEqual(files, sorted(files, key=lambda value: value.encode("utf-8")))

    def test_javascript_matches_python_on_fixed_sample(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        module_url = BUILD_MANIFEST_MODULE.resolve().as_uri()
        script = (
            "import { computeFingerprint } from %s;"
            "console.log(computeFingerprint(%s));"
            % (json.dumps(module_url), json.dumps(str(self.root)))
        )
        result = subprocess.run(
            [node, "--input-type=module", "-e", script],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), SAMPLE_FINGERPRINT)
        self.assertEqual(
            result.stdout.strip(),
            frontend_fingerprint.compute_fingerprint(self.root),
        )

    def test_fingerprint_changes_when_source_bytes_change(self):
        before = frontend_fingerprint.compute_fingerprint(self.root)
        (self.root / "src" / "config.js").write_bytes(b"export const config = { value: 2 };\n")
        self.assertNotEqual(frontend_fingerprint.compute_fingerprint(self.root), before)


class ReleaseGateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = make_release(Path(tmp.name) / "release")

    def test_parse_index_asset_refs(self):
        html = (
            '<script src="/static/app/assets/a.js?v=1"></script>'
            '<link href="/static/app/assets/b.css#x">'
            '<img src="/static/icons/logo.png">'
            '<script src="/static/app/assets/a.js"></script>'
        )
        self.assertEqual(
            check_release.parse_index_asset_refs(html),
            ["/static/app/assets/a.js", "/static/app/assets/b.css"],
        )

    def test_verify_frontend_passes_for_valid_manifest_and_assets(self):
        self.assertTrue(check_release.verify_frontend(self.root))

    def test_verify_frontend_detects_tampered_manifest_fingerprint(self):
        manifest_path = self.root / "static" / "app" / "build-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["fingerprint"] = "0" * 64
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ok = check_release.verify_frontend(self.root)
        self.assertFalse(ok)
        self.assertIn("fingerprint mismatch", err.getvalue())

    def test_verify_frontend_detects_changed_frontend_source(self):
        (self.root / "frontend" / "src" / "config.js").write_bytes(b"export const config = 0;\n")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ok = check_release.verify_frontend(self.root)
        self.assertFalse(ok)
        self.assertIn("fingerprint mismatch", err.getvalue())

    def test_verify_frontend_detects_missing_index_asset(self):
        (self.root / "static" / "app" / "assets" / "index-abc.js").unlink()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ok = check_release.verify_frontend(self.root)
        self.assertFalse(ok)
        self.assertIn("index.html references missing assets", err.getvalue())
        self.assertIn("/static/app/assets/index-abc.js", err.getvalue())

    def test_verify_frontend_fails_when_bundle_budget_is_exceeded(self):
        oversized = self.root / "static" / "app" / "assets" / "index-abc.js"
        oversized.write_bytes(b"x" * (check_bundle_budget.MAX_FIRST_SCREEN_JS_BYTES + 1))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ok = check_release.verify_frontend(self.root)
        self.assertFalse(ok)
        self.assertIn("bundle budget failed", err.getvalue())
        self.assertIn("index-abc.js", err.getvalue())
        self.assertIn(str(oversized.stat().st_size), err.getvalue())

    def test_verify_frontend_passes_bundle_budget_for_sample_release(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ok = check_release.verify_frontend(self.root)
        self.assertTrue(ok, err.getvalue())
        self.assertIn("bundle budget ok", out.getvalue())

    def test_skip_tests_success_path(self):
        result = run_check_release(self.root, "--skip-tests")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[gate] 1/3 frontend consistency", result.stdout)
        self.assertIn("backend tests skipped", result.stdout)
        self.assertIn("[gate] 3/3 import app.main", result.stdout)
        self.assertIn("[gate] PASS", result.stdout)

    def test_skip_tests_frontend_failure_path(self):
        manifest_path = self.root / "static" / "app" / "build-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["fingerprint"] = "f" * 64
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        result = run_check_release(self.root, "--skip-tests")
        self.assertEqual(result.returncode, 1)
        self.assertIn("frontend gate failed", result.stderr)
        self.assertNotIn("[gate] PASS", result.stdout)
        self.assertNotIn("import app.main ok", result.stdout)

    def test_skip_tests_still_fails_on_import_error(self):
        (self.root / "app" / "main.py").write_text(
            'raise RuntimeError("import exploded")\n', encoding="utf-8"
        )
        result = run_check_release(self.root, "--skip-tests")
        self.assertEqual(result.returncode, 1)
        self.assertIn("import gate failed", result.stderr)
        self.assertIn("import exploded", result.stderr)

    def test_missing_pytest_fails_closed_without_skip(self):
        result = run_check_release(
            self.root,
            env={"ODAI_GATE_PYTHON": "/bin/false"},
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("pytest is not available", result.stderr)


class DrainTimeoutTests(unittest.TestCase):
    def test_drain_expired_boundary(self):
        self.assertFalse(rolling.drain_expired(99.9, 100))
        self.assertTrue(rolling.drain_expired(100, 100))
        self.assertTrue(rolling.drain_expired(100.1, 100))

    def test_drain_timeout_seconds_from_environment(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ODAI_DRAIN_TIMEOUT_SEC", None)
            self.assertEqual(rolling.drain_timeout_seconds(), 120.0)
        with mock.patch.dict(os.environ, {"ODAI_DRAIN_TIMEOUT_SEC": "7.5"}):
            self.assertEqual(rolling.drain_timeout_seconds(), 7.5)
        with mock.patch.dict(os.environ, {"ODAI_DRAIN_TIMEOUT_SEC": "0"}):
            self.assertEqual(rolling.drain_timeout_seconds(), 120.0)
        with mock.patch.dict(os.environ, {"ODAI_DRAIN_TIMEOUT_SEC": "invalid"}):
            self.assertEqual(rolling.drain_timeout_seconds(), 120.0)

    def test_prune_draining_kills_only_expired_workers(self):
        class FakeProc:
            def __init__(self, pid, alive=True):
                self.pid = pid
                self.alive = alive
                self.killed = False

            def poll(self):
                return None if self.alive else 0

            def kill(self):
                self.killed = True
                self.alive = False

            def wait(self, timeout=None):
                if self.alive:
                    raise subprocess.TimeoutExpired("fake", timeout)
                return 0

        expired = FakeProc(101)
        active = FakeProc(102)
        exited = FakeProc(103, alive=False)
        out = io.StringIO()
        with redirect_stdout(out):
            remaining = rolling.prune_draining(
                [(expired, 10.0), (active, 20.0), (exited, 5.0)],
                now=15.0,
            )
        self.assertTrue(expired.killed)
        self.assertIn("101", out.getvalue())
        self.assertFalse(active.killed)
        self.assertEqual(remaining, [(active, 20.0)])


if __name__ == "__main__":
    unittest.main()
