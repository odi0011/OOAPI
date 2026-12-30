"""Tests for global real-time header telemetry in app/activity.py."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import pathlib
import tempfile
import time
import unittest
from unittest.mock import patch

from app import activity, auth, db, gateway_db, platform_db


class GlobalActivityTelemetryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = pathlib.Path(self._tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        activity._active.clear()
        activity.reset_telemetry()
        self.addCleanup(activity._active.clear)
        self.addCleanup(activity.reset_telemetry)
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()

    def test_global_faces_deduplicate_across_accounts_and_cap_at_3_or_2_plus_more(self):
        def k(uid, avatar, name):
            return {"user_id": uid, "username": name, "_history": ({"avatar": avatar}, {})}

        # User 1 calling two accounts simultaneously only counts once
        activity.change(10, k(1, "/a1.svg", "alice"), 1)
        activity.change(20, k(1, "/a1.svg", "alice"), 1)
        s1 = activity.global_summary()
        self.assertEqual(s1["count"], 1)
        self.assertEqual(len(s1["faces"]), 1)

        # Up to 3 unique users -> all 3 faces shown
        activity.change(10, k(2, "/a2.svg", "bob"), 1)
        activity.change(30, k(3, "/a3.svg", "carol"), 1)
        s3 = activity.global_summary()
        self.assertEqual(s3["count"], 3)
        self.assertEqual(len(s3["faces"]), 3)

        # 4th user -> 2 faces + count=4 (UI renders +2)
        activity.change(30, k(4, "/a4.svg", "dave"), 1)
        s4 = activity.global_summary()
        self.assertEqual(s4["count"], 4)
        self.assertEqual(len(s4["faces"]), 2)

        # Releasing one of user 1's requests keeps user 1 active; releasing second removes them
        activity.change(10, k(1, "/a1.svg", "alice"), -1)
        self.assertEqual(activity.global_summary()["count"], 4)
        activity.change(20, k(1, "/a1.svg", "alice"), -1)
        s3b = activity.global_summary()
        self.assertEqual(s3b["count"], 3)
        self.assertEqual(len(s3b["faces"]), 3)

    def test_record_usage_updates_live_tokens_cost_avg_latency_and_rpm_decay(self):
        admin = auth.register_user("tel_admin", "AdminPass123!")
        aid = db.create_account("workbuddy", "tel-wb", {"token": "t"}, {})
        grp = gateway_db.create_group({"name": "tel-pool", "visibility": "public", "members": [{"account_id": aid}]})
        key, _ = gateway_db.create_gateway_key(admin["id"], {"group_id": grp["id"], "name": "tel-k"})

        # Seed empty DB first so today totals start at 0
        activity._seeded_day = db.today_str()
        s0 = activity.global_summary()
        self.assertEqual((s0["tokens"], s0["cost_od"], s0["avg_ms"], s0["rpm"]), (0, 0.0, 0, 0))

        gateway_db.record_usage(
            request_id="tel-1", key_id=key["id"], user_id=admin["id"], group_id=grp["id"], account_id=aid,
            protocol="openai", model="deepseek-flash", prompt_tokens=1500, completion_tokens=500,
            cost_od=0.125, latency_ms=1200, status_code=200,
        )
        gateway_db.record_usage(
            request_id="tel-2", key_id=key["id"], user_id=admin["id"], group_id=grp["id"], account_id=aid,
            protocol="openai", model="deepseek-flash", prompt_tokens=2000, completion_tokens=1000,
            cost_od=0.25, latency_ms=2800, status_code=200,
        )
        s1 = activity.global_summary()
        self.assertEqual(s1["tokens"], 5000)
        self.assertAlmostEqual(s1["cost_od"], 0.375, places=4)
        self.assertEqual(s1["avg_ms"], 2000)
        self.assertEqual(s1["rpm"], 2)

        # After 61 seconds, RPM decays to 0 while today tokens/cost & 5-min avg remain
        future = time.monotonic() + 61.0
        s2 = activity.global_summary(now_mono=future)
        self.assertEqual(s2["rpm"], 0)
        self.assertEqual(s2["tokens"], 5000)
        self.assertEqual(s2["avg_ms"], 2000)
        self.assertEqual(activity.global_summary(time.monotonic() + 301)["avg_ms"], 0)

    def test_midnight_keeps_rolling_windows_but_resets_totals(self):
        with db.db() as conn:
            conn.executemany("""
                INSERT INTO gateway_usage_logs(created_at,prompt_tokens,completion_tokens,
                    cache_read_tokens,cost_od,latency_ms) VALUES(?,?,?,?,?,?)
            """, [
                ("2026-12-29 20:00:00", 70, 30, 60, 1.0, 120000),
                ("2026-12-29 23:58:30", 30, 20, 20, 0.25, 1200),
                ("2026-12-29 23:59:40", 12, 8, 10, 0.05, 2800),
            ])
        before = datetime(2026, 12, 29, 23, 59, 59, tzinfo=db.TZ)
        with patch.object(db, "now_cn", return_value=before) as clock:
            self.assertTrue(asyncio.run(activity._ensure_seeded()))
            s = activity.global_summary()
            self.assertEqual((s["tokens"], s["cost_od"], s["rpm"], s["avg_ms"]), (170, 1.3, 1, 2000))
            self.assertEqual(activity._next_refresh(before), 1)
            clock.return_value = before + timedelta(seconds=1)
            self.assertTrue(asyncio.run(activity._ensure_seeded()))
            s = activity.global_summary()
            self.assertEqual((s["tokens"], s["cost_od"], s["rpm"], s["avg_ms"]), (0, 0, 1, 2000))
            activity.record_completion(usage_id=4, created_at="2026-12-29 23:59:59",
                                       tokens=100, cost_od=10, latency_ms=0)
            activity.record_completion(usage_id=5, tokens=14, cost_od=0.00000005, latency_ms=600)
            s = activity.global_summary()
            self.assertEqual((s["tokens"], s["cost_od"], s["rpm"], s["avg_ms"]), (14, .00000005, 3, 1533))
            clock.return_value += timedelta(seconds=60)
            self.assertEqual(activity.global_summary()["rpm"], 0)
            clock.return_value += timedelta(seconds=240)
            self.assertEqual(activity.global_summary()["avg_ms"], 0)

    def test_seed_does_not_double_count_commits_and_recovers_after_read_error(self):
        async def run():
            loop = asyncio.get_running_loop()
            def seed():
                for uid in (17, 18):
                    loop.call_soon_threadsafe(activity._apply_completion, uid, db.now_str(), 5, 2, 100)
                return db.today_str(), 17, 5, 2, {int(db.now_cn().timestamp()): [1, 100, 1]}
            with patch.object(activity, "_load_seed_snapshot", side_effect=RuntimeError("offline")), \
                    self.assertLogs("app.activity", "ERROR"):
                self.assertFalse(await activity._ensure_seeded())
            self.assertEqual(activity._seeded_day, "")
            activity._retry_at = 0
            with patch.object(activity, "_load_seed_snapshot", side_effect=seed):
                self.assertTrue(await activity._ensure_seeded())
            s = activity.global_summary()
            self.assertEqual((s["tokens"], s["cost_od"], s["rpm"]), (10, .00000004, 2))
        asyncio.run(run())

    def test_rolling_snapshot_refreshes_after_drain_and_out_of_order_commit(self):
        async def run():
            day = db.today_str()
            with patch.object(activity, "_draining", side_effect=[True, True, False, False, False]), \
                    patch.object(activity, "_load_seed_snapshot", side_effect=[
                        (day, 19, 2, 0, {}), (day, 22, 12, 0, {}), (day, 22, 15, 0, {})
                    ]) as query:
                await activity._ensure_seeded()
                await activity._ensure_seeded()
                self.assertEqual(query.call_count, 1)
                await activity._ensure_seeded()
                self.assertEqual(activity.global_summary()["tokens"], 12)
                activity.record_completion(usage_id=21, tokens=3)
                await activity._ensure_seeded()
                self.assertEqual(query.call_count, 2)
                with patch.object(activity.time, "monotonic", return_value=activity._retry_at + 1):
                    await activity._ensure_seeded()
                self.assertEqual(activity.global_summary()["tokens"], 15)
        asyncio.run(run())

    def test_busy_window_is_bounded_and_shared_between_subscribers(self):
        activity._seeded_day = db.today_str()
        for _ in range(10000):
            activity.record_completion(tokens=1, cost_od=.00000001, latency_ms=20)
        self.assertLessEqual(len(activity._recent), 300)

        class Sink:
            def __init__(self):
                self.messages = asyncio.Queue()
            async def send_json(self, data):
                self.messages.put_nowait(data)

        async def run():
            sinks = [Sink() for _ in range(10)]
            tasks = [asyncio.create_task(activity.publish(s, {}, False, asyncio.Event(), asyncio.Event()))
                     for s in sinks]
            try:
                with patch.object(activity, "global_summary", wraps=activity.global_summary) as summary:
                    messages = await asyncio.wait_for(asyncio.gather(*(s.messages.get() for s in sinks)), 2)
                    self.assertEqual(summary.call_count, 1)
                    for m in messages:
                        self.assertEqual(m["summary"]["rpm"], 10000)
                        self.assertEqual(m["summary"]["cost_od"], .0001)
                        self.assertEqual(m["rows"], {})
                    activity.record_completion(tokens=10, latency_ms=100)
                    messages = await asyncio.wait_for(asyncio.gather(*(s.messages.get() for s in sinks)), 2)
                    self.assertEqual(summary.call_count, 2)
                    self.assertEqual(messages[0]["summary"]["tokens"], 10010)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await asyncio.wait_for(activity._publisher, 2)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
