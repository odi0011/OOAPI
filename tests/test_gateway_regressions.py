"""Regression tests for gateway truncation, billing closure, caching and routing."""
from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from app import auth, chat, db, gateway_api, gateway_db, gateway_protocols as proto, gateway_router as router, main, platform_db, pricing, scheduler


def response_text(res):
    return res.body.decode("utf-8", "replace") if hasattr(res, "body") else res.text


class Base(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(db, DATA_DIR=self.scratch, DB_PATH=self.scratch / "panel.db"))
        self.models_cache = {}
        self.enterContext(patch.object(chat, "_models_cache", self.models_cache))
        self.enterContext(patch.object(chat, "_models_generation", {}))
        self.enterContext(patch.object(router, "health_tracker", router.HealthTracker()))
        self.enterContext(patch.object(gateway_api, "_sessions", {}))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({
            "auth": {"registration_enabled": True, "require_email_verification": False},
            "gateway": {
                "max_failover_attempts": 3, "request_timeout_sec": 120,
                "circuit_breaker_threshold": 3, "circuit_breaker_cooldown_sec": 60,
            },
        })
        auth.register_user("regression-admin", "fixture-password-123")
        self.uid = auth.register_user("regression-user", "fixture-password-123")["id"]
        platform_db.adjust_user_balance(self.uid, 5.0)

    def make_account(self, app="workbuddy_ai", name="Account"):
        return db.create_account(app, name, {}, {})

    def make_group_key(self, account_id, model="deepseek-flash", native="deepseek-v4.1-flash",
                       *, allowed=None, **key_options):
        self.models_cache[account_id] = (time.time(), [
            {"id": native, "name": "Fixture", "multiplier": 1.0},
        ])
        gid = gateway_db.create_group({
            "name": f"group-{account_id}-{time.time_ns()}",
            "members": [{"account_id": account_id, "model_routes": {model: native}}],
            "allowed_models": allowed if allowed is not None else [model],
        })["id"]
        key_item, raw = gateway_db.create_gateway_key(
            self.uid, {"group_id": gid, "name": "key", **key_options}
        )
        info = router.validate_gateway_request(raw, client_ip="127.0.0.1", model=model)
        return gid, key_item, raw, info


class LengthTruncation(Base):
    def _req(self, *, stream=False, tools=False):
        body = {
            "model": "deepseek-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": stream,
        }
        if tools:
            body["tools"] = [{"type": "function", "function": {"name": "x", "parameters": {"type": "object"}}}]
        return proto.parse_openai_chat(body)

    def test_non_official_length_and_max_tokens_are_successful_truncation(self):
        aid = self.make_account()
        _, key, _, info = self.make_group_key(aid)
        for finish in ("length", "max_tokens"):
            async def source(account_id, req, finish=finish):
                yield {"type": "delta", "text": "partial"}
                yield {"type": "finish", "reason": finish}
                yield {"type": "usage", "usage": {"prompt_tokens": 4, "completion_tokens": 2}}
            with patch.object(gateway_api, "_stream_ide_bridge", source):
                res = asyncio.run(gateway_api._execute_nonstream(self._req(), info, "127.0.0.1"))
            self.assertEqual(res.status_code, 200, response_text(res))
            body = json.loads(res.body)
            self.assertEqual(body["choices"][0]["finish_reason"], "length")
            self.assertEqual(body["choices"][0]["message"]["content"], "partial")
            rows = gateway_db.list_usage_logs(key_id=key["id"])
            self.assertEqual(rows[0]["status_code"], 200)
            self.assertGreater(rows[0]["cost_od"], 0)
            # reset consumed RPM/quota state between iterations via fresh key is unnecessary for two calls
        # Streaming length must also end cleanly and be charged.
        async def stream_source(account_id, req):
            yield {"type": "delta", "text": "partial stream"}
            yield {"type": "finish", "reason": "length"}
            yield {"type": "usage", "usage": {"prompt_tokens": 4, "completion_tokens": 2}}
        async def run_stream():
            with patch.object(gateway_api, "_stream_ide_bridge", stream_source):
                res = await gateway_api._execute_stream(self._req(stream=True), info, "127.0.0.1")
                return "".join([part async for part in res.body_iterator])
        wire = asyncio.run(run_stream())
        self.assertIn("partial stream", wire)
        self.assertIn('"finish_reason": "length"', wire)
        self.assertIn("[DONE]", wire)
        self.assertNotIn('"error"', wire)

    def test_length_with_partial_tool_call_is_rejected(self):
        aid = self.make_account()
        _, key, _, info = self.make_group_key(aid)
        async def source(account_id, req):
            yield {"type": "tool_calls", "calls": [{"index": 0, "id": "call_1", "type": "function",
                                                     "function": {"name": "x", "arguments": "{\"a\":"}}]}
            yield {"type": "finish", "reason": "length"}
        with patch.object(gateway_api, "_stream_ide_bridge", source):
            res = asyncio.run(gateway_api._execute_nonstream(self._req(tools=True), info, "127.0.0.1"))
        self.assertEqual(res.status_code, 422, response_text(res))
        rows = gateway_db.list_usage_logs(key_id=key["id"])
        self.assertEqual(rows[0]["status_code"], 422)
        self.assertEqual(rows[0]["cost_od"], 0)

    def test_incomplete_response_is_account_scoped(self):
        a1 = self.make_account(name="A1")
        a2 = self.make_account(name="A2")
        candidates = [{"account_id": a1, "app": "workbuddy_ai", "upstream_model": "m"},
                      {"account_id": a2, "app": "workbuddy_ai", "upstream_model": "m"}]
        ids = []
        async def source(account_id, req):
            ids.append(account_id)
            if account_id == a1:
                raise router.GatewayError("truncated", status_code=422, code="incomplete_response")
            yield {"type": "delta", "text": "second account"}
        req = proto.CanonicalRequest("openai", "model", [{"role": "user", "content": "hi"}])
        key = {"id": 1, "user_id": 1, "group_id": 1}
        with (patch.object(gateway_api, "_candidates", AsyncMock(return_value=candidates)),
              patch.object(gateway_api.db, "load_settings", return_value={"gateway": {"max_failover_attempts": 3}}),
              patch.object(gateway_api.db, "get_account_secret", side_effect=lambda aid: {
                  "id": aid, "app": "workbuddy_ai", "credential": {}, "profile": {}}),
              patch.object(gateway_api, "_reserve", return_value=512),
              patch.object(gateway_api.gateway_db, "release_charge"),
              patch.object(gateway_api.gateway_db, "record_usage"),
              patch.object(gateway_api.gateway_db, "reserve_charge"),
              patch.object(gateway_api.pricing, "calculate_request_billing", return_value={
                  "sale_cost_od": 0.0, "upstream_cost_od": 0.0, "profit_od": 0.0,
                  "pricing_source": "optimal", "billing_mode": "standard"}),
              patch.object(gateway_api, "_stream_ide_bridge", source)):
            res = asyncio.run(gateway_api._execute_nonstream(req, key, "127.0.0.1"))
        self.assertEqual(res.status_code, 200, response_text(res))
        self.assertEqual(ids, [a1, a2])


