from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main


class TestUserManagementStats(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self._orig_data_dir = db.DATA_DIR
        self._orig_db_path = db.DB_PATH
        db.DATA_DIR = root / "data"
        db.DB_PATH = db.DATA_DIR / "panel.db"
        db.init_db()
        with db.db() as conn:
            gateway_db._ensure_gateway_tables(conn)

        self.admin = auth.register_user("admin_u", "Pass12345!")
        self.alice = auth.register_user("alice_u", "Pass12345!", email="alice@example.com")
        self.bob = auth.register_user("bob_u", "Pass12345!", email="bob@example.com")
        self.admin_token = auth.create_session(self.admin["id"], user_agent="pytest", client_ip="127.0.0.1")
        self.client = TestClient(main.app)

    def tearDown(self) -> None:
        self.client.close()
        db.DATA_DIR = self._orig_data_dir
        db.DB_PATH = self._orig_db_path
        self._tmp.cleanup()

    def _headers(self) -> dict[str, str]:
        return {"Cookie": f"{auth.COOKIE_NAME}={self.admin_token}"}

    def test_session_and_usage_record_last_active_and_aggregate_stats(self) -> None:
        # Bob has never logged in or called the API yet.
        resp0 = self.client.get("/api/users", headers=self._headers())
        self.assertEqual(resp0.status_code, 200)
        payload0 = resp0.json()
        self.assertIn("today", payload0)
        self.assertEqual(payload0["default_viewer_permissions"], ["accounts:read", "keys:manage"])
        by_name0 = {u["username"]: u for u in payload0["users"]}
        self.assertTrue(by_name0["admin_u"]["last_active_at"])
        self.assertEqual(by_name0["bob_u"]["last_active_at"], "")
        self.assertEqual(by_name0["bob_u"]["today_tokens"], 0)
        self.assertEqual(by_name0["bob_u"]["total_tokens"], 0)

        # Alice logs in -> persists last_active_at even if session is later deleted.
        alice_tok = auth.create_session(self.alice["id"], user_agent="Chrome", client_ip="127.0.0.1")
        auth.delete_session(alice_tok)
        alice_db = auth.get_user(self.alice["id"])
        self.assertTrue(alice_db["last_active_at"])

        # Seed historical + today gateway usage logs for Alice and one live record_usage call for Bob.
        today = db.today_str()
        with db.db() as conn:
            conn.execute(
                """
                INSERT INTO gateway_usage_logs(
                    user_id, protocol, model, prompt_tokens, completion_tokens,
                    cache_read_tokens, cache_write_tokens, cost_od, status_code, created_at
                ) VALUES (?, 'openai', 'deepseek-flash', 10000, 2000, 4000, 0, 0.25, 200, ?)
                """,
                (self.alice["id"], "2025-01-10 10:00:00"),
            )
            conn.execute(
                """
                INSERT INTO gateway_usage_logs(
                    user_id, protocol, model, prompt_tokens, completion_tokens,
                    cache_read_tokens, cache_write_tokens, cost_od, status_code, created_at
                ) VALUES (?, 'openai', 'deepseek-flash', 5000, 1500, 1000, 0, 0.125, 200, ?)
                """,
                (self.alice["id"], f"{today} 12:30:00"),
            )

        gateway_db.record_usage(
            key_id=None,
            user_id=self.bob["id"],
            group_id=None,
            account_id=None,
            protocol="openai",
            model="gpt-5",
            prompt_tokens=300,
            completion_tokens=100,
            cost_od=0.0,
            status_code=200,
        )

        # Verify Bob's persisted last_active_at was recorded by record_usage.
        bob_db = auth.get_user(self.bob["id"])
        self.assertTrue(bob_db["last_active_at"])

        # Verify /api/users aggregates today vs total accurately.
        resp = self.client.get("/api/users", headers=self._headers())
        self.assertEqual(resp.status_code, 200)
        by_name = {u["username"]: u for u in resp.json()["users"]}

        alice_u = by_name["alice_u"]
        self.assertEqual(alice_u["today_requests"], 1)
        self.assertEqual(alice_u["today_tokens"], 6500)
        self.assertAlmostEqual(alice_u["today_cost_od"], 0.125, places=6)
        self.assertEqual(alice_u["total_requests"], 2)
        self.assertEqual(alice_u["total_tokens"], 18500)
        self.assertEqual(alice_u["total_prompt_tokens"], 15000)
        self.assertEqual(alice_u["total_completion_tokens"], 3500)
        self.assertEqual(alice_u["total_cache_read_tokens"], 5000)
        self.assertAlmostEqual(alice_u["total_cost_od"], 0.375, places=6)
        self.assertEqual(alice_u["last_api_at"], f"{today} 12:30:00")
        self.assertTrue(alice_u["last_active_at"] >= f"{today} 12:30:00")

        bob_u = by_name["bob_u"]
        self.assertEqual(bob_u["today_requests"], 1)
        self.assertEqual(bob_u["today_tokens"], 400)
        self.assertEqual(bob_u["total_requests"], 1)
        self.assertEqual(bob_u["total_tokens"], 400)
        self.assertTrue(bob_u["last_active_at"])

    def test_backfill_populates_empty_last_active_from_history(self) -> None:
        with db.db() as conn:
            conn.execute("UPDATE users SET last_active_at = '' WHERE id = ?", (self.bob["id"],))
            conn.execute(
                """
                INSERT INTO gateway_usage_logs(
                    user_id, protocol, model, prompt_tokens, completion_tokens, cost_od, status_code, created_at
                ) VALUES (?, 'openai', 'test-m', 10, 5, 0, 200, '2026-12-20 08:15:00')
                """,
                (self.bob["id"],),
            )
            db._backfill_user_last_active(conn)
        bob_after = auth.get_user(self.bob["id"])
        self.assertEqual(bob_after["last_active_at"], "2026-12-20 08:15:00")

    def test_touch_session_last_seen_updates_user_last_active(self) -> None:
        tok = auth.create_session(self.bob["id"], user_agent="TestUA", client_ip="127.0.0.1")
        past_ts = int(time.time()) - 3600
        with db.db() as conn:
            conn.execute("UPDATE sessions SET last_seen_at = ? WHERE user_id = ?", (past_ts, self.bob["id"]))
            conn.execute("UPDATE users SET last_active_at = '2026-01-01 00:00:00' WHERE id = ?", (self.bob["id"],))

        user = auth.get_user_by_token(tok)
        self.assertIsNotNone(user)
        refreshed = auth.get_user(self.bob["id"])
        self.assertGreater(refreshed["last_active_at"], "2026-01-01 00:00:00")

    def test_patch_user_role_and_permissions_atomically(self) -> None:
        res = self.client.patch(
            f"/api/users/{self.alice['id']}",
            headers=self._headers(),
            json={"role": "viewer", "permissions": ["accounts:read", "accounts:create", "keys:manage"]},
        )
        self.assertEqual(res.status_code, 200)
        u = res.json()["user"]
        self.assertEqual(u["role"], "viewer")
        self.assertEqual(u["permissions"], ["accounts:read", "accounts:create", "keys:manage"])

        res2 = self.client.patch(
            f"/api/users/{self.alice['id']}",
            headers=self._headers(),
            json={"role": "superadmin"},
        )
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json()["user"]["role"], "superadmin")
        self.assertEqual(set(res2.json()["user"]["permissions"]), set(auth.ALL_PERMISSIONS))


if __name__ == "__main__":
    unittest.main()
