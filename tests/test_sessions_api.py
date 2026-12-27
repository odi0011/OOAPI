"""Multi-device session management API regression tests."""

import sqlite3
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.requests import Request

from app import auth, db, gateway_db, main, platform_db


CHROME_WINDOWS_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
SAFARI_IPHONE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
FIREFOX_LINUX_UA = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"
)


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

    def login_client(self, username: str, headers: dict[str, str] | None = None) -> TestClient:
        client = TestClient(main.app)
        self.addCleanup(client.close)
        res = client.post(
            "/api/auth/login",
            json={"username": username, "password": self.password},
            headers=headers or {},
        )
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

    def test_user_agent_summary_labels(self):
        cases = (
            (CHROME_WINDOWS_UA, "Chrome/Windows"),
            (SAFARI_IPHONE_UA, "Safari/iPhone"),
            (FIREFOX_LINUX_UA, "Firefox/Linux"),
            ("", "未知设备"),
            ("curl/8.5.0", "未知设备"),
        )
        for user_agent, expected in cases:
            with self.subTest(user_agent=user_agent):
                self.assertEqual(auth.summarize_user_agent(user_agent), expected)

    def test_mask_ip_v4_v6_and_invalid(self):
        self.assertEqual(auth.mask_ip("203.0.113.42"), "203.0.*.*")
        self.assertEqual(auth.mask_ip("2001:db8:85a3::8a2e:370:7334"), "2001:db8:*:*:*:*:*:*")
        self.assertEqual(auth.mask_ip("::1"), "0:0:*:*:*:*:*:*")
        for value in ("", None, "not-an-ip", "999.1.1.1", "x" * 200):
            with self.subTest(value=value):
                self.assertEqual(auth.mask_ip(value), "未知")

    def test_request_client_ip_uses_peer_and_ignores_forwarded_for(self):
        def request_with(forwarded: str, peer: str = "127.0.0.1") -> Request:
            headers = [(b"x-forwarded-for", forwarded.encode("ascii"))] if forwarded else []
            return Request({
                "type": "http",
                "method": "GET",
                "path": "/api/auth/me",
                "http_version": "1.1",
                "scheme": "http",
                "client": (peer, 50000),
                "headers": headers,
            })

        # A spoofed X-Forwarded-For must never override the ASGI peer address.
        self.assertEqual(
            auth.request_client_ip(request_with("198.51.100.7, 10.0.0.2")),
            "127.0.0.1",
        )
        self.assertEqual(auth.request_client_ip(request_with("x" * 200)), "127.0.0.1")
        self.assertEqual(auth.request_client_ip(request_with("not-an-ip")), "127.0.0.1")
        self.assertEqual(
            auth.request_client_ip(request_with("198.51.100.7", peer="203.0.113.9")),
            "203.0.113.9",
        )
        self.assertEqual(
            auth.request_client_ip(request_with("", peer="2001:0db8::1")),
            "2001:db8::1",
        )
        self.assertEqual(auth.request_client_ip(request_with("", peer="testclient")), "")
        self.assertEqual(auth.request_client_ip(request_with("", peer="x" * 200)), "")

    def test_login_list_has_device_fields_and_never_exposes_raw_ua_or_ip(self):
        raw_ip = "203.0.113.42"
        client = TestClient(main.app, client=(raw_ip, 50000))
        self.addCleanup(client.close)
        login = client.post(
            "/api/auth/login",
            json={"username": "session-user", "password": self.password},
            headers={
                "user-agent": CHROME_WINDOWS_UA,
                "x-forwarded-for": "198.51.100.7, 10.0.0.2",
            },
        )
        self.assertEqual(login.status_code, 200)
        res = client.get("/api/auth/sessions")
        self.assertEqual(res.status_code, 200)
        session = res.json()["sessions"][0]
        self.assertEqual(session["device_label"], "Chrome/Windows")
        self.assertEqual(session["ip_masked"], "203.0.*.*")
        self.assertIsInstance(session["last_seen_at"], int)
        self.assertGreater(session["last_seen_at"], int(time.time()) - 60)
        self.assertNotIn(CHROME_WINDOWS_UA, res.text)
        self.assertNotIn(raw_ip, res.text)

        with db.db() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE user_id = ?", (self.user["id"],)
            ).fetchone()
            stored = str(dict(row))
            self.assertEqual(row["device_label"], "Chrome/Windows")
            self.assertEqual(row["ip_masked"], "203.0.*.*")
            self.assertNotIn(CHROME_WINDOWS_UA, stored)
            self.assertNotIn(raw_ip, stored)

        bad_header = "evil-" + ("x" * 500)
        bad_client = self.login_client(
            "session-user",
            headers={"user-agent": "curl/8.5.0", "x-forwarded-for": bad_header},
        )
        bad_res = bad_client.get("/api/auth/sessions")
        self.assertEqual(bad_res.status_code, 200)
        self.assertNotIn(bad_header, bad_res.text)
        unknown = next(
            item for item in bad_res.json()["sessions"] if item["device_label"] == "未知设备"
        )
        self.assertEqual(unknown["ip_masked"], "未知")

    def test_last_seen_is_throttled_and_refreshes_after_five_minutes(self):
        token = auth.create_session(self.user["id"], FIREFOX_LINUX_UA, "198.51.100.9")
        token_hash = auth._token_hash(token)
        now = int(time.time())
        with db.db() as conn:
            conn.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?",
                (now - 60, token_hash),
            )
        self.assertEqual(auth.get_user_by_token(token)["id"], self.user["id"])
        with db.db() as conn:
            recent = conn.execute(
                "SELECT last_seen_at FROM sessions WHERE token_hash = ?", (token_hash,)
            ).fetchone()["last_seen_at"]
        self.assertEqual(recent, now - 60)

        stale = now - auth.SESSION_LAST_SEEN_INTERVAL_SEC - 1
        with db.db() as conn:
            conn.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?",
                (stale, token_hash),
            )
        self.assertEqual(auth.get_user_by_token(token)["id"], self.user["id"])
        with db.db() as conn:
            refreshed = conn.execute(
                "SELECT last_seen_at FROM sessions WHERE token_hash = ?", (token_hash,)
            ).fetchone()["last_seen_at"]
        self.assertGreaterEqual(refreshed, now)
        self.assertNotEqual(refreshed, stale)

        with db.db() as conn:
            conn.execute(
                "UPDATE sessions SET last_seen_at = NULL WHERE token_hash = ?", (token_hash,)
            )
        self.assertEqual(auth.get_user_by_token(token)["id"], self.user["id"])
        with db.db() as conn:
            filled = conn.execute(
                "SELECT last_seen_at FROM sessions WHERE token_hash = ?", (token_hash,)
            ).fetchone()["last_seen_at"]
        self.assertIsNotNone(filled)
        self.assertGreaterEqual(filled, now)

    def test_last_seen_write_failure_is_swallowed(self):
        token = auth.create_session(self.user["id"], FIREFOX_LINUX_UA, "198.51.100.9")
        token_hash = auth._token_hash(token)
        with db.db() as conn:
            conn.execute("UPDATE sessions SET last_seen_at = 1 WHERE token_hash = ?", (token_hash,))
        real_db = db.db
        calls = 0

        @contextmanager
        def flaky_db():
            nonlocal calls
            calls += 1
            if calls > 1:
                raise sqlite3.OperationalError("database is locked")
            with real_db() as conn:
                yield conn

        with patch.object(db, "db", flaky_db):
            user = auth.get_user_by_token(token)
        self.assertEqual(user["id"], self.user["id"])


