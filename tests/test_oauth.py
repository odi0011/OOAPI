import secrets
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from starlette.requests import Request

from app import auth, db, oauth


def _req(path: str = "/api/auth/oauth/github/start", cookies: dict[str, str] | None = None) -> Request:
    headers = [
        (b"host", b"od10.chat"),
        (b"x-forwarded-proto", b"https"),
    ]
    if cookies:
        cookie_hdr = "; ".join(f"{k}={v}" for k, v in cookies.items()).encode("latin-1")
        headers.append((b"cookie", cookie_hdr))
    return Request({
        "type": "http",
        "method": "GET",
        "path": path,
        "http_version": "1.1",
        "scheme": "http",
        "client": ("127.0.0.1", 50000),
        "headers": headers,
    })


class OAuthBackendUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = Path(self.tmp.name) / "panel.db"
        db.init_db()
        db.save_settings({
            "gateway": {"public_base_url": "https://od10.chat"},
            "auth": {
                "registration_enabled": True,
                "require_email_verification": False,
                "oauth": {
                    "github": {"enabled": True, "client_id": "gh_cid", "client_secret": "gh_sec_123"},
                    "google": {"enabled": True, "client_id": "gg_cid", "client_secret": "gg_sec_456"},
                },
            },
        })

    def tearDown(self):
        db.DB_PATH = self._orig_db
        self.tmp.cleanup()

    def test_oauth_settings_secret_preservation_and_sanitization(self):
        # Sanitized settings must mask secrets
        sanitized = db.sanitize_settings(db.load_settings())
        gh = sanitized["auth"]["oauth"]["github"]
        self.assertTrue(gh["enabled"])
        self.assertEqual(gh["client_id"], "gh_cid")
        self.assertEqual(gh["client_secret"], "")
        self.assertTrue(gh["has_client_secret"])

        # Saving with blank client_secret preserves existing secret
        db.save_settings({
            "auth": {
                "oauth": {
                    "github": {"enabled": True, "client_id": "gh_cid_2", "client_secret": ""},
                    "google": {"enabled": False, "client_id": "gg_cid", "client_secret": ""},
                }
            }
        })
        loaded = db.load_settings()
        self.assertEqual(loaded["auth"]["oauth"]["github"]["client_secret"], "gh_sec_123")
        self.assertEqual(loaded["auth"]["oauth"]["google"]["client_secret"], "gg_sec_456")

        # Public auth config exposes ONLY booleans (never secrets)
        pub = auth.public_auth_config(loaded)
        self.assertEqual(pub["oauth"], {"github": True, "google": False})
        self.assertNotIn("gh_sec_123", str(pub))
        self.assertNotIn("gg_sec_456", str(pub))

    def test_oauth_start_callback_state_and_user_lifecycle(self):
        # 1. Start redirects to GitHub with state + PKCE challenge and sets state cookie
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

        # 2. Callback with wrong cookie state is rejected
        bad_resp = oauth.api_oauth_callback(
            "github", _req("/api/auth/oauth/github/callback", cookies={oauth.STATE_COOKIE: "wrong"}),
            code="abc", state=state,
        )
        self.assertIn("auth_error=state_mismatch", bad_resp.headers["location"])

        # 3. Valid callback creates first user (superadmin) and sets session cookie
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
        set_cookies = cb_resp.headers.getlist("set-cookie")
        self.assertTrue(any(f"{auth.COOKIE_NAME}=" in c for c in set_cookies))

        # 4. Replaying same state is rejected (single-use)
        with mock.patch.object(oauth, "_exchange_github", return_value=fake_identity):
            replay = oauth.api_oauth_callback(
                "github", _req("/api/auth/oauth/github/callback", cookies={oauth.STATE_COOKIE: state}),
                code="valid_code", state=state,
            )
        self.assertIn("auth_error=state_expired", replay.headers["location"])

        # 5. Google login with same verified email auto-links to existing octocat user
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

        # 6. When registration is closed, unknown OAuth user is rejected
        db.save_settings({"auth": {"registration_enabled": False}})
        with self.assertRaises(ValueError) as ctx:
            oauth.resolve_or_create_oauth_user("google", {
                "provider_user_id": "sub_new",
                "username": "stranger",
                "email": "stranger@example.com",
                "email_verified": True,
                "avatar": "",
            })
        self.assertEqual(str(ctx.exception), "registration_closed")


if __name__ == "__main__":
    unittest.main()
