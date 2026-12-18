"""Three-player Dou Dizhu rules, independent of IO and API billing."""
from collections import Counter
from itertools import combinations
from secrets import SystemRandom

RNG = SystemRandom()
TURN = 25
COOLDOWN = 20
GAMES = ("ddz",)


class Illegal(ValueError):
    pass


def fresh():
    return dict(phase="waiting", seats=[], queue=[], seen={}, version=0, deadline=0,
                result="", turn=-1, stage="", last_actor=-1, table_cards=[], winners=[])


def rank(card):
    return card // 4 if card < 52 else card - 39


def pattern(cards):
    """Return (shape, unit count, comparison rank); straights stop at ace."""
    counts = Counter(map(rank, cards))
    ranks = sorted(counts)
    n = len(cards)
    if sorted(cards) == [52,53]: return ("rocket",1,15)
    if len(ranks) == 1 and n in (1,2,3,4):
        return ({1:"single",2:"pair",3:"triple",4:"bomb"}[n],1,ranks[0])
    if n in (4,5) and sorted(counts.values()) in ([1,3],[2,3]):
        return ("triple+"+str(n),1,next(k for k in ranks if counts[k]==3))
    for width, start in ((1,5),(2,3),(3,2)):
        if len(ranks)>=start and ranks[-1]<12 and ranks[-1]-ranks[0]+1==len(ranks) and all(counts[k]==width for k in ranks):
            return ("chain"+str(width),len(ranks),ranks[-1])
    if 4 in counts.values():
        core=next(k for k in ranks if counts[k]==4)
        if n==6 or (n==8 and sorted(counts.values())==[2,2,4]):
            return ("quad+"+str(n),1,core)
    for wing in (1,2):
        units,rem=divmod(n,3+wing)
        if rem or units<2: continue
        for base in range(13-units):
            core=set(range(base,base+units))
            if not all(counts[k]==3 for k in core): continue
            tail=[v for k,v in counts.items() if k not in core]
            if (wing==1 and sum(tail)==units) or (wing==2 and tail==[2]*units):
                return ("plane"+str(wing),units,base+units-1)
    return None


PATTERN_NAMES={
    "single":"单张","pair":"对子","triple":"三张","triple+4":"三带一","triple+5":"三带一对",
    "chain1":"顺子","chain2":"连对","chain3":"飞机","plane1":"飞机带单","plane2":"飞机带对",
    "quad+6":"四带二","quad+8":"四带两对","bomb":"炸弹","rocket":"王炸",
}


def played_name(cards):
    combo=pattern(cards)
    return PATTERN_NAMES.get(combo[0],"") if combo else ""


def beats(a,b):
    if not a: return False
    if not b: return True
    if a[0]=="rocket": return b[0]!="rocket"
    if a[0]=="bomb" and b[0] not in ("bomb","rocket"): return True
    return a[:2]==b[:2] and a[2]>b[2]


DEFAULT_CFG=dict(enabled=True,fill_seconds=15,bot_min_ms=900,bot_max_ms=2500,
                 names=["栗子","白鹭","南桥","青团","云帆","阿橘"])
def order(seat):
    return (seat-1)%3

def deadline(s,now,seconds,cfg):
    s["deadline"]=now+seconds
    s["bot_at"]=0
    if s["turn"]>=0 and (s["seats"][s["turn"]]<0 or s["auto"][s["turn"]]):
        s["bot_at"]=now+RNG.uniform(cfg["bot_min_ms"]/1000,cfg["bot_max_ms"]/1000)

def take_bid_turn(s,seat,now,cfg):
    # Previous decisions stay on the other seats, not beside the new timer.
    s["turn"]=seat
    s["label"][seat]=""
    deadline(s,now,5,cfg)

def start(s,now,cfg,botnames):
    deck=list(range(54)); RNG.shuffle(deck)
    first=RNG.randrange(3)
    s.update(phase="playing",stage="deal",turn=-1,hands=[sorted(deck[i*17:(i+1)*17]) for i in range(3)],
        fullhands=[deck[i*17:(i+1)*17] for i in range(3)],kitty=sorted(deck[51:]),landlord=-1,first=first,
        deal_round=1,public=[False]*3,doubles=[0]*3,auto=[False]*3,played=[[] for _ in range(3)],
        label=[""]*3,shown=[0]*3,plays=[0]*3,bombs=0,passed=0,table_cards=[],last_actor=-1,
        multiplier=15,rob_left=[],bid_count=0,settlement=[],result="",winners=[],
        botnames=botnames,round_id=s.get("round_id",0)+1)
    deadline(s,now,2,cfg)

def start_double(s,now,cfg):
    s.update(stage="double",turn=-1)
    deadline(s,now,5,cfg)
    # Parallel phase: system seats still make a visible decision at their
    # configured time. A human's choice and 5s decision window are unaffected.
    s["double_bot_at"] = [
        min(s["deadline"], now + RNG.uniform(cfg["bot_min_ms"]/1000, cfg["bot_max_ms"]/1000))
        if uid < 0 else 0 for uid in s["seats"]
    ]
    s["bot_at"] = min((ts for ts in s["double_bot_at"] if ts), default=0)

