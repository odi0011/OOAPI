"""Authenticated community arcade. Table state is isolated; no community wallets or charges."""
import hashlib
import hmac
import json
import math
import re
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager, closing
from datetime import datetime, timedelta
from time import monotonic as _monotonic, sleep as _sleep
from fastapi import APIRouter, Body, Depends, HTTPException, Header, Response
from . import auth, db
from .sqlite_utils import connect as sqlite_connect
from . import community_games as g

def current_actor(user=Depends(auth.get_current_user),
                  expected: str | None=Header(default=None,alias="X-ODAI-Community-Actor")):
    # Identity always comes from the session. Fail closed before a stale page
    # displays or changes a DIFFERENT signed-in account's table. Absence keeps
    # older clients working: this optional hint grants no permissions.
    if expected is not None and expected != str(user["id"]):
        raise HTTPException(401,"登录账号已切换，请重新确认后操作",headers={"Cache-Control":"private, no-store"})
    return user


router=APIRouter(prefix="/api/community")
_init_lock=threading.Lock()
_initialized=None
_cache_lock=threading.Lock()
_rank_cache=(None,None,0,0,([],0))
_RANK_LIMIT=20
# Hard per-request budget for SQLite lock contention (schema init + write lock).
# Each attempt uses a short busy timeout; locked attempts back off exponentially
# and reopen a clean connection, so a request never waits without bound.
_LOCK_RETRY_BUDGET=8.0
_LOCK_RETRY_ATTEMPT=1.0
_LOCK_RETRY_BASE=0.05
_LOCK_RETRY_MAX=0.5
# Audit retention is bounded by age and row count; only public-safe fields
# (seats/roles/deltas/timestamps/reason codes) are stored.
_AUDIT_RETENTION_DAYS=30
_AUDIT_MAX_ROWS=5000
_HEAL_MAX_ROWS=2000
_STALL_GRACE=30.0
_PROGRESS_TIMEOUT=300.0
_ADVANCE_STEPS=500

def _is_locked(e):
    msg=str(e).lower()
    return "locked" in msg or "busy" in msg

def _abandon(c):
    if c is None:return
    try:
        if c.in_transaction:c.rollback()
    except sqlite3.Error:pass
    try:c.close()
    except sqlite3.Error:pass

