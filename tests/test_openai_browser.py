"""Browser maintenance helper tests (no real browser or network needed)."""
import unittest
from unittest.mock import patch

from app import openai_browser, openai_subscription


class BrowserHelpers(unittest.TestCase):
    def test_profile_lease_preserves_chrome_lock(self):
        import os, tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as path:
            profile = Path(path)
            with openai_browser._profile_lease(profile):
                with self.assertRaises(openai_browser.BrowserAuthError):
                    with openai_browser._profile_lease(profile):
                        self.fail()
            lock = profile / "SingletonLock"
            lock.symlink_to(f"test-{os.getpid()}")
            with self.assertRaises(openai_browser.BrowserAuthError):
                with openai_browser._profile_lease(profile):
                    self.fail()
            self.assertTrue(lock.is_symlink())

    def test_oauth_prompt_retries_once_with_isolated_profile(self):
        import tempfile
        from pathlib import Path
        ob = openai_browser
        with tempfile.TemporaryDirectory() as path:
            profile = Path(path) / "1"
            with (patch.object(ob,"browser_available",return_value=True),
                  patch.object(ob,"_Browser") as browser,
                  patch.object(ob,"_login_with_password"),
                  patch.object(ob,"_complete_oauth_via_browser",side_effect=[
                      ob.BrowserAuthError("login",code="oauth_login_required"), {"ok":True}])):
                proxy = "http://127.0.0.1:10809"
                self.assertTrue(ob.browser_oauth_bundle(profile, proxy=proxy)["ok"])
                self.assertEqual(browser.call_count,2)
                tmp, used = browser.call_args.args
                self.assertEqual(used,proxy)
                self.assertNotEqual(tmp,profile)
                self.assertFalse(tmp.exists())

    def test_reauth_backoff_and_dead_worker(self):
        import os, tempfile
        from pathlib import Path
        from app import db, chat
        with tempfile.TemporaryDirectory() as tmp, patch.object(db,"DB_PATH",Path(tmp)/"locks.db"):
            db.init_db()
            aid = db.create_account("workbuddy","lease",{}, {})
            for seconds in (300,600,1200,2400,3600,3600):
                db.set_official_reauth_state(aid,True,failed_at=100)
                self.assertEqual(chat._reauth_delay(db.get_account_secret(aid)["profile"]),seconds)
            db.set_official_reauth_state(aid,False)
            self.assertNotIn("official_reauth_failures",db.get_account_secret(aid)["profile"])
            self.assertTrue(db.claim_official_oauth_refresh(aid,"browser:999999999:1"))
            self.assertTrue(db.claim_official_oauth_refresh(aid,f"browser:{os.getpid()}:2"))
            self.assertFalse(db.claim_official_oauth_refresh(aid,"other"))

    def test_balance_never_starts_login(self):
        from app import db, main, chat
        account = dict(app=db.OPENAI_APP, credential={"auth_mode":"chatgpt_oauth"},
                       profile={"official_reauth_required":True})
        with (patch.object(db,"get_account_secret",return_value=account),
              patch.object(db,"load_settings",return_value={}),
              patch.object(db,"resolve_proxies",return_value=["http://127.0.0.1:10809"]),
              patch.object(chat,"ensure_official_credential") as ensure,
              patch.object(chat,"recover_official_credential") as recover):
            self.assertTrue(main.api_balance(32,refresh=True)["warning"])
            ensure.assert_not_called()
            recover.assert_not_called()

    def test_totp_matches_rfc6238_vector(self):
        # RFC 6238 SHA-1 test secret "12345678901234567890" at T=59 seconds.
        secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
        with patch.object(openai_browser.time, "time", return_value=59):
            self.assertEqual(openai_browser._totp(secret), "287082")

    def test_proxy_config_strips_embedded_credentials(self):
        server, auth = openai_browser._proxy_config("http://user:pass@127.0.0.1:18089")
        self.assertEqual(server, "http://127.0.0.1:18089")
        self.assertEqual(auth, ("user", "pass"))
        self.assertNotIn("pass", server)
        self.assertEqual(openai_browser._proxy_config("socks5h://127.0.0.1:1080"), ("socks5://127.0.0.1:1080", None))
        self.assertEqual(openai_browser._proxy_config(""), (None, None))
        with self.assertRaises(openai_browser.BrowserAuthError) as caught:
            openai_browser._proxy_config("file:///etc/passwd")
        self.assertEqual(caught.exception.code, "proxy_unavailable")
        with self.assertRaises(openai_browser.BrowserAuthError):
            openai_browser._proxy_config("http://127.0.0.1:99999")

    def test_login_field_validation(self):
        valid = openai_subscription.validate_login_fields({
            "login_email": " user@example.invalid ",
            "login_password": " pass word ",
            "totp_secret": "jbsw y3dp-ehpk3pxp",
        })
        self.assertEqual(valid["login_email"], "user@example.invalid")
        self.assertEqual(valid["login_password"], " pass word ")
        self.assertEqual(valid["totp_secret"], "JBSWY3DPEHPK3PXP")
        for bad in (
            {"login_email": "not-an-email"},
            {"login_email": "a b@example.invalid"},
            {"login_password": "line\nbreak"},
            {"totp_secret": "not-base32!"},
        ):
            with self.assertRaises(openai_subscription.SubscriptionError):
                openai_subscription.validate_login_fields(bad)
        self.assertEqual(openai_subscription.validate_login_fields({"login_password": ""}),
                         {"login_password": ""})
