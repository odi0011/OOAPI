"""Isolated regressions for Qoder cooldown connection reuse.

Only plain synthetic SQLite fixtures are opened; all model catalogue metadata
is fixed in-test and native gateways are not called.
"""
from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app import chat, db, gateway_router as router, pricing


class QoderBackoffConnectionTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db_path = self.path / "fixture.sqlite"
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE accounts(id INTEGER PRIMARY KEY);
                CREATE TABLE model_backoff(
                    account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
                    result TEXT NOT NULL, reason TEXT NOT NULL, until_ts REAL NOT NULL,
                    failures INTEGER NOT NULL);
                CREATE TABLE model_variant_backoff(
                    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                    model TEXT NOT NULL, result TEXT NOT NULL, reason TEXT NOT NULL,
                    until_ts REAL NOT NULL, failures INTEGER NOT NULL,
                    PRIMARY KEY(account_id,model));
            """)
            conn.executemany("INSERT INTO accounts(id) VALUES(?)", ((i,) for i in range(1,31)))
            now = time.time()
            conn.executemany("INSERT INTO model_backoff VALUES(?,?,?,?,?)", [
                (1, "base", "synthetic", now+600, 1),
                (3, "base", "synthetic-non-qoder", now+600, 1),
            ])
            conn.execute("INSERT INTO model_variant_backoff VALUES(?,?,?,?,?,?)",
                         (2, "m", "variant", "synthetic", now+600, 1))
            conn.commit()
        self.enterContext(patch.multiple(db, DATA_DIR=self.path, DB_PATH=self.db_path))
        self.tracker = router.HealthTracker()
        self.enterContext(patch.object(router, "health_tracker", self.tracker))
        self.enterContext(patch.object(chat, "wb_cached_meta", return_value={}))
        self.enterContext(patch.object(pricing, "member_catalog", side_effect=lambda m: {
            "model":{"_variants":[{"_native":n,"kind":"text","multiplier":1}
                                   for n in m["fixture_models"]]}}))
        self.connections = []
        original_connect = db.sqlite_connect
        def connect(*args, **kwargs):
            conn = original_connect(*args, **kwargs)
            self.connections.append(conn)
            return conn
        self.enterContext(patch.object(db, "sqlite_connect", side_effect=connect))

    def member(self, aid, app, models=("m",), priority=1, **extra):
        return dict(account_id=aid, app=app, priority=priority, weight=1, enabled=True,
                    model_routes={"model":"m"}, fixture_models=models, **extra)

    def select(self, members):
        return router.select_candidates(
            1, model="model", strategy="priority",
            prefetched_group={"id":1,"enabled":True,"strategy":"priority","members":members},
            prefetched_members=members, settings={"gateway":{}}, seed=637,
        )

    def assert_connections_closed(self, n):
        self.assertEqual(len(self.connections), n)
        for conn in self.connections:
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")

    def test_base_variant_cooldowns_and_non_qoder_behavior(self):
        members = [self.member(1,"qoder"), self.member(2,"qoder_global",("m","other"),3),
                   self.member(3,"workbuddy",priority=2), self.member(4,"qoder")]
        got = [(m["account_id"],m["upstream_model"]) for m in self.select(members)]
        self.assertEqual(set(got), {(2,"other"),(3,"m"),(4,"m")})
        self.assertEqual(got[0], (2,"other"))
        self.assert_connections_closed(1)

    def test_non_qoder_path_no_connection(self):
        self.assertEqual([m["account_id"] for m in self.select([self.member(3,"workbuddy")])],[3])
        self.assert_connections_closed(0)

    def test_committed_update_between_variants_stays_visible(self):
        original_get = self.tracker.get
        calls = 0
        def get(aid):
            nonlocal calls
            calls += 1
            if calls == 2:
                with closing(sqlite3.connect(self.db_path,timeout=.1)) as conn:
                    conn.execute("INSERT INTO model_backoff VALUES(?,?,?,?,?)",
                                 (20,"base","synthetic-live",time.time()+600,1))
                    conn.commit()
            return original_get(aid)
        with patch.object(self.tracker,"get",side_effect=get):
            got = self.select([self.member(20,"qoder",("m","other"))])
        self.assertEqual([(m["account_id"],m["upstream_model"]) for m in got],[(20,"m")])
        self.assert_connections_closed(1)

    def test_exception_closes_reader(self):
        original = db.model_backoff
        calls = 0
        def backoff(*args,**kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("synthetic failure")
            return original(*args,**kwargs)
        with patch.object(db,"model_backoff",side_effect=backoff):
            with self.assertRaisesRegex(RuntimeError,"synthetic failure"):
                self.select([self.member(20,"qoder",("m","other"))])
        self.assert_connections_closed(1)

if __name__ == "__main__":
    unittest.main()