class SessionMigrationTest(unittest.TestCase):
    def test_old_sessions_table_migrates_idempotently(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        db_path = directory / "panel.db"
        legacy_token = "legacy-session-token"
        now_ts = int(time.time())
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO sessions(token_hash, user_id, created_at, expires_at) VALUES(?,?,?,?)",
            (auth._token_hash(legacy_token), 1, db.now_str(), now_ts + 3600),
        )
        conn.commit()
        conn.close()

        with patch.multiple(db, DATA_DIR=directory, DB_PATH=db_path):
            db.init_db()
            db.init_db()
            user = auth.register_user("legacy-user", "secret123")
            self.assertEqual(user["id"], 1)
            with db.db() as conn:
                cols = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)")}
            self.assertTrue({"last_seen_at", "device_label", "ip_masked"} <= cols)

            legacy = auth.list_sessions(user["id"], None)
            self.assertEqual(len(legacy), 1)
            self.assertIsNone(legacy[0]["last_seen_at"])
            self.assertEqual(legacy[0]["device_label"], "未知设备")
            self.assertEqual(legacy[0]["ip_masked"], "未知")

            self.assertEqual(auth.get_user_by_token(legacy_token)["id"], user["id"])
            refreshed = auth.list_sessions(user["id"], None)[0]
            self.assertIsInstance(refreshed["last_seen_at"], int)

            auth.create_session(
                user["id"],
                SAFARI_IPHONE_UA,
                "2001:db8::1",
            )
            sessions = auth.list_sessions(user["id"], None)
            newest = next(item for item in sessions if item["device_label"] == "Safari/iPhone")
            self.assertEqual(newest["ip_masked"], "2001:db8:*:*:*:*:*:*")


if __name__ == "__main__":
    unittest.main()
