"""Game-rule regressions; pure memory, no real users, wallets or upstreams."""
from itertools import combinations
from random import Random
import unittest
from app import community_games as g


def cards(ranks):
    seen={}
    out=[]
    for r in ranks:
        k=seen.get(r,0)
        assert k < (1 if r>12 else 4)
        out.append(52+r-13 if r>=13 else 4*r+k)
        seen[r]=k+1
    return out


def reply(hand, previous):
    return g.suggested({"hands":[hand],"table_cards":previous},0)


class PlayRules(unittest.TestCase):
    def test_reply_to_every_shape_before_spending_bomb(self):
        # test disjoint cards from the same 54-card deck, including 2 as a
        # legal attachment but never in a straight or plane body.
        examples=[
            ([0],[1]), ([0,0],[1,1]), ([0]*3,[1]*3), ([0]*4,[1]*4),
            ([0]*3+[8],[2]*3+[9]), ([0]*3+[8]*2,[2]*3+[9]*2),
            ([0,1,2,3,4],[6,7,8,9,10]),
            ([0,0,1,1,2,2],[5,5,6,6,7,7]),
            ([0]*3+[1]*3,[6]*3+[7]*3),
            ([0]*3+[1]*3+[8,9],[6]*3+[7]*3+[11,12]),
            ([0]*3+[1]*3+[8]*2+[9]*2,[6]*3+[7]*3+[10]*2+[11]*2),
            ([0]*4+[8,9],[6]*4+[11,12]),
            ([0]*4+[8]*2+[9]*2,[6]*4+[10]*2+[11]*2)]
        for prev_r,hand_r in examples:
            with self.subTest(prev=prev_r):
                prev=cards(prev_r)
                hand=cards(hand_r)+cards([3]*4 if 3 not in prev_r+hand_r else [12]*4)
                out=reply(hand,prev)
                self.assertTrue(set(out)<=set(hand))
                self.assertEqual(g.pattern(out)[:2],g.pattern(prev)[:2])
                self.assertTrue(g.beats(g.pattern(out),g.pattern(prev)))
        self.assertEqual(reply([52,53],cards([4]*4)),[52,53])
        self.assertFalse(reply(cards([4]*4),[52,53]))
        self.assertIsNone(g.pattern(cards([8,9,10,11,12])))
        self.assertIsNone(g.pattern(cards([11]*3+[12]*3)))
        self.assertIsNone(g.pattern(cards([12,13,14])))
        self.assertEqual(g.pattern(cards([7,8,9,10,11]))[:2],("chain1",5))

    def test_hints_match_bruteforce_small_hands(self):
        # Deterministic reference enumerates every physical subset; production
        # hint generation remains shape directed. Narrow-rank decks exercise
        # triples, pairs, planes and bombs far more often than normal shuffles.
        rand=Random(14953)
        for i in range(40):
            deck=list(range(28))+[48,49,50,51,52,53]
            rand.shuffle(deck)
            hand,previous=deck[:10],deck[10:20]
            def legal_sets(cs):
                for n in range(1,len(cs)+1):
                    for sel in combinations(cs,n):
                        pat=g.pattern(sel)
                        if pat:yield pat,sel
            own=set(pat for pat,_ in legal_sets(hand))
            for last,sample in dict(legal_sets(previous)).items():
                move=reply(hand,sample)
                self.assertEqual(bool(move),any(g.beats(p,last) for p in own))
                if move:
                    self.assertEqual(len(move),len(set(move)))
                    self.assertTrue(set(move)<=set(hand))
                    pat=g.pattern(move)
                    self.assertTrue(g.beats(pat,last))
                    if any(g.beats(p,last) and p[:2]==last[:2] for p in own):
                        self.assertEqual(pat[:2],last[:2])

    def test_only_new_actor_display_cleared_not_winning_play(self):
        s=g.fresh();s["seats"]=[1,2,3];g.start(s,0,g.DEFAULT_CFG,[])
        s.update(stage="play",landlord=0,turn=0,hands=[[0,1,52],[4,5,8],[12,13,53]],
                 label=["抢地主","不抢","不抢"],doubles=[1,1,1])
        def act(user,a,cs=()):
            g.act(s,user,a,10,g.DEFAULT_CFG,cs)
        for action,cs in [("pass",[]),("play",[0,0]),("play",[4]),("play",[True])]:
            with self.assertRaises(g.Illegal):act(1,action,cs)
        self.assertEqual(s["label"],["抢地主","不抢","不抢"])
        act(1,"play",[0])
        self.assertEqual(s["label"],["","",""])
        act(3,"pass")
        self.assertEqual(s["table_cards"],[0])
        self.assertEqual(s["label"][2],"过")
        act(2,"pass")
        self.assertEqual((s["turn"],s["table_cards"],s["played"][0]),(0,[],[]))
        self.assertEqual(s["label"][2],"过")
        act(1,"play",[1])
        self.assertEqual(s["label"][2],"")
        self.assertEqual(s["label"][1],"过")
        act(3,"play",[12])
        self.assertEqual(s["label"][1],"")
        self.assertEqual(s["table_cards"],[12])
