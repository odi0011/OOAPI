"""Seeded, opt-in DDZ correctness audit and paired automatic-move regression.

Run in an isolated checkout with project dependencies, e.g.
    PYTHONPATH=. python tests/manual_community_rules_audit.py

Default coverage: 125 natural deals, 560 deliberately composed real 54-card
deals (40 per opening type), and 1,000 same-state policy comparisons. Grammar
cases are separate from games and are not claimed as legally reachable histories.
No shadow wallet, production requests, auth, or wall-clock soak. The paired result
is about forced wins in selected positions, NOT an estimate of public win rate.
"""
import argparse, copy, collections, itertools, json, random, time
import sqlite3
from app import community_games as eng
from app import community_api as view
# project() only reads the per-room alias salt from this fake in-memory store.
# No user credentials, application database, wallet, or network is required.
def memory_room():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE kv(k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    c.execute("INSERT INTO kv VALUES('salt','test-only')")
    return c
C=collections.Counter
CFG=eng.DEFAULT_CFG.copy()
CATS=("single","pair","triple","bomb","rocket","triple+4","triple+5","chain1","chain2","chain3","quad+6","quad+8","plane1","plane2")

def rr(x): return x//4 if x<52 else 13+(x-52)
def shape(cs):
    """Independent multiset grammar; precedence is classic shape before winged shape.
    Single wing policy: repeated side ranks allowed, not the backbone's fourth card.
    """
    if len(cs)!=len(set(cs)) or not cs or len(cs)>20 or any(c not in range(54) for c in cs):return None
    m=C(rr(c) for c in cs); n=len(cs); seq=sorted(m)
    if seq==[13,14]:return ("rocket",1,15)
    if len(m)==1:return (("single","pair","triple","bomb")[n-1],1,seq[0])
    if sorted(m.values()) in ([1,3],[2,3]):return ("triple+"+str(n),1,max(m,key=m.get))
    for w,k in [(1,5),(2,3),(3,2)]:
        if n%w==0 and n//w>=k and seq==list(range(seq[0],seq[0]+n//w)) and seq[-1]<=11 and len(set(m.values()))==1:
            return ("chain"+str(w),n//w,seq[-1])
    quads=[v for v in m if m[v]==4]
    if quads and (n==6 or sorted(m.values())==[2,2,4]):return ("quad+"+str(n),1,min(quads))
    for wings in (1,2):
        if n%(3+wings):continue
        units=n//(3+wings)
        if units<2:continue
        for start in range(12):
            b=tuple(range(start,start+units))
            if b[-1]>11 or any(m[x]!=3 for x in b):continue
            rem=[m[r] for r in m if r not in b]
            if (wings==1 and sum(rem)==units) or (wings==2 and len(rem)==units and all(x==2 for x in rem)):
                return ("plane"+str(wings),units,b[-1])
    return None

def higher(a,b):
    if a is None:return False
    if b is None:return True
    score=lambda p: 2 if p[0]=="rocket" else 1 if p[0]=="bomb" else 0
    if score(a)!=score(b):return score(a)>score(b)
    return a[:2]==b[:2] and a[2]>b[2]

def cards_from_counts(m,r):
    out=[]
    for k,v in m.items():
        group=[c for c in range(54) if rr(c)==k]
        out+=r.sample(group,v)
    r.shuffle(out);return out
def generate_cat(kind,r):
    if kind=="rocket":return [52,53]
    if kind in ("single","pair","triple","bomb"):
        w=("single","pair","triple","bomb").index(kind)+1
        return cards_from_counts({r.randrange(15 if w==1 else 13):w},r)
    if kind.startswith("chain"):
        w=int(kind[-1]);n=r.randint({1:5,2:3,3:2}[w],min(12,20//w));b=r.randint(0,12-n)
        return cards_from_counts({x:w for x in range(b,b+n)},r)
    if kind.startswith("plane"):
        w=int(kind[-1]);n=r.randint(2,20//(3+w));b=r.randint(0,12-n);m={x:3 for x in range(b,b+n)}
    else:
        b=r.randrange(13);w=2 if kind in ("triple+5","quad+8") else 1
        n=1 if kind.startswith("triple") else 2;m={b:3 if n==1 else 4}
    for k in r.sample([x for x in range(13 if w==2 else 15) if x not in m],n):m[k]=w
    return cards_from_counts(m,r)
def grammar(seed,repeat,meta):
    r=random.Random(seed)
    for kind in CATS:
        for _ in range(repeat):
            x=generate_cat(kind,r);a=shape(x);assert a and a[0]==kind,(x,kind,a)
            assert eng.pattern(x)==a
            target=generate_cat(r.choice(CATS),r)
            assert eng.beats(eng.pattern(x),eng.pattern(target))==higher(a,shape(target))
            meta["target_shape_"+kind]+=1
            # A whole known response is physically present. If it beats the table,
            # a returned suggestion may differ but cannot be missing or illegal.
            hand=sorted(x+r.sample(sorted(set(range(54))-set(x)),r.randrange(21-len(x))))
            old=generate_cat(kind,r)
            s={"hands":[hand],"table_cards":old}
            y=eng.suggested(s,0)
            assert not y or (set(y)<=set(hand) and higher(shape(y),shape(old)))
            if higher(a,shape(old)):assert y,(hand,old,x,kind)
            meta["seeded_hints"]+=1
    for _ in range(repeat*20):
        x=r.sample(range(54),r.randrange(1,21))
        assert eng.pattern(x)==shape(x),(x,eng.pattern(x),shape(x))
        meta["unfiltered_hands"]+=1

def full_game(seed,meta,store):
    r=random.Random(seed);eng.RNG=random.Random(seed^0xC0FFEE)
    uid=[101,202,303];s=eng.fresh();s["seats"]=uid[:];t=600.;eng.start(s,t,CFG,["X","Y"])
    spent=set();last_rnd=s["round_id"]; mult=15;doubles=[1]*3
    for action_num in range(1100):
        stage=s["stage"];i=s["turn"]
        if s["round_id"]!=last_rnd:
            assert not spent
            mult=15;doubles=[1]*3;last_rnd=s["round_id"];meta["redeals"]+=1
        assert s["multiplier"]==mult,(seed,stage,mult,s["multiplier"])
        allcards=list(itertools.chain(*s["hands"]))
        if stage in ("deal","bid","rob","double"):allcards+=s["kitty"]
        assert len(allcards)==len(set(allcards)) and set(allcards).isdisjoint(spent) and len(allcards)+len(spent)==54
        # Sample every stage + one in five play turns, checking all three perspectives and observer
        if stage!="play" or action_num%5==0:
            for perspective in [*uid,999]:
                v=view.project(store,s,CFG,perspective,t)
                assert v["kitty"]==(s["kitty"] if stage in ("play","settling","done") else [])
                for k,pl in enumerate(v["players"]):
                    h=s["hands"][k] if stage!="deal" else sorted(s["fullhands"][k][:6*s["deal_round"]])
                    assert pl["count"]==len(h)
                    assert pl["public_hand"]==(h if s["public"][k] else [])
                    assert bool(pl["role"])==(stage in ("double","play","settling","done"))
                    if perspective==uid[k]:assert v["hand"]==h
                if perspective==999: assert not v["hand"] and not v["hint_cards"]
                meta["projection_checks"]+=1
        if stage=="done":
            scores=eng.round_scores(s);l=s["landlord"]
            result=[0]*3
            for k in range(3):
                if k!=l:
                    d=mult*doubles[l]*doubles[k]*(1 if k in s["winners"] else -1)
                    result[k]+=d;result[l]-=d
            assert sum(scores)==0 and scores==result
            assert len(spent)>=17
            meta["games"]+=1;meta["landlord_wins" if l in s["winners"] else "farmer_wins"]+=1
            return
        if stage=="deal":
            for k in range(3):
                if not s["public"][k] and r.random()<.08:
                    eng.act(s,uid[k],"reveal",t,CFG);mult*=5-s["deal_round"];meta["reveal_deal"]+=1
            t=s["deadline"];eng.tick(s,t,CFG);continue
        if stage=="settling":
            t=s["deadline"];eng.tick(s,t,CFG);s["settlement"]=eng.round_scores(s);continue
        if stage=="double":
            choices=["double0","double2","double4"]
            for k in r.sample(range(3),r.randint(0,3)):
                a=r.choice(choices);doubles[k]={"double0":1,"double2":2,"double4":4}[a]
                eng.act(s,uid[k],a,t,CFG)
            if s["stage"]=="double":t=s["deadline"];eng.tick(s,t,CFG)
            continue
        if stage in ("bid","rob"):
            oldi=i
            a=(r.choice(["call","decline","decline"]) if stage=="bid" else r.choice(["rob","no_rob"]))
            eng.act(s,uid[i],a,t,CFG)
            if a=="rob":mult*=2
            if s["stage"] in ("rob","bid"):assert s["turn"]==(oldi-1)%3
            continue
        assert stage=="play"
        h=s["hands"][i];old=s["table_cards"][:];lead=shape(old)
        if "reveal" in eng.valid(s,uid[i]) and r.random()<.3:
            eng.act(s,uid[i],"reveal",t,CFG);mult*=2
        y=eng.suggested(s,i)
        if old and (not y or r.random()<.09):
            eng.act(s,uid[i],"pass",t,CFG);meta["passes"]+=1
        else:
            # Independently generate single/pair/triple/bomb alternatives, and sometimes use hints.
            alts=[[c for c in h if rr(c)==k][:w] for k in set(map(rr,h)) for w in range(1,5) if sum(rr(c)==k for c in h)>=w]
            feasible=[cs for cs in alts if higher(shape(cs),lead)]
            move=r.choice(feasible) if feasible and r.random()<.30 else y
            assert move and higher(shape(move),lead)
            assert not spent.intersection(move);spent.update(move)
            if shape(move)[0] in ("bomb","rocket"):mult*=2
            eng.act(s,uid[i],"play",t,CFG,move);meta["play_"+shape(move)[0]]+=1
        if s["stage"]=="play":assert s["turn"]==(i-1)%3
        meta["turns"]+=1
    raise RuntimeError(("stalled",seed))


def paired_deal(seed):
    r=random.Random(seed);eng.RNG=random.Random(seed)
    s=eng.fresh();s["seats"]=[1,2,3];eng.start(s,100,eng.DEFAULT_CFG,[])
    t=100
    while s["stage"]!="play":
        stage=s["stage"];i=s["turn"]
        if stage=="deal":t=s["deadline"];eng.tick(s,t,eng.DEFAULT_CFG)
        elif stage=="bid":eng.act(s,s["seats"][i],"call",t,eng.DEFAULT_CFG)
        elif stage=="rob":eng.act(s,s["seats"][i],r.choice(["rob","no_rob"]),t,eng.DEFAULT_CFG)
        elif stage=="double":
            for uid in (1,2,3):eng.act(s,uid,"double0",t,eng.DEFAULT_CFG)
    return s
def move(s,cs):
    i=s["turn"];eng.act(s,s["seats"][i],"play" if cs else "pass",s["deadline"]-.1,eng.DEFAULT_CFG,cs)
def finish(s,cs):
    s=copy.deepcopy(s);move(s,cs)
    for _ in range(180):
        if s["stage"]=="settling":return s["winners"]
        move(s,eng.suggested(s,s["turn"]))
    raise AssertionError("rollout did not terminate")
def paired(seeds,n):
    c=C()
    for seed in range(seeds,seeds+n):
        s=paired_deal(seed)
        for _ in range(180):
            if s["stage"]=="settling":break
            i=s["turn"];old=eng.suggested(s,i);new=eng.automatic_cards(s,i)
            if old!=new:
                key="finish" if new else "yield"
                c["differences_"+key]+=1
                oldwon=i in finish(s,old);newwon=i in finish(s,new)
                assert newwon,(seed,s["stage"],new,i)
                if not oldwon:c["lost_baseline_won_candidate_"+key]+=1
            move(s,old)
            c["decision_states"]+=1
        else:raise AssertionError(seed)
        c["mirrored_deals"]+=1
    return c


def forced_openings(seed, cases):
    results=C()
    for offset in range(cases):
        for j,kind in enumerate(CATS):
            case_seed=seed+offset*len(CATS)+j
            r=random.Random(case_seed)
            seat=r.randrange(3)
            target=generate_cat(kind,r)
            rest=list(sorted(set(range(54))-set(target)));r.shuffle(rest)
            land=target+rest[:20-len(target)];r.shuffle(land)
            others=rest[20-len(target):];hands=[None]*3
            hands[seat]=land[:17];hands[(seat+1)%3]=others[:17];hands[(seat+2)%3]=others[17:]
            whole=list(itertools.chain(*hands))+land[17:]
            assert sorted(whole)==list(range(54))
            class Controlled(random.Random):
                def shuffle(self,cards):cards[:]=whole
            eng.RNG=Controlled(case_seed)
            s=eng.fresh();s["seats"]=[101,202,303];eng.start(s,10,eng.DEFAULT_CFG,[])
            now=10;used=set();total=15
            while s["stage"]!="play":
                stage=s["stage"];i=s["turn"]
                if stage=="deal":now=s["deadline"];eng.tick(s,now,eng.DEFAULT_CFG)
                elif stage=="bid":eng.act(s,s["seats"][i],"call" if i==seat else "decline",now,eng.DEFAULT_CFG)
                elif stage=="rob":eng.act(s,s["seats"][i],"no_rob",now,eng.DEFAULT_CFG)
                elif stage=="double":
                    for uid in s["seats"]:eng.act(s,uid,"double0",now,eng.DEFAULT_CFG)
            assert s["landlord"]==s["turn"]==seat
            for n in range(180):
                if s["stage"]=="settling":break
                i=s["turn"];lead=shape(s["table_cards"])
                move=target if n==0 else eng.automatic_cards(s,i)
                if move:
                    assert not used.intersection(move)
                    used.update(move);combo=shape(move);assert combo
                    if combo[0] in ("bomb","rocket"):total*=2
                    eng.act(s,s["seats"][i],"play",now,eng.DEFAULT_CFG,move)
                    if n==0:
                        assert eng.played_name(s["table_cards"])==eng.PATTERN_NAMES[kind]
                        results["opening_"+kind]+=1
                else:eng.act(s,s["seats"][i],"pass",now,eng.DEFAULT_CFG)
                h=list(itertools.chain(*s["hands"]))
                assert not set(h)&used and len(h)+len(used)==54 and len(h)==len(set(h))
                assert s["multiplier"]==total
            else:raise AssertionError(("stalled",case_seed))
            scores=eng.round_scores(s)
            assert sum(scores)==0
            assert all((d>0)==(k in s["winners"]) for k,d in enumerate(scores))
            results["games"]+=1
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=6053594)
    parser.add_argument("--games", type=int, default=125)
    parser.add_argument("--repeat", type=int, default=100, help="examples per legal category")
    parser.add_argument("--opening-seed", type=int, default=1200000)
    parser.add_argument("--openings", type=int, default=40, help="complete deals per opening category")
    parser.add_argument("--paired-seed", type=int, default=700000)
    parser.add_argument("--paired", type=int, default=1000, help="paired legal move comparisons")
    a = parser.parse_args()
    if not __debug__:
        parser.error("do not run with -O: validation uses assertions")
    if min(a.games, a.repeat, a.openings, a.paired) < 0:
        parser.error("counts must be nonnegative")
    started=time.monotonic(); counts=C(); c=memory_room(); old_rng=eng.RNG
    try:
        grammar(a.seed,a.repeat,counts)
        for seed in range(a.seed,a.seed+a.games):
            full_game(seed,counts,c)
        opening_counts=forced_openings(a.opening_seed,a.openings)
        comparisons=paired(a.paired_seed,a.paired)
    finally:
        eng.RNG=old_rng
        c.close()
    print(json.dumps(dict(args=vars(a),elapsed_seconds=round(time.monotonic()-started,3),
                          randomized=counts,constructed=opening_counts,paired_states=comparisons),sort_keys=True))
if __name__=="__main__":
    main()

