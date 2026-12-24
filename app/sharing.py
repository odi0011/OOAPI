"""Account ownership, admission and transfer ledger. All monetary writes use the caller's transaction."""
import hashlib
import json
import time
from decimal import Decimal, ROUND_HALF_UP
from fastapi import APIRouter, Depends, HTTPException
from . import auth, db, history

router = APIRouter(prefix="/api/hosting")
DEFAULT = dict(fee=5, limit=0, apps=[], groups=[])
STEP = Decimal("0.00000001")


def identities(app, cred, profile):
    site = str(profile.get("base_url") or cred.get("base_url") or "").lower().rstrip("/") if app in db.RELAY_APPS else app
    uid = profile.get("uid") or profile.get("user_id") or cred.get("uid") or cred.get("account_id")
    values = []
    if uid:
        values.append(("uid", str(uid)))
    elif profile.get("email"):
        values.append(("email", str(profile["email"]).strip().lower()))
    for k in ("api_key","access_token","accessToken","refresh_token","refreshToken","token","session_key","cookie"):
        if isinstance(cred.get(k),str) and cred[k].strip():
            values.append(("key",cred[k].strip()))
    return {hashlib.sha256(json.dumps([site,k,v]).encode()).hexdigest() for k,v in values}


def index_identity(c, aid, app, cred, profile, required=False):
    fingerprints = identities(app,cred,profile)
    if required and not fingerprints:
        raise HTTPException(422,"无法验证账户身份，请使用支持的登录方式")
    if not fingerprints:
        return
    c.execute("DELETE FROM hosting_identity WHERE aid=?", (aid,))
    for fp in fingerprints:
        if c.execute("SELECT 1 FROM hosting_identity WHERE fp=?", (fp,)).fetchone():
            raise HTTPException(409,"该上游账户已存在或正在审核")
        c.execute("INSERT INTO hosting_identity VALUES(?,?)",(fp,aid))


def init(c):
    c.executescript("""
    DROP INDEX IF EXISTS one_pending_account;
    CREATE TABLE IF NOT EXISTS hosting_policy(id INTEGER PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS hosting_self(uid INTEGER PRIMARY KEY, allowed INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS hosting_identity(fp TEXT PRIMARY KEY, aid INTEGER REFERENCES accounts(id) ON DELETE CASCADE);
    CREATE INDEX IF NOT EXISTS idx_host_identity ON hosting_identity(aid);
    CREATE TABLE IF NOT EXISTS hosting(
      aid INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE, owner INTEGER, shared INTEGER NOT NULL,
      requested INTEGER, stopped INTEGER DEFAULT 0, paused INTEGER DEFAULT 0,
      percent REAL DEFAULT 100, total REAL, calls INTEGER DEFAULT 0,tokens INTEGER DEFAULT 0,images INTEGER DEFAULT 0);
    CREATE INDEX IF NOT EXISTS idx_host_owner ON hosting(owner);
    CREATE TABLE IF NOT EXISTS platform_ownership(aid INTEGER PRIMARY KEY,owner INTEGER NOT NULL);
    CREATE TRIGGER IF NOT EXISTS platform_claim AFTER INSERT ON hosting WHEN NEW.shared=0 AND NEW.owner IS NOT NULL
      BEGIN INSERT OR IGNORE INTO platform_ownership VALUES(NEW.aid,NEW.owner); END;
    CREATE TABLE IF NOT EXISTS hosting_requests(
      rid TEXT PRIMARY KEY,aid INTEGER,uid INTEGER,owner INTEGER,shared INTEGER,fee REAL,identity TEXT,
      expires INTEGER,log_id INTEGER UNIQUE,created_at TEXT,charge REAL,commission REAL,income REAL,detail TEXT);
    CREATE INDEX IF NOT EXISTS idx_host_pending ON hosting_requests(expires) WHERE log_id IS NULL;
    CREATE INDEX IF NOT EXISTS idx_host_income ON hosting_requests(owner,log_id DESC);
    CREATE INDEX IF NOT EXISTS idx_host_usage ON hosting_requests(aid,created_at);
    CREATE TABLE IF NOT EXISTS hosting_decisions(uid INTEGER,aid INTEGER,app TEXT,name TEXT,reason TEXT,created_at TEXT);
    CREATE TRIGGER IF NOT EXISTS host_user_disabled AFTER UPDATE OF enabled ON users WHEN NEW.enabled=0
      BEGIN UPDATE hosting SET stopped=1 WHERE owner=NEW.id AND shared=1; END;
    CREATE TRIGGER IF NOT EXISTS host_user_deleted BEFORE DELETE ON users
      BEGIN DELETE FROM accounts WHERE id IN (SELECT aid FROM hosting WHERE owner=OLD.id AND shared=1); END;
    CREATE TRIGGER IF NOT EXISTS host_first_admin AFTER INSERT ON users WHEN NEW.role='superadmin'
      BEGIN UPDATE hosting SET owner=NEW.id WHERE owner IS NULL; END;
    """)
    admin = platform(c)
    for r in c.execute("SELECT * FROM accounts WHERE id NOT IN (SELECT aid FROM hosting)").fetchall():
        claim(c,r["id"],r["pending_by"] or admin,bool(r["pending_by"]),None)
    c.execute("UPDATE hosting SET owner=? WHERE owner IS NULL", (admin,))
    c.execute("INSERT OR IGNORE INTO platform_ownership SELECT aid,owner FROM hosting WHERE shared=0 AND owner IS NOT NULL")
    for r in c.execute("SELECT * FROM accounts WHERE id NOT IN (SELECT aid FROM hosting_identity)").fetchall():
        cred=json.loads(r["credential"])
        if r["app"]==db.OPENAI_APP:
            cred=db._official_runtime_credentials(cred)
        index_identity(c,r["id"],r["app"],cred,json.loads(r["profile"] or "{}"))


