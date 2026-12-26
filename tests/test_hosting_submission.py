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
        other = dict(self.owner, id=3, username="other")
        self.user = self.owner
        with db.db() as c:
            for u in (self.admin,self.owner,other):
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
        # Withdraw keeps the account and its shared ownership, so the retained
        # account still occupies this owner's hosting limit of 1.
        with patch.object(main.providers,"parse_credential",return_value=({"token":"demo-token-2"},{"uid":"demo-2"})):
            res=self.client.post("/api/accounts",json=dict(app="workbuddy",name="example-2",credential="test-credential-2"),
                                 headers={"x-hosting-consent":"1","x-hosting-group":"1","x-hosting-percent":"85","x-hosting-total":"1500"})
            self.assertEqual(res.status_code,409,res.text)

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
        self.assertIsNone(db.get_account(aid))

    def test_quota_units(self):
        h=dict(percent=25,total=20)
        self.assertTrue(sharing.below_limit(h,dict(quota=800,quota_per_unit=50)))
        self.assertFalse(sharing.below_limit(h,dict(quota=750,quota_per_unit=50)))
        self.assertFalse(sharing.below_limit(h,dict(windows=[dict(remaining=95),dict(remaining=75)])))
        self.assertTrue(sharing.below_limit(h,dict(total_reward_credits=19)))
        self.assertFalse(sharing.below_limit(h,{}))


if __name__=="__main__":
    unittest.main()
