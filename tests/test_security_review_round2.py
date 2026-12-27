"""Security review round 2 regressions: CSRF/WS origins, avatars, gateway key logs."""
from __future__ import annotations

import base64
import json
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import auth, db, gateway_db, gateway_errors, main, platform_db, trace_store


def _request(path="/api/auth/login", method="POST", headers=None):
    raw = []
    for name, value in (headers or {}).items():
        raw.append((name.lower().encode("latin-1"), str(value).encode("latin-1")))
    return Request({
        "type": "http",
        "method": method,
        "path": path,
        "http_version": "1.1",
        "scheme": "http",
        "client": ("127.0.0.1", 50000),
        "headers": raw,
    })


class SecurityReviewBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=directory, DB_PATH=directory / "panel.db"))
        db.init_db()
        main.notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({"auth": {"registration_enabled": True, "require_email_verification": False}})
        self.password = secrets.token_urlsafe(16)
        self.admin = auth.register_user("sec-admin", self.password)
        self.user = auth.register_user("sec-user", self.password)
        self.aid = db.create_account("zcode", "sec-account", {}, {})
        self.gid = gateway_db.create_group({
            "name": "sec-group", "visibility": "public",
            "members": [{"account_id": self.aid}],
        })["id"]
        platform_db.adjust_user_balance(self.user["id"], 5.0)


class CsrfOriginReviewTest(SecurityReviewBase):
    def test_cross_origin_matrix_ignores_x_forwarded_host(self):
        # Same-origin request with TLS proxy scheme is allowed.
        self.assertFalse(main._cross_origin(_request(headers={
            "host": "od10.chat", "origin": "https://od10.chat", "x-forwarded-proto": "https",
        })))
        # X-Forwarded-Host is not trusted; Origin is checked against Host/config.
        self.assertTrue(main._cross_origin(_request(headers={
            "host": "od10.chat", "x-forwarded-host": "evil.example", "origin": "https://evil.example",
            "x-forwarded-proto": "https",
        })))
        # Missing Origin: cross-site/same-site fetch metadata and referer are rejected.
        for headers in (
            {"host": "od10.chat", "sec-fetch-site": "cross-site"},
            {"host": "od10.chat", "sec-fetch-site": "same-site"},
            {"host": "od10.chat", "referer": "https://evil.example/page"},
        ):
            with self.subTest(headers=headers):
                self.assertTrue(main._cross_origin(_request(headers=headers)))
        self.assertFalse(main._cross_origin(_request(headers={
            "host": "od10.chat", "sec-fetch-site": "same-origin",
        })))
        # Configured public_base_url wins over a spoofed Host/Origin pair.
        db.save_settings({"gateway": {"public_base_url": "https://od10.chat"}})
        main._clear_origin_cache()
        self.assertTrue(main._cross_origin(_request(headers={
            "host": "evil.example", "origin": "https://evil.example", "x-forwarded-proto": "https",
        })))
        self.assertFalse(main._cross_origin(_request(headers={
            "host": "evil.example", "origin": "https://od10.chat", "x-forwarded-proto": "https",
        })))

    def test_settings_load_error_fails_closed_for_csrf(self):
        self.addCleanup(main._clear_origin_cache)
        main._clear_origin_cache()
        with patch.object(main.db, "load_settings", side_effect=RuntimeError("db unavailable")):
            req = _request(headers={
                "host": "od10.chat", "origin": "https://od10.chat", "x-forwarded-proto": "https",
            })
            self.assertIsNone(main._request_origin(req))
            self.assertTrue(main._cross_origin(req))

    def test_invalid_public_base_url_fails_closed_for_csrf(self):
        self.addCleanup(main._clear_origin_cache)
        settings = db.load_settings()
        settings["gateway"]["public_base_url"] = "https://user:pass@od10.chat"
        main._clear_origin_cache()
        with patch.object(main.db, "load_settings", return_value=settings):
            req = _request(headers={
                "host": "od10.chat", "origin": "https://od10.chat", "x-forwarded-proto": "https",
            })
            self.assertIsNone(main._request_origin(req))
            self.assertTrue(main._cross_origin(req))
            # Empty config still falls back to the validated Host after cache reset.
            settings["gateway"]["public_base_url"] = ""
            main._clear_origin_cache()
            self.assertEqual(main._request_origin(req), "https://od10.chat")
            self.assertFalse(main._cross_origin(req))
            # Valid config remains authoritative over a spoofed Host.
            settings["gateway"]["public_base_url"] = "https://od10.chat"
            main._clear_origin_cache()
            self.assertEqual(main._request_origin(_request(headers={
                "host": "evil.example", "x-forwarded-proto": "https",
            })), "https://od10.chat")

    def test_cookie_mutating_api_routes_reject_cross_origin(self):
        client = TestClient(main.app)
        self.addCleanup(client.close)
        login = client.post("/api/auth/login", json={"username": "sec-user", "password": self.password})
        self.assertEqual(login.status_code, 200)
        paths = [
            ("/api/auth/sessions/revoke-others", "POST", None),
            ("/api/community/settings", "PUT", {}),
            ("/api/hosting/policy", "PUT", {}),
            ("/api/notices", "POST", {"title": "x", "body": "y"}),
            ("/api/redeem", "POST", {"code": "x"}),
            ("/api/keys/1/test/chat", "POST", {}),
        ]
        for path, method, body in paths:
            with self.subTest(path=path):
                response = client.request(
                    method, path, json=body,
                    headers={"origin": "https://evil.example", "x-forwarded-host": "evil.example"},
                )
                self.assertEqual(response.status_code, 403, response.text)
        # Same-origin browser request with matching Origin is accepted.
        ok = client.post(
            "/api/auth/sessions/revoke-others",
            headers={"origin": "http://testserver", "sec-fetch-site": "same-origin"},
        )
        self.assertEqual(ok.status_code, 200, ok.text)


