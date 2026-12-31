"""Exercise the real admission/approval routes against a temporary wallet database."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from app import auth, db, gateway_db, main, notices, platform_db, sharing


class HostingSubmission(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.startPatch(patch.multiple(db, DATA_DIR=root, DB_PATH=root/"panel.db"))
        db.init_db()
        notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.admin = dict(id=1, username="admin", role="superadmin")
        self.owner = dict(id=2, username="owner", role="viewer", permissions=["accounts:read"])
        self.other = dict(self.owner, id=3, username="other")
        self.user = self.owner
        with db.db() as c:
            for u in (self.admin,self.owner,self.other):
                c.execute("INSERT INTO users(id,username,role,password_hash,created_at,updated_at) VALUES(:id,:username,:role,'','','')",u)
            c.execute("INSERT INTO account_groups(id,name,created_at,updated_at) VALUES(1,'test','','')")
        self.startPatch(patch.dict(main.app.dependency_overrides,{auth.get_current_user:lambda:self.user}))
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        sharing.save(dict(apps=["workbuddy"],fee=5,limit=1,groups=[1]),self.admin)
        self.startPatch(patch.object(main.providers,"parse_credential",return_value=({"token":"demo-token"},{"uid":"demo"})))
        self.balance = self.startPatch(patch.object(main.providers,"read_balance",return_value={"credits_total":400,"private":"not-for-ui"}))
        self.startPatch(patch.object(main,"_balance_cache",{}))

    def startPatch(self,p):
        self.addCleanup(p.stop)
        return p.start()

    def create(self):
        body=dict(app="workbuddy",name="example",credential="test-credential")
        self.assertEqual(self.client.post("/api/accounts",json=body).status_code,403)
        res=self.client.post("/api/accounts",json=body,headers={"x-hosting-consent":"1",
              "x-hosting-group":"1","x-hosting-percent":"85","x-hosting-total":"1500"})
        self.assertEqual(res.status_code,200,res.text)
        return res.json()["account"]["id"]

    def create_with_identity(self,name,uid):
        with patch.object(main.providers,"parse_credential",
                          return_value=({"token":f"token-{uid}"},{"uid":uid})):
            return self.client.post(
                "/api/accounts",
                json=dict(app="workbuddy",name=name,credential=f"credential-{uid}"),
                headers={"x-hosting-consent":"1","x-hosting-group":"1",
                         "x-hosting-percent":"85","x-hosting-total":"1500"},
            )

    def test_lifecycle(self):
        aid=self.create()
        action="/api/hosting/action"
        quota=f"/api/hosting/{aid}/quota"
        submit=dict(ids=[aid],action="submit",fee=5,percent=40,total=9999,calls=7,gid=1)
        self.assertEqual(self.client.post(action,json=submit).status_code,409)
        self.assertEqual(sharing.overview(user=self.owner)["accounts"][0]["draft"],1)
        self.assertFalse(sharing.overview(manage=True,user=self.admin)["accounts"])
        self.assertFalse(db.list_accounts(reviewer=True))
        self.assertFalse(sharing.candidates([dict(account_id=aid)],3))
        self.user=self.admin
        self.assertEqual(self.client.post(f"/api/accounts/{aid}/approve").status_code,409)
        self.assertEqual(self.client.post(action,json=dict(action="approve",ids=[aid])).status_code,409)
        self.user=dict(self.owner,id=3)
        self.assertEqual(self.client.post(quota).status_code,404)
        self.assertEqual(self.client.post(action,json=submit).status_code,403)
        self.user=self.owner
        res=self.client.post(quota)
        self.assertEqual(res.json()["quota"],dict(kind="amount",amount=400,unit="积分"))
        self.assertNotIn("private",res.text)
        self.assertEqual(self.client.post(action,json=dict(submit,fee=8)).status_code,409)
        self.assertEqual(self.client.post(action,json=submit).status_code,200)
        self.assertEqual(self.client.post(action,json=submit).status_code,409)
        self.assertFalse(sharing.candidates([dict(account_id=aid)],3))
        items=sharing.overview(manage=True,user=self.admin)["accounts"]
        self.assertEqual(items[0]["limits"],dict(percent=40,total=400,calls=7,tokens=0,images=0))
        self.user=self.admin
        self.assertEqual(self.client.post(f"/api/accounts/{aid}/approve").status_code,200)
        with db.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM notices WHERE kind='hosting' AND recipient=1").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM account_group_members").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT count(*) FROM audit_logs WHERE action='account.submit'").fetchone()[0],1)
        self.assertEqual(self.client.post(action,json=dict(action="group",ids=[aid],gid=1)).status_code,200)
        self.assertTrue(sharing.candidates([dict(account_id=aid)],3))
        self.assertFalse(sharing.below_limit(items[0],dict(credits_total=240)))
        self.assertTrue(sharing.below_limit(items[0],dict(credits_total=241)))

    def test_abandon_and_retry(self):
        aid=self.create()
        self.assertEqual(self.client.post("/api/hosting/action",json=dict(action="withdraw",ids=[aid])).status_code,200)
        accounts=sharing.overview(user=self.owner)["accounts"]
        self.assertEqual([a["aid"] for a in accounts],[aid])
        self.assertEqual(accounts[0]["draft"],0)
        self.assertIsNone(accounts[0]["pending_by"])
        self.assertEqual(accounts[0]["paused"],1)
        self.assertEqual(accounts[0]["percent"],0)
        with db.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM hosting_drafts WHERE aid=?",(aid,)).fetchone()[0],0)
        # Withdraw keeps the account and its shared ownership, but withdrawn
        # accounts no longer occupy this owner's hosting limit of 1.
        with patch.object(main.providers,"parse_credential",return_value=({"token":"demo-token-2"},{"uid":"demo-2"})):
            res=self.client.post("/api/accounts",json=dict(app="workbuddy",name="example-2",credential="test-credential-2"),
                                 headers={"x-hosting-consent":"1","x-hosting-group":"1","x-hosting-percent":"85","x-hosting-total":"1500"})
            self.assertEqual(res.status_code,200,res.text)
            self.assertNotEqual(res.json()["account"]["id"],aid)

    def test_rejected_account_does_not_occupy_limit(self):
        aid=self.create()
        self.assertEqual(self.client.post(f"/api/hosting/{aid}/quota").status_code,200)
        self.assertEqual(self.client.post("/api/hosting/action",
                         json=dict(ids=[aid],action="submit",fee=5,percent=25)).status_code,200)
        self.user=self.admin
        self.assertEqual(self.client.post(f"/api/accounts/{aid}/reject",
                         json={"reason":"材料不全"}).status_code,200)
        self.user=self.owner
        with db.db() as c:
            self.assertEqual(c.execute("SELECT state FROM hosting_accounts WHERE aid=?",(aid,)).fetchone()[0],"rejected")
        res=self.create_with_identity("rejected-new","uid-rejected-new")
        self.assertEqual(res.status_code,200,res.text)
        self.assertNotEqual(res.json()["account"]["id"],aid)

    def test_pending_account_still_occupies_limit(self):
        aid=self.create()
        self.assertEqual(self.client.post(f"/api/hosting/{aid}/quota").status_code,200)
        self.assertEqual(self.client.post("/api/hosting/action",
                         json=dict(ids=[aid],action="submit",fee=5,percent=25)).status_code,200)
        with db.db() as c:
            self.assertEqual(c.execute("SELECT state FROM hosting_accounts WHERE aid=?",(aid,)).fetchone()[0],"pending")
        res=self.create_with_identity("pending-new","uid-pending-new")
        self.assertEqual(res.status_code,409,res.text)

    def test_active_account_still_occupies_limit(self):
        aid=self.create()
        self.assertEqual(self.client.post(f"/api/hosting/{aid}/quota").status_code,200)
        self.assertEqual(self.client.post("/api/hosting/action",
                         json=dict(ids=[aid],action="submit",fee=5,percent=25)).status_code,200)
        self.user=self.admin
        self.assertEqual(self.client.post(f"/api/accounts/{aid}/approve").status_code,200)
        self.user=self.owner
        with db.db() as c:
            self.assertEqual(c.execute("SELECT state FROM hosting_accounts WHERE aid=?",(aid,)).fetchone()[0],"active")
        res=self.create_with_identity("active-new","uid-active-new")
        self.assertEqual(res.status_code,409,res.text)

    def test_reopen_rejected_account_and_submit(self):
        aid=self.create()
        self.assertEqual(self.client.post(f"/api/hosting/{aid}/quota").status_code,200)
        self.assertEqual(self.client.post("/api/hosting/action",
                         json=dict(ids=[aid],action="submit",fee=5,percent=25)).status_code,200)
        self.user=self.admin
        self.assertEqual(self.client.post(f"/api/accounts/{aid}/reject",
                         json={"reason":"材料不全"}).status_code,200)
        self.user=self.owner
        res=self.client.post("/api/hosting/action",json=dict(ids=[aid],action="reopen"))
        self.assertEqual(res.status_code,200,res.text)
        with db.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM hosting_drafts WHERE aid=?",(aid,)).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT pending_by FROM accounts WHERE id=?",(aid,)).fetchone()[0],self.owner["id"])
            self.assertEqual(c.execute("SELECT state FROM hosting_accounts WHERE aid=?",(aid,)).fetchone()[0],"draft")
            self.assertEqual(tuple(c.execute(
                "SELECT paused,stopped,percent,shared FROM hosting WHERE aid=?",(aid,)).fetchone()),
                (0,0,0,1))
            transitions=[tuple(r) for r in c.execute(
                "SELECT from_state,to_state,actor,reason FROM hosting_transitions WHERE aid=? ORDER BY id",(aid,))]
            self.assertEqual(transitions,[
                ("draft","pending",str(self.owner["id"]),None),
                ("pending","rejected",str(self.admin["id"]),"材料不全"),
                ("rejected","draft",str(self.owner["id"]),None),
            ])
        self.assertEqual(self.client.post(f"/api/hosting/{aid}/quota").status_code,200)
        res=self.client.post("/api/hosting/action",json=dict(ids=[aid],action="submit",fee=5,percent=30))
        self.assertEqual(res.status_code,200,res.text)
        with db.db() as c:
            self.assertEqual(c.execute("SELECT state FROM hosting_accounts WHERE aid=?",(aid,)).fetchone()[0],"pending")
            self.assertEqual(c.execute("SELECT count(*) FROM hosting_drafts WHERE aid=?",(aid,)).fetchone()[0],0)
            self.assertEqual(c.execute("SELECT pending_by FROM accounts WHERE id=?",(aid,)).fetchone()[0],self.owner["id"])

    def test_reopen_withdrawn_account_and_submit(self):
        aid=self.create()
        self.assertEqual(self.client.post("/api/hosting/action",
                         json=dict(ids=[aid],action="withdraw")).status_code,200)
        res=self.client.post("/api/hosting/action",json=dict(ids=[aid],action="reopen"))
        self.assertEqual(res.status_code,200,res.text)
        with db.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM hosting_drafts WHERE aid=?",(aid,)).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT pending_by FROM accounts WHERE id=?",(aid,)).fetchone()[0],self.owner["id"])
            self.assertEqual(c.execute("SELECT state FROM hosting_accounts WHERE aid=?",(aid,)).fetchone()[0],"draft")
            self.assertEqual(c.execute("SELECT paused FROM hosting WHERE aid=?",(aid,)).fetchone()[0],0)
            transitions=[tuple(r) for r in c.execute(
                "SELECT from_state,to_state,actor,reason FROM hosting_transitions WHERE aid=? ORDER BY id",(aid,))]
            self.assertEqual(transitions,[
                ("draft","withdrawn",str(self.owner["id"]),None),
                ("withdrawn","draft",str(self.owner["id"]),None),
            ])
        self.assertEqual(self.client.post(f"/api/hosting/{aid}/quota").status_code,200)
        res=self.client.post("/api/hosting/action",json=dict(ids=[aid],action="submit",fee=5,percent=30))
        self.assertEqual(res.status_code,200,res.text)
        with db.db() as c:
            self.assertEqual(c.execute("SELECT state FROM hosting_accounts WHERE aid=?",(aid,)).fetchone()[0],"pending")

    def test_reopen_stopped_account_is_rejected(self):
        aid=self.create()
        self.assertEqual(self.client.post("/api/hosting/action",
                         json=dict(ids=[aid],action="withdraw")).status_code,200)
        with db.db() as c:
            c.execute("UPDATE hosting SET stopped=1 WHERE aid=?",(aid,))
        res=self.client.post("/api/hosting/action",json=dict(ids=[aid],action="reopen"))
        self.assertEqual(res.status_code,409,res.text)
        self.assertIn("停用",res.json()["detail"])
        with db.db() as c:
            self.assertEqual(c.execute("SELECT state FROM hosting_accounts WHERE aid=?",(aid,)).fetchone()[0],"withdrawn")
            self.assertEqual(c.execute("SELECT count(*) FROM hosting_drafts WHERE aid=?",(aid,)).fetchone()[0],0)
            self.assertIsNone(c.execute("SELECT pending_by FROM accounts WHERE id=?",(aid,)).fetchone()[0])
            self.assertEqual(tuple(c.execute(
                "SELECT paused,stopped FROM hosting WHERE aid=?",(aid,)).fetchone()),(1,1))

    def test_reopen_by_other_user_is_forbidden(self):
        aid=self.create()
        self.assertEqual(self.client.post("/api/hosting/action",
                         json=dict(ids=[aid],action="withdraw")).status_code,200)
        self.user=self.other
        res=self.client.post("/api/hosting/action",json=dict(ids=[aid],action="reopen"))
        self.assertEqual(res.status_code,403)
        self.assertEqual(res.json()["detail"],"无权管理此账户")
        with db.db() as c:
            self.assertEqual(c.execute("SELECT state FROM hosting_accounts WHERE aid=?",(aid,)).fetchone()[0],"withdrawn")
            self.assertEqual(c.execute("SELECT count(*) FROM hosting_drafts WHERE aid=?",(aid,)).fetchone()[0],0)
            self.assertIsNone(c.execute("SELECT pending_by FROM accounts WHERE id=?",(aid,)).fetchone()[0])

    def test_reopen_active_account_conflicts(self):
        aid=self.create()
        self.assertEqual(self.client.post(f"/api/hosting/{aid}/quota").status_code,200)
        self.assertEqual(self.client.post("/api/hosting/action",
                         json=dict(ids=[aid],action="submit",fee=5,percent=25)).status_code,200)
        self.user=self.admin
        self.assertEqual(self.client.post(f"/api/accounts/{aid}/approve").status_code,200)
        self.user=self.owner
        res=self.client.post("/api/hosting/action",json=dict(ids=[aid],action="reopen"))
        self.assertEqual(res.status_code,409,res.text)
        with db.db() as c:
            self.assertEqual(c.execute("SELECT state FROM hosting_accounts WHERE aid=?",(aid,)).fetchone()[0],"active")
            self.assertEqual(c.execute("SELECT count(*) FROM hosting_drafts WHERE aid=?",(aid,)).fetchone()[0],0)
            self.assertIsNone(c.execute("SELECT pending_by FROM accounts WHERE id=?",(aid,)).fetchone()[0])

    def test_superadmin_reopen_assigns_owner_as_pending(self):
        aid=self.create()
        self.assertEqual(self.client.post("/api/hosting/action",
                         json=dict(ids=[aid],action="withdraw")).status_code,200)
        self.user=self.admin
        res=self.client.post("/api/hosting/action",json=dict(ids=[aid],action="reopen"))
        self.assertEqual(res.status_code,200,res.text)
        with db.db() as c:
            self.assertEqual(c.execute("SELECT state FROM hosting_accounts WHERE aid=?",(aid,)).fetchone()[0],"draft")
            self.assertEqual(c.execute("SELECT pending_by FROM accounts WHERE id=?",(aid,)).fetchone()[0],self.owner["id"])
            self.assertEqual(c.execute("SELECT count(*) FROM hosting_drafts WHERE aid=?",(aid,)).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT paused FROM hosting WHERE aid=?",(aid,)).fetchone()[0],0)

    def test_subscription_and_missing_balance(self):
        aid=self.create()
        self.balance.return_value={}
        quota=f"/api/hosting/{aid}/quota"
        self.assertEqual(self.client.post(quota).json()["quota"]["kind"],"unknown")
        payload=dict(ids=[aid],action="submit",fee=5,percent=25)
        self.assertEqual(self.client.post("/api/hosting/action",json=payload).status_code,422)
        self.balance.return_value={"windows":[{"seconds":18000,"remaining":85}]}
        self.assertEqual(self.client.post(quota+"?refresh=true").json()["quota"]["kind"],"subscription")
        self.assertEqual(self.client.post("/api/hosting/action",json=payload).status_code,200)
        self.assertTrue(db.review_account(aid,self.admin,False))
        account=db.get_account(aid)
        self.assertIsNotNone(account)
        self.assertFalse(account["pending"])
        with db.db() as c:
            self.assertIsNone(c.execute("SELECT pending_by FROM accounts WHERE id=?",(aid,)).fetchone()[0])
            self.assertEqual(c.execute("SELECT percent FROM hosting WHERE aid=?",(aid,)).fetchone()[0],0)
            notice=c.execute("SELECT kind,title,body FROM notices WHERE recipient=? AND kind='hosting' ORDER BY id DESC LIMIT 1",(self.owner["id"],)).fetchone()
            self.assertIsNotNone(notice)
            self.assertEqual(notice["title"],"托管申请已驳回")
            self.assertIn("workbuddy",notice["body"])
            self.assertIn(f"#{aid}",notice["body"])
            self.assertIn("已驳回",notice["body"])
            decision=c.execute("SELECT reason FROM hosting_decisions WHERE aid=?",(aid,)).fetchone()
            self.assertIsNotNone(decision)
            self.assertEqual(decision["reason"],"已驳回")

    def submitted(self):
        aid=self.create()
        self.assertEqual(self.client.post(f"/api/hosting/{aid}/quota").status_code,200)
        res=self.client.post("/api/hosting/action",json=dict(ids=[aid],action="submit",fee=5,percent=25))
        self.assertEqual(res.status_code,200,res.text)
        return aid

    def test_legacy_reject_with_reason_keeps_account_and_syncs_state(self):
        aid=self.submitted()
        with db.db() as c:
            c.execute("INSERT INTO hosting_accounts(aid,owner,state) VALUES(?,?,?) "
                      "ON CONFLICT(aid) DO UPDATE SET owner=excluded.owner, state=excluded.state",
                      (aid,self.owner["id"],"pending"))
        self.user=self.admin
        res=self.client.post(f"/api/accounts/{aid}/reject",json={"reason":"  资料不完整  "})
        self.assertEqual(res.status_code,200,res.text)
        self.assertEqual(res.json(),{"ok":True})
        account=db.get_account(aid)
        self.assertIsNotNone(account)
        self.assertFalse(account["pending"])
        with db.db() as c:
            self.assertIsNone(c.execute("SELECT pending_by FROM accounts WHERE id=?",(aid,)).fetchone()[0])
            self.assertEqual(c.execute("SELECT percent FROM hosting WHERE aid=?",(aid,)).fetchone()[0],0)
            decision=c.execute("SELECT uid,aid,app,name,reason FROM hosting_decisions WHERE aid=?",(aid,)).fetchone()
            self.assertIsNotNone(decision)
            self.assertEqual(decision["uid"],self.owner["id"])
            self.assertEqual(decision["app"],"workbuddy")
            self.assertEqual(decision["reason"],"资料不完整")
            notice=c.execute("SELECT kind,title,body FROM notices WHERE recipient=? AND kind='hosting' ORDER BY id DESC LIMIT 1",(self.owner["id"],)).fetchone()
            self.assertIsNotNone(notice)
            self.assertEqual(notice["title"],"托管申请已驳回")
            for part in ("workbuddy",f"#{aid}","资料不完整"):
                self.assertIn(part,notice["body"])
            self.assertEqual(c.execute("SELECT state FROM hosting_accounts WHERE aid=?",(aid,)).fetchone()[0],"rejected")
            self.assertEqual(c.execute("SELECT review_reason FROM hosting_accounts WHERE aid=?",(aid,)).fetchone()[0],"资料不完整")
            transition=c.execute("SELECT from_state,to_state,actor,reason FROM hosting_transitions WHERE aid=? ORDER BY id DESC LIMIT 1",(aid,)).fetchone()
            self.assertEqual(tuple(transition),("pending","rejected",str(self.admin["id"]),"资料不完整"))
            self.assertEqual(c.execute("SELECT count(*) FROM audit_logs WHERE action='account.reject' AND target_id=?",(str(aid),)).fetchone()[0],1)

    def test_legacy_reject_without_body_or_blank_uses_default_reason(self):
        aid=self.submitted()
        self.user=self.admin
        res=self.client.post(f"/api/accounts/{aid}/reject")
        self.assertEqual(res.status_code,200,res.text)
        with db.db() as c:
            self.assertEqual(c.execute("SELECT reason FROM hosting_decisions WHERE aid=?",(aid,)).fetchone()[0],"已驳回")
            notice=c.execute("SELECT body FROM notices WHERE recipient=? AND kind='hosting' ORDER BY id DESC LIMIT 1",(self.owner["id"],)).fetchone()
            self.assertIsNotNone(notice)
            self.assertIn("已驳回",notice["body"])
        # Blank reason also falls back to the default instead of 422.
        blank=db.create_account("workbuddy","blank-reason",{},{"uid":"blank"},applicant=self.other)
        with db.db() as c:
            c.execute("DELETE FROM hosting_drafts WHERE aid=?",(blank,))
            # The blank reason case must be a submitted application in both stores.
            c.execute("UPDATE hosting_accounts SET state='pending' WHERE aid=?", (blank,))
        res=self.client.post(f"/api/accounts/{blank}/reject",json={"reason":"   "})
        self.assertEqual(res.status_code,200,res.text)
        with db.db() as c:
            self.assertEqual(c.execute("SELECT reason FROM hosting_decisions WHERE aid=?",(blank,)).fetchone()[0],"已驳回")

    def test_legacy_reject_truncates_long_reason(self):
        aid=self.submitted()
        self.user=self.admin
        res=self.client.post(f"/api/accounts/{aid}/reject",json={"reason":"x"*600})
        self.assertEqual(res.status_code,200,res.text)
        with db.db() as c:
            reason=c.execute("SELECT reason FROM hosting_decisions WHERE aid=?",(aid,)).fetchone()[0]
            self.assertEqual(reason,"x"*500)
            notice=c.execute("SELECT body FROM notices WHERE recipient=? AND kind='hosting' ORDER BY id DESC LIMIT 1",(self.owner["id"],)).fetchone()
            self.assertIn("x"*500,notice["body"])

    def test_legacy_reject_permissions_and_already_processed(self):
        aid=self.submitted()
        self.user=self.owner
        self.assertEqual(self.client.post(f"/api/accounts/{aid}/reject",json={"reason":"不行"}).status_code,403)
        self.assertTrue(db.get_account(aid)["pending"])
        self.user=self.admin
        self.assertEqual(self.client.post(f"/api/accounts/{aid}/reject",json={"reason":"不行"}).status_code,200)
        self.assertEqual(self.client.post(f"/api/accounts/{aid}/reject",json={"reason":"不行"}).status_code,409)
        self.assertEqual(self.client.post(f"/api/accounts/{aid}/approve").status_code,409)

    def test_delete_pending_account_superadmin_and_forbidden_for_others(self):
        aid=self.create()
        self.user=dict(self.owner,permissions=["accounts:read","accounts:delete"])
        res=self.client.delete(f"/api/accounts/{aid}")
        self.assertEqual(res.status_code,403)
        self.assertTrue(db.get_account(aid)["pending"])
        self.user=self.admin
        res=self.client.delete(f"/api/accounts/{aid}")
        self.assertEqual(res.status_code,200,res.text)
        self.assertEqual(res.json(),{"ok":True})
        self.assertIsNone(db.get_account(aid))
        with db.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM hosting WHERE aid=?",(aid,)).fetchone()[0],0)
            self.assertEqual(c.execute("SELECT count(*) FROM audit_logs WHERE action='account.delete' AND target_id=?",(str(aid),)).fetchone()[0],1)

    def test_legacy_approve_auto_assigns_group_and_syncs_state(self):
        seed=db.create_account("workbuddy","group-seed",{},{"uid":"group-seed"})
        with db.db() as c:
            c.execute("INSERT INTO account_group_members(group_id,account_id) VALUES(1,?)",(seed,))
        aid=self.submitted()
        with db.db() as c:
            c.execute("INSERT INTO hosting_accounts(aid,owner,state) VALUES(?,?,?) "
                      "ON CONFLICT(aid) DO UPDATE SET owner=excluded.owner, state=excluded.state",
                      (aid,self.owner["id"],"pending"))
        self.user=self.admin
        res=self.client.post(f"/api/accounts/{aid}/approve")
        self.assertEqual(res.status_code,200,res.text)
        self.assertEqual(res.json(),{"ok":True})
        self.assertFalse(db.get_account(aid)["pending"])
        with db.db() as c:
            groups=[r[0] for r in c.execute("SELECT group_id FROM account_group_members WHERE account_id=?",(aid,))]
            self.assertEqual(groups,[1])
            self.assertEqual(c.execute("SELECT state FROM hosting_accounts WHERE aid=?",(aid,)).fetchone()[0],"active")
            transition=c.execute("SELECT from_state,to_state,actor,reason FROM hosting_transitions WHERE aid=? ORDER BY id DESC LIMIT 1",(aid,)).fetchone()
            self.assertEqual(tuple(transition),("pending","active",str(self.admin["id"]),None))

    def test_quota_units(self):
        h=dict(percent=25,total=20)
        self.assertTrue(sharing.below_limit(h,dict(quota=800,quota_per_unit=50)))
        self.assertFalse(sharing.below_limit(h,dict(quota=750,quota_per_unit=50)))
        self.assertFalse(sharing.below_limit(h,dict(windows=[dict(remaining=95),dict(remaining=75)])))
        self.assertTrue(sharing.below_limit(h,dict(total_reward_credits=19)))
        self.assertFalse(sharing.below_limit(h,{}))


if __name__=="__main__":
    unittest.main()
