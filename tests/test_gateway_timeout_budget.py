"""Tests for gateway attempt timeout budgets, first-token deadlines and relay inner deadlines."""
from __future__ import annotations

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app import gateway_api as api, gateway_protocols as proto, gateway_router as router
from app.gateway_errors import public_error


class AttemptBudgetTable(unittest.TestCase):
    def test_single_account_uses_full_remaining_budget(self):
        for remaining in (120.0, 10.0, 5.0, 0.2):
            with self.subTest(remaining=remaining):
                self.assertAlmostEqual(
                    api._attempt_budget(remaining, 120.0, has_other_accounts=False),
                    remaining,
                )

    def test_multiple_accounts_keep_geometric_share(self):
        for remaining, expected in ((120.0, 72.0), (60.0, 36.0), (30.0, 18.0)):
            with self.subTest(remaining=remaining):
                self.assertAlmostEqual(
                    api._attempt_budget(remaining, 120.0, has_other_accounts=True),
                    expected,
                )
        # Never exceed an explicitly smaller configured timeout.
        self.assertAlmostEqual(api._attempt_budget(200.0, 120.0, has_other_accounts=True), 72.0)

    def test_multiple_accounts_floor_and_small_remaining(self):
        # 20 * 0.6 = 12 > 10s floor.
        self.assertAlmostEqual(api._attempt_budget(20.0, 120.0, has_other_accounts=True), 12.0)
        # 15 * 0.6 = 9 falls back to the 10s floor.
        self.assertAlmostEqual(api._attempt_budget(15.0, 120.0, has_other_accounts=True), 10.0)
        # At or below 10s remaining, the floor is the full remaining budget.
        for remaining in (10.0, 2.0, 0.2, 0.05):
            with self.subTest(remaining=remaining):
                self.assertAlmostEqual(
                    api._attempt_budget(remaining, 120.0, has_other_accounts=True),
                    remaining,
                )
        self.assertEqual(api._attempt_budget(0.0, 120.0, has_other_accounts=True), 0.0)
        self.assertEqual(api._attempt_budget(-1.0, 120.0, has_other_accounts=False), 0.0)

    def test_first_token_budget_clamp(self):
        self.assertEqual(api._first_token_budget(72.0, 120.0), 45.0)
        self.assertEqual(api._first_token_budget(120.0, 200.0), 45.0)
        self.assertEqual(api._first_token_budget(120.0, 30.0), 15.0)
        self.assertEqual(api._first_token_budget(10.0, 120.0), 10.0)


class KeepaliveFirstToken(unittest.IsolatedAsyncioTestCase):
    async def test_first_token_timeout_is_nonterminal_504(self):
        async def slow_source():
            await asyncio.sleep(5)
            yield {"type": "delta", "text": "late"}

        with self.assertRaises(router.GatewayError) as caught:
            await anext(api._with_keepalive(slow_source(), 2.0, first_timeout=0.02))
        error = caught.exception
        self.assertEqual(error.status_code, 504)
        self.assertEqual(error.code, "upstream_first_token_timeout")
        self.assertFalse(api._terminal(error))
        status, code, message = public_error(error.status_code, error.code)
        self.assertEqual((status, code), (504, "timeout"))
        self.assertTrue(message)

    async def test_first_event_then_idle_uses_normal_timeout(self):
        async def source():
            yield {"type": "delta", "text": "first"}
            await asyncio.sleep(0.12)
            yield {"type": "delta", "text": "second"}

        events = [
            event async for event in api._with_keepalive(source(), 0.5, first_timeout=0.05)
        ]
        self.assertEqual([e.get("text") for e in events], ["first", "second"])

    async def test_keepalive_does_not_reset_first_token_deadline(self):
        async def source():
            while True:
                yield {"type": "keepalive"}
                await asyncio.sleep(0.02)

        events = []
        started = time.monotonic()
        with self.assertRaises(router.GatewayError) as caught:
            async for event in api._with_keepalive(source(), 1.0, first_timeout=0.08):
                events.append(event)
        elapsed = time.monotonic() - started
        self.assertEqual(caught.exception.code, "upstream_first_token_timeout")
        self.assertLess(elapsed, 0.6)
        self.assertTrue(any(event.get("type") == "keepalive" for event in events))


class StreamingFirstTokenFailover(unittest.IsolatedAsyncioTestCase):
    async def test_first_token_timeout_fails_over_to_next_account(self):
        seen = []

        async def source(account_id, req):
            seen.append(account_id)
            if account_id == 1:
                await asyncio.sleep(5)
                yield {"type": "delta", "text": "late"}
            yield {"type": "delta", "text": "final"}

        candidates = [
            {"account_id": 1, "app": "workbuddy_ai"},
            {"account_id": 2, "app": "workbuddy_ai"},
        ]
        secrets = {
            aid: {"id": aid, "app": "workbuddy_ai", "credential": {}, "profile": {}}
            for aid in (1, 2)
        }
        req = proto.CanonicalRequest("claude", "model", [], True)
        key = {"id": 1, "user_id": 1, "group_id": 1, "_route": {"steps": []}}
        tracker = router.HealthTracker()
        with (
            patch.object(api, "_candidates", AsyncMock(return_value=candidates)),
            patch.object(api.db, "load_settings", return_value={"gateway": {
                "max_failover_attempts": 3, "request_timeout_sec": 0.2,
                "circuit_breaker_threshold": 3, "circuit_breaker_cooldown_sec": 60,
            }}),
            patch.object(api.db, "get_account_secret", side_effect=lambda aid: secrets[aid]),
            patch.object(api.router, "health_tracker", tracker),
            patch.object(api, "_reserve", return_value=512),
            patch.object(api.gateway_db, "reserve_charge"),
            patch.object(api.gateway_db, "release_charge"),
            patch.object(api.gateway_db, "record_usage"),
            patch.object(api.pricing, "calculate_request_billing", return_value={
                "sale_cost_od": 0.0, "upstream_cost_od": 0.0, "profit_od": 0.0,
                "pricing_source": "optimal", "billing_mode": "standard",
            }),
            patch.object(api, "_stream_ide_bridge", source),
        ):
            res = await api._execute_stream(req, key, "127.0.0.1")
            wire = "".join([part async for part in res.body_iterator])
        self.assertEqual(seen, [1, 2])
        self.assertIn("final", wire)
        self.assertNotIn("late", wire)
        self.assertGreaterEqual(tracker.snapshot()[1]["consecutive_errors"], 1)
        self.assertTrue(any(
            step.get("reason") == "upstream_first_token_timeout"
            for step in key["_route"]["steps"]
        ))


