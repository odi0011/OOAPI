"""Account ownership, admission and transfer ledger. All monetary writes use the caller's transaction."""
import hashlib
import json
import logging
import math
import sqlite3
import time
from decimal import Decimal, ROUND_HALF_UP
from fastapi import APIRouter, Depends, HTTPException
from . import auth, db, history, notice_events

router = APIRouter(prefix="/api/hosting")
DEFAULT = dict(fee=5, limit=0, apps=[], settlement_hours=24)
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
    CREATE TABLE IF NOT EXISTS hosting_drafts(
      aid INTEGER PRIMARY KEY REFERENCES hosting(aid) ON DELETE CASCADE, quota TEXT);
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
        cred=db.parse_credential(r["credential"])
        if r["app"]==db.OPENAI_APP:
            cred=db._official_runtime_credentials(cred)
        index_identity(c,r["id"],r["app"],cred,db.parse_profile(r["profile"]))
    from .hosting.schema import ensure_schema
    ensure_schema(c)


def platform(c):
    row=c.execute("SELECT id FROM users WHERE role='superadmin' AND enabled=1 ORDER BY id LIMIT 1").fetchone()
    return row[0] if row else None


def claim(c, aid, owner, shared, requested):
    c.execute("INSERT INTO hosting(aid,owner,shared,requested) VALUES(?,?,?,?)",(aid,owner,int(shared),requested))


def policy(c):
    from .hosting.policy import normalize_policy
    try:
        row=c.execute("SELECT value FROM hosting_policy WHERE id=1").fetchone()
    except sqlite3.Error:
        row=None
    saved={}
    if row is not None:
        value=row[0]
        try:
            parsed=json.loads(value) if isinstance(value,(str,bytes,bytearray)) else value
        except (TypeError, ValueError):
            parsed=None
        if isinstance(parsed,dict):
            saved=parsed
    return normalize_policy(saved)


def _account_app(c,aid):
    try:
        row=c.execute("SELECT app FROM accounts WHERE id=?",(aid,)).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    app=row[0]
    return app if isinstance(app,str) and app else None


def _effective_fee(c,aid):
    from .hosting.policy import app_policy
    cfg=policy(c)
    app=_account_app(c,aid)
    if not app:
        return cfg["fee"]
    try:
        return app_policy(cfg,app)["fee"]
    except Exception:
        return cfg["fee"]


def _effective_max_concurrency(c,aid):
    from .hosting.policy import app_policy
    try:
        app=_account_app(c,aid)
        if not app:
            return None
        value=app_policy(policy(c),app).get("max_concurrency")
    except Exception:
        return None
    if type(value) is not int or not 1<=value<=10:
        return None
    return value


