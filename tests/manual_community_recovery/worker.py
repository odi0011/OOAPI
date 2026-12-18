"""Testing-only local subprocess; never import production settings or wallets."""
import os, sys, time, json, sqlite3, types
from pathlib import Path
import fastapi, uvicorn
from fastapi import Header, HTTPException
rev, data, port, mode=sys.argv[1:]; data=Path(data)
sys.path.insert(0,rev)
db=types.ModuleType("app.db"); db.DATA_DIR=data; db.DB_PATH=data/"panel.db"; db.today_str=lambda:"2026-12-19"
auth=types.ModuleType("app.auth")
def who(x_fixture_account:str=Header()):
    if x_fixture_account not in ["1","2","3","4","5","99"]:raise HTTPException(401)
    return {"id":int(x_fixture_account),"role":"superadmin" if x_fixture_account=="99" else "user"}
auth.get_current_user=who;sys.modules.update({"app.db":db,"app.auth":auth})
from app import community_api as c
if mode=="after_save":
    orig=c.save
    def save(conn,k,v):
        orig(conn,k,v)
        if k=="room2" and (data/"armed").exists():
            (data/"crashed").write_text("after-save-before-commit")
            os._exit(72)
    c.save=save
elif mode=="after_commit":
    orig=c.personalize
    def personalize(*args):
        if (data/"armed").exists():
            (data/"crashed").write_text("after-commit-before-response")
            os._exit(73)
        return orig(*args)
    c.personalize=personalize
elif mode=="mid_migration":
    real_connect=sqlite3.connect
    class MigrationConn(sqlite3.Connection):
        def commit(self):
            if (data/"armed").exists() and self.execute("SELECT count(*) FROM kv WHERE k='room2'").fetchone()[0]:
                (data/"crashed").write_text("new-room-written-but-not-committed")
                os._exit(74)
            super().commit()
    def connect(*args,**kwargs):return real_connect(*args,**dict(kwargs,factory=MigrationConn))
    sqlite3.connect=connect
app=fastapi.FastAPI();app.include_router(c.router)
@app.get("/ready")
def ready():return {"fixture":True}
uvicorn.run(app,host="127.0.0.1",port=int(port),log_level="critical",access_log=False)
