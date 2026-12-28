"""Three-player Dou Dizhu rules, independent of IO and API billing."""
import hashlib
import json
import math
from collections import Counter
from itertools import combinations
from secrets import SystemRandom

RNG = SystemRandom()
TURN = 25
COOLDOWN = 20
GAMES = ("ddz",)
BOT_LEVELS = ("easy", "normal", "hard")


class Illegal(ValueError):
    pass


def fresh():
    return dict(phase="waiting", seats=[], queue=[], seen={}, version=0, deadline=0,
                result="", turn=-1, stage="", last_actor=-1, table_cards=[], winners=[],
                history=[], progress_at=0)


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
                 names=["栗子","白鹭","南桥","青团","云帆","阿橘"],bot_level="normal")

def normalize_cfg(cfg):
    """Effective config for play; old stored snapshots without bot_level mean normal."""
    out=dict(DEFAULT_CFG)
    if isinstance(cfg,dict):out.update(cfg)
    if out.get("bot_level") not in BOT_LEVELS:out["bot_level"]="normal"
    if isinstance(out.get("names"),list):out["names"]=list(out["names"])
    return out

def bot_level(cfg):
    if isinstance(cfg,dict):
        value=cfg.get("bot_level","normal")
        if value in BOT_LEVELS:return value
    return "normal"

def hand_strength(cards):
    """Deterministic 17/20-card strength estimate used only by configurable bots."""
    counts=Counter(map(rank,cards))
    score=counts.get(14,0)*5+counts.get(13,0)*4+counts.get(12,0)*2
    for r,c in counts.items():
        if c==4:score+=4
        elif c==3:score+=1
        elif c==2 and r>=9:score+=1
    return score

def order(seat):
    return (seat-1)%3

def deadline(s,now,seconds,cfg):
    s["deadline"]=now+seconds
    s["progress_at"]=now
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
        botnames=botnames,round_id=s.get("round_id",0)+1,history=[],progress_at=now)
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
    s.setdefault("history",[])
    s["progress_at"]=now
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
        s["history"].extend(sorted(cards))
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


def _known_cards(s, i):
    """Public cards a bot may remember: own hand, played history, kitty, public reveals."""
    known=set(c for c in s["hands"][i] if type(c) is int)
    for c in s.get("history",[]) or []:
        if type(c) is int and 0<=c<54:known.add(c)
    for c in s.get("kitty",[]) or []:
        if type(c) is int and 0<=c<54:known.add(c)
    public=s.get("public",[])
    for j,hand in enumerate(s.get("hands",[])):
        if j!=i and j<len(public) and public[j]:
            known.update(c for c in hand if type(c) is int and 0<=c<54)
    return known


def _unseen_higher(s, i, rank_value):
    """Count cards with a higher rank that are still unseen from public facts."""
    seen=Counter(rank(c) for c in _known_cards(s, i))
    total=0
    for r in range(rank_value+1,15):
        total+=max(0,(4 if r<13 else 1)-seen.get(r,0))
    return total


def _hard_automatic_cards(s, i):
    hand=s["hands"][i];table=s.get("table_cards") or []
    if not isinstance(hand,list):return suggested(s,i)
    groups={}
    for card in hand:groups.setdefault(rank(card),[]).append(card)
    landlord=s.get("landlord",-1)
    if table:
        if beats(pattern(hand),pattern(table)):
            return hand[:]
        leader=s.get("last_actor",-1)
        partner=3-i-landlord if 0<=landlord<3 and i!=landlord else None
        if (i!=landlord and s.get("passed")==1 and leader==order(i) and
                leader!=landlord and partner==leader and 1<=len(s["hands"][leader])<=2):
            # Give a one/two-card partner the lead after the landlord passed.
            return []
        table_shape=pattern(table)
        enemies=[landlord] if i!=landlord and 0<=landlord<3 else [j for j in range(3) if j!=i]
        if (table_shape and table_shape[0]=="single" and
                any(0<=e<3 and len(s["hands"][e])==1 for e in enemies)):
            # Stop a one-card opponent from winning: use the highest single,
            # not the usual smallest reply. Card history confirms what is live.
            higher=[c for c in hand if rank(c)>table_shape[2]]
            if higher:
                best=max(higher,key=lambda c:(rank(c),-c,_unseen_higher(s,i,rank(c))))
                return [best]
        return suggested(s,i)
    if pattern(hand):return hand[:]
    if 0<=landlord<3 and i!=landlord:
        partner=3-i-landlord
        if (partner!=landlord and len(s["hands"][partner])==1 and
                order(i)==partner):
            # Feed a one-card partner who acts immediately: lead the lowest single.
            return [min(hand,key=lambda c:(rank(c),c))]
    if i==landlord and any(len(s["hands"][j])==1 for j in range(3) if j!=i):
        move=suggested(s,i)
        if move and len(move)>1:return move
        for r in sorted(groups):
            cards=groups[r]
            if len(cards)>=2:
                take=3 if len(cards)>=3 else 2
                return cards[:take]
        # No multi-card play can block the one-card opponent; spend our safest
        # highest single (history tells which higher singles are already gone).
        return [max(hand,key=lambda c:(rank(c),-c,_unseen_higher(s,i,rank(c))))]
    return suggested(s,i)


