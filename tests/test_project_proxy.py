import asyncio
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import patch

from app import openai_provider as provider, gateway_api, chat


class ProjectProxy(unittest.TestCase):
    def test_project_key_connect(self):
        seen = []

        class Proxy(BaseHTTPRequestHandler):
            def do_CONNECT(self):
                seen.append(self.path)
                self.send_response(502)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Proxy)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        proxy = f"http://127.0.0.1:{server.server_port}"
        key = {"api_key":"sk-proj-fixture"}
        req = SimpleNamespace(model="example", protocol="openai_responses",
                              native_input={"input":"test"}, max_tokens=50)

        async def stream():
            async for _ in provider.stream(req, key, 2, proxy=proxy):
                pass

        for call in (lambda: provider.list_models(key, proxy=proxy),
                     lambda: list(provider.panel_stream(req, key, 2, proxy=proxy)),
                     lambda: asyncio.run(provider.complete(req, key, 2, proxy=proxy)),
                     lambda: asyncio.run(stream())):
            with self.assertRaises(provider.OpenAIError):
                call()
        self.assertEqual(seen, ["api.openai.com:443"] * 4)

    def test_missing_node_does_not_go_direct(self):
        secret = {"app":"openai","profile":{"proxy_id":"gone"}}
        with self.assertRaises(gateway_api.router.GatewayError):
            gateway_api._account_proxy(secret, {"proxies":[]})
        with patch.object(chat.db,"load_settings",return_value={"proxies":[]}):
            with self.assertRaises(chat.ChatError):
                chat._official_proxy(secret)
