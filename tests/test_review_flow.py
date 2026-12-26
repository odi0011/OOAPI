import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from app import main, db, platform_db, gateway_db, auth, activity


class ReviewFlow(unittest.TestCase):
    def test_review(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(db,'DATA_DIR',Path(tmp)), patch.object(db,'DB_PATH',Path(tmp)/'test.db'):
            db.init_db()
            main.notices.init()
            def submit(aid):
                with patch.object(main,"api_balance",return_value={"values":{"credits_total":100}}):
                    self.assertEqual(client.post(f"/api/hosting/{aid}/quota").status_code,200)
                self.assertEqual(client.post("/api/hosting/action",json=dict(action="submit",ids=[aid],percent=100,fee=5)).status_code,200)
            gateway_db.ensure_tables()
            platform_db.ensure_tables()
            user = dict(id=42, username='viewer',role='viewer',permissions=['accounts:read'])
            client = TestClient(main.app)
            from app import sharing
            with db.db() as c:
                c.execute("INSERT INTO users(id,username,password_hash,created_at,updated_at) VALUES(?, 'fixture','x','','')",(42,))
            sharing.save(dict(apps=['workbuddy', 'workbuddy_ai']),dict(role="superadmin"))
            client.headers["x-hosting-consent"]="1"
            with patch.dict(main.app.dependency_overrides,{auth.get_current_user:lambda:user}), patch.object(main.providers,'parse_credential',side_effect=[({},{'uid':'a'}),({},{'uid':'a'}),({},{'uid':'b'})]):
                payload = dict(app='workbuddy',name='review',credential='dummy')
                self.assertEqual(client.post('/api/accounts',json=dict(payload,app='workbuddy_ai')).status_code,400)
                res = client.post('/api/accounts',json=payload)
                self.assertEqual(res.status_code,200,res.text)
                aid=res.json()['account']['id']
                self.assertTrue(res.json()['account']['pending'])
                self.assertFalse(db.list_accounts())
                self.assertFalse(db.list_accounts(applicant=43))
                self.assertFalse(db.scheduling_accounts())
                self.assertEqual(len(db.list_accounts(applicant=42)),1)
                self.assertEqual(client.post('/api/accounts',json=dict(payload,name='duplicate')).status_code,409)
                url=f'/api/accounts/{aid}/approve'
                self.assertEqual(client.post(url).status_code,403)
                submit(aid)
                user['role']='superadmin'
                self.assertEqual(client.post(url).status_code,200)
                self.assertFalse(db.get_account(aid)['pending'])
                self.assertEqual(client.post(url).status_code,409)
                user['role']='viewer'
                res=client.post('/api/accounts',json=dict(payload,name='second'))
                aid=res.json()['account']['id']
                submit(aid)
                user['role']='superadmin'
                self.assertEqual(client.post(f'/api/accounts/{aid}/reject').status_code,200)
                self.assertIsNotNone(db.get_account(aid))
                self.assertFalse(db.get_account(aid)['pending'])
                with db.db() as c:
                    self.assertEqual(c.execute('SELECT percent FROM hosting WHERE aid=?',(aid,)).fetchone()[0],0)
                    self.assertEqual(c.execute('SELECT reason FROM hosting_decisions WHERE aid=?',(aid,)).fetchone()[0],'已驳回')
                    self.assertEqual(c.execute("SELECT count(*) FROM notices WHERE recipient=42 AND kind='hosting' AND title='托管申请已驳回'").fetchone()[0],1)
                    self.assertEqual([r[0] for r in c.execute('SELECT action FROM audit_logs ORDER BY id')],
                                     ['account.draft','account.submit','account.approve','account.draft','account.submit','account.reject'])

    def test_concurrent_requests(self):
        key=dict(user_id=21,username='demo',_history=({'avatar':'a'},{}))
        for n in (1,1,-1):
            activity.change(7,key,n)
        self.assertEqual(len(activity._active[7]),1)
        activity.change(7,key,-1)
        self.assertNotIn(7,activity._active)
