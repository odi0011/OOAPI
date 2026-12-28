"""Deterministic routing-policy simulations and regression tests.

Covers multi-account fairness with hosting quality weights, circuit-breaker
failover/half-open recovery, budget-exhausted account skipping, concurrency
caps/expiry, all-group fast failure and bounded failover attempts.

All simulations use a fixed seed and synthetic traffic only; no network or
real credentials are touched.
"""
from __future__ import annotations

import asyncio
import json
import random
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import (
    chat,
    db,
    gateway_api as api,
    gateway_db,
    gateway_protocols as proto,
    gateway_router as router,
    notices,
    platform_db,
    pricing,
    sharing,
)
from app.hosting import budget as hosting_budget

SEED = 20261227
SCOPE = ("openai", False, "model", False)


def _log(message: str) -> None:
    print(message, flush=True)


def simulate_quality_fairness(rounds: int = 2000) -> dict[str, int]:
    """Run the smart strategy over synthetic healthy accounts with fixed seed."""
    tracker = router.HealthTracker()
    members = [
        dict(account_id=101, app="workbuddy", weight=1, priority=1, enabled=True,
             model_routes={"model": "native"}, _quality_score=95),
        dict(account_id=102, app="workbuddy", weight=1, priority=1, enabled=True,
             model_routes={"model": "native"}, _quality_score=35),
        dict(account_id=103, app="workbuddy", weight=1, priority=1, enabled=True,
             model_routes={"model": "native"}, _quality_score=95,
             state="degraded"),
    ]
    group = dict(id=1, enabled=True, strategy="smart", members=members)
    counts = {101: 0, 102: 0, 103: 0}
    with (
        patch.object(router, "health_tracker", tracker),
        patch.object(pricing, "_account_cached_models_map", return_value={}),
    ):
        for _ in range(rounds):
            candidates = router.select_candidates(
                1,
                model="model",
                scope=SCOPE,
                prefetched_group=group,
                prefetched_members=members,
                settings={"gateway": {"max_failover_attempts": 3}},
                seed=SEED,
            )
            winner = candidates[0]["account_id"]
            counts[winner] += 1
            tracker.outcome(winner, SCOPE, ok=True, latency=600, first=300, native="native")
    return counts