class RelayInnerDeadline(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.secret = {"id": 1, "app": "newapi", "credential": {}, "profile": {}}
        self.candidates = [
            {"id": "k1", "key": "bad-key", "base_url": "https://relay.test", "headers": {}},
            {"id": "k2", "key": "good-key", "base_url": "https://relay.test", "headers": {}},
        ]
        self.req = proto.CanonicalRequest("openai", "model", [{"role": "user", "content": "hi"}])

    async def test_nonstream_expired_deadline_skips_all_inner_candidates(self):
        calls = []

        class FakeClient:
            async def post(self, url, **kwargs):
                calls.append((url, kwargs))
                return httpx.Response(200, json={})

        with (
            patch.object(api.chat, "relay_route_candidates", return_value=self.candidates),
            patch.object(api.router, "get_async_client", return_value=FakeClient()),
            patch.object(api, "_account_proxy", return_value=None),
        ):
            with self.assertRaises(router.GatewayError) as caught:
                await api._call_relay_nonstream(
                    self.secret, self.req, {}, 1.0, deadline=time.monotonic() - 0.01
                )
        self.assertEqual((caught.exception.status_code, caught.exception.code),
                         (504, "upstream_timeout"))
        self.assertEqual(calls, [])

    async def test_nonstream_timeout_does_not_try_next_inner_candidate(self):
        calls = []

        class SlowClient:
            async def post(self, url, **kwargs):
                calls.append(kwargs)
                await asyncio.sleep(1)
                return httpx.Response(200, json={})

        with (
            patch.object(api.chat, "relay_route_candidates", return_value=self.candidates),
            patch.object(api.router, "get_async_client", return_value=SlowClient()),
            patch.object(api, "_account_proxy", return_value=None),
        ):
            with self.assertRaises(router.GatewayError) as caught:
                await api._call_relay_nonstream(
                    self.secret, self.req, {}, 1.0, deadline=time.monotonic() + 0.02
                )
        self.assertEqual((caught.exception.status_code, caught.exception.code),
                         (504, "upstream_timeout"))
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0].get("timeout"), httpx.Timeout)
        self.assertLessEqual(calls[0]["timeout"].read, 0.1)

    async def test_stream_expired_deadline_skips_all_inner_candidates(self):
        calls = []

        class FakeClient:
            def stream(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                raise AssertionError("inner candidate must not be started")

        with (
            patch.object(api.chat, "relay_route_candidates", return_value=self.candidates),
            patch.object(api.router, "get_async_client", return_value=FakeClient()),
            patch.object(api, "_account_proxy", return_value=None),
        ):
            with self.assertRaises(router.GatewayError) as caught:
                async for _ in api._stream_relay(
                    self.secret, self.req, {}, 1.0, deadline=time.monotonic() - 0.01
                ):
                    pass
        self.assertEqual((caught.exception.status_code, caught.exception.code),
                         (504, "upstream_timeout"))
        self.assertEqual(calls, [])

    async def test_stream_deadline_after_failed_candidate_stops_inner_retry(self):
        calls = []
        # Test expiry *after* the first 503, independently of the worker
        # thread scheduling delay during catalog lookup.
        start = time.monotonic()

        class SlowFailureClient:
            def stream(self, method, url, *, timeout=None, **kwargs):
                calls.append(timeout)

                class Context:
                    async def __aenter__(self):
                        clock.monotonic.return_value = start + 0.03
                        return httpx.Response(
                            503, content=b"busy", request=httpx.Request(method, url)
                        )

                    async def __aexit__(self, *args):
                        return False

                return Context()

        with (
            patch.object(api, "_relay_route_candidates_async", return_value=self.candidates),
            patch.object(api, "time", wraps=time) as clock,
            patch.object(api.router, "get_async_client", return_value=SlowFailureClient()),
            patch.object(api, "_account_proxy", return_value=None),
        ):
            clock.monotonic.return_value = start
            with self.assertRaises(router.GatewayError) as caught:
                async for _ in api._stream_relay(
                    self.secret, self.req, {}, 1.0, deadline=start + 0.01
                ):
                    pass
        self.assertEqual((caught.exception.status_code, caught.exception.code),
                         (504, "upstream_timeout"))
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0], httpx.Timeout)
        self.assertLessEqual(calls[0].read, 0.1)


class SharedClientPool(unittest.IsolatedAsyncioTestCase):
    async def test_pool_key_ignores_varying_timeout(self):
        with patch.object(router, "_async_clients", {}):
            first = router.get_async_client(None, 5.0, "https://relay.example/v1")
            second = router.get_async_client(None, 60.0, "https://relay.example/v1")
            try:
                self.assertIs(first, second)
                self.assertEqual(len(router._async_clients), 1)
            finally:
                await first.aclose()


if __name__ == "__main__":
    unittest.main()
