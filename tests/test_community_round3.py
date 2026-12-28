"""Round-three community tests: bot levels, anti-abuse, settlement audit and self-heal.

Only temporary databases, fake identities and a virtual clock are used.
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


def card(rank, k=0):
    """One physical card for a 3..2 rank (13/14 are small/big joker)."""
    return 52 + rank - 13 if rank >= 13 else 4 * rank + k


class BotDifficulty(unittest.TestCase):
    def playing_state(self, hands=None, seats=(1, 2, -1), landlord=0, turn=0,
                      stage="play", table=(), last_actor=-1, passed=0, previous=1):
        s = g.fresh()
        s["seats"] = list(seats)
        g.start(s, 100, g.DEFAULT_CFG, ["System"])
        s.update(stage=stage, hands=hands or [[card(9), card(10)], [card(7)], [card(5)]],
                 landlord=landlord, doubles=[1, 1, 1], turn=turn,
                 table_cards=list(table), last_actor=last_actor, passed=passed,
                 plays=[1, 1, 1], deadline=125, bot_at=101,
                 history=[], public=[False, False, False])
        return s

    def test_default_normal_and_legacy_cfg_never_change_existing_policy(self):
        self.assertEqual(g.DEFAULT_CFG["bot_level"], "normal")
        legacy = {k: v for k, v in g.DEFAULT_CFG.items() if k != "bot_level"}
        self.assertEqual(g.normalize_cfg(legacy)["bot_level"], "normal")
        self.assertEqual(g.bot_level(legacy), "normal")
        self.assertEqual(g.bot_level({"bot_level": "bogus"}), "normal")
        # Existing endgame pass and own-win behavior are unchanged for normal.
        s = self.playing_state([[48], [12], [4, 32, 33, 34, 35]],
                               landlord=0, turn=2, table=[28], last_actor=1, passed=1)
        self.assertEqual(g.automatic_cards(s, 2), [])
        self.assertEqual(g.automatic_cards(s, 2, g.DEFAULT_CFG), [])
        s = self.playing_state([[48], [12], [52, 53]], landlord=0, turn=2,
                               table=[32], last_actor=0, passed=0)
        self.assertEqual(g.automatic_cards(s, 2), [52, 53])

    def test_hard_bid_rob_double_use_hand_strength(self):
        strong = [card(14), card(13), card(12), card(12, 1), card(11), card(11), card(10),
                  card(0), card(1), card(2), card(3), card(4), card(5), card(6), card(7), card(8), card(9)]
        weak = [card(r) for r in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 10, 11, 4, 5, 6, 7)]
        self.assertGreaterEqual(g.hand_strength(strong), 10)
        self.assertLess(g.hand_strength(weak), 8)
        for level, hand, bid, rob in (
            ("normal", weak, "call", None),
            ("easy", strong, "decline", "no_rob"),
            ("hard", strong, "call", "rob"),
            ("hard", weak, "decline", "no_rob"),
        ):
            cfg = dict(g.DEFAULT_CFG, bot_level=level)
            s = self.playing_state(seats=(-1, -2, -3), hands=[list(hand), list(hand), list(hand)],
                                   landlord=-1, turn=0, stage="bid")
            s.update(deadline=105, bot_at=105, bid_count=0, first=0, rob_left=[])
            self.assertTrue(g.tick(s, 105, cfg))
            self.assertEqual(s["label"][0], "叫地主" if bid == "call" else "不叫", level)
            if rob is not None:
                s = self.playing_state(seats=(-1, -2, -3), hands=[list(hand), list(hand), list(hand)],
                                       landlord=-1, turn=0, stage="rob")
                s.update(deadline=105, bot_at=105, rob_left=[0, 2, 1], multiplier=30)
                self.assertTrue(g.tick(s, 105, cfg))
                self.assertEqual(s["label"][0], "抢地主" if rob == "rob" else "不抢", level)
        for level, expected in (("easy", "double0"), ("normal", "double0"),
                                ("hard", "double4")):
            s = self.playing_state(seats=(-1, -2, -3),
                                   hands=[list(strong), list(weak), list(weak)],
                                   landlord=0, turn=-1, stage="double")
            self.assertEqual(g.bot_double_action(s, 0, dict(g.DEFAULT_CFG, bot_level=level)), expected)

    def test_hard_teamwork_and_landlord_endgames(self):
        hard = dict(g.DEFAULT_CFG, bot_level="hard")
        # Partner has two cards: normal competes, hard yields after landlord passed.
        s = self.playing_state([[48], [12, 13], [4, 32, 33, 34, 35]],
                               landlord=0, turn=2, table=[28], last_actor=1, passed=1)
        self.assertNotEqual(g.automatic_cards(s, 2, g.DEFAULT_CFG), [])
        self.assertEqual(g.automatic_cards(s, 2, hard), [])
        # Farmer leads immediately before a one-card partner: feed a single.
        hand = [card(0), card(0, 1), card(1), card(2), card(3), card(4)]
        s = self.playing_state(seats=(101, 202, -1), hands=[[card(12)], [card(12)], hand],
                               landlord=0, turn=2, table=[], last_actor=-1, passed=0)
        normal = g.automatic_cards(s, 2, g.DEFAULT_CFG)
        hard_move = g.automatic_cards(s, 2, hard)
        self.assertGreater(len(normal), 1)
        self.assertEqual(len(hard_move), 1)
        self.assertEqual(g.rank(hard_move[0]), 0)
        # Landlord facing a one-card farmer prefers a pair/multi card to a single.
        s = self.playing_state(seats=(-1, 202, 303),
                               hands=[[card(0), card(5), card(5, 1), card(7), card(9)], [card(3)], [card(4)]],
                               landlord=0, turn=0, table=[], last_actor=-1, passed=0)
        self.assertEqual(len(g.automatic_cards(s, 0, g.DEFAULT_CFG)), 1)
        self.assertEqual(len(g.automatic_cards(s, 0, hard)), 2)
        # Without a pair, play the highest single; highest reply blocks a one-card opponent.
        s = self.playing_state(seats=(-1, 202, 303),
                               hands=[[card(0), card(5), card(9)], [card(3)], [card(4)]],
                               landlord=0, turn=0, table=[], last_actor=-1, passed=0)
        self.assertEqual(g.rank(g.automatic_cards(s, 0, hard)[0]), 9)
        s = self.playing_state(seats=(-1, 202, 303),
                               hands=[[card(4), card(9), card(12)], [card(3)], [card(2), card(5), card(6)]],
                               landlord=0, turn=0, table=[card(2)], last_actor=2, passed=0)
        self.assertEqual(g.rank(g.automatic_cards(s, 0, g.DEFAULT_CFG)[0]), 4)
        self.assertEqual(g.rank(g.automatic_cards(s, 0, hard)[0]), 12)


class CommunityRound3(unittest.TestCase):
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

    def save(self, state):
        with api.session() as c:
            api.save(c, "room2", state)

    def join(self, uid):
        r = self.act(uid, "join")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def set_level(self, level):
        current = self.q(99, "settings").json()
        payload = dict(current, bot_level=level)
        r = self.q(99, "settings", "PUT", payload)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _play_turn(self, uid):
        view = self.q(uid).json()
        if "play" in view["valid_actions"] and view["hint_cards"]:
            r = self.act(uid, "play", {"cards": view["hint_cards"]})
        elif "pass" in view["valid_actions"]:
            r = self.act(uid, "pass")
        else:
            self.fail(f"no legal play action for {uid}: {view['valid_actions']}")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def advance_to_next_event(self):
        state = self.stored()
        target = state["deadline"]
        if state.get("bot_at"):
            target = min(target, state["bot_at"])
        self.clock = max(self.clock, target) + 0.001

    def drive_round(self, humans, *, timeout_only=False, viewer=90,
                    max_steps=500):
        humans = set(humans)
        steps = 0
        while True:
            steps += 1
            self.assertLess(steps, max_steps, "round did not terminate")
            r = self.q(viewer)
            self.assertEqual(r.status_code, 200, r.text)
            view = r.json()
            stage = view["stage"] or "waiting"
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
                    if uid <= 0 or uid not in humans:
                        continue
                    uview = self.q(uid).json()
                    if "double0" in uview["valid_actions"]:
                        self.assertEqual(self.act(uid, "double0").status_code, 200)
                if self.q(viewer).json()["stage"] == "double":
                    self.advance_to_next_event()
                continue
            state = self.stored()
            turn = view["turn"]
            actor = state["seats"][turn] if 0 <= turn < len(state["seats"]) else 0
            if stage in ("bid", "rob"):
                if timeout_only or actor <= 0 or actor not in humans:
                    self.advance_to_next_event()
                    continue
                action = "call" if stage == "bid" else "no_rob"
                rr = self.act(actor, action)
                self.assertEqual(rr.status_code, 200, rr.text)
                continue
            if stage == "play":
                is_auto = (view["players"][turn]["auto"]
                           if 0 <= turn < len(view["players"]) else False)
                if timeout_only or actor <= 0 or actor not in humans or is_auto:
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
        self.assertEqual(sum(row["bot"] for row in view["settlement"])
                         + sum(not row["bot"] for row in view["settlement"]), 3)
        return deltas

    def finish_one_bot_round(self, seed, level=None):
        if level:
            self.set_level(level)
        with patch.object(g, "RNG", random.Random(seed)):
            first = self.join(1)
            if first["phase"] == "waiting":
                self.clock = first["matched_at"] + first["fill_seconds"]
                started = self.q(1).json()
                self.assertEqual((started["phase"], started["robots"]), ("playing", 2))
            view = self.drive_round([1])
            deltas = self.assert_settled(view)
        return view, deltas

    def audits(self, uid=99, path="audit/settlements", **params):
        query = "&".join(f"{k}={v}" for k, v in params.items())
        return self.q(uid, path + ("?" + query if query else ""))

    def test_settings_difficulty_contract_and_legacy_compatibility(self):
        defaults = self.q(99, "settings").json()
        self.assertEqual(defaults["bot_level"], "normal")
        for bad in ("impossible", None, 2):
            r = self.q(99, "settings", "PUT", {**defaults, "bot_level": bad})
            self.assertEqual(r.status_code, 422, (bad, r.text))
        saved = self.q(99, "settings", "PUT", {**defaults, "bot_level": "HARD"})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["bot_level"], "hard")
        via_alias = self.q(99, "settings", "PUT",
                           {**{k: v for k, v in defaults.items() if k != "bot_level"},
                            "difficulty": "简单"})
        self.assertEqual(via_alias.status_code, 200)
        self.assertEqual(via_alias.json()["bot_level"], "easy")
        # Legacy stored config has no bot_level and keeps its exact shape; play defaults to normal.
        legacy = {k: v for k, v in defaults.items() if k != "bot_level"}
        with api.session() as c:
            api.save(c, "cfg", legacy)
        self.assertEqual(self.q(99, "settings").json(), legacy)
        # Legacy client PUT remains accepted, then clear the room for a clean round.
        old_put = {**legacy, "fill_seconds": 16}
        r = self.q(99, "settings", "PUT", old_put)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("bot_level", r.json())
        started = self.act(1, "join")
        self.assertEqual(started.status_code, 200)
        with patch.object(g, "RNG", random.Random(5510)):
            self.clock = self.q(1).json()["matched_at"] + 16
            view = self.q(1).json()
            self.assertEqual(view["phase"], "playing")
            self.assertEqual(self.drive_round([1])["stage"], "done")

    def test_bot_levels_full_virtual_rounds_and_audit(self):
        completed = 0
        for level, seeds in (("easy", (3001,)), ("normal", (3002,)),
                             ("hard", (3003, 3004))):
            for seed in seeds:
                view, deltas = self.finish_one_bot_round(seed, level)
                self.assertEqual(sum(row["bot"] for row in view["settlement"]), 2)
                self.assertEqual(len([x for x in view["settlement"] if not x["bot"]]), 1)
                completed += 1
                self.clock = view["cooldown_until"]
                self.assertEqual(self.q(1).json()["phase"], "waiting")
        self.assertEqual(completed, 4)
        audit = self.audits().json()
        self.assertEqual(len(audit["records"]), 4)
        self.assertTrue(all(r["zero_sum"] and r["delta_sum"] == 0 and not r["anomalies"]
                            for r in audit["records"]))
        self.assertEqual(self.audits(path="audit/heals").json()["records"], [])

    def test_settlement_audit_privacy_query_and_idempotency(self):
        view, deltas = self.finish_one_bot_round(4001, "normal")
        round_id = view["round_id"]
        # Repeated reads and direct advance calls cannot duplicate or alter the audit.
        for _ in range(4):
            again = self.q(1).json()
            self.assertEqual([row["delta"] for row in again["settlement"]], deltas)
        with api.session() as c:
            stored = json.loads(api.val(c, "room2"))
            cfg = api.effective_cfg(c)
            for _ in range(4):
                api.advance(c, stored, self.clock, cfg)
            self.assertEqual(json.loads(api.val(c, "room2")), stored)
            count = c.execute("SELECT count(*) FROM settlement_audit").fetchone()[0]
        self.assertEqual(count, 1)
        self.assertEqual(self.audits(uid=1).status_code, 403)
        self.assertEqual(self.audits(limit=0).status_code, 422)
        self.assertEqual(self.audits(limit=201).status_code, 422)
        r = self.audits(uid=99, round_id=round_id)
        self.assertEqual(r.status_code, 200)
        self.assertIn("no-store", r.headers["Cache-Control"])
        body = r.json()
        self.assertEqual(body["retention"]["days"], 30)
        record = body["records"][0]
        self.assertEqual(record["round_id"], round_id)
        self.assertTrue(record["zero_sum"])
        self.assertEqual(record["anomalies"], [])
        self.assertEqual([p["delta"] for p in record["participants"]], deltas)
        self.assertEqual(sum(p["delta"] for p in record["participants"]), 0)
        self.assertEqual(record["participants"][0]["seat"], 0)
        self.assertTrue(all(set(p) == {"seat", "role", "bot", "name", "delta"}
                            for p in record["participants"]))
        self.assertTrue(all(p["name"].startswith("牌友·") or p["name"] in ("栗子", "白鹭", "南桥", "青团", "云帆", "阿橘")
                            for p in record["participants"]))
        text = json.dumps(body, ensure_ascii=False)
        for forbidden in ("private1@example.test", "溪桥", '"uid"', '"user_id"', '"hands"', '"email"'):
            self.assertNotIn(forbidden, text)
        with api.session() as c:
            raw = c.execute("SELECT participants FROM settlement_audit").fetchone()[0]
        self.assertNotIn('"uid"', raw)
        self.assertNotIn("private1@example.test", raw)
        self.assertEqual(self.audits(uid=99, round_id=round_id).json()["records"][0]["id"], record["id"])
        self.assertEqual(self.audits(uid=99, flagged="true").json()["records"], [])

    def test_anomalous_settlement_audit_and_auto_repair(self):
        now = self.clock
        s = g.fresh()
        s["seats"] = [1, 2, 3]
        with patch.object(g, "RNG", random.Random(5101)):
            g.start(s, now - 30, g.DEFAULT_CFG, [])
        s.update(phase="cooldown", stage="done", deadline=now + 20, round_id=77,
                 landlord=0, winners=[0], result="地主获胜", multiplier=15,
                 doubles=[1, 1, 1], settlement=[1, 1, 1], version=4,
                 seen={"1": now, "2": now, "3": now})
        self.save(s)
        view = self.q(1).json()
        self.assertEqual(view["phase"], "cooldown")
        self.assertEqual([row["delta"] for row in view["settlement"]], [30, -15, -15])
        self.assertGreater(view["version"], 4)
        audits = self.audits(uid=99, flagged="true").json()["records"]
        self.assertEqual(len(audits), 1)
        self.assertTrue({"nonzero_sum", "delta_mismatch"} <= set(audits[0]["anomalies"]))
        self.assertTrue(audits[0]["zero_sum"])
        self.assertEqual([p["delta"] for p in audits[0]["participants"]], [30, -15, -15])
        heals = self.audits(uid=99, path="audit/heals").json()["records"]
        self.assertEqual(len(heals), 1)
        self.assertEqual(heals[0]["action"], "repair")
        self.assertTrue({"nonzero_sum", "delta_mismatch"} <= set(heals[0]["reasons"]))
        self.assertTrue(heals[0]["detail"]["repaired"])
        # Duplicate settlement with a different payload is flagged, not added.
        with api.session() as c:
            state = json.loads(api.val(c, "room2"))
            state["settlement"] = [-30, 15, 15]
            api.record_settlement(c, state, now)
            rows = c.execute("SELECT count(*), anomalies FROM settlement_audit").fetchone()
        self.assertEqual(rows[0], 1)
        self.assertIn("duplicate_settlement", json.loads(rows[1]))
        self.assertEqual(self._balances(), self.initial_balances)

    def test_leaderboard_anti_abuse_and_cross_day_audit(self):
        day1 = "2026-12-19"
        day2 = "2026-12-20"
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            c.executemany("INSERT INTO gateway_usage_logs"
                          "(user_id,created_at,prompt_tokens,completion_tokens,status_code,error)"
                          " VALUES(?,?,?,?,?,?)", [
                (1, day1 + " 10:00:00", 10, 5, 200, ""),
                (2, day1 + " 11:00:00", 20, 5, 200, ""),
                (1, day2 + " 00:00:01", 30, 5, 200, ""),
                (-1, day1 + " 12:00:00", 99999, 0, 200, ""),
                (0, day2 + " 12:00:00", 99999, 0, 200, ""),
            ])
            c.commit()
        self.clock = datetime(2026, 12, 19, 23, 0, 0, tzinfo=db.TZ).timestamp()
        lobby_before = self.q(1, "lobby").json()
        logs_before = self._usage_rows()
        view, deltas = self.finish_one_bot_round(6001, "hard")
        self.assertTrue(any(d != 0 for d in deltas))
        lobby_after = self.q(1, "lobby").json()
        self.assertEqual(lobby_after["leaders"], lobby_before["leaders"])
        self.assertEqual(lobby_after["ranking"]["my_tokens"], 15)
        self.assertNotIn("栗子", json.dumps(lobby_after["leaders"], ensure_ascii=False))
        self.assertEqual(self._usage_rows(), logs_before)
        # A round settled just after midnight is audited on day2; day1 rank stays frozen.
        self.clock = datetime(2026, 12, 20, 0, 0, 5, tzinfo=db.TZ).timestamp()
        s = g.fresh()
        s["seats"] = [1, 2, 3]
        with patch.object(g, "RNG", random.Random(6101)):
            g.start(s, self.clock - 30, g.DEFAULT_CFG, [])
        s.update(phase="cooldown", stage="done", deadline=self.clock + 15,
                 round_id=88, landlord=1, winners=[0, 2], result="农民获胜",
                 multiplier=15, doubles=[1, 1, 1], settlement=[15, -30, 15],
                 version=2, seen={"1": self.clock, "2": self.clock, "3": self.clock})
        self.save(s)
        self.assertEqual(self.q(1).json()["stage"], "done")
        rec = self.audits(uid=99, round_id=88).json()["records"][0]
        self.assertEqual(rec["settled_date"], day2)
        self.assertTrue(rec["settled_at_iso"].startswith(day2))
        lobby_day2 = self.q(1, "lobby").json()
        self.assertEqual(lobby_day2["date"], day2)
        self.assertEqual([row["tokens"] for row in lobby_day2["leaders"]], [35])
        self.assertEqual(lobby_day2["ranking"]["my_tokens"], 35)
        # A corrupted game with duplicate participants cannot settle; it self-heals.
        dup = g.fresh()
        dup["seats"] = [1, 1, 2]
        with patch.object(g, "RNG", random.Random(6102)):
            g.start(dup, self.clock - 5, g.DEFAULT_CFG, ["A", "B"])
        dup.update(version=6, round_id=89, deadline=self.clock - 1,
                   progress_at=self.clock - 100)
        self.save(dup)
        healed = self.q(1).json()
        self.assertEqual((healed["phase"], healed["occupied"]), ("waiting", 0))
        self.assertEqual(self.stored()["seats"], [])
        heals = self.audits(uid=99, path="audit/heals").json()["records"]
        self.assertTrue(any(h["action"] == "reset" and "invalid_seats" in h["reasons"]
                            for h in heals))
        self.assertFalse(any(r["round_id"] == 89 for r in self.audits().json()["records"]))
        self.assertEqual(self._balances(), self.initial_balances)

    def _usage_rows(self):
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            return c.execute("SELECT * FROM gateway_usage_logs ORDER BY rowid").fetchall()

    def test_room_self_heal_stuck_injection_and_no_false_positive(self):
        # Normal rounds produce no heal entries.
        view, _ = self.finish_one_bot_round(7001, "normal")
        self.assertEqual(self.audits(uid=99, path="audit/heals").json()["records"], [])
        # 1) Invalid stage / inconsistent playing state is reset and audited.
        bad = g.fresh()
        bad["seats"] = [1, 2, 3]
        with patch.object(g, "RNG", random.Random(7101)):
            g.start(bad, self.clock, g.DEFAULT_CFG, [])
        bad.update(stage="stuck", version=3, round_id=91, deadline=self.clock + 10)
        self.save(bad)
        out = self.q(1).json()
        self.assertEqual((out["phase"], out["stage"]), ("waiting", "waiting"))
        self.assertEqual(out["version"], 4)
        # 2) Deadline passed but tick refuses to progress -> reset with no_progress.
        stuck = g.fresh()
        stuck["seats"] = [1, 2, 3]
        with patch.object(g, "RNG", random.Random(7102)):
            g.start(stuck, self.clock, g.DEFAULT_CFG, [])
        stuck.update(version=2, round_id=92, deadline=self.clock - 100,
                     progress_at=self.clock - 100)
        self.save(stuck)
        with patch.object(g, "tick", return_value=False):
            recovered = self.q(1).json()
        self.assertEqual((recovered["phase"], recovered["version"]), ("waiting", 3))
        # 3) Deadline in the future but progress timestamp too old -> progress_timeout.
        stale = g.fresh()
        stale["seats"] = [1, 2, 3]
        with patch.object(g, "RNG", random.Random(7103)):
            g.start(stale, self.clock, g.DEFAULT_CFG, [])
        stale.update(version=2, round_id=93, deadline=self.clock + 1000,
                     progress_at=self.clock - 1000)
        self.save(stale)
        timed_out = self.q(1).json()
        self.assertEqual(timed_out["phase"], "waiting")
        # 4) Waiting duplicate/invalid seats are repaired, not dissolved.
        waiting = g.fresh()
        waiting.update(phase="waiting", stage="", version=5, round_id=94,
                       seats=[1, 1, 2, 2], queue=[2, 2, 0],
                       seen={str(u): self.clock for u in range(1, 5)})
        self.save(waiting)
        repaired = self.q(1).json()
        self.assertEqual((repaired["phase"], repaired["version"]), ("waiting", 6))
        state = self.stored()
        self.assertEqual(state["seats"], [1, 2])
        self.assertEqual(state["queue"], [])
        heals = self.audits(uid=99, path="audit/heals").json()["records"]
        actions = [(h["action"], h["round_id"]) for h in heals]
        self.assertIn(("reset", 91), actions)
        self.assertIn(("reset", 92), actions)
        self.assertIn(("reset", 93), actions)
        self.assertIn(("repair", 94), actions)
        self.assertIn("no_progress", next(h["reasons"] for h in heals if h["round_id"] == 92))
        self.assertIn("progress_timeout", next(h["reasons"] for h in heals if h["round_id"] == 93))
        self.assertEqual(self.audits(uid=1, path="audit/heals").status_code, 403)
        raw = json.dumps(heals, ensure_ascii=False)
        for forbidden in ('"hands"', '"seen"', '"email"', "private1@example.test"):
            self.assertNotIn(forbidden, raw)
        self.assertEqual(self._balances(), self.initial_balances)

    def test_audit_retention_prunes_by_age_and_row_cap(self):
        now = self.clock
        old = now - 31 * 86400

        def cooldown_state(round_id, deadline):
            s = g.fresh()
            s["seats"] = [1, 2, 3]
            with patch.object(g, "RNG", random.Random(9000 + round_id)):
                g.start(s, deadline - 30, g.DEFAULT_CFG, [])
            s.update(phase="cooldown", stage="done", deadline=deadline,
                     round_id=round_id, landlord=0, winners=[0], result="地主获胜",
                     multiplier=15, doubles=[1, 1, 1], settlement=[30, -15, -15],
                     version=1, progress_at=deadline)
            return s

        with api.session() as c:
            generic = g.fresh()
            api.record_heal(c, generic, old - 86400, "reset", ["old"])
            api.record_settlement(c, cooldown_state(301, old + 20), old)
            api.record_settlement(c, cooldown_state(302, now + 20), now)
            remaining = [r[0] for r in c.execute(
                "SELECT round_id FROM settlement_audit ORDER BY id").fetchall()]
            self.assertEqual(remaining, [302])
            self.assertEqual(c.execute("SELECT count(*) FROM room_heal_audit").fetchone()[0], 0)
            with patch.object(api, "_AUDIT_MAX_ROWS", 2):
                for round_id in (303, 304, 305):
                    api.record_settlement(c, cooldown_state(round_id, now + 20), now)
            rows = [r[0] for r in c.execute(
                "SELECT round_id FROM settlement_audit ORDER BY id").fetchall()]
            self.assertEqual(rows, [304, 305])

    def test_long_soak_multi_round_with_stuck_injection_and_repeat_settlement(self):
        rounds = 0
        for seed in range(8001, 8006):
            view, deltas = self.finish_one_bot_round(seed, "normal")
            rounds += 1
            self.assertEqual(sum(deltas), 0)
            self.assertEqual(len(self.audits().json()["records"]), rounds)
            self.clock = view["cooldown_until"]
            self.assertEqual(self.q(1).json()["phase"], "waiting")
            if seed == 8003:
                # Inject a mid-round dead state; next access must heal back to waiting.
                dead = g.fresh()
                dead["seats"] = [1, 2, 3]
                with patch.object(g, "RNG", random.Random(seed + 100)):
                    g.start(dead, self.clock, g.DEFAULT_CFG, [])
                dead.update(stage="play", turn=9, version=1, round_id=200, deadline=self.clock)
                self.save(dead)
                self.assertEqual(self.q(1).json()["phase"], "waiting")
        # Repeated reads and explicit duplicate attempts never alter settled history.
        for _ in range(5):
            self.q(1)
        self.assertEqual(len(self.audits().json()["records"]), rounds)
        self.assertEqual(len(self.audits(path="audit/heals").json()["records"]), 1)
        self.assertEqual(self._balances(), self.initial_balances)


if __name__ == "__main__":
    unittest.main()