def schema(c):
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("BEGIN IMMEDIATE")
    try:
        c.execute("CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY,v TEXT NOT NULL)")
        # Idempotent migration for existing installs; every table read in the
        # lobby/room polling path resolves by key, never a full table scan.
        c.execute("CREATE INDEX IF NOT EXISTS idx_community_kv_key ON kv(k)")
        c.execute("""CREATE TABLE IF NOT EXISTS settlement_audit(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room TEXT NOT NULL,
            round_id INTEGER NOT NULL,
            settled_at REAL NOT NULL,
            participants TEXT NOT NULL,
            delta_sum INTEGER NOT NULL,
            zero_sum INTEGER NOT NULL,
            anomalies TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            UNIQUE(room,round_id))""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_community_settlement_audit_time ON settlement_audit(settled_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_community_settlement_audit_round ON settlement_audit(round_id)")
        c.execute("""CREATE TABLE IF NOT EXISTS room_heal_audit(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room TEXT NOT NULL,
            round_id INTEGER NOT NULL DEFAULT 0,
            detected_at REAL NOT NULL,
            action TEXT NOT NULL,
            reasons TEXT NOT NULL,
            phase_before TEXT,
            stage_before TEXT,
            version_before INTEGER,
            detail TEXT NOT NULL)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_community_room_heal_audit_time ON room_heal_audit(detected_at)")
        for key,val in (("salt",secrets.token_hex(32)),("cfg",json.dumps(g.DEFAULT_CFG))):
            c.execute("INSERT OR IGNORE INTO kv VALUES(?,?)",(key,val))
        # Version the table state: preserve existing seats on upgrade without modifying
        # the retired people's balances or letting rolling workers interpret new scores as money.
        if not c.execute("SELECT 1 FROM kv WHERE k='room2'").fetchone():
            legacy=c.execute("SELECT v FROM kv WHERE k='room'").fetchone()
            room=json.loads(legacy[0]) if legacy else g.fresh()
            room.pop("balances",None)
            if room.get("stage")=="done": room["settlement"]=g.round_scores(room)
            save_or_insert=json.dumps(room)
            c.execute("INSERT OR IGNORE INTO kv(k,v) VALUES('room2',?)",(save_or_insert,))
        c.commit()
    except BaseException:
        try:
            if c.in_transaction:c.rollback()
        except sqlite3.Error:pass
        raise

def _connect(path,deadline):
    remaining=deadline-_monotonic()
    if remaining<=0:raise HTTPException(503,"牌桌忙，请稍后重试")
    c=sqlite_connect(path,timeout=max(0.001,min(_LOCK_RETRY_ATTEMPT,remaining)),slow_query=False)
    c.row_factory=sqlite3.Row
    return c

@contextmanager
def session():
    global _initialized
    if db.pg.configured():
        # The game uses its own transaction lock, independent of wallet writes.
        with db.db() as c:
            try:
                c.execute("SET LOCAL lock_timeout = '8s'")
                c.execute("SELECT pg_advisory_xact_lock(752036211)")
            except sqlite3.OperationalError:
                raise HTTPException(503,"牌桌忙，请稍后重试") from None
            yield c
        return
    path=db.DATA_DIR/"community.sqlite"
    deadline=_monotonic()+_LOCK_RETRY_BUDGET
    delay=_LOCK_RETRY_BASE
    c=None
    while True:
        c=None
        try:
            if _initialized!=path:
                remaining=deadline-_monotonic()
                if remaining<=0 or not _init_lock.acquire(timeout=max(0.0,remaining)):
                    raise HTTPException(503,"牌桌忙，请稍后重试")
                try:
                    if _initialized!=path:
                        c=_connect(path,deadline)
                        schema(c)
                        _initialized=path
                finally:_init_lock.release()
            remaining=deadline-_monotonic()
            if remaining<=0:raise HTTPException(503,"牌桌忙，请稍后重试")
            if c is None:
                c=_connect(path,deadline)
            else:
                c.execute("PRAGMA busy_timeout=%d" % max(1,int(min(_LOCK_RETRY_ATTEMPT,remaining)*1000)))
            c.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as e:
            _abandon(c)
            if not _is_locked(e):raise
            remaining=deadline-_monotonic()
            if remaining<=0:raise HTTPException(503,"牌桌忙，请稍后重试") from None
            _sleep(min(delay,remaining))
            delay=min(delay*2,_LOCK_RETRY_MAX)
        except BaseException:
            _abandon(c)
            raise
    try:
        yield c
        c.commit()
    except sqlite3.OperationalError as e:
        _abandon(c)
        if _is_locked(e):raise HTTPException(503,"牌桌忙，请稍后重试") from None
        raise
    except BaseException:
        _abandon(c)
        raise
    finally:
        try:c.close()
        except sqlite3.Error:pass

def val(c,k):
    return c.execute("SELECT v FROM kv WHERE k=?",(k,)).fetchone()[0]

def save(c,k,v):
    c.execute("UPDATE kv SET v=? WHERE k=?",(json.dumps(v,ensure_ascii=False),k))

def effective_cfg(c):
    return g.normalize_cfg(json.loads(val(c,"cfg")))

def alias(salt,uid,day,*,scope):
    code=hmac.new(salt.encode(),f"community:{scope}:{day}:{uid}".encode(),hashlib.sha256).hexdigest()[:8].upper()
    return "牌友·"+code

def _prune_audit(c,now):
    cutoff=now-_AUDIT_RETENTION_DAYS*86400
    c.execute("DELETE FROM settlement_audit WHERE settled_at<?",(cutoff,))
    c.execute("DELETE FROM settlement_audit WHERE id NOT IN "
              "(SELECT id FROM settlement_audit ORDER BY id DESC LIMIT ?)",(_AUDIT_MAX_ROWS,))
    c.execute("DELETE FROM room_heal_audit WHERE detected_at<?",(cutoff,))
    c.execute("DELETE FROM room_heal_audit WHERE id NOT IN "
              "(SELECT id FROM room_heal_audit ORDER BY id DESC LIMIT ?)",(_HEAL_MAX_ROWS,))

def record_settlement(c,s,now,extra_flags=()):
    """Persist one idempotent, public-safe settlement audit row."""
    if c is None or not isinstance(s,dict):return False
    round_id=s.get("round_id",0)
    if type(round_id) is not int or round_id<=0:return False
    settled_at=now
    if s.get("phase")=="cooldown":
        deadline=s.get("deadline")
        if type(deadline) in (int,float) and deadline>0:
            candidate=deadline-g.COOLDOWN
            if 0<candidate<=now:settled_at=candidate
    audit=g.settlement_audit_record(s,settled_at,extra_flags)
    # Replace internal account ids with settlement-day aliases before storage;
    # the audit table never keeps raw user ids, emails, tokens or cards.
    day=datetime.fromtimestamp(audit["settled_at"],db.TZ).strftime("%Y-%m-%d")
    salt=val(c,"salt")
    for p in audit["participants"]:
        if p["bot"]:
            p["name"]=p.get("name") or "系统"
        else:
            uid=p.pop("uid",0)
            p["name"]=alias(salt,uid,day,scope="audit") if type(uid) is int and uid>0 else "牌友·????????"
        p.pop("uid",None)
    existing=c.execute(
        "SELECT id,fingerprint,anomalies FROM settlement_audit WHERE room='ddz' AND round_id=?",
        (round_id,)).fetchone()
    if existing:
        old_id,old_fp,old_an=existing[0],existing[1],existing[2]
        old_flags=set(json.loads(old_an) if old_an else [])
        merged=set(old_flags)|set(audit["anomalies"])
        if old_fp!=audit["fingerprint"]:
            merged.add("duplicate_settlement")
        if merged!=old_flags:
            c.execute("UPDATE settlement_audit SET anomalies=? WHERE id=?",
                      (json.dumps(sorted(merged),ensure_ascii=False),old_id))
        return False
    c.execute("""INSERT OR IGNORE INTO settlement_audit
        (room,round_id,settled_at,participants,delta_sum,zero_sum,anomalies,fingerprint)
        VALUES(?,?,?,?,?,?,?,?)""",
        ("ddz",round_id,audit["settled_at"],
         json.dumps(audit["participants"],ensure_ascii=False,separators=(",",":")),
         audit["delta_sum"],1 if audit["zero_sum"] else 0,
         json.dumps(audit["anomalies"],ensure_ascii=False),audit["fingerprint"]))
    _prune_audit(c,now)
    return True

def record_heal(c,s,now,action,reasons,detail=None):
    """Audit a self-heal event using only state metadata, never private hands."""
    if c is None:return False
    if not isinstance(s,dict):return False
    round_id=s.get("round_id",0)
    if type(round_id) is not int:round_id=0
    version=s.get("version",0)
    if type(version) is not int:version=0
    c.execute("""INSERT INTO room_heal_audit
        (room,round_id,detected_at,action,reasons,phase_before,stage_before,version_before,detail)
        VALUES(?,?,?,?,?,?,?,?,?)""",
        ("ddz",round_id,now,action,json.dumps(sorted(set(reasons)),ensure_ascii=False),
         str(s.get("phase","")),str(s.get("stage","")),version,
         json.dumps(detail or {},ensure_ascii=False,separators=(",",":"))))
    _prune_audit(c,now)
    return True

def _reset_state(s,now):
    raw_queue=s.get("queue",[])
    queue=[]
    for u in (raw_queue if isinstance(raw_queue,list) else []):
        if type(u) is int and u>0 and u not in queue:queue.append(u)
    raw_seen=s.get("seen",{})
    seen={}
    if isinstance(raw_seen,dict):
        for k,v in raw_seen.items():
            if isinstance(k,str) and type(v) in (int,float) and math.isfinite(v):seen[k]=v
    rnd=s.get("round_id",0)
    if type(rnd) is not int or rnd<0:rnd=0
    ver=s.get("version",0)
    if type(ver) is not int or ver<0:ver=0
    s.clear();s.update(g.fresh())
    s.update(seen=seen,queue=queue,version=ver,round_id=rnd,progress_at=now)

def _repair_waiting(s,now):
    old_seats=s.get("seats") if isinstance(s.get("seats"),list) else []
    seats=[];overflow=[]
    for u in old_seats:
        if type(u) is int and u>0 and u not in seats:
            if len(seats)<3:seats.append(u)
            else:overflow.append(u)
    old_queue=s.get("queue") if isinstance(s.get("queue"),list) else []
    queue=[]
    for u in list(overflow)+list(old_queue):
        if type(u) is int and u>0 and u not in seats and u not in queue:queue.append(u)
    s["phase"]="waiting";s["stage"]="";s["seats"]=seats;s["queue"]=queue
    s["deadline"]=0;s["turn"]=-1;s["result"]="";s["winners"]=[]
    if type(s.get("version")) is not int or s.get("version",0)<0:s["version"]=0
    s["progress_at"]=now

def _repair_settlement(s):
    try:
        expected=g.round_scores(s)
    except (KeyError,TypeError,ValueError):
        return False
    if (not isinstance(expected,list) or len(expected)!=3 or
            any(type(v) is not int for v in expected) or sum(expected)!=0):
        return False
    s["settlement"]=expected
    return True

def advance(c,s,now,cfg):
    """Advance deadlines/self-heal on access; state + audits are serialized atomically."""
    if isinstance(cfg,dict):cfg=g.normalize_cfg(cfg)
    catchup_audited=False
    for _step in range(_ADVANCE_STEPS):
        changed=False
        problems=g.state_problems(s)
        if problems:
            if s.get("phase")=="waiting" and set(problems)<={
                    "duplicate_seat","invalid_seat","too_many_seats","invalid_queue","invalid_version"}:
                record_heal(c,s,now,"repair",problems)
                _repair_waiting(s,now)
            else:
                if s.get("phase")=="cooldown" and s.get("settlement"):
                    record_settlement(c,s,now,extra_flags=problems)
                record_heal(c,s,now,"reset",problems)
                _reset_state(s,now)
            changed=True
        elif s["phase"]=="cooldown":
            if s.get("stage")=="done" and s.get("settlement"):
                flags=g.settlement_anomalies(s)
                if flags:
                    repairable={"nonzero_sum","delta_mismatch","settlement_shape_invalid",
                                "delta_unverifiable"}
                    repaired=set(flags)<=repairable and _repair_settlement(s)
                    record_heal(c,s,now,"repair" if repaired else "reset",flags,
                                detail={"repaired":repaired})
                    if repaired:
                        record_settlement(c,s,now,extra_flags=flags)
                        if c is not None:s["audit_round"]=s.get("round_id",0)
                    else:
                        record_settlement(c,s,now,extra_flags=flags)
                        _reset_state(s,now)
                    changed=True
                elif c is not None and s.get("audit_round")!=s.get("round_id",0):
                    record_settlement(c,s,now)
                    s["audit_round"]=s.get("round_id",0)
            if not changed and s["phase"]=="cooldown" and s["deadline"]<=now:
                old=s;seq=old["version"];rnd=old["round_id"]
                keep={k:old[k] for k in ("seen","queue")}
                s.clear();s.update(g.fresh());s.update(keep,version=seq,round_id=rnd)
                changed=True
        if s["phase"]=="waiting":
            seats=s["seats"][:]
            s["seats"]=[u for u in seats if s["seen"].get(str(u),0)>now-75]
            changed |= s["seats"]!=seats
            if not s["seats"]:s["matched_at"]=0
        queue=s["queue"][:]
        unique=[]
        for u in queue:
            if u not in unique and s["seen"].get(str(u),0)>now-75:
                unique.append(u)
        s["queue"]=unique
        changed |= s["queue"]!=queue and s["phase"]=="waiting"
        if s["phase"]=="waiting":
            while s["queue"] and len(s["seats"])<3:
                u=s["queue"].pop(0);changed=True
                if u not in s["seats"]:
                    s["seats"].append(u)
            if s["seats"] and not s.get("matched_at"):s["matched_at"]=now;changed=True
            if s["seats"] and (len(s["seats"])==3 or (cfg["enabled"] and now>=s["matched_at"]+cfg["fill_seconds"])):
                names=g.RNG.sample(cfg["names"],min(len(cfg["names"]),2))
                # A live match with vacant seats was due at its fill deadline,
                # not at the first poll after a reload or background pause.
                start_at=now if len(s["seats"])==3 else s["matched_at"]+cfg["fill_seconds"]
                while len(s["seats"])<3:
                    s["seats"].append(-len(s["seats"])-1)
                g.start(s,start_at,cfg,names);changed=True
        elif s["phase"]=="playing" and not changed:
            s.setdefault("progress_at",now)
            when=s["deadline"]
            if s.get("bot_at"):when=min(when,s["bot_at"])
            if now>=when:
                if g.tick(s,when,cfg):
                    changed=True
                    if s["phase"]=="cooldown":
                        if not s.get("settlement"):s["settlement"]=g.round_scores(s)
                        flags=g.settlement_anomalies(s)
                        if flags:
                            record_settlement(c,s,now,extra_flags=flags)
                            record_heal(c,s,now,"reset",flags,detail={"settlement":True})
                            _reset_state(s,now)
                        else:
                            record_settlement(c,s,now)
                            if c is not None:s["audit_round"]=s.get("round_id",0)
                    elif now-when>_STALL_GRACE and not catchup_audited:
                        record_heal(c,s,now,"advance",["overdue_deadline"],
                                    detail={"overdue":round(now-when,3)})
                        catchup_audited=True
                else:
                    record_heal(c,s,now,"reset",["no_progress"])
                    _reset_state(s,now)
                    changed=True
            elif now-s.get("progress_at",now)>_PROGRESS_TIMEOUT:
                record_heal(c,s,now,"reset",["progress_timeout"])
                _reset_state(s,now)
                changed=True
        retained={str(u) for u in s["queue"]+s["seats"] if u>0}
        s["seen"]={k:v for k,v in s["seen"].items() if k in retained}
        if changed:
            s["version"]+=1
            s["progress_at"]=now
        else:break
    else:
        record_heal(c,s,now,"reset",["advance_limit"])
        _reset_state(s,now)
        s["version"]+=1
        s["progress_at"]=now

def roomscope(c,uid,now,watch=False):
    cfg=effective_cfg(c);s=json.loads(val(c,"room2"))
    orig=json.dumps(s)
    advance(c,s,now,cfg)
    if watch and uid in s["queue"]+s["seats"] and now-s["seen"].get(str(uid),0)>=10:
        s["seen"][str(uid)]=now
    if json.dumps(s)!=orig:save(c,"room2",s)
    return s,cfg

def summary(s,cfg,uid,now):
    playing=s["phase"]=="playing";match=s.get("matched_at") or 0
    return dict(id="ddz",name="斗地主 · 公开桌",phase=s["phase"],occupied=len(s["seats"]),capacity=3,queued=len(s["queue"]),
        cooldown_until=s["deadline"] if s["phase"]=="cooldown" else 0,
        position=s["queue"].index(uid)+1 if uid in s["queue"] else 0,
        seated=uid in s["seats"] and s["phase"]!="cooldown",robots=sum(u<0 for u in s["seats"]),
        bot_enabled=cfg["enabled"],fill_seconds=cfg["fill_seconds"],matched_at=match,
        bot_fill_at=match+cfg["fill_seconds"] if cfg["enabled"] and match and not playing and s["phase"]=="waiting" else 0)

def project(c,s,cfg,uid,now):
    salt=val(c,"salt");day=db.today_str()
    detail=s["phase"]!="waiting"
    stage=s["stage"];show=stage in ("double","play","settling","done")
    players=[]; bots=0;settled=[];hand=[]
    for i,u in enumerate(s["seats"]):
        if u<0:
            name=s["botnames"][bots%len(s["botnames"])];bots+=1
        else:name=alias(salt,u,day,scope="table")
        cards=s["hands"][i] if detail else []
        if stage=="deal":cards=sorted(s["fullhands"][i][:6*s["deal_round"]])
        if u==uid:hand=cards
        delta=s["settlement"][i] if stage=="done" else 0
        players.append(dict(name=name,seat=i,mine=u==uid,bot=u<0,role=(("landlord" if i==s["landlord"] else "farmer") if show else ""),
            count=len(cards),auto=detail and s["auto"][i],revealed=detail and s["public"][i],
            public_hand=cards if detail and s["public"][i] else [],played=s["played"][i] if detail else [],
            played_name=g.played_name(s["played"][i]) if detail else "",
            label=s["label"][i] if detail else "",mult=s["doubles"][i] if detail else 0,
            avatar=""))
        if stage=="done":settled.append(dict(seat=i,name=name,mine=u==uid,delta=delta,bot=u<0,avatar=""))
    opts=g.valid(s,uid)
    if uid in s["queue"] or (s["phase"]=="waiting" and uid in s["seats"]):opts+=["leave"]
    elif uid not in s["seats"] or s["phase"]=="cooldown":opts+=["join"]
    return dict(**summary(s,cfg,uid,now),now=now,version=s["version"],round_id=s.get("round_id",0),
        stage=stage or "waiting",turn=s["turn"],deadline=s["deadline"],deal_round=s.get("deal_round",0),
        players=players,hand=hand,hint_cards=g.suggested(s,s["turn"]) if "play" in opts else [],kitty=s.get("kitty",[]) if stage in ("play","settling","done") else [],
        table_cards=s["table_cards"],last_actor=s["last_actor"],valid_actions=opts,
        result=s["result"] if stage=="done" else "",
        multiplier=s.get("multiplier",15),bombs=s.get("bombs",0),settlement=settled,
        my_delta=next((x["delta"] for x in settled if x["mine"]),0))

_own_cache=OrderedDict()
_own_lock=threading.Lock()
_own_refresh_lock=threading.Lock()


def _own_read(key):
    with _own_lock:
        hit=_own_cache.get(key)
        if hit and time.monotonic()-hit[0]<20:
            _own_cache.move_to_end(key)
            return hit[1]
    return None


def own_tokens(uid,day,*,through=None):
    # Hits are independent of unrelated cold reads. Bound DB scans to one
    # per worker, and refresh the same cold key only once.
    key=(db.DB_PATH,day,uid) if through is None else (db.DB_PATH,day,uid,through)
    hit=_own_read(key)
    if hit is not None:return hit
    with _own_refresh_lock:
        hit=_own_read(key)
        if hit is not None:return hit
        end=(datetime.fromisoformat(day)+timedelta(days=1)).date().isoformat()
        with closing(db.read_only()) as c:
            query="""SELECT coalesce(sum(prompt_tokens+completion_tokens),0)
             FROM gateway_usage_logs WHERE user_id=? AND created_at>=? AND created_at<?
             AND status_code BETWEEN 200 AND 299 AND error=''"""
            args=(uid,day,end)
            if through is not None:
                query+=(" AND id<=?" if getattr(c, "postgres", False) else " AND rowid<=?")
                args+=(through,)
            total=c.execute(query,args).fetchone()[0]
        with _own_lock:
            _own_cache[key]=(time.monotonic(),total)
            _own_cache.move_to_end(key)
            if len(_own_cache)>512:_own_cache.popitem(last=False)
        return total

def public_profiles(seats):
    """Return only safe on-site identity for people actually seated, never wallet or email."""
    ids=[uid for uid in seats if uid>0]
    if not ids:return {}
    with closing(db.read_only()) as conn:
        rows=conn.execute("SELECT id,username,avatar FROM users WHERE enabled=1 AND id IN ("
                          +",".join("?" for _ in ids)+")",ids).fetchall()
    out={}
    for uid,name,avatar in rows:
        valid_name=(isinstance(name,str) and re.fullmatch(r"[\w.·-]{1,40}",name)
                    and not re.fullmatch(r"[+\d.-]{7,}",name)
                    and not name.lower().startswith(("sk-","sk_","ghp_","akia")))
        # Only local, path-safe avatar files. No third-party tracking requests.
        valid_avatar=isinstance(avatar,str) and re.fullmatch(r"/static/avatars/[a-zA-Z0-9_-]+\.(?:svg|png|webp|jpe?g)",avatar)
        if valid_name:out[uid]=(name,avatar if valid_avatar else "")
    return out


def personalize(ret,uid,seats):
    # The game transaction is already committed. Missing optional profile data
    # must not turn that successful action into an ambiguous error. Existing
    # projections use safe scoped aliases and no avatar, usage or wallet data.
    try:
        public=public_profiles(seats)
    except sqlite3.Error:
        return ret
    for row in ret["players"]+ret["settlement"]:
        profile=public.get(seats[row["seat"]])
        if profile:row["name"],row["avatar"]=profile
    for pl in ret["players"]:
        if pl["mine"]:
            try:pl["tokens"]=own_tokens(uid,db.today_str())
            except sqlite3.Error:pass  # Missing usage stats must not block a table update.
    return ret


def day_leaders(day):
    global _rank_cache
    with _cache_lock:
        key,dt,stamp,as_of,(cached,through)=_rank_cache
        if key==db.DB_PATH and dt==day and time.monotonic()-stamp<15:return cached,as_of,through
        end=(datetime.fromisoformat(day)+timedelta(days=1)).date().isoformat()
        with closing(db.read_only()) as c:
            # Log IDs only advance; successful token counts are set at insert.
            # Pin the row watermark and grouped board to one read transaction.
            if getattr(c, "postgres", False):
                through=c.execute("SELECT coalesce(max(id),0) FROM gateway_usage_logs").fetchone()[0]
            else:
                c.execute("BEGIN")
                through=c.execute("SELECT coalesce(max(rowid),0) FROM gateway_usage_logs").fetchone()[0]
            rows=c.execute("""SELECT user_id,sum(prompt_tokens+completion_tokens) AS n FROM gateway_usage_logs
            WHERE created_at>=? AND created_at<? AND user_id IS NOT NULL AND user_id>0
            AND status_code BETWEEN 200 AND 299 AND error='' GROUP BY user_id HAVING sum(prompt_tokens+completion_tokens)>0
            ORDER BY n DESC,user_id ASC LIMIT ?""",(day,end,_RANK_LIMIT)).fetchall()
        as_of=time.time()
        _rank_cache=db.DB_PATH,day,time.monotonic(),as_of,(rows,through)
        return rows,as_of,through

def rank_snapshot(uid,day):
    # Keep the top-N cache shared and bounded. A user outside the published
    # range gets ONLY their own aggregate, never a guessed rank or another ID.
    meta=dict(state="unavailable",limit=_RANK_LIMIT,as_of=None,my_tokens=None)
    try:
        rows,as_of,through=day_leaders(day)
    except sqlite3.Error:
        return [],meta
    meta.update(state="ready",as_of=as_of)
    mine=next((n for u,n in rows if u==uid),None)
    if mine is None and len(rows)==_RANK_LIMIT:
        try:mine=own_tokens(uid,day,through=through)
        except sqlite3.Error:pass
    elif mine is None:mine=0
    meta["my_tokens"]=mine
    return rows,meta

def query_settlements(c,limit=50,round_id=None,flagged=None):
    limit=max(1,min(int(limit),200))
    where=[];args=[]
    if round_id is not None:
        where.append("round_id=?");args.append(int(round_id))
    if flagged is True:where.append("anomalies!='[]'")
    elif flagged is False:where.append("anomalies='[]'")
    sql=("SELECT id,round_id,settled_at,participants,delta_sum,zero_sum,anomalies,fingerprint "
         "FROM settlement_audit")
    if where:sql+=" WHERE "+" AND ".join(where)
    sql+=" ORDER BY id DESC LIMIT ?";args.append(limit)
    rows=c.execute(sql,args).fetchall()
    salt=val(c,"salt")
    records=[]
    for row in rows:
        id_,rnd,ts,players,delta_sum,zero_sum,anomalies,digest=row
        day=datetime.fromtimestamp(ts,db.TZ).strftime("%Y-%m-%d")
        out_players=[]
        for p in json.loads(players):
            uid=p.get("uid");bot=bool(p.get("bot")) or type(uid) is int and uid<0
            if bot:name=p.get("name") or "系统"
            elif type(uid) is int and uid>0:name=alias(salt,uid,day,scope="audit")
            else:name=p.get("name") or "牌友·????????"
            out_players.append(dict(seat=p.get("seat"),role=p.get("role",""),
                                    bot=bot,name=name,delta=p.get("delta",0)))
        records.append(dict(id=id_,room="ddz",round_id=rnd,settled_at=ts,
                            settled_at_iso=datetime.fromtimestamp(ts,db.TZ).isoformat(),
                            settled_date=day,participants=out_players,
                            delta_sum=delta_sum,zero_sum=bool(zero_sum),
                            anomalies=json.loads(anomalies),digest=str(digest)[:16]))
    return records

def query_heals(c,limit=50,round_id=None):
    limit=max(1,min(int(limit),200))
    where=[];args=[]
    if round_id is not None:
        where.append("round_id=?");args.append(int(round_id))
    sql=("SELECT id,round_id,detected_at,action,reasons,phase_before,stage_before,"
         "version_before,detail FROM room_heal_audit")
    if where:sql+=" WHERE "+" AND ".join(where)
    sql+=" ORDER BY id DESC LIMIT ?";args.append(limit)
    rows=c.execute(sql,args).fetchall()
    records=[]
    for row in rows:
        id_,rnd,ts,action,reasons,phase,stage,version,detail=row
        records.append(dict(id=id_,room="ddz",round_id=rnd,detected_at=ts,
                            detected_at_iso=datetime.fromtimestamp(ts,db.TZ).isoformat(),
                            action=action,reasons=json.loads(reasons),
                            phase_before=phase,stage_before=stage,
                            version_before=version,detail=json.loads(detail)))
    return records

def header(resp):
    resp.headers["Cache-Control"]="private, no-store"

@router.get("/lobby")
def lobby(response:Response,user=Depends(current_actor)):
    header(response);uid=user["id"];day=db.today_str()
    rows,ranking=rank_snapshot(uid,day)
    with session() as c:
        now=time.time()  # Clock at serialization, not request arrival before lock contention.
        s,cfg=roomscope(c,uid,now,True);salt=val(c,"salt")
        return dict(now=now,date=day,timezone="Asia/Shanghai",
            ranking=ranking,rooms=[summary(s,cfg,uid,now)],leaders=[dict(rank=i+1,name=alias(salt,u,day,scope="rank"),mine=u==uid,tokens=n) for i,(u,n) in enumerate(rows)])

@router.get("/rooms/ddz")
def room(response:Response,user=Depends(current_actor)):
    header(response);uid=user["id"]
    with session() as c:
        now=time.time()  # Clock at serialization, not request arrival before lock contention.
        s,cfg=roomscope(c,uid,now,True);ret=project(c,s,cfg,uid,now)
    return personalize(ret,uid,s["seats"])

def membership_error(s, uid, name, body):
    """Old clients send no intent; new clients bind their click to a room transition.

    Evaluated inside the same write transaction as join/leave. A global version
    precondition would reject compatible concurrent joins; check the advertised
    transition instead. A repeated completed join/leave remains harmless.
    """
    if "membership_intent" not in body:
        return None
    intent=body["membership_intent"]
    allowed=("seat_now","queue_next") if name=="join" else ("cancel_queue","cancel_seat")
    if intent not in allowed or type(body.get("round_id")) is not int:
        return HTTPException(400,"匹配操作格式不正确")
    queued=uid in s["queue"]
    seated=uid in s["seats"] and s["phase"]!="cooldown"
    available=s["phase"]=="waiting" and len(s["seats"])<3
    same_round=s.get("round_id",0)==body["round_id"]
    if intent=="seat_now":
        ok=seated or (same_round and available and not queued)
    elif intent=="queue_next":
        ok=queued or seated or (same_round and not available)
    elif intent=="cancel_queue":
        ok=(queued and same_round) or (not queued and not seated)
    else:
        ok=(seated and same_round and s["phase"]=="waiting" and not queued) or (not seated and not queued)
    return None if ok else HTTPException(409,"牌桌状态已变化，请重新确认入座或候场")

@router.post("/rooms/ddz/action")
def action(response:Response,body:dict=Body(...),user=Depends(current_actor)):
    header(response);uid=user["id"];err=None
    with session() as c:
        now=time.time()  # Clock at serialization, not request arrival before lock contention.
        s,cfg=roomscope(c,uid,now,True)
        name=body.get("action")
        matching=(body.get("round_id")==s.get("round_id",0) and body.get("stage")==s["stage"])
        simultaneous=(name in ("double0","double2","double4") and s["stage"]=="double")
        simultaneous|=(name=="reveal" and s["stage"]=="deal" and body.get("deal_round")==s["deal_round"])
        membership=name in ("join","leave")
        guard=membership_error(s,uid,name,body) if membership else None
        if guard is not None:
            err=guard
        elif not membership and not (matching and simultaneous) and (type(body.get("version"))!=int or body["version"]!=s["version"]):
            err=HTTPException(409,"牌桌已更新，请按新牌局重试")
        else:
            try:
                if name=="join":
                    if uid not in s["queue"] and (uid not in s["seats"] or s["phase"]=="cooldown"):
                        if len(s["queue"])>=128:raise g.Illegal("等候队列已满")
                        s["queue"].append(uid);s["seen"][str(uid)]=now
                elif name=="leave":
                    if uid in s["queue"]:s["queue"].remove(uid)
                    elif s["phase"]=="waiting" and uid in s["seats"]:s["seats"].remove(uid)
                    elif uid in s["seats"] and s["phase"]=="playing":raise g.Illegal("本局已开始，可开启托管")
                else:
                    cards=body.get("cards",[])
                    if not isinstance(name,str) or not isinstance(cards,list) or len(cards)>20 or any(type(x)!=int for x in cards):raise g.Illegal("动作格式不正确")
                    if uid not in s["seats"]:raise g.Illegal("不在牌桌中")
                    g.act(s,uid,name,now,cfg,cards)
                if not membership:s["version"]+=1
                advance(c,s,now,cfg);save(c,"room2",s)
            except g.Illegal as e:err=HTTPException(400,str(e))
        ret=project(c,s,cfg,uid,now)
    if err:raise err
    return personalize(ret,uid,s["seats"])

def admin(user=Depends(current_actor)):
    if user["role"]!="superadmin":raise HTTPException(403,"仅超级管理员可操作")
    return user

@router.get("/settings")
def settings(response:Response,_=Depends(admin)):
    header(response)
    with session() as c:return json.loads(val(c,"cfg"))

@router.put("/settings")
def config(response:Response,body:dict=Body(...),_=Depends(admin)):
    header(response)
    # New clients submit the snapshot they edited. Legacy clients keep the original contract.
    body=dict(body)
    has_expected="expected" in body
    expected=body.pop("expected",None)
    if "difficulty" in body:
        if "bot_level" in body:raise HTTPException(422,"配置字段无效")
        body["bot_level"]=body.pop("difficulty")
    allowed=set(g.DEFAULT_CFG)
    legacy_required=allowed-{"bot_level"}
    if set(body)-allowed or not legacy_required<=set(body):raise HTTPException(422,"配置字段无效")
    if "bot_level" in body:
        level=body["bot_level"]
        if not isinstance(level,str):raise HTTPException(422,"机器人难度无效")
        level={"简单":"easy","普通":"normal","困难":"hard"}.get(level.strip(),level.strip().lower())
        if level not in g.BOT_LEVELS:raise HTTPException(422,"机器人难度无效")
        body["bot_level"]=level
    if type(body["enabled"])!=bool:raise HTTPException(422,"配置字段无效")
    for key,lo,hi in (("fill_seconds",5,60),("bot_min_ms",400,5000),("bot_max_ms",400,5000)):
        if type(body[key])!=int or not lo<=body[key]<=hi:raise HTTPException(422,"等待时间或行动延迟超出范围")
    if body["bot_max_ms"]<body["bot_min_ms"]:raise HTTPException(422,"最大延迟不能小于最小延迟")
    names=body["names"]
    if not isinstance(names,list) or not 2<=len(names)<=32 or not all(isinstance(n,str) and 1<=len(n.strip())<=12 and n.isprintable() for n in names):raise HTTPException(422,"请填写2至32个昵称，每个不超过12字")
    body["names"]=list(dict.fromkeys(n.strip() for n in names))
    if len(body["names"])<2:raise HTTPException(422,"昵称不能完全相同")
    with session() as c:
        current=json.loads(val(c,"cfg"))
        # Compare-and-save in the same write transaction; repeated identical saves are safe.
        if has_expected and current!=expected and current!=body:
            raise HTTPException(409,"游戏设置已变更。当前草稿未保存，请重新载入最新设置后再编辑。")
        save(c,"cfg",body)
    return body

@router.get("/audit/settlements")
def audit_settlements(response:Response,limit:int=50,round_id:int|None=None,
                      flagged:bool|None=None,_=Depends(admin)):
    header(response)
    if not 1<=limit<=200:raise HTTPException(422,"查询条数超出范围")
    with session() as c:
        records=query_settlements(c,limit=limit,round_id=round_id,flagged=flagged)
    return dict(records=records,retention=dict(days=_AUDIT_RETENTION_DAYS,
                                              max_rows=_AUDIT_MAX_ROWS))

@router.get("/audit/heals")
def audit_heals(response:Response,limit:int=50,round_id:int|None=None,
                _=Depends(admin)):
    header(response)
    if not 1<=limit<=200:raise HTTPException(422,"查询条数超出范围")
    with session() as c:
        records=query_heals(c,limit=limit,round_id=round_id)
    return dict(records=records,retention=dict(days=_AUDIT_RETENTION_DAYS,
                                              max_rows=_HEAL_MAX_ROWS))
