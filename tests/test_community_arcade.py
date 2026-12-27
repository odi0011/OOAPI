"""Isolated HTTP contract and rules tests (no live wallet, network or players)."""
import concurrent.futures
import multiprocessing
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from app import auth, db, community_api as api, community_games as g


def _worker(person_id,output):
    # Forked workers each lazily initialize SQLite, like a rolling deployment.
    try:
        with api.session() as conn:
            assert api.val(conn,"room2")
            assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='people'").fetchone()
        output.put("ok")
    except Exception as exc:output.put(type(exc).__name__+": "+str(exc))


class Arcade(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        data=Path(temp.name)
        for attr,v in (("DATA_DIR",data),("DB_PATH",data/"panel.db")):
            p=patch.object(db,attr,v);p.start();self.addCleanup(p.stop)
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            c.execute("CREATE TABLE gateway_usage_logs(user_id,prompt_tokens,completion_tokens,created_at,status_code,error)")
            c.execute("CREATE TABLE users(id INTEGER PRIMARY KEY,username,avatar,enabled,balance_od,email)")
            c.executemany("INSERT INTO users VALUES(?,?,?,?,?,?)",[
                (1,"溪桥","/static/avatars/lorelei-01.svg",1,151,"never-public@example.test"),
                (2,"Alice","/static/avatars/lorelei-02.svg",1,999,"private2@example.test"),
                (3,"private3@example.test","https://invalid.test/track",1,87,"private3@example.test"),
                (4,"Pine","https://invalid.test/track",1,0,"private4@example.test")])
            today=db.today_str()+" 00:00:00"
            c.executemany("INSERT INTO gateway_usage_logs VALUES(?,?,?,?,?,?)",[(2,5,6,today,200,""),(3,10,20,today,200,""),(4,20,20,today,429,"x"),(5,80,1,"2005-01-01",200,"")]);c.commit()
        a=FastAPI();a.include_router(api.router)
        def who(x_test_uid:int=Header(0)):
            from fastapi import HTTPException
            if not x_test_uid:raise HTTPException(401)
            return {"id":x_test_uid,"role":"superadmin" if x_test_uid==99 else "user"}
        a.dependency_overrides[auth.get_current_user]=who
        self.client=TestClient(a);self.addCleanup(self.client.close)
        self.clock=1000000000
        fake=patch.object(api,"time",wraps=api.time);self.fake=fake.start();self.fake.time.side_effect=lambda:self.clock;self.addCleanup(fake.stop)
    def q(self,uid=1,path="rooms/ddz",method="GET",body=None):
        return self.client.request(method,"/api/community/"+path,json=body,headers={"x-test-uid":str(uid)})
    def act(self,uid,name,data=None):
        r=self.q(uid).json()
        return self.q(uid,"rooms/ddz/action","POST",dict(version=r["version"],action=name,**(data or {})))
    def test_private_leaderboard(self):
        self.assertEqual(self.q(0,"lobby").status_code,401)
        r=self.q(2,"lobby")
        self.assertIn("no-store",r.headers["Cache-Control"])
        a=r.json()["leaders"]
        self.assertEqual([p["tokens"] for p in a],[30,11]);self.assertTrue(a[1]["mine"])
        self.assertEqual(set(a[0]),{"rank","tokens","mine","name"})
    def test_no_second_wallet_and_no_private_profile_spill(self):
        for path in ("rewards/checkin","rewards/relief"):
            self.assertEqual(self.q(1,path,"POST",{}).status_code,404)
        self.assertFalse({"balance","tier","can_checkin","can_relief"} & self.q(1,"lobby").json().keys())
        for uid in (1,3,4):self.assertEqual(self.act(uid,"join").status_code,200)
        p=self.q(2).json()["players"]
        self.assertEqual((p[0]["name"],p[0]["avatar"]),("溪桥","/static/avatars/lorelei-01.svg"))
        self.assertTrue(p[1]["name"].startswith("牌友·"));self.assertEqual(p[1]["avatar"],"")
        self.assertEqual((p[2]["name"],p[2]["avatar"]),("Pine",""))
        for row in p:
            self.assertFalse({"id","uid","user_id","email","balance","balance_od","tier","tokens"} & row.keys())
        with api.session() as c:self.assertFalse(c.execute("SELECT 1 FROM sqlite_master WHERE name='people'").fetchone())

    def test_upgrade_preserves_legacy_points_and_seat(self):
        import json
        original=g.fresh();original.update(seats=[2],seen={"2":self.clock},matched_at=self.clock,balances=[999])
        with closing(sqlite3.connect(db.DATA_DIR/"community.sqlite")) as c:
            c.execute("CREATE TABLE kv(k TEXT PRIMARY KEY,v TEXT NOT NULL)")
            c.execute("INSERT INTO kv VALUES('room',?)",(json.dumps(original),))
            c.execute("CREATE TABLE people(uid INTEGER PRIMARY KEY,balance,checkin,relief)")
            c.execute("INSERT INTO people VALUES(2,918,'day','day')");c.commit()
        r=self.q(2).json()
        self.assertTrue(r["seated"]);self.assertFalse("balance" in r)
        self.clock+=15;self.assertEqual(self.q(2).json()["phase"],"playing")
        with api.session() as c:
            self.assertTrue("balances" not in json.loads(api.val(c,"room2")))
            self.assertEqual(json.loads(api.val(c,"room")),original)
            self.assertEqual(tuple(c.execute("SELECT * FROM people").fetchone()),(2,918,'day','day'))
    def test_explicit_seat_intent_is_atomic_without_global_version_lock(self):
        self.act(1,"join")
        fresh=self.q(2).json()
        op=dict(action="join",membership_intent="seat_now",version=fresh["version"],round_id=fresh["round_id"])
        # Same intent, two actual vacancies: both succeed despite version churn.
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            both=list(pool.map(lambda uid:self.q(uid,"rooms/ddz/action","POST",op).status_code,[2,3]))
        self.assertEqual(both,[200,200])
        self.assertTrue(self.q(2,"rooms/ddz/action","POST",op).json()["seated"])
        # Third click based on the very same snapshot may not silently become queue ticket.
        self.assertEqual(self.q(4,"rooms/ddz/action","POST",op).status_code,409)
        self.assertEqual(self.q(4).json()["position"],0)

    def test_explicit_queue_and_cancel_survive_promotions_without_changing_intent(self):
        # Isolated snapshot with two users queued in the last second of the intermission.
        with api.session() as c:
            st=g.fresh()
            st.update(phase="cooldown",stage="done",deadline=self.clock+1,round_id=7,
                      queue=[4,5],seen={"4":self.clock,"5":self.clock})
            api.save(c,"room2",st)
        wait=dict(action="join",membership_intent="queue_next",round_id=7)
        leave=dict(action="leave",membership_intent="cancel_queue",round_id=7)
        self.assertEqual(self.q(4,"rooms/ddz/action","POST",wait).json()["position"],1)
        self.clock+=1
        self.assertEqual(self.q(4,"rooms/ddz/action","POST",leave).status_code,409)
        self.assertTrue(self.q(4).json()["seated"])
        self.assertEqual(self.q(6,"rooms/ddz/action","POST",wait).status_code,409)
        self.assertFalse(self.q(6).json()["seated"])
        cancel=dict(action="leave",membership_intent="cancel_seat",round_id=7)
        for _ in range(2):self.assertFalse(self.q(4,"rooms/ddz/action","POST",cancel).json()["seated"])
        self.assertTrue(self.q(5).json()["seated"])
        self.assertEqual(self.q(6,"rooms/ddz/action","POST",dict(action="join",membership_intent="cancel_seat",round_id=7)).status_code,400)
    def test_identity_changes_and_private_alias_scope(self):
        self.act(3,"join")
        # Email-like handle is hidden on both surfaces with unrelated names.
        table=self.q(2).json()["players"][0]
        rank=next(r for r in self.q(3,"lobby").json()["leaders"] if r["mine"])
        self.assertNotEqual(table["name"],rank["name"])
        self.assertTrue(all(n.startswith("牌友·") for n in (table["name"],rank["name"])))
        avatar="/static/avatars/lorelei-03.svg"
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            c.execute("UPDATE users SET username=?,avatar=? WHERE id=3",("NewName",avatar));c.commit()
        live=self.q(2).json()["players"][0]
        self.assertEqual((live["name"],live["avatar"]),("NewName",avatar))
        self.assertFalse({"id","uid","user_id","email","balance","balance_od","tokens"} & live.keys())

    def test_admin_config_contract_and_restart(self):
        defaults=self.q(99,"settings").json()
        self.assertEqual((defaults["enabled"],defaults["fill_seconds"],defaults["bot_min_ms"],defaults["bot_max_ms"]),(True,15,900,2500))
        for uid,status in ((0,401),(1,403)):
            self.assertEqual(self.q(uid,"settings","PUT",defaults).status_code,status)
            self.assertEqual(self.q(uid,"settings").status_code,status)
        for invalid in ({"fill_seconds":None},{"fill_seconds":False},{"fill_seconds":61},
                        {"bot_min_ms":2501},{"bot_max_ms":5001},{"names":[]},
                        {"names":["same"," same "]},{"names":["ok","a"*13]},{"balance_od":50}):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.q(99,"settings","PUT",{**defaults,**invalid}).status_code,422)
                self.assertEqual(self.q(99,"settings").json(),defaults)
        desired={**defaults,"names":[" Maple ","Cedar","Maple"],"fill_seconds":30,"enabled":False}
        saved=self.q(99,"settings","PUT",desired)
        self.assertEqual(saved.status_code,200)
        self.assertEqual(saved.json()["names"],["Maple","Cedar"])
        with patch.object(api,"_initialized",None):
            self.assertEqual(self.q(99,"settings").json(),saved.json())

    def test_admin_two_tab_edit_no_silent_overwrite(self):
        first=self.q(99,"settings").json()
        edit_a={**first,"fill_seconds":18,"expected":first}
        edit_b={**first,"bot_min_ms":1400,"expected":first}
        self.assertEqual(self.q(99,"settings","PUT",edit_a).status_code,200)
        self.assertEqual(self.q(99,"settings","PUT",edit_b).status_code,409)
        self.assertEqual(self.q(99,"settings","PUT",edit_a).status_code,200)
        latest=self.q(99,"settings").json()
        self.assertEqual(latest,{**first,"fill_seconds":18})
        self.assertEqual(self.q(99,"settings","PUT",{**latest,"bot_min_ms":1400,"expected":latest}).status_code,200)
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            self.assertEqual(c.execute("select balance_od from users where id=1").fetchone()[0],151)

    def test_admin(self):
        self.assertEqual(self.q(3,"settings").status_code,403)
        cfg=self.q(99,"settings").json();cfg["bot_max_ms"]=1
        self.assertEqual(self.q(99,"settings","PUT",cfg).status_code,422)
        cfg.update(bot_max_ms=1400,enabled=False)
        self.assertEqual(self.q(99,"settings","PUT",cfg).json()["enabled"],False)
        self.act(1,"join");self.clock+=30
        self.assertEqual(self.q().json()["phase"],"waiting")
    def test_bot_match_and_cards(self):
        self.act(2,"join")
        self.clock+=14;self.assertEqual(self.q(2).json()["occupied"],1)
        self.clock+=1;p=self.q(2).json();self.assertEqual((p["stage"],p["robots"],len(p["hand"])),("deal",2,6))
        self.assertTrue(all(pl["role"]=="" and not pl["public_hand"] for pl in p["players"]))
        me=next(pl for pl in p["players"] if pl["mine"]);self.assertEqual(me["tokens"],11)
        self.assertEqual(self.q(9).json()["hand"],[])
        self.assertTrue(all('tokens' not in x for x in self.q(9).json()["players"]))
        self.act(2,"reveal");self.assertEqual(len(self.q(9).json()["players"][0]["public_hand"]),6)
        self.clock+=2;self.assertEqual(len(self.q(2).json()["hand"]),12)
        self.clock+=2;self.assertEqual(len(self.q(2).json()["hand"]),17)
    def test_three_public_waves_and_delayed_kitty(self):
        for uid in (1,2,3):self.act(uid,"join")
        for wave,size,factor in ((1,6,4),(2,12,3),(3,17,2)):
            r=self.q(wave).json()
            self.assertEqual((r["stage"],r["deal_round"],len(r["hand"]),r["kitty"]),("deal",wave,size,[]))
            self.assertIn("reveal",r["valid_actions"])
            self.act(wave,"reveal")
            spectator=self.q(9).json()
            self.assertEqual(spectator["multiplier"],r["multiplier"]*factor)
            self.assertEqual(spectator["hand"],[])
            for index,pl in enumerate(spectator["players"]):
                self.assertEqual(len(pl["public_hand"]),size if index<wave else 0)
            self.clock+=2
        r=self.q().json();uid=r["turn"]+1
        self.assertEqual((r["stage"],r["kitty"]),("bid",[]))
        self.act(uid,"call")
        for _ in range(3):
            r=self.q(9).json()
            self.assertEqual((r["stage"],r["kitty"]),("rob",[]))
            self.act(r["turn"]+1,"no_rob")
        for uid in (1,2,3,9):
            r=self.q(uid).json()
            self.assertEqual((r["stage"],r["kitty"]),("double",[]))
            self.assertEqual([p["role"] for p in r["players"]].count("landlord"),1)
        for uid in (1,2,3):self.act(uid,"double0")
        r=self.q(9).json();lord=next(p for p in r["players"] if p["role"]=="landlord")
        self.assertEqual(r["stage"],"play")
        self.assertEqual(len(set(r["kitty"])),3)
        self.assertTrue(set(r["kitty"])<=set(lord["public_hand"]))
        self.assertEqual(len(lord["public_hand"]),20)

    def test_full_http_match_and_queue(self):
        for uid in [1,2,3,4,5]:self.assertEqual(self.act(uid,"join").status_code,200)
        self.assertEqual(self.q(4).json()["position"],1)
        self.assertEqual(self.q(5).json()["position"],2)
        self.assertEqual(self.act(5,"leave").json()["position"],0)
        before=self.q(1).json()["version"]
        self.act(1,"reveal")
        self.assertEqual(self.q(2,"rooms/ddz/action","POST",dict(version=before,action="reveal")).status_code,409)
        for _ in range(3):self.clock+=2;self.q()
        r=self.q().json();self.assertEqual(r["stage"],"bid");caller=r["turn"]
        self.act(caller+1,"call");seq=[g.order(caller),g.order(g.order(caller)),caller]
        for i in seq:
            self.assertEqual(self.q().json()["turn"],i);self.act(i+1,"no_rob")
        for uid in (1,2,3):self.act(uid,"double0")
        r=self.q().json();self.assertEqual(r["stage"],"play")
        self.assertEqual(self.act(caller+1,"pass").status_code,400)
        for n in range(270):
            r=self.q().json()
            if r["stage"]=="settling":break
            uid=r["turn"]+1
            p=self.q(uid).json();cards=p["hand"]
            op="pass" if "pass" in p["valid_actions"] else "play"
            self.assertEqual(self.act(uid,op,{"cards":[cards[0]]} if op=="play" else {}).status_code,200)
        self.assertEqual(r["stage"],"settling")
        last=r["last_actor"]; final_cards=r["players"][last]["played"]
        self.assertTrue(final_cards); self.assertEqual(r["settlement"],[])
        self.clock+=0.5
        view=self.q(last+1).json()
        self.assertEqual((view["stage"],view["players"][last]["played"]),("settling",final_cards))
        self.clock+=0.5
        r=self.q().json();self.assertEqual(r["stage"],"done");sett=r["settlement"]
        # Reload by each participant during the cooldown reads the same immutable result.
        for seat in (1,2,3,1):
            again=self.q(seat).json()
            self.assertEqual(again["version"],r["version"])
            self.assertEqual([p["delta"] for p in again["settlement"]],[p["delta"] for p in sett])
            self.assertEqual(again["my_delta"],sett[seat-1]["delta"])
            self.assertEqual(again["players"][last]["played"],final_cards)
        self.assertEqual(sum(p["delta"] for p in sett),0)
        self.assertFalse(any("balance" in p or "tier" in p for p in sett))
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            self.assertEqual(c.execute("SELECT balance_od FROM users ORDER BY id").fetchall(),[(151,),(999,),(87,),(0,)])
        self.act(1,"join");self.clock+=20
        r=self.q(4).json();self.assertEqual(r["phase"],"waiting")
        self.assertTrue(r["players"][0]["mine"])
    def test_first_legal_play_clears_bid_labels_not_public_multiplier(self):
        s=g.fresh();s["seats"]=[1,2,3];g.start(s,100,g.DEFAULT_CFG,[])
        s.update(landlord=0,doubles=[1,1,1],multiplier=30,label=["叫地主","不抢","不加倍"])
        g.start_play(s,101,g.DEFAULT_CFG)
        with self.assertRaises(g.Illegal):
            g.act(s,1,"play",102,g.DEFAULT_CFG,[])
        self.assertEqual(s["label"],["叫地主","不抢","不加倍"])
        g.act(s,1,"play",103,g.DEFAULT_CFG,[s["hands"][0][0]])
        self.assertEqual(s["label"],["","",""])
        self.assertEqual(s["multiplier"],30)
        g.act(s,3,"pass",104,g.DEFAULT_CFG)
        self.assertEqual(s["label"][2],"过")

    def test_card_table(self):
        def make(ranks):
            count={};cards=[]
            for r in ranks:
                k=count.get(r,0);count[r]=k+1;cards.append(r*4+k)
            return cards
        for ranks,kind in (([1],"single"),([2,2],"pair"),([1,1,1],"triple"),([1]*3+[3],"triple+4"),
            ([1]*3+[3,3],"triple+5"),(list(range(5)),"chain1"),([1,1,2,2,3,3],"chain2"),([1]*3+[2]*3,"chain3"),
            ([1]*3+[2]*3+[4,5],"plane1"),([1]*3+[2]*3+[4,4,5,5],"plane2"),([1]*4+[4,5],"quad+6"),([1]*4+[4,4,5,5],"quad+8")):
            self.assertEqual(g.pattern(make(ranks))[0],kind)
        self.assertEqual(g.played_name(make([1,2,3,4,5])),"顺子")
        self.assertEqual(g.played_name(make([1,1,2,2,3,3])),"连对")
        self.assertEqual(g.played_name([52,53]),"王炸")
        self.assertEqual(g.played_name([]),"")
        self.assertIsNone(g.pattern(make([8,9,10,11,12])))
        self.assertTrue(g.beats(g.pattern([52,53]),g.pattern([0,1,2,3])))
    def test_scores_do_not_even_accept_a_wallet(self):
        s=g.fresh();s["seats"]=[1,2,3];g.start(s,100,g.DEFAULT_CFG,[])
        s.update(landlord=1,winners=[0,2],multiplier=15,doubles=[1,2,4])
        self.assertEqual(g.round_scores(s),[30,-150,120])
        s["winners"]=[1];self.assertEqual(g.round_scores(s),[-30,150,-120])
        self.assertNotIn("balances",s)
    def test_multiprocess_cold_start(self):
        ctx=multiprocessing.get_context("fork");q=ctx.Queue()
        workers=[ctx.Process(target=_worker,args=(2,q)) for _ in range(6)]
        try:
            for w in workers:w.start()
            deadline=time.monotonic()+30
            for w in workers:w.join(max(0.0,deadline-time.monotonic()))
            self.assertEqual([w.exitcode for w in workers],[0]*len(workers))
            self.assertEqual([q.get(timeout=2) for _ in workers],["ok"]*len(workers))
        finally:
            for w in workers:
                if w.is_alive():w.terminate();w.join(2)
        with api.session() as c:self.assertEqual(len(c.execute("SELECT * FROM kv WHERE k='room2'").fetchall()),1)

    def test_session_retries_through_external_write_lock(self):
        with api.session() as c:salt=api.val(c,"salt")
        acquired=threading.Event();retried=threading.Event();release=threading.Event()
        def hold():
            with closing(sqlite3.connect(db.DATA_DIR/"community.sqlite")) as blocker:
                blocker.execute("BEGIN IMMEDIATE")
                acquired.set()
                release.wait(5)
                blocker.commit()
        def backoff(_delay):
            retried.set()
            self.assertTrue(release.wait(2))
        def read_under_lock():
            with api.session() as c:return api.val(c,"salt")
        blocker=threading.Thread(target=hold);blocker.start()
        try:
            self.assertTrue(acquired.wait(2))
            with patch.object(api,"_LOCK_RETRY_ATTEMPT",0.05), \
                 patch.object(api,"_LOCK_RETRY_BUDGET",2.0), \
                 patch.object(api,"_LOCK_RETRY_BASE",0.01), \
                 patch.object(api,"_LOCK_RETRY_MAX",0.02), \
                 patch.object(api,"_sleep",side_effect=backoff), \
                 concurrent.futures.ThreadPoolExecutor(1) as pool:
                future=pool.submit(read_under_lock)
                self.assertTrue(retried.wait(2))
                release.set()
                self.assertEqual(future.result(timeout=2),salt)
        finally:
            release.set();blocker.join(2)
        self.assertFalse(blocker.is_alive())

    def test_session_returns_503_after_lock_retry_budget(self):
        with api.session() as c:api.val(c,"salt")
        acquired=threading.Event();release=threading.Event()
        def hold():
            with closing(sqlite3.connect(db.DATA_DIR/"community.sqlite")) as blocker:
                blocker.execute("BEGIN IMMEDIATE")
                acquired.set()
                release.wait(5)
                blocker.commit()
        blocker=threading.Thread(target=hold);blocker.start()
        try:
            self.assertTrue(acquired.wait(2))
            with patch.object(api,"_LOCK_RETRY_ATTEMPT",0.05), \
                 patch.object(api,"_LOCK_RETRY_BUDGET",0.25), \
                 patch.object(api,"_LOCK_RETRY_BASE",0.01), \
                 patch.object(api,"_LOCK_RETRY_MAX",0.02):
                started=time.monotonic()
                with self.assertRaises(HTTPException) as ex:
                    with api.session():pass
                elapsed=time.monotonic()-started
            self.assertEqual(ex.exception.status_code,503)
            self.assertGreaterEqual(elapsed,0.2)
            self.assertLess(elapsed,2.0)
        finally:
            release.set();blocker.join(2)
        self.assertFalse(blocker.is_alive())

    def test_session_does_not_retry_non_lock_errors(self):
        calls=[]
        def fail(*_args,**_kwargs):
            calls.append(1)
            raise sqlite3.OperationalError("disk I/O error")
        with patch.object(api.sqlite3,"connect",side_effect=fail), \
             patch.object(api,"_sleep") as sleeper:
            with self.assertRaises(sqlite3.OperationalError):
                with api.session():pass
        self.assertEqual(len(calls),1)
        sleeper.assert_not_called()

    def test_parallel_seats_and_double(self):
        v=self.q().json()["version"]
        def join(i):return self.q(i,"rooms/ddz/action","POST",dict(action="join",version=v)).status_code
        with concurrent.futures.ThreadPoolExecutor(4) as pool:self.assertEqual(list(pool.map(join,[1,2,3,4])),[200]*4)
        r=self.q().json();self.assertEqual((r["occupied"],r["queued"],r["stage"]),(3,1,"deal"))
        self.assertEqual(self.q(1,"rooms/ddz/action","POST",dict(action="join",version=v)).status_code,200)
        self.assertEqual(self.q().json()["queued"],1)