def platform(c):
    row=c.execute("SELECT id FROM users WHERE role='superadmin' AND enabled=1 ORDER BY id LIMIT 1").fetchone()
    return row[0] if row else None


def claim(c, aid, owner, shared, requested):
    c.execute("INSERT INTO hosting(aid,owner,shared,requested) VALUES(?,?,?,?)",(aid,owner,int(shared),requested))


def policy(c):
    row=c.execute("SELECT value FROM hosting_policy WHERE id=1").fetchone()
    return json.loads(row[0]) if row else DEFAULT.copy()


def validate(c, uid, app, gid):
    cfg=policy(c)
    if not c.execute("SELECT 1 FROM users WHERE id=? AND enabled=1",(uid,)).fetchone():
        raise HTTPException(403,"用户已停用")
    if app not in cfg["apps"]:
        raise HTTPException(403,"此应用未开放托管")
    if gid is not None and (gid not in cfg["groups"] or not c.execute("SELECT 1 FROM account_groups WHERE id=? AND enabled=1",(gid,)).fetchone()):
        raise HTTPException(403,"不可申请此分组")
    if cfg["limit"] and c.execute("SELECT count(*) FROM hosting WHERE owner=? AND shared=1",(uid,)).fetchone()[0]>=cfg["limit"]:
        raise HTTPException(409,"托管账户数已达上限，含待审核账户")


def admit(c,aid,app,cred,profile,actor):
    uid=actor["id"] if actor else platform(c)
    gid=actor.get("requested") if actor else None
    if actor:
        validate(c,uid,app,gid)
    index_identity(c,aid,app,cred,profile,bool(actor))
    claim(c,aid,uid,bool(actor),gid)
    if actor:
        c.execute("UPDATE hosting SET percent=?,total=? WHERE aid=?",(actor.get("percent",100),actor.get("total",0),aid))


def eligible(c, h, uid, image=False):
    if h["pending_by"] or h["paused"] or h["stopped"]:
        return False
    if not h["shared"]:
        return True
    if not h["active"] or not h["percent"] or (uid==h["owner"] and not h["own"]):
        return False
    if h["calls"] or h["tokens"] or h["images"]:
        calls,tokens,images=c.execute("""SELECT count(*),coalesce(sum(prompt_tokens+completion_tokens),0),
           coalesce(sum(protocol='openai_images'),0) FROM gateway_usage_logs
           WHERE account_id=? AND created_at>=? AND status_code BETWEEN 200 AND 299""",(h["aid"],db.today_str())).fetchone()
        if (h["calls"] and calls>=h["calls"]) or (h["tokens"] and tokens>=h["tokens"]) or (image and h["images"] and images>=h["images"]):
            return False
    return True


