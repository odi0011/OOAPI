import json
import socket
import unittest
from unittest.mock import patch

import httpx

from app import chat, extra_chat, providers, relay_http


def _addrinfo(ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, 0, 0, 0) if family == socket.AF_INET6 else (ip, 0)
    return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]


class PublicAddressGuard(unittest.TestCase):
    def setUp(self):
        relay_http._cache.clear()
        self.addCleanup(relay_http._cache.clear)

    def test_private_and_metadata_addresses_rejected(self):
        for address in (
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "0.0.0.0",
            "::1",
            "fc00::1",
            "::ffff:127.0.0.1",
        ):
            with self.subTest(address=address):
                with self.assertRaises(ValueError):
                    relay_http.public_address(address)

    def test_localhost_resolving_private_rejected(self):
        with patch.object(relay_http.socket, "getaddrinfo", return_value=_addrinfo("127.0.0.1")) as lookup:
            with self.assertRaises(ValueError):
                relay_http.public_address("localhost")
            lookup.assert_called_once()

    def test_mixed_public_private_resolution_rejected(self):
        records = _addrinfo("93.184.216.34") + _addrinfo("10.0.0.8")
        with patch.object(relay_http.socket, "getaddrinfo", return_value=records):
            with self.assertRaises(ValueError):
                relay_http.public_address("mixed.example")

    def test_public_address_allowed(self):
        with patch.object(relay_http.socket, "getaddrinfo", return_value=_addrinfo("93.184.216.34")):
            self.assertEqual(relay_http.public_address("example.com"), "93.184.216.34")
        self.assertEqual(relay_http.public_address("93.184.216.34"), "93.184.216.34")


class RequestHookGuard(unittest.TestCase):
    def test_hook_blocks_private_and_metadata_requests(self):
        hook = relay_http.request_hooks(None)["request"][0]
        for url in ("http://127.0.0.1/private", "http://169.254.169.254/latest/meta-data"):
            with self.subTest(url=url):
                request = httpx.Request("GET", url)
                with self.assertRaises(httpx.ConnectError):
                    hook(request)

    def test_redirect_to_private_blocked(self):
        seen = []

        def handler(request):
            seen.append(str(request.url))
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data"},
                request=request,
            )

        with patch.object(relay_http.socket, "getaddrinfo", return_value=_addrinfo("93.184.216.34")):
            with httpx.Client(
                transport=httpx.MockTransport(handler),
                follow_redirects=True,
                event_hooks=relay_http.request_hooks(None),
            ) as client:
                with self.assertRaises(httpx.ConnectError):
                    client.get("https://public.example/start")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0], "https://93.184.216.34/start")

    def test_public_request_allowed_and_pinned(self):
        seen = []

        def handler(request):
            seen.append((request.url.host, request.headers.get("host")))
            return httpx.Response(200, request=request)

        with patch.object(relay_http.socket, "getaddrinfo", return_value=_addrinfo("93.184.216.34")):
            with httpx.Client(
                transport=httpx.MockTransport(handler),
                follow_redirects=True,
                event_hooks=relay_http.request_hooks(None),
            ) as client:
                response = client.get("https://public.example/ok")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen, [("93.184.216.34", "public.example")])


class ClientHookWiring(unittest.TestCase):
    def test_extra_chat_client_adds_hooks(self):
        with patch.object(extra_chat.httpx, "Client") as client_cls:
            extra_chat._client(5.0, None)
        hooks = client_cls.call_args.kwargs["event_hooks"]["request"]
        self.assertEqual(len(hooks), 1)
        with self.assertRaises(httpx.ConnectError):
            hooks[0](httpx.Request("GET", "http://127.0.0.1/"))

    def test_chat_non_relay_client_adds_hooks(self):
        with patch.object(chat.httpx, "Client") as client_cls:
            chat._client(5.0)
        hooks = client_cls.call_args.kwargs["event_hooks"]["request"]
        with self.assertRaises(httpx.ConnectError):
            hooks[0](httpx.Request("GET", "http://169.254.169.254/"))

    def test_chat_relay_keeps_existing_hooks(self):
        proxy = "http://127.0.0.1:3128"
        with patch.object(chat.httpx, "Client") as client_cls, \
                patch.object(chat.codebuddy_proxy, "mounts") as mounts:
            chat._client(5.0, proxy, relay=True, target="https://www.codebuddy.ai")
        mounts.assert_not_called()
        self.assertIn("event_hooks", client_cls.call_args.kwargs)
        self.assertNotIn("mounts", client_cls.call_args.kwargs)

    def test_chat_codebuddy_mounts_skip_hooks(self):
        proxy = "http://127.0.0.1:3128"
        mounted = {"https://www.codebuddy.ai": object()}
        with patch.object(chat.httpx, "Client") as client_cls, \
                patch.object(chat.codebuddy_proxy, "mounts", return_value=mounted):
            chat._client(5.0, proxy, target="https://www.codebuddy.ai")
        self.assertIs(client_cls.call_args.kwargs["mounts"], mounted)
        self.assertNotIn("event_hooks", client_cls.call_args.kwargs)


