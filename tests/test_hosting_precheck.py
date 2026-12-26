"""Hosting submission pre-checks and auto-approval (phase-three task 3)."""
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, notices, platform_db, sharing
from app.hosting import ensure_schema, latest_precheck, latest_prechecks, run_precheck


class PrecheckUnitTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        ensure_schema(self.conn)
        self.conn.executescript(
            """
            CREATE TABLE accounts (
              id INTEGER PRIMARY KEY,
              app TEXT,
              credential TEXT NOT NULL DEFAULT '{}',
              profile TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE hosting_identity (
              fp TEXT PRIMARY KEY,
              aid INTEGER
            );
            """
        )

    def _account(self, aid=1, credential=None, profile=None, *, fp="fp-1"):
        if credential is None:
            credential = {"token": "super-secret-token-value"}
        if profile is None:
            profile = {"uid": "uid-1"}
        if isinstance(credential, str):
            cred_text = credential
        else:
            cred_text = json.dumps(credential)
        self.conn.execute(
            "INSERT OR REPLACE INTO accounts(id,app,credential,profile) VALUES(?,?,?,?)",
            (aid, "workbuddy", cred_text, json.dumps(profile)),
        )
        if fp is not None:
            self.conn.execute(
                "INSERT OR REPLACE INTO hosting_identity(fp,aid) VALUES(?,?)",
                (fp, aid),
            )
        return aid

    def _snapshot(self, aid=1, kind="amount", amount=100, at="2026-01-01 10:00:00"):
        self.conn.execute(
            """INSERT INTO hosting_quota_snapshots(
                   aid,captured_at,kind,amount,unit,raw_json
               ) VALUES(?,?,?,?,'积分','{}')""",
            (aid, at, kind, amount),
        )

    def _quota(self, kind="amount", amount=100):
        return {"kind": kind, "amount": amount, "unit": "积分"}

    def _run(self, aid=1, quota=None, **kwargs):
        settings = kwargs.pop("settings", {"proxies": []})
        return run_precheck(
            self.conn, aid, quota=quota if quota is not None else self._quota(),
            settings=settings, **kwargs
        )

    def test_schema_is_idempotent_and_roundtrip_persists_latest_result(self):
        ensure_schema(self.conn)
        ensure_schema(self.conn)
        columns = [
            row[1] for row in self.conn.execute("PRAGMA table_info(hosting_prechecks)")
        ]
        self.assertEqual(columns, ["aid", "checked_at", "passed", "detail_json"])
        self._account()
        first = run_precheck(
            self.conn, 1, quota=self._quota(), now="2026-01-01 10:00:00",
            settings={"proxies": []},
        )
        self.assertTrue(first["passed"])
        self.assertEqual(first["checked_at"], "2026-01-01 10:00:00")
        self.assertEqual(
            set(first["checks"]), {"identity", "credential", "proxy", "balance"}
        )
        for item in first["checks"].values():
            self.assertEqual(set(item), {"passed", "detail"})
        self.assertTrue(all(item["passed"] for item in first["checks"].values()))
        row = self.conn.execute("SELECT * FROM hosting_prechecks WHERE aid=1").fetchone()
        self.assertEqual(row["checked_at"], "2026-01-01 10:00:00")
        self.assertEqual(row["passed"], 1)
        self.assertEqual(json.loads(row["detail_json"]), first["checks"])
        self.assertEqual(latest_precheck(self.conn, 1), {
            "passed": True,
            "checked_at": "2026-01-01 10:00:00",
            "checks": first["checks"],
        })

        second = run_precheck(
            self.conn, 1, quota=self._quota("unknown", None),
            now="2026-01-01 11:00:00", settings={"proxies": []},
        )
        self.assertFalse(second["passed"])
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM hosting_prechecks").fetchone()[0], 1
        )
        stored = latest_prechecks(self.conn, [1])[1]
        self.assertFalse(stored["passed"])
        self.assertEqual(stored["checked_at"], "2026-01-01 11:00:00")
        self.assertFalse(stored["checks"]["balance"]["passed"])

    def test_identity_check_pass_missing_and_conflict(self):
        self._account(fp="fp-1")
        result = self._run()
        self.assertTrue(result["checks"]["identity"]["passed"])

        self.conn.execute("DELETE FROM hosting_identity")
        result = self._run()
        self.assertFalse(result["checks"]["identity"]["passed"])
        self.assertIn("不阻断", result["checks"]["identity"]["detail"])

        # Simulate a corrupted legacy table without a PK constraint so a
        # duplicate fingerprint can point at two accounts.
        self.conn.execute("DROP TABLE hosting_identity")
        self.conn.execute("CREATE TABLE hosting_identity(fp TEXT, aid INTEGER)")
        self.conn.execute("INSERT INTO hosting_identity VALUES('same',1)")
        self.conn.execute("INSERT INTO hosting_identity VALUES('same',2)")
        result = self._run(aid=1)
        self.assertFalse(result["checks"]["identity"]["passed"])
        self.assertIn("冲突", result["checks"]["identity"]["detail"])

    def test_credential_check_accepts_supported_fields_and_official_shapes(self):
        cases = [
            {"api_key": "k"},
            {"access_token": "a"},
            {"accessToken": "a"},
            {"token": "t"},
            {"cookie": "c=1"},
            {"session_key": "s"},
            {"refresh_token": "r"},
            {"official_key_v1": "cipher"},
            {"official_oauth_v1": "cipher"},
            {"auth_mode": "chatgpt_oauth", "access_token": "a"},
            {"official": {"api_key": "k"}},
        ]
        for credential in cases:
            with self.subTest(credential=credential):
                self.conn.execute("DELETE FROM accounts")
                self._account(credential=credential)
                result = self._run()
                self.assertTrue(result["checks"]["credential"]["passed"], result)

        for credential in ("not-json", "{}", {"token": "   "}, {"other": "x"}, "[]"):
            with self.subTest(bad=credential):
                self.conn.execute("DELETE FROM accounts")
                self._account(credential=credential)
                result = self._run()
                self.assertFalse(result["checks"]["credential"]["passed"], result)

    def test_credential_detail_never_leaks_secret_values(self):
        secret = "TOP-SECRET-CREDENTIAL-987654"
        self._account(credential={"api_key": secret})
        result = self._run()
        self.assertTrue(result["checks"]["credential"]["passed"])
        serialized = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(secret, serialized)
        row = self.conn.execute("SELECT detail_json FROM hosting_prechecks WHERE aid=1").fetchone()
        self.assertNotIn(secret, row["detail_json"])
        self.assertIn("api_key", result["checks"]["credential"]["detail"])

        self.conn.execute("DELETE FROM accounts")
        self._account(credential='{"api_key":"' + secret)
        result = self._run()
        self.assertFalse(result["checks"]["credential"]["passed"])
        self.assertNotIn(secret, json.dumps(result, ensure_ascii=False))
        row = self.conn.execute("SELECT detail_json FROM hosting_prechecks WHERE aid=1").fetchone()
        self.assertNotIn(secret, row["detail_json"])

    def test_proxy_check_modes_settings_and_unknown_failure(self):
        settings = {
            "proxies": [
                {"id": "on", "enabled": True, "url": "http://127.0.0.1:1"},
                {"id": "off", "enabled": False, "url": "http://127.0.0.1:2"},
            ]
        }
        passing_profiles = [
            {},
            {"proxy_mode": "default"},
            {"proxy_mode": "direct"},
            {"proxy_mode": "custom", "proxy_url": "http://127.0.0.1:9"},
            {"proxy_id": "on"},
        ]
        for profile in passing_profiles:
            with self.subTest(profile=profile):
                self.conn.execute("DELETE FROM accounts")
                self._account(profile=profile)
                result = self._run(settings=settings)
                self.assertTrue(result["checks"]["proxy"]["passed"], result)

        failing_profiles = [
            {"proxy_id": "missing"},
            {"proxy_id": "off"},
            {"proxy_mode": "socks"},
            {"proxy_mode": "custom", "proxy_url": "   "},
        ]
        for profile in failing_profiles:
            with self.subTest(profile=profile):
                self.conn.execute("DELETE FROM accounts")
                self._account(profile=profile)
                result = self._run(settings=settings)
                self.assertFalse(result["checks"]["proxy"]["passed"], result)

        self.conn.execute("DELETE FROM accounts")
        self._account(profile={"proxy_id": "on"})
        with patch.object(db, "load_settings", side_effect=RuntimeError("boom")):
            result = run_precheck(self.conn, 1, quota=self._quota())
        self.assertFalse(result["checks"]["proxy"]["passed"])
        self.assertIn("unknown", result["checks"]["proxy"]["detail"].lower())

    def test_balance_check_quota_snapshot_zero_unknown_and_missing(self):
        self._account()
        self.assertTrue(self._run(quota=self._quota("amount", 100))["checks"]["balance"]["passed"])
        self.assertTrue(
            self._run(quota={"kind": "subscription", "amount": None})["checks"]["balance"]["passed"]
        )
        result = self._run(quota=self._quota("unknown", None))
        self.assertFalse(result["checks"]["balance"]["passed"])
        result = self._run(quota=self._quota("amount", 0))
        self.assertFalse(result["checks"]["balance"]["passed"])
        self.assertIn("不阻断", result["checks"]["balance"]["detail"])

        # No quota and no snapshot fails.
        settings = {"proxies": []}
        result = run_precheck(self.conn, 1, settings=settings)
        self.assertFalse(result["checks"]["balance"]["passed"])

        self._snapshot(amount=250, at="2026-01-01 10:00:00")
        result = run_precheck(self.conn, 1, settings=settings)
        self.assertTrue(result["checks"]["balance"]["passed"])
        self.assertIn("250", result["checks"]["balance"]["detail"])

        self._snapshot(amount=0, at="2026-01-01 10:01:00")
        result = run_precheck(self.conn, 1, settings=settings)
        self.assertFalse(result["checks"]["balance"]["passed"])
        self.assertIn("0", result["checks"]["balance"]["detail"])

        self._snapshot(kind="unknown", amount=50, at="2026-01-01 10:02:00")
        result = run_precheck(self.conn, 1, settings=settings)
        self.assertFalse(result["checks"]["balance"]["passed"])

    def test_old_database_without_prechecks_table_returns_result_without_raising(self):
        self._account()
        self.conn.execute("DROP TABLE hosting_prechecks")
        result = run_precheck(
            self.conn, 1, quota=self._quota(), settings={"proxies": []}
        )
        self.assertTrue(result["passed"])
        self.assertEqual(latest_prechecks(self.conn, [1]), {})
        self.assertIsNone(latest_precheck(self.conn, 1))


class PrecheckIntegrationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.startPatch(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        db.init_db()
        notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.admin = dict(id=1, username="admin", role="superadmin")
        self.owner = dict(id=2, username="owner", role="viewer", permissions=["accounts:read"])
        with db.db() as c:
            for user in (self.admin, self.owner):
                c.execute(
                    "INSERT INTO users(id,username,role,password_hash,created_at,updated_at) "
                    "VALUES(?,?,?,'','','')",
                    (user["id"], user["username"], user["role"]),
                )
        sharing.save(dict(apps=["workbuddy"], fee=5, limit=0), self.admin)

    def startPatch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _draft(self, name="precheck", *, credential=None, profile=None):
        if credential is None:
            credential = {"token": f"secret-{name}"}
        if profile is None:
            profile = {"uid": f"uid-{name}"}
        return db.create_account(
            "workbuddy", name, credential, profile, applicant=dict(self.owner)
        )

    def _quota(self, aid, kind="amount", amount=100):
        quota = {"kind": kind, "amount": amount, "unit": "积分", "ts": time.time()}
        with db.db() as c:
            c.execute(
                "INSERT OR REPLACE INTO hosting_drafts(aid, quota) VALUES(?, ?)",
                (aid, json.dumps(quota)),
            )

    def _submit(self, aid, *, percent=40, fee=5):
        self._quota(aid)
        sharing.change(
            dict(ids=[aid], action="submit", fee=fee, percent=percent), self.owner
        )

    def _group_with_seed(self, name="target-group"):
        with db.db() as c:
            seed = db.create_account(
                "workbuddy", f"{name}-seed", {"token": "seed-token"},
                {"uid": f"uid-{name}-seed"},
            )
            cur = c.execute(
                "INSERT INTO account_groups(name,enabled,created_at,updated_at) "
                "VALUES(?,1,'','')",
                (name,),
            )
            gid = cur.lastrowid
            c.execute(
                "INSERT INTO account_group_members(group_id,account_id) VALUES(?,?)",
                (gid, seed),
            )
            return gid

    def _state(self, aid):
        with db.db() as c:
            row = c.execute("SELECT state FROM hosting_accounts WHERE aid=?", (aid,)).fetchone()
            return row[0] if row else None

    def _pending_by(self, aid):
        with db.db() as c:
            return c.execute("SELECT pending_by FROM accounts WHERE id=?", (aid,)).fetchone()[0]

    def _transitions(self, aid):
        with db.db() as c:
            return [tuple(row) for row in c.execute(
                "SELECT from_state,to_state,actor,reason FROM hosting_transitions "
                "WHERE aid=? ORDER BY id",
                (aid,),
            )]

    def _precheck_row(self, aid):
        with db.db() as c:
            return c.execute("SELECT * FROM hosting_prechecks WHERE aid=?", (aid,)).fetchone()

    def _notices(self, recipient):
        with db.db() as c:
            return [dict(row) for row in c.execute(
                "SELECT title,body FROM notices WHERE recipient=? AND kind='hosting' ORDER BY id",
                (recipient,),
            )]

    def _groups(self, aid):
        with db.db() as c:
            return [row[0] for row in c.execute(
                "SELECT group_id FROM account_group_members WHERE account_id=?", (aid,)
            )]

    def test_submission_with_failed_precheck_still_pending_and_notifies(self):
        aid = self._draft("bad-credential", credential={})
        self._submit(aid)
        self.assertEqual(self._state(aid), "pending")
        self.assertEqual(self._pending_by(aid), self.owner["id"])
        row = self._precheck_row(aid)
        self.assertIsNotNone(row)
        self.assertEqual(row["passed"], 0)
        checks = json.loads(row["detail_json"])
        self.assertFalse(checks["credential"]["passed"])
        self.assertTrue(checks["identity"]["passed"])
        self.assertTrue(checks["balance"]["passed"])
        admin_notices = self._notices(self.admin["id"])
        self.assertEqual(len(admin_notices), 1)
        self.assertEqual(admin_notices[0]["title"], "新的托管申请")
        self.assertIn("credential", admin_notices[0]["body"])

    def test_auto_approve_off_keeps_pending_even_when_precheck_passes(self):
        aid = self._draft("auto-off")
        self._submit(aid)
        self.assertEqual(self._state(aid), "pending")
        self.assertEqual(self._pending_by(aid), self.owner["id"])
        self.assertEqual(self._precheck_row(aid)["passed"], 1)
        self.assertEqual(self._transitions(aid), [("draft", "pending", str(self.owner["id"]), None)])
        self.assertEqual(self._notices(self.owner["id"]), [])
        admin_notices = self._notices(self.admin["id"])
        self.assertEqual([item["title"] for item in admin_notices], ["新的托管申请"])

    def test_auto_approve_on_and_all_passed_activates_and_assigns_group(self):
        gid = self._group_with_seed()
        sharing.save(
            dict(apps=["workbuddy"], fee=5, limit=0, auto_approve=True), self.admin
        )
        aid = self._draft("auto-on")
        self._submit(aid)
        self.assertEqual(self._state(aid), "active")
        self.assertIsNone(self._pending_by(aid))
        self.assertEqual(self._groups(aid), [gid])
        self.assertEqual(self._precheck_row(aid)["passed"], 1)
        transitions = self._transitions(aid)
        self.assertEqual(transitions[-1][0:2], ("pending", "active"))
        self.assertIn(transitions[-1][2], (str(self.admin["id"]), "system"))
        self.assertEqual(transitions[-1][3], None)
        owner_notices = self._notices(self.owner["id"])
        self.assertEqual(len(owner_notices), 1)
        self.assertIn("启用", owner_notices[0]["title"] + owner_notices[0]["body"])
        admin_titles = [item["title"] for item in self._notices(self.admin["id"])]
        self.assertNotIn("新的托管申请", admin_titles)
        self.assertIn("托管申请已自动通过", admin_titles)

    def test_auto_approve_on_but_precheck_failed_stays_pending(self):
        sharing.save(
            dict(apps=["workbuddy"], fee=5, limit=0, auto_approve=True), self.admin
        )
        aid = self._draft("auto-on-fail", credential={})
        self._submit(aid)
        self.assertEqual(self._state(aid), "pending")
        self.assertEqual(self._pending_by(aid), self.owner["id"])
        self.assertEqual(self._groups(aid), [])
        self.assertEqual(self._transitions(aid), [("draft", "pending", str(self.owner["id"]), None)])
        self.assertEqual(self._notices(self.owner["id"]), [])
        admin_notices = self._notices(self.admin["id"])
        self.assertEqual([item["title"] for item in admin_notices], ["新的托管申请"])

    def test_per_app_auto_approve_overrides_global_default(self):
        with db.db() as c:
            c.execute(
                "INSERT OR REPLACE INTO hosting_policy(id,value) VALUES(1,?)",
                (json.dumps({
                    "fee": 5,
                    "limit": 0,
                    "apps": ["workbuddy"],
                    "settlement_hours": 24,
                    "auto_approve": False,
                    "apps_policy": {"workbuddy": {"auto_approve": True}},
                }),),
            )
        aid = self._draft("per-app-on")
        self._submit(aid)
        self.assertEqual(self._state(aid), "active")
        self.assertIsNone(self._pending_by(aid))

        with db.db() as c:
            c.execute(
                "INSERT OR REPLACE INTO hosting_policy(id,value) VALUES(1,?)",
                (json.dumps({
                    "fee": 5,
                    "limit": 0,
                    "apps": ["workbuddy"],
                    "settlement_hours": 24,
                    "auto_approve": True,
                    "apps_policy": {"workbuddy": {"auto_approve": False}},
                }),),
            )
        second = self._draft("per-app-off")
        self._submit(second)
        self.assertEqual(self._state(second), "pending")
        self.assertEqual(self._pending_by(second), self.owner["id"])

    def test_auto_approve_failure_falls_back_to_pending(self):
        sharing.save(
            dict(apps=["workbuddy"], fee=5, limit=0, auto_approve=True), self.admin
        )
        aid = self._draft("auto-fail")
        with patch.object(sharing, "decision", side_effect=RuntimeError("boom")), \
                self.assertLogs("app.sharing", level="WARNING"):
            self._submit(aid)
        self.assertEqual(self._state(aid), "pending")
        self.assertEqual(self._pending_by(aid), self.owner["id"])
        self.assertEqual(self._precheck_row(aid)["passed"], 1)
        self.assertEqual(self._notices(self.owner["id"]), [])
        self.assertEqual(
            [item["title"] for item in self._notices(self.admin["id"])],
            ["新的托管申请"],
        )

    def test_overview_includes_precheck_for_manage_and_owner_and_handles_failure(self):
        aid = self._draft("overview-precheck")
        self._submit(aid)
        platform_account = db.create_account(
            "workbuddy", "overview-platform", {"token": "platform-token"},
            {"uid": "uid-overview-platform"},
        )

        managed = sharing.overview(manage=True, user=self.admin)["accounts"]
        by_id = {row["aid"]: row for row in managed}
        payload = by_id[aid]["precheck"]
        self.assertIsInstance(payload, dict)
        self.assertTrue(payload["passed"])
        self.assertTrue(payload["checked_at"])
        self.assertEqual(set(payload["checks"]), {"identity", "credential", "proxy", "balance"})
        self.assertTrue(all(item["passed"] for item in payload["checks"].values()))
        self.assertIsNone(by_id[platform_account]["precheck"])

        own = sharing.overview(user=self.owner)["accounts"]
        own_row = next(row for row in own if row["aid"] == aid)
        self.assertEqual(own_row["precheck"]["passed"], True)
        self.assertIn("checks", own_row["precheck"])

        with patch(
            "app.hosting.precheck.latest_prechecks",
            side_effect=RuntimeError("boom"),
        ), self.assertLogs("app.sharing", level="WARNING"):
            fallback = sharing.overview(manage=True, user=self.admin)
            fallback_own = sharing.overview(user=self.owner)
        self.assertIsNone(
            next(row for row in fallback["accounts"] if row["aid"] == aid)["precheck"]
        )
        self.assertIsNone(
            next(row for row in fallback_own["accounts"] if row["aid"] == aid)["precheck"]
        )

    def test_submission_works_when_prechecks_table_is_missing(self):
        with db.db() as c:
            c.execute("DROP TABLE hosting_prechecks")
        aid = self._draft("old-schema")
        self._submit(aid)
        self.assertEqual(self._state(aid), "pending")
        self.assertEqual(self._pending_by(aid), self.owner["id"])
        with db.db() as c:
            self.assertIsNone(
                c.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hosting_prechecks'"
                ).fetchone()
            )

    def test_precheck_exception_does_not_block_submission(self):
        aid = self._draft("precheck-boom")
        with patch(
            "app.hosting.precheck.run_precheck", side_effect=RuntimeError("boom")
        ), self.assertLogs("app.sharing", level="WARNING"):
            self._submit(aid)
        self.assertEqual(self._state(aid), "pending")
        self.assertEqual(self._pending_by(aid), self.owner["id"])
        self.assertEqual(
            [item["title"] for item in self._notices(self.admin["id"])],
            ["新的托管申请"],
        )

    def test_http_action_submit_with_precheck_and_overview(self):
        client = TestClient(main.app)
        self.addCleanup(client.close)
        self.startPatch(patch.dict(main.app.dependency_overrides, {
            auth.get_current_user: lambda: self.owner,
        }))
        aid = self._draft("http-submit")
        self._quota(aid)
        res = client.post(
            "/api/hosting/action",
            json=dict(ids=[aid], action="submit", fee=5, percent=40),
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self._state(aid), "pending")
        manage_client = TestClient(main.app)
        self.addCleanup(manage_client.close)
        with patch.dict(main.app.dependency_overrides, {
            auth.get_current_user: lambda: self.admin,
        }):
            payload = manage_client.get("/api/hosting?manage=true").json()
        row = next(item for item in payload["accounts"] if item["aid"] == aid)
        self.assertIsInstance(row["precheck"], dict)
        self.assertIn("checks", row["precheck"])


if __name__ == "__main__":
    unittest.main()
