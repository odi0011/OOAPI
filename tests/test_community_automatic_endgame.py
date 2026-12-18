import unittest
from app import community_games as g


class PublicCount:
    """Only the card count is public to the bot; no iteration or indexing."""
    def __init__(self, n):
        self.n = n

    def __len__(self):
        return self.n


class AutomaticEndgame(unittest.TestCase):
    def state(self, hands, turn=2, landlord=0, previous=1, passes=1):
        s = g.fresh()
        s["seats"] = [101, 202, -1]
        g.start(s, 100, g.DEFAULT_CFG, ["System"])
        s.update(stage="play", hands=hands, landlord=landlord, doubles=[1]*3,
                 turn=turn, last_actor=previous, table_cards=[28], passed=passes,
                 plays=[1]*3, deadline=125, bot_at=101)
        return s

    def test_farming_teammate_can_finish_after_second_pass(self):
        # Order 1 -> 0 -> 2. Farmer 1 played 28, landlord 0 passed.
        s = self.state([[48], [12], [4, 32, 33, 34, 35]])
        self.assertEqual(g.suggested(s, 2), [32])  # normal legal hint is unchanged
        self.assertTrue(g.tick(s, 101, g.DEFAULT_CFG))
        self.assertEqual((s["turn"], s["table_cards"]), (1, []))
        g.act(s, 202, "play", 102, g.DEFAULT_CFG, [12])
        self.assertEqual((s["stage"], s["winners"]), ("settling", [1, 2]))

    def test_finish_by_bomb_or_rocket_instead_of_splitting(self):
        for finisher in ([32,33,34,35], [52,53]):
            with self.subTest(finisher=finisher):
                s = self.state([[48], [12], finisher], previous=0, passes=0)
                self.assertEqual(len(g.suggested(s, 2)), 1)
                self.assertTrue(g.tick(s, 101, g.DEFAULT_CFG))
                self.assertEqual((s["stage"], s["winners"]), ("settling", [1,2]))
                self.assertEqual(g.round_scores(s), [-60,30,30])

    def test_three_rotations_use_public_counts_only(self):
        for turn in range(3):
            ally, landlord = g.order(turn), g.order(g.order(turn))
            with self.subTest(turn=turn):
                hands = [PublicCount(4) for _ in range(3)]
                hands[ally] = PublicCount(1)
                hands[turn] = [4,32,33,34,35]
                s = self.state(hands, turn, landlord, ally)
                self.assertEqual(g.automatic_cards(s,turn), [])
                # Still play when passing doesn't guarantee our team the next lead.
                s["landlord"] = ally
                self.assertEqual(g.automatic_cards(s,turn), [32])
                s["landlord"] = landlord
                s["hands"][ally] = PublicCount(2)
                self.assertEqual(g.automatic_cards(s,turn), [32])

    def test_own_guaranteed_finish_precedes_team_pass(self):
        s = self.state([[48],[12],[52,53]])
        self.assertEqual(g.automatic_cards(s,2), [52,53])
        # A bomb cannot beat the rocket even if it would empty the hand.
        s["hands"][2] = [32,33,34,35]
        s["table_cards"] = [52,53]
        s["landlord"] = 1
        self.assertEqual(g.automatic_cards(s,2), [])

