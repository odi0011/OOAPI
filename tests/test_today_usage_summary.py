"""Contract for ordered today-only usage aggregation and its SQLite cursor."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from app import db, gateway_db


class TodayUsageSummaryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "panel.db"
        self.enterContext(patch.multiple(db, DATA_DIR=self.root, DB_PATH=self.path))
        self.enterContext(patch.object(db, "today_str", return_value="2026-01-01"))
        # Use the steady-state schema path. The small synthetic table permits
        # nulls so the established defensive conversions can be tested too.
        self.enterContext(patch.object(gateway_db, "_ensure_gateway_tables"))
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            conn.executescript(
                "CREATE TABLE gateway_usage_logs(id INTEGER PRIMARY KEY, user_id INTEGER,"
                "created_at TEXT, cost_od REAL, prompt_tokens INTEGER, completion_tokens INTEGER,"
                "cache_read_tokens INTEGER, cache_write_tokens INTEGER, latency_ms INTEGER,"
                "status_code INTEGER);"
                "CREATE INDEX idx_gw_logs_time_id ON gateway_usage_logs(created_at,id);"
                "CREATE INDEX idx_gw_logs_user_time_id ON gateway_usage_logs(user_id,created_at,id);"
            )

    def seed(self, rows):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("DELETE FROM gateway_usage_logs")
            conn.executemany("INSERT INTO gateway_usage_logs VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
            conn.commit()

    @staticmethod
    def point(t, i, o, r, w, n=1):
        return {"t": t, "i": i, "o": o, "r": r, "w": w, "n": n}

    def test_order_date_user_filters_negative_null_and_float_semantics(self):
        # Distinct values pin each column's identity, and equal timestamps
        # plus cancellation of large costs pin the existing id tie-break.
        first, last = "2026-01-01 00:00:00", "2026-01-01 23:59:59"
        self.seed([
            (15, 2, last, -.2, 8, 0, 3, 1, 13, 300),
            (9, 1, first, -1e16, None, None, None, None, None, None),
            (12, 1, last, .3, 2, -3, 200, 5, -2, 299),
            (4, 1, first, 1.0, -4, 9, 8, -5, 0, 429),
            (2, 1, first, 1e16, 101, 17, 23, 7, 137, 201),
            (99, 1, "2025-12-31 23:59:59", 999, 999, 999, 999, 999, 999, 200),
            (100, 1, "2026-01-02 00:00:00", 999, 999, 999, 999, 999, 999, 200),
            (101, 1, None, 999, 999, 999, 999, 999, 999, 200),
        ])
        points = [
            self.point(first, 71, 17, 23, 7),
            self.point(first, 0, 9, 8, 0),
            self.point(first, 0, 0, 0, 0),
            self.point(last, 0, 0, 200, 5),
            self.point(last, 4, 0, 3, 1),
        ]
        for mode, uid in (("global", None), ("user", 1)):
            with self.subTest(mode=mode):
                global_view = uid is None
                expected_cost = (((1e16 + 1.0) - 1e16) + .3) - (.2 if global_view else 0.0)
                actual = gateway_db.today_usage_summary(uid)
                self.assertEqual(actual, {
                    "today": "2026-01-01",
                    "summary": {
                        "cost": expected_cost,
                        "tokens": 137 if global_view else 129,
                        "requests": 5 if global_view else 4,
                        "success": 2,
                        "failed": 3 if global_view else 2,
                        "avg_latency": 75.0 if global_view else 137.0,
                        "prompt": 111 if global_view else 103,
                        "cache_read": 234 if global_view else 231,
                        "cache_write": 13 if global_view else 12,
                        "cache_hit_rate": 100.0,
                    },
                    "points": points if global_view else points[:-1],
                })

    def test_threshold_exactly_3000_and_global_versus_user(self):
        first = "2026-01-01 04:00:17"
        second = "2026-01-01 04:00:43"
        other = "2026-01-01 04:01:00"
        for n in (2999, 3000, 3001):
            self.seed(
                [(i + 1, 7, first if i < 1500 else second, .25, 20, 3, 5, 2, 19, 200)
                 for i in reversed(range(n))]
                + [(n + 1, 8, other, .25, 20, 3, 5, 2, 19, 200)]
            )
            for uid in (None, 7):
                with self.subTest(rows=n, uid=uid):
                    count = n + (uid is None)
                    result = gateway_db.today_usage_summary(uid)
                    self.assertEqual(result["summary"], {
                        "cost": .25 * count, "tokens": 23 * count, "requests": count,
                        "success": count, "failed": 0, "avg_latency": 19.0,
                        "prompt": 20 * count, "cache_read": 5 * count, "cache_write": 2 * count,
                        "cache_hit_rate": 25.0,
                    })
                    if count > 3000:
                        expected = [self.point("2026-01-01 04:00:00", 13*n, 3*n, 5*n, 2*n, n)]
                    else:
                        expected = [self.point(first, 13, 3, 5, 2)] * 1500
                        expected += [self.point(second, 13, 3, 5, 2)] * (n - 1500)
                    if uid is None:
                        expected.append(self.point(other, 13, 3, 5, 2))
                    self.assertEqual(result["points"], expected)
        self.assertEqual(gateway_db.today_usage_summary(999)["summary"]["requests"], 0)
        self.assertEqual(gateway_db.today_usage_summary(999)["points"], [])

    def test_tuple_factory_is_local_and_other_cursors_keep_named_rows(self):
        self.seed([(1, 1, "2026-01-01 04:00:00", .125, 31, 2, 3, 5, 13, 200)])
        original_db = db.db
        for threshold in ("0", "200"):
            with self.subTest(slow_query_threshold=threshold):
                @contextmanager
                def observed_db():
                    queries = []
                    with original_db() as conn:
                        class ConnectionProxy:
                            def execute(self, sql, params):
                                cursor = conn.execute(sql, params)
                                queries.append((sql, params, cursor))
                                return cursor
                        yield ConnectionProxy()
                        self.assertEqual(len(queries), 1)
                        self.assertEqual(queries[0][1], ["2026-01-01 00:00:00", "2026-01-01 23:59:59", 1])
                        self.assertIs(conn.row_factory, sqlite3.Row)
                        following = conn.execute("SELECT 42 AS named").fetchone()
                        self.assertIsInstance(following, sqlite3.Row)
                        self.assertEqual(following["named"], 42)
                        self.assertIsNone(queries[0][2].row_factory)
                with patch.dict(os.environ, {"ODAI_SLOW_QUERY_MS": threshold}), patch.object(db, "db", observed_db):
                    result = gateway_db.today_usage_summary(1)
                self.assertEqual(result["points"], [self.point("2026-01-01 04:00:00", 23, 2, 3, 5)])

    def test_writer_and_checkpoint_can_run_during_snapshot_aggregation(self):
        t = "2026-01-01 12:00:00"
        self.seed((i + 1, 1, t, .25, 20, 3, 5, 2, 19, 200) for i in range(3001))
        expected = gateway_db.today_usage_summary(None)
        checkpoint = []

        def float_and_write_once(value):
            if not checkpoint:
                with closing(sqlite3.connect(self.path, timeout=.05)) as writer:
                    writer.execute("INSERT INTO gateway_usage_logs VALUES(?,?,?,?,?,?,?,?,?,?)",
                                   (999999, 1, t, .25, 20, 3, 5, 2, 19, 200))
                    writer.commit()
                    checkpoint.append(writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
            return float(value)

        # First numeric conversion is after fetchall and connection exit.
        # A streaming rewrite that holds the read mark blocks this checkpoint.
        with patch.object(gateway_db, "float", float_and_write_once, create=True):
            result = gateway_db.today_usage_summary(None)
        self.assertEqual(result, expected)
        self.assertEqual(checkpoint[0][0], 0)
        self.assertEqual(gateway_db.today_usage_summary(None)["summary"]["requests"], 3002)
