"""Overview summary aggregation for owners and superadmins (task 3)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, notices, platform_db, sharing


class HostingSummaryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.startPatch(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        db.init_db()
        notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.admin = {
            "id": 1,
            "username": "admin",
            "role": "superadmin",
            "permissions": ["accounts:read"],
        }
        self.owner = {
            "id": 2,
            "username": "owner",
            "role": "viewer",
            "permissions": ["accounts:read"],
        }
        self.other = {
            "id": 3,
            "username": "other",
            "role": "viewer",
            "permissions": ["accounts:read"],
        }
        with db.db() as c:
            for user in (self.admin, self.owner, self.other):
                c.execute(
                    "INSERT INTO users(id,username,role,permissions,password_hash,created_at,updated_at) "
                    "VALUES(?,?,?,?, '', '', '')",
                    (
                        user["id"],
                        user["username"],
                        user["role"],
                        json.dumps(user["permissions"]),
                    ),
                )
        sharing.save(dict(apps=["workbuddy"], fee=5, limit=0), self.admin)

    def startPatch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _client(self, user):
        token = auth.create_session(user["id"])
        return TestClient(main.app, headers={"authorization": "Bearer " + token})

    def _account(
        self,
        name,
        owner,
        *,
        state="active",
        kind="od",
        value=100,
        used_od=0,
        used_tokens=0,
        snapshot_amount=None,
        draft=False,
        pending=False,
        stopped=0,
        paused=0,
        percent=100,
        email=None,
        credential=None,
    ):
        profile = {"uid": f"uid-{name}"}
        if email:
            profile["email"] = email
        aid = db.create_account(
            "workbuddy",
            name,
            credential or {"token": f"secret-{name}"},
            profile,
            applicant=owner,
        )
        with db.db() as c:
            if not draft:
                c.execute("DELETE FROM hosting_drafts WHERE aid=?", (aid,))
            c.execute(
                """UPDATE hosting SET shared=1,owner=?,stopped=?,paused=?,percent=?
                   WHERE aid=?""",
                (owner["id"], stopped, paused, percent, aid),
            )
            c.execute(
                """UPDATE hosting_accounts
                      SET state=?, daily_budget_kind=?, daily_budget_value=?
                    WHERE aid=?""",
                (state, kind, value, aid),
            )
            c.execute(
                "UPDATE accounts SET pending_by=? WHERE id=?",
                (owner["id"] if pending else None, aid),
            )
            if used_od or used_tokens:
                c.execute(
                    """INSERT INTO hosting_daily_usage(
                           aid, day, used_od, calls, tokens, images
                       ) VALUES (?, ?, ?, 1, ?, 0)
                       ON CONFLICT(aid, day) DO UPDATE SET used_od=excluded.used_od,
                       calls=excluded.calls,tokens=excluded.tokens,images=excluded.images""",
                    (aid, db.today_str(), used_od, used_tokens),
                )
            if snapshot_amount is not None:
                c.execute(
                    """INSERT INTO hosting_quota_snapshots(
                           aid, captured_at, kind, amount, unit, raw_json
                       ) VALUES (?, ?, 'amount', ?, '余额', '{}')""",
                    (aid, db.now_str(), snapshot_amount),
                )
        return aid

    def _logs(self, aid, status, count, *, error="", ttft=100):
        created = (db.now_cn() - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
        with db.db() as c:
            for _ in range(count):
                c.execute(
                    """INSERT INTO gateway_usage_logs(
                           account_id, status_code, error, ttft_ms, created_at
                       ) VALUES (?, ?, ?, ?, ?)""",
                    (aid, status, error, ttft, created),
                )

    def _hold_tokens(self, aid, est_tokens):
        with db.db() as c:
            c.execute(
                """INSERT INTO hosting_budget_holds(
                       request_id, aid, amount_od, expires_at, est_tokens, est_images
                   ) VALUES (?, ?, 0, ?, ?, 0)""",
                (f"hold-{aid}", aid, int(time.time()) + 600, est_tokens),
            )

    def test_manage_summary_aggregates_states_budget_quality_and_queues(self):
        a90 = self._account("acct-90", self.owner, value=100, used_od=40)
        self._logs(a90, 200, 2)

        a80 = self._account(
            "acct-80",
            self.owner,
            kind="percent",
            value=50,
            snapshot_amount=200,
            used_od=20,
        )
        self._logs(a80, 200, 8)
        self._logs(a80, 401, 2)

        a60 = self._account("acct-60", self.owner, value=50, used_od=5)
        self._logs(a60, 200, 6)
        self._logs(a60, 401, 4)

        degraded = self._account("acct-degraded", self.owner, state="degraded", value=100)
        self._logs(degraded, 400, 10, error="账号被封")
        with db.db() as c:
            c.execute(
                """INSERT INTO hosting_transitions(
                       aid, from_state, to_state, actor, reason, created_at
                   ) VALUES (?, 'active', 'degraded', 'system', '失败率过高', '')""",
                (degraded,),
            )

        pending = self._account(
            "acct-pending", self.owner, state="pending", value=0, pending=True
        )
        no_data = self._account("acct-nodata", self.owner, value=100)

        flagged = self._account("acct-flagged", self.owner, value=100)
        self._logs(flagged, 401, 20)

        tokens = self._account(
            "acct-tokens",
            self.owner,
            state="paused",
            kind="tokens",
            value=1000,
            used_tokens=300,
            paused=1,
        )
        self._hold_tokens(tokens, 50)

        draft = self._account(
            "acct-draft", self.owner, state="draft", value=50, draft=True, pending=True
        )

        res = sharing.overview(manage=True, user=self.admin)
        summary = res["summary"]

        self.assertEqual(summary["accounts"], 8)
        self.assertEqual(
            summary["states"],
            {
                "draft": 0,
                "pending": 1,
                "active": 5,
                "paused": 1,
                "suspended": 0,
                "degraded": 1,
                "rejected": 0,
                "withdrawn": 0,
            },
        )
        self.assertEqual(summary["degraded"], 1)
        self.assertEqual(summary["pending"], 1)
        self.assertEqual(summary["review"], 1)

        budget = summary["budget"]
        self.assertEqual(budget["day"], db.today_str())
        self.assertAlmostEqual(budget["used_od"], 65.0, places=8)
        self.assertAlmostEqual(budget["budget_od"], 550.0, places=8)
        self.assertAlmostEqual(budget["remaining_od"], 485.0, places=8)
        self.assertAlmostEqual(budget["reserved_od"], 0.0, places=8)
        self.assertEqual(budget["accounts"], 7)
        self.assertEqual(budget["unavailable"], 0)
        self.assertEqual(budget["tokens"]["accounts"], 1)
        self.assertEqual(budget["tokens"]["used"], 300)
        self.assertEqual(budget["tokens"]["budget"], 1000)
        self.assertEqual(budget["tokens"]["reserved"], 50)
        self.assertEqual(budget["tokens"]["remaining"], 650)

        quality = summary["quality"]
        self.assertEqual(
            quality["buckets"],
            {"<60": 2, "60-80": 1, "80-90": 1, "90+": 1},
        )
        self.assertEqual(quality["no_data"], 3)
        self.assertEqual(quality["total"], 8)

        queues = res["queues"]
        self.assertEqual([item["aid"] for item in queues["pending"]], [pending])
        self.assertEqual([item["aid"] for item in queues["degraded"]], [degraded])
        self.assertEqual(queues["degraded"][0]["degraded_reason"], "失败率过高")
        self.assertEqual([item["aid"] for item in queues["review"]], [flagged])
        self.assertTrue(queues["review"][0]["review_flag"])
        self.assertNotIn(draft, {item["aid"] for key in queues for item in queues[key]})

        # The summary must not leak credentials or profile emails.
        with db.db() as c:
            for aid in (a90, flagged):
                profile = json.loads(c.execute("SELECT profile FROM accounts WHERE id=?", (aid,)).fetchone()[0])
                profile["email"] = "hidden-manage@example.com"
                c.execute("UPDATE accounts SET profile=? WHERE id=?", (json.dumps(profile), aid))
        serialized = json.dumps(
            sharing.overview(manage=True, user=self.admin), ensure_ascii=False
        )
        self.assertNotIn("hidden-manage@example.com", serialized)
        self.assertNotIn("secret-acct", serialized)
        self.assertNotIn("secret-acct-90", serialized)
        self.assertNotIn("secret-", serialized)

    def test_summary_is_full_scope_across_pages_and_filters(self):
        for index in range(28):
            self._account(f"pool-{index}", self.owner, value=10)
        client = self._client(self.admin)
        # The SLA summary contains a wall-clock generated_at. Both pages
        # must represent the same instant even across a second boundary.
        with patch.object(db, "now_cn", return_value=db.now_cn()):
            first = client.get("/api/hosting?manage=true&page=1").json()
            second = client.get("/api/hosting?manage=true&page=2").json()
        self.assertEqual(len(first["accounts"]), 25)
        self.assertEqual(len(second["accounts"]), 3)
        self.assertEqual(first["summary"], second["summary"])
        self.assertEqual(first["summary"]["accounts"], 28)
        self.assertEqual(first["summary"]["states"]["active"], 28)
        self.assertAlmostEqual(first["summary"]["budget"]["budget_od"], 280.0, places=8)
        self.assertEqual(first["summary"]["quality"]["no_data"], 28)
        self.assertEqual(first["totalRows"], 28)

        filtered = client.get(
            "/api/hosting?manage=true&status=探测恢复中"
        ).json()
        self.assertEqual(filtered["accounts"], [])
        self.assertEqual(filtered["summary"]["accounts"], 28)
        self.assertEqual(filtered["summary"]["states"]["active"], 28)

    def test_owner_summary_only_covers_own_accounts_and_hides_sensitive_data(self):
        mine = self._account(
            "mine-visible",
            self.owner,
            value=50,
            used_od=10,
            email="mine-email@example.com",
            credential={"token": "mine-secret-token-xyz"},
        )
        mine_pending = self._account(
            "mine-pending",
            self.owner,
            state="pending",
            value=0,
            pending=True,
            email="mine-pending@example.com",
            credential={"token": "mine-pending-secret"},
        )
        self._account(
            "other-visible",
            self.other,
            value=999,
            used_od=500,
            email="other-email@example.com",
            credential={"token": "other-secret-token-xyz"},
        )
        self._account(
            "other-degraded",
            self.other,
            state="degraded",
            value=100,
            email="other-degraded@example.com",
            credential={"token": "other-degraded-secret"},
        )

        client = self._client(self.owner)
        res = client.get("/api/hosting")
        self.assertEqual(res.status_code, 200, res.text)
        payload = res.json()
        summary = payload["summary"]

        self.assertEqual(summary["accounts"], 2)
        self.assertEqual(summary["states"]["active"], 1)
        self.assertEqual(summary["states"]["pending"], 1)
        self.assertEqual(summary["states"]["degraded"], 0)
        self.assertEqual(summary["degraded"], 0)
        self.assertEqual(summary["pending"], 1)
        self.assertEqual(summary["review"], 0)
        self.assertAlmostEqual(summary["budget"]["used_od"], 10.0, places=8)
        self.assertAlmostEqual(summary["budget"]["budget_od"], 50.0, places=8)
        self.assertAlmostEqual(summary["budget"]["remaining_od"], 40.0, places=8)
        self.assertEqual(summary["budget"]["accounts"], 2)
        self.assertEqual(summary["quality"]["total"], 2)
        self.assertEqual(summary["quality"]["no_data"], 2)
        self.assertEqual(
            [item["aid"] for item in payload["queues"]["pending"]], [mine_pending]
        )
        self.assertEqual(payload["queues"]["degraded"], [])
        self.assertEqual(payload["queues"]["review"], [])

        serialized = res.text
        for forbidden in (
            "mine-email@example.com",
            "mine-pending@example.com",
            "other-email@example.com",
            "other-degraded@example.com",
            "mine-secret-token-xyz",
            "mine-pending-secret",
            "other-secret-token-xyz",
            "other-degraded-secret",
            "other-visible",
            "other-degraded",
        ):
            self.assertNotIn(forbidden, serialized)
        self.assertIn(mine, {row["aid"] for row in payload["accounts"]})

    def test_manage_requires_superadmin(self):
        self._account("owner-acct", self.owner, value=50, used_od=5)
        owner_client = self._client(self.owner)
        forbidden = owner_client.get("/api/hosting?manage=true")
        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(forbidden.json()["detail"], "仅超管可操作")

        admin_client = self._client(self.admin)
        allowed = admin_client.get("/api/hosting?manage=true")
        self.assertEqual(allowed.status_code, 200, allowed.text)
        data = allowed.json()
        self.assertEqual(data["summary"]["accounts"], 1)
        self.assertAlmostEqual(data["summary"]["budget"]["used_od"], 5.0, places=8)

    def test_summary_stays_usable_when_quality_or_review_flags_fail(self):
        aid = self._account("fallback-acct", self.owner, value=50, used_od=5)
        self._logs(aid, 401, 20)
        with patch(
            "app.hosting.quality.quality_scores", side_effect=RuntimeError("boom")
        ), patch(
            "app.hosting.degraded.review_flags", side_effect=RuntimeError("boom")
        ):
            res = sharing.overview(manage=True, user=self.admin)
        summary = res["summary"]
        self.assertEqual(summary["accounts"], 1)
        self.assertEqual(summary["quality"]["no_data"], 1)
        self.assertEqual(sum(summary["quality"]["buckets"].values()), 0)
        self.assertEqual(summary["review"], 0)
        self.assertEqual(res["queues"]["review"], [])
        self.assertAlmostEqual(summary["budget"]["used_od"], 5.0, places=8)


class HostingSummaryBatchTests(unittest.TestCase):
    def test_dispatch_paused_many_matches_single_for_run_sequences(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute(
            """CREATE TABLE runs (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   account_id INTEGER NOT NULL,
                   kind TEXT NOT NULL,
                   status TEXT NOT NULL
               )"""
        )
        sequences = {
            1: [],
            2: [("chat", "failed")] * 3,
            3: [("chat", "failed")] * 4,
            4: [("chat", "failed")] * 5,
            5: [("chat", "success")] + [("chat", "failed")] * 4,
            6: [("chat", "failed")] * 4 + [("chat", "success")],
            7: [("chat", "failed")] * 4 + [("chat", "already")],
            8: [("chat", "failed")] * 3 + [("chat", "success")],
            9: [("chat", "failed")] * 4 + [("test", "success")],
            10: [("chat", "failed")] * 3 + [("test", "failed")],
            11: [("chat", "failed")] * 4 + [("chat", "running")],
            12: [
                ("chat", "failed"),
                ("chat", "already"),
                ("chat", "failed"),
                ("chat", "failed"),
                ("chat", "failed"),
            ],
        }
        for aid, runs in sequences.items():
            conn.executemany(
                "INSERT INTO runs(account_id, kind, status) VALUES (?, ?, ?)",
                [(aid, kind, status) for kind, status in runs],
            )
        aids = sorted(sequences)
        expected = {aid: db.dispatch_paused(conn, aid) for aid in aids}
        self.assertEqual(db.dispatch_paused_many(conn, aids), expected)
        self.assertEqual(db.dispatch_paused_many(conn, []), {})
        self.assertEqual(
            db.dispatch_paused_many(conn, [3, 3, 2]),
            {3: expected[3], 2: expected[2]},
        )
        self.assertTrue(expected[3])
        self.assertTrue(expected[4])
        self.assertTrue(expected[5])
        self.assertTrue(expected[9])
        self.assertTrue(expected[11])
        self.assertFalse(expected[2])
        self.assertFalse(expected[6])
        self.assertFalse(expected[8])
        self.assertFalse(expected[10])

        conn.execute("DROP TABLE runs")
        self.assertEqual(
            db.dispatch_paused_many(conn, aids), {aid: False for aid in aids}
        )

    def test_attach_review_flags_latest_non_null_degraded_reason(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute(
            "CREATE TABLE hosting_accounts (aid INTEGER PRIMARY KEY, state TEXT)"
        )
        conn.execute(
            """CREATE TABLE hosting_transitions (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   aid INTEGER NOT NULL,
                   to_state TEXT NOT NULL,
                   reason TEXT
               )"""
        )
        conn.executemany(
            "INSERT INTO hosting_transitions(aid, to_state, reason) VALUES (?, ?, ?)",
            [
                (1, "degraded", "old"),
                (1, "degraded", None),
                (2, "degraded", "old"),
                (2, "degraded", "new"),
                (3, "degraded", "old"),
                (3, "degraded", ""),
                (4, "degraded", None),
                (5, "degraded", "ignored"),
            ],
        )
        accounts = [
            {"aid": 1, "state": "degraded"},
            {"aid": 2, "state": "degraded"},
            {"aid": 3, "state": "degraded"},
            {"aid": 4, "state": "degraded"},
            {"aid": 5, "state": "active"},
            {"aid": 6, "state": "degraded"},
        ]
        with patch("app.hosting.degraded.review_flags", return_value={}):
            sharing._attach_review_flags(conn, accounts)
        reasons = {row["aid"]: row["degraded_reason"] for row in accounts}
        self.assertEqual(
            reasons,
            {
                1: "old",
                2: "new",
                3: "",
                4: None,
                5: None,
                6: None,
            },
        )

    def test_summary_scope_rows_500_accounts_sql_is_bounded(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE accounts (
                id INTEGER PRIMARY KEY, pending_by INTEGER,
                app TEXT, name TEXT
            );
            CREATE TABLE hosting (
                aid INTEGER PRIMARY KEY, stopped INTEGER DEFAULT 0,
                paused INTEGER DEFAULT 0
            );
            CREATE TABLE hosting_drafts (aid INTEGER PRIMARY KEY);
            CREATE TABLE hosting_accounts (aid INTEGER PRIMARY KEY, state TEXT);
            CREATE TABLE account_groups (id INTEGER PRIMARY KEY, enabled INTEGER);
            CREATE TABLE account_group_members (
                account_id INTEGER, group_id INTEGER, enabled INTEGER
            );
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL
            );
            """
        )
        aids = list(range(1, 501))
        conn.executemany(
            "INSERT INTO accounts(id, pending_by, app, name) VALUES (?, NULL, ?, ?)",
            [(aid, "workbuddy", f"acct-{aid}") for aid in aids],
        )
        conn.executemany(
            "INSERT INTO hosting(aid, stopped, paused) VALUES (?, 0, 0)",
            [(aid,) for aid in aids],
        )
        conn.executemany(
            "INSERT INTO hosting_accounts(aid, state) VALUES (?, 'active')",
            [(aid,) for aid in aids],
        )
        run_rows = []
        for aid in aids:
            count = 4 if aid % 2 == 0 else 3
            run_rows.extend((aid, "chat", "failed") for _ in range(count))
        conn.executemany(
            "INSERT INTO runs(account_id, kind, status) VALUES (?, ?, ?)",
            run_rows,
        )
        statements = []
        conn.set_trace_callback(statements.append)
        started = time.perf_counter()
        rows = sharing._summary_scope_rows(conn, ["1=1"], (), True)
        elapsed = time.perf_counter() - started
        conn.set_trace_callback(None)
        print(
            f"\nsummary_scope_rows 500 accounts: {len(statements)} SQL statements, "
            f"{elapsed * 1000:.2f} ms",
            flush=True,
        )
        self.assertEqual(len(rows), 500)
        self.assertLessEqual(len(statements), 10)
        self.assertEqual(sum(1 for row in rows if row["suspended"]), 250)


if __name__ == "__main__":
    unittest.main()
