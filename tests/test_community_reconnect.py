"""Reconnect contract using only temporary databases, fake users and a virtual clock."""
import json
import random
import unittest
from unittest.mock import patch
import test_community_arcade as fixtures
from app import community_api as api, community_games as games


class Reconnect(unittest.TestCase):
    setUp = fixtures.Arcade.setUp
    q = fixtures.Arcade.q
    act = fixtures.Arcade.act

    def test_sparse_reads_resume_same_deal_and_seat_as_continuous_reads(self):
        self.act(1,"join")
        start=self.clock
        with api.session() as c: initial=json.loads(api.val(c,"room2"))

        def replay(reads):
            self.clock=start
            with api.session() as c: api.save(c,"room2",initial)
            with patch.object(games,"RNG",random.Random(513)):
                for elapsed in reads:
                    self.clock=start+elapsed
                    snapshot=self.q(1).json()
            fields=("phase","stage","round_id","deal_round","turn","deadline",
                    "seated","position","hand","robots","valid_actions")
            return {k:snapshot[k] for k in fields}

        continuous=replay(range(1,22))
        resumed=replay([21])
        self.assertEqual(continuous["stage"],"bid")
        self.assertEqual(resumed,continuous)
        self.assertEqual(len(resumed["hand"]),17)
        self.assertTrue(resumed["seated"])
        self.assertEqual(self.q(2).json()["hand"],[])
        self.assertNotIn("join",self.q(1).json()["valid_actions"])

    def test_abandoned_waiting_seat_does_not_open_phantom_round(self):
        self.act(1,"join")
        self.clock+=80
        r=self.q(1).json()
        self.assertEqual((r["phase"],r["occupied"],r["round_id"]),("waiting",0,0))
        self.assertFalse(r["seated"])

    def test_long_pause_in_active_round_expires_queue_finishes_and_resets_once(self):
        for uid in (1,2,3,4): self.act(uid,"join")
        r=self.q(4).json()
        self.assertEqual(r["position"],1)
        self.assertEqual(r["hand"],[])
        self.clock+=24*3600
        for uid in (2,4):
            r=self.q(uid).json()
            self.assertEqual((r["phase"],r["occupied"],r["queued"],r["position"]),("waiting",0,0,0))
            self.assertFalse(r["seated"])
            self.assertEqual(r["hand"],[])
        self.assertEqual(self.q(2).json()["version"],r["version"])
