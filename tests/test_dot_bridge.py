"""ChatGPT Dot bridge regression tests with synthetic credentials and local storage."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import auth, chat, db, dot_bridge, gateway_api, gateway_db, gateway_router, login, main, openai_provider, pricing, platform_db

KEY_A = "sk-proj-odai-dot-fixture-only-0001"
KEY_B = "sk-proj-odai-dot-fixture-only-0002"
SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()


def make_user(username="dot-user"):
    return auth.register_user(username, "fixture-password-123")


class Recorder:
    def __init__(self, status=200):
        self.status = status
        self.calls = []

    def __call__(self, url, body, headers):
        self.calls.append((url, body, headers))
        if 200 <= self.status < 300:
            try:
                request = json.loads(body)
            except ValueError:
                request = {}
            if "challenge" in request:
                return self.status, json.dumps({"challenge": request["challenge"]}).encode()
        return self.status, b"{}"


class DotBase(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(db, DATA_DIR=scratch, DB_PATH=scratch / "dot.db"))
        self.enterContext(patch.object(chat, "_models_cache", {}))
        self.enterContext(patch.object(chat, "_official_models_cache", {}))
        self.enterContext(patch.object(chat, "_models_generation", {}))
        self.enterContext(patch.object(gateway_router, "health_tracker", gateway_router.HealthTracker()))
        self.enterContext(patch.object(gateway_api, "_sessions", {}))
        self.enterContext(patch.dict(os.environ, {
            "ODAI_OPENAI_KEY_ENABLED": "1",
            "ODAI_OPENAI_CREDENTIAL_KEY": Fernet.generate_key().decode("ascii"),
        }))
        self.enterContext(patch.object(httpx.HTTPTransport, "handle_request",
                                       side_effect=AssertionError("unexpected network")))
        self.enterContext(patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                                       side_effect=AssertionError("unexpected network")))
        self.enterContext(patch.object(dot_bridge, "POLL_INTERVAL", 0.05))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.admin = {"id": 10, "username": "fixture-admin", "role": "superadmin", "permissions": []}
        self.enterContext(patch.dict(main.app.dependency_overrides, {auth.get_current_user: lambda: self.admin}))
        self.secure = TestClient(main.app, base_url="https://odai.test")
        self.plain = TestClient(main.app, base_url="http://odai.test")
        self.addCleanup(self.secure.close)
        self.addCleanup(self.plain.close)

    def create_account(self, *, dots=False, client=None, name="Dot fixture", api_key=KEY_A):
        if dots:
            nonce = str(time.time_ns())
            uid = "acct_" + nonce
            account, _ = login._store_openai_subscription(
                {"auth_mode":"chatgpt_oauth","access_token":"at_fixture_only_" + nonce,
                 "refresh_token":"rt_fixture_only_" + nonce,
                 "account_id":uid,"expires_at":int(time.time())+3600},
                {"base_url":db.OPENAI_API_BASE,"official_auth_mode":"chatgpt_oauth","uid":uid},
                session={"name":name,"dots_enabled":True})
            return account
        payload = {"app": "openai", "name": name, "api_key": api_key, "dots_enabled": dots}
        response = (client or self.secure).post("/api/accounts", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["account"]

    def connection(self, account_id, client=None):
        response = (client or self.secure).get(f"/api/accounts/{account_id}/dot")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def subscribe(self, url, token, recorder):
        payload = {
            "jsonrpc": "2.0", "id": 7, "method": "events/subscribe",
            "params": {
                "name": "task.available",
                "arguments": {"queue": "dot"},
                "delivery": {"mode": "webhook", "url": "https://callback.example.test/events", "secret": SECRET},
                "ttlMs": 3600000,
            },
        }
        with patch.object(dot_bridge, "_webhook_post", side_effect=recorder):
            return self.secure.post(
                f"/dot/mcp/{token}", headers={"Content-Type": "application/json"}, json=payload
            )


class DotAccountAPI(DotBase):
    def test_enable_is_https_gated_by_permission_and_token_never_listed(self):
        account = self.create_account(dots=False)
        aid = account["id"]
        self.assertFalse(self.connection(aid)["enabled"])

        # Plain HTTP and missing account permission cannot toggle Dots.
        denied = self.plain.patch(f"/api/accounts/{aid}", json={"dots_enabled": True})
        self.assertEqual(denied.status_code, 403)
        normal = {"id": 11, "username": "viewer", "role": "viewer", "permissions": []}
        with patch.dict(main.app.dependency_overrides, {auth.get_current_user: lambda: normal}):
            response = self.secure.patch(f"/api/accounts/{aid}", json={"dots_enabled": True})
        self.assertEqual(response.status_code, 403)
        editor = {"id": 12, "username": "editor", "role": "viewer",
                  "permissions": ["accounts:read", "accounts:update"]}
        with patch.dict(main.app.dependency_overrides, {auth.get_current_user: lambda: editor}):
            response = self.secure.patch(f"/api/accounts/{aid}", json={"dots_enabled": True})
            self.assertEqual(response.status_code, 400)
            self.assertIn("ChatGPT 订阅", response.text)
            subscription = self.create_account(dots=True)
            sub_id = subscription["id"]
            self.assertEqual(self.secure.patch(f"/api/accounts/{sub_id}", json={"dots_enabled": False}).status_code, 200)
            enabled = self.secure.patch(f"/api/accounts/{sub_id}", json={"dots_enabled": True})
            self.assertEqual(enabled.status_code, 200, enabled.text)
            self.assertTrue(enabled.json()["account"]["profile"].get("dots_enabled"))
            self.assertIn("/dot/mcp/", self.secure.get(f"/api/accounts/{sub_id}/dot").json()["mcp_url"])
        # Non-OpenAI account creation rejects the Dot option before any upstream call.
        other = self.secure.post("/api/accounts", json={
            "app": "newapi", "name": "Relay", "base_url": "https://relay.example.test",
            "api_key": "relay-fixture", "dots_enabled": True,
        })
        self.assertEqual(other.status_code, 400)
        self.assertIn("OpenAI", other.text)

    def test_toggle_creates_encrypted_connector_and_rotates_token(self):
        account = self.create_account(dots=True)
        aid = account["id"]
        self.assertTrue(account["profile"].get("dots_enabled"))
        self.assertNotIn("odai_dot_", json.dumps(account))
        info = self.connection(aid)
        self.assertTrue(info["enabled"])
        self.assertIn("/dot/mcp/odai_dot_", info["mcp_url"])
        token = info["mcp_url"].rsplit("/", 1)[-1]
        self.assertIn("Dot", info["instructions"])
        self.assertFalse(info["subscription"]["active"])

        # The overview and account detail do not expose the connector token.
        overview = self.secure.get("/api/overview").json()
        self.assertNotIn(token, json.dumps(overview, ensure_ascii=False))
        detail = self.secure.get(f"/api/accounts/{aid}").json()
        self.assertNotIn(token, json.dumps(detail, ensure_ascii=False))
        # Connection URL requires the trusted HTTPS entry.
        self.assertEqual(self.plain.get(f"/api/accounts/{aid}/dot").status_code, 403)
        with db.db() as conn:
            row = conn.execute("SELECT token_enc, token_hash FROM dot_connectors WHERE account_id=?", (aid,)).fetchone()
        self.assertNotIn(token, row["token_enc"])
        self.assertNotEqual(row["token_hash"], token)
        self.assertEqual(row["token_hash"], hashlib.sha256(token.encode()).hexdigest())

        # MCP path token and bearer auth both work.
        init = {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}}
        ok = self.secure.post(f"/dot/mcp/{token}", headers={"Content-Type": "application/json"}, json=init)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["result"]["supportedVersions"], ["2026-07-28"])
        bearer = self.secure.post(
            "/dot/mcp", headers={"Content-Type": "application/json", "Authorization": "Bearer " + token}, json=init
        )
        self.assertEqual(bearer.status_code, 200, bearer.text)
        self.assertEqual(self.secure.post("/dot/mcp", json=init,
                                          headers={"Content-Type": "application/json"}).status_code, 401)
        self.assertEqual(self.secure.post(f"/dot/mcp/{token}", json=init,
                                          headers={"Content-Type": "application/json", "Origin": "https://evil.test"}).status_code, 403)

        rotated = self.secure.post(f"/api/accounts/{aid}/dot/rotate")
        self.assertEqual(rotated.status_code, 200, rotated.text)
        new_token = rotated.json()["mcp_url"].rsplit("/", 1)[-1]
        self.assertNotEqual(new_token, token)
        self.assertEqual(self.secure.post(f"/dot/mcp/{token}", headers={"Content-Type": "application/json"}, json=init).status_code, 401)
        self.assertEqual(self.secure.post(f"/dot/mcp/{new_token}", headers={"Content-Type": "application/json"}, json=init).status_code, 200)

        disabled = self.secure.patch(f"/api/accounts/{aid}", json={"dots_enabled": False})
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertFalse(disabled.json()["account"]["profile"].get("dots_enabled"))
        self.assertEqual(self.secure.post(f"/dot/mcp/{new_token}", headers={"Content-Type": "application/json"}, json=init).status_code, 401)
        self.assertFalse(self.connection(aid)["enabled"])
        with db.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dot_connectors WHERE account_id=?", (aid,)).fetchone()[0], 0)

        reenabled = self.secure.patch(f"/api/accounts/{aid}", json={"dots_enabled": True})
        self.assertEqual(reenabled.status_code, 200, reenabled.text)
        third = self.connection(aid)["mcp_url"].rsplit("/", 1)[-1]
        self.assertNotIn(third, (token, new_token))

    def test_login_account_creation_can_enable_dots(self):
        credential = {
            "auth_mode": "chatgpt_oauth",
            "access_token": "at_fixture_only",
            "refresh_token": "rt_fixture_only",
            "account_id": "acct_login_fixture",
            "expires_at": int(time.time()) + 3600,
        }
        profile = {
            "base_url": db.OPENAI_API_BASE,
            "official_auth_mode": "chatgpt_oauth",
            "uid": "acct_login_fixture",
            "email": "login-dot@example.invalid",
        }
        account, created = login._store_openai_subscription(
            credential, profile, session={"name": "Login Dot", "dots_enabled": True}
        )
        self.assertTrue(created)
        self.assertTrue(account["profile"].get("dots_enabled"))
        info = self.connection(account["id"])
        self.assertTrue(info["enabled"])
        self.assertIn("/dot/mcp/odai_dot_", info["mcp_url"])
        # An existing account is not disabled by a login session without the toggle.
        again, created_again = login._store_openai_subscription(
            credential, profile, session={"name": "Login Dot"}
        )
        self.assertFalse(created_again)
        self.assertTrue(again["profile"].get("dots_enabled"))

    def test_models_include_dot_only_when_enabled(self):
        account = self.create_account(dots=True)
        aid = account["id"]
        with patch("app.openai_provider.list_models", return_value=[{"id": "gpt-fixture", "name": "gpt-fixture"}]) as calls:
            response = self.secure.get(f"/api/accounts/{aid}/models")
            self.assertEqual(response.status_code, 200, response.text)
            ids = [m["id"] for m in response.json()["models"]]
            self.assertEqual(ids, ["gpt-fixture", "dot"])
            self.assertEqual(calls.call_count, 1)
            cached = self.secure.get(f"/api/accounts/{aid}/models")
            self.assertEqual(cached.status_code, 200)
            self.assertEqual([m["id"] for m in cached.json()["models"]], ["gpt-fixture", "dot"])
            self.assertEqual(calls.call_count, 1)
        self.secure.patch(f"/api/accounts/{aid}", json={"dots_enabled": False})
        with patch("app.openai_provider.list_models", return_value=[{"id": "gpt-fixture", "name": "gpt-fixture"}]):
            response = self.secure.get(f"/api/accounts/{aid}/models")
            self.assertEqual([m["id"] for m in response.json()["models"]], ["gpt-fixture"])


class DotProtocol(DotBase):
    def test_mcp_discovery_tools_and_events(self):
        account = self.create_account(dots=True)
        aid = account["id"]
        info = self.connection(aid)
        token = info["mcp_url"].rsplit("/", 1)[-1]
        url = f"/dot/mcp/{token}"

        def rpc(payload):
            return self.secure.post(url, headers={"Content-Type": "application/json"}, json=payload)

        discover = rpc({"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}})
        self.assertEqual(discover.status_code, 200)
        caps = discover.json()["result"]["capabilities"]
        self.assertEqual(caps, {"tools": {}, "events": {}})
        initialize = rpc({"jsonrpc": "2.0", "id": 2, "method": "initialize",
                          "params": {"protocolVersion": "2026-07-28"}})
        self.assertEqual(initialize.json()["result"]["protocolVersion"], "2026-07-28")
        self.assertIn("tools", initialize.json()["result"]["capabilities"])
        self.assertEqual(rpc({"jsonrpc": "2.0", "id": 3, "method": "ping", "params": {}}).json()["result"], {})
        tools = rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}}).json()["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, {
            "list_tasks", "get_task", "claim_task", "heartbeat_task", "complete_task", "release_task",
        })
        events = rpc({"jsonrpc": "2.0", "id": 5, "method": "events/list", "params": {}}).json()["result"]["events"]
        self.assertEqual([event["name"] for event in events], ["task.available", "task.updated"])
        # A notification must return 202 and not execute anything.
        notification = rpc({"jsonrpc": "2.0", "method": "ping", "params": {}})
        self.assertEqual(notification.status_code, 202)
        self.assertEqual(notification.content, b"")
        # Unknown methods and malformed bodies use JSON-RPC errors.
        missing = rpc({"jsonrpc": "2.0", "id": 6, "method": "unknown/method", "params": {}}).json()
        self.assertEqual(missing["error"]["code"], -32601)
        malformed = self.secure.post(url, headers={"Content-Type": "application/json"}, content=b"{")
        self.assertEqual(malformed.status_code, 200)
        self.assertEqual(malformed.json()["error"]["code"], -32700)
        bad_content = self.secure.post(url, headers={"Content-Type": "text/plain"}, content=b"{}")
        self.assertEqual(bad_content.status_code, 415)

        recorder = Recorder()
        subscribed = self.subscribe(None, token, recorder)
        self.assertEqual(subscribed.status_code, 200, subscribed.text)
        result = subscribed.json()["result"]
        self.assertTrue(result["id"].startswith("sub_"))
        self.assertTrue(result["refreshBefore"].endswith("Z"))
        self.assertFalse(result["truncated"])
        self.assertEqual(len(recorder.calls), 1)
        callback_url, body, headers = recorder.calls[0]
        self.assertEqual(callback_url, "https://callback.example.test/events")
        request = json.loads(body)
        self.assertEqual(request["type"], "verification")
        signed = headers["webhook-id"].encode() + b"." + headers["webhook-timestamp"].encode() + b"." + body
        expected = "v1," + base64.b64encode(hmac.new(b"k" * 32, signed, hashlib.sha256).digest()).decode()
        self.assertEqual(headers["webhook-signature"], expected)
        self.assertEqual(headers["X-MCP-Subscription-Id"], result["id"])
        # A repeated subscribe with the same secret/url is cached for five minutes.
        again = self.subscribe(None, token, recorder)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["result"]["id"], result["id"])
        self.assertEqual(len(recorder.calls), 1)
        # Stored subscription secret is encrypted, and status reports the active subscription.
        with db.db() as conn:
            row = conn.execute("SELECT secret_enc FROM dot_subscriptions WHERE id=?", (result["id"],)).fetchone()
        self.assertNotIn(SECRET, row["secret_enc"])
        status = self.connection(aid)
        self.assertTrue(status["subscription"]["active"])
        self.assertEqual(status["subscription"]["count"], 1)

    def test_callback_verification_failure_and_unsubscribe(self):
        account = self.create_account(dots=True)
        aid = account["id"]
        token = self.connection(aid)["mcp_url"].rsplit("/", 1)[-1]
        failing = Recorder(status=503)
        response = self.subscribe(None, token, failing)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["error"]["code"], -32015)
        self.assertEqual(response.json()["error"]["data"]["reason"], "challenge_failed")
        with db.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dot_subscriptions WHERE account_id=?", (aid,)).fetchone()[0], 0)

        recorder = Recorder()
        subscribed = self.subscribe(None, token, recorder)
        self.assertEqual(subscribed.status_code, 200)
        sub_id = subscribed.json()["result"]["id"]
        unsub = self.secure.post(
            f"/dot/mcp/{token}", headers={"Content-Type": "application/json"},
            json={
                "jsonrpc": "2.0", "id": 8, "method": "events/unsubscribe",
                "params": {
                    "name": "task.available", "arguments": {"queue": "dot"},
                    "delivery": {"mode": "webhook", "url": "https://callback.example.test/events"},
                },
            },
        )
        self.assertEqual(unsub.status_code, 200, unsub.text)
        self.assertEqual(unsub.json()["result"], {})
        with db.db() as conn:
            active = conn.execute("SELECT active FROM dot_subscriptions WHERE id=?", (sub_id,)).fetchone()[0]
        self.assertEqual(active, 0)

    def test_idle_worker_uses_no_write_transactions(self):
        self.assertEqual(dot_bridge._pending_work(time.time()), (False, False))

        async def once():
            with (patch.object(dot_bridge, "_tx") as tx,
                  patch.object(asyncio, "sleep", side_effect=asyncio.CancelledError)):
                with self.assertRaises(asyncio.CancelledError):
                    await dot_bridge.worker()
                tx.assert_not_called()
        asyncio.run(once())

    def test_event_delivery_signature_and_retry(self):
        account = self.create_account(dots=True)
        aid = account["id"]
        token = self.connection(aid)["mcp_url"].rsplit("/", 1)[-1]
        recorder = Recorder()
        self.assertEqual(self.subscribe(None, token, recorder).status_code, 200)
        recorder.calls.clear()
        task_id = dot_bridge.submit_task(aid, [{"role": "user", "content": "secret prompt value"}])
        self.assertTrue(dot_bridge._pending_work(time.time())[1])
        self.assertTrue(dot_bridge._pending_work(time.time() + 86400)[0])
        with db.db() as conn:
            rows = conn.execute("SELECT * FROM dot_outbox WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
            stored_payload = conn.execute("SELECT payload_enc FROM dot_tasks WHERE id=?", (task_id,)).fetchone()[0]
        self.assertNotIn("secret prompt value", stored_payload)
        names = {json.loads(row["body"])["name"] for row in rows}
        self.assertEqual(names, {"task.available"})
        # First delivery fails with retryable status, second succeeds with the same event id.
        recorder.status = 503
        with patch.object(dot_bridge, "_webhook_post", side_effect=recorder):
            self.assertTrue(dot_bridge.deliver_one())
        recorder.status = 200
        # Advance due time to make the pending retry immediately available.
        with db.db() as conn:
            conn.execute("UPDATE dot_outbox SET due=? WHERE task_id=?", (time.time() - 1, task_id))
        with patch.object(dot_bridge, "_webhook_post", side_effect=recorder):
            self.assertTrue(dot_bridge.deliver_one())
        emitted = []
        for url, body, headers in recorder.calls:
            event = json.loads(body)
            if event.get("name") == "task.available":
                emitted.append((url, body, headers, event))
        self.assertTrue(emitted)
        release_call = emitted[0]
        signed = (release_call[2]["webhook-id"] + "." + release_call[2]["webhook-timestamp"] + ".").encode() + release_call[1]
        expected = "v1," + base64.b64encode(hmac.new(b"k" * 32, signed, hashlib.sha256).digest()).decode()
        self.assertEqual(release_call[2]["webhook-signature"], expected)
        with db.db() as conn:
            delivered = conn.execute("SELECT COUNT(*) FROM dot_outbox WHERE task_id=? AND status='delivered'", (task_id,)).fetchone()[0]
        self.assertGreaterEqual(delivered, 1)


class DotTaskFlow(DotBase):
    def test_task_lifecycle_tools_and_encrypted_storage(self):
        account = self.create_account(dots=True)
        aid = account["id"]
        token = self.connection(aid)["mcp_url"].rsplit("/", 1)[-1]
        recorder = Recorder()
        self.assertEqual(self.subscribe(None, token, recorder).status_code, 200)
        task_id = dot_bridge.submit_task(aid, [{"role": "user", "content": "private conversation"}])
        with db.db() as conn:
            stored = conn.execute("SELECT payload_enc FROM dot_tasks WHERE id=?", (task_id,)).fetchone()[0]
        self.assertNotIn("private conversation", stored)

        listed = dot_bridge.call_tool(aid, "list_tasks", {"queue": "dot", "status": "queued"})
        self.assertEqual([task["id"] for task in listed["tasks"]], [task_id])
        self.assertEqual(listed["tasks"][0]["payload"]["messages"][0]["content"], "private conversation")
        claimed = dot_bridge.call_tool(aid, "claim_task", {"task_id": task_id})
        lease = claimed["lease_token"]
        self.assertEqual(claimed["task"]["status"], "running")
        self.assertEqual(claimed["task"]["attempts"], 1)
        # A tool call through MCP returns structured content.
        call = self.secure.post(
            f"/dot/mcp/{token}", headers={"Content-Type": "application/json"},
            json={"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                  "params": {"name": "heartbeat_task", "arguments": {"task_id": task_id, "lease_token": lease}}},
        )
        self.assertEqual(call.status_code, 200, call.text)
        body = call.json()["result"]
        self.assertFalse(body["isError"])
        self.assertEqual(body["structuredContent"]["task"]["status"], "running")
        done = dot_bridge.call_tool(aid, "complete_task", {
            "task_id": task_id, "lease_token": lease, "result": {"content": "final private answer"}
        })
        self.assertEqual(done["task"]["status"], "completed")
        self.assertEqual(done["task"]["result"], {"content": "final private answer"})
        with db.db() as conn:
            result_enc = conn.execute("SELECT result_enc FROM dot_tasks WHERE id=?", (task_id,)).fetchone()[0]
        self.assertNotIn("final private answer", result_enc)
        # Duplicate completion with the same result is idempotent, different result conflicts.
        same = dot_bridge.call_tool(aid, "complete_task", {
            "task_id": task_id, "lease_token": lease, "result": {"content": "final private answer"}
        })
        self.assertEqual(same["task"]["status"], "completed")
        with self.assertRaises(dot_bridge.DotError) as conflict:
            dot_bridge.call_tool(aid, "complete_task", {
                "task_id": task_id, "lease_token": lease, "result": {"content": "different"}
            })
        self.assertEqual(conflict.exception.code, "conflict")

        # Release/retry path and terminal failure path.
        second = dot_bridge.submit_task(aid, [{"role": "user", "content": "second"}])
        claimed2 = dot_bridge.call_tool(aid, "claim_task", {"task_id": second})
        released = dot_bridge.call_tool(aid, "release_task", {
            "task_id": second, "lease_token": claimed2["lease_token"], "error": "try later", "retry": True
        })
        self.assertEqual(released["task"]["status"], "queued")
        claimed3 = dot_bridge.call_tool(aid, "claim_task", {"task_id": second})
        failed = dot_bridge.call_tool(aid, "release_task", {
            "task_id": second, "lease_token": claimed3["lease_token"], "error": "cannot answer", "retry": False
        })
        self.assertEqual(failed["task"]["status"], "failed")
        self.assertEqual(failed["task"]["error"], "cannot answer")
        # Tool argument errors are reported as MCP tool errors without reflecting values.
        bad = self.secure.post(
            f"/dot/mcp/{token}", headers={"Content-Type": "application/json"},
            json={"jsonrpc": "2.0", "id": 10, "method": "tools/call",
                  "params": {"name": "get_task", "arguments": {"task_id": "bad value!", "unexpected": "leak"}}},
        ).json()["result"]
        self.assertTrue(bad["isError"])
        self.assertNotIn("leak", json.dumps(bad))

    def test_timeout_cancels_unanswered_task(self):
        account = self.create_account(dots=True)
        aid = account["id"]
        token = self.connection(aid)["mcp_url"].rsplit("/", 1)[-1]
        recorder = Recorder()
        self.assertEqual(self.subscribe(None, token, recorder).status_code, 200)
        with patch.object(dot_bridge, "POLL_INTERVAL", 0.02):
            with self.assertRaises(dot_bridge.DotError) as caught:
                asyncio.run(dot_bridge.complete(
                    aid,
                    type("Req", (), {"protocol": "openai", "messages": [{"role": "user", "content": "hi"}],
                                     "tools": None, "tool_choice": None, "native_input": {}})(),
                    0.5,
                ))
        self.assertEqual(caught.exception.code, "dot_timeout")
        with db.db() as conn:
            status = conn.execute("SELECT status FROM dot_tasks WHERE account_id=?", (aid,)).fetchone()[0]
        self.assertEqual(status, "cancelled")


class DotGatewayE2E(DotBase):
    def setUp(self):
        super().setUp()
        self.user = make_user("dot-gateway-user")
        platform_db.adjust_user_balance(self.user["id"], 10.0)
        self.account = self.create_account(dots=True)
        self.aid = self.account["id"]
        self.group = gateway_db.create_group({
            "name": "Dot group",
            "members": [{"account_id": self.aid, "model_routes": {}}],
            "allowed_models": ["dot"],
        })
        self.key, self.raw = gateway_db.create_gateway_key(
            self.user["id"], {"group_id": self.group["id"], "name": "dot-client"}
        )
        self.headers = {"Authorization": "Bearer " + self.raw}
        self.token = self.connection(self.aid)["mcp_url"].rsplit("/", 1)[-1]
        self.recorder = Recorder()
        self.assertEqual(self.subscribe(None, self.token, self.recorder).status_code, 200)

    def dot_headers(self):
        return {"Authorization": "Bearer " + self.raw, "Content-Type": "application/json"}

    def test_catalog_and_routing_without_openai_directory(self):
        with patch("app.openai_provider.list_models",
                   side_effect=openai_provider.OpenAIError("offline", 502, "upstream_retryable")):
            models = self.secure.get("/v1/models", headers=self.headers)
        self.assertEqual(models.status_code, 200, models.text)
        self.assertEqual([m["id"] for m in models.json()["data"]], ["dot"])
        self.assertEqual(platform_db.get_account_billing(self.aid)["mode"], "unconfigured")
        group = gateway_db.get_group(self.group["id"])
        member = dict(group["members"][0])
        self.assertEqual(member["_dots_enabled"], True)
        catalog = pricing.member_catalog(member)
        self.assertIn("dot", catalog)
        self.assertTrue(catalog["dot"]["_dot"])
        market = pricing.official_market_price("dot", "dot", platform_db.get_account_billing(self.aid))
        self.assertEqual(market["source"], "dot_builtin")
        self.assertGreater(market["output_per_m"], 0)
        # Model matches group catalog and unified pricing views.
        from app import route_modes
        priced = route_modes.preview(self.group["id"],{},[],with_routes=True)
        self.assertIn("dot", [row["model_id"] for row in priced])
        # Tools are rejected before creating any task.
        rejected = self.secure.post("/v1/chat/completions", headers=self.dot_headers(), json={
            "model": "dot", "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "function": {"name": "x", "parameters": {"type": "object"}}}],
        })
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertIn("Dot", rejected.text)
        with db.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dot_tasks").fetchone()[0], 0)

    def test_no_subscription_fails_fast(self):
        account = self.create_account(dots=True, name="Unconnected", api_key=KEY_B)
        conn_info = self.connection(account["id"])["mcp_url"].rsplit("/", 1)[-1]
        self.assertFalse(dot_bridge.has_active_subscription(account["id"]))
        # Use the new account in a separate group to avoid health effects on the primary account.
        gid = gateway_db.create_group({
            "name": "Unconnected group",
            "members": [{"account_id": account["id"], "model_routes": {}}],
            "allowed_models": ["dot"],
        })["id"]
        key, raw = gateway_db.create_gateway_key(self.user["id"], {"group_id": gid, "name": "unconnected"})
        response = self.secure.post("/v1/chat/completions", headers={"Authorization": "Bearer " + raw}, json={
            "model": "dot", "messages": [{"role": "user", "content": "hi"}],
        })
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["error"]["code"], "service_unavailable")
        self.assertEqual(response.json()["error"]["message"], "服务暂不可用，请稍后重试")
        with self.assertRaises(dot_bridge.DotError) as error:
            dot_bridge.submit_task(account["id"], [{"role": "user", "content": "hi"}])
        self.assertEqual(error.exception.code, "dot_not_connected")
        with db.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM dot_tasks WHERE account_id=?", (account["id"],)).fetchone()[0], 0)
        self.assertTrue(conn_info.startswith("odai_dot_"))

    def start_dot_worker(self, handler, needed=1):
        stop = threading.Event()
        seen = []
        errors = []

        def run():
            try:
                deadline = time.time() + 8
                while not stop.is_set() and time.time() < deadline:
                    listed = dot_bridge.call_tool(self.aid, "list_tasks", {"queue": "dot", "status": "queued"})
                    if not listed["tasks"]:
                        time.sleep(0.02)
                        continue
                    item = listed["tasks"][0]
                    claimed = dot_bridge.call_tool(self.aid, "claim_task", {"task_id": item["id"]})
                    seen.append(item)
                    outcome = handler(item)
                    if outcome is None:
                        dot_bridge.call_tool(self.aid, "release_task", {
                            "task_id": item["id"], "lease_token": claimed["lease_token"],
                            "error": "cannot answer", "retry": False,
                        })
                    else:
                        dot_bridge.call_tool(self.aid, "complete_task", {
                            "task_id": item["id"], "lease_token": claimed["lease_token"],
                            "result": {"content": outcome},
                        })
                    if len(seen) >= needed:
                        break
            except Exception as exc:  # pragma: no cover - surfaced in assertion
                errors.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()

        def stop_worker():
            stop.set()
            thread.join(timeout=2)
        self.addCleanup(stop_worker)
        return seen, errors, stop_worker

    def usage_rows(self):
        with db.db() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM gateway_usage_logs ORDER BY id")]

    def test_gateway_records_dot_usage_under_account_for_sync_and_stream(self):
        seen, errors, stop_worker = self.start_dot_worker(lambda item: "hello from dot", needed=2)
        sync = self.secure.post("/v1/chat/completions", headers=self.dot_headers(), json={
            "model": "dot", "messages": [{"role": "user", "content": "hello"}], "max_tokens": 128,
        })
        self.assertEqual(sync.status_code, 200, sync.text)
        self.assertEqual(sync.json()["choices"][0]["message"]["content"], "hello from dot")
        self.assertEqual(sync.json()["model"], "dot")
        self.assertNotIn(self.raw, sync.text)
        stream = self.secure.post("/v1/chat/completions", headers=self.dot_headers(), json={
            "model": "dot", "stream": True, "messages": [{"role": "user", "content": "streaming"}],
        })
        self.assertEqual(stream.status_code, 200, stream.text)
        self.assertIn("text/event-stream", stream.headers["content-type"])
        frames = [json.loads(line[6:]) for line in stream.text.splitlines()
                  if line.startswith("data: ") and line != "data: [DONE]"]
        text = "".join(
            str(choice.get("delta", {}).get("content", ""))
            for frame in frames for choice in (frame.get("choices") or [])
        )
        self.assertEqual(text, "hello from dot")
        self.assertIn("data: [DONE]", stream.text)
        stop_worker()
        self.assertFalse(errors)
        self.assertEqual(len(seen), 2)
        rows = self.usage_rows()
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual((row["status_code"], row["account_id"], row["model"], row["native_model"], row["native_app"]),
                             (200, self.aid, "dot", "dot", "openai"))
            self.assertGreater(row["prompt_tokens"], 0)
            self.assertGreater(row["completion_tokens"], 0)
            self.assertGreater(row["cost_od"], 0)
            snapshot = json.loads(row["price_snapshot"])
            self.assertEqual(snapshot["usage_source"]["prompt_tokens"], "estimated")
            self.assertEqual(snapshot["market"]["source"], "dot_builtin")
        with db.db() as conn:
            holds = conn.execute("SELECT COUNT(*) FROM gateway_charge_holds").fetchone()[0]
            balance = conn.execute("SELECT balance_od FROM users WHERE id=?", (self.user["id"],)).fetchone()[0]
        self.assertEqual(holds, 0)
        self.assertLess(balance, 10.0)

    def test_other_protocols_and_failure_cleanup(self):
        seen, errors, stop_worker = self.start_dot_worker(lambda item: "claude answer", needed=1)
        response = self.secure.post("/v1/messages", headers={
            "x-api-key": self.raw, "anthropic-version": "2023-06-01"
        }, json={
            "model": "dot", "max_tokens": 64,
            "messages": [{"role": "user", "content": "hello"}],
        })
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["type"], "message")
        self.assertEqual(body["content"], [{"type": "text", "text": "claude answer"}])
        stop_worker()
        self.assertFalse(errors)
        self.assertEqual(len(seen), 1)

        # Failed Dot responses are logged with the account and do not leave holds.
        seen2, errors2, stop_worker2 = self.start_dot_worker(lambda item: None, needed=1)
        failed = self.secure.post("/v1/chat/completions", headers=self.dot_headers(), json={
            "model": "dot", "messages": [{"role": "user", "content": "fail"}],
        })
        self.assertEqual(failed.status_code, 502, failed.text)
        self.assertEqual(failed.json()["error"]["code"], "dot_failed")
        self.assertEqual(failed.json()["error"]["message"], "Dot 模型未能完成请求，请稍后重试")
        self.assertNotIn("cannot answer", failed.text)
        stop_worker2()
        self.assertFalse(errors2)
        rows = self.usage_rows()
        self.assertEqual(rows[-1]["status_code"], 502)
        self.assertEqual(rows[-1]["account_id"], self.aid)
        with db.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM gateway_charge_holds").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