class TraceCache(Base):
    def test_sealed_cache_read_legacy_and_prune(self):
        from app import trace_store
        aid = self.make_account()
        gid, key, _, _ = self.make_group_key(aid)
        gateway_db.record_usage(request_id="cache-test", key_id=key["id"],
                user_id=self.uid, group_id=gid, account_id=aid, protocol="openai",
                model="deepseek-flash", prompt_tokens=0, completion_tokens=0,
                cost_od=0, status_code=200)
        with db.db() as c:
            lid = c.execute("SELECT id FROM gateway_usage_logs").fetchone()[0]
        trace_store._save(self.uid, lid, {"response":b'{"confirm":"not plaintext"}'})
        self.assertEqual(trace_store.read_admin(lid)["response"]["confirm"],"not plaintext")
        if not db.pg.configured():
            return
        with db.db() as c:
            pointer = bytes(c.execute("SELECT payload FROM test_traces").fetchone()[0])
        self.assertTrue(pointer.startswith(trace_store._marker))
        sealed = trace_store._read_cache(pointer)
        self.assertNotIn(b"not plaintext", sealed)
        self.assertIsNone(trace_store._read_cache(trace_store._marker+b"../not-a-trace"))
        with patch.object(trace_store, "_cache_bytes", 0):
            trace_store._sweep(time.time())
        self.assertIsNone(trace_store.read_admin(lid))
        with db.db() as c:
            c.execute("UPDATE test_traces SET payload=? WHERE log_id=?", (sealed,lid))
        self.assertEqual(trace_store.read_admin(lid)["response"]["confirm"],"not plaintext")


class WalletJournal(Base):
    def test_pg_balance_history_survives_retention_and_obeys_rollback(self):
        if not db.pg.configured():
            self.skipTest("requires isolated PostgreSQL fixture")
        from app import wallet_journal
        uid = self.uid
        code = "JOURNAL-REDEEM-TEST"
        platform_db.create_redeem_codes({"code":code,"amount_od":0.123456}, created_by=1)
        platform_db.redeem_code_for_user(code, user_id=uid)
        platform_db.adjust_user_balance(uid, -0.00000001)
        with self.assertRaises(RuntimeError):
            with db.db() as c:
                c.execute("UPDATE users SET balance_od=123 WHERE id=?", (uid,))
                raise RuntimeError("abort")
        with db.db() as c:
            c.execute("DELETE FROM audit_logs WHERE action='balance_adjust'")
            wallet_journal.ensure(c)
            movements = c.execute("SELECT source,delta_units FROM wallet_journal WHERE user_id=? ORDER BY id", (uid,))
            self.assertEqual([tuple(r) for r in movements], [
                ("opening", 0), ("adjustment", 500000000),
                ("redeem", 12345600), ("adjustment", -1),
            ])
            self.assertEqual(wallet_journal.check(c), {
                "events":5, "broken_links":0, "unattributed":0, "balance_mismatches":0,
            })
            c.execute("UPDATE users SET balance_od=0 WHERE id=?", (uid,))
            self.assertEqual(wallet_journal.check(c)["unattributed"], 1)