BASE="""SELECT h.*,a.pending_by,u.enabled active,coalesce(s.allowed,0) own FROM hosting h
    JOIN accounts a ON a.id=h.aid LEFT JOIN users u ON u.id=h.owner LEFT JOIN hosting_self s ON s.uid=h.owner """


def candidates(members,uid,image=False):
    if uid is None or not members:
        return members
    with db.db() as c:
        keep = {h["aid"] for h in c.execute(BASE+" WHERE h.aid IN ("+",".join("?" for _ in members)+")",
                 [m["account_id"] for m in members]) if eligible(c,h,uid,image)}
    return [m for m in members if m["account_id"] in keep]


def below_limit(h, values):
    windows=[w["remaining"] for w in values.get("windows",[]) if type(w.get("remaining")) in (float,int)]
    if type(values.get("remaining_percent")) in (float,int):
        windows.append(values["remaining_percent"])
    if windows:
        return min(windows)>100-h["percent"]
    left=next((values[k] for k in ("balance","credits_total","credits","remaining","quota","points") if type(values.get(k)) in (int,float)),None)
    return bool(h["total"] and left is not None and left*100>h["total"]*(100-h["percent"]))


def probe(aid,rid):
    with db.db() as c:
        h=c.execute("SELECT * FROM hosting WHERE aid=?",(aid,)).fetchone()
        if not h or not h["shared"] or h["percent"]==100 or c.execute("SELECT 1 FROM hosting_requests WHERE rid=? AND aid=?",(rid,aid)).fetchone():
            return None
    from .main import api_balance
    from .gateway_db import SettlementError
    try:
        if below_limit(h,api_balance(aid,refresh=True).get("values") or {}):
            return h["percent"],h["total"]
    except Exception:
        pass
    raise SettlementError(503,"共享额度已达保护线或额度不可核实")


def hold(c,rid,aid,uid,now,checked,image):
    from .gateway_db import SettlementError
    prev=c.execute("SELECT * FROM hosting_requests WHERE rid=?",(rid,)).fetchone()
    if prev and prev["log_id"]:
        raise SettlementError(409,"请求已结算")
    if prev and prev["aid"]==aid:
        c.execute("UPDATE hosting_requests SET expires=? WHERE rid=?",(now+1200,rid))
        return
    h=c.execute(BASE+" WHERE h.aid=?",(aid,)).fetchone()
    if not h or not eligible(c,h,uid,image):
        raise SettlementError(503,"账户已暂停共享")
    if h["shared"] and (h["percent"]<100 or h["calls"] or h["images"] or h["tokens"]):
        if h["percent"]<100 and checked!=(h["percent"],h["total"]):
            raise SettlementError(503,"共享额度未确认")
        if c.execute("SELECT 1 FROM hosting_requests WHERE aid=? AND expires>? AND log_id IS NULL",(aid,now)).fetchone():
            raise SettlementError(503,"共享额度核算中")
    c.execute("DELETE FROM hosting_requests WHERE rid=? AND log_id IS NULL",(rid,))
    c.execute("DELETE FROM hosting_requests WHERE log_id IS NULL AND expires<=?",(now,))
    c.execute("""INSERT INTO hosting_requests(rid,aid,uid,owner,shared,fee,identity,expires)
         VALUES(?,?,?,?,?,?,?,?)""",(rid,aid,uid,h["owner"],h["shared"],policy(c)["fee"],json.dumps(history.actor(c,h["owner"])),now+1200))


