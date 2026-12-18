"""Candidate usage-cache lock granularity tests; temporary usage table only."""
import hashlib
import sqlite3
import tempfile
import threading
import time
import unittest
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app import community_api as api, db

DAY = "2026-12-19"


class UsageCacheRegression(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.folder = Path(td.name)
        self.path = self.folder / "panel.db"
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("CREATE TABLE gateway_usage_logs(user_id,created_at,prompt_tokens,completion_tokens,status_code,error)")
            conn.executemany("INSERT INTO gateway_usage_logs VALUES(?,?,?,?,?,?)", [
                (1, DAY, 7, 4, 200, ""), (2, DAY, 8, 5, 200, ""),
                (7, "2026-12-18", 90, 8, 200, "")])
            conn.commit()
        for obj, name, value in [(db, "DB_PATH", self.path), (api, "_own_cache", OrderedDict())]:
            p = patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_hit_bypasses_unrelated_inflight_read_without_extra_db_scan(self):
        before = hashlib.sha256(self.path.read_bytes()).digest()
        self.assertEqual(api.own_tokens(1, DAY), 11)
        self.assertEqual(api.own_tokens(3, DAY), 0)
        entered = threading.Event()
        release = threading.Event()
        real = sqlite3.connect
        calls = []

        class Gated(sqlite3.Connection):
            def execute(self, sql, params=()):
                calls.append(params[0])
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test gate timed out")
                return super().execute(sql, params)

        def connect(*args, **kwargs):
            return real(*args, factory=Gated, **kwargs)

        with patch.object(api.sqlite3, "connect", side_effect=connect), ThreadPoolExecutor(max_workers=4) as pool:
            first = pool.submit(api.own_tokens, 2, DAY)
            try:
                self.assertTrue(entered.wait(2))
                duplicate = pool.submit(api.own_tokens, 2, DAY)
                self.assertEqual(pool.submit(api.own_tokens, 1, DAY).result(2), 11)
                self.assertEqual(pool.submit(api.own_tokens, 3, DAY).result(2), 0)
            finally:
                release.set()
            self.assertEqual(first.result(2), 13)
            self.assertEqual(duplicate.result(2), 13)
        self.assertEqual(calls, [2])
        self.assertEqual(before, hashlib.sha256(self.path.read_bytes()).digest())
        self.assertEqual(list(self.folder.iterdir()), [self.path])

    def test_bounded_lru_retains_hot_key_and_expiry_redoes_query(self):
        now = time.monotonic()
        for u in range(1, 513):
            api._own_cache[(self.path, DAY, u)] = (now, u)
        self.assertEqual(api.own_tokens(1, DAY), 1)
        self.assertEqual(api.own_tokens(513, DAY), 0)
        self.assertEqual(len(api._own_cache), 512)
        self.assertNotIn((self.path, DAY, 2), api._own_cache)
        self.assertIn((self.path, DAY, 1), api._own_cache)
        api._own_cache[(self.path, DAY, 1)] = (now - 21, 1)
        self.assertEqual(api.own_tokens(1, DAY), 11)
        self.assertEqual(api.own_tokens(7, "2026-12-18"), 98)

    def test_failed_cold_read_does_not_poison_cache_or_leave_lock_held(self):
        with patch.object(api.sqlite3, "connect", side_effect=sqlite3.OperationalError("busy")):
            with self.assertRaises(sqlite3.OperationalError):
                api.own_tokens(2, DAY)
        self.assertNotIn((self.path, DAY, 2), api._own_cache)
        self.assertEqual(api.own_tokens(2, DAY), 13)