class ImageAndBilling(Base):
    def test_buffered_tools_timeout_never_charges_undelivered_output(self):
        aid = self.make_account()
        for protocol in ("openai_responses", "claude", "gemini"):
            with self.subTest(protocol=protocol):
                _, key, _, info = self.make_group_key(aid)
                req = proto.parse_openai_chat({
                    "model": "deepseek-flash", "stream": True,
                    "messages": [{"role": "user", "content": "test"}],
                    "tools": [{"type":"function","function":{"name":"x","parameters":{"type":"object"}}}],
                })
                req.protocol = protocol

                async def source(account_id, request):
                    yield {"type": "reasoning", "text": "thinking"}
                    yield {"type": "tool_calls", "calls": [
                        {"index": 0, "id": "never-sent", "type": "function",
                         "function": {"name": "x", "arguments": "{}"}}]}
                    yield {"type":"usage","usage":{"prompt_tokens":628541,"completion_tokens":7397}}
                    raise router.GatewayError("timeout", status_code=504, code="upstream_timeout")

                async def invoke():
                    with patch.object(gateway_api, "_stream_ide_bridge", source):
                        res = await gateway_api._execute_stream(req, info, "127.0.0.1")
                        return "".join([part async for part in res.body_iterator])

                self.assertNotIn("never-sent", asyncio.run(invoke()))
                rows = gateway_db.list_usage_logs(key_id=key["id"], is_superadmin=True)
                self.assertEqual([(r["status_code"], r["cost_od"]) for r in rows], [(504, 0)])
                self.assertEqual(platform_db.get_user_balance(self.uid), 5)
                with db.db() as c:
                    self.assertEqual(c.execute("SELECT count(*) FROM gateway_charge_holds").fetchone()[0], 0)

    def test_receipt_returns_persisted_amount_on_shortfall_and_retry(self):
        key, _ = gateway_db.create_gateway_key(self.uid, {"name": "receipt", "group_id": self._any_group()})
        for output in (50, 60):
            receipt = {}
            gateway_db.record_usage(request_id="receipt-retry", key_id=key["id"], user_id=self.uid,
                                    group_id=key["group_id"], account_id=None, protocol="plain",
                                    model="test", prompt_tokens=20, completion_tokens=output,
                                    cost_od=6, allow_partial=True, receipt=receipt)
            self.assertEqual((receipt["cost_od"], receipt["completion_tokens"]), (5, 50))

    def test_image_base64_does_not_inflate_estimates(self):
        payload = "data:image/png;base64," + ("A" * 240_000)
        req = proto.parse_openai_chat({
            "model": "deepseek-flash", "max_tokens": 64,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "describe"},
                {"type": "image_url", "image_url": {"url": payload}},
            ]}],
        })
        self.assertLess(gateway_api._estimate_prompt_tokens(req), 100)
        self.assertLess(gateway_api._input_estimate(req), 100)

        aid = self.make_account()
        _, key, _, info = self.make_group_key(aid)
        async def source(account_id, request):
            yield {"type": "delta", "text": "small answer"}
        with patch.object(gateway_api, "_stream_ide_bridge", source):
            res = asyncio.run(gateway_api._execute_nonstream(req, info, "127.0.0.1"))
        self.assertEqual(res.status_code, 200, response_text(res))
        row = gateway_db.list_usage_logs(key_id=key["id"])[0]
        self.assertLess(row["prompt_tokens"], 500)
        self.assertLess(row["cost_od"], 0.01)

    def test_record_usage_allow_partial_charges_available_amount(self):
        platform_db.adjust_user_balance(self.uid, 0.5 - 5.0)  # balance = 0.5
        key = gateway_db.create_gateway_key(
            self.uid, {"name": "partial", "group_id": self._any_group()}
        )[0]
        log_id = gateway_db.record_usage(
            key_id=key["id"], user_id=self.uid, group_id=key["group_id"], account_id=None,
            protocol="openai", model="m", prompt_tokens=1, completion_tokens=1,
            cost_od=2.0, upstream_cost_od=0.25, allow_partial=True,
            price_snapshot={"source": "test"},
        )
        self.assertGreater(log_id, 0)
        row = gateway_db.list_usage_logs(key_id=key["id"], is_superadmin=True)[0]
        self.assertAlmostEqual(row["cost_od"], 0.5, places=8)
        self.assertIn("billing_shortfall", row["price_snapshot"])
        self.assertAlmostEqual(platform_db.get_user_balance(self.uid), 0.0, places=8)

    def _any_group(self):
        aid = self.make_account(name="partial-account")
        return gateway_db.create_group({"name": "partial-group", "members": [{"account_id": aid}]})["id"]

    def test_stream_topup_failure_settles_delivered_prefix(self):
        aid = self.make_account()
        _, key, _, info = self.make_group_key(aid)
        calls = {"n": 0}
        orig_reserve = gateway_api._reserve
        def reserve(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise gateway_db.SettlementError(429, "本次请求超出限额，未扣费")
            return orig_reserve(*args, **kwargs)
        async def source(account_id, req):
            yield {"type": "delta", "text": "delivered part"}
            yield {"type": "delta", "text": "x" * 6000}
            yield {"type": "finish", "reason": "stop"}
        req = proto.parse_openai_chat({
            "model": "deepseek-flash", "stream": True,
            "messages": [{"role": "user", "content": "hello"}],
        })
        async def run():
            with patch.object(gateway_api, "_stream_ide_bridge", source), \
                 patch.object(gateway_api, "_reserve", side_effect=reserve):
                res = await gateway_api._execute_stream(req, info, "127.0.0.1")
                return "".join([part async for part in res.body_iterator])
        wire = asyncio.run(run())
        self.assertIn("delivered part", wire)
        self.assertIn("error", wire)
        rows = gateway_db.list_usage_logs(key_id=key["id"], is_superadmin=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status_code"], 429)
        self.assertGreater(rows[0]["cost_od"], 0)
        self.assertIn("stream_failure", rows[0]["price_snapshot"])
        with db.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM gateway_charge_holds").fetchone()[0], 0)

    def test_stream_final_settlement_shortfall_charges_available_balance(self):
        aid = self.make_account()
        # Fallback-priced model: 512 output reservation is ~0.00185; leave only 0.0019.
        platform_db.adjust_user_balance(self.uid, 0.0019 - 5.0)
        _, key, _, info = self.make_group_key(
            aid, model="mystery-model", native="mystery-native", allowed=["mystery-model"]
        )
        async def source(account_id, req):
            yield {"type": "delta", "text": "full answer"}
            yield {"type": "usage", "usage": {"prompt_tokens": 4, "completion_tokens": 900}}
            yield {"type": "finish", "reason": "stop"}
        req = proto.parse_openai_chat({
            "model": "mystery-model", "stream": True,
            "messages": [{"role": "user", "content": "hello"}],
        })
        async def run():
            with patch.object(gateway_api, "_stream_ide_bridge", source):
                res = await gateway_api._execute_stream(req, info, "127.0.0.1")
                return "".join([part async for part in res.body_iterator])
        wire = asyncio.run(run())
        self.assertIn("full answer", wire)
        self.assertIn("[DONE]", wire)
        row = gateway_db.list_usage_logs(key_id=key["id"], is_superadmin=True)[0]
        self.assertEqual(row["status_code"], 200)
        self.assertAlmostEqual(row["cost_od"], 0.0019, places=8)
        self.assertIn("billing_shortfall", row["price_snapshot"])
        self.assertAlmostEqual(platform_db.get_user_balance(self.uid), 0.0, places=8)


class RetryStatusAndHealth(Base):
    def test_bridge_preserves_503_and_retry_after_and_downstream_header(self):
        aid = self.make_account()
        gid, key, raw, _ = self.make_group_key(aid)
        # Make the configured request timeout small enough for fast failover checks.
        req = proto.parse_openai_chat({"model": "deepseek-flash", "messages": [{"role": "user", "content": "hi"}]})
        def failing(*args, **kwargs):
            raise chat.ChatError("上游暂不可用", details={"status_code": 503, "code": "upstream_unavailable",
                                                            "retry_after_sec": 17})
        with patch.object(chat, "chat_stream_for_account_messages", failing):
            with self.assertRaises(router.GatewayError) as caught:
                asyncio.run(anext(gateway_api._stream_ide_bridge(aid, req)))
        self.assertEqual((caught.exception.status_code, caught.exception.code), (503, "upstream_unavailable"))
        self.assertEqual(caught.exception.retry_after, 17)

        async def failing_source(account_id, request):
            error = router.GatewayError("上游限流", status_code=429, code="upstream_throttled")
            error.retry_after = 23
            raise error
            yield
        client = TestClient(main.app)
        self.addCleanup(client.close)
        with patch.object(gateway_api, "_stream_ide_bridge", failing_source):
            res = client.post("/v1/chat/completions", headers={"Authorization": "Bearer " + raw}, json={
                "model": "deepseek-flash", "messages": [{"role": "user", "content": "hi"}],
            })
        self.assertEqual(res.status_code, 429, response_text(res))
        self.assertEqual(res.headers.get("retry-after"), "23")

    def test_health_snapshot_counts_failures_and_terminal_errors_degrade_account(self):
        tracker = router.HealthTracker()
        scope = ("openai", False, "m", False)
        tracker.outcome(1, scope, ok=False, threshold=2)
        snap = tracker.snapshot()[1]
        self.assertEqual(snap["success_rate"], round(3 / 4, 3))
        self.assertEqual(snap["consecutive_errors"], 1)
        tracker.outcome(1, scope, ok=False, threshold=2)
        self.assertTrue(tracker.snapshot()[1]["circuit_open"])
        tracker.deny_channel(2, scope)
        self.assertTrue(tracker.snapshot()[2]["denied"])

        # 401 terminal failures count in health and never hit app-wide block; retry different account.
        a1, a2 = 11, 12
        candidates = [{"account_id": a1, "app": "workbuddy_ai"}, {"account_id": a2, "app": "workbuddy_ai"}]
        ids = []
        async def source(account_id, req):
            ids.append(account_id)
            if account_id == a1:
                raise router.GatewayError("登录失效", status_code=401, code="upstream_auth")
            yield {"type": "delta", "text": "ok"}
        req = proto.CanonicalRequest("openai", "m", [{"role": "user", "content": "hi"}])
        with (patch.object(router, "health_tracker", tracker),
              patch.object(gateway_api, "router", router),
              patch.object(gateway_api, "_candidates", AsyncMock(return_value=candidates)),
              patch.object(gateway_api.db, "load_settings", return_value={"gateway": {
                  "max_failover_attempts": 3, "circuit_breaker_threshold": 1,
                  "circuit_breaker_cooldown_sec": 60}}),
              patch.object(gateway_api.db, "get_account_secret", side_effect=lambda aid: {
                  "id": aid, "app": "workbuddy_ai", "credential": {}, "profile": {}}),
              patch.object(gateway_api, "_reserve", return_value=512),
              patch.object(gateway_api.gateway_db, "reserve_charge"),
              patch.object(gateway_api.gateway_db, "release_charge"),
              patch.object(gateway_api.gateway_db, "record_usage"),
              patch.object(gateway_api.pricing, "calculate_request_billing", return_value={
                  "sale_cost_od": 0.0, "upstream_cost_od": 0.0, "profit_od": 0.0,
                  "pricing_source": "optimal", "billing_mode": "standard"}),
              patch.object(gateway_api, "_stream_ide_bridge", source)):
            res = asyncio.run(gateway_api._execute_nonstream(
                req, {"id": 1, "user_id": 1, "group_id": 1, "_route": {"steps": []}}, "127.0.0.1"
            ))
        self.assertEqual(res.status_code, 200, response_text(res))
        self.assertEqual(ids, [a1, a2])
        self.assertGreaterEqual(tracker.snapshot()[a1]["consecutive_errors"], 1)
        self.assertTrue(tracker.snapshot()[a1]["circuit_open"])

    def test_policy_denied_marks_scope_denied_after_failure(self):
        aid = self.make_account()
        candidates = [{"account_id": aid, "app": "workbuddy_ai"}]
        async def source(account_id, req):
            raise router.GatewayError("渠道拒绝 11128", status_code=400, code="policy_denied")
            yield
        req = proto.CanonicalRequest("openai", "m", [{"role": "user", "content": "hi"}])
        key = {"id": 1, "user_id": 1, "group_id": 1, "_route": {"steps": []}}
        with (patch.object(gateway_api, "_candidates", AsyncMock(return_value=candidates)),
              patch.object(gateway_api.db, "load_settings", return_value={"gateway": {"max_failover_attempts": 3}}),
              patch.object(gateway_api.db, "get_account_secret", return_value={
                  "id": aid, "app": "workbuddy_ai", "credential": {}, "profile": {}}),
              patch.object(gateway_api, "_reserve", return_value=512),
              patch.object(gateway_api.gateway_db, "release_charge"),
              patch.object(gateway_api.gateway_db, "record_usage"),
              patch.object(gateway_api, "_stream_ide_bridge", source)):
            res = asyncio.run(gateway_api._execute_nonstream(req, key, "127.0.0.1"))
        self.assertEqual(res.status_code, 400, response_text(res))
        self.assertGreater(router.health_tracker.route(aid, gateway_api._scope(req), "m").denied_until, time.monotonic())


class CacheAndFailover(Base):
    def test_stale_model_cache_is_ignored_and_single_flight_deduplicates(self):
        aid = self.make_account("workbuddy", "cache-account")
        stale = time.time() - chat.MODELS_TTL - 5
        self.models_cache[aid] = (stale, [{"id": "stale-model"}])
        self.assertIsNone(chat.cached_model_ids(aid))
        self.assertEqual(pricing._account_cached_models_map(aid), {})

        calls = []
        def fake_models(*args, **kwargs):
            calls.append(1)
            time.sleep(0.15)
            return [{"id": "fresh-model"}]
        self.models_cache.clear()
        with patch.object(chat, "_wb_models", side_effect=fake_models), ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: chat.fetch_models_for_account(aid), range(4)))
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(r[0]["id"] == "fresh-model" for r in results))

        # An empty provider catalogue is not cached as a valid directory.
        aid2 = self.make_account("workbuddy", "empty-account")
        with patch.object(chat, "_wb_models", return_value=[]):
            with self.assertRaises(chat.ChatError):
                chat.fetch_models_for_account(aid2)
        self.assertNotIn(aid2, self.models_cache)

    def test_failover_account_cap_and_total_timeout(self):
        ids = []
        async def failing(account_id, req):
            ids.append(account_id)
            raise router.GatewayError("temporary", status_code=502, code="upstream_retryable")
            yield
        candidates = [{"account_id": i, "app": "workbuddy_ai"} for i in range(1, 6)]
        req = proto.CanonicalRequest("openai", "m", [{"role": "user", "content": "hi"}])
        secrets = {i: {"id": i, "app": "workbuddy_ai", "credential": {}, "profile": {}} for i in range(1, 6)}
        with (patch.object(gateway_api, "_candidates", AsyncMock(return_value=candidates)),
              patch.object(gateway_api.db, "load_settings", return_value={"gateway": {
                  "max_failover_attempts": 2, "request_timeout_sec": 10}}),
              patch.object(gateway_api.db, "get_account_secret", side_effect=lambda aid: secrets[aid]),
              patch.object(gateway_api, "_reserve", return_value=512),
              patch.object(gateway_api.gateway_db, "release_charge"),
              patch.object(gateway_api.gateway_db, "record_usage"),
              patch.object(gateway_api, "_stream_ide_bridge", failing)):
            res = asyncio.run(gateway_api._execute_nonstream(
                req, {"id": 1, "user_id": 1, "group_id": 1}, "127.0.0.1"
            ))
        self.assertEqual(res.status_code, 502)
        self.assertEqual(ids, [1, 2])

    def test_with_keepalive_closes_non_official_source(self):
        closed = []
        async def source():
            try:
                yield {"type": "delta", "text": "one"}
                yield {"type": "delta", "text": "two"}
            finally:
                closed.append(True)
        async def take_one():
            it = gateway_api._with_keepalive(source(), 1.0)
            await anext(it)
            await it.aclose()
        asyncio.run(take_one())
        self.assertEqual(closed, [True])