class FairnessSimulationTests(unittest.TestCase):
    def setUp(self):
        self.tracker = router.HealthTracker()
        self.enterContext(patch.object(router, "health_tracker", self.tracker))
        self.enterContext(patch.object(pricing, "_account_cached_models_map", return_value={}))

    def members(self, specs):
        return [
            dict(account_id=aid, app=app, weight=weight, priority=priority,
                 enabled=True, model_routes={"model": "native"}, **extra)
            for aid, app, weight, priority, extra in specs
        ]

    def select(self, group_id, members, **kwargs):
        group = dict(id=group_id, enabled=True, strategy="smart", members=members)
        return router.select_candidates(
            group_id,
            model="model",
            scope=SCOPE,
            prefetched_group=group,
            prefetched_members=members,
            settings={"gateway": {"max_failover_attempts": 3}},
            seed=SEED,
            **kwargs,
        )

    def test_quality_weights_are_proportional_and_never_starve_healthy_accounts(self):
        members = self.members([
            (101, "workbuddy", 1, 1, {"_quality_score": 95}),
            (102, "workbuddy", 1, 1, {"_quality_score": 35}),
        ])
        # quality factor: 0.5 + score/100 => 1.45 vs 0.85, share 63.04% / 36.96%
        expected = {101: 0.6304348, 102: 0.3695652}
        rounds = 2000
        window = 200
        counts = {101: 0, 102: 0}
        windows = {101: [], 102: []}
        sub = {101: 0, 102: 0}
        for index in range(rounds):
            winner = self.select(1, members)[0]["account_id"]
            counts[winner] += 1
            sub[winner] += 1
            self.tracker.outcome(winner, SCOPE, ok=True, latency=600, first=300, native="native")
            if (index + 1) % window == 0:
                windows[101].append(sub[101] / window)
                windows[102].append(sub[102] / window)
                sub = {101: 0, 102: 0}

        share = {aid: counts[aid] / rounds for aid in counts}
        self.assertGreater(counts[102], 0)
        self.assertGreater(share[101], share[102])
        self.assertLessAbs(share[101], expected[101], 0.01)
        self.assertLessAbs(share[102], expected[102], 0.01)
        # Quality tilt is bounded: max 3x between active accounts (factor 0.5..1.5).
        self.assertLessEqual(share[101] / share[102], 3.0)
        self.assertGreaterEqual(share[101] / share[102], 1.2)
        self.assertGreaterEqual(min(windows[102]), 0.30)
        self.assertLessEqual(max(windows[102]), 0.44)

    def test_degraded_account_remains_routed_and_weight_ratio_is_bounded(self):
        members = self.members([
            (101, "workbuddy", 1, 1, {"_quality_score": 95}),
            (102, "workbuddy", 1, 1, {"_quality_score": 35}),
            (103, "workbuddy", 1, 1, {"_quality_score": 95, "state": "degraded"}),
        ])
        # Effective weights: 1.45, 0.85, 1.45 * 0.3 = 0.435
        total = 1.45 + 0.85 + 0.435
        expected = {101: 1.45 / total, 102: 0.85 / total, 103: 0.435 / total}
        rounds = 2000
        counts = {101: 0, 102: 0, 103: 0}
        for _ in range(rounds):
            winner = self.select(2, members)[0]["account_id"]
            counts[winner] += 1
            self.tracker.outcome(winner, SCOPE, ok=True, latency=600, first=300, native="native")
        share = {aid: counts[aid] / rounds for aid in counts}
        for aid in counts:
            self.assertGreater(counts[aid], 0)
            self.assertLessAbs(share[aid], expected[aid], 0.01)
        self.assertLessEqual(max(share.values()) / min(share.values()), 4.0)

    def test_groups_and_models_have_independent_fairness_cursors(self):
        members = self.members([
            (1, "workbuddy", 3, 1, {}),
            (2, "workbuddy", 1, 1, {}),
        ])
        # Group 10 rotates account 1 then 1 then 2...
        self.assertEqual(self.select(10, members)[0]["account_id"], 1)
        self.assertEqual(self.select(10, members)[0]["account_id"], 1)
        # Another group with the same account IDs starts from its own cursor.
        self.assertEqual(self.select(20, members)[0]["account_id"], 1)
        # A different request scope (stream mode) in the same group also
        # starts from its own fairness cursor.
        group = dict(id=10, enabled=True, strategy="smart", members=members)
        other = router.select_candidates(
            10, model="model", scope=("openai", True, "model", False),
            prefetched_group=group, prefetched_members=members,
            settings={"gateway": {"max_failover_attempts": 3}}, seed=SEED,
        )
        self.assertEqual(other[0]["account_id"], 1)

    def test_fixed_seed_gives_reproducible_app_shuffle(self):
        specs = []
        for aid, app in ((1, "workbuddy"), (2, "newapi"), (3, "trae"), (4, "codebuddy_ai")):
            specs.append(dict(account_id=aid, app=app, weight=100, priority=1,
                              enabled=True, model_routes={"model": "native"}))
        sequences = []
        for _ in range(2):
            self.tracker = router.HealthTracker()
            router.health_tracker = self.tracker
            group = dict(id=30, enabled=True, strategy="priority", members=specs)
            run = []
            for _ in range(6):
                candidates = router.select_candidates(
                    30, model="model", scope=SCOPE,
                    prefetched_group=group, prefetched_members=specs,
                    settings={"gateway": {"max_failover_attempts": 3}}, seed=SEED,
                )
                run.append(tuple(m["account_id"] for m in candidates))
            sequences.append(run)
        self.assertEqual(sequences[0], sequences[1])
        self.assertEqual(len(sequences[0]), 6)

    def test_all_accounts_cooling_fails_fast_without_retry(self):
        members = self.members([
            (1, "workbuddy", 1, 1, {}),
            (2, "workbuddy", 1, 1, {}),
        ])
        for aid in (1, 2):
            self.tracker.outcome(aid, SCOPE, ok=False, threshold=1, cooldown=60)
        with self.assertRaises(router.GatewayError) as caught:
            self.select(4, members)
        self.assertEqual((caught.exception.status_code, caught.exception.code),
                         (503, "group_cooling"))

    def test_single_account_circuit_open_half_open_success_and_reopen(self):
        scope = ("openai", False, "model", False)
        self.tracker.outcome(1, scope, ok=False, threshold=2, cooldown=60)
        self.tracker.outcome(1, scope, ok=False, threshold=2, cooldown=60)
        self.assertTrue(self.tracker.snapshot()[1]["circuit_open"])
        route = self.tracker.route(1, scope)
        # Advance the simulated cooldown without sleeping.
        route.open_until = time.monotonic() - 1.0
        self.tracker._states[1].open_until = time.monotonic() - 1.0
        self.assertFalse(self.tracker.snapshot()[1]["circuit_open"])
        # Half-open success closes the breaker and resets consecutive errors.
        self.tracker.outcome(1, scope, ok=True, latency=300, first=150)
        self.assertEqual(self.tracker.route(1, scope).consecutive_errors, 0)
        self.assertEqual(self.tracker.route(1, scope).open_until, 0.0)
        # A failed probe re-opens immediately.
        self.tracker.outcome(1, scope, ok=False, threshold=1, cooldown=60)
        self.tracker.route(1, scope).open_until = time.monotonic() - 1.0
        self.tracker._states[1].open_until = time.monotonic() - 1.0
        self.tracker.outcome(1, scope, ok=False, threshold=1, cooldown=60)
        self.assertTrue(self.tracker.snapshot()[1]["circuit_open"])

    def assertLessAbs(self, value, expected, delta):
        self.assertLess(abs(value - expected), delta, f"{value} vs {expected}")