def settle(c,rid,aid,uid,charge,snap,archive,now):
    row=c.execute("SELECT * FROM hosting_requests WHERE rid=? AND aid=?",(rid,aid)).fetchone() if rid else None
    if row:
        archive["owner"]=json.loads(row["identity"])
    elif aid:
        h=c.execute("SELECT owner FROM hosting WHERE aid=?",(aid,)).fetchone()
        if h:
            archive["owner"]=history.actor(c,h[0])
    if not row and charge and aid and c.execute("SELECT 1 FROM hosting WHERE aid=? AND shared=1",(aid,)).fetchone():
        raise ValueError("托管请求缺少结算凭据")
    if not row or not row["shared"]:
        return None
    if row["uid"]!=uid:
        raise ValueError("账户归属不一致")
    amount=Decimal(str(charge))
    fee=(amount*Decimal(str(row["fee"]))/100).quantize(STEP,rounding=ROUND_HALF_UP)
    income=float(amount-fee)
    if income:
        if not c.execute("UPDATE users SET balance_od=round(balance_od+?,8) WHERE id=?",(income,row["owner"])).rowcount:
            raise ValueError("收益账户不存在")
    snap["sharing"]=dict(rate=row["fee"],fee=float(fee),income=income)
    previous=snap.get("meter") or {}
    snap["meter"]=dict(mode="shared",known=True,basis="shared",
                       credits=previous.get("credits"),receipt=previous.get("receipt"))
    return row["owner"],income,float(fee)


def finish(c,rid,log_id,now,split,charge,archive):
    if not rid:
        return
    if not split:
        c.execute("DELETE FROM hosting_requests WHERE rid=? AND log_id IS NULL",(rid,))
        return
    detail={k:archive.get(k) for k in ("username","avatar","group_name","native_label","native_icon","account_name")}
    c.execute("""UPDATE hosting_requests SET log_id=?,created_at=?,charge=?,commission=?,income=?,detail=?
          WHERE rid=? AND log_id IS NULL""",(log_id,now,charge,split[2],split[1],json.dumps(detail),rid))

def decision(c,row,approve):
    h=c.execute(BASE+" WHERE h.aid=?",(row["id"],)).fetchone()
    if not approve:
        c.execute("INSERT INTO hosting_decisions VALUES(?,?,?,?,?,?)",(h["owner"],h["aid"],row["app"],row["name"],"已驳回",db.now_str()))
        return
    from .main import _require_new_proxy
    _require_new_proxy(row["app"],json.loads(row["profile"]).get("proxy_id"))
    cfg=policy(c)
    if not h["active"] or row["app"] not in cfg["apps"]:
        raise HTTPException(409,"用户或应用已停用")
    if h["requested"] in cfg["groups"]:
        c.execute("""INSERT OR IGNORE INTO account_group_members(group_id,account_id)
                     SELECT id,? FROM account_groups WHERE id=? AND enabled=1""",(h["aid"],h["requested"]))


read=auth.require_permission("accounts:read")


def admin(user):
    if user["role"]!="superadmin":
        raise HTTPException(403,"仅超管可操作")


@router.get("/policy")
def config(user=Depends(read)):
    from . import providers
    with db.db() as c:
        cfg=policy(c)
        privileged=user["role"]=="superadmin"
        groups=[dict(r) for r in c.execute("SELECT id,name FROM account_groups WHERE enabled=1") if privileged or r["id"] in cfg["groups"]]
        disabled=[dict(r) for r in c.execute("SELECT id,name FROM account_groups WHERE enabled=0")] if privileged else []
        icons={}
        for gid,app in c.execute("SELECT m.group_id,a.app FROM account_group_members m JOIN accounts a ON a.id=m.account_id WHERE m.enabled=1 ORDER BY m.priority DESC,m.weight DESC,a.id"):
            icons.setdefault(gid,{})[app]=history.app_info(app)
        for g in groups+disabled:
            g["apps"]=list(icons.get(g["id"],{}).values())
        return dict(cfg,disabled=disabled,choices=groups,available=list(providers.APPS) if privileged else cfg["apps"])


@router.put("/policy")
def save(body:dict,user=Depends(read)):
    admin(user)
    from . import providers
    cfg={k:body.get(k,v) for k,v in DEFAULT.items()}
    if (type(cfg["fee"]) not in (int,float) or not 0<=cfg["fee"]<=100 or type(cfg["limit"])!=int
        or cfg["limit"]<0 or not isinstance(cfg["apps"],list) or not isinstance(cfg["groups"],list)
        or any(type(x)!=int for x in cfg["groups"]) or any(type(x)!=str or x not in providers.APPS for x in cfg["apps"])):
        raise HTTPException(422,"托管设置无效")
    with db.db() as c:
        c.execute("INSERT OR REPLACE INTO hosting_policy VALUES(1,?)",(json.dumps(cfg),))
    return cfg


