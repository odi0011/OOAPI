"""A delayed worker must serialize actions against the current table clock."""
import concurrent.futures
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import contextmanager, closing, ExitStack
from pathlib import Path
from unittest.mock import patch
from fastapi import HTTPException, Response
from app import community_api as api, community_games as games, db


class TransactionClock(unittest.TestCase):
    def test_late_worker_respects_deadline_and_commits_timeout_state(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            data=Path(directory)
            stack.enter_context(patch.object(db, "DATA_DIR", data))
            stack.enter_context(patch.object(db, "DB_PATH", data/"panel.db"))
            stack.enter_context(patch.object(api, "_initialized", None))
            stack.enter_context(patch.object(api, "personalize", side_effect=lambda ret,*_:ret))
            clock=stack.enter_context(patch.object(api, "time", wraps=api.time))
            clock.time.return_value=114
            session=api.session
            with session() as c:
                state=games.fresh()
                state.update(seats=[1], matched_at=100, seen={"1":100})
                api.save(c, "room2", state)
            # Writer A already holds the table; worker B cannot transact yet.
            waiting=threading.Event()
            @contextmanager
            def watched_session():
                waiting.set()
                with session() as c:
                    yield c
            with closing(sqlite3.connect(data/"community.sqlite")) as blocker, concurrent.futures.ThreadPoolExecutor(1) as pool, patch.object(api, "session", watched_session):
                blocker.execute("BEGIN IMMEDIATE")
                result=pool.submit(api.action, Response(), {"action":"leave"}, {"id":1})
                try:
                    self.assertTrue(waiting.wait(2))
                    # The 15s fill deadline passed while waiting for the writer.
                    clock.time.return_value=116
                finally:
                    blocker.commit()
                with self.assertRaises(HTTPException) as ex:
                    result.result(timeout=3)
                self.assertEqual(ex.exception.status_code, 400)
            # Re-initialize as a restarted worker; the linked timeout transition
            # survived rejection of the stale leave, no duplicate deal on read.
            api._initialized=None
            with session() as c:
                stored=json.loads(api.val(c, "room2"))
                self.assertEqual(stored["phase"], "playing")
                self.assertEqual((stored["seats"][0],len(stored["seats"])),(1,3))
                self.assertEqual(stored["round_id"],1)
                before=stored["version"]
                api.roomscope(c,1,116,True)
                self.assertEqual(json.loads(api.val(c,"room2"))["version"],before)