class PublicBaseUrlReviewTest(SecurityReviewBase):
    def test_gateway_settings_public_base_url_validation(self):
        for bad in (
            "javascript:alert(1)",
            "ftp://od10.chat",
            "https://",
            "https://user@od10.chat",
            "https://user:pass@od10.chat",
            "https://od10.chat?x=1",
            "https://od10.chat#frag",
            "https://od10.chat/bad path",
        ):
            with self.subTest(url=bad):
                with self.assertRaises(ValueError) as ctx:
                    db._normalize_gateway_settings({"public_base_url": bad})
                self.assertIn("public_base_url", str(ctx.exception))
        self.assertEqual(db._normalize_gateway_settings({"public_base_url": ""})["public_base_url"], "")
        self.assertEqual(
            db._normalize_gateway_settings({"public_base_url": "https://od10.chat"})["public_base_url"],
            "https://od10.chat",
        )
        self.assertEqual(
            db._normalize_gateway_settings({"public_base_url": "https://od10.chat/"})["public_base_url"],
            "https://od10.chat",
        )
        self.assertEqual(
            db._normalize_gateway_settings({"public_base_url": "https://od10.chat/base/"})["public_base_url"],
            "https://od10.chat/base",
        )
        with self.assertRaises(ValueError):
            db.save_settings({"gateway": {"public_base_url": "javascript:alert(1)"}})
        too_long = "https://od10.chat/" + "a" * 190
        self.assertGreater(len(too_long), 200)
        with self.assertRaises(ValueError) as ctx:
            db._normalize_gateway_settings({"public_base_url": too_long})
        self.assertIn("public_base_url", str(ctx.exception))

    def test_dot_base_url_rejects_invalid_configured_public_base_url(self):
        settings = db.load_settings()
        request = _request(headers={"host": "od10.chat"})
        for bad in (
            "javascript:alert(1)",
            "https://user:pass@od10.chat",
            "https://od10.chat?x=1",
        ):
            with self.subTest(url=bad):
                settings["gateway"]["public_base_url"] = bad
                with patch.object(db, "load_settings", return_value=settings):
                    self.assertEqual(main._dot_base_url(request), "")
                    with patch.object(main.dot_bridge, "connection_token", return_value="tok"), \
                         patch.object(main.dot_bridge, "status", return_value={}):
                        payload = main._dot_connection_payload(request, self.aid)
                    self.assertEqual(payload["mcp_url"], "/dot/mcp/tok")
                    self.assertNotIn(bad, payload["mcp_url"])
        settings["gateway"]["public_base_url"] = "https://od10.chat/base/"
        with patch.object(db, "load_settings", return_value=settings):
            self.assertEqual(main._dot_base_url(request), "https://od10.chat/base")
        settings["gateway"]["public_base_url"] = ""
        with patch.object(db, "load_settings", return_value=settings):
            self.assertEqual(main._dot_base_url(request), "http://od10.chat")


