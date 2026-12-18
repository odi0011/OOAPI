"""Cross-cache ranking consistency; isolated append-only fixtures with an independent oracle."""
import collections
import datetime as dt
import random
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app import community_api as api, db, usage

DAY = "2026-12-19"
TZ8 = dt.timezone(dt.timedelta(hours=8))


class RankSnapshot(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        path = Path(td.name) / "synthetic.db"
        pp = patch.object(db, "DB_PATH", path)
        pp.start()
        self.addCleanup(pp.stop)
        # id and columns have the same relevant constraints as gateway_db.
        with closing(sqlite3.connect(path)) as c:
            c.execute("""CREATE TABLE gateway_usage_logs(
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,created_at TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL,completion_tokens INTEGER NOT NULL,
                cache_read_tokens INTEGER NOT NULL,cache_write_tokens INTEGER NOT NULL,
                status_code INTEGER NOT NULL,error TEXT NOT NULL)""")

    def put(self, rows):
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            c.executemany("""INSERT INTO gateway_usage_logs(user_id,created_at,prompt_tokens,
                completion_tokens,cache_read_tokens,cache_write_tokens,status_code,error)
                VALUES (?,?,?,?,?,?,?,?)""", rows)
            c.commit()

    def test_late_entry_cannot_overtake_first_in_an_old_cached_snapshot(self):
        # All writer timestamps are identical to one second; a time watermark cannot fix this.
        stamp = DAY + " 10:00:00"
        self.put([(u, stamp, 100, 0, 0, 0, 200, "") for u in range(1, 21)]
                 + [(21, stamp, 1, 0, 0, 0, 200, "")])
        rows, meta = api.rank_snapshot(1, DAY)
        self.assertEqual(len(rows), 20)
        self.put([(21, stamp, 9999, 0, 0, 0, 200, "")])
        # Another page may get a fresh live self total before reading the cached board.
        self.assertEqual(api.own_tokens(21, DAY), 10000)
        old, mine = api.rank_snapshot(21, DAY)
        self.assertEqual(old, rows)
        self.assertEqual(mine["as_of"], meta["as_of"])
        self.assertEqual(mine["my_tokens"], 1)
        with patch.object(api.time, "monotonic", return_value=api.time.monotonic() + 16):
            new, mine = api.rank_snapshot(21, DAY)
        self.assertEqual(new[0], (21, 10000))
        self.assertEqual(mine["my_tokens"], 10000)

    def test_new_board_ignores_older_personal_cache_for_user_still_outside(self):
        stamp = DAY + " 11:00:00"
        self.put([(u, stamp, 100, 3, 1, 0, 200, "") for u in range(1, 21)]
                 + [(21, stamp, 5, 2, 3, 0, 200, "")])
        _, old = api.rank_snapshot(21, DAY)
        self.assertEqual(old["my_tokens"], 7)
        self.put([(21, stamp, 7, 6, 0, 0, 200, "")])
        with patch.object(api.time, "monotonic", return_value=api.time.monotonic() + 16):
            rows, mine = api.rank_snapshot(21, DAY)
        self.assertNotIn(21, dict(rows))
        self.assertEqual(mine["my_tokens"], 20)

    def test_writer_finishing_between_watermark_and_top_query_is_not_in_snapshot(self):
        # Keep the writer independent while a reader holds its snapshot.
        path=db.DB_PATH
        real=sqlite3.connect
        with closing(real(path)) as c:
            self.assertEqual(c.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        self.put([(u, DAY, 100, 0, 0, 0, 200, "") for u in range(1,21)]
                 + [(21,DAY,3,0,0,0,200,"")])
        writes=[]
        class Interleave(sqlite3.Connection):
            def execute(self,sql,params=()):
                if "AS n FROM gateway_usage_logs" in sql and not writes:
                    with closing(real(path)) as writer:
                        writer.execute("""INSERT INTO gateway_usage_logs VALUES
                            (NULL,21,?,10000,0,0,0,200,'')""", (DAY,))
                        writer.commit()
                    writes.append(True)
                return super().execute(sql,params)
        with patch.object(api.sqlite3,"connect",side_effect=lambda *a,**k: real(*a,factory=Interleave,**k)):
            top,meta=api.rank_snapshot(21,DAY)
        self.assertEqual(writes,[True])
        self.assertNotIn(21,dict(top))
        self.assertEqual(meta["my_tokens"],3)
        self.assertEqual(api.own_tokens(21,DAY),10003)

    def test_seeded_daily_aggregates_against_timezone_and_protocol_oracle(self):
        # Raw provider examples encoded independently of the community SUM.
        formats = [
            ({"prompt_tokens":100, "completion_tokens":5,
              "prompt_tokens_details":{"cached_tokens":80}}, 105),
            ({"input_tokens":10, "output_tokens":5,
              "cache_read_input_tokens":50,"cache_creation_input_tokens":30}, 95),
            ({"prompt_cache_miss_tokens":30,"prompt_cache_hit_tokens":70,"completion_tokens":4}, 104),
            ({"promptTokenCount":67,"cachedContentTokenCount":50,"candidatesTokenCount":2}, 69),
        ]
        # -1/0/86399/86400 relative to local midnight exercises both edges.
        utc = dt.datetime(2026,12,18,16,tzinfo=dt.timezone.utc)
        target = dt.date.fromisoformat(DAY)
        rng = random.Random(20261219)
        totals = collections.defaultdict(collections.Counter)
        inserts = []
        for i in range(1600):
            uid = rng.choice([None,0,-1] + list(range(1,46)))
            instant = utc + dt.timedelta(seconds=rng.choice([-1,0,1,86399,86400,86401]))
            raw, n = formats[i % len(formats)]
            status, err = rng.choice([(200,""),(299,""),(200,"upstream error"),(429,"retry"),(499,"cancel"),(503,"retry")])
            u = usage.extract(raw)
            local = instant.astimezone(TZ8)
            inserts.append((uid,local.strftime("%Y-%m-%d %H:%M:%S"),u["prompt_tokens"],
                u["completion_tokens"],u["cache_read_tokens"],u["cache_write_tokens"],status,err))
            if uid and uid>0 and 200<=status<300 and not err:
                totals[local.date()][uid] += n
        self.put(inserts)
        for delta in (-1,0,1,2):
            day=target+dt.timedelta(days=delta)
            counts=totals[day]
            leaders=sorted(counts.items(),key=lambda v:(-v[1],v[0]))[:20]
            for uid in range(1,48):
                rows,meta=api.rank_snapshot(uid,day.isoformat())
                self.assertEqual((rows,meta["my_tokens"]),(leaders,counts[uid]))