class ProviderEndpointGuard(unittest.TestCase):
    def setUp(self):
        relay_http._cache.clear()
        self.addCleanup(relay_http._cache.clear)

    def test_workbuddy_private_endpoint_rejected(self):
        for endpoint in ("http://127.0.0.1", "http://169.254.169.254", "https://10.0.0.5"):
            payload = json.dumps({
                "auth": {"accessToken": "tok", "endpoint": endpoint},
                "account": {"uid": "u1"},
            })
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(ValueError):
                    providers.parse_credential("workbuddy", payload)

    def test_workbuddy_localhost_private_rejected(self):
        payload = json.dumps({
            "auth": {"accessToken": "tok", "endpoint": "http://localhost:8080"},
            "account": {"uid": "u1"},
        })
        with patch.object(relay_http.socket, "getaddrinfo", return_value=_addrinfo("127.0.0.1")):
            with self.assertRaises(ValueError):
                providers.parse_credential("workbuddy", payload)

    def test_qoder_trae_monkeycode_private_endpoints_rejected(self):
        cases = (
            ("qoder", json.dumps({"token": "tok", "base_url": "http://127.0.0.1"})),
            ("qoder_global", json.dumps({"token": "tok", "baseUrl": "http://169.254.169.254"})),
            ("trae", json.dumps({"token": "tok", "endpoint": "http://10.0.0.5"})),
            ("trae_global", json.dumps({"token": "tok", "base_url": "http://169.254.169.254"})),
            ("monkeycode", json.dumps({
                "cookie": "monkeycode_ai_session=test", "origin": "http://127.0.0.1",
            })),
        )
        for app, payload in cases:
            with self.subTest(app=app):
                with self.assertRaises(ValueError):
                    providers.parse_credential(app, payload)

    def test_qoder_localhost_private_rejected(self):
        payload = json.dumps({"token": "tok", "base_url": "https://localhost"})
        with patch.object(relay_http.socket, "getaddrinfo", return_value=_addrinfo("127.0.0.1")):
            with self.assertRaises(ValueError):
                providers.parse_credential("qoder", payload)

    def test_public_endpoint_allowed(self):
        with patch.object(relay_http.socket, "getaddrinfo", return_value=_addrinfo("93.184.216.34")):
            credential, _ = providers.parse_credential(
                "qoder", json.dumps({"token": "tok", "base_url": "https://public.example"})
            )
            self.assertEqual(credential["base_url"], "https://public.example")
            credential, _ = providers.parse_credential(
                "workbuddy",
                json.dumps({
                    "auth": {"accessToken": "tok", "endpoint": "https://public.example"},
                    "account": {"uid": "u1"},
                }),
            )
            self.assertEqual(credential["endpoint"], "https://public.example")

    def test_official_defaults_do_not_resolve_dns(self):
        with patch.object(providers.relay_http, "public_address", side_effect=AssertionError("default DNS")):
            wb, _ = providers.parse_credential("workbuddy", json.dumps({
                "auth": {"accessToken": "tok"},
                "account": {"uid": "u1"},
            }))
            self.assertEqual(wb["endpoint"], "https://copilot.tencent.com")
            qoder, _ = providers.parse_credential("qoder", "tok")
            self.assertEqual(qoder["base_url"], "https://openapi.qoder.com.cn")
            trae, _ = providers.parse_credential("trae", "tok")
            self.assertEqual(trae["endpoint"], "https://api.trae.cn")
            monkey, _ = providers.parse_credential("monkeycode", "monkeycode_ai_session=test")
            self.assertEqual(monkey["origin"], "https://monkeycode-ai.com")


if __name__ == "__main__":
    unittest.main()
