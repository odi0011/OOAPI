"""Real local WebSocket mock-CDP regression tests for ``_CDP``.

These tests spin up a loopback ``websockets.sync.server`` and drive the real
``_CDP`` client through it.  They are skipped when ``websockets`` is absent so
minimal development environments still run the rest of the suite.
"""
import base64
import json
import os
import socket
import threading
import unittest
import warnings

from app import openai_browser

try:
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.server import serve as ws_serve
except Exception:  # websockets is an optional browser-maintenance runtime dependency
    ConnectionClosed = Exception
    ws_serve = None


class MockCDPServer:
    """Loopback WebSocket server with a small CDP message dispatcher."""

    def __init__(self, responder=None, *, on_connect=None):
        self.responder = responder
        self.on_connect = on_connect
        self.received = []
        self.event_replies = []
        self.errors = []
        self.connections = set()
        self._connections_lock = threading.Lock()
        self._received_cond = threading.Condition()
        self._server = None
        self._thread = None
        self._stop = threading.Event()
        self.port = None

    def __enter__(self):
        self._server = ws_serve(
            self._serve_connection,
            "127.0.0.1",
            0,
            max_size=None,
            ping_interval=None,
            ping_timeout=None,
        )
        self.port = self._server.socket.getsockname()[1]
        self._thread = threading.Thread(
            target=self._serve, name="mock-cdp-server", daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._stop.set()
        if self._server is not None:
            try:
                self._server.shutdown()
            except Exception:
                pass
        with self._connections_lock:
            connections = list(self.connections)
        for connection in connections:
            try:
                connection.close()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=5)

    def ws_url(self):
        return f"ws://127.0.0.1:{self.port}/devtools/page/test"

    def _serve(self):
        try:
            self._server.serve_forever()
        except Exception as exc:
            if not self._stop.is_set():
                with self._received_cond:
                    self.errors.append(exc)

    def _serve_connection(self, ws):
        with self._connections_lock:
            self.connections.add(ws)
        try:
            if self.on_connect is not None:
                self.on_connect(self, ws)
            while not self._stop.is_set():
                try:
                    raw = ws.recv(timeout=0.2)
                except TimeoutError:
                    continue
                except (ConnectionClosed, OSError):
                    break
                message = self.record(json.loads(raw))
                try:
                    response = self.responder(self, ws, message) if self.responder else None
                except (ConnectionClosed, OSError):
                    break
                except Exception as exc:
                    with self._received_cond:
                        self.errors.append(exc)
                    break
                if response is not None:
                    try:
                        self.send_json(ws, response)
                    except (ConnectionClosed, OSError):
                        break
        finally:
            with self._connections_lock:
                self.connections.discard(ws)

    def record(self, message):
        with self._received_cond:
            self.received.append(message)
            self._received_cond.notify_all()
        return message

    def send_json(self, ws, payload):
        ws.send(json.dumps(payload, separators=(",", ":")))

    def recv_json(self, ws, timeout=5.0):
        return self.record(json.loads(ws.recv(timeout=timeout)))

    def wait_received(self, method, *, count=1, timeout=5.0):
        def ready():
            return sum(1 for item in self.received if item.get("method") == method) >= count

        with self._received_cond:
            return self._received_cond.wait_for(ready, timeout=timeout)


def _basic_responder(server, ws, message):
    method = message.get("method")
    params = message.get("params") or {}
    if method == "Runtime.evaluate":
        return {"id": message["id"], "result": {"result": {"value": params.get("expression")}}}
    return {"id": message["id"], "result": {}}


def _interleaving_responder(server, ws, message):
    method = message.get("method")
    params = message.get("params") or {}
    msg_id = message["id"]
    if method == "Runtime.evaluate":
        expression = params.get("expression")
        if expression == "trigger-events":
            server.send_json(ws, {
                "method": "Network.loadingFailed",
                "params": {"errorText": "E" * 100},
            })
            # A stale/unrelated response must be ignored while waiting for id.
            server.send_json(ws, {"id": msg_id + 1000, "result": {"stale": True}})
            return {"id": msg_id, "result": {"result": {"value": 42}}}
        if expression == "document.readyState":
            return {"id": msg_id, "result": {"result": {"value": "complete"}}}
        return {"id": msg_id, "result": {"result": {"value": expression}}}
    if method == "Page.navigate":
        server.send_json(ws, {
            "method": "Fetch.requestPaused",
            "params": {
                "requestId": "req-asset",
                "request": {"url": "https://chatgpt.com/assets/app.js"},
            },
        })
        return {"id": msg_id, "result": {"frameId": "frame-1"}}
    return {"id": msg_id, "result": {}}


