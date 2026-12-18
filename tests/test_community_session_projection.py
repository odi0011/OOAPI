"""Defense-in-depth for the community contract. Real session dependency; only temporary databases."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import auth, community_api as api, db


class SessionProjection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        for attr, value in (("DATA_DIR", base), ("DB_PATH", base / "panel.db")):
            self.enterContext(patch.object(db, attr, value))
        with db.db() as c:
            c.executescript("""
               CREATE TABLE users(id INTEGER PRIMARY KEY, username, avatar, email, enabled,
                 role, permissions, balance_od, created_at, updated_at);
               CREATE TABLE sessions(token_hash PRIMARY KEY,user_id,created_at,expires_at);
               CREATE TABLE gateway_usage_logs(user_id,prompt_tokens,completion_tokens,created_at,status_code,error);
               CREATE TABLE mock_financial_ledger(id INTEGER PRIMARY KEY,amount,ref);
               INSERT INTO mock_financial_ledger VALUES(1,123.45,'read-only-canary');""")
            c.executemany("INSERT INTO users VALUES(?,?,?,?,?,?,?,?,?,?)",[
                (i,"Person"+str(i),"/static/avatars/fixture.svg","private%d@example.invalid"%i,1,
                 "superadmin" if i==5 else "viewer","[]",10.01*i,"x","x") for i in range(1,6)])
        self.tokens={i:auth.create_session(i) for i in range(1,6)}
        self.app=FastAPI()
        self.app.include_router(api.router)
        self.client=self.enterContext(TestClient(self.app))
        self.now=1700000000.
        self.clock=self.enterContext(patch.object(api,"time",wraps=api.time))
        self.clock.time.side_effect=lambda:self.now

    def call(self,uid,path="rooms/ddz",*,method="GET",body=None):
        headers={"Authorization":"Bearer "+self.tokens[uid]} if uid else {}
        return self.client.request(method,"/api/community/"+path,json=body,headers=headers)

    def move(self,uid,what):
        state=self.call(uid).json()
        return self.call(uid,"rooms/ddz/action",method="POST",
                         body={"action":what,"stage":state["stage"],"version":state["version"],
                               "round_id":state["round_id"]})

    def test_new_cookie_cannot_apply_old_tab_intent(self):
        # Two legitimate logins sharing browser cookies. The guard is not auth.
        def send(actor,path,method="GET",body=None):
            headers={} if actor is None else {"X-ODAI-Community-Actor":str(actor)}
            return self.client.request(method,"/api/community/"+path,headers=headers,json=body)
        self.client.cookies.set(auth.COOKIE_NAME,self.tokens[1])
        self.assertEqual(send(1,"lobby").status_code,200)
        self.client.cookies.set(auth.COOKIE_NAME,self.tokens[2])
        for path,method,body in [("lobby","GET",None),("rooms/ddz","GET",None),
                                ("rooms/ddz/action","POST",{"action":"join"}),
                                ("settings","GET",None),("settings","PUT",{})]:
            stale=send(1,path,method,body)
            self.assertEqual(stale.status_code,401)
            self.assertIn("no-store",stale.headers["Cache-Control"])
            self.assertNotIn("name",stale.json())
        self.assertFalse(send(2,"rooms/ddz").json()["seated"])
        self.assertEqual(send(2,"settings").status_code,403)
        self.assertEqual(send(None,"rooms/ddz").status_code,200)
        self.assertEqual(send(2,"rooms/ddz/action","POST",{"action":"join"}).status_code,200)
        self.client.cookies.clear()
        self.assertEqual(send(2,"rooms/ddz").status_code,401)

    def test_real_session_permissions_follow_changes(self):
        # Real request auth, a newly revoked or expired session is not accepted by any cached rank/table.
        for who,expected in [(0,401),(1,403),(5,200)]:
            self.assertEqual(self.call(who,"settings").status_code,expected)
        read=self.call(5,"settings")
        self.assertIn("no-store",read.headers["Cache-Control"])
        with db.db() as c:c.execute("UPDATE users SET role='viewer' WHERE id=5")
        self.assertEqual(self.call(5,"settings").status_code,403)
        self.assertEqual(self.call(5,"settings",method="PUT",body=read.json()).status_code,403)
        self.assertEqual(self.call(1,"lobby").status_code,200)
        auth.delete_session(self.tokens[1])
        with db.db() as c:
            c.execute("UPDATE users SET enabled=0 WHERE id=2")
            c.execute("UPDATE sessions SET expires_at=1 WHERE user_id=3")
        for uid in (0,1,2,3):
            for path,method in (("lobby","GET"),("rooms/ddz","GET"),("rooms/ddz/action","POST"),
                                ("settings","GET"),("settings","PUT")):
                self.assertEqual(self.call(uid,path,method=method,body={} if method!="GET" else None).status_code,401)

    def test_views_and_financial_invariants_over_full_round(self):
        def economic_snapshot():
            with db.db() as c:
                return ([tuple(x) for x in c.execute("SELECT id,balance_od FROM users ORDER BY id")],
                        [tuple(x) for x in c.execute("SELECT * FROM mock_financial_ledger ORDER BY id")])
        initial=economic_snapshot()
        for uid in (1,2,3):self.assertEqual(self.move(uid,"join").status_code,200)
        stages=set(); revealed=False
        for _ in range(250):
            views=[self.call(uid) for uid in (1,2,3,4)]
            self.assertTrue(all(r.status_code==200 and "no-store" in r.headers["Cache-Control"] for r in views))
            views=[r.json() for r in views]
            spectator=views[-1];stage=spectator["stage"];stages.add(stage)
            self.assertEqual(spectator["hand"],[])
            self.assertEqual(spectator["hint_cards"],[])
            self.assertNotIn("play",spectator["valid_actions"])
            for n,v in enumerate(views):
                self.assertFalse(any(key in v for key in ("fullhands","hands","seen","balances","botnames")))
                self.assertNotIn("@example.invalid",json.dumps(v))
                for i,pl in enumerate(v["players"]):
                    self.assertEqual(pl["public_hand"],views[i]["hand"] if pl["revealed"] else [])
                    self.assertFalse(set(pl) & {"id","email","balance_od","user_id","token_hash","permissions"})
                    if i!=n:self.assertNotIn("tokens",pl)
                if "play" not in v["valid_actions"]:self.assertEqual(v["hint_cards"],[])
                if stage not in ("play","settling","done"):self.assertEqual(v["kitty"],[])
            if stage=="done":break
            if stage=="deal" and not revealed:
                self.assertEqual(self.move(2,"reveal").status_code,200); revealed=True
            elif stage in ("deal","settling"):
                self.now=spectator["deadline"]+.001
            elif stage=="double":
                for uid in (1,2,3):self.assertEqual(self.move(uid,"double0").status_code,200)
            elif stage=="bid":self.assertEqual(self.move(spectator["turn"]+1,"call").status_code,200)
            elif stage=="rob":self.assertEqual(self.move(spectator["turn"]+1,"no_rob").status_code,200)
            elif stage=="play":self.now=spectator["deadline"]+.001
            else:self.fail(stage)
        self.assertEqual(stages,{"deal","bid","rob","double","play","settling","done"})
        self.assertEqual(sum(x["delta"] for x in spectator["settlement"]),0)
        self.assertEqual(initial,economic_snapshot())

    def test_optional_profile_read_failure_does_not_mask_committed_action(self):
        # Display-only enrichment must not turn a committed action into a retryable-looking failure.
        with patch.object(api,"public_profiles",side_effect=sqlite3.OperationalError("fixture read unavailable")):
            joined=self.call(1,"rooms/ddz/action",method="POST",body={"action":"join"})
            self.assertEqual(joined.status_code,200)
            self.assertTrue(joined.json()["seated"])
            self.assertTrue(joined.json()["players"][0]["name"].startswith("牌友·"))
            self.assertEqual(joined.json()["players"][0]["avatar"],"")
            watch=self.call(4)
            self.assertEqual(watch.status_code,200)
            self.assertEqual(watch.json()["hand"],[])
            self.assertNotIn("tokens",watch.json()["players"][0])
        good=self.call(1).json()
        self.assertEqual(good["occupied"],1)
        self.assertEqual(good["players"][0]["name"],"Person1")
