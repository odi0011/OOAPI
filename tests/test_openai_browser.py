"""Browser maintenance helper tests (no real browser or network needed)."""
import base64
import json
import unittest
from unittest.mock import MagicMock, patch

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


class CDPContract(unittest.TestCase):
    WS_URL = "ws://127.0.0.1:9222/devtools/page/test"

    def make_cdp(self, conn=None, **kwargs):
        conn = conn if conn is not None else MagicMock()
        conn.__enter__.return_value = conn
        with patch.object(openai_browser, "_ws_connect", return_value=conn) as connect:
            cdp = openai_browser._CDP(self.WS_URL, **kwargs)
        return cdp, conn, connect

    def test_connect_uses_exact_url_and_options(self):
        cdp, conn, connect = self.make_cdp(timeout=12.5, proxy_auth=("user", "pass"))
        connect.assert_called_once_with(self.WS_URL, max_size=None, open_timeout=15)
        self.assertNotIn("additional_headers", connect.call_args.kwargs)
        self.assertNotIn("headers", connect.call_args.kwargs)
        self.assertNotIn("proxy", connect.call_args.kwargs)
        conn.__enter__.assert_called_once_with()
        self.assertIs(cdp.ws, conn)
        self.assertEqual(cdp.timeout, 12.5)
        self.assertEqual(cdp.proxy_auth, ("user", "pass"))

    def test_connect_saves_context_manager_entry_result(self):
        context = MagicMock()
        entered = MagicMock()
        context.__enter__.return_value = entered
        with patch.object(openai_browser, "_ws_connect", return_value=context):
            cdp = openai_browser._CDP(self.WS_URL)
        context.__enter__.assert_called_once_with()
        self.assertIs(cdp.ws, entered)
        cdp.close()
        context.__exit__.assert_called_once_with(None, None, None)
        entered.close.assert_not_called()

    def test_connect_default_timeout_is_35(self):
        cdp, _, _ = self.make_cdp()
        self.assertEqual(cdp.timeout, 35.0)

    def test_connect_requires_websockets_driver(self):
        with patch.object(openai_browser, "_ws_connect", None):
            with self.assertRaises(openai_browser.BrowserAuthError) as caught:
                openai_browser._CDP(self.WS_URL)
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(caught.exception.code, "browser_unavailable")

    def test_connect_failures_map_to_browser_errors(self):
        with patch.object(openai_browser, "_ws_connect", side_effect=TimeoutError("open timed out")):
            with self.assertRaises(openai_browser.BrowserAuthError) as caught:
                openai_browser._CDP(self.WS_URL)
        self.assertEqual(caught.exception.status_code, 504)
        self.assertEqual(caught.exception.code, "browser_timeout")
        cause = OSError("connection refused")
        with patch.object(openai_browser, "_ws_connect", side_effect=cause):
            with self.assertRaises(openai_browser.BrowserAuthError) as caught:
                openai_browser._CDP(self.WS_URL)
        self.assertEqual(caught.exception.status_code, 502)
        self.assertEqual(caught.exception.code, "browser_disconnected")
        self.assertIs(caught.exception.__cause__, cause)

    def test_call_serializes_compact_json_and_uses_remaining_timeout(self):
        conn = MagicMock()
        conn.recv.return_value = json.dumps({"id": 1, "result": {"value": 7}})
        cdp, _, _ = self.make_cdp(conn)
        with patch.object(openai_browser.time, "monotonic", return_value=100.0):
            result = cdp.call("Runtime.evaluate", {"expression": "3+4"}, timeout=2.5)
        self.assertEqual(result, {"value": 7})
        conn.send.assert_called_once_with(
            '{"id":1,"method":"Runtime.evaluate","params":{"expression":"3+4"}}'
        )
        conn.recv.assert_called_once_with(timeout=2.5)

    def test_call_defaults_params_and_missing_result(self):
        conn = MagicMock()
        conn.recv.return_value = json.dumps({"id": 1, "result": None})
        cdp, _, _ = self.make_cdp(conn)
        with patch.object(openai_browser.time, "monotonic", return_value=100.0):
            result = cdp.call("Page.enable")
        self.assertEqual(result, {})
        conn.send.assert_called_once_with(
            '{"id":1,"method":"Page.enable","params":{}}'
        )
        conn.recv.assert_called_once_with(timeout=35.0)

    def test_call_skips_ignored_response_and_records_failed_loading(self):
        conn = MagicMock()
        conn.recv.side_effect = [
            json.dumps({"id": 1, "result": {"ignored": True}}),
            json.dumps({"method": "Network.loadingFailed", "params": {"errorText": "E" * 100}}),
            json.dumps({"id": 2, "result": {"ok": True}}),
        ]
        cdp, _, _ = self.make_cdp(conn)
        self.assertIsNone(cdp._send("Fetch.continueRequest", {"requestId": "r1"}, wait=False))
        with patch.object(openai_browser.time, "monotonic", return_value=100.0):
            result = cdp.call("Page.enable", timeout=4.0)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(cdp.request_failed, ["E" * 80])
        self.assertEqual(conn.send.call_args_list[0].args[0],
                         '{"id":1,"method":"Fetch.continueRequest","params":{"requestId":"r1"}}')
        self.assertEqual(conn.send.call_args_list[1].args[0],
                         '{"id":2,"method":"Page.enable","params":{}}')

    def test_paused_callback_request_is_fulfilled_and_recorded(self):
        callback_url = openai_browser._CALLBACK_PREFIX + "?code=abc&state=123"
        conn = MagicMock()
        conn.recv.side_effect = [
            json.dumps({"method": "Fetch.requestPaused", "params": {
                "requestId": "req-1", "request": {"url": callback_url},
            }}),
            json.dumps({"id": 2, "result": {"ignored": True}}),
            json.dumps({"id": 1, "result": {"ok": True}}),
        ]
        cdp, _, _ = self.make_cdp(conn)
        with patch.object(openai_browser.time, "monotonic", return_value=100.0):
            result = cdp.call("Page.enable", timeout=5.0)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(cdp.callback_url, callback_url)
        fulfill = json.loads(conn.send.call_args_list[1].args[0])
        self.assertEqual(fulfill["id"], 2)
        self.assertEqual(fulfill["method"], "Fetch.fulfillRequest")
        self.assertEqual(fulfill["params"]["requestId"], "req-1")
        self.assertEqual(fulfill["params"]["responseCode"], 200)
        body = base64.b64decode(fulfill["params"]["body"])
        self.assertIn(b"ODAI auth complete", body)

    def test_fetch_auth_required_uses_proxy_auth_or_cancels(self):
        conn = MagicMock()
        cdp, _, _ = self.make_cdp(conn, proxy_auth=("user", "secret"))
        cdp._handle_event({"method": "Fetch.authRequired", "params": {
            "requestId": "r1", "authChallenge": {"source": "Proxy"},
        }})
        payload = json.loads(conn.send.call_args.args[0])
        self.assertEqual(payload["method"], "Fetch.continueWithAuth")
        self.assertEqual(payload["params"]["authChallengeResponse"], {
            "response": "ProvideCredentials", "username": "user", "password": "secret",
        })
        cdp._handle_event({"method": "Fetch.authRequired", "params": {
            "requestId": "r2", "authChallenge": {"source": "Browser"},
        }})
        payload = json.loads(conn.send.call_args.args[0])
        self.assertEqual(payload["params"]["authChallengeResponse"], {"response": "CancelAuth"})

    def test_recv_timeout_and_exhausted_deadline_map_to_browser_timeout(self):
        conn = MagicMock()
        conn.recv.side_effect = TimeoutError("no message")
        cdp, _, _ = self.make_cdp(conn)
        with patch.object(openai_browser.time, "monotonic", return_value=100.0):
            with self.assertRaises(openai_browser.BrowserAuthError) as caught:
                cdp.call("Page.enable", timeout=1.0)
        self.assertEqual(caught.exception.status_code, 504)
        self.assertEqual(caught.exception.code, "browser_timeout")
        conn.recv.assert_called_once_with(timeout=1.0)
        conn.recv.reset_mock()
        with patch.object(openai_browser.time, "monotonic", side_effect=[10.0, 11.0]):
            with self.assertRaises(openai_browser.BrowserAuthError) as caught:
                cdp.call("Page.enable", timeout=1.0)
        self.assertEqual(caught.exception.code, "browser_timeout")
        conn.recv.assert_not_called()

    def test_recv_send_and_poll_failures_map_to_browser_disconnected(self):
        recv_cause = RuntimeError("recv closed")
        conn = MagicMock()
        conn.recv.side_effect = recv_cause
        cdp, _, _ = self.make_cdp(conn)
        with patch.object(openai_browser.time, "monotonic", return_value=100.0):
            with self.assertRaises(openai_browser.BrowserAuthError) as caught:
                cdp.call("Page.enable")
        self.assertEqual(caught.exception.status_code, 502)
        self.assertEqual(caught.exception.code, "browser_disconnected")
        self.assertIs(caught.exception.__cause__, recv_cause)
        with patch.object(openai_browser.time, "monotonic", return_value=0.0):
            with self.assertRaises(openai_browser.BrowserAuthError) as poll_caught:
                cdp.poll(0.5)
        self.assertEqual(poll_caught.exception.code, "browser_disconnected")
        self.assertIs(poll_caught.exception.__cause__, recv_cause)

        send_cause = RuntimeError("send closed")
        send_conn = MagicMock()
        send_conn.send.side_effect = send_cause
        send_cdp, _, _ = self.make_cdp(send_conn)
        with self.assertRaises(openai_browser.BrowserAuthError) as send_caught:
            send_cdp.call("Page.enable")
        self.assertEqual(send_caught.exception.status_code, 502)
        self.assertEqual(send_caught.exception.code, "browser_disconnected")
        self.assertIs(send_caught.exception.__cause__, send_cause)
        send_conn.recv.assert_not_called()

    def test_poll_returns_on_receive_timeout(self):
        conn = MagicMock()
        conn.recv.side_effect = TimeoutError("idle")
        cdp, _, _ = self.make_cdp(conn)
        with patch.object(openai_browser.time, "monotonic", return_value=0.0):
            cdp.poll(0.5)
        self.assertEqual(conn.recv.call_count, 1)
        self.assertAlmostEqual(conn.recv.call_args.kwargs["timeout"], 0.5)

    def test_protocol_error_and_script_error_are_mapped(self):
        conn = MagicMock()
        conn.recv.return_value = json.dumps({"id": 1, "error": {"code": -32000, "message": "bad"}})
        cdp, _, _ = self.make_cdp(conn)
        with patch.object(openai_browser.time, "monotonic", return_value=100.0):
            with self.assertRaises(openai_browser.BrowserAuthError) as caught:
                cdp.call("Page.navigate", {"url": "https://example.invalid"})
        self.assertEqual(caught.exception.status_code, 502)
        self.assertEqual(caught.exception.code, "browser_protocol_error")
        self.assertIn("Page.navigate", str(caught.exception))

        conn.recv.return_value = json.dumps({"id": 2, "result": {
            "exceptionDetails": {"text": "TypeError"}, "result": {"value": 1},
        }})
        with patch.object(openai_browser.time, "monotonic", return_value=100.0):
            with self.assertRaises(openai_browser.BrowserAuthError) as script_caught:
                cdp.evaluate("throw new Error('x')")
        self.assertEqual(script_caught.exception.status_code, 502)
        self.assertEqual(script_caught.exception.code, "browser_script_error")

    def test_evaluate_returns_remote_value(self):
        conn = MagicMock()
        conn.recv.return_value = json.dumps({"id": 1, "result": {"result": {"value": "ok"}}})
        cdp, _, _ = self.make_cdp(conn)
        with patch.object(openai_browser.time, "monotonic", return_value=100.0):
            self.assertEqual(cdp.evaluate("'ok'"), "ok")

    def test_close_exits_websocket_context_and_swallows_close_errors(self):
        conn = MagicMock()
        cdp, _, _ = self.make_cdp(conn)
        cdp.close()
        conn.__exit__.assert_called_once_with(None, None, None)
        conn.close.assert_not_called()
        cdp.close()
        conn.__exit__.assert_called_once_with(None, None, None)
        broken = MagicMock()
        broken.__exit__.side_effect = RuntimeError("already closed")
        broken_cdp, _, _ = self.make_cdp(broken)
        broken_cdp.close()
        broken.__exit__.assert_called_once_with(None, None, None)