def _event_responder(server, ws, message):
    method = message.get("method")
    params = message.get("params") or {}
    msg_id = message["id"]
    expression = params.get("expression")
    if method == "Runtime.evaluate" and expression == "trigger-callback":
        callback_url = openai_browser._CALLBACK_PREFIX + "?code=abc&state=xyz"
        server.send_json(ws, {
            "method": "Fetch.requestPaused",
            "params": {"requestId": "req-cb", "request": {"url": callback_url}},
        })
        follow = server.recv_json(ws, timeout=5)
        server.event_replies.append(follow)
        # Response for the wait=False request is intentionally sent first; the
        # client must skip it by id and still return the original call result.
        server.send_json(ws, {"id": follow["id"], "result": {}})
        return {"id": msg_id, "result": {"result": {"value": "callback-ok"}}}
    if method == "Runtime.evaluate" and expression in ("trigger-auth-proxy", "trigger-auth-browser"):
        source = "Proxy" if expression.endswith("proxy") else "Browser"
        server.send_json(ws, {
            "method": "Fetch.authRequired",
            "params": {
                "requestId": "req-auth",
                "authChallenge": {"source": source},
            },
        })
        follow = server.recv_json(ws, timeout=5)
        server.event_replies.append(follow)
        server.send_json(ws, {"id": follow["id"], "result": {}})
        return {"id": msg_id, "result": {"result": {"value": "auth-ok"}}}
    return {"id": msg_id, "result": {}}


