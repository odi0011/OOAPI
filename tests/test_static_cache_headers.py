"""Static asset Cache-Control regression tests."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import db, gateway_db, main, platform_db


class StaticCacheHeadersTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        self.enterContext(
            patch.multiple(db, DATA_DIR=directory, DB_PATH=directory / "panel.db")
        )
        self.enterContext(patch.object(main, "_balance_cache", {}))
        db.init_db()
        main.notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def test_hashed_assets_are_immutable(self):
        assets_dir = main.STATIC_DIR / "app" / "assets"
        hashed = [
            path
            for path in assets_dir.iterdir()
            if path.is_file()
            and main._HASHED_STATIC_ASSET_RE.match(f"/static/app/assets/{path.name}")
        ]
        self.assertTrue(hashed, "built hashed assets must exist")
        for path in hashed[:3]:
            response = self.client.get(f"/static/app/assets/{path.name}")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.headers.get("cache-control"),
                main.STATIC_CACHE_IMMUTABLE,
                path.name,
            )

    def test_unhashed_static_resources_use_bounded_cache(self):
        samples = [
            main.STATIC_DIR / "icons" / "odai-logo.png",
            main.STATIC_DIR / "avatars" / "lorelei-01.svg",
            main.STATIC_DIR / "vendor" / "tailwind.js",
            main.STATIC_DIR / "app" / "build-manifest.json",
        ]
        for path in samples:
            self.assertTrue(path.is_file(), path)
            rel = path.relative_to(main.STATIC_DIR).as_posix()
            response = self.client.get(f"/static/{rel}")
            self.assertEqual(response.status_code, 200, rel)
            self.assertEqual(
                response.headers.get("cache-control"),
                main.STATIC_CACHE_PUBLIC,
                rel,
            )

    def test_html_and_spa_routes_stay_no_cache(self):
        for path in ("/", "/start", "/community", "/static/app/index.html"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers.get("cache-control"), "no-cache")

    def test_missing_static_asset_is_not_immutable(self):
        response = self.client.get("/static/app/assets/missing-abc12345.js")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("immutable", response.headers.get("cache-control", ""))

    def test_api_responses_do_not_get_static_cache_headers(self):
        response = self.client.get("/api/auth/me")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.headers.get("cache-control"))

    def test_existing_cache_control_is_not_overwritten(self):
        from starlette.requests import Request
        from starlette.responses import Response

        request = Request(
            {
                "type": "http",
                "method": "GET",
                "scheme": "http",
                "server": ("test", 80),
                "path": "/static/app/assets/app-abcdefgh.js",
                "headers": [],
                "query_string": b"",
            }
        )
        response = Response(headers={"Cache-Control": "no-store"})
        main._apply_static_cache_headers(request, response)
        self.assertEqual(response.headers.get("cache-control"), "no-store")


if __name__ == "__main__":
    unittest.main()