def automatic_cards(s, i, cfg=None):
    """Choose an automatic move, without inspecting anyone else's private cards.

    The general hint intentionally prefers the same shape and conserves bombs;
    an automated player can instead secure a win from public table facts.
    Normal preserves the original policy byte-for-byte; easy strips the endgame
    cooperation, hard adds public card memory, farmer feeding and one-card endgames.
    """
    level=bot_level(cfg)
    if level=="easy":
        return suggested(s, i)
    if level=="hard":
        return _hard_automatic_cards(s, i)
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


def bot_double_action(s, seat, cfg):
    if bot_level(cfg)=="hard":
        score=hand_strength(s["hands"][seat])
        if score>=13:return "double4"
        if score>=9:return "double2"
    return "double0"


def tick(s,now,cfg):
    stage=s["stage"];t=s["turn"]
    level=bot_level(cfg)
    if stage=="deal" and now>=s["deadline"]:
        if s["deal_round"]<3:s["deal_round"]+=1;deadline(s,now,2,cfg)
        else:
            s["stage"]="bid";take_bid_turn(s,s["first"],now,cfg)
    elif stage=="double":
        schedule=s.get("double_bot_at",())  # older live snapshots finish at the original deadline
        due=[i for i,ts in enumerate(schedule) if ts and ts<=now and not s["doubles"][i]]
        for i in due:
            if s["stage"]!="double":break
            act(s,s["seats"][i],bot_double_action(s,i,cfg),now,cfg)
        if s["stage"]=="double":
            if now>=s["deadline"]:start_play(s,now,cfg)
            elif due:s["bot_at"]=min((ts for i,ts in enumerate(schedule) if ts and not s["doubles"][i]),default=0)
            else:return False
    elif stage=="settling" and now>=s["deadline"]:
        s.update(phase="cooldown",stage="done",deadline=now+COOLDOWN)
    elif t>=0 and (now>=s["deadline"] or 0<s["bot_at"]<=now):
        realbot=s["seats"][t]<0 or s["auto"][t]
        if stage=="bid":
            if realbot and level=="easy":
                action="call" if s["bid_count"]==2 else "decline"
            elif realbot and level=="hard":
                action="call" if s["bid_count"]==2 or hand_strength(s["hands"][t])>=8 else "decline"
            else:
                action="call" if realbot or s["bid_count"]==2 else "decline"
        elif stage=="rob":
            if realbot and level=="easy":
                action="no_rob"
            elif realbot and level=="hard":
                action="rob" if hand_strength(s["hands"][t])>=10 else "no_rob"
            else:
                action="rob" if realbot and RNG.randrange(4)==0 else "no_rob"
        else:
            cs=automatic_cards(s,t,cfg) if realbot else ([] if s["table_cards"] else [s["hands"][t][0]])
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


PLAY_STAGES=("deal","bid","rob","double","play","settling")


def _finite_number(v):
    return type(v) in (int,float) and math.isfinite(v)


def state_problems(s):
    """Return stable reason codes for state that normal advance cannot resolve."""
    phase=s.get("phase")
    if phase not in ("waiting","playing","cooldown"):
        return ["invalid_phase"]
    problems=[]
    seats=s.get("seats");queue=s.get("queue")
    if not isinstance(seats,list) or not isinstance(queue,list) or not isinstance(s.get("seen"),dict):
        return ["invalid_containers"]
    if type(s.get("version")) is not int or s.get("version",0)<0:
        problems.append("invalid_version")
    if any(type(v) not in (int,float) or not math.isfinite(v) for v in s["seen"].values()):
        return ["invalid_seen"]
    if any(type(u) is not int or u<=0 for u in queue):
        problems.append("invalid_queue")
    if phase=="waiting":
        if s.get("stage","")!="":problems.append("invalid_stage")
        if len(seats)>3:problems.append("too_many_seats")
        if any(type(u) is not int or u==0 for u in seats):problems.append("invalid_seat")
        if len(set(seats))!=len(seats):problems.append("duplicate_seat")
        return sorted(set(problems))
    if phase=="cooldown":
        if s.get("stage")!="done":problems.append("invalid_stage")
        if not _finite_number(s.get("deadline")) or s.get("deadline",0)<=0:
            problems.append("invalid_deadline")
        if len(seats)==3 and not s.get("settlement"):problems.append("missing_settlement")
        return sorted(set(problems))
    stage=s.get("stage")
    if stage not in PLAY_STAGES:
        return sorted(set(problems+["invalid_stage"]))
    if len(seats)!=3 or len(set(seats))!=3 or any(type(u) is not int or u==0 for u in seats):
        problems.append("invalid_seats")
    turn=s.get("turn")
    if stage in ("bid","rob","play"):
        if type(turn) is not int or not 0<=turn<3:problems.append("invalid_turn")
    elif turn!=-1:
        problems.append("invalid_turn")
    if not _finite_number(s.get("deadline")) or s.get("deadline",0)<=0:
        problems.append("invalid_deadline")
    if "progress_at" in s and not _finite_number(s.get("progress_at")):
        problems.append("invalid_progress")
    hands=s.get("hands")
    if (not isinstance(hands,list) or len(hands)!=3 or
            any(not isinstance(h,list) or any(type(c) is not int or not 0<=c<54 for c in h) for h in hands)):
        problems.append("invalid_hands")
    doubles=s.get("doubles")
    if (not isinstance(doubles,list) or len(doubles)!=3 or
            any(type(v) is not int or v not in (0,1,2,4) for v in doubles)):
        problems.append("invalid_doubles")
    if stage in ("double","play","settling") and s.get("landlord") not in (0,1,2):
        problems.append("invalid_landlord")
    if not isinstance(s.get("table_cards",[]),list):
        problems.append("invalid_table")
    if stage=="settling":
        wins=s.get("winners")
        if not isinstance(wins,list) or not wins:problems.append("invalid_winners")
    return sorted(set(problems))


