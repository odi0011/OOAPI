import threading
import unittest
from unittest.mock import patch
from http.server import HTTPServer, BaseHTTPRequestHandler
import httpx
from app import chat, db, login, gateway_api


class CodeBuddyProxyTest(unittest.TestCase):
    def test_proxy_resolves_hostname(self):
        seen = []

        class Receiver(BaseHTTPRequestHandler):
            def do_CONNECT(self):
                seen.append(self.path)
                self.send_response(502)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Receiver)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        proxy = f"http://127.0.0.1:{server.server_port}"
        target = "https://www.codebuddy.ai"
        with chat._client(2, proxy, target=target) as client:
            with self.assertRaises(httpx.ProxyError):
                client.get(target+"/v3/config")
        self.assertEqual(seen, ["www.codebuddy.ai:443"])

    def test_missing_proxy(self):
        with patch.object(db, "load_settings", return_value={"proxies":[]}):
            for profile in ({}, {"proxy_id":"gone"}):
                with self.assertRaises(chat.ChatError):
                    chat._proxy_for("codebuddy_ai", profile)
                with self.assertRaises(login.LoginError):
                    login._login_proxy_for("codebuddy_ai", profile)
                with self.assertRaises(gateway_api.router.GatewayError):
                    gateway_api._account_proxy({"app":"codebuddy_ai","profile":profile}, {"proxies":[]})
            self.assertIsNone(chat._proxy_for("workbuddy", {}))

    def test_retry_is_connect_only(self):
        from app import codebuddy_proxy
        with patch.object(codebuddy_proxy, "_pool") as pool:
            transport = codebuddy_proxy._Shared("fixture")
            handle = pool.return_value.handle_request
            handle.side_effect = [httpx.ConnectTimeout("timeout"), "ready"]
            self.assertEqual(transport.handle_request(None), "ready")
            handle.reset_mock()
            handle.side_effect = httpx.ReadTimeout("timeout")
            with self.assertRaises(httpx.ReadTimeout):
                transport.handle_request(None)
            handle.assert_called_once()
