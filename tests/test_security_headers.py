"""Security header and session cookie regression tests."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, platform_db

EXPECTED_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob: https:; media-src 'self' data: blob: https:; "
    "font-src 'self' data:; connect-src 'self' https: wss:; worker-src 'self' blob:; "
    "frame-ancestors 'self'; base-uri 'self'; form-action 'self' https:"
)
EXPECTED_HEADERS = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "strict-origin-when-cross-origin",
    "x-frame-options": "SAMEORIGIN",
    "permissions-policy": "camera=(), microphone=(), geolocation=()",
    "content-security-policy": EXPECTED_CSP,
}
EXPECTED_HSTS = "max-age=31536000; includeSubDomains"


class SecurityHeadersTest(unittest.TestCase):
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

    def assertSecurityHeaders(self, response):
        for name, value in EXPECTED_HEADERS.items():
            self.assertEqual(response.headers.get(name), value, name)

    def test_index_and_api_responses_include_security_headers(self):
        for path in ("/", "/api/auth/me"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertSecurityHeaders(response)
                self.assertNotIn("strict-transport-security", response.headers)

    def test_hsts_only_when_request_is_secure(self):
        plain = self.client.get("/")
        self.assertNotIn("strict-transport-security", plain.headers)

        forwarded = self.client.get("/", headers={"x-forwarded-proto": "https"})
        self.assertEqual(forwarded.headers.get("strict-transport-security"), EXPECTED_HSTS)
        self.assertNotIn("preload", forwarded.headers["strict-transport-security"].lower())

        # Only the first forwarded proto value is significant.
        multi = self.client.get(
            "/", headers={"x-forwarded-proto": "https, http"}
        )
        self.assertEqual(multi.headers.get("strict-transport-security"), EXPECTED_HSTS)
        reverse = self.client.get(
            "/", headers={"x-forwarded-proto": "http, https"}
        )
        self.assertNotIn("strict-transport-security", reverse.headers)

        secure_scheme = TestClient(main.app, base_url="https://odai.test")
        self.addCleanup(secure_scheme.close)
        direct = secure_scheme.get("/")
        self.assertEqual(direct.headers.get("strict-transport-security"), EXPECTED_HSTS)

    def test_login_cookie_flags_and_forwarded_https_secure(self):
        password = "secret123"
        auth.register_user("cookie-user", password)
        payload = {"username": "cookie-user", "password": password}

        plain = self.client.post("/api/auth/login", json=payload)
        self.assertEqual(plain.status_code, 200)
        plain_cookie = plain.headers.get("set-cookie", "")
        self.assertIn(f"{auth.COOKIE_NAME}=", plain_cookie)
        lower_plain = plain_cookie.lower()
        self.assertIn("httponly", lower_plain)
        self.assertIn("samesite=lax", lower_plain)
        self.assertNotIn("; secure", lower_plain)

        forwarded = self.client.post(
            "/api/auth/login",
            json=payload,
            headers={"x-forwarded-proto": "https"},
        )
        self.assertEqual(forwarded.status_code, 200)
        forwarded_cookie = forwarded.headers.get("set-cookie", "")
        self.assertIn(f"{auth.COOKIE_NAME}=", forwarded_cookie)
        lower_forwarded = forwarded_cookie.lower()
        self.assertIn("httponly", lower_forwarded)
        self.assertIn("samesite=lax", lower_forwarded)
        self.assertIn("; secure", lower_forwarded)

    def test_existing_security_header_is_not_overwritten(self):
        from starlette.requests import Request
        from starlette.responses import Response

        request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
        response = Response(headers={"X-Frame-Options": "DENY"})
        main._apply_security_headers(request, response)
        self.assertEqual(response.headers.get("x-frame-options"), "DENY")
        self.assertEqual(response.headers.get("x-content-type-options"), "nosniff")


if __name__ == "__main__":
    unittest.main()