class AvatarAndUploadReviewTest(SecurityReviewBase):
    def test_avatar_fields_are_library_whitelisted(self):
        user = auth.register_user("avatar-user", self.password,
                                  avatar="javascript:alert(1)")
        self.assertIn(user["avatar"], db.DEFAULT_AVATARS)

        client = TestClient(main.app)
        self.addCleanup(client.close)
        login = client.post("/api/auth/login", json={"username": "avatar-user", "password": self.password})
        self.assertEqual(login.status_code, 200)
        bad_payloads = [
            "javascript:alert(1)",
            "https://evil.example/avatar.png",
            "data:image/svg+xml;base64," + base64.b64encode(b"<svg onload=alert(1)>").decode(),
            "/static/../secret",
        ]
        for avatar in bad_payloads:
            with self.subTest(avatar=avatar[:40]):
                response = client.patch("/api/auth/profile", json={"avatar": avatar})
                self.assertEqual(response.status_code, 400, response.text)
                self.assertNotEqual(response.json().get("user", {}).get("avatar"), avatar)
        self.assertFalse(db._valid_avatar_src("javascript:alert(1)"))
        self.assertFalse(db._valid_avatar_src("data:text/html;base64,PHNjcmlwdD4="))
        self.assertFalse(db._valid_avatar_src("/static/../secret"))
        self.assertTrue(db._valid_avatar_src(db.DEFAULT_AVATARS[0]))

    def test_image_preview_paths_are_integer_scoped(self):
        path = db.test_image_path(7, 9)
        self.assertEqual(path, db.DATA_DIR / "test-images" / "7" / "9.png")
        with self.assertRaises(ValueError):
            db.test_image_path("../../etc", 1)
        with self.assertRaises(ValueError):
            db.test_image_path(1, "../../passwd")

    def test_image_payload_must_be_a_bounded_png(self):
        valid = base64.b64encode(
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 16 + b"IEND\xaeB\x60\x82"
        ).decode("ascii")
        self.assertTrue(main._decode_png_image(valid).startswith(b"\x89PNG"))
        html = base64.b64encode(b"<html><script>alert(1)</script></html>").decode("ascii")
        for bad in ("", "not-base64!", html, "A" * (40 * 1024 * 1024 + 1)):
            with self.subTest(size=len(bad)):
                with self.assertRaises(ValueError):
                    main._decode_png_image(bad)


