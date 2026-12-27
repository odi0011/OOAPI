"""Convergence tests for the unified review decision core."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, notices, platform_db, sharing


class ReviewConvergenceTests(unittest.TestCase):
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
        sharing.save(
            dict(apps=["workbuddy", "zcode", "agentrouter"], fee=5, limit=0),
            self.admin,
        )

    def startPatch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _post(self, body, user):
        self.user = user
        return self.client.post("/api/hosting/action", json=body)

    def _draft(self, name, app="workbuddy", owner_id=2):
        owner = {1: self.admin, 2: self.owner, 3: self.other}[owner_id]
        with db.db() as c:
            return db.create_account(
                app, name, {}, {"uid": f"uid-{name}"}, applicant=dict(owner)
            )

    def _pending(self, name, app="workbuddy", owner_id=2):
        aid = self._draft(name, app, owner_id)
        with db.db() as c:
            c.execute("UPDATE hosting SET percent=40,total=100 WHERE aid=?", (aid,))
            c.execute("DELETE FROM hosting_drafts WHERE aid=?", (aid,))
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

    def _state(self, aid):
        with db.db() as c:
            row = c.execute("SELECT state FROM hosting_accounts WHERE aid=?", (aid,)).fetchone()
            return row[0] if row else None

    def _snapshot(self, aid):
        with db.db() as c:
            pending = c.execute("SELECT pending_by FROM accounts WHERE id=?", (aid,)).fetchone()[0]
            hosting = c.execute("SELECT percent FROM hosting WHERE aid=?", (aid,)).fetchone()
            decisions = [
                (r["uid"], r["app"], r["reason"])
                for r in c.execute(
                    "SELECT uid,app,reason FROM hosting_decisions WHERE aid=? ORDER BY rowid", (aid,)
                )
            ]
            notices_rows = [
                tuple(r)
                for r in c.execute(
                    "SELECT recipient,kind,title,body FROM notices "
                    "WHERE recipient=? AND kind='hosting' AND instr(body,?)>0 ORDER BY id",
                    (self.owner["id"], f"#{aid} "),
                )
            ]
            transitions = [
                tuple(r)
                for r in c.execute(
                    "SELECT from_state,to_state,actor,reason FROM hosting_transitions "
                    "WHERE aid=? ORDER BY id",
                    (aid,),
                )
            ]
            groups = [
                r[0]
                for r in c.execute(
                    "SELECT group_id FROM account_group_members WHERE account_id=? ORDER BY group_id",
                    (aid,),
                )
            ]
            audit_actions = [
                r[0]
                for r in c.execute(
                    "SELECT action FROM audit_logs WHERE target_type='account' AND target_id=? ORDER BY id",
                    (str(aid),),
                )
            ]
        return {
            "pending": pending,
            "percent": hosting[0] if hosting else None,
            "decisions": decisions,
            "notice_titles": [row[2] for row in notices_rows],
            "notice_bodies": [row[3].replace(f"#{aid}", "#ID") for row in notices_rows],
            "transitions": transitions,
            "groups": groups,
            "audit_actions": audit_actions,
            "state": self._state(aid),
        }

    def test_unified_approve_without_hosting_row_auto_groups(self):
        member = self._platform_account("approve-seed", "workbuddy")
        gid = self._group("auto-group")
        self._member(gid, member)
        aid = self._pending("no-hosting-approve")
        with db.db() as c:
            c.execute("DELETE FROM hosting WHERE aid=?", (aid,))
            self.assertIsNone(c.execute("SELECT 1 FROM hosting WHERE aid=?", (aid,)).fetchone())

        res = self._post(dict(action="approve", ids=[aid]), self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json(), {"ok": True})
        self.assertIsNone(self._account(aid)["pending_by"])
        with db.db() as c:
            groups = [
                r[0]
                for r in c.execute(
                    "SELECT group_id FROM account_group_members WHERE account_id=?", (aid,)
                )
            ]
            self.assertEqual(groups, [gid])
            self.assertEqual(
                c.execute(
                    "SELECT count(*) FROM audit_logs WHERE action='account.approve' AND target_id=?",
                    (str(aid),),
                ).fetchone()[0],
                1,
            )
        self.assertEqual(self._state(aid), "active")

    def test_unified_reject_requires_reason(self):
        aid = self._pending("reject-reason")
        for bad in (None, "", "   ", "x" * 501, 123):
            body = dict(action="reject", ids=[aid])
            if bad is not None:
                body["reason"] = bad
            res = self._post(body, self.admin)
            self.assertEqual(res.status_code, 422, (bad, res.text))
            self.assertEqual(res.json()["detail"], "请填写驳回理由")
        with db.db() as c:
            self.assertEqual(
                c.execute("SELECT pending_by FROM accounts WHERE id=?", (aid,)).fetchone()[0],
                self.owner["id"],
            )
            self.assertEqual(
                c.execute("SELECT percent FROM hosting WHERE aid=?", (aid,)).fetchone()[0], 40
            )
            self.assertEqual(
                c.execute("SELECT count(*) FROM hosting_decisions WHERE aid=?", (aid,)).fetchone()[0],
                0,
            )
            self.assertEqual(
                c.execute(
                    "SELECT count(*) FROM notices WHERE recipient=? AND kind='hosting'",
                    (self.owner["id"],),
                ).fetchone()[0],
                0,
            )

    def test_legacy_and_unified_approve_match(self):
        member = self._platform_account("approve-consistency-seed", "workbuddy")
        gid = self._group("approve-consistency-group")
        self._member(gid, member)
        unified = self._pending("approve-unified")
        legacy = self._pending("approve-legacy")

        res = self._post(dict(action="approve", ids=[unified]), self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        self.user = self.admin
        res = self.client.post(f"/api/accounts/{legacy}/approve")
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json(), {"ok": True})
        self.assertEqual(self._snapshot(unified), self._snapshot(legacy))

    def test_legacy_and_unified_reject_match(self):
        unified = self._pending("reject-unified")
        legacy = self._pending("reject-legacy")

        res = self._post(dict(action="reject", ids=[unified], reason="资料不全"), self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        self.user = self.admin
        res = self.client.post(f"/api/accounts/{legacy}/reject", json={"reason": "资料不全"})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json(), {"ok": True})
        self.assertEqual(self._snapshot(unified), self._snapshot(legacy))

    def test_non_superadmin_forbidden(self):
        aid = self._pending("forbidden-review")
        self.assertEqual(
            self._post(dict(action="approve", ids=[aid]), self.owner).status_code, 403
        )
        self.assertEqual(
            self._post(dict(action="reject", ids=[aid], reason="无权"), self.owner).status_code,
            403,
        )
        self.assertEqual(
            self._post(dict(action="reject", ids=[aid], reason="无权"), self.other).status_code,
            403,
        )
        self.assertEqual(self._account(aid)["pending_by"], self.owner["id"])
        self.assertEqual(self._state(aid), "pending")
        self.user = self.owner
        self.assertEqual(self.client.post(f"/api/accounts/{aid}/approve").status_code, 403)
        self.assertEqual(
            self.client.post(f"/api/accounts/{aid}/reject", json={"reason": "无权"}).status_code,
            403,
        )

    def test_non_pending_conflict(self):
        aid = self._pending("already-reviewed")
        self.assertEqual(
            self._post(dict(action="approve", ids=[aid]), self.admin).status_code, 200
        )
        self.assertEqual(
            self._post(dict(action="approve", ids=[aid]), self.admin).status_code, 409
        )
        self.assertEqual(
            self._post(dict(action="reject", ids=[aid], reason="已处理"), self.admin).status_code,
            409,
        )
        self.user = self.admin
        self.assertEqual(self.client.post(f"/api/accounts/{aid}/approve").status_code, 409)
        self.assertEqual(
            self.client.post(f"/api/accounts/{aid}/reject", json={"reason": "已处理"}).status_code,
            409,
        )

        plain = self._platform_account("plain-account", "agentrouter")
        with db.db() as c:
            c.execute("DELETE FROM hosting WHERE aid=?", (plain,))
        self.assertEqual(
            self._post(dict(action="approve", ids=[plain]), self.admin).status_code, 409
        )
        self.assertEqual(
            self._post(
                dict(action="reject", ids=[plain], reason="不在审核"), self.admin
            ).status_code,
            409,
        )


if __name__ == "__main__":
    unittest.main()
