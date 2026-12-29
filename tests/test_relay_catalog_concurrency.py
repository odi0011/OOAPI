"""Regression tests for isolated relay catalogue lookup and invalidation."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import threading
import time
import unittest
from unittest.mock import patch

from app import chat, gateway_api as api, gateway_router as router


class RelayCatalogueEpoch(unittest.TestCase):
    aid = 91001

    def setUp(self):
        self.revision = 0
        self.calls = []
        self.secret_taken = threading.Event()
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        chat.invalidate_models(self.aid)
        self.addCleanup(chat.invalidate_models, self.aid)
        self.addCleanup(self.release.set)
        self.enterContext(patch.object(chat.db, "get_account_secret", self.secret))
        self.enterContext(patch.object(chat.db, "load_settings", return_value={}))
        self.enterContext(patch.object(chat, "_proxy_for", return_value=None))
        self.enterContext(patch.object(chat, "_fetch_relay_key_models", self.catalogue))

    def secret(self, aid):
        self.assertEqual(aid, self.aid)
        keys = [
            {"id": kid, "key": f"fixture-{kid}/{self.revision}", "multiplier": 1.0}
            for kid in ("alpha", "beta")
        ]
        self.secret_taken.set()
        return {
            "id": aid, "app": "newapi", "profile": {},
            "credential": {
                "base_url": "https://synthetic.invalid", "api_key": "fixture",
                "relay_keys": keys, "bound_key_ids": ["alpha", "beta"],
            },
        }

    def catalogue(self, base, headers, proxy):
        self.assertEqual(base, "https://synthetic.invalid")
        key = headers["Authorization"].split(" ")[1]
        self.calls.append(key)
        kid, rev = key.removeprefix("fixture-").split("/")
        self.started.set()
        self.assertTrue(self.release.wait(3))
        available = "target" if (kid, rev) in {("alpha", "0"), ("beta", "1")} else "other"
        return [{"id": available}, {"id": "epoch-" + rev}]

    def test_gateway_reads_credentials_inside_account_lock(self):
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            with chat._account_models_lock(self.aid):
                entered = threading.Event()

                def lookup():
                    entered.set()
                    return chat.relay_route_candidates(self.aid, "target")

                pending = pool.submit(lookup)
                self.assertTrue(entered.wait(1))
                # The blocked lookup must not take a pre-lock snapshot.
                self.assertFalse(self.secret_taken.wait(.05))
                self.revision = 1
                chat.invalidate_models(self.aid)
            self.assertEqual([x["key"] for x in pending.result(2)], ["fixture-beta/1"])
        self.assertEqual(
            [x["key"] for x in chat.relay_route_candidates(self.aid, "target")],
            ["fixture-beta/1"],
        )
        self.assertEqual(self.calls, ["fixture-alpha/1", "fixture-beta/1"])

    def test_panel_refresh_cannot_resurrect_invalidated_catalogue(self):
        self.release.clear()
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            pending = pool.submit(chat.fetch_models_for_account, self.aid, force=True)
            try:
                self.assertTrue(self.started.wait(1))
                self.revision = 1
                chat.invalidate_models(self.aid)
            finally:
                self.release.set()
            pending.result(2)
        self.assertIsNone(chat.cached_model_ids(self.aid))
        self.assertNotIn(self.aid, chat._relay_routes_cache)
        fresh = chat.fetch_models_for_account(self.aid)
        self.assertIn("epoch-1", {m["id"] for m in fresh})
        self.assertNotIn("epoch-0", {m["id"] for m in fresh})
        self.assertEqual(
            self.calls, ["fixture-alpha/0", "fixture-beta/0", "fixture-alpha/1", "fixture-beta/1"],
        )

    def test_older_snapshot_cannot_use_or_overwrite_new_cache(self):
        with chat._models_lock:
            epoch = chat._models_generation.get(self.aid, 0)
        old = self.secret(self.aid)
        self.revision = 1
        chat.invalidate_models(self.aid)
        self.assertEqual(
            [x["key"] for x in chat.relay_route_candidates(self.aid, "target")],
            ["fixture-beta/1"],
        )
        chat._relay_model_candidates(
            "newapi", old["credential"], old["profile"], {}, "target", self.aid,
            generation=epoch,
        )
        self.assertEqual(
            [x["key"] for x in chat.relay_route_candidates(self.aid, "target")],
            ["fixture-beta/1"],
        )
        self.assertEqual(self.calls, ["fixture-alpha/1", "fixture-beta/1", "fixture-alpha/0", "fixture-beta/0"])


class RelayLookupCancellation(unittest.TestCase):
    def test_same_account_waiters_timeout_without_occupying_workers(self):
        release, entered = threading.Event(), threading.Event()
        tag = contextvars.ContextVar("test_catalogue_context", default=None)
        calls = []
        lock = threading.Lock()

        def lookup(aid, model):
            with lock:
                calls.append((aid, tag.get()))
            if aid == 1:
                entered.set()
                if not release.wait(3):
                    raise AssertionError("lookup did not release")
            elif aid == 3:
                raise TimeoutError("lookup-owned timeout")
            return [aid]

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)
        with (
            patch.object(api, "_relay_lookup_pool", pool),
            patch.object(api, "_relay_lookup_states", {}),
            patch.object(api.chat, "relay_route_candidates", lookup),
        ):
            async def main():
                tag.set("one")
                first = asyncio.create_task(api._relay_route_candidates_async(1, "x", time.monotonic() + 2))
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                waiting = [asyncio.create_task(api._relay_route_candidates_async(1, "x", time.monotonic() + .12))
                           for _ in range(12)]
                tag.set("two")
                self.assertEqual(await api._relay_route_candidates_async(2, "x", time.monotonic() + 1), [2])
                errors = await asyncio.gather(*waiting, return_exceptions=True)
                self.assertTrue(all(isinstance(e, router.GatewayError) and e.code == "upstream_timeout" for e in errors))
                with self.assertRaisesRegex(TimeoutError, "lookup-owned timeout"):
                    await api._relay_route_candidates_async(3, "x", time.monotonic() + 1)
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
                state = api._relay_lookup_state(asyncio.get_running_loop())
                self.assertTrue(state.accounts[1].lock.locked())
                self.assertEqual(calls.count((1, "one")), 1)
                release.set()
                for _ in range(100):
                    if not state.accounts:
                        break
                    await asyncio.sleep(.01)
                self.assertFalse(state.accounts)
                self.assertEqual(state.slots._value, 8)
                self.assertEqual(calls, [(1, "one"), (2, "two"), (3, "two")])

            try:
                asyncio.run(main())
            finally:
                release.set()
                pool.shutdown(wait=True)

    def test_expired_job_in_replaced_loop_never_starts(self):
        release, full = threading.Event(), threading.Event()
        lock = threading.Lock()
        calls = []

        def lookup(aid, model):
            with lock:
                calls.append(aid)
                if len(calls) == 8:
                    full.set()
            if aid < 8 and not release.wait(3):
                raise AssertionError("lookup did not release")
            return [aid]

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)
        with (
            patch.object(api, "_relay_lookup_pool", pool),
            patch.object(api, "_relay_lookup_states", {}),
            patch.object(api.chat, "relay_route_candidates", lookup),
        ):
            async def old_loop():
                jobs = [asyncio.create_task(api._relay_route_candidates_async(i, "x", time.monotonic() + 2))
                        for i in range(8)]
                self.assertTrue(await asyncio.to_thread(full.wait, 1))
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)

            async def new_loop():
                with self.assertRaises(router.GatewayError) as err:
                    await api._relay_route_candidates_async(9, "x", time.monotonic() + .09)
                self.assertEqual(err.exception.code, "upstream_timeout")
                release.set()
                # A subsequent valid job must make progress after workers
                # drain, but the queued, expired job must never run.
                self.assertEqual(await api._relay_route_candidates_async(10, "x", time.monotonic() + 1), [10])

            try:
                asyncio.run(old_loop())
                asyncio.run(new_loop())
            finally:
                release.set()
                pool.shutdown(wait=True)
        self.assertNotIn(9, calls)
        self.assertIn(10, calls)


if __name__ == "__main__":
    unittest.main()