def start_play(s,now,cfg):
    s["doubles"]=[v or 1 for v in s["doubles"]]
    seat=s["landlord"]
    s.update(stage="play",turn=seat)
    s["hands"][seat]=sorted(s["hands"][seat]+s["kitty"])
    deadline(s,now,TURN,cfg)

def valid(s,uid):
    if s["phase"]!="playing" or uid not in s["seats"]: return []
    i=s["seats"].index(uid); stage=s["stage"]
    opts=["auto_off" if s["auto"][i] else "auto_on"] if stage!="settling" else []
    if stage=="deal" and not s["public"][i]: opts+=["reveal"]
    if stage=="double" and not s["doubles"][i]: opts+=["double0","double2","double4"]
    if i!=s["turn"]: return opts
    if stage=="bid": opts+=["call","decline"]
    if stage=="rob": opts+=["rob","no_rob"]
    if stage=="play":
        opts+=["play"]+(["pass"] if s["table_cards"] else [])
        if i==s["landlord"] and not s["plays"][i] and not s["public"][i]: opts+=["reveal"]
    return opts

def act(s,uid,action,now,cfg,cards=()):
    i=s["seats"].index(uid)
    if action not in valid(s,uid): raise Illegal("当前不能执行该操作")
    if action.startswith("auto_"):
        s["auto"][i]=action=="auto_on"
        if i==s["turn"]:
            s["bot_at"]=min(s["deadline"],now+1.2) if s["auto"][i] else 0
        return
    if action=="reveal":
        bonus=5-s["deal_round"] if s["stage"]=="deal" else 2
        s["public"][i]=True;s["multiplier"]*=bonus
        s["label"][i]=f"明牌 ×{bonus}"
        return
    if action.startswith("double"):
        v={"double0":1,"double2":2,"double4":4}[action]
        s["doubles"][i]=v
        s["label"][i]={1:"不加倍",2:"加倍 ×2",4:"超级加倍 ×4"}[v]
        if all(s["doubles"]):start_play(s,now,cfg)
        return
    if s["stage"]=="bid":
        s["label"][i]="叫地主" if action=="call" else "不叫"
        s["bid_count"]+=1
        if action=="call":
            s.update(stage="rob",landlord=i,rob_left=[order(i),order(order(i)),i])
        elif s["bid_count"]==3:
            # No one called: redeal rather than forcing a landlord.
            start(s,now,cfg,s["botnames"]);return
        take_bid_turn(s,order(i),now,cfg);return
    if s["stage"]=="rob":
        s["rob_left"].pop(0)
        s["label"][i]="抢地主" if action=="rob" else "不抢"
        if action=="rob":
            s["landlord"]=i;s["multiplier"]*=2
        if s["rob_left"]:
            take_bid_turn(s,s["rob_left"][0],now,cfg)
        else:start_double(s,now,cfg)
        return
    if action=="pass":
        s["passed"]+=1
        s["played"][i]=[];s["label"][i]="过"
        if s["passed"]==2:s.update(table_cards=[],passed=0)
    elif action=="play":
        hand=s["hands"][i]
        if not cards or len(cards)>20 or len(set(cards))!=len(cards) or not all(type(c)==int and c in hand for c in cards):
            raise Illegal("所选牌不在手中")
        combo=pattern(cards)
        if not beats(combo,pattern(s["table_cards"])):raise Illegal("牌型无效或未压过上一手")
        # A legal opening play ends the bidding/doubling display. Preserve
        # subsequent "pass" labels until that player acts again.
        if not any(s["plays"]):
            s["label"]=["","",""]
        if combo[0] in ("bomb","rocket"):s["bombs"]+=1;s["multiplier"]*=2
        s.update(table_cards=sorted(cards),last_actor=i,passed=0)
        s["played"][i]=sorted(cards);s["label"][i]="";s["plays"][i]+=1
        s["hands"][i]=[c for c in hand if c not in cards]
        if not s["hands"][i]:
            l=s["landlord"];won=i==l
            s["winners"]=[l] if won else [k for k in range(3) if k!=l]
            s.update(stage="settling",turn=-1,result="地主获胜" if won else "农民获胜")
            deadline(s,now,1,cfg);return
    s["turn"]=order(i)
    # Only the new actor's previous displayed action expires. The actual
    # winning play remains in table_cards until both opponents pass.
    s["played"][s["turn"]]=[]
    s["label"][s["turn"]]=""
    deadline(s,now,TURN,cfg)