class GatewayClientDisconnect(Base):
    class FakeRequest:
        def __init__(self, raw_key, chunks=()):
            self.method = "POST"
            self.headers = {
                "authorization": f"Bearer {raw_key}",
                "content-type": "application/json",
            }
            self.query_params = {}
            self.client = type("Client", (), {"host": "127.0.0.1"})()
            self._chunks = tuple(chunks)

        async def stream(self):
            for chunk in self._chunks:
                yield chunk
            raise ClientDisconnect()

    def test_body_stream_disconnect_returns_499_without_charge(self):
        aid = self.make_account()
        _, key, raw, _ = self.make_group_key(aid)
        for chunks in ((), (b'{"model":',)):
            with self.subTest(chunks=chunks):
                request = self.FakeRequest(raw, chunks)
                response = asyncio.run(
                    gateway_api.dispatch_gateway_request(request, "v1/chat/completions")
                )
                self.assertIsNotNone(response)
                self.assertEqual(response.status_code, 499)
                self.assertEqual(response.body, b"")
                row = gateway_db.list_usage_logs(key_id=key["id"], is_superadmin=True)[0]
                self.assertEqual((row["status_code"], row["cost_od"]), (499, 0))


class RPMAndScheduler(Base):
    def test_db_backed_rpm_limit_is_shared_across_calls(self):
        aid = self.make_account()
        gid = gateway_db.create_group({"name": "rpm-group", "enabled": True})["id"]
        key, raw = gateway_db.create_gateway_key(self.uid, {"group_id": gid, "name": "rpm", "rpm_limit": 2})
        self.assertTrue(gateway_db.consume_rpm(f"key:{key['id']}", 2, now=1000.0))
        self.assertTrue(gateway_db.consume_rpm(f"key:{key['id']}", 2, now=1000.1))
        self.assertFalse(gateway_db.consume_rpm(f"key:{key['id']}", 2, now=1000.2))
        self.assertTrue(gateway_db.consume_rpm(f"key:{key['id']}", 2, now=1061.0))

    def test_scheduler_catches_up_recent_missed_minute_once(self):
        aid = self.make_account("workbuddy", "sched-account")
        db.save_settings({
            "checkin_enabled": True,
            "test_enabled": False,
            "checkin_times": ["10:01", "10:02"],
            "checkin_rule": {"mode": "daily", "start": "00:00", "interval": 60,
                             "weekdays": [1, 2, 3, 4, 5, 6, 7]},
        })
        called = []
        def fake_run(ids, kind, trigger):
            called.append((tuple(ids), kind, trigger))
        start = datetime(2026, 12, 22, 10, 0, tzinfo=db.TZ)
        with patch.object(scheduler, "service") as svc, patch.object(scheduler, "_last_minute", start):
            svc.run_accounts_async.side_effect = fake_run
            scheduler.tick(datetime(2026, 12, 22, 10, 2, 10, tzinfo=db.TZ))
            scheduler.tick(datetime(2026, 12, 22, 10, 2, 20, tzinfo=db.TZ))
        self.assertEqual(called, [((aid,), "checkin", "schedule"), ((aid,), "checkin", "schedule")])


