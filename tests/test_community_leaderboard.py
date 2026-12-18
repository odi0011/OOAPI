"""Daily token leaderboard regression tests; isolated HTTP app and empty temp DB."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from fastapi import FastAPI, Header
from fastapi.testclient import TestClient
from app import auth, db, community_api as api

DAY="2026-12-19"

class DailyRank(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder=Path(temp.name)
        for attr,value in (("DB_PATH",folder/"usage.sqlite"),("DATA_DIR",folder),("today_str",lambda:DAY)):
            p=patch.object(db,attr,value);p.start();self.addCleanup(p.stop)
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            c.execute("""CREATE TABLE gateway_usage_logs(user_id INTEGER, created_at TEXT,
             prompt_tokens INTEGER, completion_tokens INTEGER, cache_read_tokens INTEGER,
             status_code INTEGER,error TEXT)""")
            c.commit()
        app=FastAPI();app.include_router(api.router)
        def who(x_test_uid:int=Header(1)):return {"id":x_test_uid}
        app.dependency_overrides[auth.get_current_user]=who
        self.client=TestClient(app);self.addCleanup(self.client.close)

    def put(self,rows):
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            c.executemany("INSERT INTO gateway_usage_logs VALUES(?,?,?,?,?,?,?)",rows);c.commit()

    def lobby(self,uid):
        rsp=self.client.get("/api/community/lobby",headers={"x-test-uid":str(uid)})
        self.assertEqual(rsp.status_code,200);self.assertIn("no-store",rsp.headers["Cache-Control"])
        return rsp.json()

    def test_top20_is_stable_and_private_with_own_outside(self):
        self.put([(u,DAY+" 12:00:00",90,10,85,200,"") for u in range(1,23)])
        outsider=self.lobby(22)
        self.assertEqual([1,20],[outsider["leaders"][0]["rank"],outsider["leaders"][-1]["rank"]])
        self.assertEqual(len(outsider["leaders"]),20)
        self.assertTrue(all(p["tokens"]==100 and not p["mine"] for p in outsider["leaders"]))
        self.assertEqual(outsider["ranking"]["my_tokens"],100)
        self.assertEqual(outsider["ranking"]["limit"],20)
        self.assertEqual(self.lobby(20)["leaders"][-1]["mine"],True)
        self.assertEqual(self.lobby(23)["ranking"]["my_tokens"],0)
        for entry in outsider["leaders"]:self.assertEqual(set(entry),{"mine","name","rank","tokens"})

    def test_filter_midnight_failures_and_cache(self):
        valid=(3,DAY+" 00:00:00",9,1,9,200,"");bad=[
            (3,"2026-12-18 23:59:59",99,0,0,200,""),(3,"2026-12-20 00:00:00",99,0,0,200,""),
            (3,DAY+" 00:01:02",99,0,0,429,"x"),(3,DAY+" 00:02:02",99,0,0,200,"stream failed")]
        self.put([valid,(3,DAY+" 23:59:59",3,2,1,299,"")]+bad)
        self.assertEqual(self.lobby(3)["ranking"]["my_tokens"],15)
        self.assertEqual(self.lobby(1)["ranking"]["my_tokens"],0)
        self.assertEqual(self.lobby(3)["leaders"][0]["tokens"],15)

    def test_query_failure_is_not_empty_and_does_not_suppress_table(self):
        with closing(sqlite3.connect(db.DB_PATH)) as c:c.execute("DROP TABLE gateway_usage_logs");c.commit()
        result=self.lobby(1)
        self.assertEqual(result["ranking"]["state"],"unavailable")
        self.assertIsNone(result["ranking"]["my_tokens"]);self.assertTrue(result["rooms"])
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            c.execute("CREATE TABLE gateway_usage_logs(user_id,created_at,prompt_tokens,completion_tokens,status_code,error)")
            c.commit()
        self.assertEqual(self.lobby(1)["ranking"]["state"],"ready")

    def test_personal_data_failure_does_not_suppress_public_ranks(self):
        self.put([(u,DAY,9,1,9,200,"") for u in range(1,23)])
        with patch.object(api,"own_tokens",side_effect=sqlite3.OperationalError("busy")):
            res=self.lobby(25)
            self.assertEqual(res["ranking"]["state"],"ready")
            self.assertIsNone(res["ranking"]["my_tokens"]);self.assertEqual(len(res["leaders"]),20)
            self.assertTrue(res["rooms"])