class GatewayKeyRedactionReviewTest(SecurityReviewBase):
    def _make_key(self, raw_suffix="secret"):
        key, raw = gateway_db.create_gateway_key(
            self.user["id"], {"group_id": self.gid, "name": "review-key"}
        )
        return key, raw

    def test_key_lifecycle_is_masked_after_creation_and_errors_do_not_echo(self):
        client = TestClient(main.app)
        self.addCleanup(client.close)
        self.assertEqual(client.post("/api/auth/login", json={
            "username": "sec-user", "password": self.password,
        }).status_code, 200)
        created = client.post("/api/my/keys", json={"group_id": self.gid, "name": "created-key"})
        self.assertEqual(created.status_code, 200, created.text)
        self.assertIn("no-store", created.headers.get("cache-control", ""))
        raw = created.json()["raw_key"]
        self.assertTrue(raw.startswith("sk-od-"))
        listed = client.get("/api/my/keys")
        self.assertEqual(listed.status_code, 200)
        self.assertNotIn(raw, listed.text)
        self.assertNotIn("raw_key", listed.text)
        self.assertIn("...", listed.json()["keys"][0]["key_prefix"])

        bad = client.post("/v1/chat/completions", headers={
            "Authorization": "Bearer sk-od-not-a-real-key-1234567890",
        }, json={"model": "missing", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(bad.status_code, 401, bad.text)
        self.assertNotIn("sk-od-not-a-real-key-1234567890", bad.text)

    def test_usage_error_snapshot_archive_and_trace_redact_secrets(self):
        key, raw = self._make_key()
        secret_blob = (
            "Authorization: Bearer upstream-token-123456 "
            "api_key=plain-secret-value sk-od-fullsecretvalue1234567890"
        )
        snapshot = {
            "route": {"steps": [{"account": self.aid, "reason": "Bearer nested-secret-123456"}]},
            "stream_failure": {"error": secret_blob},
            "meter": {"origin": "origin-1", "request_id": "rid-1"},
        }
        log_id = gateway_db.record_usage(
            key_id=key["id"], user_id=self.user["id"], group_id=self.gid,
            account_id=self.aid, protocol="openai", model="example",
            prompt_tokens=1, completion_tokens=1, status_code=401,
            error=secret_blob + " private-login-diagnostic",
            price_snapshot=snapshot,
            client={"authorization": "Bearer client-header-secret", "user-agent": "demo"},
        )
        with db.db() as conn:
            row = conn.execute(
                "SELECT error, price_snapshot, archive_json FROM gateway_usage_logs WHERE id=?",
                (log_id,),
            ).fetchone()
        stored = str(dict(row))
        for secret in (
            "upstream-token-123456", "plain-secret-value", "sk-od-fullsecretvalue1234567890",
            "nested-secret-123456", "client-header-secret",
        ):
            self.assertNotIn(secret, stored)
        self.assertIn("private-login-diagnostic", row["error"])
        archive = json.loads(row["archive_json"])
        self.assertEqual(archive.get("key_prefix"), key["key_prefix"])
        self.assertNotIn(raw, stored)

        for admin_view in (True, False):
            items = gateway_db.list_usage_logs(
                user_id=self.user["id"], is_superadmin=admin_view
            )
            text = json.dumps(items, ensure_ascii=False)
            self.assertNotIn("upstream-token-123456", text)
            self.assertNotIn("sk-od-fullsecretvalue1234567890", text)
            self.assertNotIn("nested-secret-123456", text)
        admin_item = gateway_db.list_usage_logs(user_id=self.user["id"], is_superadmin=True)[0]
        self.assertIn("private-login-diagnostic", admin_item["error"])

        self.assertEqual(gateway_errors.redact_text("token_revoked private-login"),
                         "token_revoked private-login")
        self.assertNotIn("abc123", gateway_errors.redact_text("Authorization: Bearer abc123"))
        self.assertNotIn("s3cr3t", gateway_errors.redact_text("https://x.test?key=s3cr3t&a=1"))

        trace_payload = trace_store.clean({
            "headers": {"authorization": "Bearer trace-secret-123456"},
            "text": "failed with sk-od-tracefullsecret123456 and api_key=trace-api-secret",
        })
        trace_text = json.dumps(trace_payload, ensure_ascii=False)
        self.assertNotIn("trace-secret-123456", trace_text)
        self.assertNotIn("sk-od-tracefullsecret123456", trace_text)
        self.assertNotIn("trace-api-secret", trace_text)


if __name__ == "__main__":
    unittest.main()
