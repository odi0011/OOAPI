"""平台工程化数据层：统一审计日志、OD币余额与兑换码系统、账户级计费配置与分组统一计价。"""

from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import threading
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from . import history
from . import db, model_registry as registry

_SIX = Decimal("0.000001")
_EIGHT = Decimal("0.00000001")

VALID_AUDIT_CATEGORIES = ("auth", "usage", "access", "redeem", "mutate")
VALID_BILLING_MODES = ("standard", "cost")

DEFAULT_ACCOUNT_BILLING = {"mode": "unconfigured"}
log = logging.getLogger(__name__)


def _d(val: Any, default: str = "0") -> Decimal:
    if val is None or val == "" or isinstance(val, bool):
        return Decimal(default)
    try:
        d = Decimal(str(val))
        return d if d.is_finite() else Decimal(default)
    except Exception:
        return Decimal(default)


def _r6(val: Decimal) -> float:
    return float(val.quantize(_SIX, rounding=ROUND_HALF_UP))


def _r8(val: Decimal) -> float:
    return float(val.quantize(_EIGHT, rounding=ROUND_HALF_UP))


def init_platform_tables(conn: sqlite3.Connection) -> None:
    if getattr(conn, "postgres", False):
        return
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS audit_logs (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id      INTEGER,
            username     TEXT    NOT NULL DEFAULT '',
            category     TEXT    NOT NULL DEFAULT 'access',
            action       TEXT    NOT NULL DEFAULT '',
            target_type  TEXT    NOT NULL DEFAULT '',
            target_id    TEXT    NOT NULL DEFAULT '',
            summary      TEXT    NOT NULL DEFAULT '',
            details_json TEXT    NOT NULL DEFAULT '{}',
            ip           TEXT    NOT NULL DEFAULT '',
            created_at   TEXT    NOT NULL,
            archive_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_audit_logs_time ON audit_logs(id DESC);
        CREATE INDEX IF NOT EXISTS idx_audit_logs_user ON audit_logs(user_id, id DESC);
        CREATE INDEX IF NOT EXISTS idx_audit_logs_cat  ON audit_logs(category, id DESC);

        CREATE TABLE IF NOT EXISTS redeem_codes (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            code        TEXT    NOT NULL UNIQUE,
            code_hash   TEXT,
            name        TEXT    NOT NULL DEFAULT '',
            amount_od   REAL    NOT NULL DEFAULT 0,
            max_uses    INTEGER NOT NULL DEFAULT 1,
            used_count  INTEGER NOT NULL DEFAULT 0,
            expires_at  TEXT,
            enabled     INTEGER NOT NULL DEFAULT 1,
            note        TEXT    NOT NULL DEFAULT '',
            batch_label TEXT    NOT NULL DEFAULT '',
            created_by  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at  TEXT    NOT NULL,
            updated_at  TEXT    NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_redeem_codes_enabled ON redeem_codes(enabled, id DESC);

        CREATE TABLE IF NOT EXISTS redeem_logs (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            code_id        INTEGER,
            code           TEXT    NOT NULL,
            user_id        INTEGER NOT NULL,
            username       TEXT    NOT NULL DEFAULT '',
            amount_od      REAL    NOT NULL DEFAULT 0,
            balance_before REAL    NOT NULL DEFAULT 0,
            balance_after  REAL    NOT NULL DEFAULT 0,
            ip             TEXT    NOT NULL DEFAULT '',
            created_at     TEXT    NOT NULL,
            archive_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_redeem_logs_user ON redeem_logs(user_id, id DESC);
        CREATE INDEX IF NOT EXISTS idx_redeem_logs_code ON redeem_logs(code_id, user_id);

        CREATE TABLE IF NOT EXISTS account_billing_configs (
            account_id   INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
            mode         TEXT    NOT NULL DEFAULT 'standard',
            config_json  TEXT    NOT NULL DEFAULT '{}',
            updated_at   TEXT    NOT NULL
        );

        CREATE TABLE IF NOT EXISTS cost_periods (
            account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            start TEXT NOT NULL, end TEXT NOT NULL, amount REAL NOT NULL,
            PRIMARY KEY(account_id,start)
        );

        CREATE TABLE IF NOT EXISTS group_unified_prices (
            group_id             INTEGER NOT NULL REFERENCES account_groups(id) ON DELETE CASCADE,
            model_id             TEXT    NOT NULL,
            enabled              INTEGER NOT NULL DEFAULT 1,
            sale_input_per_m     REAL    NOT NULL DEFAULT 0,
            sale_output_per_m    REAL    NOT NULL DEFAULT 0,
            sale_cache_read_per_m  REAL  NOT NULL DEFAULT 0,
            sale_cache_write_per_m REAL  NOT NULL DEFAULT 0,
            auto_computed        INTEGER NOT NULL DEFAULT 1,
            updated_at           TEXT    NOT NULL,
            PRIMARY KEY (group_id, model_id)
        );
        CREATE INDEX IF NOT EXISTS idx_group_unified_group ON group_unified_prices(group_id);
        """
    )
    redeem_cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(redeem_codes)")}
    if "code_hash" not in redeem_cols:
        conn.execute("ALTER TABLE redeem_codes ADD COLUMN code_hash TEXT")
    if "batch_label" not in redeem_cols:
        conn.execute(
            "ALTER TABLE redeem_codes ADD COLUMN batch_label TEXT NOT NULL DEFAULT ''"
        )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_redeem_codes_code_hash "
        "ON redeem_codes(code_hash)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_redeem_codes_batch "
        "ON redeem_codes(batch_label, id DESC)"
    )


_ready_paths: set[str] = set()
_ready_lock = threading.Lock()


def _ensure_read_tables(conn: sqlite3.Connection) -> None:
    key = str(db.DB_PATH)
    if key in _ready_paths:
        return
    with _ready_lock:
        if key in _ready_paths:
            return
        init_platform_tables(conn)
        _ready_paths.add(key)


def ensure_tables() -> None:
    if db.pg.configured():
        return
    with db.db() as conn:
        init_platform_tables(conn)
        # Retain old records, even if a previous version already recorded duplicates.
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='uq_redeem_once'").fetchone():
            duplicates = conn.execute("""SELECT 1 FROM redeem_logs WHERE code_id IS NOT NULL
                                         GROUP BY code_id, user_id HAVING COUNT(*) > 1 LIMIT 1""").fetchone()
            if not duplicates:
                conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_redeem_once ON redeem_logs(code_id,user_id)")
        # Consolidate legacy provider-specific public prices by latest update.
        rows = conn.execute("SELECT * FROM group_unified_prices ORDER BY updated_at, rowid").fetchall()
        keep = {}
        for row in rows:
            keep[(int(row['group_id']), registry.canonical(row['model_id']))] = row
        if any(registry.canonical(row['model_id']) != row['model_id'] for row in rows):
            for row in rows:
                conn.execute("DELETE FROM group_unified_prices WHERE group_id=? AND model_id=?",
                             (row['group_id'], row['model_id']))
            for (group_id, mid), row in keep.items():
                conn.execute("""INSERT INTO group_unified_prices(group_id,model_id,enabled,sale_input_per_m,
                    sale_output_per_m,sale_cache_read_per_m,sale_cache_write_per_m,auto_computed,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?)""", (group_id, mid, row['enabled'], row['sale_input_per_m'],
                    row['sale_output_per_m'], row['sale_cache_read_per_m'], row['sale_cache_write_per_m'],
                    row['auto_computed'], row['updated_at']))
        db.migrate_encrypt_secrets(conn)
    with _ready_lock:
        _ready_paths.add(str(db.DB_PATH))


# ---------------------------------------------------------------------------
# 统一审计日志
# ---------------------------------------------------------------------------


def log_audit(
    *,
    user_id: int | None,
    username: str = "",
    category: str = "access",
    action: str = "",
    target_type: str = "",
    target_id: Any = "",
    target_name: str = "",
    summary: str = "",
    details: dict[str, Any] | None = None,
    ip: str = "",
    transaction=None,
) -> int:
    cat = category if category in VALID_AUDIT_CATEGORIES else "access"
    now = db.now_str()
    try:
        from contextlib import nullcontext
        with (nullcontext(transaction) if transaction is not None else db.db()) as conn:
            if transaction is None:
                init_platform_tables(conn)
            frozen = history.audit(conn,user_id,target_type,target_id)
            if target_name:
                frozen["target_name"] = target_name
            cur = conn.execute(
                """
                INSERT INTO audit_logs(
                    user_id, username, category, action, target_type, target_id,
                    summary, details_json, ip, created_at, archive_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    user_id,
                    str(username or "")[:64],
                    cat,
                    str(action or "")[:64],
                    str(target_type or "")[:48],
                    str(target_id or "")[:64],
                    str(summary or "")[:300],
                    json.dumps(details or {}, ensure_ascii=False)[:4000],
                    str(ip or "")[:64],
                    now,history.encode(frozen),
                ),
            )
            return int(cur.lastrowid)
    except Exception:
        if transaction is not None:
            raise
        return 0


def list_audit_logs(
    *,
    user_id: int | None = None,
    category: str | None = None,
    q: str = "",
    limit: int = 100,
    is_superadmin: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if user_id is not None:
        clauses.append("user_id = ?")
        params.append(user_id)
    if category and category in VALID_AUDIT_CATEGORIES:
        clauses.append("category = ?")
        params.append(category)
    if q.strip():
        like = f"%{q.strip()}%"
        clauses.append("(username LIKE ? OR action LIKE ? OR summary LIKE ? OR target_id LIKE ?)")
        params.extend([like, like, like, like])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with db.db() as conn:
        _ensure_read_tables(conn)
        rows = conn.execute(
            f"SELECT * FROM audit_logs {where} ORDER BY id DESC LIMIT ?",
            [*params, max(1, min(500, limit))],
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            details = json.loads(r["details_json"] or "{}")
            if not isinstance(details, dict):
                details = {}
        except ValueError:
            details = {}
        if not is_superadmin:
            for secret_k in ("upstream_cost_od", "profit_od", "account_id", "account_name", "cost_price"):
                details.pop(secret_k, None)
        out.append(
            {
                "id": int(r["id"]),
                "user_id": r["user_id"],
                "username": r["username"],
                **(history.unpack(r) if is_superadmin else {}),
                "category": r["category"],
                "action": r["action"],
                "target_type": r["target_type"],
                "target_id": r["target_id"],
                "summary": r["summary"],
                "details": details,
                "ip": r["ip"] if is_superadmin else "",
                "created_at": r["created_at"],
            }
        )
    return out


# ---------------------------------------------------------------------------
# 用户 OD币余额
# ---------------------------------------------------------------------------


def user_totals(user_id: int) -> dict[str, Any]:
    """Lifetime totals include historical charges even after the key was deleted."""
    with db.db() as conn:
        row = conn.execute("""
            SELECT balance_od,
                   (SELECT COALESCE(SUM(amount_od), 0) FROM redeem_logs WHERE user_id = u.id) AS redeemed,
                   (SELECT COALESCE(SUM(cost_od), 0) FROM gateway_usage_logs WHERE user_id = u.id) AS spent,
                   (SELECT COUNT(*) FROM gateway_keys WHERE user_id = u.id) AS key_count
              FROM users u WHERE u.id = ?
        """, (user_id,)).fetchone()
    return {"balance_od": _r8(_d(row["balance_od"])), "total_redeemed_od": _r6(_d(row["redeemed"])),
            "total_spent_od": _r8(_d(row["spent"])), "key_count": row["key_count"]}


def get_user_balance(user_id: int) -> float:
    with db.db() as conn:
        row = conn.execute("SELECT balance_od FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            return 0.0
        return _r8(_d(row["balance_od"]))


def adjust_user_balance(
    user_id: int,
    delta_od: float,
    *,
    operator_id: int | None = None,
    operator_name: str = "",
    reason: str = "",
    ip: str = "",
) -> dict[str, Any]:
    if not db.pg.configured():
        ensure_tables()
    delta = _d(delta_od)
    if not Decimal('0.00000001') <= abs(delta) <= Decimal('1000000000'):
        raise ValueError("变动金额绝对值应在 0.00000001–1000000000 之间")
    now = db.now_str()
    with db.db() as conn:
        db.pg.lock_scope(conn, ("user", int(user_id)))
        row = conn.execute(
            "SELECT id, username, balance_od FROM users WHERE id = ?"
            + (" FOR UPDATE" if getattr(conn, "postgres", False) else ""), (user_id,)
        ).fetchone()
        if not row:
            raise ValueError("用户不存在")
        before = _d(row["balance_od"])
        after = before + delta
        if after < Decimal("0"):
            after = Decimal("0")
        from . import wallet_journal
        uname = row["username"]
        ref = log_audit(
            transaction=conn,
            user_id=operator_id or user_id,
            username=operator_name or uname,
            category="mutate",
            action="balance_adjust",
            target_type="user",
            target_id=user_id,
            summary=f"调整用户 {uname} OD币余额 {_r8(after - before):+}（{_r8(before)} → {_r8(after)}）"
            + (f"：{reason}" if reason else ""),
            details={"target_user": uname, "delta_od": _r8(after - before), "before_od": _r8(before), "after_od": _r8(after), "reason": reason},
            ip=ip,
        )
        wallet_journal.tag(conn, "adjustment", ref)
        conn.execute(
            "UPDATE users SET balance_od = ?, updated_at = ? WHERE id = ?",
            (_r8(after), now, user_id),
        )
    from . import wallet_hub
    wallet_hub.notify(user_id)
    return {"user_id": user_id, "username": uname, "balance_before": _r8(before), "balance_after": _r8(after)}


# ---------------------------------------------------------------------------
# OD币兑换码模块
# ---------------------------------------------------------------------------


def _redeem_code_hash(code: str) -> str:
    return db.redeem_code_hash(code)


def _decrypt_redeem_code(raw: Any) -> str:
    if not isinstance(raw, str):
        return str(raw or "")
    try:
        return db.decrypt_text(raw)
    except Exception as exc:
        db.log.warning("redeem code decrypt failed: %s", type(exc).__name__)
        return ""


def _mask_redeem_code(code: str) -> str:
    text = str(code or "")
    if len(text) <= 4:
        return "****"
    return text[:2] + "****" + text[-2:]


def _gen_redeem_code(prefix: str = "OD") -> str:
    p = "".join(ch for ch in (prefix or "OD").upper() if ch.isalnum())[:8] or "OD"
    segs = [secrets.token_hex(4).upper() for _ in range(4)]
    return f"{p}-{'-'.join(segs)}"


def create_redeem_codes(
    payload: dict[str, Any],
    *,
    created_by: int,
    creator_name: str = "",
    ip: str = "",
) -> list[dict[str, Any]]:
    name = str(payload.get("name") or "").strip()[:80]
    amount = _d(payload.get("amount_od"))
    if amount < Decimal('0.000001') or amount > Decimal("10000000"):
        raise ValueError("兑换面额应在 0.000001–10000000 OD币之间")
    max_uses = int(payload.get("max_uses") or 1)
    if max_uses < 1 or max_uses > 100000:
        raise ValueError("单码可用次数应在 1–100000 之间")
    count = int(payload.get("count") or 1)
    if count < 1 or count > 100:
        raise ValueError("单次批量生成数量应在 1–100 之间")
    custom_code = str(payload.get("code") or "").strip().upper()
    if custom_code and not re.fullmatch(r"[A-Z0-9_-]{12,48}", custom_code):
        raise ValueError("自定义兑换码需为 12–48 位字母、数字、横线或下划线")
    if custom_code and count > 1:
        raise ValueError("自定义兑换码时生成数量必须为 1")
    prefix = str(payload.get("prefix") or "OD").strip()
    expires_at = str(payload.get("expires_at") or "").strip()[:32] or None
    note = str(payload.get("note") or "").strip()[:200]
    batch_label = str(payload.get("batch_label") or "").strip()[:80]
    now = db.now_str()

    created: list[dict[str, Any]] = []
    with db.db() as conn:
        init_platform_tables(conn)
        for _ in range(count):
            code = custom_code or _gen_redeem_code(prefix)
            code_hash = _redeem_code_hash(code)
            code_hashes = db.redeem_code_hashes(code)
            marks = ",".join("?" for _ in code_hashes)
            if conn.execute(
                f"SELECT 1 FROM redeem_codes WHERE code_hash IN ({marks}) OR code = ? LIMIT 1",
                (*code_hashes, code),
            ).fetchone():
                raise ValueError(f"兑换码 {_mask_redeem_code(code)} 已存在")
            try:
                cur = conn.execute(
                    """
                    INSERT INTO redeem_codes(
                        code, code_hash, name, amount_od, max_uses, used_count, expires_at,
                        enabled, note, batch_label, created_by, created_at, updated_at
                    ) VALUES(?,?,?,?,?,0,?,1,?,?,?,?,?)
                    """,
                    (db.encrypt_text(code), code_hash,
                     name or f"{_r6(amount):g} OD币兑换码", _r6(amount), max_uses, expires_at,
                     note, batch_label, created_by, now, now),
                )
            except sqlite3.IntegrityError:
                raise ValueError(f"兑换码 {_mask_redeem_code(code)} 已存在") from None
            r = conn.execute("SELECT * FROM redeem_codes WHERE id = ?", (int(cur.lastrowid),)).fetchone()
            created.append(_serialize_redeem_code(r))

    log_audit(
        user_id=created_by,
        username=creator_name,
        category="redeem",
        action="redeem_code_create",
        target_type="redeem_code",
        target_id=created[0]["id"] if len(created) == 1 else f"batch:{len(created)}",
        summary=f"生成 {len(created)} 个兑换码（面额 {_r6(amount):g} OD币，单码可用 {max_uses} 次）"
        + (f" · 批次 {batch_label}" if batch_label else ""),
        details={"count": len(created), "amount_od": _r6(amount), "max_uses": max_uses,
                 "batch_label": batch_label},
        ip=ip,
    )
    return created


def _is_redeem_expired(row: sqlite3.Row, now: str) -> bool:
    expires_at = row["expires_at"]
    return bool(expires_at and now > str(expires_at))


def _redeem_code_status(row: sqlite3.Row, now: str) -> str:
    if int(row["used_count"] or 0) > 0:
        return "used"
    if _is_redeem_expired(row, now):
        return "expired"
    if not row["enabled"]:
        return "disabled"
    return "unused"


def _serialize_redeem_code(r: sqlite3.Row, now: str | None = None) -> dict[str, Any]:
    keys = r.keys()
    current_time = now or db.now_str()
    return {
        "id": int(r["id"]),
        "code": _decrypt_redeem_code(r["code"]),
        "name": r["name"],
        "amount_od": _r6(_d(r["amount_od"])),
        "max_uses": int(r["max_uses"]),
        "used_count": int(r["used_count"]),
        "expires_at": r["expires_at"],
        "enabled": bool(r["enabled"]),
        "batch_label": (r["batch_label"] if "batch_label" in keys else "") or "",
        "status": _redeem_code_status(r, current_time),
        "expired": _is_redeem_expired(r, current_time),
        "note": r["note"],
        "created_by": r["created_by"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


def list_redeem_codes(
    limit: int = 200,
    *,
    batch_label: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    now = db.now_str()
    clauses: list[str] = []
    params: list[Any] = []
    if batch_label is not None and str(batch_label).strip() != "":
        clauses.append("batch_label = ?")
        params.append(str(batch_label).strip()[:80])
    state = str(status or "").strip().lower()
    if state and state != "all":
        if state == "used":
            clauses.append("used_count > 0")
        elif state == "unused":
            clauses.append(
                "used_count = 0 AND enabled = 1 "
                "AND (expires_at IS NULL OR expires_at = '' OR expires_at >= ?)"
            )
            params.append(now)
        elif state == "expired":
            clauses.append("expires_at IS NOT NULL AND expires_at != '' AND expires_at < ?")
            params.append(now)
        elif state == "disabled":
            clauses.append("enabled = 0")
        elif state == "enabled":
            clauses.append("enabled = 1")
        elif state == "exhausted":
            clauses.append("used_count >= max_uses")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with db.db() as conn:
        init_platform_tables(conn)
        rows = conn.execute(
            f"SELECT * FROM redeem_codes {where} ORDER BY id DESC LIMIT ?",
            (*params, max(1, min(500, limit))),
        ).fetchall()
        return [_serialize_redeem_code(r, now) for r in rows]


def redeem_code_batches() -> list[dict[str, Any]]:
    """Aggregate redeem codes by batch label for the admin console."""
    now = db.now_str()
    with db.db() as conn:
        init_platform_tables(conn)
        rows = conn.execute(
            "SELECT batch_label, amount_od, used_count, max_uses, expires_at, enabled "
            "FROM redeem_codes ORDER BY id ASC"
        ).fetchall()
    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        label = str(row["batch_label"] or "")
        item = groups.setdefault(
            label,
            {
                "batch_label": label,
                "label": label,
                "total": 0,
                "used": 0,
                "unused": 0,
                "expired": 0,
                "disabled": 0,
                "exhausted": 0,
                "amount_total": Decimal("0"),
                "total_amount_od": Decimal("0"),
                "amount_od_total": Decimal("0"),
            },
        )
        used = int(row["used_count"] or 0)
        amount = _d(row["amount_od"])
        item["total"] += 1
        if used > 0:
            item["used"] += 1
        else:
            item["unused"] += 1
        if _is_redeem_expired(row, now):
            item["expired"] += 1
        if not row["enabled"]:
            item["disabled"] += 1
        if used >= int(row["max_uses"] or 1):
            item["exhausted"] += 1
        item["amount_total"] += amount
        item["total_amount_od"] += amount
        item["amount_od_total"] += amount
    out: list[dict[str, Any]] = []
    for label in sorted(groups):
        item = dict(groups[label])
        total_amount = _r6(item["amount_total"])
        item["amount_total"] = total_amount
        item["total_amount_od"] = total_amount
        item["amount_od_total"] = total_amount
        out.append(item)
    return out


def redeem_code_state(code_id: int) -> dict[str, Any] | None:
    with db.db() as conn:
        init_platform_tables(conn)
        row = conn.execute(
            "SELECT id, name, used_count, max_uses, enabled, batch_label FROM redeem_codes WHERE id=?",
            (code_id,),
        ).fetchone()
    if not row:
        return None
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "used_count": int(row["used_count"] or 0),
        "max_uses": int(row["max_uses"] or 0),
        "enabled": bool(row["enabled"]),
        "batch_label": row["batch_label"] or "",
    }


def batch_redeem_codes(
    *,
    ids: list[int] | None = None,
    batch_label: str | None = None,
    action: str,
) -> list[dict[str, Any]]:
    """Enable/disable/delete redeem codes one by one with per-item results."""
    if action not in ("enable", "disable", "delete"):
        raise ValueError("不支持的批量操作")
    if ids is None:
        label = str(batch_label or "").strip()[:80]
        with db.db() as conn:
            init_platform_tables(conn)
            rows = conn.execute(
                "SELECT id FROM redeem_codes WHERE batch_label = ? ORDER BY id ASC",
                (label,),
            ).fetchall()
        ids = [int(row["id"]) for row in rows]
    ids = list(dict.fromkeys(int(code_id) for code_id in ids))
    results: list[dict[str, Any]] = []
    for code_id in ids:
        with db.db() as conn:
            init_platform_tables(conn)
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT id, used_count, enabled, batch_label FROM redeem_codes WHERE id = ?",
                (int(code_id),),
            ).fetchone()
            if not row:
                results.append({"id": int(code_id), "ok": False, "error": "兑换码不存在"})
                continue
            used = int(row["used_count"] or 0)
            now = db.now_str()
            if action in ("disable", "delete") and used > 0:
                message = "已使用的兑换码不可禁用" if action == "disable" else "已使用的兑换码不可删除"
                results.append({"id": int(code_id), "ok": False, "error": message})
                continue
            if action == "enable":
                conn.execute(
                    "UPDATE redeem_codes SET enabled = 1, updated_at = ? WHERE id = ?",
                    (now, int(code_id)),
                )
            elif action == "disable":
                conn.execute(
                    "UPDATE redeem_codes SET enabled = 0, updated_at = ? WHERE id = ?",
                    (now, int(code_id)),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM redeem_codes WHERE id = ? AND used_count = 0",
                    (int(code_id),),
                )
                if cur.rowcount != 1:
                    results.append({"id": int(code_id), "ok": False, "error": "兑换码已使用或状态已变更"})
                    continue
            results.append({"id": int(code_id), "ok": True})
    return results


def update_redeem_code(code_id: int, payload: dict[str, Any]) -> dict[str, Any] | None:
    with db.db() as conn:
        init_platform_tables(conn)
        row = conn.execute("SELECT * FROM redeem_codes WHERE id = ?", (code_id,)).fetchone()
        if not row:
            return None
        enabled = int(bool(payload["enabled"])) if "enabled" in payload else row["enabled"]
        name = str(payload.get("name", row["name"]) or "").strip()[:80]
        note = str(payload.get("note", row["note"]) or "").strip()[:200]
        expires_at = (str(payload["expires_at"]).strip()[:32] or None) if "expires_at" in payload else row["expires_at"]
        conn.execute(
            "UPDATE redeem_codes SET name=?, enabled=?, note=?, expires_at=?, updated_at=? WHERE id=?",
            (name, enabled, note, expires_at, db.now_str(), code_id),
        )
        updated = conn.execute("SELECT * FROM redeem_codes WHERE id = ?", (code_id,)).fetchone()
        return _serialize_redeem_code(updated)


def delete_redeem_code(code_id: int) -> bool:
    with db.db() as conn:
        init_platform_tables(conn)
        cur = conn.execute("DELETE FROM redeem_codes WHERE id = ?", (code_id,))
        return cur.rowcount > 0


def redeem_code_for_user(
    code_str: str,
    *,
    user_id: int,
    username: str = "",
    ip: str = "",
) -> dict[str, Any]:
    code_clean = str(code_str or "").strip().upper()
    if not code_clean:
        raise ValueError("请输入兑换码")
    code_hash = _redeem_code_hash(code_clean)
    with db.db() as conn:
        init_platform_tables(conn)
        db.pg.lock_scope(conn, ("user", int(user_id)), ("redeem", code_hash))
        now = db.now_str()
        code_hashes = db.redeem_code_hashes(code_clean)
        marks = ",".join("?" for _ in code_hashes)
        row = conn.execute(
            f"SELECT * FROM redeem_codes WHERE code_hash IN ({marks})", code_hashes
        ).fetchone()
        if not row:
            # Legacy plaintext rows (or partially migrated rows) lack a usable hash.
            row = conn.execute(
                "SELECT * FROM redeem_codes WHERE code = ?", (code_clean,)
            ).fetchone()
            if not row:
                for candidate in conn.execute(
                    "SELECT * FROM redeem_codes WHERE code_hash IS NULL OR code_hash = ''"
                ).fetchall():
                    raw_code = candidate["code"]
                    if db.is_encrypted(raw_code):
                        try:
                            if db.decrypt_text(raw_code) == code_clean:
                                row = candidate
                                break
                        except Exception:
                            continue
        if row:
            # Migrate rows matched through an older rotation key (or legacy plaintext/hash).
            if row["code_hash"] != code_hash or not db.is_encrypted(str(row["code"] or "")):
                try:
                    plain = db.decrypt_text(str(row["code"] or ""))
                    conn.execute(
                        "UPDATE redeem_codes SET code = ?, code_hash = ? WHERE id = ?",
                        (db.encrypt_text(plain or code_clean), code_hash, int(row["id"])),
                    )
                except sqlite3.IntegrityError:
                    raise ValueError("兑换码不存在，请核对后重试") from None
                except Exception:
                    pass
        if not row:
            raise ValueError("兑换码不存在，请核对后重试")
        if not row["enabled"]:
            raise ValueError("该兑换码已停用")
        if row["expires_at"] and now > str(row["expires_at"]):
            raise ValueError("该兑换码已过期")
        if int(row["used_count"]) >= int(row["max_uses"]):
            raise ValueError("该兑换码已被领完")
        dup = conn.execute(
            "SELECT id FROM redeem_logs WHERE code_id = ? AND user_id = ? LIMIT 1",
            (int(row["id"]), user_id),
        ).fetchone()
        if dup:
            raise ValueError("您已经兑换过该兑换码，不能重复领取")

        # 原子防双花扣减可用次数
        cur = conn.execute(
            """
            UPDATE redeem_codes
            SET used_count = used_count + 1, updated_at = ?
            WHERE id = ? AND enabled = 1 AND used_count < max_uses
            """,
            (now, int(row["id"])),
        )
        if cur.rowcount != 1:
            raise ValueError("该兑换码已被领完或状态已变更")

        user_row = conn.execute(
            "SELECT username, balance_od FROM users WHERE id = ?"
            + (" FOR UPDATE" if getattr(conn, "postgres", False) else ""), (user_id,)
        ).fetchone()
        if not user_row:
            raise ValueError("用户不存在")
        uname = username or user_row["username"]
        amount = _d(row["amount_od"])
        before = _d(user_row["balance_od"])
        after = before + amount
        redeemed = conn.execute(
            """
            INSERT INTO redeem_logs(
                code_id, code, user_id, username, amount_od,
                balance_before, balance_after, ip, created_at, archive_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (int(row["id"]), db.encrypt_text(code_clean), user_id, uname, _r6(amount), _r8(before), _r8(after), ip[:64], now,history.encode(history.redeem(conn,user_id,row["id"]))),
        )
        from . import wallet_journal
        wallet_journal.tag(conn, "redeem", redeemed.lastrowid)
        conn.execute(
            "UPDATE users SET balance_od = ?, updated_at = ? WHERE id = ?",
            (_r8(after), now, user_id),
        )

    log_audit(
        user_id=user_id,
        username=uname,
        category="redeem",
        action="redeem_code_use",
        target_type="redeem_code",
        target_id=row["id"],
        summary=f"兑换成功，入账 +{_r6(amount):g} OD币（余额 {_r8(after)}）",
        details={"amount_od": _r6(amount), "balance_before": _r8(before), "balance_after": _r8(after)},
        ip=ip,
    )
    from . import wallet_hub
    wallet_hub.notify(user_id)
    return {
        "code": code_clean,
        "amount_od": _r6(amount),
        "balance_before": _r8(before),
        "balance_after": _r8(after),
        "redeemed_at": now,
    }


def list_redeem_logs(*, user_id: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
    with db.db() as conn:
        init_platform_tables(conn)
        if user_id is not None:
            rows = conn.execute(
                "SELECT * FROM redeem_logs WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (user_id, max(1, min(500, limit))),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM redeem_logs ORDER BY id DESC LIMIT ?",
                (max(1, min(500, limit)),),
            ).fetchall()
    return [
        {
            "id": int(r["id"]),
            **history.unpack(r),
            "code_id": r["code_id"],
            "code": _decrypt_redeem_code(r["code"]),
            "user_id": int(r["user_id"]),
            "username": r["username"],
            "amount_od": _r6(_d(r["amount_od"])),
            "balance_before": _r8(_d(r["balance_before"])),
            "balance_after": _r8(_d(r["balance_after"])),
            "ip": r["ip"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
def normalize_account_billing(raw):
    from datetime import date
    mode = raw.get("mode")
    if mode not in ("balance", "subscription"):
        raise ValueError("请选择成本类型")
    def number(k):
        v = raw.get(k)
        if type(v) not in (int,float) or not 0 <= v <= 1e9:
            raise ValueError("请填写有效的金额及额度")
        return v
    cfg = dict(mode=mode, amount=number("amount"))
    if mode == "balance":
        cfg["units"] = number("units")
        if cfg["units"] < 0.000001:
            raise ValueError("到账额度必须大于零")
    else:
        try:
            start,end = (date.fromisoformat(raw[k]) for k in ("start","end"))
        except (KeyError,TypeError,ValueError):
            raise ValueError("请填写订阅周期") from None
        if start > end:
            raise ValueError("结束日期早于开始日期")
        cfg.update(start=start.isoformat(),end=end.isoformat())
    return cfg


def sanitize_account_billing(raw: Any) -> dict[str, Any]:
    """Validate stored billing config; clamp/fallback corrupt legacy rows."""
    if not isinstance(raw, dict):
        return DEFAULT_ACCOUNT_BILLING.copy()
    mode = raw.get("mode")
    if mode not in ("balance", "subscription"):
        return DEFAULT_ACCOUNT_BILLING.copy()

    def clean_number(key: str, *, minimum: Decimal, maximum: Decimal) -> float | None:
        value = raw.get(key)
        if isinstance(value, bool) or value is None:
            return None
        try:
            number = Decimal(str(value))
        except Exception:
            return None
        if not number.is_finite() or number < minimum or number > maximum:
            return None
        return float(number)

    max_amount = Decimal("1000000000")
    amount = clean_number("amount", minimum=Decimal(0), maximum=max_amount)
    if amount is None:
        log.warning("account billing %s invalid; clamped amount to 0", mode)
        amount = 0.0
    if mode == "balance":
        units = clean_number("units", minimum=Decimal("0.000001"), maximum=max_amount)
        if units is None:
            log.warning("account billing balance has invalid units; fallback to unconfigured")
            return DEFAULT_ACCOUNT_BILLING.copy()
        return {"mode": "balance", "amount": amount, "units": units}
    start, end = raw.get("start"), raw.get("end")
    if not isinstance(start, str) or not isinstance(end, str) or not start.strip() or not end.strip():
        log.warning("account billing subscription has invalid period; fallback to unconfigured")
        return DEFAULT_ACCOUNT_BILLING.copy()
    return {"mode": "subscription", "amount": amount, "start": start.strip(), "end": end.strip()}


def _read_account_billing(conn: sqlite3.Connection, account_id):
    row = conn.execute(
        "SELECT config_json FROM account_billing_configs WHERE account_id=?", (account_id,)
    ).fetchone()
    if not row:
        return DEFAULT_ACCOUNT_BILLING.copy()
    try:
        cfg = json.loads(row[0])
    except (TypeError, ValueError):
        log.warning("account billing JSON invalid; fallback to unconfigured")
        return DEFAULT_ACCOUNT_BILLING.copy()
    return sanitize_account_billing(cfg)


def get_account_billing(account_id, *, conn: sqlite3.Connection | None = None):
    if conn is not None:
        return _read_account_billing(conn, account_id)
    with db.db() as c:
        return _read_account_billing(c, account_id)


def save_account_billing(account_id, raw):
    cfg = normalize_account_billing(raw)
    with db.db() as c:
        init_platform_tables(c)
        c.execute("BEGIN IMMEDIATE")
        if not c.execute("SELECT 1 FROM accounts WHERE id=?", (account_id,)).fetchone():
            raise ValueError("账户不存在")
        if cfg["mode"] == "subscription":
            if c.execute("SELECT 1 FROM cost_periods WHERE account_id=? AND start<>? AND start<=? AND \"end\">=?",
                         (account_id,cfg["start"],cfg["end"],cfg["start"])).fetchone():
                raise ValueError("订阅周期不能重叠")
            c.execute("INSERT INTO cost_periods VALUES(?,?,?,?) ON CONFLICT(account_id,start) DO UPDATE SET \"end\"=excluded.\"end\",amount=excluded.amount",
                      (account_id,cfg["start"],cfg["end"],cfg["amount"]))
        c.execute("""INSERT INTO account_billing_configs VALUES(?,?,?,?)
                     ON CONFLICT(account_id) DO UPDATE SET mode=excluded.mode,
                     config_json=excluded.config_json,updated_at=excluded.updated_at""",
                  (account_id,cfg["mode"],json.dumps(cfg),db.now_str()))
    return cfg


def cost_report(aid):
    cfg = get_account_billing(aid)
    with db.db() as c:
        periods = [dict(row) for row in c.execute("SELECT start,\"end\",amount FROM cost_periods WHERE account_id=? ORDER BY start DESC",(aid,))]
        def summary(period=None):
            args = [aid]
            where = "account_id=?"
            if period:
                where += " AND created_at>=? AND created_at<?"
                args += [period["start"],period["end"]+" 24:00:00"]
            usage_source = "gateway_usage_logs"
            known = "json_extract(price_snapshot,'$.meter.known')"
            if getattr(c, "postgres", False):
                usage_source += " JOIN odai_log_index ON log_id=gateway_usage_logs.id"
                known = "odai_log_index.known"
            row = dict(c.execute(f"""SELECT count(*) calls, coalesce(sum(prompt_tokens+completion_tokens),0) tokens,
               coalesce(sum(CASE WHEN protocol='openai_images' AND status_code=200 THEN 1 ELSE 0 END),0) images,
               coalesce(sum(cost_od),0) income,
               coalesce(sum(CASE WHEN {known}=1 THEN upstream_cost_od ELSE 0 END),0) verified,
               coalesce(sum(CASE WHEN {known}=1 THEN cost_od ELSE 0 END),0) verified_income,
               coalesce(sum(CASE WHEN coalesce({known},0)=0 AND cost_od>0 THEN 1 ELSE 0 END),0) missing
               FROM {usage_source} WHERE """+where,args).fetchone())
            row["income"]=round(row["income"],8)
            row["verified_profit"]=round(row["verified_income"]-row["verified"],8)
            cost = period["amount"] if period else (round(row["verified"],8) if cfg["mode"]=="balance" and not row["missing"] else None)
            row.update(cost=cost,profit=round(row["income"]-cost,8) if cost is not None else None)
            return row
        for p in periods:
            p.update(summary(p))
        return dict(billing=cfg, periods=periods, total=summary(), today=db.today_str())
