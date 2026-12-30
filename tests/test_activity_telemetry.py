"""Tests for global real-time header telemetry in app/activity.py."""
from __future__ import annotations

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


if __name__ == "__main__":
    unittest.main()
