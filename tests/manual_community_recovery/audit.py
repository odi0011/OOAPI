"""Run only against two ephemeral loopback fixtures. Requires git history for 46ba6be."""
import hashlib, httpx, sqlite3, json, tempfile, subprocess, time, os, sys, socket
from pathlib import Path
from contextlib import closing
HERE=Path(__file__).resolve().parent
REPO=HERE.parents[1]
TMP=tempfile.TemporaryDirectory(prefix="odai-recovery-")
BASE=Path(TMP.name)
d=BASE/"data";d.mkdir()
mods=("app/community_api.py","app/community_games.py")
for rev in ("legacy","current"):
    (BASE/rev/"app").mkdir(parents=True)
    for mod in mods:
        data=subprocess.check_output(["git","-C",str(REPO),"show",f"46ba6be:{mod}"]) if rev=="legacy" else (REPO/mod).read_bytes()
        (BASE/rev/mod).write_bytes(data)

T="/api/community/rooms/ddz"; A=T+"/action"; CFG="/api/community/settings"
start=time.monotonic(); results=[]
def report(s):
    print("PASS",s,flush=True); results.append(s)
def h(p):return hashlib.sha256(p.read_bytes()).hexdigest()
panel=d/"panel.db"; raw=d/"community.sqlite"
with sqlite3.connect(panel) as c:
    c.executescript("CREATE TABLE users(id INTEGER PRIMARY KEY,username TEXT,avatar TEXT,enabled INTEGER,balance_od REAL);CREATE TABLE gateway_usage_logs(user_id INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER, status_code INTEGER,error TEXT,created_at TEXT);")
    c.executemany("INSERT INTO users VALUES(?,?,?,1,?)",[(i,f"recovery-{i}","",i/10) for i in (1,2,3,4,5,99)])
basewallet=h(panel)
procs=[]
def launch(rev="current",mode="normal",dir=None):
    with socket.socket() as s:s.bind(("127.0.0.1",0));port=s.getsockname()[1]
    p=subprocess.Popen([sys.executable,str(HERE/"worker.py"),str(BASE/rev),str(dir or d),str(port),mode],env=dict(os.environ,PYTHONDONTWRITEBYTECODE="1"))
    procs.append(p)
    cli=httpx.Client(base_url=f"http://127.0.0.1:{port}",timeout=4,trust_env=False)
    for i in range(100):
        if p.poll() is not None:raise RuntimeError(f"worker {p.pid} failed: {p.returncode}")
        try:
            if cli.get("/ready").status_code==200:break
        except httpx.NetworkError:pass
        time.sleep(.05)
    else: raise AssertionError("fixture failed to listen")
    return (p,cli)
def stop(w,hard=False):
    p,cli=w;cli.close()
    if p.poll() is None:(p.kill if hard else p.terminate)()
    p.wait(5)
def req(w,i=1,route=T,body=None,method=None):
    r=w[1].request(method or ("POST" if body else "GET"),route,json=body,headers={"x-fixture-account":str(i)})
    r.raise_for_status();return r.json()
def act(w,uid,name,r=None,**extra):
    r=req(w,uid) if r is None else r
    return req(w,uid,A,dict(action=name,stage=r["stage"],round_id=r["round_id"],version=r["version"],**extra))
def kv(k,dir=None):
    with closing(sqlite3.connect((dir or d)/"community.sqlite")) as c:
        row=c.execute("select v from kv where k=?",(k,)).fetchone()
        return row[0] if row else None
def people():
    with closing(sqlite3.connect(raw)) as c:return c.execute("SELECT * FROM people ORDER BY uid").fetchall()
def ckcrash(fn,w,code):
    (d/"armed").touch()
    try:fn();raise AssertionError("no disconnect")
    except (httpx.RemoteProtocolError,httpx.ReadError):pass
    assert w[0].wait(timeout=5)==code
    assert (d/"crashed").exists()
    (d/"crashed").unlink();(d/"armed").unlink();stop(w)
def backup(src,dst):
    with closing(sqlite3.connect(src)) as c, closing(sqlite3.connect(dst)) as b: c.backup(b)
