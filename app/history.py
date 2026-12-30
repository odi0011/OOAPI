"""Immutable display values. Operational IDs remain analytic keys, never live lookups."""
import json
import re


def encode(data):
    return json.dumps(data,ensure_ascii=False,separators=(",",":"))


def unpack(row):
    return json.loads(row["archive_json"] or "{}")


def app_info(app):
    from .providers import APPS
    info = APPS.get(app, {})
    return dict(id=app,short=info.get("short") or app,icon=info.get("icon") or "",
                name=info.get("name") or app,region=info.get("region") or "")


def actor(c, uid):
    row = c.execute("SELECT username,avatar FROM users WHERE id=?", (uid,)).fetchone()
    return dict(username=row[0],avatar=row[1] or "") if row else dict(username="",avatar="")


def account(c, aid):
    row = c.execute("SELECT app,name FROM accounts WHERE id=?", (aid,)).fetchone()
    return dict(app=row[0],account_name=row[1],app_info=app_info(row[0])) if row else {}


def context(c, kid, uid, gid):
    data = actor(c,uid)
    key = c.execute("SELECT name,key_prefix,smart_adapt FROM gateway_keys WHERE id=? AND user_id=?",(kid,uid)).fetchone()
    if key:
        data.update(key_name=key[0],key_prefix=key[1],key_smart_adapt=bool(key[2]))
    group = c.execute("SELECT name,visibility FROM account_groups WHERE id=?", (gid,)).fetchone()
    members = {}
    if group:
        apps = {}
        for aid,app,name,enabled in c.execute("""
                SELECT a.id,a.app,a.name,m.enabled FROM account_group_members m
                JOIN accounts a ON a.id=m.account_id WHERE m.group_id=?
                ORDER BY m.priority DESC,m.weight DESC,m.account_id""",(gid,)):
            members[aid] = (app,name)
            if enabled:
                apps.setdefault(app,app_info(app))
        data.update(group_name=group[0],group_visibility=group[1],group_apps=list(apps.values()))
    return data,members


def usage(c, kid, uid, gid, aid, native_app, model, captured=None, client=None):
    base,members = captured if captured is not None else context(c,kid,uid,gid)
    data = dict(base)
    if isinstance(client, dict) and client:
        data["client"] = dict(client)
    if aid in members:
        app,name = members[aid]
    else:
        acc = account(c,aid) if aid else {}
        app,name = acc.get("app"),acc.get("account_name")
    brand = app_info(native_app or app)
    data.update(account_name=name,icon_app=app,native_icon=brand["icon"],native_label=brand["short"])
    settings = c.execute("SELECT value FROM settings WHERE key='schedule'").fetchone()
    if settings:
        from . import db
        try:
            stored = db.parse_settings_value(settings[0])
            overrides = (stored.get("model_icons") or {}) if isinstance(stored, dict) else {}
            data["model_icons"] = {k:v for k,v in overrides.items() if k.startswith("brand:") or
                                   k == f"model:{native_app or app}:{model}"}
        except (ValueError,AttributeError):
            pass
    return data


def audit(c,uid,kind,target):
    info = {"avatar":actor(c,uid)["avatar"]}
    query = {
        "account":"SELECT name FROM accounts WHERE id=?",
        "group":"SELECT name FROM account_groups WHERE id=?",
        "gateway_key":"SELECT name FROM gateway_keys WHERE id=?",
        "user":"SELECT username FROM users WHERE id=?",
        "redeem_code":"SELECT name FROM redeem_codes WHERE id=?",
    }.get(kind)
    prefix = str(target).split(":",1)[0]
    if query and prefix.isascii() and prefix.isdigit() and len(prefix) <= 19 and int(prefix) < 2**63:
        row = c.execute(query,(int(prefix),)).fetchone()
        if row:
            info["target_name"] = row[0]
    return info


def redeem(c,uid,code_id):
    data = audit(c,uid,"redeem_code",code_id)
    return dict(avatar=data["avatar"],code_name=data.get("target_name",""))


def _legacy(c, table, row):
    r = dict(row)
    if table=="gateway_usage_logs":
        data=usage(c,r["key_id"],r["user_id"],r["group_id"],r["account_id"],r.get("native_app"),r["model"])
        if (r.get("native_app")=="newapi" and "deepseek" in (r.get("native_model") or "").lower()
                and r.get("prompt_tokens") and not r.get("cache_read_tokens")):
            data["legacy_cache_unverified"] = True
    elif table=="redeem_logs":
        data=redeem(c,r["user_id"],r["code_id"])
    elif table=="audit_logs":
        data=audit(c,r["user_id"],r["target_type"],r["target_id"])
    else:
        data=account(c,r["account_id"])
    data["backfilled"]=True
    return encode(data)


def migrate(c):
    """Rebuild old log tables atomically. Preserve inbound trace references and high-water IDs."""
    tables = ("runs","chats","gateway_usage_logs","audit_logs","redeem_logs")
    old = [t for t in tables if (cols:=[r[1] for r in c.execute(f"PRAGMA table_info({t})")])
           and "archive_json" not in cols]
    if not old:
        return
    if c.in_transaction:
        raise RuntimeError("history migration requires a separate transaction")
    c.execute("PRAGMA foreign_keys=OFF")
    try:
        c.execute("BEGIN IMMEDIATE")
        for t in old:
            if any(r[1]=="archive_json" for r in c.execute(f"PRAGMA table_info({t})")):
                continue
            seq=c.execute("SELECT seq FROM sqlite_sequence WHERE name=?",(t,)).fetchone()
            schema=c.execute("SELECT sql FROM sqlite_master WHERE name=?",(t,)).fetchone()[0]
            indexes=c.execute("SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL",(t,)).fetchall()
            # Remove only outgoing ownership links. These IDs are historical, not mutable parents.
            schema=re.sub(r",\s*FOREIGN KEY\s*\(account_id\)\s*REFERENCES accounts\(id\) ON DELETE CASCADE","",schema,flags=re.I)
            schema=re.sub(r"\s+REFERENCES \w+\(id\) ON DELETE (SET NULL|CASCADE)","",schema,flags=re.I)
            body=schema[schema.index("("):schema.rindex(")")]
            c.execute(f"CREATE TABLE archived_{t} {body}, archive_json TEXT NOT NULL DEFAULT '{{}}')")
            if c.execute(f"PRAGMA foreign_key_list(archived_{t})").fetchone():
                raise RuntimeError("Unexpected legacy relationship: "+t)
            for row in c.execute(f"SELECT * FROM {t}"):
                values=(*row,_legacy(c,t,row))
                c.execute(f"INSERT INTO archived_{t} VALUES ({','.join('?' for _ in values)})",values)
            c.execute(f"DROP TABLE {t}")
            c.execute(f"ALTER TABLE archived_{t} RENAME TO {t}")
            if seq:
                c.execute("DELETE FROM sqlite_sequence WHERE name=?",(t,))
                c.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)",(t,seq[0]))
            for idx in indexes:
                c.execute(idx[0])
        if c.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Foreign key check failed during history migration")
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.execute("PRAGMA foreign_keys=ON")
