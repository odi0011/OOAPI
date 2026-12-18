"""Auction action text, rotation, deadlines and last-call priorities."""
import itertools
import unittest

from app import community_games as g


class Auction(unittest.TestCase):
    cfg = g.DEFAULT_CFG

    def open(self, first):
        s = g.fresh()
        s["seats"] = [11, 22, 33]
        g.start(s, 0, self.cfg, [])
        s["first"] = first
        g.act(s, s["seats"][first], "reveal", 0, self.cfg)
        for t in (2, 4, 6):
            self.assertTrue(g.tick(s, t, self.cfg))
        self.assertTrue(s["public"][first])  # Clearing actions must not undo a reveal.
        self.assertEqual((s["stage"], s["turn"], s["deadline"]), ("bid", first, 11))
        self.assertEqual(s["label"][first], "")
        return s

    def test_all_callers_and_rob_choices(self):
        for first, skipped, choices in itertools.product(range(3), range(3), itertools.product((False, True), repeat=3)):
            with self.subTest(first=first, skipped=skipped, choices=choices):
                s = self.open(first)
                now = 6
                seat = first
                for _ in range(skipped):
                    now += 1
                    g.act(s, s["seats"][seat], "decline", now, self.cfg)
                    self.assertEqual(s["label"][seat], "不叫")
                    seat = (seat-1) % 3
                    self.assertEqual((s["turn"], s["deadline"], s["label"][seat]), (seat, now+5, ""))
                caller = seat
                now += 1
                g.act(s, s["seats"][caller], "call", now, self.cfg)
                winner = caller
                before = s["multiplier"]
                for rob, actor in zip(choices, ((caller-1)%3, (caller-2)%3, caller)):
                    self.assertEqual((s["stage"], s["turn"], s["label"][actor], s["deadline"]), ("rob", actor, "", now+5))
                    self.assertNotIn("rob", g.valid(s, s["seats"][(actor+1)%3]))
                    now += 1
                    g.act(s, s["seats"][actor], "rob" if rob else "no_rob", now, self.cfg)
                    if rob:
                        winner = actor
                    self.assertEqual(s["label"][actor], "抢地主" if rob else "不抢")
                self.assertEqual((s["stage"], s["landlord"], s["deadline"], s["multiplier"]),
                                 ("double", winner, now+5, before*2**sum(choices)))

    def test_redeal_and_rob_deadlines(self):
        s = self.open(0)
        old = s["round_id"]
        for now in (7, 8, 9):
            g.act(s, s["seats"][s["turn"]], "decline", now, self.cfg)
        self.assertEqual((s["round_id"], s["stage"], s["label"]), (old+1, "deal", [""]*3))
        s = self.open(2)
        self.assertFalse(g.tick(s, 10.99, self.cfg))
        self.assertTrue(g.tick(s, 11, self.cfg))
        self.assertEqual((s["turn"], s["label"][2]), (1, "不叫"))
        g.act(s, s["seats"][1], "call", 12, self.cfg)
        for now in (17, 22, 27):
            self.assertFalse(g.tick(s, now-.01, self.cfg))
            self.assertTrue(g.tick(s, now, self.cfg))
        self.assertEqual((s["stage"], s["landlord"]), ("double", 1))
