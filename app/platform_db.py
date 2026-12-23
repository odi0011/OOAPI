"""平台工程化数据层：统一审计日志、OD币余额与兑换码系统、账户级计费配置与分组统一计价。"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from . import history
from . import db, model_registry as registry

_SIX = Decimal("0.000001")
_EIGHT = Decimal("0.00000001")

VALID_AUDIT_CATEGORIES = ("auth", "usage", "access", "redeem", "mutate")
VALID_BILLING_MODES = ("standard", "cost")

DEFAULT_ACCOUNT_BILLING: dict[str, Any] = {
    "mode": "standard",  # "standard" | "cost"
    "account_cost_od": 0.0,
    "initial_credits": 0.0,
    "tokens_per_credit": 100000.0,
    "output_weight": 3.0,
    "cache_read_weight": 0.1,
    "cache_write_weight": 1.25,
    "sale_markup_pct": 20.0,
    "image_mode": "official", "image_per_call": 0.0,
    "auto_optimal_cap_market": True,
    "model_overrides": {},
}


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
            name        TEXT    NOT NULL DEFAULT '',
            amount_od   REAL    NOT NULL DEFAULT 0,
            max_uses    INTEGER NOT NULL DEFAULT 1,
            used_count  INTEGER NOT NULL DEFAULT 0,
            expires_at  TEXT,
            enabled     INTEGER NOT NULL DEFAULT 1,
            note        TEXT    NOT NULL DEFAULT '',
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


def ensure_tables() -> None:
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
) -> int:
    cat = category if category in VALID_AUDIT_CATEGORIES else "access"
    now = db.now_str()
    try:
        with db.db() as conn:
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
        init_platform_tables(conn)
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
    delta = _d(delta_od)
    if not Decimal('0.00000001') <= abs(delta) <= Decimal('1000000000'):
        raise ValueError("变动金额绝对值应在 0.00000001–1000000000 之间")
    now = db.now_str()
    with db.db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id, username, balance_od FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise ValueError("用户不存在")
        before = _d(row["balance_od"])
        after = before + delta
        if after < Decimal("0"):
            after = Decimal("0")
        conn.execute(
            "UPDATE users SET balance_od = ?, updated_at = ? WHERE id = ?",
            (_r8(after), now, user_id),
        )
        uname = row["username"]
    log_audit(
        user_id=operator_id or user_id,
        username=operator_name or uname,
        category="mutate",
        action="balance_adjust",
        target_type="user",
        target_id=user_id,
        summary=f"调整用户 {uname} OD币余额 {_r8(delta):+}（{_r8(before)} → {_r8(after)}）"
        + (f"：{reason}" if reason else ""),
        details={"target_user": uname, "delta_od": _r8(delta), "before_od": _r8(before), "after_od": _r8(after), "reason": reason},
        ip=ip,
    )
    from . import wallet_hub
    wallet_hub.notify(user_id)
    return {"user_id": user_id, "username": uname, "balance_before": _r8(before), "balance_after": _r8(after)}


# ---------------------------------------------------------------------------
# OD币兑换码模块
# ---------------------------------------------------------------------------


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
    now = db.now_str()

    created: list[dict[str, Any]] = []
    with db.db() as conn:
        init_platform_tables(conn)
        for _ in range(count):
            code = custom_code or _gen_redeem_code(prefix)
            try:
                cur = conn.execute(
                    """
                    INSERT INTO redeem_codes(
                        code, name, amount_od, max_uses, used_count, expires_at,
                        enabled, note, created_by, created_at, updated_at
                    ) VALUES(?,?,?,?,0,?,1,?,?,?,?)
                    """,
                    (code, name or f"{_r6(amount):g} OD币兑换码", _r6(amount), max_uses, expires_at, note, created_by, now, now),
                )
            except sqlite3.IntegrityError:
                raise ValueError(f"兑换码 {code} 已存在") from None
            r = conn.execute("SELECT * FROM redeem_codes WHERE id = ?", (int(cur.lastrowid),)).fetchone()
            created.append(_serialize_redeem_code(r))

    log_audit(
        user_id=created_by,
        username=creator_name,
        category="redeem",
        action="redeem_code_create",
        target_type="redeem_code",
        target_id=created[0]["id"] if len(created) == 1 else f"batch:{len(created)}",
        summary=f"生成 {len(created)} 个兑换码（面额 {_r6(amount):g} OD币，单码可用 {max_uses} 次）",
        details={"count": len(created), "amount_od": _r6(amount), "max_uses": max_uses},
        ip=ip,
    )
    return created


def _serialize_redeem_code(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(r["id"]),
        "code": r["code"],
        "name": r["name"],
        "amount_od": _r6(_d(r["amount_od"])),
        "max_uses": int(r["max_uses"]),
        "used_count": int(r["used_count"]),
        "expires_at": r["expires_at"],
        "enabled": bool(r["enabled"]),
        "note": r["note"],
        "created_by": r["created_by"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


def list_redeem_codes(limit: int = 200) -> list[dict[str, Any]]:
    with db.db() as conn:
        init_platform_tables(conn)
        rows = conn.execute(
            "SELECT * FROM redeem_codes ORDER BY id DESC LIMIT ?",
            (max(1, min(500, limit)),),
        ).fetchall()
        return [_serialize_redeem_code(r) for r in rows]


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
    with db.db() as conn:
        init_platform_tables(conn)
        conn.execute("BEGIN IMMEDIATE")
        now = db.now_str()
        row = conn.execute("SELECT * FROM redeem_codes WHERE code = ?", (code_clean,)).fetchone()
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

        user_row = conn.execute("SELECT username, balance_od FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user_row:
            raise ValueError("用户不存在")
        uname = username or user_row["username"]
        amount = _d(row["amount_od"])
        before = _d(user_row["balance_od"])
        after = before + amount
        conn.execute(
            "UPDATE users SET balance_od = ?, updated_at = ? WHERE id = ?",
            (_r8(after), now, user_id),
        )
        conn.execute(
            """
            INSERT INTO redeem_logs(
                code_id, code, user_id, username, amount_od,
                balance_before, balance_after, ip, created_at, archive_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (int(row["id"]), code_clean, user_id, uname, _r6(amount), _r8(before), _r8(after), ip[:64], now,history.encode(history.redeem(conn,user_id,row["id"]))),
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
            "code": r["code"],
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
# 账户级计费配置（普通计费 / 成本计费）
# ---------------------------------------------------------------------------


def normalize_account_billing(raw: dict[str, Any] | None) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    mode = str(data.get("mode") or "standard").strip().lower()
    if mode not in VALID_BILLING_MODES:
        raise ValueError("计费模式只能是 standard（普通计费）或 cost（成本计费）")

    def _num(key: str, default: float, *, low: float = 0.0, high: float = 1e9) -> float:
        val = data.get(key, default)
        if val is None or val == "":
            return default
        if isinstance(val, bool):
            raise ValueError(f"参数 {key} 必须是数字")
        try:
            num = float(val)
        except (TypeError, ValueError):
            raise ValueError(f"参数 {key} 必须是数字") from None
        if num != num or num < low or num > high:
            raise ValueError(f"参数 {key} 超出允许范围（{low:g}–{high:g}）")
        return round(num, 6)

    overrides_raw = data.get("model_overrides") if isinstance(data.get("model_overrides"), dict) else {}
    overrides: dict[str, dict[str, Any]] = {}
    for mid, item in overrides_raw.items():
        mkey = str(mid or "").strip()[:160]
        if not mkey or not isinstance(item, dict):
            continue
        ov: dict[str, Any] = {}
        for f in (
            "credit_multiplier",
            "tokens_per_credit",
            "output_weight",
            "cache_read_weight",
            "cache_write_weight",
            "cost_input_per_m",
            "cost_output_per_m",
            "cost_cache_read_per_m",
            "cost_cache_write_per_m",
            "sale_input_per_m",
            "sale_output_per_m",
            "sale_cache_read_per_m",
            "sale_cache_write_per_m",
            "sale_markup_pct",
        ):
            v = item.get(f)
            if v is not None and v != "" and not isinstance(v, bool):
                try:
                    fv = float(v)
                    if fv == fv and 0 <= fv <= 1e9:
                        ov[f] = round(fv, 6)
                except (TypeError, ValueError):
                    pass
        if ov:
            overrides[mkey] = ov

    image_mode = data.get("image_mode", "official")
    if image_mode not in ("official", "per_call"):
        raise ValueError("无效的生图计价方式")
    image_price = _num("image_per_call", 0)
    if image_mode == "per_call" and image_price <= 0:
        raise ValueError("请填写单次生图价格")
    return {
        "image_mode": image_mode, "image_per_call": image_price,
        "mode": mode,
        "account_cost_od": _num("account_cost_od", 0.0, low=0.0, high=1e7),
        "initial_credits": _num("initial_credits", 0.0, low=0.0, high=1e9),
        "tokens_per_credit": _num("tokens_per_credit", 100000.0, low=1.0, high=1e9),
        "output_weight": _num("output_weight", 3.0, low=0.0, high=100.0),
        "cache_read_weight": _num("cache_read_weight", 0.1, low=0.0, high=10.0),
        "cache_write_weight": _num("cache_write_weight", 1.25, low=0.0, high=20.0),
        "sale_markup_pct": _num("sale_markup_pct", 20.0, low=0.0, high=1000.0),
        "auto_optimal_cap_market": bool(data.get("auto_optimal_cap_market", True)),
        "model_overrides": overrides,
    }


def get_account_billing(account_id: int) -> dict[str, Any]:
    with db.db() as conn:
        init_platform_tables(conn)
        row = conn.execute(
            "SELECT mode, config_json, updated_at FROM account_billing_configs WHERE account_id = ?",
            (account_id,),
        ).fetchone()
    if not row:
        return {**DEFAULT_ACCOUNT_BILLING, "account_id": account_id, "updated_at": None}
    try:
        parsed = json.loads(row["config_json"] or "{}")
    except ValueError:
        parsed = {}
    cfg = normalize_account_billing({**parsed, "mode": row["mode"]})
    return {**cfg, "account_id": account_id, "updated_at": row["updated_at"]}


def list_account_billings() -> dict[int, dict[str, Any]]:
    with db.db() as conn:
        init_platform_tables(conn)
        rows = conn.execute("SELECT account_id, mode, config_json, updated_at FROM account_billing_configs").fetchall()
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
        try:
            parsed = json.loads(row["config_json"] or "{}")
        except ValueError:
            parsed = {}
        cfg = normalize_account_billing({**parsed, "mode": row["mode"]})
        out[int(row["account_id"])] = {**cfg, "account_id": int(row["account_id"]), "updated_at": row["updated_at"]}
    return out


def save_account_billing(account_id: int, raw: dict[str, Any]) -> dict[str, Any]:
    cfg = normalize_account_billing(raw)
    now = db.now_str()
    with db.db() as conn:
        init_platform_tables(conn)
        conn.execute(
            """
            INSERT INTO account_billing_configs(account_id, mode, config_json, updated_at)
            VALUES(?,?,?,?)
            ON CONFLICT(account_id) DO UPDATE SET
                mode=excluded.mode,
                config_json=excluded.config_json,
                updated_at=excluded.updated_at
            """,
            (account_id, cfg["mode"], json.dumps(cfg, ensure_ascii=False), now),
        )
    return {**cfg, "account_id": account_id, "updated_at": now}


# ---------------------------------------------------------------------------
# 分组模型统一计价
# ---------------------------------------------------------------------------


def list_group_unified_prices(group_id: int) -> dict[str, dict[str, Any]]:
    with db.db() as conn:
        init_platform_tables(conn)
        rows = conn.execute(
            "SELECT * FROM group_unified_prices WHERE group_id = ? ORDER BY updated_at, rowid",
            (group_id,),
        ).fetchall()
    return {
        registry.canonical(r["model_id"]): {
            "group_id": int(r["group_id"]),
            "model_id": registry.canonical(r["model_id"]),
            "enabled": bool(r["enabled"]),
            "sale_input_per_m": _r6(_d(r["sale_input_per_m"])),
            "sale_output_per_m": _r6(_d(r["sale_output_per_m"])),
            "sale_cache_read_per_m": _r6(_d(r["sale_cache_read_per_m"])),
            "sale_cache_write_per_m": _r6(_d(r["sale_cache_write_per_m"])),
            "auto_computed": bool(r["auto_computed"]),
            "updated_at": r["updated_at"],
        }
        for r in rows
    }


def upsert_group_unified_price(group_id: int, model_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    mid = registry.canonical(str(model_id or ''))[:160]
    if not mid:
        raise ValueError("模型 ID 不能为空")
    enabled = int(bool(payload.get("enabled", True)))
    auto_computed = int(bool(payload.get("auto_computed", False)))
    inp = _r6(max(Decimal("0"), _d(payload.get("sale_input_per_m"))))
    out = _r6(max(Decimal("0"), _d(payload.get("sale_output_per_m"))))
    cr = _r6(max(Decimal("0"), _d(payload.get("sale_cache_read_per_m"))))
    cw = _r6(max(Decimal("0"), _d(payload.get("sale_cache_write_per_m"))))
    now = db.now_str()
    with db.db() as conn:
        init_platform_tables(conn)
        conn.execute(
            """
            INSERT INTO group_unified_prices(
                group_id, model_id, enabled, sale_input_per_m, sale_output_per_m,
                sale_cache_read_per_m, sale_cache_write_per_m, auto_computed, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(group_id, model_id) DO UPDATE SET
                enabled=excluded.enabled,
                sale_input_per_m=excluded.sale_input_per_m,
                sale_output_per_m=excluded.sale_output_per_m,
                sale_cache_read_per_m=excluded.sale_cache_read_per_m,
                sale_cache_write_per_m=excluded.sale_cache_write_per_m,
                auto_computed=excluded.auto_computed,
                updated_at=excluded.updated_at
            """,
            (group_id, mid, enabled, inp, out, cr, cw, auto_computed, now),
        )
    return {
        "group_id": group_id,
        "model_id": mid,
        "enabled": bool(enabled),
        "sale_input_per_m": inp,
        "sale_output_per_m": out,
        "sale_cache_read_per_m": cr,
        "sale_cache_write_per_m": cw,
        "auto_computed": bool(auto_computed),
        "updated_at": now,
    }


def delete_group_unified_price(group_id: int, model_id: str) -> bool:
    with db.db() as conn:
        init_platform_tables(conn)
        conn.create_function('canonical_model', 1, registry.canonical)
        cur = conn.execute(
            "DELETE FROM group_unified_prices WHERE group_id = ? AND canonical_model(model_id) = ?",
            (group_id, registry.canonical(model_id)),
        )
        return cur.rowcount > 0