class CorsAuthAndProtocols(Base):
    def _client(self):
        client = TestClient(main.app)
        self.addCleanup(client.close)
        return client

    def test_exhausted_auth_is_public_503(self):
        client = self._client()
        for stream in (False, True):
            accounts = [self.make_account(name=f"auth-{stream}-{i}") for i in range(2)]
            _, _, raw, _ = self.make_group_key(accounts[0])
            candidates = [dict(account_id=aid,app="workbuddy_ai") for aid in accounts]
            visited = []
            async def source(account_id, req):
                visited.append(account_id)
                raise router.GatewayError("private-token_revoked", status_code=401,code="upstream_auth")
                yield
            with patch.object(gateway_api,"_stream_ide_bridge",source), patch.object(
                    gateway_api,"_candidates",AsyncMock(return_value=candidates)):
                result = client.post("/v1/responses",headers={"Authorization":"Bearer "+raw},
                    json={"model":"deepseek-flash","input":"hi","stream":stream})
            self.assertEqual(result.status_code,503,result.text)
            self.assertEqual(visited,accounts)
            self.assertIn("暂无可用账户",result.text)
            self.assertNotIn("private",result.text)

    def test_public_failure_boundary(self):
        client = self._client()
        for stream, partial in [(False,False),(True,False),(True,True)]:
            aid = self.make_account(name=f"private-{stream}-{partial}")
            _, key, raw, _ = self.make_group_key(aid)
            async def source(*args, **kwargs):
                if partial:
                    yield {"type":"delta","text":"hello"}
                raise router.GatewayError("ChatGPT token_revoked private-login",status_code=401,code="subscription_reauth_required")
            with patch.object(gateway_api,"_stream_ide_bridge",source):
                res = client.post("/v1/chat/completions", headers={"Authorization":"Bearer "+raw},
                    json={"model":"deepseek-flash","messages":[{"role":"user","content":"hi"}],"stream":stream})
            self.assertEqual(res.status_code,200 if partial else 503,res.text[:300])
            self.assertIn("service_unavailable",res.text)
            self.assertNotIn("private-login",res.text)
            admin = gateway_db.list_usage_logs(key_id=key["id"])[0]
            self.assertEqual(admin["status_code"],401)
            self.assertIn("private-login",admin["error"])
            mine = gateway_db.list_usage_logs(key_id=key["id"],user_id=self.uid,is_superadmin=False)[0]
            self.assertEqual(mine["status_code"],503)
            self.assertNotIn("private-login",str(mine))

    def test_auth_happens_before_json_parsing_and_cors_preflight_works(self):
        client = self._client()
        bad = client.post("/v1/chat/completions", content=b"{not json",
                          headers={"Content-Type": "application/json"})
        self.assertEqual(bad.status_code, 401, bad.text)
        aid = self.make_account()
        _, _, raw, _ = self.make_group_key(aid)
        invalid = client.post("/v1/chat/completions", content=b"{not json", headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + raw,
        })
        self.assertEqual(invalid.status_code, 400, response_text(invalid))
        preflight = client.options("/v1/chat/completions", headers={
            "Origin": "https://browser.example.test",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization, content-type",
        })
        self.assertEqual(preflight.status_code, 204)
        self.assertEqual(preflight.headers.get("access-control-allow-origin"), "*")
        self.assertIn("authorization", preflight.headers.get("access-control-allow-headers", "").lower())
        with_origin = client.post("/v1/chat/completions", content=b"{}", headers={
            "Content-Type": "application/json", "Origin": "https://browser.example.test",
        })
        self.assertEqual(with_origin.headers.get("access-control-allow-origin"), "*")

    def test_query_key_only_for_gemini_and_v1beta_alias(self):
        self.assertEqual(router.extract_api_key({}, {"key": "secret"}, allow_query=False), "")
        self.assertEqual(router.extract_api_key({}, {"key": "secret"}, allow_query=True), "secret")
        aid = self.make_account()
        _, _, raw_bad, _ = self.make_group_key(aid)
        client = self._client()
        denied = client.post("/v1/chat/completions?key=" + raw_bad, headers={"Content-Type": "application/json"},
                             json={"model": "test-model", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(denied.status_code, 401, response_text(denied))
        # /v1beta is accepted as a Gemini-compatible alias and query key is allowed there.
        aid2 = self.make_account(name="Gemini account")
        _, _, raw, _ = self.make_group_key(aid2, model="test-model", native="deepseek-v4.1-flash",
                                            allowed=["test-model"])
        seen = {}
        async def fake_execute(req, key_info, client_ip):
            seen["protocol"] = req.protocol
            seen["model"] = req.model
            return JSONResponse({"ok": True})
        with patch.object(gateway_api, "_execute_nonstream", side_effect=fake_execute):
            res = client.post("/v1beta/models/test-model:generateContent?key=" + raw,
                              headers={"Content-Type": "application/json"},
                              json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]})
        self.assertEqual(res.status_code, 200, response_text(res))
        self.assertEqual(seen, {"protocol": "gemini", "model": "test-model"})

    def test_claude_pure_tool_stream_has_no_empty_text_block(self):
        call = {"id": "call_1", "function": {"name": "lookup", "arguments": "{}"}}
        chunks = proto.stream_start_chunks("claude", "claude_tool_req", "m")
        chunks.extend(proto.stream_end_chunks("claude", "claude_tool_req", "m", "", {}, 0,
                                              tool_calls=[call], finish_reason="tool_calls"))
        events = [json.loads(line[6:]) for chunk in chunks for line in chunk.splitlines()
                  if line.startswith("data: ")]
        starts = [e["content_block"] for e in events if e["type"] == "content_block_start"]
        self.assertEqual([block["type"] for block in starts], ["tool_use"])
        self.assertEqual(events[-2]["delta"]["stop_reason"], "tool_use")
        formatted = proto.format_claude_message("chatcmpl_x", "m", "", {}, tool_calls=[call],
                                                finish_reason="stop")
        self.assertEqual(formatted["stop_reason"], "tool_use")

    def test_claude_stream_reasoning_is_visible(self):
        chunks = proto.stream_start_chunks("claude", "claude_reason_req", "m")
        chunks.append(proto.stream_reasoning_chunk("claude_reason_req", "m", "thinking", protocol="claude"))
        chunks.append(proto.stream_delta_chunk("claude", "claude_reason_req", "m", "answer"))
        chunks.extend(proto.stream_end_chunks("claude", "claude_reason_req", "m", "answer", {}, 0))
        events = [json.loads(line[6:]) for chunk in chunks for line in chunk.splitlines()
                  if line.startswith("data: ")]
        thinking = [e for e in events if e["type"] == "content_block_delta"
                    and e["delta"].get("type") == "thinking_delta"]
        self.assertEqual([e["delta"]["thinking"] for e in thinking], ["thinking"])
        text = [e for e in events if e["type"] == "content_block_delta"
                and e["delta"].get("type") == "text_delta"]
        self.assertEqual([e["delta"]["text"] for e in text], ["answer"])


