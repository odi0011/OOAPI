"""End-to-end hosting chain tests on a throwaway SQLite database.

The flow goes through the real HTTP/API layer (account creation, quota read,
submission precheck, admin approval with automatic group assignment, limit
updates, gateway chat completion, earnings/refund APIs) and the real internal
gateway settlement/ledger/maturation modules. Only the upstream model response
and upstream balance probe are mocked. No network or real account is used.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import (
    auth,
    chat,
    db,
    gateway_api,
    gateway_db,
    gateway_router,
    main,
    notices,
    platform_db,
    scheduler,
    sharing,
)
from app.hosting import budget as hosting_budget


class HostingEndToEndTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.start_patch(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        self.start_patch(patch.object(chat, "_models_cache", {}))
        self.start_patch(patch.object(chat, "_models_generation", {}))
        self.start_patch(patch.object(gateway_api, "_sessions", {}))
        self.start_patch(
            patch.object(gateway_router, "health_tracker", gateway_router.HealthTracker())
        )
        self.start_patch(patch.object(main, "_balance_cache", {}))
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
        self.consumer = {
            "id": 3,
            "username": "consumer",
            "role": "viewer",
            "permissions": ["accounts:read"],
        }
        with db.db() as c:
            for user, balance in (
                (self.admin, 0.0),
                (self.owner, 1.0),
                (self.consumer, 100.0),
            ):
                c.execute(
                    "INSERT INTO users(id,username,role,permissions,password_hash,"
                    "created_at,updated_at,balance_od) "
                    "VALUES(?,?,?,?,'','','',?)",
                    (
                        user["id"],
                        user["username"],
                        user["role"],
                        json.dumps(user["permissions"]),
                        balance,
                    ),
                )
        sharing.save(dict(apps=["workbuddy"], fee=5, limit=0), self.admin)
        with db.db() as c:
            seed = db.create_account(
                "workbuddy", "group-seed", {"token": "seed-token"}, {"uid": "uid-seed"}
            )
        self.gid = gateway_db.create_group({
            "name": "e2e-group",
            "members": [{"account_id": seed}],
            "allowed_models": ["deepseek-flash"],
        })["id"]
        self.state = {"user": self.owner}
        self.start_patch(
            patch.dict(
                main.app.dependency_overrides,
                {auth.get_current_user: lambda: self.state["user"]},
            )
        )
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        # 1000 prompt + 1000 completion tokens at 500 OD / 1M = exactly 1 OD.
        gateway_db.upsert_model_price_override(
            "deepseek-flash", {"input_per_m": 500, "output_per_m": 500}
        )

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _get(self, path, user):
        self.state["user"] = user
        return self.client.get(path)

    def _post(self, path, body, user):
        self.state["user"] = user
        return self.client.post(path, json=body)

    def _create_hosted_account(self, name="hosted-a"):
        self.state["user"] = self.owner
        credential = json.dumps({
            "auth": {"accessToken": f"synthetic-token-{name}"},
            "account": {"uid": f"uid-{name}"},
        })
        res = self.client.post(
            "/api/accounts",
            json={"app": "workbuddy", "name": name, "credential": credential},
            headers={"x-hosting-consent": "1"},
        )
        self.assertEqual(res.status_code, 200, res.text)
        aid = res.json()["account"]["id"]
        self.assertTrue(res.json()["account"]["pending"])
        with patch.object(
            main,
            "api_balance",
            return_value={"values": {"credits_total": 100, "private": "hidden"}},
        ):
            quota = self.client.post(f"/api/hosting/{aid}/quota")
        self.assertEqual(quota.status_code, 200, quota.text)
        self.assertEqual(
            quota.json()["quota"], {"kind": "amount", "amount": 100, "unit": "积分"}
        )
        self.assertNotIn("hidden", quota.text)
        return aid

    def _submit(self, aid, *, percent=40, fee=5):
        self.state["user"] = self.owner
        res = self.client.post(
            "/api/hosting/action",
            json={"ids": [aid], "action": "submit", "fee": fee, "percent": percent},
        )
        self.assertEqual(res.status_code, 200, res.text)
        return res

    def _approve(self, aid):
        self.state["user"] = self.admin
        res = self.client.post(
            "/api/hosting/action", json={"ids": [aid], "action": "approve"}
        )
        self.assertEqual(res.status_code, 200, res.text)
        return res

    def _approved_account(self, name="hosted-a", *, percent=40):
        aid = self._create_hosted_account(name)
        self._submit(aid, percent=percent)
        self._approve(aid)
        return aid

    def _configure_gateway(self, aid, *, user_id=3, name=None):
        with db.db() as c:
            c.execute(
                "DELETE FROM account_group_members WHERE group_id=? AND account_id=?",
                (self.gid, c.execute(
                    "SELECT id FROM accounts WHERE name='group-seed'"
                ).fetchone()[0]),
            )
            c.execute(
                """UPDATE account_group_members SET model_routes=?
                    WHERE group_id=? AND account_id=?""",
                (
                    json.dumps({"deepseek-flash": "deepseek-v4.1-flash"}),
                    self.gid,
                    aid,
                ),
            )
            c.execute(
                "UPDATE account_groups SET allowed_models=? WHERE id=?",
                (json.dumps(["deepseek-flash"]), self.gid),
            )
            member = c.execute(
                "SELECT 1 FROM account_group_members WHERE group_id=? AND account_id=?",
                (self.gid, aid),
            ).fetchone()
            self.assertIsNotNone(member, "approval must auto-assign the hosted account")
        chat._models_cache[aid] = (
            time.time(),
            [{"id": "deepseek-v4.1-flash", "name": "Fixture", "multiplier": 1.0}],
        )
        key, raw = gateway_db.create_gateway_key(
            user_id,
            {"group_id": self.gid, "name": name or f"key-{user_id}-{aid}"},
        )
        return key, raw

    def _call_gateway(
        self,
        raw_key,
        *,
        prompt_tokens=1000,
        completion_tokens=1000,
        upstream_calls=None,
    ):
        async def upstream(account_id, request):
            if upstream_calls is not None:
                upstream_calls.append((account_id, request.model))
            yield {"type": "delta", "text": "fixture reply"}
            yield {"type": "finish", "reason": "stop"}
            yield {"type": "usage", "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            }}

        with patch.object(gateway_api, "_stream_ide_bridge", upstream):
            return self.client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer " + raw_key},
                json={
                    "model": "deepseek-flash",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )

    def _balance(self, uid=2):
        with db.db() as c:
            return float(
                c.execute("SELECT balance_od FROM users WHERE id=?", (uid,)).fetchone()[0]
            )

    def _ledger_rows(self, aid=None):
        with db.db() as c:
            if aid is None:
                rows = c.execute("SELECT * FROM hosting_ledger ORDER BY id").fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM hosting_ledger WHERE aid=? ORDER BY id", (aid,)
                ).fetchall()
            return [dict(row) for row in rows]

    def _earnings(self, user):
        res = self._get("/api/hosting/earnings", user)
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def _admin_earnings(self):
        res = self._get("/api/hosting/earnings/admin", self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def _available_dt(self, row):
        return datetime.strptime(row["available_at"], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=db.TZ
        )

    def _active_hold_counts(self):
        with db.db() as c:
            return {
                "gateway_charge_holds": c.execute(
                    "SELECT count(*) FROM gateway_charge_holds"
                ).fetchone()[0],
                "hosting_budget_holds": c.execute(
                    "SELECT count(*) FROM hosting_budget_holds"
                ).fetchone()[0],
                "pending_hosting_requests": c.execute(
                    "SELECT count(*) FROM hosting_requests WHERE log_id IS NULL"
                ).fetchone()[0],
            }

    # ------------------------------------------------------------------
    # Full chain
    # ------------------------------------------------------------------
    def test_full_chain_submit_review_settle_mature_refund_and_earnings(self):
        aid = self._create_hosted_account("hosted-main")
        with db.db() as c:
            draft = c.execute(
                "SELECT 1 FROM hosting_drafts WHERE aid=?", (aid,)
            ).fetchone()
            draft_row = c.execute(
                "SELECT state, owner FROM hosting_accounts WHERE aid=?", (aid,)
            ).fetchone()
        self.assertIsNotNone(draft)
        self.assertEqual((draft_row["state"], draft_row["owner"]), ("draft", 2))

        self._submit(aid, percent=40)
        with db.db() as c:
            account = dict(
                c.execute("SELECT * FROM hosting_accounts WHERE aid=?", (aid,)).fetchone()
            )
            transitions = [
                tuple(row)
                for row in c.execute(
                    """SELECT from_state,to_state,actor,reason
                         FROM hosting_transitions WHERE aid=? ORDER BY id""",
                    (aid,),
                )
            ]
            precheck = dict(
                c.execute("SELECT * FROM hosting_prechecks WHERE aid=?", (aid,)).fetchone()
            )
            pending_by = c.execute(
                "SELECT pending_by FROM accounts WHERE id=?", (aid,)
            ).fetchone()[0]
            draft_gone = c.execute(
                "SELECT 1 FROM hosting_drafts WHERE aid=?", (aid,)
            ).fetchone()
            snapshot = c.execute(
                """SELECT kind, amount FROM hosting_quota_snapshots
                    WHERE aid=? ORDER BY captured_at DESC, rowid DESC LIMIT 1""",
                (aid,),
            ).fetchone()
        self.assertEqual(account["state"], "pending")
        self.assertTrue(account["submitted_at"])
        self.assertEqual(account["daily_budget_kind"], "percent")
        self.assertAlmostEqual(account["daily_budget_value"], 40.0, places=8)
        self.assertEqual(transitions, [("draft", "pending", "2", None)])
        self.assertEqual(precheck["passed"], 1)
        checks = json.loads(precheck["detail_json"])
        self.assertEqual(set(checks), {"identity", "credential", "proxy", "balance"})
        self.assertTrue(all(item["passed"] for item in checks.values()))
        self.assertEqual(pending_by, 2)
        self.assertIsNone(draft_gone)
        self.assertEqual((snapshot["kind"], snapshot["amount"]), ("amount", 100.0))

        self._approve(aid)
        with db.db() as c:
            account = dict(
                c.execute("SELECT * FROM hosting_accounts WHERE aid=?", (aid,)).fetchone()
            )
            transitions.append(
                tuple(
                    c.execute(
                        """SELECT from_state,to_state,actor,reason
                             FROM hosting_transitions WHERE aid=?
                            ORDER BY id DESC LIMIT 1""",
                        (aid,),
                    ).fetchone()
                )
            )
            group_ids = [
                row[0]
                for row in c.execute(
                    "SELECT group_id FROM account_group_members WHERE account_id=?",
                    (aid,),
                )
            ]
            pending_by = c.execute(
                "SELECT pending_by FROM accounts WHERE id=?", (aid,)
            ).fetchone()[0]
            notice = c.execute(
                """SELECT title, body FROM notices
                    WHERE recipient=? AND kind='hosting' ORDER BY id DESC LIMIT 1""",
                (self.owner["id"],),
            ).fetchone()
        self.assertEqual(account["state"], "active")
        self.assertEqual(account["reviewed_by"], self.admin["id"])
        self.assertIsNone(account["review_reason"])
        self.assertEqual(transitions[-1], ("pending", "active", "1", None))
        self.assertEqual(group_ids, [self.gid])
        self.assertIsNone(pending_by)
        self.assertIn("通过", notice["title"])

        # Set the shared percent / daily budget through the real limits API.
        res = self._post(
            "/api/hosting/action",
            {
                "ids": [aid],
                "action": "limits",
                "percent": 25,
                "calls": 0,
                "tokens": 0,
                "images": 0,
            },
            self.owner,
        )
        self.assertEqual(res.status_code, 200, res.text)
        with db.db() as c:
            legacy = c.execute(
                "SELECT percent, total FROM hosting WHERE aid=?", (aid,)
            ).fetchone()
            account = c.execute(
                """SELECT daily_budget_kind, daily_budget_value
                     FROM hosting_accounts WHERE aid=?""",
                (aid,),
            ).fetchone()
            effective_budget = hosting_budget.effective_daily_budget(c, aid)
        self.assertAlmostEqual(legacy["percent"], 25.0, places=8)
        self.assertAlmostEqual(legacy["total"], 100.0, places=8)
        self.assertEqual(account["daily_budget_kind"], "percent")
        self.assertAlmostEqual(account["daily_budget_value"], 25.0, places=8)
        self.assertEqual(effective_budget, Decimal("25.00000000"))

        key, raw = self._configure_gateway(aid)
        upstream_calls = []
        res = self._call_gateway(raw, upstream_calls=upstream_calls)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["choices"][0]["message"]["content"], "fixture reply")
        self.assertEqual(res.headers.get("x-odai-cost-od"), "1.00000000")
        self.assertEqual(upstream_calls, [(aid, "deepseek-v4.1-flash")])

        with db.db() as c:
            usage = dict(c.execute("SELECT * FROM gateway_usage_logs").fetchone())
            request_row = dict(c.execute("SELECT * FROM hosting_requests").fetchone())
            daily = dict(
                c.execute(
                    "SELECT * FROM hosting_daily_usage WHERE aid=?", (aid,)
                ).fetchone()
            )
            pending_notice = c.execute(
                """SELECT title FROM notices
                    WHERE recipient=? AND kind='hosting' ORDER BY id DESC LIMIT 1""",
                (self.owner["id"],),
            ).fetchone()
        self.assertAlmostEqual(usage["cost_od"], 1.0, places=8)
        self.assertEqual(usage["billing_mode"], "shared")
        self.assertAlmostEqual(usage["profit_od"], 0.05, places=8)
        snapshot = json.loads(usage["price_snapshot"])
        self.assertEqual(snapshot["sharing"]["rate"], 5.0)
        self.assertAlmostEqual(snapshot["sharing"]["fee"], 0.05, places=8)
        self.assertAlmostEqual(snapshot["sharing"]["income"], 0.95, places=8)
        self.assertEqual(snapshot["sharing"]["settlement_hours"], 24)
        self.assertEqual(request_row["log_id"], usage["id"])
        self.assertAlmostEqual(request_row["charge"], 1.0, places=8)
        self.assertAlmostEqual(request_row["commission"], 0.05, places=8)
        self.assertAlmostEqual(request_row["income"], 0.95, places=8)
        self.assertEqual(request_row["owner"], self.owner["id"])
        self.assertAlmostEqual(daily["used_od"], 1.0, places=8)
        self.assertEqual((daily["calls"], daily["tokens"], daily["images"]), (1, 2000, 0))
        self.assertEqual(self._active_hold_counts(), {
            "gateway_charge_holds": 0,
            "hosting_budget_holds": 0,
            "pending_hosting_requests": 0,
        })
        self.assertIn("待结算", pending_notice["title"])

        rows = self._ledger_rows(aid)
        self.assertEqual(len(rows), 1)
        earn = rows[0]
        self.assertEqual(earn["kind"], "earn")
        self.assertEqual(earn["state"], "pending")
        self.assertEqual(earn["usage_log_id"], usage["id"])
        self.assertEqual(earn["owner"], self.owner["id"])
        self.assertAlmostEqual(earn["charge_od"], 1.0, places=8)
        self.assertAlmostEqual(earn["fee_rate"], 5.0, places=8)
        self.assertAlmostEqual(earn["fee_od"], 0.05, places=8)
        self.assertAlmostEqual(earn["income_od"], 0.95, places=8)
        expected_available = (
            datetime.strptime(earn["created_at"], "%Y-%m-%d %H:%M:%S")
            + timedelta(hours=24)
        ).strftime("%Y-%m-%d %H:%M:%S")
        self.assertEqual(earn["available_at"], expected_available)
        self.assertEqual(snapshot["sharing"]["available_at"], expected_available)
        # Pending settlement must not credit the owner or overcharge the consumer.
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.0, places=8)
        self.assertAlmostEqual(self._balance(self.consumer["id"]), 99.0, places=8)

        payload = self._earnings(self.owner)
        self.assertEqual(payload["summary"], {
            "pending_od": 0.95,
            "available_od": 0.0,
            "total_income_od": 0.95,
            "total_fee_od": 0.05,
            "entries": 1,
        })
        self.assertEqual(len(payload["daily"]), 1)
        day = payload["daily"][0]
        self.assertEqual(day["date"], earn["created_at"][:10])
        self.assertAlmostEqual(day["earn_od"], 0.95, places=8)
        self.assertAlmostEqual(day["refund_od"], 0.0, places=8)
        self.assertAlmostEqual(day["income_od"], 0.95, places=8)
        self.assertAlmostEqual(day["fee_od"], 0.05, places=8)
        self.assertEqual((day["entries"], day["earn_entries"]), (1, 1))
        self.assertEqual(day["refund_entries"], 0)
        entry = payload["entries"][0]
        self.assertEqual(entry["kind"], "earn")
        self.assertEqual(entry["state"], "pending")
        self.assertEqual(entry["usage_log_id"], usage["id"])
        self.assertEqual(entry["model"], "deepseek-flash")
        self.assertEqual(entry["status_code"], 200)
        self.assertEqual(payload["recent"], payload["entries"])

        available_dt = self._available_dt(earn)
        self.assertEqual(
            scheduler._mature_pending(now=available_dt - timedelta(seconds=1)), 0
        )
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.0, places=8)
        self.assertEqual(scheduler._mature_pending(now=available_dt), 1)
        self.assertEqual(self._ledger_rows(aid)[0]["state"], "available")
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.95, places=8)
        self.assertEqual(scheduler._mature_pending(now=available_dt), 0)
        self.assertEqual(
            scheduler._mature_pending(now=available_dt + timedelta(hours=1)), 0
        )
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.95, places=8)

        payload = self._earnings(self.owner)
        self.assertEqual(payload["summary"], {
            "pending_od": 0.0,
            "available_od": 0.95,
            "total_income_od": 0.95,
            "total_fee_od": 0.05,
            "entries": 1,
        })
        self.assertEqual(payload["entries"][0]["state"], "available")

        res = self._post(
            f"/api/hosting/ledger/{earn['id']}/refund",
            {"reason": "端到端冲正"},
            self.admin,
        )
        self.assertEqual(res.status_code, 200, res.text)
        refund = res.json()
        self.assertTrue(refund["ok"])
        self.assertFalse(refund["already_refunded"])
        self.assertEqual(refund["ledger_id"], earn["id"])
        self.assertEqual(refund["original_state"], "available")
        self.assertEqual(refund["state"], "available")
        self.assertEqual(refund["refund_state"], "available")
        self.assertAlmostEqual(refund["refunded_od"], 0.95, places=8)
        self.assertAlmostEqual(refund["balance_before"], 1.95, places=8)
        self.assertAlmostEqual(refund["balance_after"], 1.0, places=8)
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.0, places=8)

        rows = self._ledger_rows(aid)
        self.assertEqual(len(rows), 2)
        reversal = rows[1]
        self.assertEqual(reversal["kind"], "refund")
        self.assertEqual(reversal["state"], "available")
        self.assertAlmostEqual(reversal["charge_od"], -1.0, places=8)
        self.assertAlmostEqual(reversal["fee_od"], -0.05, places=8)
        self.assertAlmostEqual(reversal["income_od"], -0.95, places=8)
        detail = json.loads(reversal["detail_json"])
        self.assertEqual(detail["refund_of"], earn["id"])
        self.assertEqual(detail["original_state"], "available")
        self.assertEqual(detail["actor"], "admin")
        self.assertEqual(detail["reason"], "端到端冲正")
        with db.db() as c:
            audits = c.execute(
                "SELECT action, target_id FROM audit_logs WHERE action='hosting_ledger_refund'"
            ).fetchall()
        self.assertEqual([(row["action"], row["target_id"]) for row in audits], [
            ("hosting_ledger_refund", str(earn["id"]))
        ])

        repeat = self._post(
            f"/api/hosting/ledger/{earn['id']}/refund",
            {"reason": "端到端冲正"},
            self.admin,
        )
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertTrue(repeat.json()["already_refunded"])
        self.assertEqual(repeat.json()["refund_id"], refund["refund_id"])
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.0, places=8)
        self.assertEqual(len(self._ledger_rows(aid)), 2)
        self.assertEqual(
            scheduler._mature_pending(now=available_dt + timedelta(days=1)), 0
        )
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.0, places=8)

        payload = self._earnings(self.owner)
        self.assertEqual(payload["summary"], {
            "pending_od": 0.0,
            "available_od": 0.0,
            "total_income_od": 0.0,
            "total_fee_od": 0.0,
            "entries": 2,
        })
        day = payload["daily"][0]
        self.assertAlmostEqual(day["earn_od"], 0.95, places=8)
        self.assertAlmostEqual(day["refund_od"], -0.95, places=8)
        self.assertAlmostEqual(day["income_od"], 0.0, places=8)
        self.assertAlmostEqual(day["fee_od"], 0.0, places=8)
        self.assertEqual(
            (day["entries"], day["earn_entries"], day["refund_entries"]), (2, 1, 1)
        )
        self.assertEqual(
            [item["kind"] for item in payload["entries"]], ["refund", "earn"]
        )
        self.assertTrue(all(item["state"] == "available" for item in payload["entries"]))

        admin_payload = self._admin_earnings()
        self.assertEqual(
            admin_payload["summary"], payload["summary"]
        )
        self.assertEqual(admin_payload["platform_fee_od"], 0.0)
        self.assertEqual(len(admin_payload["refunds"]), 1)
        admin_refund = admin_payload["refunds"][0]
        self.assertEqual(admin_refund["reason"], "端到端冲正")
        self.assertEqual(admin_refund["state"], "available")
        self.assertEqual(admin_refund["original_state"], "available")
        self.assertAlmostEqual(admin_refund["refunded_od"], 0.95, places=8)
        top_owner = next(
            item for item in admin_payload["top_owners"]
            if item["owner"] == self.owner["id"]
        )
        self.assertAlmostEqual(top_owner["total_income_od"], 0.0, places=8)
        self.assertEqual(top_owner["entries"], 2)

    # ------------------------------------------------------------------
    # Abnormal branches
    # ------------------------------------------------------------------
    def test_reject_with_reason_keeps_account_and_records_decision(self):
        aid = self._create_hosted_account("hosted-reject")
        self._submit(aid, percent=40)

        bad = self._post(
            "/api/hosting/action", {"ids": [aid], "action": "reject"}, self.admin
        )
        self.assertEqual(bad.status_code, 422, bad.text)
        self.assertEqual(bad.json()["detail"], "请填写驳回理由")
        blank = self._post(
            "/api/hosting/action",
            {"ids": [aid], "action": "reject", "reason": "   "},
            self.admin,
        )
        self.assertEqual(blank.status_code, 422, blank.text)

        res = self._post(
            "/api/hosting/action",
            {"ids": [aid], "action": "reject", "reason": "资料不完整"},
            self.admin,
        )
        self.assertEqual(res.status_code, 200, res.text)
        with db.db() as c:
            account = c.execute(
                "SELECT id, pending_by FROM accounts WHERE id=?", (aid,)
            ).fetchone()
            hosting_account = c.execute(
                """SELECT state, review_reason, reviewed_by
                     FROM hosting_accounts WHERE aid=?""",
                (aid,),
            ).fetchone()
            transitions = [
                tuple(row)
                for row in c.execute(
                    """SELECT from_state,to_state,actor,reason
                         FROM hosting_transitions WHERE aid=? ORDER BY id""",
                    (aid,),
                )
            ]
            decision = c.execute(
                "SELECT uid, aid, app, name, reason FROM hosting_decisions WHERE aid=?",
                (aid,),
            ).fetchone()
            notice = c.execute(
                """SELECT title, body FROM notices
                    WHERE recipient=? AND kind='hosting' ORDER BY id DESC LIMIT 1""",
                (self.owner["id"],),
            ).fetchone()
            group_count = c.execute(
                "SELECT count(*) FROM account_group_members WHERE account_id=?", (aid,)
            ).fetchone()[0]
        self.assertIsNotNone(account)
        self.assertIsNone(account["pending_by"])
        self.assertEqual(hosting_account["state"], "rejected")
        self.assertEqual(hosting_account["review_reason"], "资料不完整")
        self.assertEqual(hosting_account["reviewed_by"], self.admin["id"])
        self.assertEqual(transitions, [
            ("draft", "pending", "2", None),
            ("pending", "rejected", "1", "资料不完整"),
        ])
        self.assertEqual(
            (decision["uid"], decision["aid"], decision["app"], decision["name"], decision["reason"]),
            (self.owner["id"], aid, "workbuddy", "hosted-reject", "资料不完整"),
        )
        self.assertIn("驳回", notice["title"])
        self.assertIn("资料不完整", notice["body"])
        self.assertEqual(group_count, 0)
        self.assertEqual(self._ledger_rows(aid), [])

        overview = self._get("/api/hosting", self.owner).json()["accounts"]
        row = next(item for item in overview if item["aid"] == aid)
        self.assertEqual((row["state"], row["state_label"]), ("rejected", "已驳回"))

    def test_budget_exhausted_rejects_without_upstream_charge_or_ledger(self):
        aid = self._approved_account("hosted-budget")
        # 512 output-token estimate at this rate exceeds the 40 OD daily budget.
        gateway_db.upsert_model_price_override(
            "deepseek-flash", {"input_per_m": 100000, "output_per_m": 100000}
        )
        _, raw = self._configure_gateway(aid)
        upstream_calls = []
        res = self._call_gateway(raw, upstream_calls=upstream_calls)
        self.assertEqual(res.status_code, 503, res.text)
        self.assertEqual(upstream_calls, [])
        self.assertAlmostEqual(self._balance(self.consumer["id"]), 100.0, places=8)
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.0, places=8)
        self.assertEqual(self._ledger_rows(aid), [])
        self.assertEqual(self._active_hold_counts(), {
            "gateway_charge_holds": 0,
            "hosting_budget_holds": 0,
            "pending_hosting_requests": 0,
        })
        with db.db() as c:
            usage_rows = [dict(row) for row in c.execute(
                "SELECT status_code, cost_od, account_id, error FROM gateway_usage_logs"
            )]
            daily_count = c.execute(
                "SELECT count(*) FROM hosting_daily_usage WHERE aid=?", (aid,)
            ).fetchone()[0]
            request_count = c.execute(
                "SELECT count(*) FROM hosting_requests WHERE aid=?", (aid,)
            ).fetchone()[0]
        self.assertEqual(daily_count, 0)
        self.assertEqual(request_count, 0)
        self.assertEqual(len(usage_rows), 1)
        self.assertEqual(usage_rows[0]["status_code"], 503)
        self.assertEqual(usage_rows[0]["cost_od"], 0.0)
        self.assertEqual(usage_rows[0]["account_id"], aid)
        self.assertIn("超出日预算", usage_rows[0]["error"])

    def test_duplicate_request_id_and_finish_do_not_split_twice(self):
        aid = self._approved_account("hosted-dup")
        key, raw = self._configure_gateway(aid)
        res = self._call_gateway(raw)
        self.assertEqual(res.status_code, 200, res.text)
        rows = self._ledger_rows(aid)
        self.assertEqual(len(rows), 1)
        with db.db() as c:
            usage = dict(c.execute("SELECT * FROM gateway_usage_logs").fetchone())
            request_row = dict(c.execute("SELECT * FROM hosting_requests").fetchone())
        self.assertAlmostEqual(self._balance(self.consumer["id"]), 99.0, places=8)
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.0, places=8)

        duplicate_id = gateway_db.record_usage(
            request_id=usage["request_id"],
            key_id=key["id"],
            user_id=self.consumer["id"],
            group_id=self.gid,
            account_id=aid,
            protocol="openai",
            model="deepseek-flash",
            prompt_tokens=5000,
            completion_tokens=5000,
            cost_od=99.0,
            status_code=200,
        )
        self.assertEqual(duplicate_id, usage["id"])
        self.assertEqual(len(self._ledger_rows(aid)), 1)
        self.assertAlmostEqual(self._balance(self.consumer["id"]), 99.0, places=8)
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.0, places=8)
        with db.db() as c:
            self.assertEqual(
                c.execute("SELECT count(*) FROM gateway_usage_logs").fetchone()[0], 1
            )
            self.assertEqual(
                c.execute("SELECT count(*) FROM hosting_requests").fetchone()[0], 1
            )

        split = (request_row["owner"], request_row["income"], request_row["commission"])
        archive = {"username": "consumer", "group_name": "e2e-group"}
        with db.db() as c:
            sharing.finish(
                c,
                request_row["rid"],
                usage["id"],
                request_row["created_at"],
                split,
                request_row["charge"],
                archive,
            )
        self.assertEqual(len(self._ledger_rows(aid)), 1)
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.0, places=8)

        available_dt = self._available_dt(rows[0])
        self.assertEqual(scheduler._mature_pending(now=available_dt), 1)
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.95, places=8)
        with db.db() as c:
            sharing.finish(
                c,
                request_row["rid"],
                usage["id"],
                request_row["created_at"],
                split,
                request_row["charge"],
                archive,
            )
        self.assertEqual(len(self._ledger_rows(aid)), 1)
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.95, places=8)
        self.assertEqual(
            scheduler._mature_pending(now=available_dt + timedelta(days=1)), 0
        )

    def test_pending_refund_voids_without_balance_change_and_blocks_maturity(self):
        aid = self._approved_account("hosted-pending-refund")
        _, raw = self._configure_gateway(aid)
        res = self._call_gateway(raw)
        self.assertEqual(res.status_code, 200, res.text)
        rows = self._ledger_rows(aid)
        self.assertEqual(len(rows), 1)
        earn = rows[0]
        self.assertEqual(earn["state"], "pending")
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.0, places=8)

        res = self._post(
            f"/api/hosting/ledger/{earn['id']}/refund",
            {"reason": "待结算冲正"},
            self.admin,
        )
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertFalse(data["already_refunded"])
        self.assertEqual(data["original_state"], "pending")
        self.assertEqual(data["state"], "voided")
        self.assertEqual(data["refund_state"], "voided")
        self.assertAlmostEqual(data["balance_before"], 1.0, places=8)
        self.assertAlmostEqual(data["balance_after"], 1.0, places=8)
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.0, places=8)

        rows = self._ledger_rows(aid)
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0]["kind"], rows[0]["state"]), ("earn", "voided"))
        self.assertEqual((rows[1]["kind"], rows[1]["state"]), ("refund", "voided"))
        self.assertAlmostEqual(rows[1]["income_od"], -0.95, places=8)
        self.assertAlmostEqual(rows[1]["fee_od"], -0.05, places=8)

        again = self._post(
            f"/api/hosting/ledger/{earn['id']}/refund",
            {"reason": "待结算冲正"},
            self.admin,
        )
        self.assertEqual(again.status_code, 200, again.text)
        self.assertTrue(again.json()["already_refunded"])
        self.assertEqual(again.json()["refund_id"], data["refund_id"])
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.0, places=8)
        self.assertEqual(len(self._ledger_rows(aid)), 2)

        available_dt = self._available_dt(earn)
        self.assertEqual(scheduler._mature_pending(now=available_dt), 0)
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.0, places=8)
        self.assertEqual(
            [(row["kind"], row["state"]) for row in self._ledger_rows(aid)],
            [("earn", "voided"), ("refund", "voided")],
        )

        payload = self._earnings(self.owner)
        self.assertEqual(payload["summary"], {
            "pending_od": 0.0,
            "available_od": 0.0,
            "total_income_od": 0.0,
            "total_fee_od": 0.0,
            "entries": 2,
        })
        self.assertEqual(payload["daily"], [])
        self.assertEqual(
            [(item["kind"], item["state"]) for item in payload["entries"]],
            [("refund", "voided"), ("earn", "voided")],
        )
        admin_payload = self._admin_earnings()
        self.assertEqual(admin_payload["summary"], payload["summary"])
        self.assertEqual(len(admin_payload["refunds"]), 1)
        self.assertEqual(admin_payload["refunds"][0]["state"], "voided")
        self.assertEqual(admin_payload["refunds"][0]["original_state"], "pending")
        self.assertAlmostEqual(
            admin_payload["refunds"][0]["refunded_od"], 0.95, places=8
        )

    def test_zero_settlement_hours_credits_immediately_once(self):
        sharing.save(
            dict(apps=["workbuddy"], fee=5, limit=0, settlement_hours=0), self.admin
        )
        aid = self._approved_account("hosted-zero")
        _, raw = self._configure_gateway(aid)
        res = self._call_gateway(raw)
        self.assertEqual(res.status_code, 200, res.text)
        rows = self._ledger_rows(aid)
        self.assertEqual(len(rows), 1)
        earn = rows[0]
        self.assertEqual(earn["state"], "available")
        self.assertEqual(earn["available_at"], earn["created_at"])
        self.assertAlmostEqual(earn["income_od"], 0.95, places=8)
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.95, places=8)
        self.assertAlmostEqual(self._balance(self.consumer["id"]), 99.0, places=8)

        with db.db() as c:
            titles = [
                row[0]
                for row in c.execute(
                    "SELECT title FROM notices WHERE recipient=? AND kind='hosting'",
                    (self.owner["id"],),
                )
            ]
        self.assertFalse(any("待结算" in title for title in titles))
        self.assertEqual(
            scheduler._mature_pending(now=self._available_dt(earn)), 0
        )
        self.assertAlmostEqual(self._balance(self.owner["id"]), 1.95, places=8)
        payload = self._earnings(self.owner)
        self.assertEqual(payload["summary"], {
            "pending_od": 0.0,
            "available_od": 0.95,
            "total_income_od": 0.95,
            "total_fee_od": 0.05,
            "entries": 1,
        })
        self.assertEqual(payload["daily"][0]["income_od"], 0.95)

    def test_self_use_requires_switch_and_follows_pending_income_semantics(self):
        aid = self._approved_account("hosted-self")
        with db.db() as c:
            c.execute(
                "UPDATE users SET balance_od=100 WHERE id=?", (self.owner["id"],)
            )
        _, raw = self._configure_gateway(aid, user_id=self.owner["id"])

        upstream_calls = []
        blocked = self._call_gateway(raw, upstream_calls=upstream_calls)
        self.assertEqual(blocked.status_code, 503, blocked.text)
        self.assertEqual(upstream_calls, [])
        self.assertAlmostEqual(self._balance(self.owner["id"]), 100.0, places=8)
        self.assertEqual(self._ledger_rows(aid), [])

        res = self._post(
            "/api/hosting/action",
            {"action": "own", "allowed": True},
            self.owner,
        )
        self.assertEqual(res.status_code, 200, res.text)
        with db.db() as c:
            self.assertEqual(
                c.execute(
                    "SELECT allowed FROM hosting_self WHERE uid=?", (self.owner["id"],)
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                c.execute(
                    "SELECT allow_self_use FROM hosting_accounts WHERE aid=?", (aid,)
                ).fetchone()[0],
                1,
            )

        upstream_calls = []
        res = self._call_gateway(raw, upstream_calls=upstream_calls)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(upstream_calls, [(aid, "deepseek-v4.1-flash")])
        self.assertAlmostEqual(self._balance(self.owner["id"]), 99.0, places=8)
        rows = self._ledger_rows(aid)
        self.assertEqual(len(rows), 1)
        earn = rows[0]
        self.assertEqual((earn["kind"], earn["state"]), ("earn", "pending"))
        self.assertEqual(earn["owner"], self.owner["id"])
        self.assertAlmostEqual(earn["income_od"], 0.95, places=8)
        self.assertEqual(
            earn["available_at"],
            (
                datetime.strptime(earn["created_at"], "%Y-%m-%d %H:%M:%S")
                + timedelta(hours=24)
            ).strftime("%Y-%m-%d %H:%M:%S"),
        )
        self.assertEqual(scheduler._mature_pending(now=self._available_dt(earn)), 1)
        self.assertAlmostEqual(self._balance(self.owner["id"]), 99.95, places=8)
        payload = self._earnings(self.owner)
        self.assertEqual(payload["summary"], {
            "pending_od": 0.0,
            "available_od": 0.95,
            "total_income_od": 0.95,
            "total_fee_od": 0.05,
            "entries": 1,
        })


if __name__ == "__main__":
    unittest.main()
