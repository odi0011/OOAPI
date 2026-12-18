"""Offline contract for public multipliers and per-farmer scoring (no wallets)."""
from itertools import product
import unittest
from app import community_games as g


CFG = g.DEFAULT_CFG


def new_game():
    state = g.fresh()
    state['seats'] = [21, 22, 23]
    g.start(state, 0, CFG, [])
    return state


def perform(state, seat, action, cards=()):
    g.act(state, state['seats'][seat], action, state['deadline'] - 0.1, CFG, cards)


def advance_to_double(state, rob_mask=(False, False, False)):
    while state['stage'] == 'deal':
        g.tick(state, state['deadline'], CFG)
    perform(state, state['turn'], 'call')
    for rob in rob_mask:
        perform(state, state['turn'], 'rob' if rob else 'no_rob')
    assert state['stage'] == 'double'


class DoublingRules(unittest.TestCase):
    def test_three_reveals_and_rob_compose_without_duplicates(self):
        state = new_game()
        expected = 15
        for i, bonus in enumerate([4, 3, 2]):
            self.assertEqual(state['deal_round'], i + 1)
            perform(state, i, 'reveal')
            expected *= bonus
            self.assertEqual(state['multiplier'], expected)
            self.assertTrue(state['public'][i])
            with self.assertRaises(g.Illegal):
                perform(state, i, 'reveal')
            g.tick(state, state['deadline'], CFG)
        advance_to_double(state, (True, False, True))
        self.assertEqual(state['multiplier'], expected * 4)
        self.assertTrue(all(state['public']))

    def test_deadline_and_duplicate_double(self):
        state = new_game()
        advance_to_double(state)
        g.start_double(state, 100, CFG)
        self.assertEqual(state['deadline'], 105)
        perform(state, 0, 'double4')
        self.assertEqual(state['label'][0], '超级加倍 ×4')
        with self.assertRaises(g.Illegal):
            perform(state, 0, 'double2')
        deadline = state['deadline']
        self.assertFalse(g.tick(state, deadline - 0.001, CFG))
        self.assertEqual(state['stage'], 'double')
        self.assertTrue(g.tick(state, deadline, CFG))
        self.assertEqual(state['doubles'], [4, 1, 1])
        self.assertEqual(state['stage'], 'play')

    def test_landlord_reveal_only_once_before_first_play(self):
        for reveal_before in (False, True):
            state = new_game()
            advance_to_double(state)
            g.tick(state, state['deadline'], CFG)
            landlord = state['landlord']
            farmer = g.order(landlord)
            self.assertNotIn('reveal', g.valid(state, state['seats'][farmer]))
            if reveal_before:
                perform(state, landlord, 'reveal')
                self.assertEqual(state['multiplier'], 30)
                with self.assertRaises(g.Illegal):
                    perform(state, landlord, 'reveal')
            perform(state, landlord, 'play', [state['hands'][landlord][0]])
            for _ in range(2):
                perform(state, state['turn'], 'pass')
            self.assertEqual(state['turn'], landlord)
            self.assertNotIn('reveal', g.valid(state, state['seats'][landlord]))

    def test_pairwise_settlement_all_choices_and_landlords(self):
        for landlord, doubles, landlord_won in product(range(3), product((1, 2, 4), repeat=3), (False, True)):
            farmers = [i for i in range(3) if i != landlord]
            state = {'multiplier': 30, 'landlord': landlord, 'doubles': doubles,
                     'winners': [landlord] if landlord_won else farmers}
            scores = g.round_scores(state)
            for i in farmers:
                sign = -1 if landlord_won else 1
                self.assertEqual(scores[i], sign * 30 * doubles[landlord] * doubles[i])
            self.assertEqual(sum(scores), 0)