try:
    v1=launch("legacy")
    cfg=dict(req(v1,99,CFG));cfg.update(fill_seconds=60,bot_min_ms=750,bot_max_ms=1100)
    assert req(v1,99,CFG,cfg,"PUT")==cfg
    req(v1,2);act(v1,1,"join");old=kv("room");ppl=people()
    stop(v1)
    broken=launch(mode="mid_migration");ckcrash(lambda:req(broken),broken,74)
    assert kv("room")==old and kv("room2") is None and people()==ppl
    report("crashed v1→v2 first-access migration rolls back without altering old room or credits")
    w=launch(); q=req(w); assert q["seated"] and q["occupied"]==1 and req(w,99,CFG)==cfg
    migrated=kv("room2"); assert migrated is not None and kv("room")==old and people()==ppl
    report("retry imports legacy seat and config while preserving v1 bytes and credit rows")
    re=launch();assert req(re)["seated"];act(w,1,"leave",membership_intent="cancel_seat");assert not req(re)["seated"]
    # Original v1 data never changed; explicit rollback is NOT reverse replication
    oldreader=launch("legacy");assert req(oldreader)["seated"] and not req(re)["seated"];stop(oldreader)
    report("v1 rollback reads frozen snapshot; v2 concurrent workers share committed versioned room")
    before=kv("room2"); pre=launch(mode="after_save");r=req(pre,2);
    ckcrash(lambda:act(pre,2,"join",r,membership_intent="seat_now"),pre,72)
    assert kv("room2")==before and not req(re,2)["seated"]
    report("abrupt worker exit after SQL UPDATE before COMMIT does not leave a half-seat")
    post=launch(mode="after_commit");r=req(post,2)
    ckcrash(lambda:act(post,2,"join",r,membership_intent="seat_now"),post,73)
    assert req(re,2)["seated"]
    repeat=act(re,2,"join",r,membership_intent="seat_now");assert repeat["occupied"]==1 and repeat["seated"]
    report("lost HTTP response after COMMIT is recovered by status reconciliation; repeated intent has one seat")
    act(w,1,"join",membership_intent="seat_now");r=act(re,3,"join",membership_intent="seat_now");assert r["stage"]=="deal"
    qu=act(w,4,"join",membership_intent="queue_next");assert qu["position"]==1
    s1=json.loads(kv("room2"));stop(w,hard=True);stop(re,hard=True);w=launch()
    after=req(w);s2=json.loads(kv("room2"))
    for k in ["hands","fullhands","kitty","queue","seats","round_id","landlord"]:assert s1[k]==s2[k],k
    assert req(w,4)["position"]==1 and req(w,99,CFG)==cfg
    report("simultaneous worker loss preserves authoritative shuffled deck, room id, seats, queue and config")
    copied=d/"backup";copied.mkdir()
    with closing(sqlite3.connect(raw)) as pinned:
        pinned.execute("BEGIN")
        prior=pinned.execute("SELECT v FROM kv WHERE k='cfg'").fetchone()[0]
        cfg2=dict(cfg,bot_min_ms=740)
        req(w,99,CFG,cfg2,"PUT")
        assert pinned.execute("SELECT v FROM kv WHERE k='cfg'").fetchone()[0]==prior
        assert json.loads(kv("cfg"))==cfg2 and Path(str(raw)+"-wal").stat().st_size>0
        backup(raw,copied/"community.sqlite");backup(panel,copied/"panel.db")
    b=launch(dir=copied)
    # Independent processes may straddle a live deal deadline; compare the persisted
    # deck/seat, not the time-dependent count of cards already animated into view.
    saved=json.loads(kv("room2",copied)); i=saved["seats"].index(2)
    assert saved["fullhands"]==s2["fullhands"] and saved["seats"]==s2["seats"]
    assert set(req(b,2)["hand"])<=set(saved["hands"][i])
    assert req(b,4)["position"]==1 and req(b,99,CFG)==cfg2;stop(b)
    for dir in [d,copied]:
        with closing(sqlite3.connect(dir/"community.sqlite")) as c:assert c.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    assert people()==ppl
    assert h(panel)==basewallet
    report("online backup with pinned WAL reader sees newest config and restores in a fresh service; wallet hash unchanged")
    # Damage only a dedicated copy: recovery must not silently drop a persisted room.
    damaged=d/"damaged";damaged.mkdir()
    backup(copied/"community.sqlite",damaged/"community.sqlite");backup(panel,damaged/"panel.db")
    with sqlite3.connect(damaged/"community.sqlite") as c:
        c.execute("UPDATE kv SET v=? WHERE k='room2'",("not-a-room",))
    bad=launch(dir=damaged)
    assert bad[1].get(T,headers={"x-fixture-account":"1"}).status_code==500
    stop(bad)
    assert kv("room2",damaged)=="not-a-room" and h(panel)==basewallet
    report("malformed snapshot fails closed without silently recreating the table; separate verified backup remains intact")
    pause=d/"outputs.json";pause.write_text(json.dumps(dict(tested=results,wall_seconds=round(time.monotonic()-start,2),stub_auth=True,working_tree_commit=subprocess.check_output(["git","-C",str(REPO),"rev-parse","--short","HEAD"],text=True).strip(),legacy_build="46ba6be",actual_modules={m:hashlib.sha256((BASE/"current"/m).read_bytes()).hexdigest() for m in mods}),indent=2)); print(pause.read_text())
finally:
    for p in procs:
        if p.poll() is None:p.terminate();p.wait(5)
    TMP.cleanup()
