"""Virtual-time fixtures; no database, network or background jobs."""
import unittest
from unittest.mock import patch
from app import community_games as g
from app.community_api import advance


class BotClockTest(unittest.TestCase):
    def state(self,seats,cfg):
        s=g.fresh();s["seats"]=list(seats)
        with patch.object(g.RNG,"shuffle",lambda deck:None):
            g.start(s,1000,cfg,["A","B"])
        s["landlord"]=0
        return s

    def test_fill_boundary_and_no_bots_mode(self):
        for enabled,fill in ((True,15),(True,5),(False,15)):
            cfg=dict(g.DEFAULT_CFG,enabled=enabled,fill_seconds=fill)
            s=g.fresh();s.update(seats=[1],seen={"1":1000},matched_at=1000)
            advance(None,s,1000+fill-.001,cfg)
            self.assertEqual(s["seats"],[1])
            advance(None,s,1000+fill,cfg)
            self.assertEqual(s["phase"],"playing" if enabled else "waiting")
            self.assertEqual(sum(u<0 for u in s["seats"]),2 if enabled else 0)
        s=g.fresh();s.update(seats=[1,2,3],seen={str(u):1000 for u in (1,2,3)},matched_at=1000)
        advance(None,s,1000,dict(g.DEFAULT_CFG,enabled=False))
        self.assertEqual(s["phase"],"playing");self.assertEqual(s["seats"],[1,2,3])

    def test_independent_system_double_timers(self):
        cfg=g.DEFAULT_CFG;s=self.state([1,-2,-3],cfg)
        with patch.object(g.RNG,'uniform',side_effect=[.9,2.5]) as timing:
            g.start_double(s,1000,cfg)
            self.assertEqual(timing.call_count,2)
            timing.assert_called_with(.9,2.5)
        g.act(s,1,"double2",1000.1,cfg)
        for now,expect in [(1000.899,[2,0,0]),(1000.9,[2,1,0]),(1002.499,[2,1,0]),(1002.5,[2,1,1])]:
            advance(None,s,now,cfg)
            self.assertEqual(s["doubles"],expect)
        self.assertEqual((s["stage"],s["deadline"]),("play",1027.5))

    def test_no_shortening_human_decision_and_old_snapshot(self):
        for old in (False,True):
            cfg=dict(g.DEFAULT_CFG,bot_min_ms=400,bot_max_ms=400)
            s=self.state([1,2,-3],cfg);g.start_double(s,1000,cfg)
            if old:s.pop("double_bot_at");s["bot_at"]=0
            advance(None,s,1004.999,cfg)
            self.assertEqual(s["stage"],"double")
            self.assertEqual(s["doubles"],[0,0,0 if old else 1])
            advance(None,s,1005,cfg)
            self.assertEqual((s["stage"],s["doubles"],s["deadline"]),("play",[1,1,1],1030))

    def test_bot_delay_and_human_turn_timeout(self):
        cfg=dict(g.DEFAULT_CFG,bot_min_ms=1700,bot_max_ms=1700)
        s=self.state([1,-2,3],cfg);s.update(landlord=1)
        g.start_play(s,1000,cfg)
        self.assertEqual((s["turn"],s["bot_at"],s["deadline"]),(1,1001.7,1025))
        advance(None,s,1001.699,cfg);self.assertEqual(s["turn"],1)
        advance(None,s,1001.7,cfg);self.assertEqual(s["turn"],0)
        self.assertAlmostEqual(s["deadline"],1026.7)
        advance(None,s,1026.699,cfg);self.assertEqual(s["turn"],0)
        advance(None,s,1026.7,cfg);self.assertEqual(s["turn"],2)
