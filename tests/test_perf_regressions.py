"""Regression guards for hot-path query batching, indexes and API fields.

These tests intentionally avoid wall-clock timing assertions.  They assert
bounded SQL statement counts (independent of account count), preserved fields
and the indexes/query plans backing the hot list endpoints.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, notices, platform_db, sharing
from app.hosting import degraded
from app.hosting.quality import neutral_quality


TZ = ZoneInfo("Asia/Shanghai")
TODAY = datetime.now(TZ).strftime("%Y-%m-%d")


@contextmanager
def count_queries():
    """Count SQL statements executed through ``db.db()`` connections."""
    statements: list[str] = []
    original = sqlite3.connect

    def connect(database, *args, **kwargs):
        kwargs.pop("factory", None)
        conn = original(database, *args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    with patch.object(db, "sqlite_connect", connect):
        yield statements


def _plan(conn: sqlite3.Connection, sql: str, args=()) -> str:
    return "\n".join(str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, args))


class PerformanceRegressionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.enterContext(patch.multiple(db, DATA_DIR=self.root, DB_PATH=self.root / "panel.db"))
        db.init_db()
        notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        with db.db() as conn:
            conn.execute(
                "INSERT INTO users(id,username,role,permissions,password_hash,created_at,updated_at) "
                "VALUES(1,'perf-admin','superadmin',?, '', '', '')",
                (json.dumps(list(auth.ALL_PERMISSIONS)),),
            )
            conn.execute(
                "INSERT INTO users(id,username,role,permissions,password_hash,created_at,updated_at) "
                "VALUES(2,'perf-viewer','viewer',?, '', '', '')",
                (json.dumps(["accounts:read"]),),
            )

    def _insert_account(
        self,
        aid: int,
        *,
        app: str = "workbuddy",
        name: str | None = None,
        profile: dict | None = None,
        pending_by: int | None = None,
    ) -> int:
        now = db.now_str()
        with db.db() as conn:
            conn.execute(
                """INSERT INTO accounts(
                       id, app, name, credential, profile, enabled_checkin, enabled_test,
                       created_at, updated_at, rules, pending_by
                   ) VALUES(?,?,?,?,?,1,1,?,?,?,?)""",
                (
                    aid,
                    app,
                    name or f"acct-{aid}",
                    json.dumps({"token": f"token-{aid}"}),
                    json.dumps(profile or {"uid": f"uid-{aid}"}),
                    now,
                    now,
                    "{}",
                    pending_by,
                ),
            )
            conn.execute(
                "INSERT INTO hosting(aid,owner,shared,requested,stopped,paused,percent,total) "
                "VALUES(?,?,1,NULL,0,0,100,1000)",
                (aid, 2),
            )
            conn.execute(
                """INSERT INTO hosting_accounts(
                       aid, owner, state, daily_budget_kind, daily_budget_value,
                       concurrency_limit, allow_self_use, image_daily_limit,
                       created_at, updated_at
                   ) VALUES(?,2,'active','od',100,3,0,0,?,?)""",
                (aid, now, now),
            )
        return aid

    def test_list_accounts_batches_relations_without_changing_fields(self):
        now = db.now_str()
        future = datetime.now().timestamp() + 3600
        for aid in range(10, 22):
            self._insert_account(aid)
            with db.db() as conn:
                conn.executemany(
                    "INSERT INTO runs(account_id,kind,trigger,status,result,message,details,duration_ms,created_at,archive_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    [
                        (aid, "test", "manual", "success", "ok", "", "{}", 1, now, "{}"),
                        (aid, "test", "manual", "failed", "err", "", "{}", 2, now, "{}"),
                        (aid, "checkin", "manual", "already", "", "", "{}", 1, now, "{}"),
                    ],
                )
                conn.execute(
                    "INSERT INTO chats(account_id,model,prompt,response,status,error,duration_ms,tokens,created_at,archive_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (aid, "m", "p", "r", "success", "", 5, 10, now, "{}"),
                )
                conn.execute(
                    "INSERT INTO model_variant_backoff(account_id,model,result,reason,until_ts,failures) "
                    "VALUES(?,?,?,?,?,1)",
                    (aid, "m", "RATE_LIMITED", "r", future),
                )
            if aid == 10:
                with db.db() as conn:
                    conn.execute(
                        "INSERT INTO cooldowns(account_id,until_ts,reason,updated_at) VALUES(?,?,?,?)",
                        (aid, future, "cool", now),
                    )
        with db.db() as conn:
            conn.execute(
                "UPDATE accounts SET app='qoder', profile=? WHERE id=?",
                (json.dumps({"uid": "uid-10", "selected_model": "selected-m"}), 10),
            )
            conn.execute(
                "INSERT INTO model_backoff(account_id,result,reason,until_ts,failures) VALUES(?,?,?,?,1)",
                (10, "RATE_LIMITED", "backoff", future),
            )
        single = {aid: db.get_account(aid) for aid in range(10, 22)}
        with count_queries() as statements:
            rows = db.list_accounts()
        self.assertEqual(len(rows), 12)
        self.assertLessEqual(len(statements), 12)
        for row in rows:
            self.assertEqual(row, single[row["id"]])
            self.assertEqual(set(row), set(single[row["id"]]))
        self.assertEqual(rows[0]["latest_test"]["status"], "failed")
        self.assertEqual(rows[0]["latest_chat"]["status"], "success")
        self.assertIn("m", rows[0]["model_cooldowns"])
        self.assertIsNotNone(rows[0]["model_backoff"])

    def test_review_flags_batches_per_account_queries(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        from app.hosting import ensure_schema

        ensure_schema(conn)
        conn.executescript(
            """
            CREATE TABLE gateway_usage_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER,
                status_code INTEGER,
                error TEXT NOT NULL DEFAULT '',
                ttft_ms INTEGER,
                created_at TEXT NOT NULL
            );
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER,
                kind TEXT,
                status TEXT,
                created_at TEXT DEFAULT ''
            );
            """
        )
        now_dt = datetime(2026, 1, 1, 10, 0, 0, tzinfo=TZ)
        recent = (now_dt - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        for aid in range(1, 31):
            conn.execute(
                """INSERT INTO hosting_accounts(
                       aid, owner, state, daily_budget_kind, daily_budget_value,
                       concurrency_limit, allow_self_use, image_daily_limit,
                       created_at, updated_at
                   ) VALUES(?,10,'active','od',100,3,0,0,'','')""",
                (aid,),
            )
            conn.execute(
                "INSERT INTO hosting_quota_snapshots(aid,captured_at,kind,amount,unit,raw_json) "
                "VALUES(?,?,?,?,?,?)",
                (aid, recent, "amount", 100.0, "余额", "{}"),
            )
            conn.execute(
                "INSERT INTO runs(account_id,kind,status,created_at) VALUES(?,?,?,?)",
                (aid, "chat", "success", recent),
            )
            status = 401 if aid == 1 else 200
            for _ in range(12 if aid == 1 else 2):
                conn.execute(
                    "INSERT INTO gateway_usage_logs(account_id,status_code,ttft_ms,created_at) "
                    "VALUES(?,?,100,?)",
                    (aid, status, recent),
                )
        quality_map = {aid: neutral_quality() for aid in range(1, 31)}
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        try:
            flags = degraded.review_flags(
                conn, list(range(1, 31)), now=now_dt, quality_map=quality_map
            )
        finally:
            conn.set_trace_callback(None)
        self.assertLessEqual(len(statements), 15)
        self.assertIn(1, flags)
        self.assertTrue(flags[1]["flagged"])
        self.assertTrue(any("凭据" in reason or "401" in reason for reason in flags[1]["reasons"]))
        self.assertEqual(set(flags), {1})

    def test_candidates_batches_admission_queries(self):
        admin = {"id": 1, "username": "perf-admin", "role": "superadmin"}
        sharing.save(dict(apps=["workbuddy"], fee=5, limit=0), admin)
        aids = [self._insert_account(aid) for aid in range(30, 42)]
        with db.db() as conn:
            conn.execute(
                "UPDATE hosting_accounts SET owner=1, allow_self_use=1 WHERE aid IN (%s)"
                % ",".join("?" for _ in aids),
                aids,
            )
        with count_queries() as statements:
            result = sharing.candidates([{"account_id": aid} for aid in aids], 2)
        self.assertEqual([item["account_id"] for item in result], aids)
        self.assertLessEqual(len(statements), 25)
        for item in result:
            self.assertIn("_quality_score", item)
            self.assertIn("_quality", item)

        # Existing filter semantics stay intact: paused, self-use and budget gates.
        with db.db() as conn:
            conn.execute("UPDATE hosting_accounts SET state='paused' WHERE aid=?", (aids[0],))
            conn.execute("UPDATE hosting_accounts SET allow_self_use=0 WHERE aid=?", (aids[1],))
            conn.execute(
                "INSERT OR REPLACE INTO hosting_daily_usage(aid,day,used_od,calls,tokens,images) "
                "VALUES(?,?,?,0,0,0)",
                (aids[2], TODAY, 100.0),
            )
        filtered = sharing.candidates([{"account_id": aid} for aid in aids], 1)
        filtered_ids = {item["account_id"] for item in filtered}
        self.assertNotIn(aids[0], filtered_ids)
        self.assertNotIn(aids[1], filtered_ids)
        self.assertNotIn(aids[2], filtered_ids)
        self.assertIn(aids[3], filtered_ids)

    def test_hot_path_indexes_and_query_plans(self):
        with db.db() as conn:
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
            for name in (
                "idx_runs_account_kind",
                "idx_chats_account",
                "idx_audit_logs_user",
                "idx_gw_logs_account_time",
                "idx_gw_logs_user_id",
                "idx_hosting_quota_snapshots_aid",
                "idx_hosting_budget_holds_aid",
            ):
                self.assertIn(name, indexes)
            checks = (
                (
                    "SELECT * FROM runs WHERE account_id=? AND kind=? ORDER BY id DESC LIMIT 1",
                    (1, "test"),
                    "idx_runs_account_kind",
                ),
                (
                    "SELECT * FROM chats WHERE account_id=? ORDER BY id DESC LIMIT 1",
                    (1,),
                    "idx_chats_account",
                ),
                (
                    "SELECT * FROM audit_logs WHERE user_id=? ORDER BY id DESC LIMIT 100",
                    (1,),
                    "idx_audit_logs_user",
                ),
                (
                    "SELECT l.* FROM gateway_usage_logs l WHERE l.user_id=? ORDER BY l.id DESC LIMIT 100",
                    (1,),
                    "idx_gw_logs_user_id",
                ),
                (
                    "SELECT aid, amount FROM hosting_quota_snapshots WHERE aid=? "
                    "ORDER BY captured_at DESC, rowid DESC LIMIT 1",
                    (1,),
                    "idx_hosting_quota_snapshots_aid",
                ),
                (
                    "SELECT aid, COUNT(*), COALESCE(SUM(amount_od),0) FROM hosting_budget_holds "
                    "WHERE aid=? GROUP BY aid",
                    (1,),
                    "idx_hosting_budget_holds_aid",
                ),
            )
            for sql, args, expected in checks:
                plan = _plan(conn, sql, args)
                self.assertIn(expected, plan, plan)
                self.assertIn("USING INDEX", plan, plan)

    def test_overview_hosting_and_logs_response_fields(self):
        self._insert_account(100)
        with db.db() as conn:
            conn.execute(
                """INSERT INTO audit_logs(
                       user_id,username,category,action,target_type,target_id,summary,
                       details_json,ip,created_at,archive_json
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (2, "perf-viewer", "usage", "bench", "account", "100", "summary",
                 "{}", "", db.now_str(), "{}"),
            )
            conn.execute(
                """INSERT INTO gateway_usage_logs(
                       request_id,key_id,user_id,group_id,account_id,protocol,model,
                       prompt_tokens,completion_tokens,cost_od,status_code,created_at,
                       archive_json
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("perf-req", 1, 2, 1, 100, "openai", "deepseek-flash", 10, 5,
                 0.01, 200, db.now_str(), "{}"),
            )
        admin_token = auth.create_session(1)
        viewer_token = auth.create_session(2)
        admin_client = TestClient(main.app, headers={"authorization": f"Bearer {admin_token}"})
        viewer_client = TestClient(main.app, headers={"authorization": f"Bearer {viewer_token}"})

        overview = viewer_client.get("/api/overview")
        self.assertEqual(overview.status_code, 200)
        payload = overview.json()
        self.assertEqual(
            set(payload),
            {"apps", "card_groups", "accounts", "settings", "scheduler", "today", "summary"},
        )
        self.assertEqual(len(payload["accounts"]), 1)
        account = payload["accounts"][0]
        for field in (
            "id", "pending", "app", "name", "profile", "credential_hint", "rules",
            "latest_test", "latest_checkin", "checked_today", "cooldown_until",
            "cooldown_reason", "latest_chat", "model_cooldowns", "shared",
            "host_stopped", "daily_usage", "total_usage", "proxy_route", "proxy",
            "next_tasks",
        ):
            self.assertIn(field, account)

        hosting = admin_client.get("/api/hosting?manage=1")
        self.assertEqual(hosting.status_code, 200)
        hosting_payload = hosting.json()
        self.assertEqual(
            set(hosting_payload),
            {"accounts", "admin", "totalRows", "facets", "summary", "queues"},
        )
        hosted = hosting_payload["accounts"][0]
        for field in (
            "aid", "owner", "shared", "state", "state_label", "quality",
            "review_flag", "review_reasons", "degraded_reason", "precheck",
            "suspended", "groups", "badges", "limits", "test",
        ):
            self.assertIn(field, hosted)
        self.assertEqual(
            set(hosting_payload["summary"]) >= {"accounts", "states", "degraded", "pending", "review", "budget", "quality"},
            True,
        )

        logs = viewer_client.get("/api/logs/my")
        self.assertEqual(logs.status_code, 200)
        logs_payload = logs.json()
        self.assertEqual(set(logs_payload), {"audit_logs", "usage_logs", "model_icons", "client_icons"})
        self.assertEqual(len(logs_payload["audit_logs"]), 1)
        self.assertEqual(len(logs_payload["usage_logs"]), 1)
        for field in ("id", "user_id", "category", "action", "summary", "created_at"):
            self.assertIn(field, logs_payload["audit_logs"][0])
        for field in ("id", "user_id", "model", "prompt_tokens", "completion_tokens", "status_code", "created_at"):
            self.assertIn(field, logs_payload["usage_logs"][0])


if __name__ == "__main__":
    unittest.main()
