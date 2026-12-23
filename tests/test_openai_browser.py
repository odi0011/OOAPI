"""Browser maintenance helper tests (no real browser or network needed)."""
import unittest
from unittest.mock import patch

from app import openai_browser, openai_subscription


class BrowserHelpers(unittest.TestCase):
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
