import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from app import auth, db, oauth


def _req(path: str = "/api/auth/oauth/github/start", cookies: dict[str, str] | None = None, method: str = "GET") -> Request:
    headers = [
        (b"host", b"od10.chat"),
        (b"x-forwarded-proto", b"https"),
    ]
    if cookies:
        cookie_hdr = "; ".join(f"{k}={v}" for k, v in cookies.items()).encode("latin-1")
        headers.append((b"cookie", cookie_hdr))
    return Request({
        "type": "http",
        "method": method,
        "path": path,
        "http_version": "1.1",
        "scheme": "http",
        "client": ("127.0.0.1", 50000),
        "headers": headers,
    })


class OAuthAndEmailLoginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = Path(self.tmp.name) / "panel.db"
        db.init_db()
        db.save_settings({
            "gateway": {"public_base_url": "https://od10.chat"},
            "smtp": {
                "enabled": True,
                "host": "smtp.example.com",
                "port": 465,
                "security": "ssl",
                "username": "noreply@od10.chat",
                "password": "secret",
            },
            "auth": {
                "registration_enabled": True,
                "require_email_verification": False,
                "email_login_enabled": True,
                "oauth": {
                    "github": {"enabled": True, "client_id": "gh_cid", "client_secret": "gh_sec_123"},
                    "google": {"enabled": True, "client_id": "gg_cid", "client_secret": "gg_sec_456"},
                    "gitee": {"enabled": True, "client_id": "gt_cid", "client_secret": "gt_sec_789"},
                },
            },
        })

    def tearDown(self):
        db.DB_PATH = self._orig_db
        self.tmp.cleanup()

    def test_oauth_settings_secret_preservation_and_sanitization(self):
        sanitized = db.sanitize_settings(db.load_settings())
        for prov, cid in (("github", "gh_cid"), ("google", "gg_cid"), ("gitee", "gt_cid")):
            p = sanitized["auth"]["oauth"][prov]
            self.assertTrue(p["enabled"])
            self.assertEqual(p["client_id"], cid)
            self.assertEqual(p["client_secret"], "")
            self.assertTrue(p["has_client_secret"])

        db.save_settings({
            "auth": {
                "email_login_enabled": False,
                "oauth": {
                    "github": {"enabled": True, "client_id": "gh_cid_2", "client_secret": ""},
                    "google": {"enabled": False, "client_id": "gg_cid", "client_secret": ""},
                    "gitee": {"enabled": True, "client_id": "gt_cid_2", "client_secret": ""},
                },
            }
        })
        loaded = db.load_settings()
        self.assertEqual(loaded["auth"]["oauth"]["github"]["client_secret"], "gh_sec_123")
        self.assertEqual(loaded["auth"]["oauth"]["google"]["client_secret"], "gg_sec_456")
        self.assertEqual(loaded["auth"]["oauth"]["gitee"]["client_secret"], "gt_sec_789")

        pub = auth.public_auth_config(loaded)
        self.assertEqual(pub["oauth"], {"github": True, "google": False, "gitee": True})
        self.assertFalse(pub["email_login_enabled"])
        self.assertNotIn("gh_sec_123", str(pub))
        self.assertNotIn("gt_sec_789", str(pub))

    def test_oauth_start_callback_state_and_user_lifecycle(self):
        start_resp = oauth.api_oauth_start("github", _req("/api/auth/oauth/github/start"))
        self.assertEqual(start_resp.status_code, 302)
        loc = start_resp.headers["location"]
        parsed = urlsplit(loc)
        qs = parse_qs(parsed.query)
        self.assertEqual(parsed.netloc, "github.com")
        self.assertEqual(qs["client_id"][0], "gh_cid")
        self.assertEqual(qs["redirect_uri"][0], "https://od10.chat/api/auth/oauth/github/callback")
        self.assertEqual(qs["code_challenge_method"][0], "S256")
        state = qs["state"][0]
        self.assertIn(f"{oauth.STATE_COOKIE}={state}", start_resp.headers.get("set-cookie", ""))

        bad_resp = oauth.api_oauth_callback(
            "github", _req("/api/auth/oauth/github/callback", cookies={oauth.STATE_COOKIE: "wrong"}),
            code="abc", state=state,
        )
        self.assertIn("auth_error=state_mismatch", bad_resp.headers["location"])

        fake_identity = {
            "provider_user_id": "987654",
            "username": "octocat",
            "email": "octo@example.com",
            "email_verified": True,
            "avatar": "https://avatars.githubusercontent.com/u/987654",
        }
        with mock.patch.object(oauth, "_exchange_github", return_value=fake_identity):
            cb_resp = oauth.api_oauth_callback(
                "github", _req("/api/auth/oauth/github/callback", cookies={oauth.STATE_COOKIE: state}),
                code="valid_code", state=state,
            )
        self.assertEqual(cb_resp.status_code, 302)
        self.assertEqual(cb_resp.headers["location"], "/")
        self.assertTrue(any(f"{auth.COOKIE_NAME}=" in c for c in cb_resp.headers.getlist("set-cookie")))

        with mock.patch.object(oauth, "_exchange_github", return_value=fake_identity):
            replay = oauth.api_oauth_callback(
                "github", _req("/api/auth/oauth/github/callback", cookies={oauth.STATE_COOKIE: state}),
                code="valid_code", state=state,
            )
        self.assertIn("auth_error=state_expired", replay.headers["location"])

        google_id = {
            "provider_user_id": "sub_111",
            "username": "octogoogle",
            "email": "octo@example.com",
            "email_verified": True,
            "avatar": "",
        }
        user, is_new = oauth.resolve_or_create_oauth_user("google", google_id)
        self.assertFalse(is_new)
        self.assertEqual(user["username"], "octocat")

        # Gitee start & callback + confirmed email auto-link
        gt_start = oauth.api_oauth_start("gitee", _req("/api/auth/oauth/gitee/start"))
        gt_parsed = urlsplit(gt_start.headers["location"])
        gt_qs = parse_qs(gt_parsed.query)
        self.assertEqual(gt_parsed.netloc, "gitee.com")
        self.assertEqual(gt_qs["client_id"][0], "gt_cid")
        self.assertEqual(gt_qs["scope"][0], "user_info emails")
        self.assertEqual(gt_qs["redirect_uri"][0], "https://od10.chat/api/auth/oauth/gitee/callback")
        gt_state = gt_qs["state"][0]

        gt_identity = {
            "provider_user_id": "gt_2026",
            "username": "gitee_dev",
            "email": "octo@example.com",
            "email_verified": True,
            "avatar": "",
        }
        with mock.patch.object(oauth, "_exchange_gitee", return_value=gt_identity):
            gt_cb = oauth.api_oauth_callback(
                "gitee", _req("/api/auth/oauth/gitee/callback", cookies={oauth.STATE_COOKIE: gt_state}),
                code="gt_code", state=gt_state,
            )
        self.assertEqual(gt_cb.status_code, 302)
        self.assertEqual(gt_cb.headers["location"], "/")
        self.assertTrue(any(f"{auth.COOKIE_NAME}=" in c for c in gt_cb.headers.getlist("set-cookie")))

        # Registration closed blocks unknown OAuth user
        db.save_settings({"auth": {"registration_enabled": False}})
        with self.assertRaises(ValueError) as ctx:
            oauth.resolve_or_create_oauth_user("gitee", {
                "provider_user_id": "gt_stranger",
                "username": "stranger",
                "email": "stranger@example.com",
                "email_verified": True,
                "avatar": "",
            })
        self.assertEqual(str(ctx.exception), "registration_closed")

    def test_email_verification_code_login(self):
        user = auth.register_user("alice", "secret123", email="Alice@Example.com")
        self.assertTrue(auth.public_auth_config()["email_login_enabled"])

        # Unknown email rejected
        with self.assertRaises(ValueError) as ctx:
            auth.send_login_code("nobody@example.com")
        self.assertIn("尚未绑定", str(ctx.exception))

        # Send login code captures 6-digit code
        sent = {}

        def fake_send(_cfg, to_email, subject, body):
            sent["to"] = to_email
            sent["subject"] = subject
            sent["body"] = body

        with mock.patch.object(auth, "send_smtp_email", side_effect=fake_send):
            res = oauth.api_auth_send_login_code(
                _req("/api/auth/login/send-code", method="POST"),
                {"email": "alice@example.com"},
            )
        self.assertEqual(res, {"ok": True})
        self.assertEqual(sent["to"], "alice@example.com")
        code = sent["body"].split("：")[1].split("\n")[0].strip()
        self.assertEqual(len(code), 6)

        # Cooldown enforced immediately
        with mock.patch.object(auth, "send_smtp_email", side_effect=fake_send):
            with self.assertRaises(HTTPException) as ctx:
                oauth.api_auth_send_login_code(
                    _req("/api/auth/login/send-code", method="POST"),
                    {"email": "alice@example.com"},
                )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("60 秒", ctx.exception.detail)

        # Wrong code fails
        with self.assertRaises(HTTPException) as ctx:
            oauth.api_auth_login_email(
                _req("/api/auth/login/email", method="POST"),
                Response(),
                {"email": "alice@example.com", "code": "000000" if code != "000000" else "111111"},
            )
        self.assertEqual(ctx.exception.status_code, 400)

        # Valid code logs in and sets session cookie
        resp = Response()
        login_res = oauth.api_auth_login_email(
            _req("/api/auth/login/email", method="POST"),
            resp,
            {"email": "ALICE@example.com", "code": code},
        )
        self.assertEqual(login_res["user"]["id"], user["id"])
        self.assertIn(f"{auth.COOKIE_NAME}=", resp.headers.get("set-cookie", ""))

        # Replay of consumed code is rejected
        with self.assertRaises(HTTPException) as ctx:
            oauth.api_auth_login_email(
                _req("/api/auth/login/email", method="POST"),
                Response(),
                {"email": "alice@example.com", "code": code},
            )
        self.assertEqual(ctx.exception.status_code, 400)

        # Disabling email_login_enabled blocks login code flow
        db.save_settings({"auth": {"email_login_enabled": False}})
        self.assertFalse(auth.public_auth_config()["email_login_enabled"])
        with self.assertRaises(ValueError):
            auth.send_login_code("alice@example.com")


if __name__ == "__main__":
    unittest.main()
