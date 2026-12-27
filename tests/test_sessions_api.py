"""Multi-device session management API regression tests."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, platform_db


class SessionsApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=directory, DB_PATH=directory / "panel.db"))
        self.enterContext(patch.object(main, "_balance_cache", {}))
        db.init_db()
        main.notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({"auth": {"registration_enabled": True, "require_email_verification": False}})
        self.password = "secret123"
        self.user = auth.register_user("session-user", self.password)
        self.other = auth.register_user("session-other", self.password)

    def login_client(self, username: str) -> TestClient:
        client = TestClient(main.app)
        self.addCleanup(client.close)
        res = client.post("/api/auth/login", json={"username": username, "password": self.password})
        self.assertEqual(res.status_code, 200)
        return client

    def session_list(self, client: TestClient) -> list[dict]:
        res = client.get("/api/auth/sessions")
        self.assertEqual(res.status_code, 200)
        sessions = res.json()["sessions"]
        self.assertEqual(len(sessions), len({item["id"] for item in sessions}))
        for item in sessions:
            self.assertEqual(len(item["id"]), 16)
            self.assertIn("created_at", item)
            self.assertIn("expires_at", item)
            self.assertIsInstance(item["current"], bool)
        return sessions

    def test_list_revoke_other_and_audit(self):
        current = self.login_client("session-user")
        other = self.login_client("session-user")

        sessions = self.session_list(current)
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sum(1 for item in sessions if item["current"]), 1)
        other_current = self.session_list(other)
        self.assertEqual(sum(1 for item in other_current if item["current"]), 1)
        current_id = next(item["id"] for item in sessions if item["current"])
        other_id = next(item["id"] for item in sessions if not item["current"])
        self.assertNotEqual(current_id, other_current[0]["id"] if other_current[0]["current"] else other_current[1]["id"])

        res = current.delete(f"/api/auth/sessions/{other_id}")
        self.assertEqual(res.status_code, 200)

        self.assertEqual(other.get("/api/auth/sessions").status_code, 401)
        kicked = other.get("/api/auth/me")
        self.assertEqual(kicked.status_code, 200)
        self.assertFalse(kicked.json()["authenticated"])
        still = current.get("/api/auth/me")
        self.assertEqual(still.status_code, 200)
        self.assertTrue(still.json()["authenticated"])

        remaining = self.session_list(current)
        self.assertEqual(len(remaining), 1)
        self.assertTrue(remaining[0]["current"])

        logs = platform_db.list_audit_logs(user_id=self.user["id"], category="auth", limit=50)
        actions = [log["action"] for log in logs]
        self.assertIn("session_list", actions)
        self.assertIn("session_revoke", actions)
        token = other.cookies.get(auth.COOKIE_NAME) or ""
        for log in logs:
            if log["action"] in ("session_list", "session_revoke", "session_revoke_others"):
                self.assertNotIn(token, log["summary"])

    def test_revoke_missing_or_foreign_session_returns_404(self):
        mine = self.login_client("session-user")
        foreign = self.login_client("session-other")
        foreign_id = next(item["id"] for item in self.session_list(foreign) if item["current"])

        self.assertEqual(mine.delete("/api/auth/sessions/deadbeefdeadbeef").status_code, 404)
        self.assertEqual(mine.delete(f"/api/auth/sessions/{foreign_id}").status_code, 404)
        self.assertEqual(mine.delete("/api/auth/sessions/abc123").status_code, 404)
        self.assertTrue(foreign.get("/api/auth/me").json()["authenticated"])

    def test_revoke_others_keeps_only_current(self):
        current = self.login_client("session-user")
        other_one = self.login_client("session-user")
        other_two = self.login_client("session-user")

        res = current.post("/api/auth/sessions/revoke-others")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["revoked"], 2)

        sessions = self.session_list(current)
        self.assertEqual(len(sessions), 1)
        self.assertTrue(sessions[0]["current"])
        self.assertEqual(other_one.get("/api/auth/sessions").status_code, 401)
        self.assertEqual(other_two.get("/api/auth/sessions").status_code, 401)
        self.assertFalse(other_one.get("/api/auth/me").json()["authenticated"])
        self.assertFalse(other_two.get("/api/auth/me").json()["authenticated"])
        me = current.get("/api/auth/me")
        self.assertEqual(me.status_code, 200)
        self.assertTrue(me.json()["authenticated"])

        again = current.post("/api/auth/sessions/revoke-others")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["revoked"], 0)

        logs = platform_db.list_audit_logs(user_id=self.user["id"], category="auth", limit=50)
        self.assertIn("session_revoke_others", [log["action"] for log in logs])

    def test_password_change_invalidates_old_sessions(self):
        current = self.login_client("session-user")
        other = self.login_client("session-user")
        old_token = current.cookies.get(auth.COOKIE_NAME)
        old_client = TestClient(main.app, headers={"authorization": f"Bearer {old_token}"})
        self.addCleanup(old_client.close)
        self.assertEqual(old_client.get("/api/auth/me").status_code, 200)

        new_password = "new-secret456"
        res = current.patch("/api/auth/profile", json={
            "current_password": self.password,
            "new_password": new_password,
        })
        self.assertEqual(res.status_code, 200)

        self.assertEqual(other.get("/api/auth/sessions").status_code, 401)
        self.assertEqual(old_client.get("/api/auth/sessions").status_code, 401)
        self.assertFalse(other.get("/api/auth/me").json()["authenticated"])
        self.assertFalse(old_client.get("/api/auth/me").json()["authenticated"])
        me = current.get("/api/auth/me")
        self.assertEqual(me.status_code, 200)
        self.assertTrue(me.json()["authenticated"])
        sessions = self.session_list(current)
        self.assertEqual(len(sessions), 1)
        self.assertTrue(sessions[0]["current"])

    def test_revoke_session_rejects_short_and_ambiguous_prefixes(self):
        self.assertFalse(auth.revoke_session(self.user["id"], "abc123"))
        first = "a" * 8
        with db.db() as conn:
            conn.execute(
                "INSERT INTO sessions(token_hash, user_id, created_at, expires_at) VALUES(?,?,?,?)",
                (first + "1" * 56, self.user["id"], db.now_str(), int(__import__("time").time()) + 600),
            )
            conn.execute(
                "INSERT INTO sessions(token_hash, user_id, created_at, expires_at) VALUES(?,?,?,?)",
                (first + "2" * 56, self.user["id"], db.now_str(), int(__import__("time").time()) + 600),
            )
        self.assertFalse(auth.revoke_session(self.user["id"], first))
        with db.db() as conn:
            rows = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE user_id = ? AND substr(token_hash, 1, 8) = ?",
                (self.user["id"], first),
            ).fetchone()
            self.assertEqual(rows[0], 2)


if __name__ == "__main__":
    unittest.main()