@unittest.skipUnless(ws_serve is not None, "websockets is not installed")
class CDPRealServerContract(unittest.TestCase):
    def test_call_evaluate_and_navigate_with_ids_events_and_ignored_responses(self):
        with MockCDPServer(_interleaving_responder) as server:
            cdp = openai_browser._CDP(server.ws_url())
            try:
                self.assertEqual(cdp.call("Page.enable"), {})
                self.assertEqual(cdp.evaluate("trigger-events"), 42)
                self.assertEqual(cdp.request_failed, ["E" * 80])

                self.assertIsNone(cdp.navigate("https://example.invalid/"))
                self.assertTrue(server.wait_received("Fetch.continueRequest"))
            finally:
                cdp.close()

        requests = [item for item in server.received if "id" in item]
        methods = [item.get("method") for item in requests]
        self.assertEqual(methods[:3], ["Page.enable", "Runtime.evaluate", "Page.navigate"])
        self.assertIn("Fetch.continueRequest", methods)
        self.assertEqual(methods.count("Runtime.evaluate"), 2)
        ids = [item["id"] for item in requests]
        self.assertEqual(sorted(ids[:4]), [1, 2, 3, 4])
        navigate = next(item for item in requests if item.get("method") == "Page.navigate")
        self.assertEqual(navigate["params"]["url"], "https://example.invalid/")
        continued = next(item for item in requests if item.get("method") == "Fetch.continueRequest")
        self.assertEqual(continued["params"]["requestId"], "req-asset")
        self.assertEqual(server.errors, [])

    def test_large_messages_over_one_mib_in_both_directions(self):
        large_payload = base64.b64encode(os.urandom(1024 * 1024 + 8192)).decode("ascii")
        large_payload = large_payload[:1024 * 1024 + 8192]
        self.assertGreater(len(large_payload.encode("utf-8")), 1024 * 1024)
        large_expression = "large-request:" + large_payload

        def responder(server, ws, message):
            params = message.get("params") or {}
            if message.get("method") == "Runtime.evaluate":
                expression = params.get("expression")
                if expression == "large-result":
                    return {"id": message["id"], "result": {"result": {"value": large_payload}}}
                return {"id": message["id"], "result": {"result": {"value": len(expression)}}}
            return {"id": message["id"], "result": {}}

        with MockCDPServer(responder) as server:
            cdp = openai_browser._CDP(server.ws_url())
            try:
                result = cdp.evaluate("large-result")
                self.assertEqual(result, large_payload)
                self.assertGreater(len(result.encode("utf-8")), 1024 * 1024)
                self.assertEqual(cdp.evaluate(large_expression), len(large_expression))
            finally:
                cdp.close()

        sent = next(
            item for item in server.received
            if item.get("method") == "Runtime.evaluate"
            and (item.get("params") or {}).get("expression") == large_expression
        )
        self.assertEqual(len(sent["params"]["expression"]), len(large_expression))
        self.assertEqual(server.errors, [])

    def test_callback_and_proxy_auth_events_over_wire(self):
        callback_url = openai_browser._CALLBACK_PREFIX + "?code=abc&state=xyz"
        with MockCDPServer(_event_responder) as server:
            cdp = openai_browser._CDP(server.ws_url(), proxy_auth=("user", "secret"))
            try:
                self.assertEqual(cdp.evaluate("trigger-callback"), "callback-ok")
                self.assertEqual(cdp.callback_url, callback_url)
                self.assertEqual(cdp.evaluate("trigger-auth-proxy"), "auth-ok")
                self.assertEqual(cdp.evaluate("trigger-auth-browser"), "auth-ok")
            finally:
                cdp.close()

            no_auth_cdp = openai_browser._CDP(server.ws_url())
            try:
                self.assertEqual(no_auth_cdp.evaluate("trigger-auth-proxy"), "auth-ok")
            finally:
                no_auth_cdp.close()

        replies = server.event_replies
        self.assertEqual(len(replies), 4)
        fulfill = replies[0]
        self.assertEqual(fulfill["method"], "Fetch.fulfillRequest")
        self.assertEqual(fulfill["params"]["requestId"], "req-cb")
        self.assertEqual(fulfill["params"]["responseCode"], 200)
        body = base64.b64decode(fulfill["params"]["body"])
        self.assertIn(b"ODAI auth complete", body)
        self.assertEqual(replies[1]["method"], "Fetch.continueWithAuth")
        self.assertEqual(replies[1]["params"]["authChallengeResponse"], {
            "response": "ProvideCredentials",
            "username": "user",
            "password": "secret",
        })
        self.assertEqual(replies[2]["params"]["authChallengeResponse"], {"response": "CancelAuth"})
        self.assertEqual(replies[3]["params"]["authChallengeResponse"], {"response": "CancelAuth"})
        self.assertEqual(server.errors, [])

    def test_server_close_and_disconnect_map_to_browser_disconnected(self):
        def close_on_request(server, ws, message):
            ws.close(code=1011, reason="mock browser crash")
            return None

        with MockCDPServer(close_on_request) as server:
            cdp = openai_browser._CDP(server.ws_url())
            try:
                with self.assertRaises(openai_browser.BrowserAuthError) as caught:
                    cdp.call("Page.enable", timeout=2.0)
            finally:
                cdp.close()
        self.assertEqual(caught.exception.status_code, 502)
        self.assertEqual(caught.exception.code, "browser_disconnected")
        self.assertIsInstance(caught.exception.__cause__, ConnectionClosed)

        trigger = threading.Event()
        close_sent = threading.Event()

        def close_during_poll(server, ws):
            trigger.wait(timeout=5)
            ws.close(code=1011, reason="mock browser crash")
            close_sent.set()

        with MockCDPServer(_basic_responder, on_connect=close_during_poll) as server:
            cdp = openai_browser._CDP(server.ws_url())
            try:
                trigger.set()
                self.assertTrue(close_sent.wait(timeout=5))
                with self.assertRaises(openai_browser.BrowserAuthError) as poll_caught:
                    cdp.poll(2.0)
            finally:
                cdp.close()
        self.assertEqual(poll_caught.exception.status_code, 502)
        self.assertEqual(poll_caught.exception.code, "browser_disconnected")
        self.assertIsInstance(poll_caught.exception.__cause__, ConnectionClosed)

        abrupt_trigger = threading.Event()
        abrupt_sent = threading.Event()

        def drop_during_poll(server, ws):
            abrupt_trigger.wait(timeout=5)
            try:
                ws.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                ws.socket.close()
            except OSError:
                pass
            abrupt_sent.set()

        with MockCDPServer(_basic_responder, on_connect=drop_during_poll) as server:
            cdp = openai_browser._CDP(server.ws_url())
            try:
                abrupt_trigger.set()
                self.assertTrue(abrupt_sent.wait(timeout=5))
                with self.assertRaises(openai_browser.BrowserAuthError) as drop_caught:
                    cdp.poll(2.0)
            finally:
                cdp.close()
        self.assertEqual(drop_caught.exception.status_code, 502)
        self.assertEqual(drop_caught.exception.code, "browser_disconnected")

    def test_cdp_context_manager_emits_no_deprecation_warning(self):
        with MockCDPServer(_basic_responder) as server:
            with warnings.catch_warnings():
                warnings.simplefilter("error", DeprecationWarning)
                cdp = openai_browser._CDP(server.ws_url())
                try:
                    self.assertEqual(cdp.evaluate("ok"), "ok")
                finally:
                    cdp.close()


if __name__ == "__main__":
    unittest.main()
