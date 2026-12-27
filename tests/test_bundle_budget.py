import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
if str(DEPLOY) not in sys.path:
    sys.path.insert(0, str(DEPLOY))

import check_bundle_budget  # noqa: E402


def write_bundle(root, html, files):
    root = Path(root)
    assets = root / "static" / "app" / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    for name, size in files.items():
        (assets / name).write_bytes(b"x" * size)
    (root / "static" / "app" / "index.html").write_text(html, encoding="utf-8")
    return root


def write_manifest(root, assets):
    path = Path(root) / "static" / "app" / "build-manifest.json"
    path.write_text(json.dumps({"assets": assets}), encoding="utf-8")


class BundleBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_parse_first_screen_js_refs_only_scripts_and_modulepreload_js(self):
        html = (
            "<script src='/static/app/assets/a.js?v=1'></script>"
            '<link rel="stylesheet" href="/static/app/assets/a.css">'
            '<link href="/static/app/assets/b.js#x" rel="modulepreload">'
            '<link rel="preload" as="script" href="/static/app/assets/c.js">'
            '<link rel="modulepreload stylesheet" href="/static/app/assets/d.css">'
            '<script type="module" src="/static/app/assets/a.js"></script>'
            '<script src="/static/app/assets/not-js.txt"></script>'
        )
        self.assertEqual(
            check_bundle_budget.parse_first_screen_js_refs(html),
            ["/static/app/assets/a.js", "/static/app/assets/b.js"],
        )

    def test_under_budget_passes_and_reports_summary(self):
        write_bundle(
            self.root,
            '<script type="module" src="/static/app/assets/index.js"></script>'
            '<link rel="modulepreload" href="/static/app/assets/vendor.js">'
            '<link rel="stylesheet" href="/static/app/assets/index.css">',
            {"index.js": 1000, "vendor.js": 500, "index.css": 200, "lazy.js": 800},
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ok = check_bundle_budget.check_bundle_budget(self.root)
        self.assertTrue(ok)
        self.assertIn("bundle budget ok", out.getvalue())
        self.assertIn("1500/", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_first_screen_total_over_budget_fails_and_lists_files(self):
        each = (check_bundle_budget.MAX_FIRST_SCREEN_JS_BYTES // 2) + 1
        write_bundle(
            self.root,
            '<script type="module" src="/static/app/assets/index.js"></script>'
            '<link rel="modulepreload" href="/static/app/assets/vendor.js">',
            {"index.js": each, "vendor.js": each},
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ok = check_bundle_budget.check_bundle_budget(self.root)
        self.assertFalse(ok)
        self.assertEqual(out.getvalue(), "")
        text = err.getvalue()
        self.assertIn("first-screen JS total", text)
        self.assertIn("exceeds budget", text)
        self.assertIn("index.js", text)
        self.assertIn("vendor.js", text)
        self.assertIn(str(each), text)

    def test_single_chunk_over_budget_fails_even_if_not_in_index(self):
        lazy_size = check_bundle_budget.MAX_SINGLE_CHUNK_BYTES + 1
        write_bundle(
            self.root,
            '<script type="module" src="/static/app/assets/index.js"></script>',
            {"index.js": 100, "lazy-heavy.js": lazy_size},
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ok = check_bundle_budget.check_bundle_budget(self.root)
        self.assertFalse(ok)
        text = err.getvalue()
        self.assertIn("chunk", text)
        self.assertIn("lazy-heavy.js", text)
        self.assertIn(str(lazy_size), text)
        self.assertIn("index.js", text)

    def test_oversized_stale_chunk_not_in_manifest_passes(self):
        stale_size = check_bundle_budget.MAX_SINGLE_CHUNK_BYTES + 1
        write_bundle(
            self.root,
            '<script type="module" src="/static/app/assets/index.js"></script>',
            {"index.js": 1000, "old-antd-controls.js": stale_size},
        )
        write_manifest(self.root, ["assets/index.js"])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ok = check_bundle_budget.check_bundle_budget(self.root)
        self.assertTrue(ok, err.getvalue())
        self.assertIn("bundle budget ok", out.getvalue())
        self.assertNotIn("old-antd-controls.js", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_oversized_chunk_in_manifest_fails(self):
        lazy_size = check_bundle_budget.MAX_SINGLE_CHUNK_BYTES + 1
        write_bundle(
            self.root,
            '<script type="module" src="/static/app/assets/index.js"></script>',
            {"index.js": 100, "lazy-heavy.js": lazy_size},
        )
        write_manifest(self.root, ["assets/index.js", "assets/lazy-heavy.js"])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ok = check_bundle_budget.check_bundle_budget(self.root)
        self.assertFalse(ok)
        text = err.getvalue()
        self.assertIn("chunk", text)
        self.assertIn("lazy-heavy.js", text)
        self.assertIn(str(lazy_size), text)
        self.assertIn("index.js", text)

    def test_missing_manifest_falls_back_to_full_asset_scan(self):
        lazy_size = check_bundle_budget.MAX_SINGLE_CHUNK_BYTES + 1
        write_bundle(
            self.root,
            '<script type="module" src="/static/app/assets/index.js"></script>',
            {"index.js": 100, "lazy-heavy.js": lazy_size},
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ok = check_bundle_budget.check_bundle_budget(self.root)
        self.assertFalse(ok)
        self.assertIn("lazy-heavy.js", err.getvalue())

    def test_missing_first_screen_asset_fails(self):
        write_bundle(
            self.root,
            '<script type="module" src="/static/app/assets/missing.js"></script>',
            {"index.js": 100},
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ok = check_bundle_budget.check_bundle_budget(self.root)
        self.assertFalse(ok)
        self.assertIn("missing or invalid first-screen assets", err.getvalue())


if __name__ == "__main__":
    unittest.main()