def settlement_anomalies(s):
    """Validation flags for a completed round; never reads or includes hands."""
    out=[]
    seats=s.get("seats")
    if not isinstance(seats,list) or len(seats)!=3 or any(type(u) is not int or u==0 for u in seats):
        out.append("invalid_seats")
    else:
        humans=[u for u in seats if u>0]
        if len(set(humans))!=len(humans):out.append("duplicate_participant")
        if not humans:out.append("no_human_participant")
    st=s.get("settlement")
    valid_shape=(isinstance(st,list) and len(st)==3 and
                 all(type(v) is int and not isinstance(v,bool) for v in st))
    if not valid_shape:
        out.append("settlement_shape_invalid")
    else:
        total=sum(st)
        if total!=0:out.append("nonzero_sum")
        try:
            if round_scores(s)!=st:out.append("delta_mismatch")
        except (KeyError,TypeError,ValueError):out.append("delta_unverifiable")
    landlord=s.get("landlord")
    if landlord not in (0,1,2):
        out.append("invalid_landlord")
    else:
        wins=s.get("winners")
        if (not isinstance(wins,list) or not wins or len(set(wins))!=len(wins) or
                any(type(x) is not int or not 0<=x<3 for x in wins)):
            out.append("invalid_winners")
        else:
            expected=[landlord] if landlord in wins else [i for i in range(3) if i!=landlord]
            if sorted(wins)!=sorted(expected):out.append("inconsistent_winners")
        result=s.get("result")
        if result and result not in ("地主获胜","农民获胜"):
            out.append("invalid_result")
        elif result:
            want="地主获胜" if landlord in (wins or []) else "农民获胜"
            if result!=want:out.append("result_mismatch")
    if s.get("phase") not in ("cooldown",None) and s.get("stage") not in ("settling","done",None):
        out.append("premature_settlement")
    return sorted(set(out))


def settlement_audit_record(s, settled_at, extra_flags=()):
    """Build the public-safe audit payload for one settlement."""
    st=s.get("settlement")
    anomalies=set(settlement_anomalies(s))|set(extra_flags or ())
    seats=s.get("seats") if isinstance(s.get("seats"),list) else []
    landlord=s.get("landlord")
    botnames=s.get("botnames") if isinstance(s.get("botnames"),list) else []
    bot_index=0
    participants=[]
    for i,u in enumerate(seats):
        bot=type(u) is int and u<0
        name=""
        if bot:
            name=botnames[bot_index%len(botnames)] if botnames else "系统"
            bot_index+=1
        role=("landlord" if i==landlord else "farmer") if landlord in (0,1,2) else ""
        delta=st[i] if isinstance(st,list) and i<len(st) and type(st[i]) is int and not isinstance(st[i],bool) else 0
        participants.append(dict(seat=i,uid=u if type(u) is int else 0,bot=bot,role=role,name=name,delta=delta))
    delta_sum=sum(p["delta"] for p in participants)
    zero_sum=(isinstance(st,list) and len(st)==3 and
              all(type(v) is int and not isinstance(v,bool) for v in st) and sum(st)==0)
    payload=dict(round_id=s.get("round_id",0),seats=seats,landlord=landlord,
                 winners=s.get("winners"),settlement=st,result=s.get("result"),
                 multiplier=s.get("multiplier"),doubles=s.get("doubles"))
    digest=hashlib.sha256(json.dumps(payload,ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()
    return dict(round_id=s.get("round_id",0),settled_at=settled_at,
                participants=participants,delta_sum=delta_sum,zero_sum=zero_sum,
                anomalies=sorted(anomalies),fingerprint=digest)
