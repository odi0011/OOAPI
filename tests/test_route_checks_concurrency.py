"""Concurrency contract for the per-account admin diagnostic. No real probes or DB."""
import asyncio
from contextlib import ExitStack
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from app import route_checks as checks


class DiagnosticConcurrencyTest(IsolatedAsyncioTestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.busy = stack.enter_context(patch.object(checks, "_busy", set()))
        self.db = stack.enter_context(patch.object(checks, "db"))
        self.db.RELAY_APPS = {"test-relay"}
        self.db.active_model_holds.return_value = ()
        self.db.get_account_secret.side_effect = lambda aid: aid
        self.tracker = stack.enter_context(patch.object(checks.router, "health_tracker"))
        self.tracker.persistent = False
        self.tracker.route.return_value.denied_until = 0
        self.started = asyncio.Event()
        self.two_started = asyncio.Event()
        self.finish = asyncio.Event()
        self.calls = []

        async def probe(aid, *_):
            self.calls.append(aid)
            self.started.set()
            if len(self.calls) == 2:
                self.two_started.set()
            await self.finish.wait()
            return "ORBIT71", []

        self.probe = stack.enter_context(
            patch.object(checks.api, "_call_relay_nonstream", side_effect=probe)
        )

    @staticmethod
    def run_check(aid=1):
        return checks.run(aid, "test-relay", "native", "model", "普通")

    async def test_same_account_contending_after_persistent_refresh(self):
        self.tracker.persistent = True
        both_waiting, resume = asyncio.Event(), asyncio.Event()
        arrivals = 0

        async def controlled_refresh(refresh):
            nonlocal arrivals
            self.assertIs(refresh, self.tracker.refresh)
            arrivals += 1
            if arrivals == 2:
                both_waiting.set()
            await resume.wait()
            return refresh()

        with patch.object(checks.asyncio, "to_thread", side_effect=controlled_refresh):
            tasks = [asyncio.create_task(self.run_check()) for _ in range(2)]
            try:
                await asyncio.wait_for(both_waiting.wait(), 3)
                # Resume both contenders before allowing the winning probe to finish.
                resume.set()
                asyncio.get_running_loop().call_soon(self.finish.set)
                results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 3)
            finally:
                resume.set()
                self.finish.set()
                await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual(self.calls, [1])
        self.assertEqual([r["result"] for r in results if isinstance(r, dict)], ["已通过"])
        errors = [r for r in results if isinstance(r, BaseException)]
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertEqual(str(errors[0]), "该账户正在测试")
        self.assertEqual(self.busy, set())
        self.assertEqual((await self.run_check())["result"], "已通过")

    async def test_in_memory_guard_survives_rejection_and_releases_on_cancel(self):
        task = asyncio.create_task(self.run_check())
        try:
            await asyncio.wait_for(self.started.wait(), 3)
            with self.assertRaisesRegex(ValueError, "该账户正在测试"):
                await self.run_check()
            self.assertEqual(self.busy, {1})
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(task.cancelled())
        self.assertEqual(self.busy, set())
        self.finish.set()
        self.assertEqual((await self.run_check())["result"], "已通过")
        self.assertEqual(self.calls, [1, 1])
        self.tracker.refresh.assert_not_called()

    async def test_different_accounts_do_not_block_each_other(self):
        tasks = [asyncio.create_task(self.run_check(i)) for i in (1, 2)]
        try:
            await asyncio.wait_for(self.two_started.wait(), 3)
            self.assertEqual(self.busy, {1, 2})
        finally:
            self.finish.set()
            results = await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual([r["result"] for r in results], ["已通过", "已通过"])
        self.assertEqual(self.busy, set())

    async def test_probe_failure_does_not_block_retry(self):
        normal = self.probe.side_effect
        self.probe.side_effect = RuntimeError("simulated probe failure")
        with self.assertRaisesRegex(RuntimeError, "simulated probe failure"):
            await self.run_check()
        self.assertEqual(self.busy, set())
        self.probe.side_effect = normal
        self.finish.set()
        self.assertEqual((await self.run_check())["result"], "已通过")
