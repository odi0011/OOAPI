"""Hosting review flow tests for /api/hosting/action (T6).

Covers reason-required rejection without delete, withdraw without delete,
automatic default-group assignment on approval, and best-effort state sync
into the redesigned ``hosting_accounts`` table.
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, notices, platform_db, sharing
from app.hosting import state as hosting_state


class HostingReviewFlowTests(unittest.TestCase):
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
        self.other = dict(id=3, username="other", role="viewer", permissions=["accounts:read"])
        with db.db() as c:
            for user in (self.admin, self.owner, self.other):
                c.execute(
                    "INSERT INTO users(id,username,role,password_hash,created_at,updated_at) "
                    "VALUES(?,?,?,'','','')",
                    (user["id"], user["username"], user["role"]),
                )
        self.user = self.admin
        self.startPatch(patch.dict(main.app.dependency_overrides, {
            auth.get_current_user: lambda: self.user,
        }))
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        sharing.save(dict(apps=["workbuddy", "zcode", "agentrouter"], fee=5, limit=0), self.admin)

    def startPatch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _post(self, body, user):
        self.user = user
        return self.client.post("/api/hosting/action", json=body)

    def _owner(self, owner_id):
        return {1: self.admin, 2: self.owner, 3: self.other}[owner_id]

    def _draft(self, name, app="workbuddy", owner_id=2):
        with db.db() as c:
            return db.create_account(
                app, name, {}, {"uid": f"uid-{name}"}, applicant=dict(self._owner(owner_id))
            )

    def _pending(self, name, app="workbuddy", owner_id=2, *, new_state=True):
        aid = self._draft(name, app, owner_id)
        with db.db() as c:
            c.execute("UPDATE hosting SET percent=40,total=100 WHERE aid=?", (aid,))
            c.execute("DELETE FROM hosting_drafts WHERE aid=?", (aid,))
            if new_state:
                c.execute(
                    "INSERT INTO hosting_accounts(aid,owner,state) VALUES(?,?,?) "
                    "ON CONFLICT(aid) DO UPDATE SET owner=excluded.owner, state=excluded.state",
                    (aid, owner_id, "pending"),
                )
        return aid

    def _platform_account(self, name, app="workbuddy"):
        with db.db() as c:
            return db.create_account(app, name, {}, {"uid": f"uid-{name}"})

    def _group(self, name, enabled=1):
        with db.db() as c:
            cur = c.execute(
                "INSERT INTO account_groups(name,enabled,created_at,updated_at) VALUES(?,?,?,?)",
                (name, enabled, "", ""),
            )
            return cur.lastrowid

    def _member(self, gid, aid):
        with db.db() as c:
            c.execute(
                "INSERT OR IGNORE INTO account_group_members(group_id,account_id) VALUES(?,?)",
                (gid, aid),
            )

    def _account(self, aid):
        with db.db() as c:
            return c.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()

    def _hosting(self, aid):
        with db.db() as c:
            return c.execute("SELECT * FROM hosting WHERE aid=?", (aid,)).fetchone()

    def _state(self, aid):
        with db.db() as c:
            row = c.execute("SELECT state FROM hosting_accounts WHERE aid=?", (aid,)).fetchone()
            return row[0] if row else None

    def _transitions(self, aid):
        with db.db() as c:
            return [tuple(r) for r in c.execute(
                """SELECT from_state,to_state,actor,reason FROM hosting_transitions
                   WHERE aid=? ORDER BY id""",
                (aid,),
            )]

    def test_reject_requires_reason_and_keeps_account(self):
        aid = self._pending("reject-missing-reason")
        for bad in (None, "", "   ", "x" * 501, 123):
            body = dict(action="reject", ids=[aid])
            if bad is not None:
                body["reason"] = bad
            res = self._post(body, self.admin)
            self.assertEqual(res.status_code, 422, (bad, res.text))
            self.assertEqual(res.json()["detail"], "请填写驳回理由")
        self.assertIsNotNone(self._account(aid))
        self.assertEqual(self._account(aid)["pending_by"], self.owner["id"])
        self.assertEqual(self._state(aid), "pending")
        with db.db() as c:
            self.assertEqual(
                c.execute("SELECT count(*) FROM hosting_decisions WHERE aid=?", (aid,)).fetchone()[0],
                0,
            )
            self.assertEqual(
                c.execute("SELECT count(*) FROM notices WHERE recipient=? AND kind='hosting'",
                          (self.owner["id"],)).fetchone()[0],
                0,
            )

    def test_reject_with_reason_keeps_account_and_notifies_owner(self):
        aid = self._pending("reject-with-reason")
        res = self._post(
            dict(action="reject", ids=[aid], reason="  资料不完整  "), self.admin
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json(), {"ok": True})
        account = self._account(aid)
        self.assertIsNotNone(account)
        self.assertIsNone(account["pending_by"])
        hosting = self._hosting(aid)
        self.assertIsNotNone(hosting)
        self.assertEqual(hosting["shared"], 1)
        self.assertEqual(hosting["percent"], 0)
        with db.db() as c:
            decision = c.execute(
                "SELECT uid,aid,app,name,reason FROM hosting_decisions WHERE aid=?", (aid,)
            ).fetchone()
            self.assertEqual(decision["uid"], self.owner["id"])
            self.assertEqual(decision["app"], "workbuddy")
            self.assertEqual(decision["reason"], "资料不完整")
            notice = c.execute(
                "SELECT kind,title,body FROM notices WHERE recipient=? AND kind='hosting'",
                (self.owner["id"],),
            ).fetchone()
            self.assertIsNotNone(notice)
            self.assertIn("驳回", notice["title"])
            self.assertIn("资料不完整", notice["body"])
        self.assertEqual(self._state(aid), "rejected")
        self.assertEqual(
            self._transitions(aid),
            [("pending", "rejected", str(self.admin["id"]), "资料不完整")],
        )

    def test_withdraw_keeps_account_and_removes_group_and_draft(self):
        aid = self._draft("withdraw-draft")
        gid = self._group("withdraw-group")
        self._member(gid, aid)
        with db.db() as c:
            c.execute("UPDATE hosting SET percent=40,total=100 WHERE aid=?", (aid,))
            c.execute("INSERT OR IGNORE INTO hosting_accounts(aid,owner,state) VALUES(?,?,?)",
                      (aid, self.owner["id"], "draft"))
        res = self._post(dict(action="withdraw", ids=[aid]), self.owner)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json(), {"ok": True})
        account = self._account(aid)
        self.assertIsNotNone(account)
        self.assertIsNone(account["pending_by"])
        hosting = self._hosting(aid)
        self.assertEqual(hosting["shared"], 1)
        self.assertEqual(hosting["percent"], 0)
        self.assertEqual(hosting["paused"], 1)
        with db.db() as c:
            self.assertEqual(
                c.execute("SELECT count(*) FROM hosting_drafts WHERE aid=?", (aid,)).fetchone()[0],
                0,
            )
            self.assertEqual(
                c.execute("SELECT count(*) FROM account_group_members WHERE account_id=?",
                          (aid,)).fetchone()[0],
                0,
            )
            self.assertEqual(
                c.execute("SELECT count(*) FROM notices WHERE recipient=? AND kind='hosting'",
                          (self.owner["id"],)).fetchone()[0],
                0,
            )
        self.assertEqual(self._state(aid), "withdrawn")

    def test_delete_still_deletes_account(self):
        aid = self._pending("delete-me")
        res = self._post(dict(action="delete", ids=[aid]), self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json(), {"ok": True})
        self.assertIsNone(self._account(aid))
        self.assertIsNone(self._hosting(aid))

    def test_approve_auto_assigns_best_enabled_group_or_leaves_ungrouped(self):
        members = [self._platform_account(f"wb-{i}", "workbuddy") for i in range(5)]
        zcode_member = self._platform_account("zc-0", "zcode")
        disabled = self._group("disabled-group", enabled=0)
        small = self._group("small-group", enabled=1)
        best = self._group("best-group", enabled=1)
        tied = self._group("tied-group", enabled=1)
        for aid in members:
            self._member(disabled, aid)
        self._member(small, members[0])
        for aid in members[1:4]:
            self._member(best, aid)
        for aid in (members[0], members[1], members[4]):
            self._member(tied, aid)
        self._member(tied, zcode_member)

        aid = self._pending("approve-auto-group", "workbuddy")
        res = self._post(dict(action="approve", ids=[aid]), self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json(), {"ok": True})
        self.assertIsNone(self._account(aid)["pending_by"])
        with db.db() as c:
            groups = [r[0] for r in c.execute(
                "SELECT group_id FROM account_group_members WHERE account_id=?", (aid,)
            )]
        self.assertEqual(groups, [best])
        self.assertEqual(self._state(aid), "active")

        ungrouped = self._pending("approve-no-group", "agentrouter")
        res = self._post(dict(action="approve", ids=[ungrouped]), self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self._state(ungrouped), "active")
        with db.db() as c:
            self.assertEqual(
                c.execute("SELECT count(*) FROM account_group_members WHERE account_id=?",
                          (ungrouped,)).fetchone()[0],
                0,
            )

    def test_approve_already_grouped_does_not_add_another_group(self):
        existing = self._group("existing-group", enabled=1)
        bigger = self._group("bigger-group", enabled=1)
        members = [self._platform_account(f"wb-more-{i}", "workbuddy") for i in range(2)]
        for aid in members:
            self._member(bigger, aid)
        aid = self._pending("approve-already-grouped")
        self._member(existing, aid)
        res = self._post(dict(action="approve", ids=[aid]), self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        with db.db() as c:
            groups = {r[0] for r in c.execute(
                "SELECT group_id FROM account_group_members WHERE account_id=?", (aid,)
            )}
        self.assertEqual(groups, {existing})
        self.assertEqual(self._state(aid), "active")

    def test_new_state_sync_for_approve_reject_and_withdraw(self):
        approved = self._pending("sync-approve")
        self.assertEqual(self._post(dict(action="approve", ids=[approved]), self.admin).status_code, 200)
        self.assertEqual(self._state(approved), "active")
        self.assertEqual(
            self._transitions(approved),
            [("pending", "active", str(self.admin["id"]), None)],
        )

        rejected = self._pending("sync-reject")
        self.assertEqual(self._post(
            dict(action="reject", ids=[rejected], reason="材料过期"), self.admin
        ).status_code, 200)
        self.assertEqual(self._state(rejected), "rejected")
        self.assertEqual(
            self._transitions(rejected),
            [("pending", "rejected", str(self.admin["id"]), "材料过期")],
        )

        withdrawn = self._pending("sync-withdraw")
        self.assertEqual(self._post(dict(action="approve", ids=[withdrawn]), self.admin).status_code, 200)
        self.assertEqual(self._post(dict(action="withdraw", ids=[withdrawn]), self.owner).status_code, 200)
        self.assertEqual(self._state(withdrawn), "withdrawn")
        self.assertEqual(
            self._transitions(withdrawn),
            [
                ("pending", "active", str(self.admin["id"]), None),
                ("active", "withdrawn", str(self.owner["id"]), None),
            ],
        )

    def test_pause_resume_state_sync_and_admin_stopped_semantics(self):
        aid = self._pending("pause-resume")
        self.assertEqual(self._post(dict(action="approve", ids=[aid]), self.admin).status_code, 200)
        self.assertEqual(self._post(dict(action="pause", ids=[aid]), self.owner).status_code, 200)
        self.assertEqual(self._state(aid), "paused")
        self.assertEqual(self._hosting(aid)["paused"], 1)
        self.assertEqual(
            self._transitions(aid)[-1],
            ("active", "paused", str(self.owner["id"]), None),
        )
        self.assertEqual(self._post(dict(action="resume", ids=[aid]), self.owner).status_code, 200)
        self.assertEqual(self._state(aid), "active")
        self.assertEqual(self._hosting(aid)["paused"], 0)
        self.assertEqual(
            self._transitions(aid)[-1],
            ("paused", "active", str(self.owner["id"]), None),
        )

        self.assertEqual(self._post(dict(action="pause", ids=[aid]), self.admin).status_code, 200)
        self.assertEqual(self._hosting(aid)["stopped"], 1)
        self.assertEqual(self._state(aid), "active")
        self.assertEqual(self._post(dict(action="resume", ids=[aid]), self.admin).status_code, 200)
        self.assertEqual(self._hosting(aid)["stopped"], 0)
        self.assertEqual(self._state(aid), "active")

    def test_admin_withdraw_records_actual_actor(self):
        aid = self._pending("admin-withdraw")
        self.assertEqual(self._post(dict(action="approve", ids=[aid]), self.admin).status_code, 200)
        res = self._post(dict(action="withdraw", ids=[aid]), self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIsNotNone(self._account(aid))
        hosting = self._hosting(aid)
        self.assertEqual(hosting["shared"], 1)
        self.assertEqual(hosting["percent"], 0)
        self.assertEqual(hosting["paused"], 1)
        self.assertEqual(self._state(aid), "withdrawn")
        self.assertEqual(self._transitions(aid)[-1], ("active", "withdrawn", str(self.admin["id"]), None))
        platform = self._platform_account("platform")
        self.assertEqual(self._post(dict(action="withdraw", ids=[platform]), self.admin).status_code, 409)
        self.assertFalse(self._hosting(platform)["shared"])

    def test_state_sync_failure_rolls_back_review(self):
        aid = self._pending("sync-failure")
        with patch.object(
            hosting_state, "transition", side_effect=hosting_state.HostingStateError("boom")
        ):
            res = self._post(dict(action="reject", ids=[aid], reason="无法同步"), self.admin)
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(self._account(aid)["pending_by"], self.owner["id"])
        self.assertEqual(self._hosting(aid)["percent"], 40)
        self.assertEqual(self._state(aid), "pending")
        self.assertEqual(self._transitions(aid), [])
        with db.db() as c:
            self.assertIsNone(c.execute("SELECT 1 FROM hosting_decisions WHERE aid=?", (aid,)).fetchone())
            self.assertFalse(c.execute("SELECT 1 FROM notices WHERE recipient=? AND kind='hosting'",
                                       (self.owner["id"],)).fetchone())

    def test_pending_withdrawal_cannot_be_approved_or_rebound(self):
        aid = self._pending("pending-withdraw")
        gid = self._group("members")
        other = self._platform_account("self-owned")
        self._member(gid, other)
        self._member(gid, aid)
        for _ in range(2):
            res = self._post(dict(action="withdraw", ids=[aid]), self.owner)
            self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self._state(aid), "withdrawn")
        self.assertEqual(len(self._transitions(aid)), 1)
        self.assertIsNone(self._account(aid)["pending_by"])
        self.assertEqual(self._post(dict(action="approve", ids=[aid]), self.admin).status_code, 409)
        self.assertFalse(db.review_account(aid, self.admin, True))
        self.assert_unassignable(gid, aid)
        self.assertEqual([m["account_id"] for m in gateway_db.get_group(gid)["members"]], [other])
        self.assertEqual(self._post(dict(action="reopen", ids=[aid]), self.owner).status_code, 200)
        self.assertEqual(self._state(aid), "draft")
        self.assert_unassignable(gid, aid)

    def assert_unassignable(self, gid, aid):
        with self.assertRaises(ValueError):
            gateway_db.update_group(gid, {"members": [{"account_id":aid}]})
        with self.assertRaises(ValueError):
            gateway_db.create_group({"name": "blocked", "members": [{"account_id":aid}]})
        self.assertEqual(self._post(dict(action="group", ids=[aid], gid=gid), self.admin).status_code, 409)
        for mode in ("add","replace","remove"):
            res = self.client.post("/api/hosting/batch", json=dict(kind="groups", mode=mode, ids=[aid], groups=[gid]))
            self.assertEqual(res.status_code, 200 if mode=="remove" else 409, res.text)

    def test_review_gate_blocks_rejected_and_stale_pending(self):
        aid = self._pending("pending-stale")
        gid = self._group("admission")
        self.assert_unassignable(gid, aid)
        with db.db() as c:
            c.execute("UPDATE accounts SET pending_by=NULL WHERE id=?", (aid,))
        self.assert_unassignable(gid, aid)
        rejected = self._pending("rejected")
        self._member(gid, rejected)
        self.assertEqual(self._post(dict(action="reject", ids=[rejected], reason="x"), self.admin).status_code, 200)
        self.assertEqual(gateway_db.get_group(gid)["members"], [])
        self.assertNotIn(rejected, [a["id"] for a in db.scheduling_accounts()])
        self.assert_unassignable(gid, rejected)
        for action in ("resume", "limits"):
            self.assertEqual(self._post(dict(action=action, ids=[rejected], percent=100), self.owner).status_code, 409)

    def test_admin_stop_survives_withdrawal_until_explicit_resume(self):
        aid = self._pending("stop-withdraw")
        self.assertEqual(self._post(dict(action="pause", ids=[aid]), self.admin).status_code, 200)
        self.assertEqual(self._post(dict(action="withdraw", ids=[aid]), self.owner).status_code, 200)
        self.assertEqual(self._post(dict(action="reopen", ids=[aid]), self.owner).status_code, 409)
        self.assertEqual(self._post(dict(action="resume", ids=[aid]), self.admin).status_code, 200)
        self.assertEqual(self._state(aid), "withdrawn")
        self.assertFalse(db.can_run_scheduled(aid))
        self.assertEqual(self._post(dict(action="reopen", ids=[aid]), self.owner).status_code, 200)

    def test_stale_draft_cannot_be_approved(self):
        aid = self._draft("broken-draft")
        with db.db() as c:
            c.execute("DELETE FROM hosting_drafts WHERE aid=?", (aid,))
        self.assertEqual(self._post(dict(action="approve", ids=[aid]), self.admin).status_code, 409)
        self.assertEqual(self._state(aid), "draft")
        self.assertEqual(self._account(aid)["pending_by"], self.owner["id"])

    def test_non_owner_withdraw_is_forbidden(self):
        aid = self._draft("other-draft")
        before = self._hosting(aid)
        res = self._post(dict(action="withdraw", ids=[aid]), self.other)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["detail"], "无权管理此账户")
        self.assertIsNotNone(self._account(aid))
        self.assertEqual(self._account(aid)["pending_by"], self.owner["id"])
        after = self._hosting(aid)
        self.assertEqual(after["percent"], before["percent"])
        self.assertEqual(after["paused"], before["paused"])
        with db.db() as c:
            self.assertEqual(
                c.execute("SELECT count(*) FROM hosting_drafts WHERE aid=?", (aid,)).fetchone()[0],
                1,
            )


if __name__ == "__main__":
    unittest.main()