class HostingSimulationBase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.startPatch(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        db.init_db()
        notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.tracker = router.HealthTracker()
        self.startPatch(patch.object(router, "health_tracker", self.tracker))
        self.startPatch(patch.object(pricing, "_account_cached_models_map", return_value={}))
        with db.db() as c:
            for row in ((1, "admin", "superadmin"), (2, "owner", "viewer"), (3, "caller", "viewer")):
                c.execute(
                    "INSERT INTO users(id,username,role,password_hash,created_at,updated_at) "
                    "VALUES(?,?,?,'','','')",
                    row,
                )
        sharing.save(dict(apps=["workbuddy"], fee=5, limit=0),
                     dict(id=1, username="admin", role="superadmin"))

    def startPatch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def add_hosted(self, aid, *, value=100.0, concurrency=3, state="active"):
        with db.db() as c:
            c.execute(
                "INSERT OR IGNORE INTO accounts(id,app,name,credential,profile,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (aid, "workbuddy", f"acct-{aid}", "{}", "{}", "", ""),
            )
            c.execute(
                """INSERT OR REPLACE INTO hosting_accounts(
                       aid, owner, state, daily_budget_kind, daily_budget_value,
                       concurrency_limit, allow_self_use, image_daily_limit
                   ) VALUES(?,?,?,?,?,?,0,0)""",
                (aid, 2, state, "od", value, concurrency),
            )
        return aid

    @staticmethod
    def members(*aids):
        return [
            dict(account_id=aid, app="workbuddy", weight=1, priority=1, enabled=True,
                 model_routes={"model": "native"})
            for aid in aids
        ]

    def select_for(self, members, group_id=1):
        eligible = sharing.candidates(members, 3)
        group = dict(id=group_id, enabled=True, strategy="smart", members=members)
        return router.select_candidates(
            group_id,
            model="model",
            scope=SCOPE,
            caller=3,
            prefetched_group=group,
            prefetched_members=eligible,
            settings={"gateway": {"max_failover_attempts": 3}},
        )

    def usage_today(self, aid, now):
        with db.db() as c:
            usage = hosting_budget.daily_usage(c, aid, now=now)
            used = c.execute(
                "SELECT COALESCE(SUM(CASE WHEN aid=? THEN amount_od ELSE 0 END),0) "
                "FROM hosting_budget_holds WHERE expires_at > ?", (aid, now)
            ).fetchone()[0]
        return usage, float(used or 0)


class HostingRoutingSimulationTests(HostingSimulationBase):
    def test_circuit_open_shifts_burst_within_budget_and_concurrency_then_recovers(self):
        a, b = self.add_hosted(1, value=100, concurrency=2), self.add_hosted(2, value=6, concurrency=2)
        members = self.members(a, b)
        self.tracker.outcome(a, SCOPE, ok=False, threshold=2, cooldown=60, native="native")
        self.tracker.outcome(a, SCOPE, ok=False, threshold=2, cooldown=60, native="native")
        self.assertTrue(self.tracker.snapshot()[a]["circuit_open"])

        now = int(time.time())
        accepted = []
        rejected = 0
        fast_failed = 0
        for index in range(20):
            try:
                candidates = self.select_for(members)
            except router.GatewayError as exc:
                self.assertEqual(exc.status_code, 503)
                fast_failed += 1
                continue
            self.assertEqual({m["account_id"] for m in candidates}, {b})
            aid = candidates[0]["account_id"]
            try:
                with db.db() as conn:
                    hosting_budget.reserve(conn, f"burst-{index}", aid, 2, now=now)
                accepted.append(aid)
            except hosting_budget.HostingBudgetError:
                rejected += 1

        self.assertEqual(accepted, [b, b])
        self.assertEqual(rejected, 0)
        self.assertEqual(fast_failed, 18)
        self.assertEqual(len(accepted), 2)
        self.assertEqual(len(set(accepted)), 1)
        usage_b, held_b = self.usage_today(b, now)
        self.assertEqual(usage_b["in_flight"], 2)
        self.assertLessEqual(usage_b["reserved_od"], 6.0)
        self.assertAlmostEqual(held_b, 4.0, places=8)
        self.assertEqual(self.tracker.get(b).error_count, 0)
        with db.db() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM hosting_budget_holds WHERE aid=?", (a,)).fetchone()[0],
                0,
            )
            hosting_budget.release(conn, "burst-0")
            hosting_budget.release(conn, "burst-1")

        # Releasing capacity lets the remaining healthy account serve again.
        with db.db() as conn:
            hosting_budget.reserve(conn, "burst-recovered", b, 2, now=now)
        usage_b, held_b = self.usage_today(b, now)
        self.assertEqual(usage_b["in_flight"], 1)
        self.assertAlmostEqual(held_b, 2.0, places=8)
        with db.db() as conn:
            hosting_budget.release(conn, "burst-recovered")

        # Half-open recovery: cooldown expired -> A is routable again; success
        # closes the breaker and both accounts share traffic.
        var_a = self.tracker.route(a, SCOPE, "native")
        var_a.open_until = time.monotonic() - 1.0
        if a in self.tracker._states:
            self.tracker._states[a].open_until = time.monotonic() - 1.0
        recovered = self.select_for(members)
        self.assertEqual({m["account_id"] for m in recovered}, {a, b})
        self.tracker.outcome(a, SCOPE, ok=True, latency=250, first=120, native="native")
        self.assertEqual(self.tracker.route(a, SCOPE, "native").consecutive_errors, 0)
        self.assertEqual(self.tracker.route(a, SCOPE, "native").open_until, 0.0)
        self.assertFalse(self.tracker.snapshot()[a]["circuit_open"])
        counts = {a: 0, b: 0}
        for _ in range(200):
            aid = self.select_for(members)[0]["account_id"]
            counts[aid] += 1
            self.tracker.outcome(aid, SCOPE, ok=True, latency=600, first=300, native="native")
        self.assertGreater(counts[a], 60)
        self.assertGreater(counts[b], 60)
        self.assertLessEqual(max(counts.values()) / min(counts.values()), 2.0)

    def test_budget_exhausted_account_is_filtered_and_not_counted_as_failure(self):
        today = hosting_budget._day_for(time.time())
        a, b = self.add_hosted(11, value=10), self.add_hosted(12, value=1000)
        with db.db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO hosting_daily_usage(aid,day,used_od,calls,tokens,images) "
                "VALUES(?,?,?,1,0,0)", (a, today, 10.0),
            )
        members = self.members(a, b)
        eligible = sharing.candidates(members, 3)
        self.assertEqual([m["account_id"] for m in eligible], [b])
        for _ in range(50):
            candidates = self.select_for(members)
            self.assertEqual({m["account_id"] for m in candidates}, {b})
        self.assertEqual(self.tracker.get(a).error_count, 0)
        self.assertEqual(self.tracker.get(a).consecutive_errors, 0)
        self.assertFalse(self.tracker.snapshot().get(a, {}).get("circuit_open", False))

    def test_concurrency_cap_rejects_immediately_and_release_frees_slot(self):
        a = self.add_hosted(21, value=100, concurrency=2)
        now = int(time.time())
        with db.db() as conn:
            hosting_budget.reserve(conn, "c-1", a, 5, now=now)
            hosting_budget.reserve(conn, "c-2", a, 5, now=now)
            with self.assertRaises(hosting_budget.HostingBudgetError) as caught:
                hosting_budget.reserve(conn, "c-3", a, 5, now=now)
            self.assertIn("并发", str(caught.exception))
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM hosting_budget_holds WHERE aid=?", (a,)).fetchone()[0],
                2,
            )
        # Admission filters the full account immediately (no queue/retry).
        self.assertEqual(sharing.candidates(self.members(a), 3), [])
        with db.db() as conn:
            self.assertTrue(hosting_budget.release(conn, "c-1"))
        self.assertEqual([m["account_id"] for m in sharing.candidates(self.members(a), 3)], [a])
        with db.db() as conn:
            hosting_budget.reserve(conn, "c-4", a, 5, now=now)
        self.assertEqual(sharing.candidates(self.members(a), 3), [])

    def test_expired_holds_do_not_leak_concurrency_or_budget_admission(self):
        a = self.add_hosted(31, value=100, concurrency=1)
        now = int(time.time())
        with db.db() as conn:
            hosting_budget.reserve(conn, "expired", a, 10, now=now - 3600, ttl=60)
        # Both the batched admission path and the per-account fallback must
        # ignore expired holds.
        self.assertEqual([m["account_id"] for m in sharing.candidates(self.members(a), 3)], [a])
        with db.db() as conn:
            row = conn.execute("SELECT * FROM hosting_accounts WHERE aid=?", (a,)).fetchone()
            self.assertTrue(sharing._new_eligible(conn, row, 3))
            usage = hosting_budget.daily_usage(conn, a, now=now)
            self.assertEqual(usage["in_flight"], 0)
            self.assertEqual(usage["reserved_od"], 0.0)
        with db.db() as conn:
            hosting_budget.reserve(conn, "live", a, 10, now=now)
        self.assertEqual(sharing.candidates(self.members(a), 3), [])
        with db.db() as conn:
            row = conn.execute("SELECT * FROM hosting_accounts WHERE aid=?", (a,)).fetchone()
            self.assertFalse(sharing._new_eligible(conn, row, 3))

    def test_all_accounts_unavailable_fast_fails(self):
        a, b = self.add_hosted(41, value=0), self.add_hosted(42, value=0)
        with self.assertRaises(router.GatewayError) as caught:
            self.select_for(self.members(a, b))
        self.assertEqual(caught.exception.status_code, 503)
        started = time.perf_counter()
        for _ in range(100):
            with self.assertRaises(router.GatewayError):
                self.select_for(self.members(a, b))
        self.assertLess(time.perf_counter() - started, 2.0)


class GatewayFailoverSimulationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tracker = router.HealthTracker()
        self.enterContext(patch.object(router, "health_tracker", self.tracker))
        self.enterContext(patch.object(api.db, "load_settings", return_value={"gateway": {
            "max_failover_attempts": 3, "request_timeout_sec": 10,
            "circuit_breaker_threshold": 3, "circuit_breaker_cooldown_sec": 60,
        }}))
        self.secrets = {
            aid: {"id": aid, "app": "workbuddy_ai", "credential": {}, "profile": {}}
            for aid in range(1, 10)
        }
        self.enterContext(patch.object(api.db, "get_account_secret", side_effect=lambda aid: self.secrets[aid]))
        self.enterContext(patch.object(api.gateway_db, "reserve_charge"))
        self.enterContext(patch.object(api.gateway_db, "release_charge"))
        self.log = self.enterContext(patch.object(api.gateway_db, "record_usage"))
        self.enterContext(patch.object(api.pricing, "calculate_request_billing", return_value=dict(
            sale_cost_od=0.0, upstream_cost_od=0.0, profit_od=0.0,
            pricing_source="optimal", billing_mode="standard",
        )))

    def candidates(self, pairs):
        return [
            {"account_id": aid, "app": "workbuddy_ai", "upstream_model": native,
             "enabled": True}
            for aid, native in pairs
        ]

    async def test_virtual_flash_uses_real_model_for_billing_and_native_for_transport(self):
        from app import flash_variant as fv
        async def source(aid, native):
            self.assertEqual(native.model, "deepseek-v4.1-flash")
            self.assertEqual(native.messages[0],dict(role="system",content="Concise"))
            self.assertEqual(native.messages[1]["content"],"hi")
            yield {"type":"delta","text":"ok"}
            yield {"type":"usage","usage":{"prompt_tokens":10,"completion_tokens":5}}
            yield {"type":"finish","reason":"stop"}
        for stream in (False,True):
            req = proto.CanonicalRequest("openai",fv.ALIAS,[dict(role="user",content="hi")],stream=stream)
            key = dict(id=1,user_id=1,group_id=1,flash_variant=True,flash_style="Concise",_route={"steps":[]})
            fv.resolve(req,key)
            self.assertEqual(req.model,fv.BASE)
            with (patch.object(api,"_candidates",AsyncMock(return_value=self.candidates([(1,"deepseek-v4.1-flash")]))),
                  patch.object(api,"_reserve",return_value=512),patch.object(api,"_stream_ide_bridge",source)):
                execute = api._execute_stream if stream else api._execute_nonstream
                res = await execute(req,key,"127.0.0.1")
                body = str([x async for x in res.body_iterator]) if stream else str(res.body)
            self.assertIn(fv.ALIAS,body)
            self.assertEqual(self.log.call_args.kwargs["model"],fv.ALIAS)
            self.assertEqual(api.pricing.calculate_request_billing.call_args.args[2],fv.BASE)

    async def test_budget_rejection_skips_account_once_and_never_penalizes_health(self):
        candidates = self.candidates([(1, "v1"), (1, "v2"), (2, "v1")])
        reserve_calls = []

        def reserve(request, key, aid, request_id, **kwargs):
            reserve_calls.append(aid)
            if aid == 1:
                raise gateway_db.SettlementError(503, "超出日预算")
            return 512

        seen = []

        async def source(account_id, req):
            seen.append(account_id)
            yield {"type": "delta", "text": "ok"}
            yield {"type": "usage", "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
            yield {"type": "finish", "reason": "stop"}

        req = proto.CanonicalRequest("openai", "model", [{"role": "user", "content": "hi"}])
        key = {"id": 1, "user_id": 1, "group_id": 1, "_route": {"steps": []}}
        with (
            patch.object(api, "_candidates", AsyncMock(return_value=candidates)),
            patch.object(api, "_reserve", side_effect=reserve),
            patch.object(api, "_stream_ide_bridge", source),
        ):
            res = await api._execute_nonstream(req, key, "127.0.0.1")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(seen, [2])
        self.assertEqual(reserve_calls, [1, 2])
        self.assertEqual(self.tracker.get(1).error_count, 0)
        self.assertEqual(self.tracker.get(1).consecutive_errors, 0)
        self.assertEqual(self.tracker.get(2).error_count, 0)
        self.assertTrue(any(step.get("reason") == "sharing_limit" for step in key["_route"]["steps"]))

    async def test_all_budget_rejected_fails_fast_and_health_stays_clean(self):
        candidates = self.candidates([(1, "v1"), (1, "v2"), (2, "v1"), (2, "v2")])
        reserve_calls = []

        def reserve(request, key, aid, request_id, **kwargs):
            reserve_calls.append(aid)
            raise gateway_db.SettlementError(503, "超出日预算")

        async def source(account_id, req):
            raise AssertionError("upstream must not be called")
            yield

        req = proto.CanonicalRequest("openai", "model", [{"role": "user", "content": "hi"}])
        key = {"id": 1, "user_id": 1, "group_id": 1, "_route": {"steps": []}}
        with (
            patch.object(api, "_candidates", AsyncMock(return_value=candidates)),
            patch.object(api, "_reserve", side_effect=reserve),
            patch.object(api, "_stream_ide_bridge", source),
        ):
            res = await api._execute_nonstream(req, key, "127.0.0.1")
        self.assertEqual(res.status_code, 503)
        self.assertEqual(reserve_calls, [1, 2])
        self.assertEqual(self.tracker.get(1).error_count, 0)
        self.assertEqual(self.tracker.get(2).error_count, 0)

    async def test_client_4xx_error_does_not_count_as_breaker_failure(self):
        candidates = self.candidates([(1, "v1")])

        async def source(account_id, req):
            raise router.GatewayError("bad params", status_code=400, code="invalid_output_limit")
            yield

        req = proto.CanonicalRequest("openai", "model", [{"role": "user", "content": "hi"}])
        key = {"id": 1, "user_id": 1, "group_id": 1, "_route": {"steps": []}}
        with (
            patch.object(api, "_candidates", AsyncMock(return_value=candidates)),
            patch.object(api, "_reserve", return_value=512),
            patch.object(api, "_stream_ide_bridge", source),
        ):
            res = await api._execute_nonstream(req, key, "127.0.0.1")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.tracker.get(1).error_count, 0)
        self.assertEqual(self.tracker.get(1).consecutive_errors, 0)

    async def test_generic_upstream_400_is_not_counted_but_401_still_is(self):
        candidates = self.candidates([(1, "v1"), (2, "v1")])

        async def source(account_id, req):
            if account_id == 1:
                raise router.GatewayError("bad request", status_code=400, code="upstream_error")
            raise router.GatewayError("auth failed", status_code=401, code="upstream_auth")
            yield

        req = proto.CanonicalRequest("openai", "model", [{"role": "user", "content": "hi"}])
        key = {"id": 1, "user_id": 1, "group_id": 1, "_route": {"steps": []}}
        with (
            patch.object(api.db, "_hold_auth") as hold,
            patch.object(api, "_candidates", AsyncMock(return_value=candidates)),
            patch.object(api, "_reserve", return_value=512),
            patch.object(api, "_stream_ide_bridge", source),
        ):
            res = await api._execute_nonstream(req, key, "127.0.0.1")
        hold.assert_called_once()
        self.assertEqual(hold.call_args.args[1], 2)
        self.assertEqual(res.status_code, 503)
        self.assertEqual(self.tracker.get(1).error_count, 0)
        self.assertEqual(self.tracker.get(2).error_count, 1)

    async def test_all_group_unavailable_fails_fast_without_upstream_attempt(self):
        req = proto.CanonicalRequest("openai", "model", [{"role": "user", "content": "hi"}])
        key = {"id": 1, "user_id": 1, "group_id": 1, "_route": {"steps": []}}
        with patch.object(api, "_candidates", AsyncMock(
                side_effect=router.GatewayError("group cooling", status_code=503, code="group_cooling"))):
            with self.assertRaises(router.GatewayError) as caught:
                await api._execute_nonstream(req, key, "127.0.0.1")
        self.assertEqual(caught.exception.code, "group_cooling")
        self.assertEqual(caught.exception.status_code, 503)

    async def test_failover_max_accounts_cap_limits_distinct_accounts(self):
        candidates = self.candidates([(aid, "v1") for aid in range(1, 6)])
        ids = []

        async def source(account_id, req):
            ids.append(account_id)
            raise router.GatewayError("temporary", status_code=502, code="upstream_retryable")
            yield

        with patch.object(api.db, "load_settings", return_value={"gateway": {
            "max_failover_attempts": 3, "request_timeout_sec": 10,
            "circuit_breaker_threshold": 100, "circuit_breaker_cooldown_sec": 60,
        }}):
            req = proto.CanonicalRequest("openai", "model", [{"role": "user", "content": "hi"}])
            key = {"id": 1, "user_id": 1, "group_id": 1, "_route": {"steps": []}}
            with (
                patch.object(api, "_candidates", AsyncMock(return_value=candidates)),
                patch.object(api, "_reserve", return_value=512),
                patch.object(api, "_stream_ide_bridge", source),
            ):
                res = await api._execute_nonstream(req, key, "127.0.0.1")
        self.assertEqual(res.status_code, 502)
        self.assertEqual(ids, [1, 2, 3])

    async def test_failover_total_attempt_cap_bounds_variant_retries(self):
        candidates = self.candidates([(1, f"a{i}") for i in range(8)] +
                                     [(2, f"b{i}") for i in range(8)])
        ids = []

        async def source(account_id, req):
            ids.append((account_id, req.model))
            raise router.GatewayError("temporary", status_code=502, code="upstream_retryable")
            yield

        with patch.object(api.db, "load_settings", return_value={"gateway": {
            "max_failover_attempts": 2, "request_timeout_sec": 10,
            "circuit_breaker_threshold": 100, "circuit_breaker_cooldown_sec": 60,
        }}):
            req = proto.CanonicalRequest("openai", "model", [{"role": "user", "content": "hi"}])
            key = {"id": 1, "user_id": 1, "group_id": 1, "_route": {"steps": []}}
            with (
                patch.object(api, "_candidates", AsyncMock(return_value=candidates)),
                patch.object(api, "_reserve", return_value=512),
                patch.object(api, "_stream_ide_bridge", source),
            ):
                res = await api._execute_nonstream(req, key, "127.0.0.1")
        self.assertEqual(res.status_code, 502)
        self.assertEqual(len(ids), 10)  # min(30, max(10, 2 * 5)) = 10
        self.assertEqual({aid for aid, _ in ids}, {1, 2})


def run_simulation_report() -> None:
    counts = simulate_quality_fairness(2000)
    total = sum(counts.values())
    _log("fairness_2000_seed=%d counts=%s shares=%s" % (
        SEED,
        counts,
        {aid: round(value / total, 4) for aid, value in counts.items()},
    ))


if __name__ == "__main__":
    run_simulation_report()
