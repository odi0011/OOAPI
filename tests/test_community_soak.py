"""Virtual-clock soak and consistency tests for the community arcade.

Only temporary databases, fake headers and an injected clock are used. Every
game is advanced through public HTTP calls plus controlled clock jumps; no
wall-clock sleeps or background workers are involved.
"""
import json
import random
import sqlite3
import tempfile
import time as real_time
import types
import unittest
from collections import OrderedDict
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from app import auth, community_api as api, community_games as g, db

START_CLOCK = datetime(2026, 12, 19, 12, 0, 0, tzinfo=db.TZ).timestamp()


class CommunitySoak(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        for attr, value in (("DATA_DIR", folder), ("DB_PATH", folder / "panel.db")):
            p = patch.object(db, attr, value)
            p.start()
            self.addCleanup(p.stop)
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            c.execute("CREATE TABLE gateway_usage_logs(user_id,prompt_tokens,"
                      "completion_tokens,created_at,status_code,error)")
            c.execute("CREATE TABLE users(id INTEGER PRIMARY KEY,username,avatar,"
                      "enabled,balance_od,email)")
            c.executemany("INSERT INTO users VALUES(?,?,?,?,?,?)", [
                (1, "溪桥", "/static/avatars/lorelei-01.svg", 1, 151, "private1@example.test"),
                (2, "Alice", "/static/avatars/lorelei-02.svg", 1, 999, "private2@example.test"),
                (3, "Pine", "", 1, 87, "private3@example.test"),
                (4, "Maple", "", 1, 0, "private4@example.test"),
                (5, "Cedar", "", 1, 12.5, "private5@example.test"),
                (6, "Ash", "", 1, 33, "private6@example.test"),
                (7, "Birch", "", 1, 44, "private7@example.test"),
                (8, "Elm", "", 1, 55, "private8@example.test"),
            ])
            c.commit()
        self.initial_balances = self._balances()
        for obj, name, value in (
            (api, "_initialized", None),
            (api, "_rank_cache", (None, None, 0, 0, ([], 0))),
            (api, "_own_cache", OrderedDict()),
        ):
            p = patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.clock = START_CLOCK
        fake_clock = types.SimpleNamespace(time=lambda: self.clock,
                                           monotonic=real_time.monotonic)
        p = patch.object(api, "time", fake_clock)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(
            db, "today_str",
            lambda: datetime.fromtimestamp(self.clock, db.TZ).strftime("%Y-%m-%d"),
        )
        p.start()
        self.addCleanup(p.stop)
        app = FastAPI()
        app.include_router(api.router)

        def who(x_test_uid: int = Header(0)):
            if not x_test_uid:
                raise HTTPException(401)
            return {"id": x_test_uid, "role": "superadmin" if x_test_uid == 99 else "user"}

        app.dependency_overrides[auth.get_current_user] = who
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def _balances(self):
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            return c.execute("SELECT id,balance_od FROM users ORDER BY id").fetchall()

    def q(self, uid=1, path="rooms/ddz", method="GET", body=None):
        return self.client.request(
            method, "/api/community/" + path, json=body,
            headers={"x-test-uid": str(uid)},
        )

    def act(self, uid, name, data=None):
        r = self.q(uid).json()
        body = dict(version=r["version"], action=name, stage=r["stage"],
                    round_id=r["round_id"])
        if data:
            body.update(data)
        return self.q(uid, "rooms/ddz/action", "POST", body)

    def stored(self):
        with api.session() as c:
            return json.loads(api.val(c, "room2"))

    def join(self, uid):
        r = self.act(uid, "join")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _play_turn(self, uid):
        view = self.q(uid).json()
        opts = view["valid_actions"]
        if "play" in opts and view["hint_cards"]:
            r = self.act(uid, "play", {"cards": view["hint_cards"]})
        elif "pass" in opts:
            r = self.act(uid, "pass")
        else:
            self.fail(f"no legal play action for {uid}: {opts}")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def advance_to_next_event(self):
        """Move the injected clock to the next stored deadline/bot action."""
        state = self.stored()
        target = state["deadline"]
        if state.get("bot_at"):
            target = min(target, state["bot_at"])
        self.clock = max(self.clock, target) + 0.001

    def drive_round(self, humans, *, timeout_only=False, offline=(),
                    stop_stage=None, stages=None, viewer=90, max_steps=500):
        """Drive the active round through HTTP until settlement/cooldown."""
        self.assertLess(max_steps, 2000)
        offline = set(offline)
        steps = 0
        while True:
            steps += 1
            self.assertLess(steps, max_steps, "round did not terminate")
            r = self.q(viewer)
            self.assertEqual(r.status_code, 200, r.text)
            view = r.json()
            stage = view["stage"] or "waiting"
            if stages is not None:
                stages.add(stage)
            if stop_stage is not None and view["phase"] == "playing" and stage == stop_stage:
                return view
            if view["phase"] == "cooldown" or stage == "done":
                return view
            if stage in ("deal", "settling"):
                self.advance_to_next_event()
                continue
            if stage == "double":
                if timeout_only:
                    self.advance_to_next_event()
                    continue
                state = self.stored()
                for uid in state["seats"]:
                    if uid <= 0 or uid not in humans or uid in offline:
                        continue
                    uview = self.q(uid).json()
                    if "double0" in uview["valid_actions"]:
                        rr = self.act(uid, "double0")
                        self.assertEqual(rr.status_code, 200, rr.text)
                after = self.q(viewer).json()
                if after["stage"] == "double":
                    self.advance_to_next_event()
                continue
            state = self.stored()
            turn = view["turn"]
            actor = state["seats"][turn] if 0 <= turn < len(state["seats"]) else 0
            if stage in ("bid", "rob"):
                if timeout_only or actor <= 0 or actor not in humans or actor in offline:
                    self.advance_to_next_event()
                    continue
                action = "call" if stage == "bid" else "no_rob"
                rr = self.act(actor, action)
                self.assertEqual(rr.status_code, 200, rr.text)
                continue
            if stage == "play":
                is_auto = (view["players"][turn]["auto"]
                           if 0 <= turn < len(view["players"]) else False)
                if (timeout_only or actor <= 0 or actor not in humans
                        or actor in offline or is_auto):
                    self.advance_to_next_event()
                    continue
                self._play_turn(actor)
                continue
            self.fail("unexpected stage " + repr(stage))

    def assert_settled(self, view):
        self.assertEqual((view["phase"], view["stage"]), ("cooldown", "done"))
        deltas = [row["delta"] for row in view["settlement"]]
        self.assertEqual(len(deltas), 3)
        self.assertEqual(sum(deltas), 0)
        self.assertTrue(view["result"] in ("地主获胜", "农民获胜"))
        return deltas

    def test_three_humans_complete_three_games_without_drift(self):
        seeds = (20261219, 20261220, 20261221)
        last_version = -1
        for index, seed in enumerate(seeds):
            if index:
                cooldown = self.q(90).json()
                self.assertEqual(cooldown["phase"], "cooldown")
                self.clock = cooldown["cooldown_until"]
                waiting = self.q(90).json()
                self.assertEqual((waiting["phase"], waiting["stage"],
                                  waiting["occupied"], waiting["queued"]),
                                 ("waiting", "waiting", 0, 0))
            with patch.object(g, "RNG", random.Random(seed)):
                for uid in (1, 2, 3):
                    joined = self.join(uid)
                    self.assertEqual(joined["queued"], 0)
                self.assertEqual(self.stored()["phase"], "playing")
                view = self.drive_round([1, 2, 3])
            deltas = self.assert_settled(view)
            self.assertEqual(view["round_id"], index + 1)
            self.assertGreater(view["version"], last_version)
            last_version = view["version"]
            for seat, uid in enumerate((1, 2, 3)):
                own = self.q(uid).json()
                self.assertEqual(own["version"], view["version"])
                self.assertEqual(own["round_id"], view["round_id"])
                self.assertEqual([row["delta"] for row in own["settlement"]], deltas)
                self.assertEqual(own["my_delta"], own["settlement"][seat]["delta"])
                self.assertNotIn("balance", own)
            for _ in range(3):
                again = self.q(1).json()
                self.assertEqual(again["version"], view["version"])
                self.assertEqual([row["delta"] for row in again["settlement"]], deltas)
        self.assertEqual(self._balances(), self.initial_balances)
        with api.session() as c:
            self.assertFalse(c.execute(
                "SELECT 1 FROM sqlite_master WHERE name='people'").fetchone())

    def test_one_human_two_robots_full_games(self):
        for seed in (7101, 7102):
            with patch.object(g, "RNG", random.Random(seed)):
                first = self.join(1)
                self.assertEqual((first["phase"], first["occupied"], first["robots"]),
                                 ("waiting", 1, 0))
                self.clock = first["matched_at"] + first["fill_seconds"]
                started = self.q(1).json()
                self.assertEqual((started["phase"], started["stage"],
                                  started["occupied"], started["robots"]),
                                 ("playing", "deal", 3, 2))
                state = self.stored()
                self.assertEqual(sum(uid < 0 for uid in state["seats"]), 2)
                self.assertEqual(sum(uid > 0 for uid in state["seats"]), 1)
                view = self.drive_round([1])
                deltas = self.assert_settled(view)
                self.assertEqual(sum(row["bot"] for row in view["settlement"]), 2)
                self.assertEqual(sum(not row["bot"] for row in view["settlement"]), 1)
                for uid in (2, 3, 4, 5, 6, 7, 8):
                    self.assertEqual(self.q(uid).json()["hand"], [])
                own = self.q(1).json()
                self.assertEqual([row["delta"] for row in own["settlement"]], deltas)
                self.assertEqual(own["my_delta"], own["settlement"][0]["delta"])
                self.assertEqual(sum(row["mine"] for row in own["settlement"]), 1)
                cooldown = self.q(1).json()
                self.assertEqual(cooldown["cooldown_until"], view["cooldown_until"])
                self.clock = cooldown["cooldown_until"]
                reset = self.q(1).json()
                self.assertEqual((reset["phase"], reset["occupied"], reset["robots"]),
                                 ("waiting", 0, 0))
        self.assertEqual(self._balances(), self.initial_balances)

    def test_two_humans_one_robot_full_games(self):
        for seed in (8201, 8202):
            with patch.object(g, "RNG", random.Random(seed)):
                first = self.join(1)
                self.clock = first["matched_at"] + 5
                second = self.join(2)
                self.assertEqual((second["phase"], second["occupied"], second["robots"]),
                                 ("waiting", 2, 0))
                self.assertEqual(second["matched_at"], first["matched_at"])
                self.clock = second["matched_at"] + second["fill_seconds"]
                started = self.q(2).json()
                self.assertEqual((started["phase"], started["robots"],
                                  started["occupied"]), ("playing", 1, 3))
                self.assertEqual(sum(uid > 0 for uid in self.stored()["seats"]), 2)
                view = self.drive_round([1, 2])
                deltas = self.assert_settled(view)
                self.assertEqual(sum(row["bot"] for row in view["settlement"]), 1)
                for uid in (1, 2):
                    own = self.q(uid).json()
                    self.assertEqual(sum(row["mine"] for row in own["settlement"]), 1)
                    self.assertEqual([row["delta"] for row in own["settlement"]], deltas)
                cooldown = self.q(2).json()
                self.clock = cooldown["cooldown_until"]
                reset = self.q(2).json()
                self.assertEqual((reset["phase"], reset["occupied"], reset["robots"]),
                                 ("waiting", 0, 0))
        self.assertEqual(self._balances(), self.initial_balances)

    def test_timeout_and_hosting_auto_reach_settlement(self):
        with patch.object(g, "RNG", random.Random(9301)):
            for uid in (1, 2, 3):
                self.join(uid)
            stages = set()
            timed_out = self.drive_round([1, 2, 3], timeout_only=True, stages=stages)
            self.assert_settled(timed_out)
            self.assertTrue({"deal", "bid", "rob", "double", "play",
                             "settling", "done"} <= stages)
            self.clock = timed_out["cooldown_until"]
            self.assertEqual(self.q(90).json()["phase"], "waiting")
        with patch.object(g, "RNG", random.Random(9302)):
            for uid in (1, 2, 3):
                self.join(uid)
            view = self.drive_round([1, 2, 3], stop_stage="play")
            state = self.stored()
            turn = state["turn"]
            actor = state["seats"][turn]
            self.assertGreater(actor, 0)
            r = self.act(actor, "auto_on")
            self.assertEqual(r.status_code, 200, r.text)
            before = self.q(90).json()
            self.clock += 2.6  # above the configured bot_max_ms ceiling, below 25s turn timeout
            progressed = self.q(90).json()
            changed = (
                progressed["version"] != before["version"]
                or progressed["turn"] != before["turn"]
                or progressed["table_cards"] != before["table_cards"]
                or [p["count"] for p in progressed["players"]]
                != [p["count"] for p in before["players"]]
            )
            self.assertTrue(changed, "hosted turn did not act before the deadline")
            for uid in (1, 2, 3):
                uv = self.q(uid).json()
                if "auto_on" in uv["valid_actions"]:
                    rr = self.act(uid, "auto_on")
                    self.assertEqual(rr.status_code, 200, rr.text)
            stages = set()
            auto_done = self.drive_round([1, 2, 3], timeout_only=True, stages=stages)
            self.assert_settled(auto_done)
            self.assertTrue({"play", "settling", "done"} <= stages)
            self.assertTrue(all(row["auto"] for row in auto_done["players"]))

    def test_disconnect_reconnect_resumes_same_round_and_hand(self):
        with patch.object(g, "RNG", random.Random(4401)):
            for uid in (1, 2, 3):
                self.join(uid)
            view = self.drive_round([1, 2, 3], stop_stage="play")
            round_id = view["round_id"]
            state = self.stored()
            seat2 = state["seats"].index(2)
            initial_hand = self.q(2).json()["hand"]
            self.assertTrue(initial_hand)
            timeout_seen = False
            for _ in range(80):
                here = self.q(90).json()
                if here["phase"] == "cooldown" or here["stage"] == "done":
                    break
                state = self.stored()
                if here["stage"] != "play":
                    self.clock = max(self.clock, here["deadline"]) + 0.001
                    continue
                actor = state["seats"][here["turn"]]
                if actor == 2:
                    # Disconnected player does not poll; another viewer lets the
                    # server expire their turn instead of replaying any action.
                    self.clock = max(self.clock, here["deadline"]) + 0.001
                    after = self.q(90).json()
                    self.assertNotEqual(after["version"], here["version"])
                    timeout_seen = True
                    break
                self._play_turn(actor)
            self.assertTrue(timeout_seen, "disconnected player never timed out")
            during = self.stored()
            self.assertEqual(during["round_id"], round_id)
            reconnected = self.q(2).json()
            self.assertEqual(reconnected["round_id"], round_id)
            self.assertEqual(reconnected["version"], during["version"])
            self.assertEqual(reconnected["hand"], during["hands"][seat2])
            self.assertTrue(reconnected["hand"])
            self.assertTrue(reconnected["seated"])
            self.assertEqual(reconnected["hand"], sorted(reconnected["hand"]))
            self.assertEqual(self.q(90).json()["hand"], [])
            final = self.drive_round([1, 2, 3])
            deltas = self.assert_settled(final)
            self.assertEqual(final["round_id"], round_id)
            self.assertEqual([row["delta"] for row in self.q(2).json()["settlement"]],
                             deltas)

    def test_queue_fifo_dedupe_leave_backfill_and_cooldown(self):
        with patch.object(g, "RNG", random.Random(5501)):
            for uid in (1, 2, 3):
                self.join(uid)
            first = self.join(4)
            self.assertEqual((first["phase"], first["occupied"], first["queued"],
                              first["position"], first["seated"]),
                             ("playing", 3, 1, 1, False))
            again = self.join(4)
            self.assertEqual((again["queued"], again["position"]), (1, 1))
            self.assertEqual(self.join(5)["position"], 2)
            self.assertEqual(self.join(6)["position"], 3)
            self.assertEqual(self.stored()["queue"], [4, 5, 6])
            # A legacy/duplicate queue entry is collapsed without changing FIFO order.
            with api.session() as c:
                state = json.loads(api.val(c, "room2"))
                state["queue"].append(4)
                api.save(c, "room2", state)
            self.assertEqual(self.q(5).json()["position"], 2)
            self.assertEqual(self.stored()["queue"], [4, 5, 6])
            # Leaving the queue lets later waiters move up; the freed tail can refill.
            left = self.act(4, "leave")
            self.assertEqual(left.status_code, 200, left.text)
            self.assertEqual(left.json()["position"], 0)
            self.assertEqual(self.stored()["queue"], [5, 6])
            self.assertEqual(self.join(7)["position"], 3)
            self.assertEqual([self.q(uid).json()["position"] for uid in (5, 6, 7)],
                             [1, 2, 3])
            # A seated player cannot leave an active round.
            refused = self.act(1, "leave")
            self.assertEqual(refused.status_code, 400)
            self.assertEqual(self.stored()["seats"], [1, 2, 3])
            done = self.drive_round([1, 2, 3])
            deltas = self.assert_settled(done)
            self.assertEqual(done["queued"], 3)
            old = self.q(1).json()
            self.assertFalse(old["seated"])
            self.assertIn("join", old["valid_actions"])
            self.assertNotIn("leave", old["valid_actions"])
            waiter = self.q(5).json()
            self.assertIn("leave", waiter["valid_actions"])
            self.assertNotIn("join", waiter["valid_actions"])
            before_deadline = done["cooldown_until"] - 0.01
            self.clock = before_deadline
            still = self.q(90).json()
            self.assertEqual((still["phase"], still["version"]), ("cooldown", done["version"]))
            self.assertEqual([row["delta"] for row in still["settlement"]], deltas)
            # Queue departures during cooldown shift waiters; old players requeue.
            self.assertEqual(self.act(5, "leave").status_code, 200)
            self.assertEqual(self.stored()["queue"], [6, 7])
            requeued = self.act(1, "join")
            self.assertEqual(requeued.status_code, 200, requeued.text)
            self.assertEqual(requeued.json()["position"], 3)
            self.assertEqual(self.join(8)["position"], 4)
            self.assertEqual(self.stored()["queue"], [6, 7, 1, 8])
            version_before_reset = self.stored()["version"]
            self.clock = done["cooldown_until"]
            started = self.q(90).json()
            self.assertEqual((started["phase"], started["stage"]),
                             ("playing", "deal"))
            self.assertEqual(started["round_id"], done["round_id"] + 1)
            self.assertEqual(started["version"], version_before_reset + 1)
            state = self.stored()
            self.assertEqual(state["seats"], [6, 7, 1])
            self.assertEqual(state["queue"], [8])
            self.assertEqual(self.q(90).json()["version"], started["version"])
            self.assertFalse(self.q(2).json()["seated"])
            self.assertFalse(self.q(3).json()["seated"])

    def test_waiting_leave_frees_seat_and_duplicate_join_is_noop(self):
        self.join(1)
        self.join(2)
        duplicate = self.join(2)
        self.assertTrue(duplicate["seated"])
        self.assertEqual((duplicate["queued"], duplicate["position"]), (0, 0))
        left = self.act(1, "leave")
        self.assertEqual(left.status_code, 200, left.text)
        self.assertFalse(left.json()["seated"])
        self.assertEqual(left.json()["occupied"], 1)
        late = self.join(3)
        self.assertTrue(late["seated"])
        self.assertEqual((late["occupied"], late["queued"]), (2, 0))
        with patch.object(g, "RNG", random.Random(5601)):
            started = self.join(4)
            self.assertEqual((started["phase"], started["occupied"]),
                             ("playing", 3))
            self.assertEqual(self.stored()["seats"], [2, 3, 4])

    def test_advance_dedupes_queue_and_never_seats_same_user_twice(self):
        cfg = dict(g.DEFAULT_CFG, enabled=False)
        state = g.fresh()
        now = 1000.0
        state.update(seats=[1, 2], queue=[1, 2, 3, 3], seen={"1": now, "2": now, "3": now})
        api.advance(None, state, now, cfg)
        self.assertEqual(state["seats"], [1, 2, 3])
        self.assertEqual(state["queue"], [])
        self.assertEqual(state["phase"], "playing")
        state = g.fresh()
        state.update(seats=[], queue=[1, 2, 1, 3],
                     seen={"1": now, "2": now, "3": now - 80})
        api.advance(None, state, now, cfg)
        self.assertEqual(state["seats"], [1, 2])
        self.assertEqual(state["queue"], [])
        self.assertEqual(state["phase"], "waiting")

    def test_repeated_advance_and_settlement_are_idempotent(self):
        now = self.clock
        state = g.fresh()
        state["seats"] = [1, 2, 3]
        g.start(state, now, g.DEFAULT_CFG, [])
        state.update(phase="cooldown", stage="done", deadline=now + g.COOLDOWN,
                     landlord=0, winners=[0], result="地主获胜", multiplier=15,
                     doubles=[1, 1, 1], version=7, round_id=1,
                     queue=[4], seen={"4": now}, matched_at=now)
        state["settlement"] = g.round_scores(state)
        with api.session() as c:
            api.save(c, "room2", state)
        view = self.q(1).json()
        self.assertEqual((view["phase"], view["version"]), ("cooldown", 7))
        deltas = self.assert_settled(view)
        self.assertEqual(deltas, [30, -15, -15])
        for _ in range(4):
            again = self.q(1).json()
            self.assertEqual((again["version"], again["settlement"]),
                             (view["version"], view["settlement"]))
        with api.session() as c:
            stored = json.loads(api.val(c, "room2"))
            cfg = json.loads(api.val(c, "cfg"))
            snapshot = json.dumps(stored, sort_keys=True)
            for _ in range(5):
                api.advance(c, stored, now, cfg)
                self.assertEqual(json.dumps(stored, sort_keys=True), snapshot)
            self.assertEqual(sum(stored["settlement"]), 0)
        refused = self.act(1, "play", {"cards": []})
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(self.stored()["settlement"], state["settlement"])
        self.clock = state["deadline"]
        reset = self.q(1).json()
        self.assertEqual((reset["phase"], reset["stage"], reset["version"]),
                         ("waiting", "waiting", 8))
        self.assertEqual(reset["settlement"], [])
        self.assertEqual(reset["seated"], False)
        repeated = self.q(1).json()
        self.assertEqual(repeated["version"], reset["version"])
        self.assertEqual(self.stored()["seats"], [4])

    def test_daily_leaderboard_boundary_and_robots_not_ranked(self):
        midnight_19 = datetime(2026, 12, 19, 23, 59, 59, tzinfo=db.TZ)
        rows = [
            (1, "2026-12-19 23:59:59", 5, 5, 200, ""),
            (2, "2026-12-19 23:59:59", 20, 30, 200, ""),
            (1, "2026-12-20 00:00:00", 7, 3, 200, ""),
            (2, "2026-12-20 00:00:00", 100, 1, 200, ""),
            (3, "2026-12-19 12:00:00", 999, 0, 429, "limited"),
            (3, "2026-12-19 12:00:00", 999, 0, 200, "stream failed"),
            (-1, "2026-12-19 12:00:00", 999999, 0, 200, ""),
            (-2, "2026-12-20 00:00:00", 999999, 0, 200, ""),
            (0, "2026-12-19 12:00:00", 888, 0, 200, ""),
        ]
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            c.executemany(
                "INSERT INTO gateway_usage_logs"
                "(user_id,created_at,prompt_tokens,completion_tokens,status_code,error)"
                " VALUES(?,?,?,?,?,?)", rows)
            c.commit()
        self.clock = midnight_19.timestamp()
        day19 = self.q(1, "lobby").json()
        self.assertEqual((day19["date"], day19["timezone"]), ("2026-12-19", "Asia/Shanghai"))
        self.assertEqual([row["tokens"] for row in day19["leaders"]], [50, 10])
        self.assertEqual([row["mine"] for row in day19["leaders"]], [False, True])
        self.assertTrue(all(row["name"].startswith("牌友·") for row in day19["leaders"]))
        self.assertEqual(day19["ranking"]["my_tokens"], 10)
        self.assertEqual(self.q(3, "lobby").json()["ranking"]["my_tokens"], 0)
        self.clock += 1
        day20 = self.q(1, "lobby").json()
        self.assertEqual(day20["date"], "2026-12-20")
        self.assertEqual([row["tokens"] for row in day20["leaders"]], [101, 10])
        self.assertEqual(day20["ranking"]["my_tokens"], 10)
        # Start a 1-human + 2-bot table and prove robots stay out of ranks and wallets.
        self.clock = datetime(2026, 12, 20, 12, 0, 0, tzinfo=db.TZ).timestamp()
        with patch.object(g, "RNG", random.Random(6401)):
            first = self.join(4)
            self.clock = first["matched_at"] + first["fill_seconds"]
            played = self.q(4).json()
            self.assertEqual((played["phase"], played["robots"]), ("playing", 2))
            self.assertTrue(all(uid < 0 for uid in self.stored()["seats"] if uid < 0))
            lobby = self.q(4, "lobby").json()
            self.assertEqual(lobby["rooms"][0]["robots"], 2)
            self.assertEqual([row["tokens"] for row in lobby["leaders"]], [101, 10])
            self.assertNotIn("栗子", json.dumps(lobby["leaders"], ensure_ascii=False))
            self.assertNotIn("balance", lobby)
        self.assertEqual(self._balances(), self.initial_balances)
        with api.session() as c:
            self.assertFalse(c.execute(
                "SELECT 1 FROM sqlite_master WHERE name='people'").fetchone())

    def test_kv_queries_use_index_and_schema_migration_is_idempotent(self):
        # Existing installs had kv with no explicit index; first request migrates it.
        path = db.DATA_DIR / "community.sqlite"
        with closing(sqlite3.connect(path)) as c:
            c.execute("CREATE TABLE kv(k TEXT PRIMARY KEY,v TEXT NOT NULL)")
            c.execute("INSERT INTO kv VALUES('salt','legacy-salt')")
            c.execute("INSERT INTO kv VALUES('cfg',?)", (json.dumps(g.DEFAULT_CFG),))
            c.commit()
        self.assertEqual(self.q(1, "lobby").status_code, 200)
        with closing(sqlite3.connect(path)) as c:
            names = [row[0] for row in c.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='kv'")]
            self.assertIn("idx_community_kv_key", names)
            self.assertEqual(c.execute("SELECT v FROM kv WHERE k='salt'").fetchone()[0],
                             "legacy-salt")
            before_rows = c.execute("SELECT k,v FROM kv ORDER BY k").fetchall()
            for sql, args in (
                ("SELECT v FROM kv WHERE k=?", ("salt",)),
                ("UPDATE kv SET v=? WHERE k=?", ("{}", "cfg")),
                ("SELECT v FROM kv INDEXED BY idx_community_kv_key WHERE k=?", ("room2",)),
            ):
                plan = " ".join(str(row[-1]) for row in c.execute(
                    "EXPLAIN QUERY PLAN " + sql, args))
                self.assertIn("SEARCH kv USING", plan, (sql, plan))
                self.assertNotIn("SCAN kv", plan, (sql, plan))
            c.execute("UPDATE kv SET v=? WHERE k=?", (before_rows[0][1], "cfg"))
            c.commit()
            api.schema(c)
            api.schema(c)
            after_rows = c.execute("SELECT k,v FROM kv ORDER BY k").fetchall()
            self.assertEqual(after_rows, before_rows)
            names = [row[0] for row in c.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='kv'")]
            self.assertEqual(names.count("idx_community_kv_key"), 1)


if __name__ == "__main__":
    unittest.main()
