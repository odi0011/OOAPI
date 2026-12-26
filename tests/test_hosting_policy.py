"""Hosting per-app policy and global policy tests (phase-three task 4)."""

import copy
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, notices, platform_db, providers, sharing
from app.hosting import budget as hosting_budget
from app.hosting import run_precheck
from app.hosting.policy import app_policy, normalize_policy, validate_policy


class HostingPolicyUnitTests(unittest.TestCase):
    def test_normalize_legacy_shape_and_task3_fields(self):
        raw = {
            "fee": 10,
            "limit": 3,
            "apps": ["workbuddy", "zcode", "workbuddy", "not-an-app"],
            "settlement_hours": 12.5,
            "apps_policy": {
                "workbuddy": {"auto_approve": True},
                "not-an-app": {"fee": 1},
            },
        }
        cfg = normalize_policy(raw)
        self.assertEqual(cfg["fee"], 10)
        self.assertEqual(cfg["limit"], 3)
        self.assertEqual(cfg["apps"], ["workbuddy", "zcode"])
        self.assertEqual(cfg["settlement_hours"], 12.5)
        self.assertFalse(cfg["auto_approve"])
        self.assertEqual(cfg["per_user_limit"], 3)
        self.assertEqual(cfg["reject_cooldown_hours"], 0)
        self.assertNotIn("not-an-app", cfg["apps_policy"])
        self.assertEqual(
            cfg["apps_policy"]["workbuddy"],
            {
                "fee": 10,
                "enabled": True,
                "auto_approve": True,
                "min_balance": 0,
                "max_concurrency": None,
            },
        )
        # Input is not mutated and old shape defaults remain complete.
        self.assertIn("not-an-app", raw["apps"])
        default = normalize_policy({"fee": 5, "limit": 0, "apps": []})
        self.assertEqual(
            set(default),
            {
                "fee",
                "limit",
                "apps",
                "settlement_hours",
                "auto_approve",
                "per_user_limit",
                "reject_cooldown_hours",
                "apps_policy",
            },
        )
        self.assertEqual(default["apps_policy"], {})
        self.assertEqual(default["per_user_limit"], 0)

    def test_app_policy_inherits_and_overrides(self):
        cfg = normalize_policy(
            {
                "fee": 7,
                "limit": 2,
                "apps": ["workbuddy"],
                "auto_approve": True,
                "apps_policy": {
                    "workbuddy": {"fee": 11},
                    "zcode": {
                        "enabled": True,
                        "auto_approve": False,
                        "min_balance": 20,
                        "max_concurrency": 2,
                    },
                },
            }
        )
        self.assertEqual(
            app_policy(cfg, "workbuddy"),
            {
                "fee": 11,
                "enabled": True,
                "auto_approve": True,
                "min_balance": 0,
                "max_concurrency": None,
            },
        )
        self.assertEqual(
            app_policy(cfg, "zcode"),
            {
                "fee": 7,
                "enabled": True,
                "auto_approve": False,
                "min_balance": 20,
                "max_concurrency": 2,
            },
        )
        self.assertEqual(
            app_policy(cfg, "trae"),
            {
                "fee": 7,
                "enabled": False,
                "auto_approve": True,
                "min_balance": 0,
                "max_concurrency": None,
            },
        )
        # Raw partial config also works without pre-normalizing.
        raw = {
            "fee": 7,
            "apps": ["workbuddy"],
            "apps_policy": {"workbuddy": {"auto_approve": True}},
        }
        self.assertEqual(app_policy(raw, "workbuddy")["fee"], 7)
        self.assertTrue(app_policy(raw, "workbuddy")["auto_approve"])
        self.assertTrue(app_policy(raw, "workbuddy")["enabled"])

    def test_validate_policy_accepts_full_shape_and_dedups_apps(self):
        body = {
            "fee": 5,
            "limit": 2,
            "apps": ["workbuddy", "workbuddy", "zcode"],
            "settlement_hours": 24,
            "auto_approve": False,
            "per_user_limit": 1,
            "reject_cooldown_hours": 0,
            "apps_policy": {
                "workbuddy": {
                    "fee": 6,
                    "enabled": True,
                    "auto_approve": True,
                    "min_balance": 10,
                    "max_concurrency": 2,
                }
            },
        }
        cfg = validate_policy(body, providers.APPS)
        self.assertEqual(cfg["apps"], ["workbuddy", "zcode"])
        self.assertEqual(cfg["per_user_limit"], 1)
        self.assertEqual(cfg["apps_policy"]["workbuddy"]["fee"], 6)
        self.assertTrue(cfg["apps_policy"]["workbuddy"]["auto_approve"])
        self.assertEqual(cfg["apps_policy"]["workbuddy"]["min_balance"], 10)
        self.assertEqual(cfg["apps_policy"]["workbuddy"]["max_concurrency"], 2)

    def test_validate_policy_rejects_every_invalid_branch(self):
        valid = {
            "fee": 5,
            "limit": 2,
            "apps": ["workbuddy"],
            "settlement_hours": 24,
            "auto_approve": False,
            "per_user_limit": 1,
            "reject_cooldown_hours": 0,
            "apps_policy": {
                "workbuddy": {
                    "fee": 6,
                    "enabled": True,
                    "auto_approve": True,
                    "min_balance": 10,
                    "max_concurrency": 2,
                }
            },
        }

        def mutated(path, value):
            body = copy.deepcopy(valid)
            target = body
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            return body

        cases = []
        for bad in (-1, 101, True, "5", float("nan"), float("inf")):
            cases.append(mutated(("fee",), bad))
        for field in ("limit", "per_user_limit"):
            for bad in (-1, 1.5, True, "1"):
                cases.append(mutated((field,), bad))
        for bad in ("workbuddy", ["not-an-app"], [1], None):
            cases.append(mutated(("apps",), bad))
        for bad in (-1, 721, True, "24", float("nan"), float("inf"), None):
            cases.append(mutated(("settlement_hours",), bad))
        for bad in (1, "true", None):
            cases.append(mutated(("auto_approve",), bad))
        for bad in (-1, 721, True, "24", float("nan"), float("inf"), None):
            cases.append(mutated(("reject_cooldown_hours",), bad))
        for bad in ([], "bad", None):
            cases.append(mutated(("apps_policy",), bad))
        for bad in (
            {"unknown": {}},
            {"workbuddy": "bad"},
            {"workbuddy": {"unknown": 1}},
            {"workbuddy": {"fee": 101}},
            {"workbuddy": {"fee": True}},
            {"workbuddy": {"fee": float("nan")}},
            {"workbuddy": {"enabled": 1}},
            {"workbuddy": {"auto_approve": "yes"}},
            {"workbuddy": {"min_balance": -1}},
            {"workbuddy": {"min_balance": True}},
            {"workbuddy": {"min_balance": float("inf")}},
            {"workbuddy": {"max_concurrency": 0}},
            {"workbuddy": {"max_concurrency": 11}},
            {"workbuddy": {"max_concurrency": 2.5}},
            {"workbuddy": {"max_concurrency": True}},
            {"workbuddy": {"max_concurrency": "2"}},
        ):
            cases.append(mutated(("apps_policy",), bad))
        for path, value in (
            (("apps_policy", "workbuddy", "fee"), 101),
            (("apps_policy", "workbuddy", "enabled"), 1),
            (("apps_policy", "workbuddy", "auto_approve"), "yes"),
            (("apps_policy", "workbuddy", "min_balance"), -1),
            (("apps_policy", "workbuddy", "min_balance"), True),
            (("apps_policy", "workbuddy", "max_concurrency"), 0),
            (("apps_policy", "workbuddy", "max_concurrency"), 11),
            (("apps_policy", "workbuddy", "max_concurrency"), 2.5),
            (("apps_policy", "workbuddy", "unknown"), 1),
        ):
            cases.append(mutated(path, value))

        for body in cases:
            with self.subTest(body=body):
                with self.assertRaises(ValueError) as ctx:
                    validate_policy(body, providers.APPS)
                message = str(ctx.exception)
                self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in message))


class HostingPolicyIntegrationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.startPatch(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        self.startPatch(patch.object(main, "_balance_cache", {}))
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
        self.caller = {
            "id": 3,
            "username": "caller",
            "role": "viewer",
            "permissions": ["accounts:read"],
        }
        with db.db() as c:
            for user in (self.admin, self.owner, self.caller):
                c.execute(
                    "INSERT INTO users(id,username,role,password_hash,created_at,updated_at) "
                    "VALUES(?,?,?,'','','')",
                    (user["id"], user["username"], user["role"]),
                )
        self.user = self.admin
        self.startPatch(
            patch.dict(
                main.app.dependency_overrides,
                {auth.get_current_user: lambda: self.user},
            )
        )
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        sharing.save(dict(apps=["workbuddy", "zcode"], fee=5, limit=0), self.admin)

    def startPatch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _draft(self, name, app="workbuddy", owner=None):
        owner = owner or self.owner
        return db.create_account(
            app,
            name,
            {"token": f"token-{name}"},
            {"uid": f"uid-{name}"},
            applicant=dict(owner),
        )

    def _quota(self, aid, amount=100, kind="amount"):
        quota = {
            "kind": kind,
            "amount": amount,
            "unit": "积分",
            "ts": time.time(),
        }
        with db.db() as c:
            c.execute(
                "INSERT OR REPLACE INTO hosting_drafts(aid, quota) VALUES(?, ?)",
                (aid, json.dumps(quota)),
            )
        return quota

    def _active_account(self, app, uid, *, owner_id=2, concurrency=3, budget=100):
        aid = db.create_account(
            app,
            f"acct-{uid}",
            {"token": f"token-{uid}"},
            {"uid": uid},
        )
        with db.db() as c:
            c.execute(
                "UPDATE hosting SET owner=?,shared=1,percent=100,paused=0,stopped=0 WHERE aid=?",
                (owner_id, aid),
            )
            c.execute(
                """INSERT OR REPLACE INTO hosting_accounts(
                       aid, owner, state, daily_budget_kind, daily_budget_value,
                       concurrency_limit, allow_self_use, image_daily_limit,
                       created_at, updated_at
                   ) VALUES (?, ?, 'active', 'od', ?, ?, 0, 0, '', '')""",
                (aid, owner_id, budget, concurrency),
            )
        return aid

    def _state(self, aid):
        with db.db() as c:
            row = c.execute(
                "SELECT state FROM hosting_accounts WHERE aid=?", (aid,)
            ).fetchone()
            return row[0] if row else None

    def test_put_legacy_shape_saves_canonical_and_get_reads_back(self):
        self.user = self.admin
        res = self.client.put(
            "/api/hosting/policy",
            json={
                "fee": 8,
                "limit": 2,
                "apps": ["workbuddy"],
                "settlement_hours": 12,
            },
        )
        self.assertEqual(res.status_code, 200, res.text)
        saved = res.json()
        self.assertEqual(saved["fee"], 8)
        self.assertEqual(saved["limit"], 2)
        self.assertEqual(saved["apps"], ["workbuddy"])
        self.assertEqual(saved["settlement_hours"], 12)
        self.assertFalse(saved["auto_approve"])
        self.assertEqual(saved["per_user_limit"], 2)
        self.assertEqual(saved["reject_cooldown_hours"], 0)
        self.assertEqual(saved["apps_policy"], {})

        admin_get = self.client.get("/api/hosting/policy")
        self.assertEqual(admin_get.status_code, 200, admin_get.text)
        payload = admin_get.json()
        for key in (
            "fee",
            "limit",
            "apps",
            "settlement_hours",
            "auto_approve",
            "per_user_limit",
            "reject_cooldown_hours",
            "apps_policy",
        ):
            self.assertIn(key, payload)
        self.assertEqual(payload["per_user_limit"], 2)
        self.assertIn("available", payload)
        self.assertIn("workbuddy", payload["available"])

        self.user = self.owner
        public = self.client.get("/api/hosting/policy")
        self.assertEqual(public.status_code, 200, public.text)
        public_data = public.json()
        self.assertEqual(public_data["fee"], 8)
        self.assertEqual(public_data["limit"], 2)
        self.assertEqual(public_data["apps"], ["workbuddy"])
        self.assertEqual(public_data["settlement_hours"], 12)
        self.assertEqual(public_data["available"], ["workbuddy"])
        self.assertEqual(public_data["disabled"], [])
        self.assertEqual(public_data["choices"], [])

        with db.db() as c:
            self.assertEqual(
                sharing.policy(c),
                normalize_policy(
                    {
                        "fee": 8,
                        "limit": 2,
                        "apps": ["workbuddy"],
                        "settlement_hours": 12,
                    }
                ),
            )

    def test_put_app_policy_roundtrip_and_invalid_422_and_non_admin_403(self):
        self.user = self.admin
        full = {
            "fee": 7,
            "limit": 2,
            "apps": ["workbuddy"],
            "settlement_hours": 24,
            "auto_approve": False,
            "per_user_limit": 1,
            "reject_cooldown_hours": 6,
            "apps_policy": {
                "workbuddy": {
                    "fee": 9,
                    "auto_approve": True,
                    "min_balance": 10,
                    "max_concurrency": 2,
                }
            },
        }
        res = self.client.put("/api/hosting/policy", json=full)
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertEqual(data["per_user_limit"], 1)
        self.assertEqual(data["reject_cooldown_hours"], 6)
        self.assertEqual(
            data["apps_policy"]["workbuddy"],
            {
                "fee": 9,
                "enabled": True,
                "auto_approve": True,
                "min_balance": 10,
                "max_concurrency": 2,
            },
        )

        for bad in (
            {"fee": 101, "limit": 0, "apps": []},
            {"fee": 5, "limit": -1, "apps": []},
            {"fee": 5, "limit": 0, "apps": ["not-an-app"]},
            {"fee": 5, "limit": 0, "apps": [], "auto_approve": "yes"},
            {"fee": 5, "limit": 0, "apps": [], "reject_cooldown_hours": 721},
            {
                "fee": 5,
                "limit": 0,
                "apps": ["workbuddy"],
                "apps_policy": {"workbuddy": {"unknown": 1}},
            },
            {
                "fee": 5,
                "limit": 0,
                "apps": ["workbuddy"],
                "apps_policy": {"not-an-app": {}},
            },
            {
                "fee": 5,
                "limit": 0,
                "apps": ["workbuddy"],
                "apps_policy": {"workbuddy": {"max_concurrency": 11}},
            },
        ):
            with self.subTest(bad=bad):
                invalid = self.client.put("/api/hosting/policy", json=bad)
                self.assertEqual(invalid.status_code, 422, invalid.text)

        self.user = self.owner
        forbidden = self.client.put(
            "/api/hosting/policy",
            json={"fee": 5, "limit": 0, "apps": ["workbuddy"]},
        )
        self.assertEqual(forbidden.status_code, 403, forbidden.text)

    def test_validate_uses_app_enabled_and_per_user_limit(self):
        sharing.save(
            dict(
                apps=["workbuddy"],
                fee=5,
                limit=0,
                apps_policy={"workbuddy": {"enabled": False}},
            ),
            self.admin,
        )
        with db.db() as c:
            with self.assertRaises(sharing.HTTPException) as ctx:
                sharing.validate(c, self.owner["id"], "workbuddy")
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertIn("未开放", str(ctx.exception.detail))

        sharing.save(
            dict(
                apps=[],
                fee=5,
                limit=0,
                apps_policy={"workbuddy": {"enabled": True}},
            ),
            self.admin,
        )
        with db.db() as c:
            sharing.validate(c, self.owner["id"], "workbuddy")

        sharing.save(
            dict(apps=["workbuddy"], fee=5, limit=5, per_user_limit=1),
            self.admin,
        )
        existing = self._draft("limit-existing")
        with db.db() as c:
            with self.assertRaises(sharing.HTTPException) as ctx:
                sharing.validate(c, self.owner["id"], "workbuddy")
            self.assertEqual(ctx.exception.status_code, 409)
            sharing.validate(
                c, self.owner["id"], "workbuddy", existing=existing
            )

    def test_per_app_fee_in_hold_owner_quota_and_submit_check(self):
        sharing.save(
            dict(
                apps=["workbuddy", "zcode"],
                fee=5,
                limit=0,
                apps_policy={"zcode": {"fee": 12}},
            ),
            self.admin,
        )
        aid = self._active_account("zcode", "fee-zcode", owner_id=self.owner["id"])
        now = int(time.time())
        with db.db() as c:
            sharing.hold(c, "fee-new", aid, self.caller["id"], now, None, False, est_od=1)
            fee = c.execute(
                "SELECT fee FROM hosting_requests WHERE rid='fee-new'"
            ).fetchone()[0]
        self.assertEqual(fee, 12)

        legacy_aid = self._active_account(
            "zcode", "fee-legacy", owner_id=self.owner["id"]
        )
        with db.db() as c:
            c.execute("DELETE FROM hosting_accounts WHERE aid=?", (legacy_aid,))
            sharing.hold(
                c,
                "fee-legacy-req",
                legacy_aid,
                self.caller["id"],
                now,
                None,
                False,
                est_od=1,
            )
            legacy_fee = c.execute(
                "SELECT fee FROM hosting_requests WHERE rid='fee-legacy-req'"
            ).fetchone()[0]
        self.assertEqual(legacy_fee, 12)

        with patch.object(
            main, "api_balance", return_value={"values": {"credits_total": 100}}
        ):
            quota = sharing.owner_quota(aid, user=self.owner)
        self.assertEqual(quota["fee"], 12)

        draft = self._draft("zcode-submit", app="zcode")
        self._quota(draft, amount=100)
        with self.assertRaises(sharing.HTTPException) as ctx:
            sharing.change(
                dict(ids=[draft], action="submit", fee=5, percent=40), self.owner
            )
        self.assertEqual(ctx.exception.status_code, 409)
        sharing.change(
            dict(ids=[draft], action="submit", fee=12, percent=40), self.owner
        )
        self.assertEqual(self._state(draft), "pending")

    def test_max_concurrency_uses_min_of_account_and_policy(self):
        sharing.save(
            dict(
                apps=["workbuddy"],
                fee=5,
                limit=0,
                apps_policy={"workbuddy": {"max_concurrency": 1}},
            ),
            self.admin,
        )
        aid = self._active_account(
            "workbuddy", "conc-policy", owner_id=self.owner["id"], concurrency=3
        )
        members = [{"account_id": aid}]
        now = int(time.time())
        with db.db() as c:
            hosting_budget.reserve(c, "conc-policy-1", aid, 1, requester_id=3, now=now)
        self.assertEqual(sharing.candidates(members, self.caller["id"]), [])
        with db.db() as c:
            hosting_budget.release(c, "conc-policy-1")
        self.assertEqual(
            [m["account_id"] for m in sharing.candidates(members, self.caller["id"])],
            [aid],
        )

        sharing.save(
            dict(
                apps=["workbuddy"],
                fee=5,
                limit=0,
                apps_policy={"workbuddy": {"max_concurrency": 3}},
            ),
            self.admin,
        )
        low = self._active_account(
            "workbuddy", "conc-account", owner_id=self.owner["id"], concurrency=1
        )
        low_members = [{"account_id": low}]
        with db.db() as c:
            hosting_budget.reserve(c, "conc-account-1", low, 1, requester_id=3, now=now)
        self.assertEqual(sharing.candidates(low_members, self.caller["id"]), [])

    def test_min_balance_precheck_marks_failure_without_blocking_submit(self):
        sharing.save(
            dict(
                apps=["workbuddy"],
                fee=5,
                limit=0,
                apps_policy={"workbuddy": {"min_balance": 50}},
            ),
            self.admin,
        )
        aid = self._draft("min-balance")
        self._quota(aid, amount=10)
        with db.db() as c:
            passed = run_precheck(
                c,
                aid,
                quota={"kind": "amount", "amount": 100},
                settings={"proxies": []},
            )
            failed = run_precheck(
                c,
                aid,
                quota={"kind": "amount", "amount": 10},
                settings={"proxies": []},
            )
        self.assertTrue(passed["checks"]["balance"]["passed"])
        self.assertFalse(failed["checks"]["balance"]["passed"])
        self.assertIn("最低要求", failed["checks"]["balance"]["detail"])
        self.assertIn("不阻断", failed["checks"]["balance"]["detail"])

        sharing.change(
            dict(ids=[aid], action="submit", fee=5, percent=40), self.owner
        )
        self.assertEqual(self._state(aid), "pending")
        with db.db() as c:
            row = c.execute(
                "SELECT passed, detail_json FROM hosting_prechecks WHERE aid=?",
                (aid,),
            ).fetchone()
        self.assertEqual(row["passed"], 0)
        detail = json.loads(row["detail_json"])
        self.assertFalse(detail["balance"]["passed"])
        self.assertIn("最低要求", detail["balance"]["detail"])

    def test_reject_cooldown_blocks_reopen_and_zero_does_not_restrict(self):
        sharing.save(
            dict(
                apps=["workbuddy"],
                fee=5,
                limit=0,
                reject_cooldown_hours=24,
            ),
            self.admin,
        )
        aid = self._draft("cooldown")
        self._quota(aid, amount=100)
        sharing.change(
            dict(ids=[aid], action="submit", fee=5, percent=40), self.owner
        )
        sharing.change(
            dict(ids=[aid], action="reject", reason="资料不全"), self.admin
        )
        self.assertEqual(self._state(aid), "rejected")

        with self.assertRaises(sharing.HTTPException) as ctx:
            sharing.change(dict(ids=[aid], action="reopen"), self.owner)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("冷却", str(ctx.exception.detail))
        self.assertIn("剩余", str(ctx.exception.detail))
        with db.db() as c:
            self.assertEqual(
                c.execute(
                    "SELECT count(*) FROM hosting_drafts WHERE aid=?", (aid,)
                ).fetchone()[0],
                0,
            )

        # The submit path also checks the cooldown when a draft exists.
        self._quota(aid, amount=100)
        with db.db() as c:
            c.execute(
                "UPDATE accounts SET pending_by=? WHERE id=?",
                (self.owner["id"], aid),
            )
        with self.assertRaises(sharing.HTTPException) as submit_ctx:
            sharing.change(
                dict(ids=[aid], action="submit", fee=5, percent=40), self.owner
            )
        self.assertEqual(submit_ctx.exception.status_code, 409)
        with db.db() as c:
            c.execute("DELETE FROM hosting_drafts WHERE aid=?", (aid,))
            c.execute("UPDATE accounts SET pending_by=NULL WHERE id=?", (aid,))

        sharing.save(
            dict(
                apps=["workbuddy"],
                fee=5,
                limit=0,
                reject_cooldown_hours=0,
            ),
            self.admin,
        )
        sharing.change(dict(ids=[aid], action="reopen"), self.owner)
        self.assertEqual(self._state(aid), "draft")

    def test_corrupt_policy_json_falls_back_to_default(self):
        with db.db() as c:
            c.execute(
                "INSERT OR REPLACE INTO hosting_policy(id,value) VALUES(1,?)",
                ("{broken-json",),
            )
            cfg = sharing.policy(c)
        self.assertEqual(cfg, normalize_policy({}))
        self.assertEqual(cfg["fee"], 5)
        self.assertEqual(cfg["limit"], 0)
        self.assertEqual(cfg["apps"], [])
        self.assertEqual(cfg["settlement_hours"], 24)
        self.assertEqual(cfg["apps_policy"], {})

        empty = sqlite3.connect(":memory:")
        self.addCleanup(empty.close)
        self.assertEqual(sharing.policy(empty), normalize_policy({}))


if __name__ == "__main__":
    unittest.main()
