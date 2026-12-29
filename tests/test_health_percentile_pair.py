"""Exact nearest-rank health percentiles and file-backed WAL regression."""
from __future__ import annotations

import random
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from app import gateway_db


COLUMNS = ("latency_ms", "ttft_ms")
START = "2026-12-28 12:00:00"
END = "2026-12-29 12:00:00"
SCHEMA = """
CREATE TABLE gateway_usage_logs(
    id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, account_id INTEGER,
    latency_ms INTEGER, ttft_ms INTEGER
);
CREATE INDEX idx_gw_logs_time_account ON gateway_usage_logs(created_at, account_id);
CREATE INDEX idx_gw_logs_time_id ON gateway_usage_logs(created_at, id);
"""


def create_fixture(conn):
    conn.executescript(SCHEMA)
    conn.row_factory = sqlite3.Row


def points(conn, column, samples):
    return tuple(gateway_db._percentile_point(conn, column, START, END, samples, p)
                 for p in (50, 95))


def pair(conn, column, samples):
    return gateway_db._percentile_pair(conn, column, START, END, samples)


class HealthPercentilePairTests(unittest.TestCase):
    def test_exact_nearest_rank_and_stale_counts(self):
        rng = random.Random(1029)
        with sqlite3.connect(":memory:") as conn:
            create_fixture(conn)
            for n in range(51):
                latency = [rng.choice((0.25, 1.25, 4, 4, 8, 9, 22.75, 100)) for _ in range(n)]
                ttft = list(reversed(latency))
                conn.execute("DELETE FROM gateway_usage_logs")
                conn.executemany(
                    "INSERT INTO gateway_usage_logs(created_at, latency_ms, ttft_ms) VALUES (?,?,?)",
                    [(START if i % 2 else END, a, b) for i, (a,b) in enumerate(zip(latency, ttft))]
                    + [(START, None, 0), (END, 0, None), (END, -7, -8),
                       ("2026-12-28 11:59:59", 999, 999),
                       ("2026-12-29 12:00:01", 1000, 1000)],
                )
                counts = {0, 1, 2, 3, n, n+1, n+2, n+10, max(0,n-3)}
                for column, values in zip(COLUMNS, (latency, ttft)):
                    ordered = sorted(values)
                    for samples in sorted(counts):
                        expected = []
                        for p in (50,95):
                            idx = max(0, min(samples - 1, (samples*p+99)//100-1))
                            expected.append(int(ordered[idx]) if samples > 0 and idx < len(ordered) else None)
                        with self.subTest(n=n, column=column, samples=samples):
                            self.assertEqual(points(conn,column,samples), tuple(expected))
                            self.assertEqual(pair(conn,column,samples), tuple(expected))

    def test_delete_and_insert_between_count_and_selection(self):
        with sqlite3.connect(":memory:") as conn:
            create_fixture(conn)
            conn.executemany("INSERT INTO gateway_usage_logs(created_at,latency_ms) VALUES (?,?)",
                             [(START, n) for n in range(1,101)])
            samples = conn.execute("SELECT COUNT(*) FROM gateway_usage_logs").fetchone()[0]
            conn.execute("DELETE FROM gateway_usage_logs WHERE latency_ms > 60")
            self.assertEqual(points(conn,"latency_ms",samples),(50,None))
            self.assertEqual(pair(conn,"latency_ms",samples),(50,None))
            conn.execute("DELETE FROM gateway_usage_logs WHERE latency_ms > 40")
            self.assertEqual(pair(conn,"latency_ms",samples),(None,None))
            conn.executemany("INSERT INTO gateway_usage_logs(created_at,latency_ms) VALUES (?,?)",
                             [(END, n) for n in range(41,121)])
            self.assertEqual(pair(conn,"latency_ms",samples),points(conn,"latency_ms",samples))

    def test_column_validation_and_empty_no_query(self):
        with sqlite3.connect(":memory:") as conn:
            create_fixture(conn)
            seen = []
            conn.set_trace_callback(seen.append)
            invalid = "latency_ms; DROP TABLE gateway_usage_logs"
            self.assertEqual(pair(conn,invalid,0),(None,None))
            with self.assertRaisesRegex(ValueError,"unsupported percentile column"):
                pair(conn,invalid,1)
            self.assertEqual(seen,[])
            # Nonempty path uses one SQL statement, not two sorts.
            self.assertEqual(pair(conn,"latency_ms",1),(None,None))
            self.assertEqual(len(seen),1)
            conn.set_trace_callback(None)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM gateway_usage_logs").fetchone()[0],0)

    def test_corrupt_selected_value_raises_same_error(self):
        with sqlite3.connect(":memory:") as conn:
            create_fixture(conn)
            conn.executemany("INSERT INTO gateway_usage_logs(created_at,latency_ms) VALUES (?,?)",
                             [(START,12),(END,"bad-sample")])
            for implementation in (points,pair):
                with self.assertRaises(ValueError):
                    implementation(conn,"latency_ms",2)

    def test_wal_writer_completes_while_pair_read_is_paused(self):
        # Writer must commit while percentile statement is actively reading its WAL snapshot.
        # This deterministically detects a new writer-blocking transaction without a timing-only threshold.
        with tempfile.TemporaryDirectory(prefix="odai-health-wal-") as td:
            path = Path(td)/"synthetic.sqlite"
            with sqlite3.connect(path) as setup:
                self.assertEqual(setup.execute("PRAGMA journal_mode=WAL").fetchone()[0],"wal")
                create_fixture(setup)
                setup.executemany("INSERT INTO gateway_usage_logs(created_at,latency_ms) VALUES (?,?)",
                                  [(START, i) for i in range(1,3001)])
            setup.close()
            entered, release, writer_done = threading.Event(), threading.Event(), threading.Event()
            out, errors = [], []
            def reader():
                try:
                    with sqlite3.connect(path, timeout=2) as conn:
                        def progress():
                            if not entered.is_set():
                                entered.set()
                                if not release.wait(5):
                                    return 1
                            return 0
                        conn.set_progress_handler(progress, 100)
                        out.append(pair(conn,"latency_ms",3000))
                        conn.set_progress_handler(None,0)
                    conn.close()
                except BaseException as exc:
                    errors.append(exc)
            def writer():
                try:
                    with sqlite3.connect(path, timeout=2) as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute("DELETE FROM gateway_usage_logs WHERE latency_ms > 2400")
                        conn.commit()
                        writer_done.set()
                    conn.close()
                except BaseException as exc:
                    errors.append(exc)
            rd, wr = threading.Thread(target=reader), threading.Thread(target=writer)
            rd.start()
            try:
                self.assertTrue(entered.wait(4),"reader never reached active SQL")
                wr.start()
                self.assertTrue(writer_done.wait(3),"writer could not commit while WAL reader paused")
            finally:
                release.set()
                rd.join(6)
                if wr.ident is not None:
                    wr.join(6)
            self.assertFalse(rd.is_alive())
            self.assertFalse(wr.is_alive())
            self.assertEqual(errors,[])
            self.assertEqual(out,[(1500,2850)]) # same pre-delete snapshot for both ranks
            with sqlite3.connect(path) as check:
                self.assertEqual(pair(check,"latency_ms",3000),(1500,None))
                self.assertEqual(check.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0],0)
            check.close()


if __name__ == "__main__":
    unittest.main()