class SharedStateAndResponses(Base):
    def test_health_circuit_and_denial_shared_across_workers(self):
        first = router.HealthTracker(persistent=True)
        second = router.HealthTracker(persistent=True)
        scope = ("openai", False, "model", False)
        first.outcome(11, scope, ok=False, threshold=2, cooldown=60, native="native-a")
        second.refresh()
        self.assertEqual(second.route(11, scope, "native-a").consecutive_errors, 1)
        second.outcome(11, scope, ok=False, threshold=2, cooldown=60, native="native-a")
        first.refresh()
        self.assertGreater(first.route(11, scope, "native-a").open_until, time.monotonic())
        self.assertTrue(first.snapshot()[11]["circuit_open"])
        first.deny_channel(12, scope, "native-b")
        second.refresh()
        self.assertGreater(second.route(12, scope, "native-b").denied_until, time.monotonic())
        self.assertTrue(second.snapshot()[12]["denied"])
        second.outcome(12, scope, ok=True, latency=250, first=100, native="native-b")
        first.refresh()
        self.assertEqual(first.route(12, scope, "native-b").consecutive_errors, 0)

    def test_compact_context_is_authenticated(self):
        formatted = proto.format_openai_responses_compact("chatcmpl_cmp", "m", "secret summary", {})
        compaction = formatted["output"][0]
        self.assertTrue(compaction["encrypted_content"].startswith("odai1_"))
        self.assertNotIn("secret summary", compaction["encrypted_content"])
        parsed = proto.parse_openai_responses({
            "model": "m",
            "input": [compaction, {"role": "user", "content": "continue"}],
        })
        self.assertEqual(parsed.messages[0], {"role": "system", "content": "[Compacted Context]\nsecret summary"})
        content = compaction["encrypted_content"]
        mid = len(content) // 2
        replacement = "A" if content[mid] != "A" else "B"
        tampered = dict(compaction, encrypted_content=content[:mid] + replacement + content[mid + 1:])
        with self.assertRaises(ValueError):
            proto.parse_openai_responses({"model": "m", "input": [tampered, "continue"]})
        import base64
        legacy = dict(compaction, encrypted_content=base64.b64encode(b"forged context").decode())
        with self.assertRaises(ValueError):
            proto.parse_openai_responses({"model": "m", "input": [legacy, "continue"]})
        plaintext_item = {"type": "compaction", "content": "forged context"}
        parsed_plain = proto.parse_openai_responses({"model": "m", "input": [plaintext_item, "continue"]})
        self.assertEqual(parsed_plain.messages, [{"role": "user", "content": "continue"}])

    def test_responses_multimodal_image_input_and_estimate(self):
        image = "data:image/png;base64," + ("B" * 240_000)
        req = proto.parse_openai_responses({
            "model": "m",
            "input": [{"role": "user", "content": [
                {"type": "input_text", "text": "describe"},
                {"type": "input_image", "image_url": image},
            ]}],
        })
        self.assertIsInstance(req.messages[0]["content"], list)
        self.assertEqual(req.messages[0]["content"][0], {"type": "text", "text": "describe"})
        self.assertEqual(req.messages[0]["content"][1]["type"], "image_url")
        self.assertTrue(gateway_api._scope(req)[6])
        self.assertLess(gateway_api._estimate_prompt_tokens(req), 100)
        self.assertLess(gateway_api._input_estimate(req), 100)
        single = proto.parse_openai_responses({
            "model": "m",
            "input": [{"type": "input_image", "image_url": image}, "question"],
        })
        self.assertEqual(single.messages[0]["content"][0]["type"], "image_url")
        self.assertEqual(single.messages[1]["content"], "question")

    def test_responses_reasoning_is_visible_nonstream_and_stream(self):
        formatted = proto.format_openai_responses("chatcmpl_r", "m", "answer", {}, reasoning_content="thinking")
        self.assertEqual(formatted["output"][0]["type"], "reasoning")
        self.assertEqual(formatted["output"][0]["summary"][0]["text"], "thinking")
        self.assertEqual(formatted["output"][1]["type"], "message")

        req_id = "chatcmpl_resp_reason"
        chunks = proto.stream_start_chunks("openai_responses", req_id, "m")
        chunks.append(proto.stream_reasoning_chunk(req_id, "m", "think", protocol="openai_responses"))
        chunks.append(proto.stream_reasoning_chunk(req_id, "m", "ing", protocol="openai_responses"))
        chunks.append(proto.stream_delta_chunk("openai_responses", req_id, "m", "answer"))
        chunks.extend(proto.stream_end_chunks("openai_responses", req_id, "m", "answer", {}, 0,
                                              reasoning_content="thinking"))
        events = []
        for chunk in chunks:
            for line in chunk.splitlines():
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))
        self.assertEqual([e["sequence_number"] for e in events], list(range(len(events))))
        deltas = [e for e in events if e.get("type") == "response.reasoning_summary_text.delta"]
        self.assertEqual("".join(e["delta"] for e in deltas), "thinking")
        reasoning_done = [e for e in events if e.get("type") == "response.output_item.done"
                          and e["item"]["type"] == "reasoning"]
        self.assertEqual(len(reasoning_done), 1)
        self.assertEqual(reasoning_done[0]["output_index"], 0)
        completed = events[-1]["response"]
        self.assertEqual([item["type"] for item in completed["output"]], ["reasoning", "message"])
        done_items = [e for e in events if e.get("type") == "response.output_item.done"]
        self.assertEqual([e["item"] for e in done_items], completed["output"])
        self.assertEqual(done_items[1]["output_index"], 1)
        self.assertEqual(done_items[1]["item"]["content"][0]["text"], "answer")


if __name__ == "__main__":
    unittest.main()