@router.get("")
def overview(manage:bool=False,page:int=1,user=Depends(read),account:int=0,q:str="",app:str="",origin:str="",group:str="",status:str=""):
    uid=user["id"]
    if manage:
        admin(user)
    with db.db() as c:
        own=c.execute("SELECT allowed FROM hosting_self WHERE uid=?",(uid,)).fetchone()
        source=""" FROM hosting h JOIN accounts a ON a.id=h.aid LEFT JOIN users u ON u.id=h.owner
           LEFT JOIN account_groups g ON g.id=h.requested """
        conditions=["1"] if manage else ["h.owner=? AND (h.shared=1 OR ?)"]
        args=[] if manage else [uid,user["role"]=="superadmin"]
        if manage:
            if app:
                conditions.append("a.app=?")
                args.append(app)
            if origin:
                conditions.append("h.shared=?")
                args.append(int(origin=="托管"))
            if q.strip():
                conditions.append("instr(lower(a.name||' '||a.id||' '||coalesce(u.username,'')),lower(?))>0")
                args.append(q.strip())
            if group:
                conditions.append("EXISTS(SELECT 1 FROM account_group_members m JOIN account_groups t ON t.id=m.group_id WHERE m.account_id=a.id AND t.name=?)")
                args.append(group)
            if status:
                conditions.append("""CASE WHEN a.pending_by IS NOT NULL THEN '待审核' WHEN h.stopped THEN '管理停用'
                 WHEN h.paused THEN '已暂停' WHEN (SELECT sum(status='failed') FROM (SELECT status FROM runs WHERE account_id=a.id AND kind='chat' AND status IN ('success','already','failed') ORDER BY id DESC LIMIT 4))=4 THEN '探测恢复中'
                 WHEN EXISTS(SELECT 1 FROM account_group_members m JOIN account_groups t ON t.id=m.group_id WHERE m.account_id=a.id AND m.enabled AND t.enabled) THEN '已启用' ELSE '未分配' END=?""")
                args.append(status)
        source+=" WHERE "+" AND ".join(conditions)
        if manage:
            total=c.execute("SELECT count(*)"+source,args).fetchone()[0]
        accounts=[dict(r) for r in c.execute("""SELECT h.*,a.app,a.name,a.pending_by,a.created_at,u.username,u.avatar,g.name requested_name,
           (SELECT coalesce(round(sum(income),8),0) FROM hosting_requests x WHERE x.aid=h.aid AND x.owner=h.owner) earned"""
           +source+" ORDER BY a.id DESC"+(" LIMIT 25 OFFSET ?" if manage else ""),args+([max(0,page-1)*25] if manage else []))]
        visible={a["aid"]:a for a in accounts}
        for a in accounts:
            a.update(groups=[],calls=0,tokens=0,cached=0,revenue=0,commission=0,
                     suspended=db.dispatch_paused(c,a["aid"]))
            last=c.execute("SELECT status,created_at FROM runs WHERE account_id=? AND kind='chat' ORDER BY id DESC LIMIT 1",(a["aid"],)).fetchone()
            a["test"]=dict(last) if last else None
        c.execute("CREATE TEMP TABLE host_page(id INTEGER PRIMARY KEY)")
        c.executemany("INSERT INTO host_page VALUES(?)",[(i,) for i in visible])
        for aid,name,enabled in c.execute("""SELECT m.account_id,g.name,g.enabled AND m.enabled
                FROM account_group_members m JOIN account_groups g ON g.id=m.group_id WHERE m.account_id IN host_page ORDER BY g.name"""):
            if aid in visible:
                visible[aid]["groups"].append(name if enabled else name+"（停用）")
        badges={}
        for gid,name,visibility,factor,app in c.execute("""SELECT g.id,g.name,g.visibility,g.price_factor,a.app
                FROM account_groups g JOIN account_group_members m ON m.group_id=g.id
                JOIN accounts a ON a.id=m.account_id WHERE m.enabled=1 AND g.id IN (SELECT group_id FROM account_group_members WHERE account_id IN host_page) ORDER BY m.priority DESC,m.weight DESC,a.id"""):
            badge=badges.setdefault(name,dict(visibility=visibility,factor=factor,apps={}))
            badge["apps"][app]=history.app_info(app)
        for a in accounts:
            a["badges"]={}
            for label in a["groups"]:
                b=badges.get(label.removesuffix("（停用）"))
                if b:
                    a["badges"][label]=dict(b,apps=list(b["apps"].values()))
        for r in c.execute("""SELECT account_id,count(*) calls,sum(prompt_tokens+completion_tokens) tokens,sum(prompt_tokens) inputs,sum(cache_write_tokens) writes,
                sum(cache_read_tokens) cached,round(sum(cost_od),8) revenue,round(sum(profit_od),8) commission
                FROM gateway_usage_logs WHERE created_at>=? AND account_id IN host_page GROUP BY account_id""",(db.today_str(),)):
            if r[0] in visible:
                visible[r[0]].update(dict(r))
        if user["role"]!="superadmin":
            for a in accounts:
                a.pop("commission",None)
        if manage:
            return dict(accounts=accounts,admin=True,totalRows=total)
        if user["role"]=="superadmin":
            source=""" FROM gateway_usage_logs l JOIN platform_ownership p ON p.aid=l.account_id WHERE p.owner=? AND (?=0 OR p.aid=?)"""
            count,total=c.execute("SELECT count(*),coalesce(round(sum(cost_od),8),0)"+source,(uid,account,account)).fetchone()
            logs=[]
            for r in c.execute("""SELECT l.id log_id,account_id aid,l.created_at,cost_od charge,model,native_model,
                    prompt_tokens,completion_tokens,status_code,latency_ms,cache_read_tokens,cache_write_tokens,ttft_ms,protocol,native_app,archive_json,json_extract(price_snapshot,'$.factor') factor,
                    json_extract(price_snapshot,'$.meter.receipt.raw') debit_raw,
                    json_extract(price_snapshot,'$.meter.receipt.unit') debit_unit,
                    json_extract(price_snapshot,'$.meter.credits') debit_credits,
                    CASE WHEN json_extract(price_snapshot,'$.meter.known')=1 THEN profit_od END profit"""
                    +source+" ORDER BY l.id DESC LIMIT 25 OFFSET ?",(uid,account,account,max(0,page-1)*25)):
                item=dict(r)
                archive=json.loads(item.pop("archive_json") or "{}")
                item.update({k:archive.get(k) for k in ("username","avatar","group_name","account_name","native_icon","group_apps","group_visibility","group_factor","model_icons","native_multiplier")})
                item["group_factor"]=item.pop("factor") or item.get("group_factor")
                logs.append(item)
            return dict(accounts=accounts,admin=True,logs=logs,count=count,total=total,decisions=[])
        count,total=c.execute("SELECT count(*),coalesce(round(sum(income),8),0) FROM hosting_requests WHERE owner=? AND log_id IS NOT NULL AND (?=0 OR aid=?)",(uid,account,account)).fetchone()
        logs=[]
        for r in c.execute("""SELECT x.log_id,x.aid,x.created_at,x.charge,x.commission,x.income,x.detail,l.model,l.native_model,
            l.prompt_tokens,l.completion_tokens,l.status_code,l.latency_ms,l.cache_read_tokens,l.ttft_ms,l.cache_write_tokens,l.protocol,l.native_app,
            l.archive_json,json_extract(l.price_snapshot,'$.factor') factor,
                    json_extract(l.price_snapshot,'$.meter.receipt.raw') debit_raw,
                    json_extract(l.price_snapshot,'$.meter.receipt.unit') debit_unit,
                    json_extract(l.price_snapshot,'$.meter.credits') debit_credits
            FROM hosting_requests x LEFT JOIN gateway_usage_logs l ON l.id=x.log_id WHERE x.owner=? AND x.log_id IS NOT NULL AND (?=0 OR x.aid=?)
            ORDER BY x.log_id DESC LIMIT 25 OFFSET ?""",(uid,account,account,max(0,page-1)*25)):
            item=dict(r)
            item.update(json.loads(item.pop("detail")))
            snapshot=json.loads(item.pop("archive_json") or "{}")
            for name in ("group_apps","group_visibility","model_icons","group_factor"):
                item[name]=snapshot.get(name)
            item["group_factor"]=item.pop("factor") or item.get("group_factor")
            logs.append(item)
        decisions=[dict(r) for r in c.execute("SELECT * FROM hosting_decisions WHERE uid=? ORDER BY rowid DESC LIMIT 10",(uid,))]
        return dict(accounts=accounts,own=bool(own and own[0]),logs=logs,count=count,total=total,decisions=decisions)