def _last_rejected_epoch(c,aid):
    from datetime import datetime
    moments=[]
    for sql in (
        "SELECT created_at FROM hosting_transitions WHERE aid=? AND to_state='rejected'",
        "SELECT created_at FROM hosting_decisions WHERE aid=?",
    ):
        try:
            rows=c.execute(sql,(aid,)).fetchall()
        except sqlite3.Error:
            continue
        for row in rows:
            if row is None or row[0] is None:
                continue
            text=str(row[0]).strip()
            if not text:
                continue
            moment=None
            try:
                moment=datetime.strptime(text[:19],"%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ)
            except ValueError:
                try:
                    moment=datetime.fromisoformat(text)
                    if moment.tzinfo is None:
                        moment=moment.replace(tzinfo=db.TZ)
                except ValueError:
                    moment=None
            if moment is not None:
                moments.append(moment.timestamp())
    return max(moments) if moments else None


def _check_reject_cooldown(c,aid):
    hours=policy(c).get("reject_cooldown_hours",0)
    if type(hours) not in (int,float) or not math.isfinite(hours) or hours<=0:
        return
    last=_last_rejected_epoch(c,aid)
    if last is None:
        return
    remaining=last+float(hours)*3600-time.time()
    if remaining<=0:
        return
    if remaining>=3600:
        text=f"{remaining/3600:.1f} 小时"
    elif remaining>=60:
        text=f"{math.ceil(remaining/60)} 分钟"
    else:
        text=f"{max(1,math.ceil(remaining))} 秒"
    raise HTTPException(409,f"该账户处于驳回冷却期，剩余 {text}")


def _settlement_hours(c):
    """Read the settlement delay, defaulting legacy/invalid configs to 24h."""
    try:
        value = policy(c).get("settlement_hours", DEFAULT["settlement_hours"])
    except sqlite3.OperationalError:
        return DEFAULT["settlement_hours"]
    if (type(value) not in (int, float) or not math.isfinite(value)
            or not 0 <= value <= 720):
        return DEFAULT["settlement_hours"]
    return value


def _settlement_available_at(now, hours):
    from .hosting import ledger as hosting_ledger
    return hosting_ledger.settlement_available_at(now, hours)


def _owner_exists(c, owner):
    if owner is None:
        return False
    try:
        return c.execute("SELECT 1 FROM users WHERE id=?", (owner,)).fetchone() is not None
    except sqlite3.OperationalError as exc:
        # Minimal legacy test databases may not create the users table.
        if "no such table" in str(exc).lower() and "users" in str(exc).lower():
            return True
        raise


def validate(c, uid, app, *, existing=0):
    from .hosting.policy import app_policy
    cfg=policy(c)
    if not c.execute("SELECT 1 FROM users WHERE id=? AND enabled=1",(uid,)).fetchone():
        raise HTTPException(403,"用户已停用")
    if not app_policy(cfg,app)["enabled"]:
        raise HTTPException(403,"此应用未开放托管")
    limit=cfg.get("per_user_limit",cfg.get("limit",0))
    if limit:
        try:
            count=c.execute(
                """SELECT count(*) FROM hosting h
                   LEFT JOIN hosting_accounts ha ON ha.aid=h.aid
                   WHERE h.owner=? AND h.shared=1 AND h.aid<>?
                     AND (ha.aid IS NULL OR ha.state NOT IN ('withdrawn','rejected'))""",
                (uid,existing),
            ).fetchone()[0]
        except sqlite3.OperationalError:
            # Legacy databases may not have the redesigned hosting_accounts table yet.
            count=c.execute(
                "SELECT count(*) FROM hosting WHERE owner=? AND shared=1 AND aid<>?",
                (uid,existing),
            ).fetchone()[0]
        if count>=limit:
            raise HTTPException(409,"托管账户数已达上限，含待审核账户")


def _insert_hosting_account(c, aid, owner):
    timestamp = db.now_str()
    c.execute(
        """INSERT OR IGNORE INTO hosting_accounts(
               aid, owner, state, daily_budget_kind, daily_budget_value,
               concurrency_limit, allow_self_use, image_daily_limit,
               created_at, updated_at
           ) VALUES (?, ?, 'draft', 'od', 0, 3, 0, 0, ?, ?)""",
        (aid, owner, timestamp, timestamp),
    )


def _create_hosting_account(c, aid, owner):
    """Best-effort creation of the redesigned draft row for a new account."""
    c.execute("SAVEPOINT hosting_account_create")
    try:
        _insert_hosting_account(c, aid, owner)
    except sqlite3.OperationalError as exc:
        c.execute("ROLLBACK TO SAVEPOINT hosting_account_create")
        c.execute("RELEASE SAVEPOINT hosting_account_create")
        logging.getLogger(__name__).warning(
            "hosting account create skipped: aid=%s owner=%s: %s", aid, owner, exc
        )
        return False
    c.execute("RELEASE SAVEPOINT hosting_account_create")
    return True


def admit(c,aid,app,cred,profile,actor):
    uid=actor["id"] if actor else platform(c)
    if actor:
        validate(c,uid,app)
    index_identity(c,aid,app,cred,profile,bool(actor))
    claim(c,aid,uid,bool(actor),None)
    if actor:
        c.execute("UPDATE hosting SET percent=0 WHERE aid=?",(aid,))
        c.execute("INSERT INTO hosting_drafts(aid) VALUES(?)",(aid,))
        _create_hosting_account(c, aid, uid)


def _new_account(c, aid):
    """Return the redesigned hosting_accounts row for aid, or None.

    Legacy databases that have not created the new tables are treated as
    having no new-style accounts instead of raising.
    """
    try:
        return c.execute("SELECT * FROM hosting_accounts WHERE aid=?", (aid,)).fetchone()
    except sqlite3.OperationalError:
        return None


def _safe_transition(c, aid, to_state, actor_id, actor_role, reason=None, *, expected_from=None):
    """Best-effort sync of the redesigned state machine.

    The legacy hosting tables stay authoritative during phase one, so a
    failed sync is rolled back to a savepoint and logged instead of aborting
    the caller's transaction.
    """
    account = _new_account(c, aid)
    if account is None:
        return False
    if expected_from is not None and account["state"] != expected_from:
        return False
    from .hosting import state as hosting_state
    if expected_from is None and not hosting_state.can_transition(account["state"], to_state):
        return False
    c.execute("SAVEPOINT hosting_state_sync")
    try:
        hosting_state.transition(c, aid, to_state, actor_id, actor_role, reason)
        if to_state == "rejected":
            c.execute(
                "UPDATE hosting_accounts SET review_reason=?, reviewed_by=? WHERE aid=?",
                (reason, actor_id, aid),
            )
        elif to_state == "active" and actor_role == "admin":
            c.execute(
                "UPDATE hosting_accounts SET reviewed_by=?, review_reason=NULL WHERE aid=?",
                (actor_id, aid),
            )
    except Exception as exc:
        c.execute("ROLLBACK TO SAVEPOINT hosting_state_sync")
        c.execute("RELEASE SAVEPOINT hosting_state_sync")
        logging.getLogger(__name__).warning(
            "hosting state sync skipped: aid=%s %s -> %s actor=%s/%s: %s",
            aid, account["state"], to_state, actor_id, actor_role, exc,
        )
        return False
    c.execute("RELEASE SAVEPOINT hosting_state_sync")
    return True


def _require_transition(c, aid, target, actor, role, reason=None, *, expected_from=None):
    # A legacy account may not have a state row. Once present, both representations
    # must change in the same transaction, including review decisions and notices.
    if not db._has_review_table(c):
        return
    row = c.execute("SELECT state FROM hosting_accounts WHERE aid=?", (aid,)).fetchone()
    if row is None or (row["state"] == target and expected_from is None):
        return
    if not _safe_transition(c, aid, target, actor, role, reason, expected_from=expected_from):
        raise HTTPException(409, "托管状态已变化或无法同步，请刷新后重试")


def _sync_submission(c, aid, owner, percent, quota):
    """Best-effort submission sync into the redesigned hosting tables.

    The legacy hosting tables stay authoritative during phase one, so any
    failure (including an old database without the new tables) is rolled back
    to a savepoint and logged instead of aborting the caller's transaction.
    """
    c.execute("SAVEPOINT hosting_submit_sync")
    try:
        _insert_hosting_account(c, aid, owner)
        account = _new_account(c, aid)
        if account is None:
            raise sqlite3.OperationalError("hosting_accounts row unavailable")
        state = account["state"]
        if state == "draft":
            if not _safe_transition(c, aid, "pending", owner, "owner"):
                raise RuntimeError("draft -> pending failed")
        elif state in ("rejected", "withdrawn"):
            if not _safe_transition(c, aid, "draft", owner, "owner"):
                raise RuntimeError(f"{state} -> draft failed")
            if not _safe_transition(c, aid, "pending", owner, "owner"):
                raise RuntimeError("draft -> pending failed")
        elif state != "pending":
            raise ValueError(f"cannot submit from state {state}")
        timestamp = db.now_str()
        c.execute(
            """UPDATE hosting_accounts
                  SET submitted_at=?, review_reason=NULL,
                      daily_budget_kind='percent', daily_budget_value=?,
                      updated_at=?
                WHERE aid=?""",
            (timestamp, percent, timestamp, aid),
        )
        if isinstance(quota, dict):
            c.execute(
                """INSERT INTO hosting_quota_snapshots(
                       aid, captured_at, kind, amount, unit, raw_json
                   ) VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    aid,
                    timestamp,
                    str(quota.get("kind") or "unknown"),
                    quota.get("amount") if type(quota.get("amount")) in (int, float) else None,
                    quota.get("unit"),
                    json.dumps(quota, ensure_ascii=False),
                ),
            )
    except Exception as exc:
        c.execute("ROLLBACK TO SAVEPOINT hosting_submit_sync")
        c.execute("RELEASE SAVEPOINT hosting_submit_sync")
        logging.getLogger(__name__).warning(
            "hosting submission sync skipped: aid=%s owner=%s: %s",
            aid, owner, exc,
        )
        return False
    c.execute("RELEASE SAVEPOINT hosting_submit_sync")
    return True


def _sync_limits(c, aid, percent):
    """Keep the redesigned daily-budget percentage aligned with saved limits."""
    c.execute("SAVEPOINT hosting_limits_sync")
    try:
        c.execute(
            """UPDATE hosting_accounts
                  SET daily_budget_kind='percent', daily_budget_value=?,
                      updated_at=?
                WHERE aid=?""",
            (percent, db.now_str(), aid),
        )
    except sqlite3.OperationalError as exc:
        c.execute("ROLLBACK TO SAVEPOINT hosting_limits_sync")
        c.execute("RELEASE SAVEPOINT hosting_limits_sync")
        logging.getLogger(__name__).warning(
            "hosting limits sync skipped: aid=%s percent=%s: %s",
            aid, percent, exc,
        )
        return False
    c.execute("RELEASE SAVEPOINT hosting_limits_sync")
    return True


def _sync_allow_self_use(c, uid, allowed):
    """Keep the redesigned rows' self-use flag aligned with hosting_self."""
    c.execute("SAVEPOINT hosting_self_sync")
    try:
        c.execute(
            "UPDATE hosting_accounts SET allow_self_use=?, updated_at=? WHERE owner=?",
            (int(allowed), db.now_str(), uid),
        )
    except sqlite3.OperationalError as exc:
        c.execute("ROLLBACK TO SAVEPOINT hosting_self_sync")
        c.execute("RELEASE SAVEPOINT hosting_self_sync")
        logging.getLogger(__name__).warning(
            "hosting self-use sync skipped: uid=%s allowed=%s: %s", uid, allowed, exc
        )
        return False
    c.execute("RELEASE SAVEPOINT hosting_self_sync")
    return True


def _auto_assign_group(c, aid, app):
    """Add an approved account to the enabled group with the most same-app members."""
    if aid not in db.group_assignable_ids(c, [aid], lock=True):
        return None
    if c.execute("""SELECT 1 FROM account_group_members m
            JOIN account_groups g ON g.id=m.group_id
            WHERE m.account_id=? AND m.enabled=1 AND g.enabled=1""", (aid,)).fetchone():
        return None
    row = c.execute("""SELECT g.id FROM account_groups g
            JOIN account_group_members m ON m.group_id=g.id
            JOIN accounts a ON a.id=m.account_id
            WHERE g.enabled=1 AND m.enabled=1 AND a.app=?
            GROUP BY g.id ORDER BY count(*) DESC, g.id ASC LIMIT 1""", (app,)).fetchone()
    if not row:
        return None
    c.execute("INSERT OR IGNORE INTO account_group_members(group_id,account_id) VALUES(?,?)",
              (row[0], aid))
    return row[0]


def _budget_hold_exists(c, rid):
    if not rid:
        return False
    try:
        return c.execute("SELECT 1 FROM hosting_budget_holds WHERE request_id=?", (rid,)).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _budget_now(now):
    """Accept legacy wall-clock strings from gateway_db as Shanghai time."""
    if isinstance(now, str):
        try:
            from datetime import datetime
            from zoneinfo import ZoneInfo
            return datetime.strptime(now, "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=ZoneInfo("Asia/Shanghai")
            ).timestamp()
        except ValueError:
            return now
    return now


def _truthy(value):
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no")
    return bool(value)


def _concurrency_limit(value):
    if value is None or isinstance(value, bool):
        return 3
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 3
    if not math.isfinite(number):
        return 3
    return max(1, min(10, int(number)))


def _image_limit(value):
    if value is None or isinstance(value, bool):
        return 0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(number):
        return 0
    return max(0, int(number))


def _new_eligible(c, account, uid, image=False):
    """Admission filter for accounts present in the redesigned table."""
    if account["state"] not in ("active", "degraded"):
        return False
    owner = account["owner"]
    if owner is not None and not c.execute(
        "SELECT 1 FROM users WHERE id=? AND enabled=1", (owner,)
    ).fetchone():
        return False
    if (owner is not None and str(uid).strip() == str(owner).strip()
            and not _truthy(account["allow_self_use"])):
        return False
    from .hosting import budget as hosting_budget
    try:
        remaining = hosting_budget.remaining_budget(c, account["aid"])
        usage = hosting_budget.daily_usage(
            c, account["aid"], now=hosting_budget._normalize_now(None)
        )
    except hosting_budget.HostingBudgetError:
        return False
    if remaining is not None and remaining <= 0:
        return False
    if account["daily_budget_kind"] == "tokens":
        try:
            limit = Decimal(str(account["daily_budget_value"]))
        except Exception:
            return False
        if not limit.is_finite():
            return False
        if Decimal(int(usage["tokens"]) + int(usage["reserved_tokens"])) >= limit:
            return False
    concurrency_limit=_concurrency_limit(account["concurrency_limit"])
    policy_limit=_effective_max_concurrency(c,account["aid"])
    if policy_limit is not None:
        concurrency_limit=min(concurrency_limit,policy_limit)
    if int(usage["in_flight"]) >= concurrency_limit:
        return False
    if image:
        image_limit = _image_limit(account["image_daily_limit"])
        if image_limit > 0 and int(usage["images"]) + int(usage["reserved_images"]) >= image_limit:
            return False
    return True


def eligible(c, h, uid, image=False):
    if h["pending_by"] or h["paused"] or h["stopped"]:
        return False
    if not h["shared"]:
        return True
    if not h["active"] or not h["percent"] or (uid==h["owner"] and not h["own"]):
        return False
    if h["calls"] or h["tokens"] or h["images"]:
        calls,tokens,images=c.execute("""SELECT count(*),coalesce(sum(prompt_tokens+completion_tokens),0),
           coalesce(sum(CASE WHEN protocol='openai_images' THEN 1 ELSE 0 END),0) FROM gateway_usage_logs
           WHERE account_id=? AND created_at>=? AND status_code BETWEEN 200 AND 299""",(h["aid"],db.today_str())).fetchone()
        if (h["calls"] and calls>=h["calls"]) or (h["tokens"] and tokens>=h["tokens"]) or (image and h["images"] and images>=h["images"]):
            return False
    return True


BASE="""SELECT h.*,a.pending_by,u.enabled active,coalesce(s.allowed,0) own FROM hosting h
    JOIN accounts a ON a.id=h.aid LEFT JOIN users u ON u.id=h.owner LEFT JOIN hosting_self s ON s.uid=h.owner """


def _batch_new_eligible(c, account_rows, uid, image=False):
    """Batched form of ``_new_eligible`` for routing candidate admission.

    Returns ``None`` when batch prerequisites are unavailable so the caller can
    fall back to the original per-account path.
    """
    from .hosting import budget as hosting_budget
    from .hosting.policy import app_policy

    if not account_rows:
        return {}
    aids = list(account_rows)
    try:
        owners = sorted({int(row["owner"]) for row in account_rows.values()
                         if row["owner"] is not None})
        enabled_owners = set()
        for start in range(0, len(owners), 400):
            chunk = owners[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row in c.execute(
                f"SELECT id FROM users WHERE enabled=1 AND id IN ({placeholders})", chunk
            ):
                enabled_owners.add(int(row[0]))
        day = hosting_budget._today()
        now_value = hosting_budget._normalize_now(None)
        apps = {}
        usage_rows = {}
        hold_rows = {}
        for start in range(0, len(aids), 400):
            chunk = aids[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row in c.execute(
                f"SELECT id, app FROM accounts WHERE id IN ({placeholders})", chunk
            ):
                apps[int(row[0])] = row[1]
            for row in c.execute(
                f"""SELECT aid, used_od, calls, tokens, images
                      FROM hosting_daily_usage
                     WHERE day = ? AND aid IN ({placeholders})""",
                [day, *chunk],
            ):
                usage_rows[int(row[0])] = row
            for row in c.execute(
                f"""SELECT aid, COUNT(*), COALESCE(SUM(amount_od), 0),
                           COALESCE(SUM(est_tokens), 0), COALESCE(SUM(est_images), 0)
                      FROM hosting_budget_holds
                     WHERE aid IN ({placeholders}) AND expires_at > ?
                     GROUP BY aid""",
                [*chunk, now_value],
            ):
                hold_rows[int(row[0])] = row
        snapshot_rows = {}
        percent_aids = [aid for aid, row in account_rows.items()
                        if row["daily_budget_kind"] == "percent"]
        for start in range(0, len(percent_aids), 400):
            chunk = percent_aids[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row in c.execute(
                f"""SELECT aid, amount, kind, raw_json FROM (
                        SELECT aid, amount, kind, raw_json,
                               ROW_NUMBER() OVER (
                                   PARTITION BY aid
                                   ORDER BY captured_at DESC, rowid DESC
                               ) AS rn
                          FROM hosting_quota_snapshots
                         WHERE aid IN ({placeholders})
                    ) WHERE rn = 1""",
                chunk,
            ):
                snapshot_rows[int(row[0])] = (row[1], row[2], row[3])
        cfg = hosting_budget._policy(c)
    except sqlite3.Error:
        return None

    result = {}
    for aid, account in account_rows.items():
        try:
            if account["state"] not in ("active", "degraded"):
                result[aid] = False
                continue
            owner = account["owner"]
            if owner is not None and int(owner) not in enabled_owners:
                result[aid] = False
                continue
            if (owner is not None and str(uid).strip() == str(owner).strip()
                    and not _truthy(account["allow_self_use"])):
                result[aid] = False
                continue
            usage = usage_rows.get(aid)
            if usage is None:
                used_raw, tokens, images = 0, 0, 0
            else:
                used_raw, tokens, images = usage[1], int(usage[3] or 0), int(usage[4] or 0)
            holds = hold_rows.get(aid)
            if holds is None:
                in_flight = reserved_tokens = reserved_images = 0
            else:
                in_flight = int(holds[1] or 0)
                reserved_tokens = int(holds[3] or 0)
                reserved_images = int(holds[4] or 0)
            kind = account["daily_budget_kind"]
            if kind == "tokens":
                try:
                    limit = Decimal(str(account["daily_budget_value"]))
                except Exception:
                    result[aid] = False
                    continue
                if not limit.is_finite() or Decimal(tokens + reserved_tokens) >= limit:
                    result[aid] = False
                    continue
            else:
                value = hosting_budget._stored_decimal(account["daily_budget_value"])
                if kind == "od":
                    budget = hosting_budget._round_money(value)
                elif kind == "percent":
                    snapshot = snapshot_rows.get(aid)
                    if snapshot is None:
                        budget = hosting_budget._round_money(Decimal(0))
                    elif snapshot[0] is not None:
                        budget = hosting_budget._round_money(
                            hosting_budget._stored_decimal(snapshot[0])
                            * value / Decimal(100)
                        )
                    elif snapshot[1] == "subscription":
                        budget = hosting_budget._subscription_daily_budget(
                            c, aid, value, snapshot[2]
                        )
                    else:
                        budget = hosting_budget._round_money(Decimal(0))
                else:
                    result[aid] = False
                    continue
                used = hosting_budget._round_money(
                    hosting_budget._stored_decimal(used_raw)
                )
                reserved = hosting_budget._round_money(
                    hosting_budget._stored_decimal(holds[2] if holds is not None else 0)
                )
                if hosting_budget._round_money(budget - used - reserved) <= 0:
                    result[aid] = False
                    continue
            concurrency_limit = _concurrency_limit(account["concurrency_limit"])
            app = apps.get(aid)
            if app:
                try:
                    value = app_policy(cfg, app).get("max_concurrency")
                except Exception:
                    value = None
                if type(value) is int and 1 <= value <= 10:
                    concurrency_limit = min(concurrency_limit, value)
            if in_flight >= concurrency_limit:
                result[aid] = False
                continue
            if image:
                image_limit = _image_limit(account["image_daily_limit"])
                if image_limit > 0 and images + reserved_images >= image_limit:
                    result[aid] = False
                    continue
            result[aid] = True
        except Exception:
            # Preserve historical per-account error handling semantics.
            try:
                result[aid] = _new_eligible(c, account, uid, image)
            except Exception:
                result[aid] = False
    return result


def candidates(members,uid,image=False):
    if uid is None or not members:
        return members
    aids = list(dict.fromkeys(int(m["account_id"]) for m in members))
    with db.db() as c:
        new_rows = {}
        for start in range(0, len(aids), 400):
            chunk = aids[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            try:
                rows = c.execute(
                    f"SELECT * FROM hosting_accounts WHERE aid IN ({placeholders})", chunk
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            for row in rows:
                new_rows[int(row["aid"])] = row
        legacy = {}
        legacy_aids = aids
        for start in range(0, len(legacy_aids), 400):
            chunk = legacy_aids[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            legacy.update({
                h["aid"]: h
                for h in c.execute(BASE + f" WHERE h.aid IN ({placeholders})", chunk)
            })
        eligible_new = _batch_new_eligible(c, new_rows, uid, image) if new_rows else {}
        keep = set()
        new_keep = set()
        for aid in set(aids):
            account = new_rows.get(aid)
            if account is not None:
                if eligible_new is None:
                    ok = _new_eligible(c, account, uid, image)
                else:
                    ok = bool(eligible_new.get(aid, False))
                if ok:
                    h = legacy.get(aid)
                    if h is not None:
                        ok = _within_extra_limits(c, h, image, 1)
                if ok:
                    new_keep.add(aid)
            else:
                h = legacy.get(aid)
                ok = bool(h) and eligible(c, h, uid, image)
            if ok:
                keep.add(aid)
        from .hosting import quality as hosting_quality
        quality_map = {}
        if new_keep:
            try:
                quality_map = hosting_quality.quality_scores(c, sorted(new_keep))
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "hosting quality query skipped: %s", exc
                )
    result = []
    for m in members:
        aid = m["account_id"]
        if aid not in keep:
            continue
        if aid in new_keep:
            q = quality_map.get(aid) or hosting_quality.neutral_quality()
            item = dict(m)
            item["_quality_score"] = q["score"]
            item["_quality"] = q
            result.append(item)
        else:
            result.append(m)
    return result


def quota_info(values, app=None):
    """Use the same units for the owner's preview and the dispatch threshold."""
    def number(v):
        return type(v) in (float,int) and 0 <= v <= 1e15

    windows = [dict(seconds=w.get("seconds",0), remaining=w["remaining"])
               for w in values.get("windows") or [] if isinstance(w,dict)
               and number(w.get("remaining")) and w["remaining"] <= 100]
    if not windows and number(values.get("remaining_percent")):
        windows = [dict(seconds=values.get("window_seconds") or 0,remaining=values["remaining_percent"])]
    if windows:
        return dict(kind="subscription",windows=windows)
    for k in ("balance","new_balance","newBalance","credits_total","credits","remaining","quota",
              "points","total_reward_credits","credit_balance"):
        if not number(values.get(k)):
            continue
        amount = values[k]
        unit = "余额" if k in ("balance","new_balance","newBalance") or app in db.RELAY_APPS else "积分"
        if k == "quota":
            scale = values.get("quota_per_unit")
            if number(scale) and scale > 0:
                amount,unit = amount/scale,"余额"
            else:
                unit = "原始额度"
        return dict(kind="amount",amount=amount,unit=unit)
    return dict(kind="unknown")


def below_limit(h, values):
    quota = quota_info(values)
    if quota["kind"] == "subscription":
        return min(w["remaining"] for w in quota["windows"]) > 100-h["percent"]
    return bool(quota["kind"]=="amount" and h["total"] and quota["amount"]*100>h["total"]*(100-h["percent"]))


def probe(aid,rid):
    with db.db() as c:
        if _new_account(c, aid) is not None:
            return None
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


def _within_extra_limits(c, h, image, tokens, now=None):
    """Owner/admin switches and per-day limits also apply to monetary budgets."""
    if h["pending_by"] or h["stopped"] or h["paused"] or (h["shared"] and not h["percent"]):
        return False
    if not (h["calls"] or h["tokens"] or (image and h["images"])):
        return True
    from .hosting import budget
    used = budget.daily_usage(c, h["aid"], now=now)
    return not (
        (h["calls"] and used["calls"] + used["in_flight"] + 1 > h["calls"])
        or (h["tokens"] and used["tokens"] + used["reserved_tokens"] + tokens > h["tokens"])
        or (image and h["images"] and used["images"] + used["reserved_images"] + 1 > h["images"])
    )


def hold(c,rid,aid,uid,now,checked,image,est_od=0,est_tokens=0):
    from .gateway_db import SettlementError
    from .hosting import budget
    prev=c.execute("SELECT * FROM hosting_requests WHERE rid=?",(rid,)).fetchone()
    if prev and (prev["log_id"] or prev["uid"] != uid):
        raise SettlementError(409,"请求已结算或调用用户不一致")
    account = _new_account(c, aid)
    h=c.execute(BASE+" WHERE h.aid=?",(aid,)).fetchone()
    renew = prev is not None and prev["aid"] == aid
    if account is None:
        if not h or not eligible(c,h,uid,image):
            raise SettlementError(503,"账户已暂停共享")
        if h["shared"] and (h["percent"]<100 or h["calls"] or h["images"] or h["tokens"]):
            if not renew and h["percent"]<100 and checked!=(h["percent"],h["total"]):
                raise SettlementError(503,"共享额度未确认")
            if c.execute("SELECT 1 FROM hosting_requests WHERE aid=? AND expires>? AND log_id IS NULL AND rid<>?",(aid,now,rid)).fetchone():
                raise SettlementError(503,"共享额度核算中")
            if h["tokens"]:
                spent=c.execute("SELECT coalesce(sum(prompt_tokens+completion_tokens),0) FROM gateway_usage_logs "
                                "WHERE account_id=? AND created_at>=? AND status_code BETWEEN 200 AND 299",
                                (aid,db.today_str())).fetchone()[0]
                if spent + est_tokens > h["tokens"]:
                    raise SettlementError(503,"超出日 token 预算")
    if renew and account is None and not prev["shared"]:
        c.execute("UPDATE hosting_requests SET expires=? WHERE rid=?",(now+1200,rid))
        return
    # Replace a hold, never add it to its own concurrency / daily budget.
    # The savepoint also protects callers catching a rejected top-up inside
    # their transaction. Keep the fee and owner from the first reservation.
    c.execute("SAVEPOINT hosting_resize")
    try:
        if prev or account is not None:
            c.execute("DELETE FROM hosting_budget_holds WHERE request_id=?", (rid,))
        if account is not None:
            if h is not None and not _within_extra_limits(c,h,image,est_tokens,now):
                raise SettlementError(503,"账户已暂停共享或超出共享上限")
            budget.reserve(c,rid,aid,est_od,est_tokens=est_tokens,est_images=int(bool(image)),
                           requester_id=uid,now=now)
        if renew:
            c.execute("UPDATE hosting_requests SET expires=? WHERE rid=?",(now+1200,rid))
        else:
            if prev:
                c.execute("DELETE FROM hosting_requests WHERE rid=? AND log_id IS NULL",(rid,))
            owner = (account if account is not None else h)["owner"]
            shared = 1 if account is not None else h["shared"]
            c.execute("""INSERT INTO hosting_requests(rid,aid,uid,owner,shared,fee,identity,expires)
                 VALUES(?,?,?,?,?,?,?,?)""",(rid,aid,uid,owner,shared,_effective_fee(c,aid),json.dumps(history.actor(c,owner)),now+1200))
    except Exception as exc:
        c.execute("ROLLBACK TO SAVEPOINT hosting_resize")
        if isinstance(exc, budget.HostingBudgetError):
            raise SettlementError(503,str(exc)) from None
        raise
    finally:
        c.execute("RELEASE SAVEPOINT hosting_resize")


def settle(c,rid,aid,uid,charge,snap,archive,now,tokens=0,images=0):
    row=c.execute("SELECT * FROM hosting_requests WHERE rid=? AND aid=?",(rid,aid)).fetchone() if rid else None
    new_account = _new_account(c, aid) if aid is not None else None
    # Failed/rejected requests leave neither a hold nor a credential row; they
    # must not consume daily budget usage or pollute call/token counters.
    if _budget_hold_exists(c, rid) or (new_account is not None and row is not None):
        from .hosting import budget as hosting_budget
        try:
            hosting_budget.settle(
                c,rid,charge,aid=aid,tokens=tokens,images=images,now=_budget_now(now)
            )
        except hosting_budget.HostingBudgetError as exc:
            snap["budget_error"]=str(exc)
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
    owner=row["owner"]
    if not _owner_exists(c, owner):
        raise ValueError("收益账户不存在")
    amount=Decimal(str(charge))
    fee=(amount*Decimal(str(row["fee"]))/100).quantize(STEP,rounding=ROUND_HALF_UP)
    income=float(amount-fee)
    hours=_settlement_hours(c)
    available_at=_settlement_available_at(now, hours)
    snap["sharing"]=dict(rate=row["fee"],fee=float(fee),income=income,
                         settlement_hours=hours,available_at=available_at)
    previous=snap.get("meter") or {}
    snap["meter"]=dict(mode="shared",known=True,basis="shared",
                       credits=previous.get("credits"),receipt=previous.get("receipt"))
    return owner,income,float(fee)


def finish(c,rid,log_id,now,split,charge,archive):
    if not rid:
        return
    if not split:
        c.execute("DELETE FROM hosting_requests WHERE rid=? AND log_id IS NULL",(rid,))
        return
    detail={k:archive.get(k) for k in ("username","avatar","group_name","native_label","native_icon","account_name")}
    c.execute("""UPDATE hosting_requests SET log_id=?,created_at=?,charge=?,commission=?,income=?,detail=?
          WHERE rid=? AND log_id IS NULL""",(log_id,now,charge,split[2],split[1],json.dumps(detail),rid))
    row=c.execute("SELECT aid,owner,fee FROM hosting_requests WHERE rid=?",(rid,)).fetchone()
    if row:
        from .hosting import ledger as hosting_ledger
        try:
            existing=c.execute(
                "SELECT id FROM hosting_ledger WHERE usage_log_id=? AND kind='earn'",
                (log_id,),
            ).fetchone()
            if existing is not None:
                return
            owner=row[1]
            if not _owner_exists(c, owner):
                raise ValueError("收益账户不存在")
            income=split[1]
            if not income:
                return
            hours=_settlement_hours(c)
            available_at=hosting_ledger.settlement_available_at(now, hours)
            ledger_id=hosting_ledger.record_earn(
                c,
                aid=row[0],
                owner=owner,
                usage_log_id=log_id,
                charge_od=charge,
                fee_rate=row[2],
                fee_od=split[2],
                income_od=income,
                state="pending",
                available_at=available_at,
                now=now,
                detail={
                    "rid": rid,
                    "username": archive.get("username"),
                    "group_name": archive.get("group_name"),
                },
                notify_pending=(hours != 0),
            )
            if hours == 0 and ledger_id is not None:
                hosting_ledger.mature_pending(c, now=now, ledger_id=ledger_id)
        except sqlite3.OperationalError as exc:
            if getattr(c, "postgres", False) or "no such table: hosting_ledger" not in str(exc):
                raise

def decision(c,row,approve,reason=None):
    aid=row["id"]
    h=c.execute(BASE+" WHERE h.aid=?",(aid,)).fetchone()
    owner=h["owner"] if h is not None else row["pending_by"]
    if c.execute("SELECT 1 FROM hosting_drafts WHERE aid=?",(aid,)).fetchone():
        raise HTTPException(409,"账户尚未提交审核")
    if not approve:
        text=str(reason).strip() if reason is not None else ""
        c.execute("INSERT INTO hosting_decisions VALUES(?,?,?,?,?,?)",(owner,aid,row["app"],row["name"],text or "已驳回",db.now_str()))
        return
    from .main import _require_new_proxy
    from .hosting.policy import app_policy
    _require_new_proxy(row["app"],db.parse_profile(row["profile"]).get("proxy_id"))
    cfg=policy(c)
    active=h["active"] if h is not None else bool(
        owner is not None and c.execute(
            "SELECT 1 FROM users WHERE id=? AND enabled=1",(owner,)
        ).fetchone()
    )
    if not active or not app_policy(cfg,row["app"])["enabled"]:
        raise HTTPException(409,"用户或应用已停用")


def apply_review_decision(c,row,actor,approve,reason=None):
    """Apply an account review decision consistently for every entry point."""
    aid=row["id"]
    applicant=row["pending_by"]
    if approve:
        decision(c,row,True)
        _require_transition(c,aid,"active",actor["id"],"admin",expected_from="pending")
        c.execute("UPDATE accounts SET pending_by=NULL WHERE id=?",(aid,))
        try:
            _auto_assign_group(c,aid,row["app"])
        except sqlite3.OperationalError:
            logging.getLogger(__name__).warning("托管自动分组失败：aid=%s",aid,exc_info=True)
        hosting=c.execute("SELECT owner FROM hosting WHERE aid=?",(aid,)).fetchone()
        owner=hosting["owner"] if hosting is not None else applicant
        if owner is not None:
            notice_events.emit(
                c,owner,"hosting","托管申请已通过",
                f'{row["app"]} 账户 #{aid} 托管申请已通过，现已启用。',
            )
    else:
        text=str(reason).strip()[:500] if reason is not None else ""
        text=text or "已驳回"
        decision(c,row,False,text)
        c.execute("UPDATE accounts SET pending_by=NULL WHERE id=?",(aid,))
        _require_transition(c,aid,"rejected",actor["id"],"admin",text,expected_from="pending")
        c.execute("UPDATE hosting SET percent=0,paused=1 WHERE aid=?",(aid,))
        c.execute("DELETE FROM account_group_members WHERE account_id=?", (aid,))
        hosting=c.execute("SELECT owner FROM hosting WHERE aid=?",(aid,)).fetchone()
        owner=hosting["owner"] if hosting is not None else applicant
        if owner is not None:
            notice_events.emit(
                c,owner,"hosting","托管申请已驳回",
                f'{row["app"]} 账户 #{aid} 托管申请已被驳回，理由：{text}',
            )
    db.review_log(c,actor,"approve" if approve else "reject",aid,row["name"],row["app"],applicant)


read=auth.require_permission("accounts:read")


def admin(user):
    if user["role"]!="superadmin":
        raise HTTPException(403,"仅超管可操作")


@router.get("/earnings")
def earnings(user=Depends(read)):
    from .hosting import ledger as hosting_ledger
    with db.db() as c:
        return hosting_ledger.owner_earnings(c, user["id"])


@router.get("/earnings/admin")
def earnings_admin(user=Depends(read)):
    admin(user)
    from .hosting import ledger as hosting_ledger
    with db.db() as c:
        return hosting_ledger.admin_earnings(c)


@router.get("/earnings/forecast")
def earnings_forecast(user=Depends(read)):
    from .hosting import forecast as hosting_forecast
    with db.db() as c:
        payload = hosting_forecast.owner_forecast(c, user["id"])
    return {**payload, "forecast": payload}


@router.get("/earnings/advice")
@router.get("/earnings/budget-advice")
def earnings_advice(user=Depends(read)):
    from .hosting import forecast as hosting_forecast
    with db.db() as c:
        payload = hosting_forecast.budget_advice(c, user["id"])
    return {
        **payload,
        "budget_advice": payload,
        "budget_suggestion": payload,
    }


@router.get("/earnings/insights")
def earnings_insights(user=Depends(read)):
    from .hosting import forecast as hosting_forecast
    with db.db() as c:
        return hosting_forecast.owner_insights(c, user["id"])


@router.get("/review-sla")
@router.get("/queue-sla")
@router.get("/sla")
def review_sla(user=Depends(read)):
    admin(user)
    from .hosting import sla as hosting_sla
    with db.db() as c:
        return hosting_sla.review_sla(c)


def _hosting_account_readable(c, aid, user):
    if user["role"] == "superadmin":
        row = c.execute("SELECT 1 FROM accounts WHERE id=?", (aid,)).fetchone()
        if not row:
            row = c.execute("SELECT 1 FROM hosting WHERE aid=?", (aid,)).fetchone()
        if not row:
            raise HTTPException(404, "账户不存在")
        return
    row = c.execute(
        "SELECT 1 FROM hosting WHERE aid=? AND owner=? AND shared=1",
        (aid, user["id"]),
    ).fetchone()
    if not row:
        raise HTTPException(404, "账户不存在")


@router.get("/{aid}/quality")
def account_quality(aid: int, user=Depends(read)):
    from .hosting import quality as hosting_quality
    with db.db() as c:
        _hosting_account_readable(c, aid, user)
        payload = hosting_quality.quality_explanation(c, aid, now=db.now_cn())
    return {**payload, "quality": payload, "explanation": payload.get("explanation")}


@router.get("/{aid}/guidance")
@router.get("/{aid}/recovery")
def account_guidance(aid: int, user=Depends(read)):
    from .hosting import degraded as hosting_degraded
    with db.db() as c:
        _hosting_account_readable(c, aid, user)
        payload = hosting_degraded.recovery_guidance(c, aid)
    return {
        **payload,
        "guidance": payload,
        "recovery_guidance": payload,
        "degraded_guidance": payload,
    }


@router.get("/policy")
def config(user=Depends(read)):
    from . import providers
    with db.db() as c:
        cfg=policy(c)
        privileged=user["role"]=="superadmin"
        if not privileged:
            legacy={k:cfg[k] for k in ("fee","limit","apps","settlement_hours")}
            return dict(legacy,disabled=[],choices=[],available=legacy["apps"])
        groups=[dict(r) for r in c.execute("SELECT id,name FROM account_groups WHERE enabled=1")]
        disabled=[dict(r) for r in c.execute("SELECT id,name FROM account_groups WHERE enabled=0")]
        icons={}
        for gid,app in c.execute("SELECT m.group_id,a.app FROM account_group_members m JOIN accounts a ON a.id=m.account_id WHERE m.enabled=1 ORDER BY m.priority DESC,m.weight DESC,a.id"):
            icons.setdefault(gid,{})[app]=history.app_info(app)
        for g in groups+disabled:
            g["apps"]=list(icons.get(g["id"],{}).values())
        return dict(cfg,disabled=disabled,choices=groups,available=list(providers.APPS))


@router.put("/policy")
def save(body:dict,user=Depends(read)):
    admin(user)
    from . import providers
    from .hosting.policy import validate_policy
    try:
        cfg=validate_policy(body,providers.APPS)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from None
    with db.db() as c:
        c.execute("INSERT INTO hosting_policy VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value",(json.dumps(cfg,ensure_ascii=False),))
    return cfg


def _proxy_filter_key(settings, profile):
    prof = profile or {}
    pid = str(prof.get("proxy_id") or "").strip()
    if pid:
        item = db.find_proxy(settings, pid)
        if not item or not item.get("enabled", True) or not item.get("url"):
            return "__broken__"
        return pid
    if str(prof.get("proxy_mode") or "").strip().lower() == "custom":
        return "__custom__"
    return "__direct__"


ACCOUNT_STATE_LABELS = {
    "draft": "待设置额度",
    "pending": "待审核",
    "active": "已启用",
    "paused": "已暂停",
    "suspended": "管理停用",
    "degraded": "探测恢复中",
    "rejected": "已驳回",
    "withdrawn": "已撤回",
}


def _has_hosting_accounts(c):
    try:
        return c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hosting_accounts'"
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _legacy_status_sql():
    return """CASE WHEN d.aid IS NOT NULL THEN '待设置额度'
     WHEN a.pending_by IS NOT NULL THEN '待审核'
     WHEN h.stopped=1 THEN '管理停用'
     WHEN h.paused=1 THEN '已暂停'
     WHEN (SELECT sum(CASE WHEN status='failed' THEN 1 ELSE 0 END) FROM (SELECT status FROM runs WHERE account_id=a.id AND kind='chat' AND status IN ('success','already','failed') ORDER BY id DESC LIMIT 4))=4 THEN '探测恢复中'
     WHEN EXISTS(SELECT 1 FROM account_group_members m JOIN account_groups t ON t.id=m.group_id WHERE m.account_id=a.id AND m.enabled=1 AND t.enabled=1) THEN '已启用'
     ELSE '未分配' END"""


def _status_sql(with_new_state=True):
    legacy = _legacy_status_sql()
    if not with_new_state:
        return legacy
    state_label = """CASE ha.state
     WHEN 'draft' THEN '待设置额度'
     WHEN 'pending' THEN '待审核'
     WHEN 'active' THEN CASE WHEN EXISTS(SELECT 1 FROM account_group_members m JOIN account_groups t ON t.id=m.group_id WHERE m.account_id=a.id AND m.enabled=1 AND t.enabled=1) THEN '已启用' ELSE '未分配' END
     WHEN 'paused' THEN '已暂停'
     WHEN 'suspended' THEN '管理停用'
     WHEN 'degraded' THEN '探测恢复中'
     WHEN 'rejected' THEN '已驳回'
     WHEN 'withdrawn' THEN '已撤回'
     ELSE NULL END"""
    return f"""CASE WHEN ha.state IN ('active','paused','degraded') AND h.stopped=1 THEN '管理停用'
                   WHEN ha.state IN ('active','degraded') AND h.paused=1 THEN '已暂停'
                   WHEN ha.state IS NOT NULL THEN {state_label} ELSE {legacy} END"""


def _legacy_account_state(a):
    if a.get("draft"):
        return "draft"
    if a.get("pending_by") is not None:
        return "pending"
    if a.get("stopped"):
        return "suspended"
    if a.get("paused"):
        return "paused"
    if a.get("suspended"):
        return "degraded"
    return "active"


def _display_state(a, state):
    if state in ("active", "paused", "degraded"):
        if a.get("stopped"):
            return "suspended"
        if a.get("paused"):
            return "paused"
    return state or _legacy_account_state(a)


def _state_label(state, has_enabled_group):
    if state == "active":
        return "已启用" if has_enabled_group else "未分配"
    return ACCOUNT_STATE_LABELS.get(state, state)


def _apply_account_states(c, accounts):
    states = {}
    if accounts and _has_hosting_accounts(c):
        aids = [a["aid"] for a in accounts]
        placeholders = ",".join("?" for _ in aids)
        try:
            states = {
                row[0]: row[1]
                for row in c.execute(
                    f"SELECT aid, state FROM hosting_accounts WHERE aid IN ({placeholders})",
                    aids,
                )
            }
        except sqlite3.OperationalError:
            states = {}
    for a in accounts:
        state = _display_state(a, states.get(a["aid"]))
        has_enabled_group = any(
            not str(name).endswith("（停用）") for name in a.get("groups") or []
        )
        a["state"] = state
        a["state_label"] = _state_label(state, has_enabled_group)


def _attach_quality(c, accounts, *, scores=None):
    """Attach best-effort quality payloads to overview account rows."""
    if not accounts:
        return {}
    from .hosting import quality as hosting_quality
    if scores is None:
        try:
            scores = hosting_quality.quality_scores(c, [a["aid"] for a in accounts])
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "hosting overview quality query skipped: %s", exc
            )
            scores = {}
    else:
        scores = dict(scores)
    for a in accounts:
        q = scores.get(a.get("aid"))
        if not isinstance(q, dict):
            q = hosting_quality.neutral_quality()
        a["quality"] = q
    return scores


def _attach_review_flags(c, accounts, *, quality_map=None):
    """Attach best-effort review flags and degraded reasons to overview rows."""
    if not accounts:
        return
    row_map = {a.get("aid"): a for a in accounts}
    for a in accounts:
        a["review_flag"] = False
        a["review_reasons"] = []
        a["degraded_reason"] = None
        a["recovery_guidance"] = None
        a["degraded_guidance"] = None

    try:
        if _has_hosting_accounts(c):
            aids = [a["aid"] for a in accounts]
            reasons = {}
            for start in range(0, len(aids), 400):
                chunk = aids[start:start + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = c.execute(
                    f"""SELECT aid, reason FROM (
                            SELECT aid, reason,
                                   ROW_NUMBER() OVER (
                                       PARTITION BY aid ORDER BY id DESC
                                   ) AS rn
                              FROM hosting_transitions
                             WHERE aid IN ({placeholders})
                               AND to_state = 'degraded'
                               AND reason IS NOT NULL
                        )
                        WHERE rn = 1""",
                    chunk,
                ).fetchall()
                for aid, reason in rows:
                    if aid in row_map and aid not in reasons:
                        reasons[aid] = reason
            for aid, reason in reasons.items():
                row = row_map.get(aid)
                if row is not None and row.get("state") == "degraded":
                    row["degraded_reason"] = reason
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "hosting overview degraded reason query skipped: %s", exc
        )

    try:
        from .hosting import degraded as hosting_degraded
        if quality_map is None:
            flags = hosting_degraded.review_flags(c, [a["aid"] for a in accounts])
        else:
            flags = hosting_degraded.review_flags(
                c, [a["aid"] for a in accounts], quality_map=quality_map
            )
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "hosting overview review flags skipped: %s", exc
        )
        flags = {}
    if not isinstance(flags, dict):
        flags = {}
    for a in accounts:
        info = flags.get(a.get("aid"))
        if not isinstance(info, dict):
            continue
        a["review_flag"] = True
        a["review_reasons"] = list(info.get("reasons") or [])
        a["review_detail"] = info

    try:
        from .hosting import degraded as hosting_degraded
        from .hosting import quality as hosting_quality

        for a in accounts:
            reason = a.get("degraded_reason")
            if a.get("state") == "degraded":
                guidance = hosting_degraded.recovery_guidance(
                    c,
                    a.get("aid"),
                    reason="" if reason is None else reason,
                    state="degraded",
                )
                a["recovery_guidance"] = guidance
                a["degraded_guidance"] = guidance
            quality_payload = a.get("quality")
            if isinstance(quality_payload, dict):
                try:
                    quality_payload["explanation"] = (
                        hosting_quality.explain_quality_payload(
                            quality_payload,
                            degraded_reason=reason,
                        )
                    )
                except Exception:
                    pass
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "hosting overview degraded guidance skipped: %s", exc
        )


def _attach_prechecks(c, accounts):
    """Attach the latest submission precheck payload (best-effort)."""
    if not accounts:
        return
    for a in accounts:
        a["precheck"] = None
    try:
        from .hosting import precheck as hosting_precheck
        results = hosting_precheck.latest_prechecks(
            c, [a.get("aid") for a in accounts]
        )
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "hosting overview precheck query skipped: %s", exc
        )
        results = {}
    if not isinstance(results, dict):
        results = {}
    for a in accounts:
        item = results.get(a.get("aid"))
        if isinstance(item, dict):
            a["precheck"] = item


def _auto_approve_enabled(c, app):
    try:
        from .hosting.policy import app_policy
        return bool(app_policy(policy(c), app).get("auto_approve"))
    except Exception:
        return False


def _attempt_auto_approve(c, row, aid, *, notify=True):
    """Auto-approve a freshly submitted account, rolling back on any failure."""
    try:
        c.execute("SAVEPOINT hosting_auto_approve")
    except sqlite3.Error as exc:
        logging.getLogger(__name__).warning(
            "hosting auto approve savepoint failed: aid=%s: %s", aid, exc
        )
        return False
    try:
        decision(c, row, True)
        c.execute("UPDATE accounts SET pending_by=NULL WHERE id=?", (aid,))
        admin_id = platform(c)
        actor = admin_id if admin_id is not None else "system"
        if not _safe_transition(
            c, aid, "active", actor, "admin", expected_from="pending"
        ):
            raise RuntimeError("pending -> active failed")
        _auto_assign_group(c, aid, row["app"])
        if notify and row["owner"] is not None:
            notice_events.emit(
                c,row["owner"],"hosting","托管已启用",
                f'{row["app"]} 账户 #{aid} 托管申请已自动通过，现已启用。',
            )
    except Exception as exc:
        try:
            c.execute("ROLLBACK TO SAVEPOINT hosting_auto_approve")
            c.execute("RELEASE SAVEPOINT hosting_auto_approve")
        except sqlite3.Error:
            pass
        logging.getLogger(__name__).warning(
            "hosting auto approve skipped, falling back to pending: aid=%s: %s",
            aid, exc,
        )
        return False
    try:
        c.execute("RELEASE SAVEPOINT hosting_auto_approve")
    except sqlite3.Error as exc:
        logging.getLogger(__name__).warning(
            "hosting auto approve release failed: aid=%s: %s", aid, exc
        )
        return False
    return True


def _group_apps_map(c):
    icons = {}
    for name, app_id in c.execute("""SELECT g.name, a.app
            FROM account_groups g JOIN account_group_members m ON m.group_id=g.id
            JOIN accounts a ON a.id=m.account_id
            WHERE m.enabled=1 ORDER BY m.priority DESC, m.weight DESC, a.id"""):
        icons.setdefault(name, {})[app_id] = history.app_info(app_id)
    return {name: list(apps.values()) for name, apps in icons.items()}


_OVERVIEW_QUEUE_LIMIT = 100


def _summary_scope_rows(c, conditions, args, use_new_state):
    """Return all accounts in the summary scope (no pagination/filters)."""
    source = """ FROM hosting h JOIN accounts a ON a.id=h.aid
        LEFT JOIN hosting_drafts d ON d.aid=h.aid """
    if use_new_state:
        source += " LEFT JOIN hosting_accounts ha ON ha.aid=h.aid "
    columns = """h.aid,h.stopped,h.paused,a.pending_by,a.app,a.name,
        d.aid IS NOT NULL draft,
        EXISTS(SELECT 1 FROM account_group_members m JOIN account_groups t ON t.id=m.group_id
               WHERE m.account_id=a.id AND m.enabled=1 AND t.enabled=1) has_group"""
    if use_new_state:
        columns += ",ha.state AS _new_state"
    rows = [
        dict(r)
        for r in c.execute(
            "SELECT " + columns + source + " WHERE " + " AND ".join(conditions)
            + " ORDER BY h.aid DESC",
            args,
        )
    ]
    suspended = {}
    if rows:
        try:
            suspended = db.dispatch_paused_many(c, [row["aid"] for row in rows])
        except sqlite3.Error:
            suspended = {}
    for row in rows:
        row["suspended"] = bool(suspended.get(row["aid"], False))
        state = _display_state(row, row.get("_new_state"))
        row["state"] = state
        row["state_label"] = _state_label(state, bool(row.get("has_group")))
    return rows


def _queue_item(row):
    return {
        "aid": row.get("aid"),
        "name": row.get("name") or "",
        "app": row.get("app"),
        "state": row.get("state"),
        "state_label": row.get("state_label"),
        "paused": bool(row.get("paused")),
        "stopped": bool(row.get("stopped")),
        "review_flag": bool(row.get("review_flag")),
        "review_reasons": list(row.get("review_reasons") or []),
        "review_detail": row.get("review_detail"),
        "degraded_reason": row.get("degraded_reason"),
        "recovery_guidance": row.get("recovery_guidance"),
        "degraded_guidance": row.get("degraded_guidance"),
        "submitted_at": row.get("submitted_at"),
        "wait_seconds": row.get("wait_seconds"),
        "waiting_hours": row.get("wait_hours"),
        "overdue": bool(row.get("overdue")),
    }


def _overview_summary(
    c, conditions, args, use_new_state, *, cache=None, include_sla=False
):
    """Aggregate the full account-pool summary and action queues.

    Summary counts/percent budgets/quality distribution ignore pagination and
    list filters; they describe every account visible in the current
    perspective (manage: all submitted accounts, owner: own shared accounts).
    """
    from .hosting import budget as hosting_budget
    from .hosting import quality as hosting_quality
    from .hosting.schema import ACCOUNT_STATES

    rows = _summary_scope_rows(c, conditions, args, use_new_state)
    aids = [row["aid"] for row in rows]
    states = {state: 0 for state in ACCOUNT_STATES}
    for row in rows:
        state = row.get("state")
        states[state] = states.get(state, 0) + 1

    quality_scores_map = _attach_quality(c, rows)
    quality_summary = hosting_quality.quality_distribution(
        c, aids, scores=quality_scores_map
    )
    _attach_review_flags(c, rows, quality_map=quality_scores_map)
    if cache is not None:
        cache["states"] = {row["aid"]: row.get("state") for row in rows}
        cache["quality"] = quality_scores_map
        cache["review"] = {
            row["aid"]: {
                "review_flag": row.get("review_flag", False),
                "review_reasons": list(row.get("review_reasons") or []),
                "degraded_reason": row.get("degraded_reason"),
                "review_detail": row.get("review_detail"),
                "recovery_guidance": row.get("recovery_guidance"),
            }
            for row in rows
        }
    review_rows = [row for row in rows if row.get("review_flag")]
    degraded_rows = [row for row in rows if row.get("state") == "degraded"]
    pending_rows = [row for row in rows if row.get("state") == "pending"]

    sla_summary = None
    if include_sla:
        try:
            from .hosting import sla as hosting_sla

            now_dt = db.now_cn()
            wait_details = hosting_sla.pending_wait_details(
                c, [row["aid"] for row in pending_rows], now=now_dt
            )
            for row in pending_rows:
                info = wait_details.get(row.get("aid"))
                if not info:
                    continue
                row["submitted_at"] = info.get("submitted_at")
                row["wait_seconds"] = info.get("wait_seconds")
                row["wait_hours"] = info.get("wait_hours")
                row["overdue"] = info.get("overdue")
            sla_summary = hosting_sla.summarize_review_sla(
                wait_details, now=now_dt
            )
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "hosting review SLA aggregation skipped: %s", exc
            )
            sla_summary = None

    budget_summary = hosting_budget.budget_summary(c, aids)
    summary = {
        "accounts": len(rows),
        "states": states,
        "degraded": len(degraded_rows),
        "pending": len(pending_rows),
        "review": len(review_rows),
        "budget": budget_summary,
        "quality": quality_summary,
    }
    if sla_summary is not None:
        summary["review_sla"] = sla_summary
        summary["sla"] = sla_summary
    queues = {
        "degraded": [_queue_item(row) for row in degraded_rows[:_OVERVIEW_QUEUE_LIMIT]],
        "pending": [_queue_item(row) for row in pending_rows[:_OVERVIEW_QUEUE_LIMIT]],
        "review": [_queue_item(row) for row in review_rows[:_OVERVIEW_QUEUE_LIMIT]],
    }
    return summary, queues


@router.get("")
def overview(
    manage:bool=False,
    page:int=1,
    user=Depends(read),
    account:int=0,
    q:str="",
    app:str="",
    origin:str="",
    group:str="",
    status:str="",
    owner:str="",
    proxy:str="",
    sort:str="default",
    log_q:str="",
    log_account:int=0,
    log_user:str="",
    log_group:str="",
    log_model:str="",
    log_status:str="",
    log_from:str="",
    log_to:str="",
):
    uid=user["id"]
    if manage:
        admin(user)
    settings=db.load_settings()
    today_prefix=db.today_str()
    with db.db() as c:
        own=c.execute("SELECT allowed FROM hosting_self WHERE uid=?",(uid,)).fetchone()
        use_new_state=_has_hosting_accounts(c)
        source=""" FROM hosting h JOIN accounts a ON a.id=h.aid LEFT JOIN users u ON u.id=h.owner
           LEFT JOIN hosting_drafts d ON d.aid=h.aid """
        if manage and status and use_new_state:
            source += " LEFT JOIN hosting_accounts ha ON ha.aid=h.aid "
        conditions=["d.aid IS NULL"] if manage else ["h.owner=? AND (h.shared=1 OR ?=1)"]
        args=[] if manage else [uid,user["role"]=="superadmin"]
        if manage:
            if app:
                conditions.append("a.app=?")
                args.append(app)
            if origin:
                conditions.append("h.shared=?")
                args.append(int(origin=="托管"))
            if owner:
                conditions.append("u.username=?")
                args.append(owner)
            if q.strip():
                conditions.append("""instr(lower(
                    a.name||' '||a.id||' '||a.app||' '||coalesce(u.username,'')||' '||
                    coalesce(json_extract(a.profile,'$.email'),'')||' '||
                    coalesce(json_extract(a.profile,'$.site'),'')||' '||
                    coalesce(json_extract(a.profile,'$.base_url'),'')
                ),lower(?))>0""")
                args.append(q.strip())
            if group:
                if group == "__none__":
                    conditions.append("NOT EXISTS(SELECT 1 FROM account_group_members m WHERE m.account_id=a.id)")
                else:
                    conditions.append("EXISTS(SELECT 1 FROM account_group_members m JOIN account_groups t ON t.id=m.group_id WHERE m.account_id=a.id AND t.name=?)")
                    args.append(group)
            if status:
                conditions.append(_status_sql(use_new_state)+"=?")
                args.append(status)
            if proxy:
                all_profiles = c.execute("SELECT id, profile FROM accounts").fetchall()
                matched_ids = [
                    r["id"] for r in all_profiles
                    if _proxy_filter_key(settings, db.parse_profile(r["profile"])) == proxy
                ]
                if not matched_ids:
                    conditions.append("1=0")
                else:
                    conditions.append("a.id IN (" + ",".join("?" for _ in matched_ids) + ")")
                    args.extend(matched_ids)
        where_sql = source + " WHERE " + " AND ".join(conditions)
        order_sql = " ORDER BY a.id DESC"
        if manage:
            if sort == "created_asc":
                order_sql = " ORDER BY a.id ASC"
            elif sort == "calls":
                order_sql = """ ORDER BY (SELECT count(*) FROM gateway_usage_logs l WHERE l.account_id=a.id AND l.created_at>=?) DESC, a.id DESC"""
            elif sort == "tokens":
                order_sql = """ ORDER BY (SELECT coalesce(sum(l.prompt_tokens+l.completion_tokens),0) FROM gateway_usage_logs l WHERE l.account_id=a.id AND l.created_at>=?) DESC, a.id DESC"""
            elif sort == "revenue":
                order_sql = """ ORDER BY (SELECT coalesce(sum(l.cost_od),0) FROM gateway_usage_logs l WHERE l.account_id=a.id AND l.created_at>=?) DESC, a.id DESC"""
        if manage:
            total=c.execute("SELECT count(*)"+where_sql,args).fetchone()[0]
        sort_args = [today_prefix] if (manage and sort in ("calls", "tokens", "revenue")) else []
        accounts=[dict(r) for r in c.execute("""SELECT h.*,a.app,a.name,a.pending_by,a.created_at,a.profile _profile,u.username,u.avatar,d.aid IS NOT NULL draft,
           (SELECT coalesce(round(sum(income),8),0) FROM hosting_requests x WHERE x.aid=h.aid AND x.owner=h.owner) earned"""
           +where_sql+order_sql+(" LIMIT 25 OFFSET ?" if manage else ""),args+sort_args+([max(0,page-1)*25] if manage else []))]
        visible={a["aid"]:a for a in accounts}
        page_aids=[a["aid"] for a in accounts]
        paused_page=db.dispatch_paused_many(c, page_aids)
        last_chat={}
        for start in range(0, len(page_aids), 400):
            chunk=page_aids[start:start+400]
            if not chunk:
                continue
            placeholders=",".join("?" for _ in chunk)
            for row in c.execute(
                f"""SELECT account_id, status, created_at FROM (
                        SELECT account_id, status, created_at,
                               ROW_NUMBER() OVER (
                                   PARTITION BY account_id ORDER BY id DESC
                               ) AS rn
                          FROM runs
                         WHERE account_id IN ({placeholders}) AND kind='chat'
                    ) WHERE rn = 1""",
                chunk,
            ):
                last_chat[int(row["account_id"])] = row
        for a in accounts:
            prof=db.parse_profile(a.pop("_profile"))
            pnode=db.find_proxy(settings, prof.get("proxy_id")) if prof.get("proxy_id") else None
            a["limits"]={k:a[k] for k in ("percent","total","calls","tokens","images")}
            a.pop("requested",None)
            a.update(groups=[],calls=0,tokens=0,inputs=0,writes=0,cached=0,revenue=0,commission=0,profit=None,
                     proxy_route=db.proxy_label(settings,prof),
                     proxy_key=_proxy_filter_key(settings,prof),
                     proxy_region=pnode.get("region") if pnode and pnode.get("enabled",True) else None,
                     suspended=bool(paused_page.get(a["aid"], False)))
            last=last_chat.get(a["aid"])
            a["test"]=({"status": last["status"], "created_at": last["created_at"]}
                       if last else None)
        c.execute("CREATE TEMP TABLE IF NOT EXISTS host_page(id INTEGER PRIMARY KEY)")
        c.execute("DELETE FROM host_page")
        c.executemany("INSERT INTO host_page VALUES(?)",[(i,) for i in visible])
        for aid,name,enabled in c.execute("""SELECT m.account_id,g.name,g.enabled=1 AND m.enabled=1
                FROM account_group_members m JOIN account_groups g ON g.id=m.group_id WHERE m.account_id IN (SELECT id FROM host_page) ORDER BY g.name"""):
            if aid in visible:
                visible[aid]["groups"].append(name if enabled else name+"（停用）")
        _apply_account_states(c, accounts)
        _attach_prechecks(c, accounts)
        summary = queues = None
        summary_cache = {}
        try:
            summary_conditions = ["d.aid IS NULL"] if manage else ["h.owner=? AND (h.shared=1 OR ?=1)"]
            summary_args = [] if manage else [uid, user["role"] == "superadmin"]
            summary, queues = _overview_summary(
                c, summary_conditions, summary_args, use_new_state,
                cache=summary_cache, include_sla=bool(manage)
            )
        except Exception as exc:
            logging.getLogger(__name__).warning("hosting overview summary skipped: %s", exc)
            summary_cache = {}
        cached_states = summary_cache.get("states") or {}
        cached_quality = summary_cache.get("quality") or {}
        if summary_cache and all(
            a["aid"] in cached_quality and cached_states.get(a["aid"]) == a.get("state")
            for a in accounts
        ):
            page_quality = _attach_quality(c, accounts, scores=cached_quality)
            cached_review = summary_cache.get("review") or {}
            for a in accounts:
                info = cached_review.get(a["aid"])
                if info is None:
                    a.setdefault("review_flag", False)
                    a.setdefault("review_reasons", [])
                    a.setdefault("degraded_reason", None)
                    a.setdefault("recovery_guidance", None)
                    a.setdefault("degraded_guidance", None)
                    continue
                a["review_flag"] = bool(info.get("review_flag"))
                a["review_reasons"] = list(info.get("review_reasons") or [])
                a["degraded_reason"] = info.get("degraded_reason")
                a["recovery_guidance"] = info.get("recovery_guidance")
                a["degraded_guidance"] = info.get("recovery_guidance")
                if info.get("review_detail") is not None:
                    a["review_detail"] = info["review_detail"]
                quality_payload = a.get("quality")
                if isinstance(quality_payload, dict):
                    try:
                        from .hosting import quality as hosting_quality
                        quality_payload["explanation"] = (
                            hosting_quality.explain_quality_payload(
                                quality_payload,
                                degraded_reason=a.get("degraded_reason"),
                            )
                        )
                    except Exception:
                        pass
        else:
            page_quality = _attach_quality(c, accounts)
            _attach_review_flags(c, accounts, quality_map=page_quality)
        badges={}
        for gid,name,visibility,factor,app_id in c.execute("""SELECT g.id,g.name,g.visibility,g.price_factor,a.app
                FROM account_groups g JOIN account_group_members m ON m.group_id=g.id
                JOIN accounts a ON a.id=m.account_id WHERE m.enabled=1 AND g.id IN (SELECT group_id FROM account_group_members WHERE account_id IN (SELECT id FROM host_page)) ORDER BY m.priority DESC,m.weight DESC,a.id"""):
            badge=badges.setdefault(name,dict(visibility=visibility,factor=factor,apps={}))
            badge["apps"][app_id]=history.app_info(app_id)
        for a in accounts:
            a["badges"]={}
            for label in a["groups"]:
                b=badges.get(label.removesuffix("（停用）"))
                if b:
                    a["badges"][label]=dict(b,apps=list(b["apps"].values()))
        usage_source = "gateway_usage_logs"
        known = "json_extract(price_snapshot,'$.meter.known')"
        if getattr(c, "postgres", False):
            usage_source += " JOIN odai_log_index ON log_id=gateway_usage_logs.id"
            known = "odai_log_index.known"
        for r in c.execute(f"""SELECT account_id,count(*) calls,
                coalesce(sum(prompt_tokens+completion_tokens),0) tokens,
                coalesce(sum(prompt_tokens),0) inputs,
                coalesce(sum(cache_write_tokens),0) writes,
                coalesce(sum(cache_read_tokens),0) cached,
                coalesce(round(sum(cost_od),8),0) revenue,
                round(sum(CASE WHEN {known}=1 THEN profit_od END),8) profit
                FROM {usage_source} WHERE created_at>=? AND account_id IN (SELECT id FROM host_page) GROUP BY account_id""",(today_prefix,)):
            if r[0] in visible:
                visible[r[0]].update(dict(r))
        for r in c.execute("""SELECT aid, coalesce(round(sum(commission),8),0) commission
                FROM hosting_requests WHERE log_id IS NOT NULL AND created_at>=? AND aid IN (SELECT id FROM host_page) GROUP BY aid""",(today_prefix,)):
            if r[0] in visible:
                visible[r[0]]["commission"]=r[1]
        if user["role"]!="superadmin":
            for a in accounts:
                a.pop("commission",None)
                a.pop("profit",None)
        if manage:
            owners=[dict(r) for r in c.execute("""SELECT u.id,u.username,u.avatar,count(*) count
                FROM hosting h JOIN users u ON u.id=h.owner WHERE h.aid NOT IN (SELECT aid FROM hosting_drafts) GROUP BY u.id ORDER BY count DESC, u.id""")]
            proxy_keys=set()
            for r in c.execute("SELECT profile FROM accounts WHERE id NOT IN (SELECT aid FROM hosting_drafts)"):
                proxy_keys.add(_proxy_filter_key(settings, db.parse_profile(r[0])))
            proxy_facets=[]
            if "__direct__" in proxy_keys:
                proxy_facets.append(dict(value="__direct__",label="直连",kind="direct"))
            for p in settings.get("proxies") or []:
                pid=p.get("id")
                if pid and (pid in proxy_keys or p.get("enabled",True)):
                    port=p.get("port")
                    region=p.get("region") or "节点"
                    proxy_facets.append(dict(value=pid,label=f"{region} :{port}" if port else region,region=region,port=port,note=p.get("note",""),kind="node"))
            if "__custom__" in proxy_keys:
                proxy_facets.append(dict(value="__custom__",label="独立代理",kind="custom"))
            if "__broken__" in proxy_keys:
                proxy_facets.append(dict(value="__broken__",label="代理不可用",kind="broken"))
            return dict(accounts=accounts,admin=True,totalRows=total,facets=dict(owners=owners,proxies=proxy_facets),summary=summary,queues=queues)

        eff_account = log_account or account
        model_icons = settings.get("model_icons") or {}
        live_group_apps = _group_apps_map(c)

        if user["role"]=="superadmin":
            base_from = """ FROM gateway_usage_logs l
                JOIN platform_ownership p ON p.aid=l.account_id
                LEFT JOIN users lu ON lu.id=l.user_id
                LEFT JOIN account_groups lg ON lg.id=l.group_id
                LEFT JOIN accounts la ON la.id=l.account_id """
            log_conds = ["p.owner=?"]
            log_args = [uid]
            if eff_account:
                log_conds.append("l.account_id=?")
                log_args.append(eff_account)
            if log_user:
                log_conds.append("coalesce(json_extract(l.archive_json,'$.username'),lu.username,'')=?")
                log_args.append(log_user)
            if log_group:
                log_conds.append("coalesce(json_extract(l.archive_json,'$.group_name'),lg.name,'')=?")
                log_args.append(log_group)
            if log_model:
                log_conds.append("l.model=?")
                log_args.append(log_model)
            if log_status:
                if log_status == "ok":
                    log_conds.append("l.status_code BETWEEN 200 AND 299")
                elif log_status == "err":
                    log_conds.append("(l.status_code IS NULL OR l.status_code>=400)")
                elif log_status.isdigit():
                    log_conds.append("l.status_code=?")
                    log_args.append(int(log_status))
            if log_from:
                log_conds.append("substr(l.created_at,1,10)>=?")
                log_args.append(log_from[:10])
            if log_to:
                log_conds.append("substr(l.created_at,1,10)<=?")
                log_args.append(log_to[:10])
            if log_q.strip():
                log_conds.append("""instr(lower(
                    coalesce(l.model,'')||' '||coalesce(l.native_model,'')||' '||
                    coalesce(json_extract(l.archive_json,'$.group_name'),lg.name,'')||' '||
                    coalesce(json_extract(l.archive_json,'$.account_name'),la.name,'')||' '||
                    coalesce(json_extract(l.archive_json,'$.username'),lu.username,'')||' #'||
                    coalesce(cast(l.account_id as text),'')||' '||coalesce(cast(l.status_code as text),'')
                ),lower(?))>0""")
                log_args.append(log_q.strip())
            log_where = base_from + " WHERE " + " AND ".join(log_conds)
            count,total=c.execute("SELECT count(*),coalesce(round(sum(l.cost_od),8),0)"+log_where,log_args).fetchone()
            logs=[]
            for r in c.execute("""SELECT l.id log_id,l.account_id aid,l.created_at,l.cost_od charge,l.model,l.native_model,
                    l.prompt_tokens,l.completion_tokens,l.status_code,l.latency_ms,l.cache_read_tokens,l.cache_write_tokens,l.ttft_ms,l.protocol,l.native_app,l.archive_json,json_extract(l.price_snapshot,'$.factor') factor,
                    json_extract(l.price_snapshot,'$.meter.receipt.raw') debit_raw,
                    json_extract(l.price_snapshot,'$.meter.receipt.unit') debit_unit,
                    json_extract(l.price_snapshot,'$.meter.credits') debit_credits,
                    lu.username _lu_username, lu.avatar _lu_avatar, lg.name _lg_name, la.name _la_name,
                    CASE WHEN json_extract(l.price_snapshot,'$.meter.known')=1 THEN l.profit_od END profit"""
                    +log_where+" ORDER BY l.id DESC LIMIT 25 OFFSET ?",log_args+[max(0,page-1)*25]):
                item=dict(r)
                archive=json.loads(item.pop("archive_json") or "{}")
                lu_u=item.pop("_lu_username")
                lu_a=item.pop("_lu_avatar")
                lg_n=item.pop("_lg_name")
                la_n=item.pop("_la_name")
                item.update({k:archive.get(k) for k in ("username","avatar","group_name","account_name","native_icon","group_apps","group_visibility","group_factor","model_icons","native_multiplier")})
                if not item.get("username") and lu_u:
                    item["username"]=lu_u
                if not item.get("avatar") and lu_a:
                    item["avatar"]=lu_a
                if not item.get("group_name") and lg_n:
                    item["group_name"]=lg_n
                if not item.get("account_name") and la_n:
                    item["account_name"]=la_n
                if not item.get("group_apps") and item.get("group_name"):
                    item["group_apps"]=live_group_apps.get(item["group_name"], [])
                item["group_factor"]=item.pop("factor") or item.get("group_factor")
                logs.append(item)
            acct_map = {}
            for a in accounts:
                info = history.app_info(a["app"])
                acct_map[a["aid"]] = dict(aid=a["aid"], name=a["name"], app=a["app"], icon=info.get("icon"), short=info.get("short") or a["app"])
            for r in c.execute("""SELECT l.account_id aid, max(l.id) last_id,
                    max(la.name) live_name, max(la.app) live_app, max(l.native_app) native_app
                FROM gateway_usage_logs l JOIN platform_ownership p ON p.aid=l.account_id LEFT JOIN accounts la ON la.id=l.account_id
                WHERE p.owner=? GROUP BY l.account_id ORDER BY last_id DESC""", (uid,)):
                aid_val = r["aid"]
                if aid_val and aid_val not in acct_map:
                    name_val = r["live_name"]
                    app_val = r["live_app"] or r["native_app"] or ""
                    if not name_val and r["last_id"]:
                        arch_row = c.execute("SELECT archive_json FROM gateway_usage_logs WHERE id=?", (r["last_id"],)).fetchone()
                        if arch_row and arch_row[0]:
                            try:
                                name_val = json.loads(arch_row[0]).get("account_name")
                            except Exception:
                                name_val = None
                    info = history.app_info(app_val) if app_val else {}
                    acct_map[aid_val] = dict(aid=aid_val, name=name_val or f"#{aid_val}", app=app_val, icon=info.get("icon"), short=info.get("short") or app_val)
            user_buckets = {}
            for r in c.execute("""SELECT l.user_id, count(*) cnt, max(l.id) last_id, lu.username, lu.avatar
                FROM gateway_usage_logs l JOIN platform_ownership p ON p.aid=l.account_id LEFT JOIN users lu ON lu.id=l.user_id
                WHERE p.owner=? GROUP BY l.user_id, lu.username, lu.avatar ORDER BY cnt DESC""", (uid,)):
                uname = r["username"]
                uavatar = r["avatar"] or ""
                if not uname and r["last_id"]:
                    arch_row = c.execute("SELECT archive_json FROM gateway_usage_logs WHERE id=?", (r["last_id"],)).fetchone()
                    if arch_row and arch_row[0]:
                        try:
                            arch = json.loads(arch_row[0])
                            uname = arch.get("username")
                            uavatar = uavatar or arch.get("avatar") or ""
                        except Exception:
                            pass
                if uname:
                    prev = user_buckets.get(uname)
                    if prev:
                        prev["cnt"] += r["cnt"]
                        if not prev["avatar"] and uavatar:
                            prev["avatar"] = uavatar
                    else:
                        user_buckets[uname] = dict(username=uname, avatar=uavatar, cnt=r["cnt"])
            user_facets = [
                dict(username=v["username"], avatar=v["avatar"])
                for v in sorted(user_buckets.values(), key=lambda x: (-x["cnt"], x["username"]))
            ]
            group_buckets = {}
            for r in c.execute("""SELECT l.group_id, count(*) cnt, max(l.id) last_id, lg.name live_name
                FROM gateway_usage_logs l JOIN platform_ownership p ON p.aid=l.account_id LEFT JOIN account_groups lg ON lg.id=l.group_id
                WHERE p.owner=? GROUP BY l.group_id, lg.name ORDER BY cnt DESC""", (uid,)):
                gname = r["live_name"]
                gapps = live_group_apps.get(gname, []) if gname else []
                if not gname and r["last_id"]:
                    arch_row = c.execute("SELECT archive_json FROM gateway_usage_logs WHERE id=?", (r["last_id"],)).fetchone()
                    if arch_row and arch_row[0]:
                        try:
                            arch = json.loads(arch_row[0])
                            gname = arch.get("group_name")
                            gapps = arch.get("group_apps") or (live_group_apps.get(gname, []) if gname else [])
                        except Exception:
                            pass
                if gname:
                    prev = group_buckets.get(gname)
                    if prev:
                        prev["cnt"] += r["cnt"]
                        if not prev["apps"] and gapps:
                            prev["apps"] = gapps
                    else:
                        group_buckets[gname] = dict(name=gname, apps=gapps or [], cnt=r["cnt"])
            group_facets = [
                dict(name=v["name"], apps=v["apps"])
                for v in sorted(group_buckets.values(), key=lambda x: (-x["cnt"], x["name"]))
            ]
            model_facets = []
            for r in c.execute("""SELECT l.model, max(l.native_app) app, count(*) cnt
                FROM gateway_usage_logs l JOIN platform_ownership p ON p.aid=l.account_id
                WHERE p.owner=? AND l.model IS NOT NULL AND l.model!=''
                GROUP BY l.model ORDER BY cnt DESC, l.model""", (uid,)):
                info = history.app_info(r[1]) if r[1] else {}
                model_facets.append(dict(model=r[0], app=r[1] or "", icon=info.get("icon") or "/static/icons/odai-logo.png"))
            status_facets = [
                r[0] for r in c.execute("""SELECT DISTINCT l.status_code
                    FROM gateway_usage_logs l JOIN platform_ownership p ON p.aid=l.account_id
                    WHERE p.owner=? AND l.status_code IS NOT NULL ORDER BY l.status_code""", (uid,))
            ]
            log_facets = dict(
                accounts=list(acct_map.values()),
                users=user_facets,
                groups=group_facets,
                models=model_facets,
                statuses=status_facets,
                model_icons=model_icons,
            )
            return dict(accounts=accounts,admin=True,logs=logs,count=count,total=total,decisions=[],log_facets=log_facets,summary=summary,queues=queues)

        host_from = " FROM hosting_requests x LEFT JOIN gateway_usage_logs l ON l.id=x.log_id "
        h_conds = ["x.owner=?", "x.log_id IS NOT NULL"]
        h_args = [uid]
        if eff_account:
            h_conds.append("x.aid=?")
            h_args.append(eff_account)
        if log_user:
            h_conds.append("coalesce(json_extract(x.detail,'$.username'),'')=?")
            h_args.append(log_user)
        if log_group:
            h_conds.append("coalesce(json_extract(x.detail,'$.group_name'),'')=?")
            h_args.append(log_group)
        if log_model:
            h_conds.append("l.model=?")
            h_args.append(log_model)
        if log_status:
            if log_status == "ok":
                h_conds.append("l.status_code BETWEEN 200 AND 299")
            elif log_status == "err":
                h_conds.append("(l.status_code IS NULL OR l.status_code>=400)")
            elif log_status.isdigit():
                h_conds.append("l.status_code=?")
                h_args.append(int(log_status))
        if log_from:
            h_conds.append("substr(x.created_at,1,10)>=?")
            h_args.append(log_from[:10])
        if log_to:
            h_conds.append("substr(x.created_at,1,10)<=?")
            h_args.append(log_to[:10])
        if log_q.strip():
            h_conds.append("""instr(lower(
                coalesce(l.model,'')||' '||coalesce(l.native_model,'')||' '||
                coalesce(json_extract(x.detail,'$.group_name'),'')||' '||
                coalesce(json_extract(x.detail,'$.account_name'),'')||' '||
                coalesce(json_extract(x.detail,'$.username'),'')||' #'||
                coalesce(cast(x.aid as text),'')||' '||coalesce(cast(l.status_code as text),'')
            ),lower(?))>0""")
            h_args.append(log_q.strip())
        h_where = host_from + " WHERE " + " AND ".join(h_conds)
        count,total=c.execute("SELECT count(*),coalesce(round(sum(x.income),8),0)"+h_where,h_args).fetchone()
        logs=[]
        for r in c.execute("""SELECT x.log_id,x.aid,x.created_at,x.charge,x.commission,x.income,x.detail,l.model,l.native_model,
            l.prompt_tokens,l.completion_tokens,l.status_code,l.latency_ms,l.cache_read_tokens,l.ttft_ms,l.cache_write_tokens,l.protocol,l.native_app,
            l.archive_json,json_extract(l.price_snapshot,'$.factor') factor,
                    json_extract(l.price_snapshot,'$.meter.receipt.raw') debit_raw,
                    json_extract(l.price_snapshot,'$.meter.receipt.unit') debit_unit,
                    json_extract(l.price_snapshot,'$.meter.credits') debit_credits"""
            +h_where+" ORDER BY x.log_id DESC LIMIT 25 OFFSET ?",h_args+[max(0,page-1)*25]):
            item=dict(r)
            item.update(json.loads(item.pop("detail") or "{}"))
            snapshot=json.loads(item.pop("archive_json") or "{}")
            for name in ("group_apps","group_visibility","model_icons","group_factor"):
                item[name]=snapshot.get(name)
            if not item.get("group_apps") and item.get("group_name"):
                item["group_apps"]=live_group_apps.get(item["group_name"], [])
            item["group_factor"]=item.pop("factor") or item.get("group_factor")
            logs.append(item)
        acct_map = {}
        for a in accounts:
            info = history.app_info(a["app"])
            acct_map[a["aid"]] = dict(aid=a["aid"], name=a["name"], app=a["app"], icon=info.get("icon"), short=info.get("short") or a["app"])
        for r in c.execute("""SELECT x.aid,
                coalesce(max(json_extract(x.detail,'$.account_name')), '#'||x.aid) name,
                coalesce(max(l.native_app), '') app,
                max(json_extract(x.detail,'$.native_icon')) icon
            FROM hosting_requests x LEFT JOIN gateway_usage_logs l ON l.id=x.log_id
            WHERE x.owner=? AND x.log_id IS NOT NULL GROUP BY x.aid ORDER BY max(x.log_id) DESC""", (uid,)):
            if r[0] and r[0] not in acct_map:
                info = history.app_info(r[2]) if r[2] else {}
                acct_map[r[0]] = dict(aid=r[0], name=r[1], app=r[2], icon=r[3] or info.get("icon"), short=info.get("short") or r[2])
        user_facets = [
            dict(username=r[0], avatar=r[1] or "")
            for r in c.execute("""SELECT json_extract(x.detail,'$.username') uname,
                    coalesce(max(json_extract(x.detail,'$.avatar')), '') avatar
                FROM hosting_requests x WHERE x.owner=? AND x.log_id IS NOT NULL AND json_extract(x.detail,'$.username') IS NOT NULL
                GROUP BY uname ORDER BY count(*) DESC, uname""", (uid,))
            if r[0]
        ]
        group_facets = []
        for r in c.execute("""SELECT json_extract(x.detail,'$.group_name') gname,
                max(json_extract(l.archive_json,'$.group_apps')) gapps
            FROM hosting_requests x LEFT JOIN gateway_usage_logs l ON l.id=x.log_id
            WHERE x.owner=? AND x.log_id IS NOT NULL AND json_extract(x.detail,'$.group_name') IS NOT NULL
            GROUP BY gname ORDER BY count(*) DESC, gname""", (uid,)):
            if r[0]:
                apps_list = []
                if r[1]:
                    try:
                        apps_list = json.loads(r[1]) if isinstance(r[1], str) else r[1]
                    except Exception:
                        apps_list = []
                if not apps_list:
                    apps_list = live_group_apps.get(r[0], [])
                group_facets.append(dict(name=r[0], apps=apps_list or []))
        model_facets = []
        for r in c.execute("""SELECT l.model, max(l.native_app) app, max(json_extract(x.detail,'$.native_icon')) icon
            FROM hosting_requests x LEFT JOIN gateway_usage_logs l ON l.id=x.log_id
            WHERE x.owner=? AND x.log_id IS NOT NULL AND l.model IS NOT NULL AND l.model!=''
            GROUP BY l.model ORDER BY count(*) DESC, l.model""", (uid,)):
            info = history.app_info(r[1]) if r[1] else {}
            model_facets.append(dict(model=r[0], app=r[1] or "", icon=r[2] or info.get("icon") or "/static/icons/odai-logo.png"))
        status_facets = [
            r[0] for r in c.execute("""SELECT DISTINCT l.status_code
                FROM hosting_requests x LEFT JOIN gateway_usage_logs l ON l.id=x.log_id
                WHERE x.owner=? AND x.log_id IS NOT NULL AND l.status_code IS NOT NULL ORDER BY l.status_code""", (uid,))
        ]
        log_facets = dict(
            accounts=list(acct_map.values()),
            users=user_facets,
            groups=group_facets,
            models=model_facets,
            statuses=status_facets,
            model_icons=model_icons,
        )
        decisions=[dict(r) for r in c.execute("SELECT * FROM hosting_decisions WHERE uid=? ORDER BY rowid DESC LIMIT 10",(uid,))]
        return dict(accounts=accounts,own=bool(own and own[0]),logs=logs,count=count,total=total,decisions=decisions,log_facets=log_facets,summary=summary,queues=queues)


@router.get("/{aid}/runs")
def runs(aid:int,user=Depends(read)):
    with db.db() as c:
        if not c.execute("SELECT 1 FROM hosting WHERE owner=? AND aid=? AND shared=1",(user["id"],aid)).fetchone():
            raise HTTPException(404,"账户不存在")
    return [{k:r.get(k) for k in ("id","kind","result","status","created_at","started_at","model","ok","duration_ms")} for r in db.list_runs(aid,60)]


@router.post("/{aid}/quota")
def owner_quota(aid:int,refresh:bool=False,user=Depends(read)):
    from .main import api_balance
    with db.db() as c:
        row = c.execute("""SELECT a.app,a.name,h.* FROM hosting h JOIN accounts a ON h.aid=a.id
                           WHERE h.aid=? AND h.owner=? AND h.shared=1""",(aid,user["id"])).fetchone()
        if not row:
            raise HTTPException(404,"托管账户不存在")
    # No database lock while contacting the provider. Reuse the account's proxy policy.
    result = api_balance(aid,refresh=refresh)
    quota = quota_info(result.get("values") or {},row["app"])
    if quota["kind"] == "unknown" and result.get("warning"):
        raise HTTPException(503,result["warning"])
    with db.db() as c:
        c.execute("UPDATE hosting_drafts SET quota=? WHERE aid=?",
                  (json.dumps(dict(quota,ts=time.time())),aid))
        from .hosting.policy import app_policy
        fee=app_policy(policy(c),row["app"])["fee"]
    return dict(quota=quota,fee=fee,limits={k:row[k] for k in ("percent","total","calls","tokens","images")})


def save_limits(c, row, body, user, submit):
    aid = row["id"]
    draft = c.execute("SELECT quota FROM hosting_drafts WHERE aid=?",(aid,)).fetchone()
    if bool(draft) != submit:
        raise HTTPException(409,"申请状态已更新，请刷新")
    current = c.execute("SELECT * FROM hosting WHERE aid=?",(aid,)).fetchone()
    percent=body.get("percent")
    daily=[body.get(k,current[k]) for k in ("calls","tokens","images")]
    if (type(percent) not in (int,float) or not 0 <= percent <= 100
            or any(type(v)!=int or not 0<=v<=1e15 for v in daily)):
        raise HTTPException(422,"共享限额无效")
    total=current["total"]
    if submit:
        if user["id"]!=row["owner"] or row["pending_by"]!=user["id"]:
            raise HTTPException(403,"仅账户本人可提交申请")
        _check_reject_cooldown(c,aid)
        validate(c,user["id"],row["app"],existing=aid)
        from .hosting.policy import app_policy
        try:
            app=row["app"]
        except (KeyError, IndexError, TypeError):
            app=_account_app(c,aid)
        effective_fee=app_policy(policy(c),app)["fee"] if app else policy(c)["fee"]
        if body.get("fee")!=effective_fee:
            raise HTTPException(409,"手续费已更新，请刷新后重新确认")
        quota = json.loads(draft["quota"] or "{}")
        if time.time()-quota.get("ts",0)>600:
            raise HTTPException(409,"请重新读取账户额度")
        if 0<percent<100 and (quota["kind"]=="unknown" or quota.get("amount")==0):
            raise HTTPException(422,"当前无法按比例共享，请重新读取额度")
        total=quota.get("amount")
        c.execute("DELETE FROM hosting_drafts WHERE aid=?",(aid,))
    c.execute("UPDATE hosting SET percent=?,total=?,calls=?,tokens=?,images=? WHERE aid=?",
              (percent,total,*daily,aid))
    if not submit:
        _sync_limits(c, aid, percent)
    if submit:
        existing_account = _new_account(c, aid)
        already_pending = existing_account is not None and existing_account["state"] == "pending"
        if not _sync_submission(c, aid, row["owner"], percent, quota) and db._has_review_table(c):
            raise HTTPException(409, "托管申请状态未能同步，请重新提交")
        precheck_result = None
        try:
            from .hosting import precheck as hosting_precheck
            precheck_result = hosting_precheck.run_precheck(
                c, aid, quota=quota, policy=policy(c)
            )
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "hosting precheck skipped: aid=%s: %s", aid, exc
            )
        auto_approved = False
        if (
            isinstance(precheck_result, dict)
            and precheck_result.get("passed")
            and _auto_approve_enabled(c, row["app"])
        ):
            auto_approved = _attempt_auto_approve(
                c, row, aid, notify=not already_pending
            )
        if auto_approved:
            if not already_pending:
                notice_events.emit_admins(
                    c, "hosting", "托管申请已自动通过",
                    f'{user["username"]} 提交的 {row["app"]} 账户 #{aid} 预检全部通过，已自动审核通过并启用。',
                )
        else:
            body = f'{user["username"]} 提交了 {row["app"]} 账户 #{aid}，请前往账户管理审核。'
            if isinstance(precheck_result, dict) and not precheck_result.get("passed"):
                checks = precheck_result.get("checks") or {}
                failed = [
                    name for name in ("identity", "credential", "proxy", "balance")
                    if not (isinstance(checks.get(name), dict) and checks[name].get("passed"))
                ]
                if failed:
                    body += " 预检未通过项：" + "、".join(failed) + "。"
            if not already_pending:
                notice_events.emit_admins(c, "hosting", "新的托管申请", body)


@router.post("/action")
def change(body:dict,user=Depends(read)):
    action=body.get("action")
    ids=body.get("ids",[])
    if not isinstance(ids,list) or any(type(i)!=int for i in ids):
        raise HTTPException(422,"账户选择无效")
    if action=="submit" and len(ids)!=1:
        raise HTTPException(422,"请选择一个托管账户")
    if action not in ("own","pause","resume","limits","withdraw","submit","reopen"):
        admin(user)
    if action!="own" and not ids:
        raise HTTPException(422,"请选择托管账户")
    reason=None
    if action=="reject":
        raw=body.get("reason")
        if not isinstance(raw,str) or not 1<=len(raw.strip())<=500:
            raise HTTPException(422,"请填写驳回理由")
        reason=raw.strip()
    with db.db() as c:
        c.execute("BEGIN IMMEDIATE")
        if getattr(c, "postgres", False):
            db.pg.lock_scope(c, ("user", int(user["id"])), *(("host", a) for a in ids))
        if action=="own":
            allowed=body.get("allowed") is True
            c.execute("INSERT INTO hosting_self VALUES(?,?) ON CONFLICT(uid) DO UPDATE SET allowed=excluded.allowed",(user["id"],int(allowed)))
            _sync_allow_self_use(c,user["id"],allowed)
            return {"ok":True}
        removed=[]
        invalidated=[]
        if action == "group" or (user["role"] == "superadmin" and action == "limits"):
            blocked = set(ids) - db.group_assignable_ids(c, ids)
            if blocked:
                raise HTTPException(409, f"账户 #{min(blocked)} 未通过审核或已撤回")
        for aid in sorted(set(ids)):
            source=" LEFT JOIN hosting h ON a.id=h.aid " if action in ("approve","reject") else " JOIN hosting h ON a.id=h.aid "
            r=c.execute("SELECT a.*,h.shared,h.owner FROM accounts a"+source+"WHERE a.id=?",(aid,)).fetchone()
            if not r or (user["role"]!="superadmin" and (r["owner"]!=user["id"] or not r["shared"])):
                raise HTTPException(403,"无权管理此账户")
            if (user["role"] != "superadmin" and action in ("pause","resume","limits")
                    and aid not in db.group_assignable_ids(c, [aid])):
                raise HTTPException(409,"账户未通过审核或已撤回")
            if action in ("approve","reject"):
                if not r["pending_by"]:
                    raise HTTPException(409,"请只选择待审核账户")
                apply_review_decision(c,r,user,action=="approve",reason)
            elif action in ("pause","resume"):
                field="stopped" if user["role"]=="superadmin" else "paused"
                target=int(action=="pause")
                previous=c.execute(f"SELECT {field} FROM hosting WHERE aid=?",(aid,)).fetchone()
                changed = previous is None or int(previous[0] or 0) != target
                c.execute(f"UPDATE hosting SET {field}=? WHERE aid=?",(target,aid))
                if user["role"]!="superadmin":
                    if changed:
                        _require_transition(c,aid,"paused" if action=="pause" else "active",user["id"],"owner")
                elif changed and r["shared"] and r["owner"] is not None:
                    if action=="pause":
                        notice_events.emit(
                            c,r["owner"],"hosting",f"托管账号 #{aid} 已暂停",
                            f'管理员已暂停您的托管账号 #{aid}，暂停期间不会分配新的共享请求。',
                        )
                    else:
                        notice_events.emit(
                            c,r["owner"],"hosting",f"托管账号 #{aid} 已恢复",
                            f'管理员已解除账号 #{aid} 的管理停用，托管申请与共享设置保持不变。',
                        )
            elif action=="reopen":
                hosting=c.execute("SELECT * FROM hosting WHERE aid=?",(aid,)).fetchone()
                if not hosting or not hosting["shared"]:
                    raise HTTPException(409,"仅托管的账户可重新提交")
                if hosting["stopped"]:
                    raise HTTPException(409,"账户已被管理停用，无法重新提交")
                if r["pending_by"] is not None or c.execute(
                    "SELECT 1 FROM hosting_drafts WHERE aid=?",(aid,)
                ).fetchone():
                    raise HTTPException(409,"账户已在申请流程中，请刷新")
                if hosting["percent"]!=0:
                    raise HTTPException(409,"仅已撤回或已驳回的账户可重新提交")
                account=_new_account(c,aid)
                if account is not None and account["state"] not in ("rejected","withdrawn"):
                    raise HTTPException(409,"当前账户状态不支持重新提交")
                _check_reject_cooldown(c,aid)
                validate(c, r["owner"], r["app"], existing=aid)
                c.execute("INSERT INTO hosting_drafts(aid) VALUES(?)",(aid,))
                c.execute("UPDATE accounts SET pending_by=? WHERE id=?",(r["owner"],aid))
                c.execute("UPDATE hosting SET paused=0 WHERE aid=?",(aid,))
                if account is not None:
                    _require_transition(c,aid,"draft",r["owner"],"owner")
            elif action=="withdraw":
                if not r["shared"]:
                    raise HTTPException(409, "自营账户不能撤回托管")
                actor_role="owner" if str(r["owner"])==str(user["id"]) else "admin"
                _require_transition(c,aid,"withdrawn",user["id"],actor_role)
                c.execute("UPDATE accounts SET pending_by=NULL WHERE id=?",(aid,))
                c.execute("UPDATE hosting SET shared=1,percent=0,paused=1 WHERE aid=?",(aid,))
                c.execute("DELETE FROM account_group_members WHERE account_id=?",(aid,))
                c.execute("DELETE FROM hosting_drafts WHERE aid=?",(aid,))
                invalidated.append(aid)
            elif action=="delete":
                c.execute("DELETE FROM accounts WHERE id=?",(aid,))
            elif action=="group":
                if r["pending_by"] or not c.execute("SELECT 1 FROM account_groups WHERE id=? AND enabled=1",(body.get("gid"),)).fetchone():
                    raise HTTPException(409,"请先通过审核并选择有效分组")
                c.execute("INSERT OR IGNORE INTO account_group_members(group_id,account_id) VALUES(?,?)",(body["gid"],aid))
            elif action in ("limits","submit") and r["shared"]:
                save_limits(c,r,body,user,action=="submit")
            else:
                raise HTTPException(422,"操作无效")
            if action=="delete":
                removed.append(aid)
            if action not in ("approve","reject"):
                db.review_log(c,user,action,aid,r["name"],r["app"],r["owner"])
    if removed or invalidated:
        from . import chat
        for aid in removed:
            chat.invalidate_models(aid)
            db.prune_test_images(aid)
        for aid in invalidated:
            if aid not in removed:
                chat.invalidate_models(aid)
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
            if mode != "remove":
                blocked = ids - db.group_assignable_ids(c, ids, lock=True)
                if blocked:
                    raise HTTPException(409, f"账户 #{min(blocked)} 尚未审核或已撤回，不能分配分组")
            if mode not in ("add","remove","replace") or not groups or not isinstance(groups,list) or any(type(g)!=int for g in groups):
                raise HTTPException(422,"请选择分组和操作")
            valid={r[0] for r in c.execute("SELECT id FROM account_groups WHERE enabled=1 OR ?=1",(mode=="remove",))}
            if set(groups)-valid:
                raise HTTPException(409,"分组不存在或已停用")
        elif kind not in ("test","image","checkin") or mode not in ("inherit","custom","enable","disable"):
            raise HTTPException(422,"不支持的修改操作")
        for aid in sorted(ids):
            r=c.execute("SELECT a.*,h.owner FROM accounts a JOIN hosting h ON h.aid=a.id WHERE a.id=?",(aid,)).fetchone()
            if not r:
                raise HTTPException(409,f"账户 #{aid} 已删除，请刷新")
            profile=db.parse_profile(r["profile"])
            if kind=="proxy":
                profile.pop("proxy_mode",None)
                profile.pop("proxy_url",None)
                profile["proxy_id"]=pid
                c.execute("UPDATE accounts SET profile=?,updated_at=? WHERE id=?",(db.dump_profile(profile),db.now_str(),aid))
            elif kind=="groups":
                current={x[0] for x in c.execute("SELECT group_id FROM account_group_members WHERE account_id=?",(aid,))}
                target=set(groups)
                remove=current-target if mode=="replace" else current&target if mode=="remove" else set()
                c.executemany("DELETE FROM account_group_members WHERE account_id=? AND group_id=?",[(aid,g) for g in remove])
                if mode!="remove":
                    c.executemany("INSERT INTO account_group_members(account_id,group_id) VALUES(?,?)",[(aid,g) for g in target-current])
            else:
                if ((kind=="image" and (r["app"]!=db.OPENAI_APP or profile.get("official_auth_mode")!="chatgpt_oauth"))
                    or (kind=="checkin" and not providers.relay_has_session(r["app"],db.parse_credential(r["credential"])))):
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


@router.post("/ledger/{ledger_id}/refund")
def refund_ledger(ledger_id:int,body:dict,user=Depends(read)):
    admin(user)
    raw=body.get("reason")
    if not isinstance(raw,str) or not 1<=len(raw.strip())<=500:
        raise HTTPException(422,"请填写冲正理由")
    reason=raw.strip()
    from .hosting import ledger as hosting_ledger
    try:
        with db.db() as c:
            scopes = [("hosting_mature", 0)]
            if getattr(c, "postgres", False):
                owner_row = c.execute("SELECT owner FROM hosting_ledger WHERE id=?", (ledger_id,)).fetchone()
                if owner_row and owner_row[0] is not None:
                    scopes.append(("user", int(owner_row[0])))
            db.pg.lock_scope(c, *scopes)
            result=hosting_ledger.refund_earn(
                c,ledger_id=ledger_id,actor=user,reason=reason
            )
    except hosting_ledger.HostingLedgerNotFound as exc:
        raise HTTPException(404,str(exc)) from None
    except hosting_ledger.HostingLedgerError as exc:
        raise HTTPException(409,str(exc)) from None
    from . import platform_db
    state_label="已冲正" if result["already_refunded"] else "冲正"
    platform_db.log_audit(
        user_id=user["id"],
        username=user["username"],
        category="mutate",
        action="hosting_ledger_refund",
        target_type="hosting_ledger",
        target_id=result["ledger_id"],
        target_name=f"usage_log:{result['usage_log_id']}",
        summary=f"{state_label}托管收益 #{result['ledger_id']}（{result['refunded_od']:.8f} OD）：{reason}",
        details={
            "ledger_id":result["ledger_id"],
            "refund_id":result["refund_id"],
            "usage_log_id":result["usage_log_id"],
            "aid":result["aid"],
            "owner":result["owner"],
            "original_state":result["original_state"],
            "refund_state":result["refund_state"],
            "refunded_od":result["refunded_od"],
            "income_od":result["income_od"],
            "fee_od":result["fee_od"],
            "charge_od":result["charge_od"],
            "balance_before":result["balance_before"],
            "balance_after":result["balance_after"],
            "reason":reason,
            "already_refunded":result["already_refunded"],
        },
    )
    return dict(result,ok=True)
