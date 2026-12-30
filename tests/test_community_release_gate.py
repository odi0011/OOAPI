import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

spec = importlib.util.spec_from_file_location(
    "community_idle_gate", Path(__file__).resolve().parents[1]/"deploy"/"check_community_idle.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


class CommunityReleaseGate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root/"community.sqlite"

    def seed(self, entries):
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("CREATE TABLE IF NOT EXISTS kv(k PRIMARY KEY, v NOT NULL)")
            c.executemany("REPLACE INTO kv VALUES(?,?)", entries)

    def test_missing_db_or_schema_never_pass(self):
        self.assertEqual(2,gate.inspect_idle(self.root)[0])
        self.assertFalse(self.path.exists())
        self.seed([])
        self.assertEqual(2,gate.inspect_idle(self.root)[0])
        self.seed([("room2","not JSON")])
        self.assertEqual(2,gate.inspect_idle(self.root)[0])
        self.seed([("room2",json.dumps(dict(phase="waiting",seats=[],queue=[])))])
        self.assertEqual(2,gate.inspect_idle(self.root)[0])

    def test_both_snapshots_and_nothing_private(self):
        idle=dict(phase="waiting",stage="",seats=[],queue=[])
        for key in ("room","room2"):
            self.seed([(key,json.dumps(idle))])
            self.assertEqual(0,gate.inspect_idle(self.root)[0])
        for change in (dict(seats=[8765432]),dict(queue=[8765432]),dict(phase="playing",stage="play"),dict(phase="cooldown",stage="done")):
            for key in ("room","room2"):
                self.seed([(k,json.dumps(idle | (change if k==key else {}))) for k in ("room","room2")])
                before=self.path.read_bytes()
                code,msg=gate.inspect_idle(self.root)
                self.assertEqual(1,code)
                self.assertNotIn("8765432",msg)
                self.assertEqual(before,self.path.read_bytes())

    def test_contradictory_waiting_or_missing_queue_not_idle(self):
        for room in (dict(phase="waiting",stage="double",seats=[],queue=[]),dict(phase="waiting",stage="",seats=[])):
            self.seed([("room2",json.dumps(room))])
            self.assertEqual(2,gate.inspect_idle(self.root)[0])

    def test_postgres_reads_only_current_database(self):
        idle = dict(phase="waiting", stage="", seats=[], queue=[])
        self.seed([("room", json.dumps(idle))])
        (self.root / "postgres.dsn").write_text("dbname=trial")
        driver = MagicMock()
        conn = driver.connect.return_value.__enter__.return_value
        conn.execute.return_value.fetchall.return_value = [
            ("room2", json.dumps(idle | {"queue": [8765432]}))
        ]
        with patch.dict(sys.modules, psycopg=driver):
            code, msg = gate.inspect_idle(self.root)
        self.assertEqual(1, code)
        self.assertNotIn("8765432", msg)
        self.assertIn("READ ONLY", conn.execute.call_args_list[0].args[0])
        self.assertEqual(gate.ROOMS, conn.execute.call_args.args[0])

    def test_postgres_failure_never_falls_back_to_idle_sqlite(self):
        idle = dict(phase="waiting", stage="", seats=[], queue=[])
        self.seed([("room", json.dumps(idle))])
        (self.root / "postgres.required").touch()
        driver = MagicMock()
        driver.Error = ConnectionError
        driver.connect.side_effect = ConnectionError("private connection detail")
        with patch.dict(sys.modules, psycopg=driver):
            self.assertEqual(2, gate.inspect_idle(self.root)[0])
            dsn = self.root / "postgres.dsn"
            dsn.touch()
            self.assertEqual(2, gate.inspect_idle(self.root)[0])
            driver.connect.assert_not_called()
            dsn.write_text("dbname=trial")
            code, msg = gate.inspect_idle(self.root)
            self.assertEqual(2, code)
            self.assertNotIn("private", msg)