@router.get("/{aid}/runs")
def runs(aid:int,user=Depends(read)):
    with db.db() as c:
        if not c.execute("SELECT 1 FROM hosting WHERE owner=? AND aid=? AND shared=1",(user["id"],aid)).fetchone():
            raise HTTPException(404,"账户不存在")
    return [{k:r.get(k) for k in ("id","kind","result","status","created_at","started_at","model","ok","duration_ms")} for r in db.list_runs(aid,60)]


@router.post("/action")
def change(body:dict,user=Depends(read)):
    action=body.get("action")
    ids=body.get("ids",[])
    if not isinstance(ids,list) or any(type(i)!=int for i in ids):
        raise HTTPException(422,"账户选择无效")
    if action not in ("own","pause","resume","limits","withdraw"):
        admin(user)
    with db.db() as c:
        c.execute("BEGIN IMMEDIATE")
        if action=="own":
            c.execute("INSERT OR REPLACE INTO hosting_self VALUES(?,?)",(user["id"],int(body.get("allowed") is True)))
            return {"ok":True}
        removed=[]
        for aid in set(ids):
            r=c.execute("SELECT a.*,h.shared,h.owner FROM accounts a JOIN hosting h ON a.id=h.aid WHERE a.id=?",(aid,)).fetchone()
            if not r or (user["role"]!="superadmin" and (r["owner"]!=user["id"] or not r["shared"])):
                raise HTTPException(403,"无权管理此账户")
            if action in ("approve","reject"):
                if not r["pending_by"]:
                    raise HTTPException(409,"请只选择待审核账户")
                decision(c,r,action=="approve")
                c.execute("UPDATE accounts SET pending_by=NULL WHERE id=?" if action=="approve" else "DELETE FROM accounts WHERE id=?",(aid,))
            elif action in ("pause","resume"):
                field="stopped" if user["role"]=="superadmin" else "paused"
                c.execute(f"UPDATE hosting SET {field}=? WHERE aid=?",(int(action=="pause"),aid))
            elif action=="withdraw" or action=="delete":
                c.execute("DELETE FROM accounts WHERE id=?",(aid,))
            elif action=="group":
                if r["pending_by"] or not c.execute("SELECT 1 FROM account_groups WHERE id=? AND enabled=1",(body.get("gid"),)).fetchone():
                    raise HTTPException(409,"请先通过审核并选择有效分组")
                c.execute("INSERT OR IGNORE INTO account_group_members(group_id,account_id) VALUES(?,?)",(body["gid"],aid))
            elif action=="limits" and r["shared"]:
                vals=[body.get(k) or 0 for k in ("percent","total","calls","tokens","images")]
                if any(type(v) not in (int,float) or not 0<=v<=1e15 for v in vals) or vals[0]>100 or any(int(v)!=v for v in vals[2:]):
                    raise HTTPException(422,"用量限制无效")
                c.execute("UPDATE hosting SET percent=?,total=?,calls=?,tokens=?,images=? WHERE aid=?",(*vals,aid))
            else:
                raise HTTPException(422,"操作无效")
            if action in ("reject","withdraw","delete"):
                removed.append(aid)
            db.review_log(c,user,action,aid,r["name"],r["app"],r["owner"])
    for aid in removed:
        from . import chat
        chat.invalidate_models(aid)
        db.prune_test_images(aid)
    return {"ok":True}


