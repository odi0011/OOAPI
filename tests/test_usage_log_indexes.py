"""Query-plan and local timing checks for the usage-log / session indexes."""

from __future__ import annotations

import datetime as dt
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import db, gateway_db

N = 50_000


def _plan(conn: sqlite3.Connection, sql: str, args=()) -> list[str]:
    return [str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, args)]


def _timed(conn: sqlite3.Connection, sql: str, args=(), repeats: int = 3) -> tuple[float, int]:
    rows = conn.execute(sql, args).fetchall()
    best = float("inf")
    for _ in range(repeats):
        start = time.perf_counter()
        conn.execute(sql, args).fetchall()
        best = min(best, (time.perf_counter() - start) * 1000.0)
    return best, len(rows)


def _assert_index_plan(test: unittest.TestCase, plan: list[str], expected: str) -> None:
    text = "\n".join(plan)
    test.assertIn(expected, text, text)
    test.assertTrue("USING INDEX" in text or "USING COVERING INDEX" in text, text)
    for line in plan:
        upper = line.upper().strip()
        if upper.startswith("SCAN ") and " USING " not in upper:
            test.fail(f"unexpected full table scan: {plan}")


def _create_baseline_usage_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE gateway_usage_logs (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id         TEXT,
            key_id             INTEGER,
            user_id            INTEGER,
            group_id           INTEGER,
            account_id         INTEGER,
            protocol           TEXT    NOT NULL DEFAULT 'openai',
            model              TEXT    NOT NULL DEFAULT '',
            prompt_tokens      INTEGER NOT NULL DEFAULT 0,
            completion_tokens  INTEGER NOT NULL DEFAULT 0,
            cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
            cache_write_tokens INTEGER NOT NULL DEFAULT 0,
            cost_od            REAL    NOT NULL DEFAULT 0,
            upstream_cost_od   REAL    NOT NULL DEFAULT 0,
            profit_od          REAL    NOT NULL DEFAULT 0,
            pricing_source     TEXT    NOT NULL DEFAULT 'optimal',
            billing_mode       TEXT    NOT NULL DEFAULT 'standard',
            latency_ms         INTEGER NOT NULL DEFAULT 0,
            ttft_ms            INTEGER NOT NULL DEFAULT 0,
            status_code        INTEGER NOT NULL DEFAULT 200,
            error              TEXT    NOT NULL DEFAULT '',
            client_ip          TEXT    NOT NULL DEFAULT '',
            created_at         TEXT    NOT NULL,
            endpoint           TEXT,
            is_stream          INTEGER,
            reasoning_effort   TEXT,
            native_model       TEXT,
            native_app         TEXT,
            price_snapshot     TEXT,
            archive_json       TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX idx_gw_logs_time_account ON gateway_usage_logs(created_at,account_id);
        CREATE INDEX idx_gw_logs_key_time ON gateway_usage_logs(key_id, created_at DESC);
        CREATE INDEX idx_gw_logs_group_time ON gateway_usage_logs(group_id, created_at DESC);
        CREATE INDEX idx_gw_logs_user_time ON gateway_usage_logs(user_id, created_at DESC);
        CREATE UNIQUE INDEX idx_gw_logs_request_id ON gateway_usage_logs(request_id)
            WHERE request_id IS NOT NULL AND request_id != '';
        """
    )
    base = dt.datetime(2026, 1, 1, 0, 0, 0)
    rows = []
    for i in range(N):
        created_at = (base + dt.timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
        status = 429 if i % 37 == 0 else 500 if i % 53 == 0 else 200
        rows.append((
            f"req-{i}", i % 100, (i % 500) + 1, (i % 30) + 1, (i % 25) + 1,
            "openai", f"model-{i % 20}", 100, 50, 0, 0, 0.5,
            100, 40, status, "", "127.0.0.1", created_at,
            "/v1/chat/completions", i % 2, None, f"model-{i % 20}",
            "app", '{"version":2}' if status == 200 else None, "{}",
        ))
    conn.executemany(
        """
        INSERT INTO gateway_usage_logs(
            request_id, key_id, user_id, group_id, account_id, protocol,
            model, prompt_tokens, completion_tokens, cache_read_tokens,
            cache_write_tokens, cost_od, latency_ms, ttft_ms, status_code,
            error, client_ip, created_at, endpoint, is_stream,
            reasoning_effort, native_model, native_app, price_snapshot,
            archive_json
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        rows,
    )
    conn.commit()
    return conn


class UsageLogIndexTests(unittest.TestCase):
    def test_50k_rows_plans_use_indexes_before_and_after(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = _create_baseline_usage_db(Path(tmp) / "usage.db")
            self.addCleanup(conn.close)
            conn.row_factory = sqlite3.Row
            latest = dt.datetime(2026, 1, 1) + dt.timedelta(minutes=N - 1)
            recent_cutoff = (latest - dt.timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")

            queries = {
                "request_id_lookup": (
                    "SELECT id FROM gateway_usage_logs WHERE request_id=?",
                    ("req-25000",),
                    "idx_gw_logs_request_id",
                ),
                "account_created_range": (
                    """
                    SELECT count(*), coalesce(sum(cost_od), 0)
                    FROM gateway_usage_logs
                    WHERE account_id=? AND created_at>=? AND created_at<?
                    """,
                    (7, "2026-01-02 00:00:00", "2026-01-04 00:00:00"),
                    "idx_gw_logs_account_time",
                ),
                "account_recent_count": (
                    """
                    SELECT count(*)
                    FROM gateway_usage_logs l
                    WHERE l.account_id=? AND l.created_at>=?
                    """,
                    (7, "2026-01-04 00:00:00"),
                    "idx_gw_logs_account_time",
                ),
                "model_log_filter": (
                    """
                    SELECT l.id, l.model, l.status_code
                    FROM gateway_usage_logs l
                    WHERE l.model=? AND l.created_at>=? AND l.created_at<=?
                    ORDER BY l.id DESC LIMIT 100
                    """,
                    ("model-3", "2026-01-02 00:00:00", "2026-01-05 00:00:00"),
                    "idx_gw_logs_model_time",
                ),
                "route_checks_restore": (
                    """
                    SELECT account_id, native_model, price_snapshot, latency_ms, ttft_ms
                    FROM gateway_usage_logs
                    WHERE status_code=200 AND account_id IS NOT NULL
                      AND created_at>=? AND price_snapshot IS NOT NULL
                    ORDER BY id DESC LIMIT 1000
                    """,
                    (recent_cutoff,),
                    "idx_gw_logs_status_time",
                ),
            }

            before = {
                name: _plan(conn, sql, args)
                for name, (sql, args, _) in queries.items()
            }
            before_ms = {
                name: _timed(conn, sql, args)[0]
                for name, (sql, args, _) in queries.items()
            }

            gateway_db.init_gateway_tables(conn)
            gateway_db.init_gateway_tables(conn)  # idempotent migration

            indexes = {
                row["name"]: row["sql"]
                for row in conn.execute(
                    "SELECT name, sql FROM sqlite_master "
                    "WHERE type='index' AND tbl_name='gateway_usage_logs'"
                )
            }
            for expected in (
                "idx_gw_logs_request_id",
                "idx_gw_logs_account_time",
                "idx_gw_logs_model_time",
                "idx_gw_logs_status_time",
            ):
                self.assertIn(expected, indexes)
            self.assertNotIn(" WHERE ", (indexes["idx_gw_logs_request_id"] or "").upper())

            print("\nusage-log index benchmark (50,000 rows, best of 3):")
            for name, (sql, args, expected) in queries.items():
                after = _plan(conn, sql, args)
                after_ms, row_count = _timed(conn, sql, args)
                print(
                    f"  {name}: {before_ms[name]:.3f}ms -> {after_ms:.3f}ms "
                    f"(rows={row_count})"
                )
                print(f"    before: {' | '.join(before[name])}")
                print(f"    after : {' | '.join(after)}")
                _assert_index_plan(self, after, expected)

    def test_old_sessions_table_gets_expiry_index_idempotently(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "panel.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at INTEGER NOT NULL
                )
                """
            )
            conn.commit()
            conn.close()

            with patch.multiple(db, DATA_DIR=root, DB_PATH=db_path):
                db.init_db()
                db.init_db()

            conn = sqlite3.connect(db_path)
            self.addCleanup(conn.close)
            index = conn.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type='index' AND name='idx_sessions_expires'"
            ).fetchone()
            self.assertIsNotNone(index)
            plan = _plan(conn, "SELECT 1 FROM sessions WHERE expires_at < ?", (123,))
            _assert_index_plan(self, plan, "idx_sessions_expires")


if __name__ == "__main__":
    unittest.main()
