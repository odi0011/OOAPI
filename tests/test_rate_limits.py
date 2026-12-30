import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from starlette.requests import Request

from app import auth, db, gateway_router


def _req(peer: str = "127.0.0.1") -> Request:
    return Request({
        "type": "http",
        "method": "POST",
        "path": "/api/auth/login",
        "http_version": "1.1",
        "scheme": "http",
        "client": (peer, 50000),
        "headers": [],
    })


class RequestLimitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig_data_dir = db.DATA_DIR
        self._orig_db = db.DB_PATH
        self.addCleanup(setattr, db, "DATA_DIR", self._orig_data_dir)
        self.addCleanup(setattr, db, "DB_PATH", self._orig_db)
        db.DATA_DIR = Path(self.tmp.name)
        db.DB_PATH = Path(self.tmp.name) / "panel.db"
        db.init_db()

    def _expire_all(self):
        with db.db() as conn:
            conn.execute("UPDATE request_limits SET until_ts = ?", (int(time.time()) - 1,))

    def test_new_actions_trigger_429_with_retry_after_and_recover(self):
        cases = (
            ("profile-password", "42"),
            ("verify-code", "victim@example.com"),
        )
        for action, subject in cases:
            with self.subTest(action=action):
                with db.db() as conn:
                    conn.execute("DELETE FROM request_limits")
                request = _req()
                for _ in range(5):
                    auth.limit_attempts(request, action, subject)
                with self.assertRaises(HTTPException) as ctx:
                    auth.limit_attempts(request, action, subject)
                self.assertEqual(ctx.exception.status_code, 429)
                retry_after = ctx.exception.headers.get("Retry-After")
                self.assertIsNotNone(retry_after)
                self.assertGreater(int(retry_after), 0)

                self._expire_all()
                auth.limit_attempts(request, action, subject)
                for _ in range(4):
                    auth.limit_attempts(request, action, subject)
                with self.assertRaises(HTTPException) as ctx:
                    auth.limit_attempts(request, action, subject)
                self.assertEqual(ctx.exception.status_code, 429)

    def test_subject_bucket_shared_across_ips(self):
        for i in range(8):
            auth.limit_attempts(_req(f"203.0.113.{i + 1}"), "login", "Alice")
        with self.assertRaises(HTTPException) as ctx:
            auth.limit_attempts(_req("198.51.100.99"), "login", "  alice ")
        self.assertEqual(ctx.exception.status_code, 429)

    def test_subject_buckets_are_independent(self):
        for i in range(8):
            auth.limit_attempts(_req(f"203.0.113.{i + 1}"), "login", "alice")
        for i in range(8):
            auth.limit_attempts(_req(f"203.0.113.{i + 20}"), "login", "bob")
        with self.assertRaises(HTTPException) as ctx:
            auth.limit_attempts(_req("203.0.113.200"), "login", "alice")
        self.assertEqual(ctx.exception.status_code, 429)
        with self.assertRaises(HTTPException) as ctx:
            auth.limit_attempts(_req("203.0.113.201"), "login", "bob")
        self.assertEqual(ctx.exception.status_code, 429)
        auth.limit_attempts(_req("203.0.113.202"), "login", "charlie")


class GatewayKeyRpmTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig_data_dir = db.DATA_DIR
        self._orig_db = db.DB_PATH
        self.addCleanup(setattr, db, "DATA_DIR", self._orig_data_dir)
        self.addCleanup(setattr, db, "DB_PATH", self._orig_db)
        db.DATA_DIR = Path(self.tmp.name)
        db.DB_PATH = Path(self.tmp.name) / "panel.db"
        db.init_db()

    def _key_info(self, *, rpm_limit=None):
        return {
            "id": 1,
            "group_id": 1,
            "rpm_limit": rpm_limit,
            "group_rpm_limit": None,
            "allowed_models": ["*"],
            "group_allowed_models": ["*"],
        }

    def test_default_key_rpm(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ODAI_GATEWAY_KEY_RPM", None)
            self.assertEqual(gateway_router._default_key_rpm(), 600)
        with mock.patch.dict(os.environ, {"ODAI_GATEWAY_KEY_RPM": "120"}):
            self.assertEqual(gateway_router._default_key_rpm(), 120)

    def test_default_key_rpm_disabled(self):
        for value in ("0", "-1"):
            with self.subTest(value=value):
                with mock.patch.dict(os.environ, {"ODAI_GATEWAY_KEY_RPM": value}):
                    self.assertIsNone(gateway_router._default_key_rpm())

    def test_default_key_rpm_invalid_falls_back_to_600(self):
        for value in ("abc", "1.5", ""):
            with self.subTest(value=value):
                with mock.patch.dict(os.environ, {"ODAI_GATEWAY_KEY_RPM": value}):
                    self.assertEqual(gateway_router._default_key_rpm(), 600)

    def test_finalize_uses_default_ceiling_when_key_rpm_limit_is_none(self):
        key_info = self._key_info(rpm_limit=None)
        with mock.patch.dict(os.environ, {"ODAI_GATEWAY_KEY_RPM": "2"}):
            gateway_router._finalize_gateway_request(key_info)
            gateway_router._finalize_gateway_request(key_info)
            with self.assertRaises(gateway_router.GatewayError) as ctx:
                gateway_router._finalize_gateway_request(key_info)
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(ctx.exception.code, "key_rpm_limited")

    def test_explicit_key_rpm_limit_overrides_default(self):
        key_info = self._key_info(rpm_limit=3)
        with mock.patch.dict(os.environ, {"ODAI_GATEWAY_KEY_RPM": "1"}):
            for _ in range(3):
                gateway_router._finalize_gateway_request(key_info)
            with self.assertRaises(gateway_router.GatewayError) as ctx:
                gateway_router._finalize_gateway_request(key_info)
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(ctx.exception.code, "key_rpm_limited")


if __name__ == "__main__":
    unittest.main()