@router.post("/batch")
def batch(body:dict,user=Depends(read)):
    from . import providers,chat,main
    admin(user)
    ids=body.get("ids")
    if not ids or not isinstance(ids,list) or any(type(i)!=int for i in ids):
        raise HTTPException(422,"请选择账户")
    ids=set(ids)
    kind=body.get("kind")
    mode=body.get("mode")
    settings=db.load_settings()
    skipped=[]
    with db.db() as c:
        c.execute("BEGIN IMMEDIATE")
        if kind=="proxy":
            pid=body.get("proxy")
            node=db.find_proxy(settings,pid) if isinstance(pid,str) else None
            if not node or not node.get("enabled",True) or not node.get("url"):
                raise HTTPException(422,"请选择有效代理节点")
        elif kind=="groups":
            groups=body.get("groups")
            if mode not in ("add","remove","replace") or not groups or not isinstance(groups,list) or any(type(g)!=int for g in groups):
                raise HTTPException(422,"请选择分组和操作")
            valid={r[0] for r in c.execute("SELECT id FROM account_groups WHERE enabled=1 OR ?",(mode=="remove",))}
            if set(groups)-valid:
                raise HTTPException(409,"分组不存在或已停用")
        elif kind not in ("test","image","checkin") or mode not in ("inherit","custom","enable","disable"):
            raise HTTPException(422,"不支持的修改操作")
        for aid in sorted(ids):
            r=c.execute("SELECT a.*,h.owner FROM accounts a JOIN hosting h ON h.aid=a.id WHERE a.id=?",(aid,)).fetchone()
            if not r:
                raise HTTPException(409,f"账户 #{aid} 已删除，请刷新")
            profile=json.loads(r["profile"])
            if kind=="proxy":
                profile.pop("proxy_mode",None)
                profile.pop("proxy_url",None)
                profile["proxy_id"]=pid
                c.execute("UPDATE accounts SET profile=?,updated_at=? WHERE id=?",(json.dumps(profile),db.now_str(),aid))
            elif kind=="groups":
                if r["pending_by"] and mode!="remove":
                    raise HTTPException(409,f"账户 #{aid} 尚未审核，不能分配分组")
                current={x[0] for x in c.execute("SELECT group_id FROM account_group_members WHERE account_id=?",(aid,))}
                target=set(groups)
                remove=current-target if mode=="replace" else current&target if mode=="remove" else set()
                c.executemany("DELETE FROM account_group_members WHERE account_id=? AND group_id=?",[(aid,g) for g in remove])
                if mode!="remove":
                    c.executemany("INSERT INTO account_group_members(account_id,group_id) VALUES(?,?)",[(aid,g) for g in target-current])
            else:
                if ((kind=="image" and (r["app"]!=db.OPENAI_APP or profile.get("official_auth_mode")!="chatgpt_oauth"))
                    or (kind=="checkin" and not providers.relay_has_session(r["app"],json.loads(r["credential"])))):
                    skipped.append(aid)
                    continue
                rules=json.loads(r["rules"] or "{}")
                if mode=="inherit":
                    rules.pop(kind,None)
                else:
                    rule=rules.get(kind) or (db.image_rule(settings.get("image_rule")) if kind=="image" else db.effective_rule(settings,{},kind))
                    if mode=="custom":
                        if not isinstance(body.get("rule"),dict):
                            raise HTTPException(422,"请填写任务规则")
                        rule={**rule,**body["rule"]}
                    else:
                        rule={**rule,"enabled":mode=="enable"}
                    try:
                        rule=db.normalize_account_rules({kind:rule})[kind]
                    except (TypeError,ValueError) as e:
                        raise HTTPException(422,str(e)) from None
                    if kind=="test" and rule["model"].lower().split("/")[-1].startswith("gpt-image-"):
                        raise HTTPException(422,"对话测试不能使用生图模型")
                    rules[kind]=rule
                c.execute("UPDATE accounts SET rules=?,updated_at=? WHERE id=?",(json.dumps(rules),db.now_str(),aid))
                if kind!="image":
                    c.execute(f"UPDATE accounts SET enabled_{kind}=? WHERE id=?",(int(rules.get(kind,{}).get("enabled",True)),aid))
            title={"proxy":"代理","groups":"所属分组","test":"对话测试","checkin":"定时签到","image":"生图测试"}[kind]
            db.review_log(c,user,"批量修改"+title,aid,r["name"],r["app"],r["owner"])
    if kind=="proxy":
        for aid in ids:
            chat.invalidate_models(aid)
        with main._balance_lock:
            for aid in ids:
                main._balance_cache.pop(aid,None)
    return dict(updated=len(ids)-len(skipped),skipped=skipped)