def suggested(s,i):
    hand=s["hands"][i];last=pattern(s["table_cards"])
    groups={}
    for card in hand:groups.setdefault(rank(card),[]).append(card)
    if not last:
        if pattern(hand):return hand[:]
        # Lead longer straights instead of spending 20 turns playing singles.
        for n in range(min(12,len(hand)),4,-1):
            for k in range(13-n):
                if all(r in groups for r in range(k,k+n)):return [groups[r][0] for r in range(k,k+n)]
        return groups[min(groups)][:]
    kind, units, highest = last
    # Generate only moves in the requested shape, then spend a bomb as
    # a fallback. Never enumerate arbitrary subsets of a 20-card hand.
    def same_shape():
        basic={"single":1,"pair":2,"triple":3,"bomb":4}
        if kind in basic:
            for r in sorted(groups):
                if r>highest and len(groups[r])>=basic[kind]:
                    yield groups[r][:basic[kind]]
            return
        width=(int(kind[-1]) if kind.startswith("chain") else
               3 if kind.startswith(("plane","triple+")) else 4)
        chained=kind.startswith(("chain","plane"))
        if not chained and kind not in ("triple+4","triple+5","quad+6","quad+8"):
            return
        for base in (range(13-units) if chained else sorted(groups)):
            core=range(base,base+units)
            if core[-1]<=highest or any(len(groups.get(r,()))<width for r in core):continue
            parts=[c for r in core for c in groups[r][:width]]
            if kind.startswith("chain"):
                yield parts
                continue
            others=[r for r in sorted(groups) if r not in core]
            pairs=kind in ("triple+5","quad+8","plane2")
            n=2 if kind.startswith("quad+") else units
            tails=([groups[r][:2] for r in others if len(groups[r])>=2] if pairs
                   else [[c] for r in others for c in groups[r]])
            for selected in combinations(tails,n):
                yield parts+[c for piece in selected for c in piece]
    for move in same_shape():
        # Ambiguous wing selections can be parsed as a different shape;
        # use exactly the same parser as the authoritative play validator.
        combo=pattern(move)
        if combo and combo[:2]==last[:2] and beats(combo,last):return move
    for r in sorted(groups):
        if len(groups[r])==4 and beats(("bomb",1,r),last):return groups[r][:]
    return [52,53] if 52 in hand and 53 in hand and last[0]!="rocket" else []


def automatic_cards(s, i):
    """Choose an automatic move, without inspecting anyone else's private cards.

    The general hint intentionally prefers the same shape and conserves bombs;
    an automated player can instead secure a win from public table facts.
    """
    if s["table_cards"]:
        hand = s["hands"][i]
        if beats(pattern(hand), pattern(s["table_cards"])):
            return hand[:]
        leader = s["last_actor"]
        if (i != s["landlord"] and s["passed"] == 1 and
                leader == order(i) and leader != s["landlord"] and
                len(s["hands"][leader]) == 1):
            # Landlord already passed; yield the lead to the one-card partner.
            return []
    return suggested(s, i)


def tick(s,now,cfg):
    stage=s["stage"];t=s["turn"]
    if stage=="deal" and now>=s["deadline"]:
        if s["deal_round"]<3:s["deal_round"]+=1;deadline(s,now,2,cfg)
        else:
            s["stage"]="bid";take_bid_turn(s,s["first"],now,cfg)
    elif stage=="double":
        schedule=s.get("double_bot_at",())  # older live snapshots finish at the original deadline
        due=[i for i,ts in enumerate(schedule) if ts and ts<=now and not s["doubles"][i]]
        for i in due:
            act(s,s["seats"][i],"double0",now,cfg)
        if s["stage"]=="double":
            if now>=s["deadline"]:start_play(s,now,cfg)
            elif due:s["bot_at"]=min((ts for i,ts in enumerate(schedule) if ts and not s["doubles"][i]),default=0)
            else:return False
    elif stage=="settling" and now>=s["deadline"]:
        s.update(phase="cooldown",stage="done",deadline=now+COOLDOWN)
    elif t>=0 and (now>=s["deadline"] or 0<s["bot_at"]<=now):
        realbot=s["seats"][t]<0 or s["auto"][t]
        if stage=="bid":action="call" if realbot or s["bid_count"]==2 else "decline"
        elif stage=="rob":action="rob" if realbot and RNG.randrange(4)==0 else "no_rob"
        else:
            cs=automatic_cards(s,t) if realbot else ([] if s["table_cards"] else [s["hands"][t][0]])
            act(s,s["seats"][t],"play" if cs else "pass",now,cfg,cs);return True
        act(s,s["seats"][t],action,now,cfg)
    else:return False
    return True

def round_scores(s):
    """Zero-sum round result. No wallets, stakes, transfers or lifetime balances."""
    landlord=s["landlord"]
    out=[0,0,0]
    side=-1 if landlord in s["winners"] else 1
    for seat in range(3):
        if seat!=landlord:
            score=side*s["multiplier"]*s["doubles"][landlord]*s["doubles"][seat]
            out[seat]=score
            out[landlord]-=score
    return out
