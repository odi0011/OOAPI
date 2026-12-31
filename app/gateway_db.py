"""统一 AI 网关数据层：账户分组、用户 API Key、模型 OD币定价与调用用量日志。"""

from __future__ import annotations

import os
import tempfile
import threading
from functools import lru_cache
from cryptography.fernet import Fernet, InvalidToken
import base64
import hashlib
import ipaddress
import json
import logging
import math
import random
import secrets
import sqlite3
import stat
import time
from datetime import datetime, timedelta
from typing import Any

from .gateway_errors import redact_log, redact_strings, redact_text
from . import client_detect, history, usage as usage_meter
from . import db, model_registry as registry

VALID_VISIBILITY = ("public", "exclusive")
VALID_STRATEGIES = ("smart", "weighted_rr", "lowest_latency", "priority")
MAX_PRICE_FACTOR = 1000.0
MAX_RATE_PER_M = 1_000_000_000.0
MAX_OD_AMOUNT = 1_000_000_000_000_000.0
log = logging.getLogger(__name__)


def sanitize_price_factor(value: Any, *, default: float = 1.0, context: str = "分组倍率",
                          warnings: list[str] | None = None) -> float:
    """Accept legacy integer/float factors; reject/correct corrupt stored values."""
    def warn(message: str) -> None:
        log.warning("%s: %s", context, message)
        if warnings is not None and message not in warnings:
            warnings.append(message)

    if isinstance(value, bool):
        warn("倍率类型无效，已回退默认值")
        return float(default)
    if value is None or value == "":
        warn("倍率缺失，已回退默认值")
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        warn("倍率不是有效数字，已回退默认值")
        return float(default)
    if not math.isfinite(number) or number < 0:
        warn("倍率为负数或非有限值，已回退默认值")
        return float(default)
    if number > MAX_PRICE_FACTOR:
        warn("倍率超出上限，已钳制到上限")
        return MAX_PRICE_FACTOR
    return number


def _sanitize_stored_rate(value: Any, field: str) -> tuple[float, bool]:
    if isinstance(value, bool) or value is None:
        return 0.0, True
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0, True
    if not math.isfinite(number) or number < 0:
        log.warning("model price %s invalid; clamped to 0", field)
        return 0.0, True
    if number > MAX_RATE_PER_M:
        log.warning("model price %s exceeds cap; clamped", field)
        return MAX_RATE_PER_M, True
    return number, False


def _safe_amount(value: Any, *, allow_negative: bool = False) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(number):
        return 0.0
    if not allow_negative:
        number = max(0.0, number)
    number = max(-MAX_OD_AMOUNT, min(MAX_OD_AMOUNT, number))
    return round(number, 8)


def _snapshot_safe(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else 0.0
    if isinstance(value, dict):
        return {str(key): _snapshot_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_snapshot_safe(item) for item in value]
    return value


def init_gateway_tables(conn: sqlite3.Connection) -> None:
    if getattr(conn, "postgres", False):
        return
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS account_groups (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            name            TEXT    NOT NULL UNIQUE,
            description     TEXT    NOT NULL DEFAULT '',
            visibility      TEXT    NOT NULL DEFAULT 'public',
            daily_limit_od  REAL,
            weekly_limit_od REAL,
            rpm_limit       INTEGER,
            allowed_models  TEXT    NOT NULL DEFAULT '[]',
            strategy        TEXT    NOT NULL DEFAULT 'smart',
            enabled         INTEGER NOT NULL DEFAULT 1,
            created_at      TEXT    NOT NULL,
            updated_at      TEXT    NOT NULL
        );

        CREATE TABLE IF NOT EXISTS account_group_members (
            group_id    INTEGER NOT NULL REFERENCES account_groups(id) ON DELETE CASCADE,
            account_id  INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            weight      INTEGER NOT NULL DEFAULT 100,
            priority    INTEGER NOT NULL DEFAULT 0,
            enabled     INTEGER NOT NULL DEFAULT 1,
            model_routes TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (group_id, account_id)
        );
        CREATE INDEX IF NOT EXISTS idx_group_members_account ON account_group_members(account_id);

        CREATE TABLE IF NOT EXISTS group_user_access (
            group_id    INTEGER NOT NULL REFERENCES account_groups(id) ON DELETE CASCADE,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            PRIMARY KEY (group_id, user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_group_user_access_user ON group_user_access(user_id);

        CREATE TABLE IF NOT EXISTS gateway_keys (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            group_id        INTEGER NOT NULL REFERENCES account_groups(id) ON DELETE CASCADE,
            name            TEXT    NOT NULL,
            key_prefix      TEXT    NOT NULL,
            key_hash        TEXT    NOT NULL UNIQUE,
            allowed_ips     TEXT    NOT NULL DEFAULT '[]',
            allowed_models  TEXT    NOT NULL DEFAULT '[]',
            quota_limit_od  REAL,
            daily_limit_od  REAL,
            weekly_limit_od REAL,
            used_od         REAL    NOT NULL DEFAULT 0,
            rpm_limit       INTEGER,
            expires_at      TEXT,
            enabled         INTEGER NOT NULL DEFAULT 1,
            last_used_at    TEXT,
            created_at      TEXT    NOT NULL,
            updated_at      TEXT    NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_gateway_keys_user ON gateway_keys(user_id);
        CREATE INDEX IF NOT EXISTS idx_gateway_keys_group ON gateway_keys(group_id);

        CREATE TABLE IF NOT EXISTS gateway_charge_holds (
            request_id TEXT PRIMARY KEY,
            key_id INTEGER NOT NULL REFERENCES gateway_keys(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            group_id INTEGER NOT NULL REFERENCES account_groups(id) ON DELETE CASCADE,
            amount_od REAL NOT NULL,
            expires_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_charge_holds_expiry ON gateway_charge_holds(expires_at);

        CREATE TABLE IF NOT EXISTS gateway_rpm_events (
            bucket TEXT NOT NULL,
            ts     REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_gateway_rpm_events_bucket ON gateway_rpm_events(bucket, ts);
        CREATE INDEX IF NOT EXISTS idx_gateway_rpm_events_ts ON gateway_rpm_events(ts);

        CREATE TABLE IF NOT EXISTS gateway_health_state (
            account_id         INTEGER NOT NULL,
            scope_key          TEXT    NOT NULL,
            native_model       TEXT    NOT NULL DEFAULT '',
            success_count      INTEGER NOT NULL DEFAULT 0,
            error_count        INTEGER NOT NULL DEFAULT 0,
            consecutive_errors INTEGER NOT NULL DEFAULT 0,
            ewma_ms            REAL    NOT NULL DEFAULT 800,
            ewma_ttft_ms       REAL    NOT NULL DEFAULT 400,
            open_until         REAL    NOT NULL DEFAULT 0,
            denied_until       REAL    NOT NULL DEFAULT 0,
            updated_at         REAL    NOT NULL,
            PRIMARY KEY(account_id, scope_key, native_model)
        );
        CREATE INDEX IF NOT EXISTS idx_gateway_health_updated ON gateway_health_state(updated_at);

        CREATE TABLE IF NOT EXISTS model_prices (
            model_id          TEXT    PRIMARY KEY,
            provider          TEXT    NOT NULL DEFAULT '',
            input_per_m       REAL    NOT NULL DEFAULT 0,
            output_per_m      REAL    NOT NULL DEFAULT 0,
            cache_read_per_m  REAL    NOT NULL DEFAULT 0,
            cache_write_per_m REAL    NOT NULL DEFAULT 0,
            context_window    INTEGER NOT NULL DEFAULT 0,
            max_output        INTEGER NOT NULL DEFAULT 0,
            source            TEXT    NOT NULL DEFAULT 'manual',
            is_override       INTEGER NOT NULL DEFAULT 0,
            updated_at        TEXT    NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_model_prices_provider ON model_prices(provider);

        CREATE TABLE IF NOT EXISTS gateway_usage_logs (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id         TEXT,
            key_id             INTEGER,
            user_id            INTEGER,
            group_id           INTEGER,
            account_id         INTEGER,
            protocol           TEXT    NOT NULL DEFAULT 'openai',
            model              TEXT    NOT NULL DEFAULT '',
            prompt_tokens      INTEGER NOT NULL DEFAULT 0,
            completion_tokens  INTEGER NOT NULL DEFAULT 0,
            cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
            cache_write_tokens INTEGER NOT NULL DEFAULT 0,
            cost_od            REAL    NOT NULL DEFAULT 0,
            latency_ms         INTEGER NOT NULL DEFAULT 0,
            ttft_ms            INTEGER NOT NULL DEFAULT 0,
            status_code        INTEGER NOT NULL DEFAULT 200,
            error              TEXT    NOT NULL DEFAULT '',
            client_ip          TEXT    NOT NULL DEFAULT '',
            created_at         TEXT    NOT NULL,
            archive_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_gw_logs_time_account ON gateway_usage_logs(created_at,account_id);
        CREATE INDEX IF NOT EXISTS idx_gw_logs_key_time ON gateway_usage_logs(key_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_gw_logs_group_time ON gateway_usage_logs(group_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_gw_logs_user_time ON gateway_usage_logs(user_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_gw_logs_account_time ON gateway_usage_logs(account_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_gw_logs_model_time ON gateway_usage_logs(model, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_gw_logs_status_time ON gateway_usage_logs(status_code, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_gw_logs_user_id ON gateway_usage_logs(user_id, id DESC);
        CREATE INDEX IF NOT EXISTS idx_gw_logs_group_id ON gateway_usage_logs(group_id, id DESC);
        CREATE INDEX IF NOT EXISTS idx_gw_logs_key_id ON gateway_usage_logs(key_id, id DESC);
        CREATE INDEX IF NOT EXISTS idx_gw_logs_time_id ON gateway_usage_logs(created_at, id);
        CREATE INDEX IF NOT EXISTS idx_gw_logs_user_time_id ON gateway_usage_logs(user_id, created_at, id);
        CREATE INDEX IF NOT EXISTS idx_gw_logs_account_tokens ON gateway_usage_logs(
            account_id, id DESC, prompt_tokens, completion_tokens
        ) WHERE account_id IS NOT NULL;
        """
    )
    if 'model_routes' not in {r['name'] for r in conn.execute('PRAGMA table_info(account_group_members)')}:
        conn.execute("ALTER TABLE account_group_members ADD COLUMN model_routes TEXT NOT NULL DEFAULT '{}'")
    group_columns = {r["name"] for r in conn.execute("PRAGMA table_info(account_groups)")}
    if "flash_variant" not in group_columns:
        conn.execute("ALTER TABLE account_groups ADD COLUMN flash_variant INTEGER NOT NULL DEFAULT 0")
    if "flash_style" not in group_columns:
        conn.execute("ALTER TABLE account_groups ADD COLUMN flash_style TEXT NOT NULL DEFAULT ''")
    if "flash_config" not in group_columns:
        conn.execute("ALTER TABLE account_groups ADD COLUMN flash_config TEXT NOT NULL DEFAULT '{}'")
    if "price_factor" not in {r["name"] for r in conn.execute("PRAGMA table_info(account_groups)")}:
        conn.execute("ALTER TABLE account_groups ADD COLUMN price_factor REAL NOT NULL DEFAULT 1")
    key_cols = {r["name"] for r in conn.execute("PRAGMA table_info(gateway_keys)")}
    conn.execute("CREATE TABLE IF NOT EXISTS test_traces(log_id INTEGER PRIMARY KEY REFERENCES gateway_usage_logs(id) ON DELETE CASCADE, owner INTEGER, expires INTEGER, payload BLOB)")
    if "sealed_key" not in key_cols:
        conn.execute("ALTER TABLE gateway_keys ADD COLUMN sealed_key BLOB")
    if "smart_adapt" not in key_cols:
        conn.execute("ALTER TABLE gateway_keys ADD COLUMN smart_adapt INTEGER NOT NULL DEFAULT 0")
    if "model_price_prefs" not in key_cols:
        conn.execute("ALTER TABLE gateway_keys ADD COLUMN model_price_prefs TEXT NOT NULL DEFAULT '{}'")
    log_cols = {r["name"] for r in conn.execute("PRAGMA table_info(gateway_usage_logs)")}
    for column, kind in (("request_id","TEXT"), ("price_snapshot","TEXT"), ("native_model","TEXT"), ("native_app","TEXT"), ("endpoint","TEXT"), ("is_stream","INTEGER"), ("reasoning_effort","TEXT")):
        if column not in log_cols:
            conn.execute(f"ALTER TABLE gateway_usage_logs ADD COLUMN {column} {kind}")
    if "upstream_cost_od" not in log_cols:
        conn.execute("ALTER TABLE gateway_usage_logs ADD COLUMN upstream_cost_od REAL NOT NULL DEFAULT 0")
    if "profit_od" not in log_cols:
        conn.execute("ALTER TABLE gateway_usage_logs ADD COLUMN profit_od REAL NOT NULL DEFAULT 0")
    if "pricing_source" not in log_cols:
        conn.execute("ALTER TABLE gateway_usage_logs ADD COLUMN pricing_source TEXT NOT NULL DEFAULT 'optimal'")
    if "billing_mode" not in log_cols:
        conn.execute("ALTER TABLE gateway_usage_logs ADD COLUMN billing_mode TEXT NOT NULL DEFAULT 'standard'")
    request_index = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_gw_logs_request_id'"
    ).fetchone()
    if request_index and " WHERE " in (request_index[0] or "").upper():
        duplicate = conn.execute(
            "SELECT 1 FROM gateway_usage_logs WHERE request_id IS NOT NULL "
            "GROUP BY request_id HAVING COUNT(*) > 1 LIMIT 1"
        ).fetchone()
        if not duplicate:
            conn.execute("DROP INDEX IF EXISTS idx_gw_logs_request_id")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_gw_logs_request_id ON gateway_usage_logs(request_id)")


_tables_ready: set[str] = set()
_tables_ready_lock = threading.Lock()


def _ensure_gateway_tables(conn: sqlite3.Connection) -> None:
    """Run one-time schema initialization per database path, not on every hot call."""
    path = str(db.DB_PATH)
    if path in _tables_ready:
        return
    with _tables_ready_lock:
        if path in _tables_ready:
            return
        init_gateway_tables(conn)
        _tables_ready.add(path)


def ensure_tables() -> None:
    if db.pg.configured():
        return
    with db.db() as conn:
        init_gateway_tables(conn)
        db.migrate_encrypt_secrets(conn)
        with _tables_ready_lock:
            _tables_ready.add(str(db.DB_PATH))


def _health_default() -> dict[str, Any]:
    return {
        "success_count": 0,
        "error_count": 0,
        "consecutive_errors": 0,
        "ewma_ms": 800.0,
        "ewma_ttft_ms": 400.0,
        "open_until": 0.0,
        "denied_until": 0.0,
    }


def _health_update(
    conn: sqlite3.Connection,
    account_id: int,
    scope_key: str,
    native_model: str,
    *,
    now: float,
    ok: bool | None = None,
    latency_ms: int = 0,
    ttft_ms: int = 0,
    threshold: int = 3,
    cooldown_sec: int = 60,
    deny: bool = False,
) -> dict[str, Any]:
    row = conn.execute(
        """SELECT success_count, error_count, consecutive_errors, ewma_ms, ewma_ttft_ms,
                  open_until, denied_until
           FROM gateway_health_state
           WHERE account_id=? AND scope_key=? AND native_model=?""",
        (account_id, scope_key, native_model),
    ).fetchone()
    state = dict(row) if row else _health_default()
    state["scope_key"] = scope_key
    state["native_model"] = native_model
    if deny:
        state["denied_until"] = max(float(state["denied_until"] or 0), now + 900.0)
    elif ok is True:
        alpha = 0.3 if state["success_count"] else 1.0
        state["ewma_ms"] = float(state["ewma_ms"]) + alpha * (
            max(1.0, float(latency_ms)) - float(state["ewma_ms"])
        )
        state["ewma_ttft_ms"] = float(state["ewma_ttft_ms"]) + alpha * (
            max(1.0, float(ttft_ms or latency_ms)) - float(state["ewma_ttft_ms"])
        )
        state["success_count"] = int(state["success_count"]) + 1
        state["consecutive_errors"] = 0
        state["open_until"] = 0.0
    elif ok is False:
        state["error_count"] = int(state["error_count"]) + 1
        state["consecutive_errors"] = int(state["consecutive_errors"]) + 1
        if state["consecutive_errors"] >= max(1, int(threshold)):
            state["open_until"] = max(float(state["open_until"] or 0), now + max(5, int(cooldown_sec)))
    else:
        return state
    conn.execute(
        """INSERT INTO gateway_health_state(
               account_id, scope_key, native_model, success_count, error_count,
               consecutive_errors, ewma_ms, ewma_ttft_ms, open_until, denied_until, updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(account_id, scope_key, native_model) DO UPDATE SET
               success_count=excluded.success_count,
               error_count=excluded.error_count,
               consecutive_errors=excluded.consecutive_errors,
               ewma_ms=excluded.ewma_ms,
               ewma_ttft_ms=excluded.ewma_ttft_ms,
               open_until=excluded.open_until,
               denied_until=excluded.denied_until,
               updated_at=excluded.updated_at""",
        (
            account_id, scope_key, native_model,
            int(state["success_count"]), int(state["error_count"]),
            int(state["consecutive_errors"]), float(state["ewma_ms"]), float(state["ewma_ttft_ms"]),
            float(state["open_until"] or 0), float(state["denied_until"] or 0), now,
        ),
    )
    return state


def apply_health_outcome(
    account_id: int,
    scope_key: str,
    native_model: str,
    *,
    ok: bool,
    latency_ms: int = 0,
    ttft_ms: int = 0,
    threshold: int = 3,
    cooldown_sec: int = 60,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Atomically update route and aggregate health state shared by all workers."""
    now = time.time()
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        db.pg.lock_scope(conn, ("health", int(account_id)))
        route_state = _health_update(
            conn, account_id, scope_key, native_model, now=now, ok=ok,
            latency_ms=latency_ms, ttft_ms=ttft_ms, threshold=threshold, cooldown_sec=cooldown_sec,
        )
        aggregate = _health_update(
            conn, account_id, "", "", now=now, ok=ok,
            latency_ms=latency_ms, ttft_ms=ttft_ms, threshold=threshold, cooldown_sec=cooldown_sec,
        )
        return route_state, aggregate


def deny_health_channel(account_id: int, scope_key: str, native_model: str) -> dict[str, Any]:
    now = time.time()
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        db.pg.lock_scope(conn, ("health", int(account_id)))
        return _health_update(
            conn, account_id, scope_key, native_model, now=now, deny=True
        )


def candidate_health_states(account_ids, scope_keys):
    """Read fresh circuit state for just this route, including possible tool follow-ups."""
    ids = sorted(set(account_ids))
    if not ids:
        return []
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        marks = ",".join("?" for _ in scope_keys)
        result = []
        for start in range(0, len(ids), 400):
            chunk = ids[start:start + 400]
            accounts = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""SELECT account_id, scope_key, native_model, success_count, error_count,
                           consecutive_errors, ewma_ms, ewma_ttft_ms, open_until, denied_until
                    FROM gateway_health_state
                    WHERE account_id IN ({accounts}) AND scope_key IN ({marks})""",
                [*chunk, *scope_keys],
            )
            result.extend(dict(row) for row in rows)
        return result


def load_health_states(limit: int = 20000) -> list[dict[str, Any]]:
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        rows = conn.execute(
            """SELECT account_id, scope_key, native_model, success_count, error_count,
                      consecutive_errors, ewma_ms, ewma_ttft_ms, open_until, denied_until
               FROM gateway_health_state ORDER BY updated_at DESC LIMIT ?""",
            (max(1, int(limit)),),
        ).fetchall()
        return [dict(row) for row in rows]


def consume_rpm(bucket: str, limit: int | None, now: float | None = None) -> bool:
    """Shared sliding-window RPM check across workers, serialized by SQLite."""
    if not limit or limit <= 0:
        return True
    now = time.time() if now is None else float(now)
    cutoff = now - 60.0
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        db.pg.lock_scope(conn, ("rpm", bucket))
        conn.execute("DELETE FROM gateway_rpm_events WHERE bucket=? AND ts<=?", (bucket, cutoff))
        if not getattr(conn, "postgres", False) and random.random() < 0.02:
            conn.execute("DELETE FROM gateway_rpm_events WHERE ts<=?", (cutoff,))
        count = conn.execute(
            "SELECT COUNT(*) FROM gateway_rpm_events WHERE bucket=?", (bucket,)
        ).fetchone()[0]
        if count >= int(limit):
            conn.commit()
            return False
        conn.execute("INSERT INTO gateway_rpm_events(bucket, ts) VALUES(?,?)", (bucket, now))
        conn.commit()
        return True


def _gateway_vault_paths():
    return (
        db.DATA_DIR / ".gateway-vault",
        db.DATA_DIR / ".gateway-vault.previous",
    )


def _read_vault_key_file(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise OSError("gateway vault key must be a regular file")
    return path.read_bytes()


def _compaction_fernets(create: bool = False):
    """Return current and previous compaction ciphers, current first."""
    path = db.DATA_DIR / ".gateway-vault"
    if create and not path.exists():
        _vault(create=True)
    ciphers = []
    for candidate in _gateway_vault_paths():
        try:
            raw = _read_vault_key_file(candidate)
        except OSError:
            continue
        try:
            key = base64.urlsafe_b64encode(
                hashlib.sha256(raw + b"odai-compaction-v1").digest()
            )
            ciphers.append(Fernet(key))
        except (ValueError, TypeError):
            continue
    if not ciphers:
        _read_vault_key_file(path)
    return ciphers


def _compaction_fernet(create: bool = False) -> Fernet:
    """Authenticated encryption for Responses Compact context, keyed separately from API-key vault."""
    return _compaction_fernets(create=create)[0]


def seal_compaction(text: str) -> str:
    payload = json.dumps({"v": 1, "text": str(text)}, ensure_ascii=False).encode("utf-8")
    return "odai1_" + _compaction_fernet(create=True).encrypt(payload).decode("ascii")


def unseal_compaction(token: str) -> str:
    if not isinstance(token, str) or not token.startswith("odai1_"):
        raise ValueError("压缩上下文格式无效，请重新生成")
    try:
        ciphers = _compaction_fernets()
    except OSError:
        raise ValueError("压缩上下文校验失败，请重新生成") from None
    for cipher in ciphers:
        try:
            raw = cipher.decrypt(token[6:].encode("ascii"))
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            continue
        if isinstance(data, dict) and data.get("v") == 1 and isinstance(data.get("text"), str):
            return data["text"]
    raise ValueError("压缩上下文校验失败，请重新生成")


def _vault(create=False):
    path = db.DATA_DIR / ".gateway-vault"
    if create and not path.exists():
        with tempfile.NamedTemporaryFile(dir=db.DATA_DIR) as tmp:
            tmp.write(Fernet.generate_key())
            tmp.flush()
            os.fsync(tmp.fileno())
            try:
                os.link(tmp.name, path)
            except FileExistsError:
                pass
    return Fernet(_read_vault_key_file(path))


def _vault_ciphers():
    ciphers = []
    for path in _gateway_vault_paths():
        try:
            raw = _read_vault_key_file(path)
        except OSError:
            continue
        try:
            ciphers.append(Fernet(raw))
        except (ValueError, TypeError):
            continue
    if not ciphers:
        _read_vault_key_file(_gateway_vault_paths()[0])
    return ciphers


def _vault_decrypt(token):
    last_error = None
    for cipher in _vault_ciphers():
        try:
            return cipher.decrypt(token)
        except InvalidToken as exc:
            last_error = exc
    if last_error is not None:
        raise last_error
    raise InvalidToken()


def owner_key_copy(key_id: int, user_id: int) -> str | None:
    with db.db() as conn:
        row = conn.execute("SELECT key_hash, sealed_key FROM gateway_keys WHERE id=? AND user_id=?",
                           (key_id, user_id)).fetchone()
    if not row or not row["sealed_key"]:
        return None
    try:
        raw = _vault_decrypt(row["sealed_key"]).decode()
    except (InvalidToken, OSError, ValueError):
        return None
    return raw if secrets.compare_digest(hash_api_key(raw), row["key_hash"]) else None


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _parse_json_list(raw: str | None) -> list[str]:
    try:
        parsed = json.loads(raw or "[]")
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except ValueError:
        pass
    return []


def _clean_opt_od(value: Any, label: str) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{label}必须是数字")
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{label}必须是数字") from None
    if not math.isfinite(num) or num < 0 or num > 1_000_000_000:
        raise ValueError(f"{label}必须大于等于 0")
    return round(num, 6)


def _clean_opt_count(value: Any, label: str, *, maximum: int = 10_000_000) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise ValueError(f"{label}必须是非负整数")
    try:
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError
        number = float(value)
        if not math.isfinite(number) or number != int(number):
            raise ValueError
        parsed = int(number)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{label}必须是非负整数") from None
    if parsed < 0 or parsed > maximum:
        raise ValueError(f"{label}必须是非负整数")
    return parsed


def _clean_opt_rpm(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("RPM 限流必须是整数")
    try:
        num = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("RPM 限流必须是整数") from None
    if num < 0 or num > 100000 or num != float(value):
        raise ValueError("RPM 限流应为 0–100000 的整数，0 表示不限")
    return num or None


def _key_quota(payload: dict[str, Any]) -> float | None:
    value = payload.get("quota_limit_od", payload.get("quota_od"))
    quota = _clean_opt_od(value, "总额度限制（OD币）")
    if quota == 0 and float(value) > 0:
        raise ValueError("额度至少为 0.000001 OD币")
    return quota or None


def normalize_ip_rules(rules: list[str] | str | None) -> list[str]:
    if rules is None:
        return []
    items = [s.strip() for s in rules.replace(",", "\n").splitlines()] if isinstance(rules, str) else [str(s).strip() for s in rules]
    out: list[str] = []
    for item in items:
        if not item:
            continue
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError:
            raise ValueError(f"无效的 IP 或 CIDR 规则：{item}") from None
        norm = str(net) if "/" in item else str(net.network_address)
        if norm not in out:
            out.append(norm)
    if len(out) > 100:
        raise ValueError("IP 白名单最多配置 100 条")
    return out


def normalize_model_list(models: list[str] | str | None) -> list[str]:
    if models is None:
        return []
    items = [s.strip() for s in models.replace(",", "\n").splitlines()] if isinstance(models, str) else [str(s).strip() for s in models]
    out: list[str] = []
    for item in items:
        if '*' not in item:
            item = registry.canonical(item)
        if item and item not in out:
            out.append(item[:128])
    if len(out) > 500:
        raise ValueError("模型限制列表最多配置 500 项")
    return out


def _period_starts() -> tuple[str, str]:
    now = db.now_cn()
    day_start = now.strftime("%Y-%m-%d 00:00:00")
    week_start = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d 00:00:00")
    return day_start, week_start


def get_group_spend(
    conn: sqlite3.Connection, group_id: int, *, include_total: bool = True
) -> dict[str, float]:
    day_start, week_start = _period_starts()
    row = conn.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN created_at >= ? THEN cost_od ELSE 0 END), 0) AS daily_od,
            COALESCE(SUM(cost_od), 0) AS weekly_od
        FROM gateway_usage_logs
        WHERE group_id = ? AND created_at >= ?
        """,
        (day_start, group_id, week_start),
    ).fetchone()
    total_od = 0.0
    if include_total:
        total_row = conn.execute(
            "SELECT COALESCE(SUM(cost_od), 0) AS total_od FROM gateway_usage_logs WHERE group_id = ?",
            (group_id,),
        ).fetchone()
        total_od = round(float(total_row["total_od"] or 0), 8)
    return {
        "daily_od": round(float(row["daily_od"] or 0), 8),
        "weekly_od": round(float(row["weekly_od"] or 0), 8),
        "total_od": total_od,
    }


def get_key_spend(conn: sqlite3.Connection, key_id: int) -> dict[str, float]:
    day_start, week_start = _period_starts()
    row = conn.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN created_at >= ? THEN cost_od ELSE 0 END), 0) AS daily_od,
            COALESCE(SUM(cost_od), 0) AS weekly_od
        FROM gateway_usage_logs
        WHERE key_id = ? AND created_at >= ?
        """,
        (day_start, key_id, week_start),
    ).fetchone()
    return {
        "daily_od": round(float(row["daily_od"] or 0), 8),
        "weekly_od": round(float(row["weekly_od"] or 0), 8),
    }


def get_key_usage_metrics(key_id: int) -> dict[str, dict[str, Any]]:
    """Aggregate completed request/token/cost counters for a gateway key (today & total)."""
    day_start, _ = _period_starts()
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_requests,
                COALESCE(SUM(CASE WHEN prompt_tokens > cache_read_tokens + cache_write_tokens
                    THEN prompt_tokens - cache_read_tokens - cache_write_tokens ELSE 0 END), 0) AS total_input,
                COALESCE(SUM(completion_tokens), 0) AS total_output,
                COALESCE(SUM(cache_read_tokens), 0) AS total_cache_read,
                COALESCE(SUM(cache_write_tokens), 0) AS total_cache_creation,
                COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS total_tokens,
                COALESCE(SUM(cost_od), 0) AS total_cost,
                COALESCE(SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END), 0) AS today_requests,
                COALESCE(SUM(CASE WHEN created_at >= ? THEN (
                    CASE WHEN prompt_tokens > cache_read_tokens + cache_write_tokens
                        THEN prompt_tokens - cache_read_tokens - cache_write_tokens ELSE 0 END
                ) ELSE 0 END), 0) AS today_input,
                COALESCE(SUM(CASE WHEN created_at >= ? THEN completion_tokens ELSE 0 END), 0) AS today_output,
                COALESCE(SUM(CASE WHEN created_at >= ? THEN cache_read_tokens ELSE 0 END), 0) AS today_cache_read,
                COALESCE(SUM(CASE WHEN created_at >= ? THEN cache_write_tokens ELSE 0 END), 0) AS today_cache_creation,
                COALESCE(SUM(CASE WHEN created_at >= ? THEN prompt_tokens + completion_tokens ELSE 0 END), 0) AS today_tokens,
                COALESCE(SUM(CASE WHEN created_at >= ? THEN cost_od ELSE 0 END), 0) AS today_cost
            FROM gateway_usage_logs
            WHERE key_id = ? AND status_code >= 200 AND status_code < 300
            """,
            (day_start, day_start, day_start, day_start, day_start, day_start, day_start, int(key_id)),
        ).fetchone()
    def _bucket(prefix: str) -> dict[str, Any]:
        actual = round(float(row[f"{prefix}_cost"] or 0), 8)
        return {
            "requests": int(row[f"{prefix}_requests"] or 0),
            "input_tokens": int(row[f"{prefix}_input"] or 0),
            "output_tokens": int(row[f"{prefix}_output"] or 0),
            "cache_read_tokens": int(row[f"{prefix}_cache_read"] or 0),
            "cache_creation_tokens": int(row[f"{prefix}_cache_creation"] or 0),
            "total_tokens": int(row[f"{prefix}_tokens"] or 0),
            "actual_cost": actual,
        }
    return {"today": _bucket("today"), "total": _bucket("total")}


# ---------------------------------------------------------------------------
# 账户分组 CRUD
# ---------------------------------------------------------------------------


def _serialize_group(
    conn: sqlite3.Connection, row: sqlite3.Row, *, include_spend: bool = True
) -> dict[str, Any]:
    gid = row["id"]
    members = []
    for m in conn.execute(
        """
        SELECT m.account_id, a.name AS account_name, a.app, a.profile AS account_profile,
               m.weight, m.priority, m.enabled, m.model_routes
        FROM account_group_members m
        JOIN accounts a ON a.id = m.account_id
        WHERE m.group_id = ?
        ORDER BY m.priority DESC, m.weight DESC, m.account_id ASC
        """,
        (gid,),
    ).fetchall():
        profile = db._json_loads(m["account_profile"], {})
        members.append({
            "account_id": m["account_id"],
            "account_name": m["account_name"],
            "app": m["app"],
            "weight": m["weight"],
            "priority": m["priority"],
            "enabled": bool(m["enabled"]),
            "model_routes": registry.public_routes(json.loads(m['model_routes'])),
            "_dots_enabled": bool(isinstance(profile, dict) and profile.get("official_auth_mode") == "chatgpt_oauth" and profile.get("dots_enabled") is True),
        })
    user_ids = [
        r["user_id"]
        for r in conn.execute(
            "SELECT user_id FROM group_user_access WHERE group_id = ? ORDER BY user_id ASC",
            (gid,),
        ).fetchall()
    ]
    from . import flash_variant as fv
    result = {
        "flash_variant": bool(row["flash_variant"]),
        "flash_style": row["flash_style"],
        "flash_config": fv.export_config(row["flash_config"] if "flash_config" in row.keys() else "{}", legacy_style=row["flash_style"]),
        "price_factor": sanitize_price_factor(row["price_factor"], context="分组倍率"),
        "id": gid,
        "name": row["name"],
        "description": row["description"],
        "visibility": row["visibility"],
        "daily_limit_od": row["daily_limit_od"],
        "weekly_limit_od": row["weekly_limit_od"],
        "rpm_limit": row["rpm_limit"],
        "allowed_models": normalize_model_list(_parse_json_list(row["allowed_models"])),
        "strategy": row["strategy"],
        "enabled": bool(row["enabled"]),
        "members": members,
        "allowed_user_ids": user_ids,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if include_spend:
        result["spend"] = get_group_spend(conn, gid)
    return result


def list_groups(*, user_id: int | None = None, is_superadmin: bool = True) -> list[dict[str, Any]]:
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        if is_superadmin:
            rows = conn.execute("SELECT * FROM account_groups ORDER BY id ASC").fetchall()
        else:
            rows = conn.execute(
                """
                SELECT g.id, g.name, g.description, g.visibility, g.price_factor,
                       (SELECT COUNT(*) FROM account_group_members m
                        WHERE m.group_id = g.id AND m.enabled = 1) AS member_count
                FROM account_groups g
                WHERE g.enabled = 1 AND (
                    g.visibility = 'public'
                    OR EXISTS (SELECT 1 FROM group_user_access a WHERE a.group_id = g.id AND a.user_id = ?)
                )
                ORDER BY g.id ASC
                """,
                (user_id,),
            ).fetchall()
            out = []
            for row in rows:
                item = dict(row)
                item["price_factor"] = sanitize_price_factor(
                    item.get("price_factor"), context="分组倍率"
                )
                out.append(item)
            return out
        return [_serialize_group(conn, r) for r in rows]


def get_group(
    group_id: int, *, include_spend: bool = True, settings: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    health_rows = []
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        row = conn.execute("SELECT * FROM account_groups WHERE id = ?", (group_id,)).fetchone()
        if not row:
            return None
        group = _serialize_group(conn, row, include_spend=include_spend)
        by_id = {m["account_id"]: m for m in group["members"]}
        paused_map = db.dispatch_paused_many(conn, list(by_id))
        for aid, member in by_id.items():
            member["_paused"] = bool(paused_map.get(aid, False))
        for hold in conn.execute("""SELECT b.account_id,b.model,b.until_ts,b.result
            FROM model_variant_backoff b JOIN account_group_members m ON b.account_id=m.account_id
            WHERE m.group_id=? AND b.until_ts>?""", (group_id, int(time.time()))):
            member = by_id[hold["account_id"]]
            member.setdefault("_holds", {})[hold["model"]] = dict(
                until=hold["until_ts"], reason="模型冷却 " + hold["result"])
        try:
            health_rows = conn.execute("""
                SELECT m.account_id, a.enabled_test, a.rules,
                       r.status AS health_status, r.created_at AS health_at
                FROM account_group_members m
                JOIN accounts a ON a.id = m.account_id
                LEFT JOIN runs r ON r.id = (
                    SELECT id FROM runs WHERE account_id = a.id AND kind = 'chat'
                    ORDER BY id DESC LIMIT 1
                )
                WHERE m.group_id = ?
            """, (group_id,)).fetchall()
        except sqlite3.Error:
            health_rows = []
    if health_rows:
        if settings is None:
            try:
                settings = db.load_settings()
            except Exception:
                settings = {}
        for r in health_rows:
            member = by_id.get(r["account_id"])
            if member is None:
                continue
            monitored = False
            if settings:
                try:
                    rules = db._json_loads(r["rules"], {})
                    rule = db.effective_rule(settings, {
                        "rules": rules,
                        "enabled_test": bool(r["enabled_test"]),
                    }, "test")
                    monitored = bool(rule.get("enabled")) and rule.get("test_type") == "model"
                except (KeyError, TypeError, ValueError):
                    monitored = False
            status = r["health_status"]
            state = "unknown"
            if monitored and status:
                if status in ("success", "already"):
                    state = "healthy"
                elif status == "failed":
                    state = "unhealthy"
            member["_health"] = {
                "state": state,
                "monitored": monitored,
                "status": status,
                "checked_at": r["health_at"],
            }
    return group


def user_can_access_group(group_id: int, user_id: int, is_superadmin: bool) -> bool:
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        return _can_access_group(conn, group_id, user_id, is_superadmin)


def _can_access_group(conn, group_id, user_id, is_superadmin):
    row = conn.execute("SELECT visibility, enabled FROM account_groups WHERE id = ?", (group_id,)).fetchone()
    if not row or not row["enabled"]:
        return False
    if is_superadmin or row["visibility"] == "public":
        return True
    access = conn.execute(
        "SELECT 1 FROM group_user_access WHERE group_id = ? AND user_id = ?",
        (group_id, user_id),
    ).fetchone()
    return access is not None


def _replace_group_relations(
    conn: sqlite3.Connection,
    group_id: int,
    members: list[dict[str, Any]] | None,
    allowed_user_ids: list[int] | None,
) -> None:
    if members is not None:
        ids = {int(m["account_id"]) for m in members}
        unavailable = ids - db.group_assignable_ids(conn, ids, lock=True)
        if unavailable:
            raise ValueError(f"账户 #{min(unavailable)} 未通过审核、已撤回或已删除，不能绑定分组")
        current = {r['account_id']: r['model_routes'] for r in conn.execute(
            'SELECT account_id,model_routes FROM account_group_members WHERE group_id=?', (group_id,))}
        conn.execute("DELETE FROM account_group_members WHERE group_id = ?", (group_id,))
        for m in members:
            aid = int(m["account_id"])
            weight = max(1, min(1000, int(m.get("weight", 100))))
            priority = max(-100, min(100, int(m.get("priority", 0))))
            enabled = 1 if m.get("enabled", True) else 0
            routes = current.get(aid, '{}')
            if 'model_routes' in m:
                mapping = m['model_routes']
                if not isinstance(mapping, dict) or len(mapping) > 500 or any(
                    not isinstance(x, str) or not x.strip() or len(x) > 160
                    for pair in mapping.items() for x in pair
                ):
                    raise ValueError('分组模型映射无效')
                routes = json.dumps({k.strip().lower(): v.strip() for k, v in mapping.items()})
            conn.execute(
                "INSERT INTO account_group_members(group_id, account_id, weight, priority, enabled, model_routes) VALUES(?,?,?,?,?,?) ON CONFLICT(group_id,account_id) DO UPDATE SET weight=excluded.weight,priority=excluded.priority,enabled=excluded.enabled,model_routes=excluded.model_routes",
                (group_id, aid, weight, priority, enabled, routes),
            )
    if allowed_user_ids is not None:
        conn.execute("DELETE FROM group_user_access WHERE group_id = ?", (group_id,))
        for uid in allowed_user_ids:
            conn.execute(
                "INSERT OR IGNORE INTO group_user_access(group_id, user_id) VALUES(?,?)",
                (group_id, int(uid)),
            )


def _set_factor(conn, gid, payload):
    if "flash_variant" in payload:
        if type(payload["flash_variant"]) is not bool:
            raise ValueError("模型开关必须为布尔值")
        conn.execute("UPDATE account_groups SET flash_variant=? WHERE id=?", (int(payload["flash_variant"]), gid))
    if "flash_style" in payload:
        style = payload["flash_style"]
        if not isinstance(style, str) or len(style) > 1000:
            raise ValueError("回复风格最多 1000 字")
        conn.execute("UPDATE account_groups SET flash_style=? WHERE id=?", (style.strip(), gid))
    if "flash_config" in payload:
        from . import flash_variant as fv
        cfg = fv.validate_config(payload["flash_config"])
        conn.execute("UPDATE account_groups SET flash_config=? WHERE id=?", (json.dumps(cfg, ensure_ascii=False), gid))
    if "price_factor" in payload:
        factor = payload["price_factor"]
        if (type(factor) not in (float, int) or not math.isfinite(factor)
                or not 0 <= factor <= 1000 or round(factor, 6) != factor):
            raise ValueError("分组倍率应为 0 到 1000，最多六位小数")
        conn.execute("UPDATE account_groups SET price_factor=? WHERE id=?", (factor, gid))


def create_group(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()[:64]
    if not name:
        raise ValueError("分组名称不能为空")
    visibility = str(payload.get("visibility") or "public").strip().lower()
    if visibility not in VALID_VISIBILITY:
        raise ValueError("分组可见性只能是 public 或 exclusive")
    strategy = str(payload.get("strategy") or "smart").strip().lower()
    if strategy not in VALID_STRATEGIES:
        raise ValueError("调度策略无效")
    daily = _clean_opt_od(payload.get("daily_limit_od"), "日限额")
    weekly = _clean_opt_od(payload.get("weekly_limit_od"), "周限额")
    rpm = _clean_opt_rpm(payload.get("rpm_limit"))
    models = normalize_model_list(payload.get("allowed_models"))
    now = db.now_str()
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        try:
            cur = conn.execute(
                """
                INSERT INTO account_groups(
                    name, description, visibility, daily_limit_od, weekly_limit_od,
                    rpm_limit, allowed_models, strategy, enabled, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    name,
                    str(payload.get("description") or "").strip()[:240],
                    visibility,
                    daily,
                    weekly,
                    rpm,
                    json.dumps(models, ensure_ascii=False),
                    strategy,
                    1 if payload.get("enabled", True) else 0,
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"分组名称“{name}”已存在") from None
        gid = int(cur.lastrowid)
        _set_factor(conn, gid, payload)
        _replace_group_relations(conn, gid, payload.get("members"), payload.get("allowed_user_ids"))
        row = conn.execute("SELECT * FROM account_groups WHERE id = ?", (gid,)).fetchone()
        return _serialize_group(conn, row)


def update_group(group_id: int, payload: dict[str, Any]) -> dict[str, Any] | None:
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        existing = conn.execute("SELECT * FROM account_groups WHERE id = ?", (group_id,)).fetchone()
        if not existing:
            return None
        name = str(payload.get("name", existing["name"]) or "").strip()[:64]
        if not name:
            raise ValueError("分组名称不能为空")
        visibility = str(payload.get("visibility", existing["visibility"]) or "public").strip().lower()
        if visibility not in VALID_VISIBILITY:
            raise ValueError("分组可见性只能是 public 或 exclusive")
        strategy = str(payload.get("strategy", existing["strategy"]) or "smart").strip().lower()
        if strategy not in VALID_STRATEGIES:
            raise ValueError("调度策略无效")
        daily = _clean_opt_od(payload["daily_limit_od"], "日限额") if "daily_limit_od" in payload else existing["daily_limit_od"]
        weekly = _clean_opt_od(payload["weekly_limit_od"], "周限额") if "weekly_limit_od" in payload else existing["weekly_limit_od"]
        rpm = _clean_opt_rpm(payload["rpm_limit"]) if "rpm_limit" in payload else existing["rpm_limit"]
        models_json = (
            json.dumps(normalize_model_list(payload["allowed_models"]), ensure_ascii=False)
            if "allowed_models" in payload
            else existing["allowed_models"]
        )
        enabled = int(bool(payload["enabled"])) if "enabled" in payload else existing["enabled"]
        desc = str(payload["description"]).strip()[:240] if "description" in payload else existing["description"]
        try:
            conn.execute(
                """
                UPDATE account_groups
                SET name=?, description=?, visibility=?, daily_limit_od=?, weekly_limit_od=?,
                    rpm_limit=?, allowed_models=?, strategy=?, enabled=?, updated_at=?
                WHERE id=?
                """,
                (name, desc, visibility, daily, weekly, rpm, models_json, strategy, enabled, db.now_str(), group_id),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"分组名称“{name}”已存在") from None
        _set_factor(conn, group_id, payload)
        _replace_group_relations(conn, group_id, payload.get("members"), payload.get("allowed_user_ids"))
        row = conn.execute("SELECT * FROM account_groups WHERE id = ?", (group_id,)).fetchone()
        return _serialize_group(conn, row)


def delete_group(group_id: int) -> bool:
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        cur = conn.execute("DELETE FROM account_groups WHERE id = ?", (group_id,))
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# 用户 API Key CRUD
# ---------------------------------------------------------------------------


ROUTE_MODES = ("balanced", "cache", "price", "speed", "stable")


def _parse_price_prefs(raw: str | None) -> dict[str, str]:
    try:
        values = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    if not isinstance(values, dict):
        return {}
    # Legacy numeric account preferences are no longer sent to clients or used for routing.
    out: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(key, str) or not key.strip():
            continue
        model_id = registry.canonical(key.strip()[:160])
        if not model_id:
            continue
        if value in ROUTE_MODES:
            out[model_id] = value
        elif isinstance(value, bool):
            continue
        elif isinstance(value, int) and value > 0:
            out[model_id] = "balanced"
        elif isinstance(value, dict) and value.get("account_id") is not None:
            out[model_id] = "balanced"
        elif isinstance(value, str) and value.isdigit() and int(value) > 0:
            out[model_id] = "balanced"
    return out


def _serialize_key(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    spend = get_key_spend(conn, row["id"])
    keys = row.keys()
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "username": row["username"] if "username" in keys else "",
        "group_id": row["group_id"],
        "group_name": row["group_name"] if "group_name" in keys else "",
        "name": row["name"],
        "key_prefix": row["key_prefix"],
        "can_copy": bool(row["sealed_key"]),
        "allowed_ips": _parse_json_list(row["allowed_ips"]),
        "allowed_models": normalize_model_list(_parse_json_list(row["allowed_models"])),
        "smart_adapt": bool(row["smart_adapt"]),
        "model_price_prefs": _parse_price_prefs(row["model_price_prefs"] if "model_price_prefs" in keys else "{}"),
        "quota_limit_od": row["quota_limit_od"],
        "daily_limit_od": row["daily_limit_od"],
        "weekly_limit_od": row["weekly_limit_od"],
        "used_od": round(float(row["used_od"] or 0), 8),
        "daily_used_od": spend["daily_od"],
        "weekly_used_od": spend["weekly_od"],
        "rpm_limit": row["rpm_limit"],
        "expires_at": row["expires_at"],
        "enabled": bool(row["enabled"]),
        "last_used_at": row["last_used_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _smart_adapt(payload, default=False):
    flag = payload.get("smart_adapt", bool(default))
    if type(flag) is not bool:
        raise ValueError("智能适配必须为布尔值")
    return int(flag)


def create_gateway_key(user_id: int, payload: dict[str, Any], *, is_superadmin: bool = False) -> tuple[dict[str, Any], str]:
    group_id = int(payload.get("group_id") or 0)
    if not user_can_access_group(group_id, user_id, is_superadmin):
        raise ValueError("无权使用该分组创建 API Key，或分组已停用")
    name = str(payload.get("name") or "").strip()[:64]
    if not name:
        raise ValueError("Key 名称不能为空")
    ips = normalize_ip_rules(payload.get("allowed_ips"))
    models = normalize_model_list(payload.get("allowed_models"))
    quota = _key_quota(payload)
    daily = _clean_opt_od(payload.get("daily_limit_od"), "日限额（OD币）")
    weekly = _clean_opt_od(payload.get("weekly_limit_od"), "周限额（OD币）")
    rpm = _clean_opt_rpm(payload.get("rpm_limit"))
    expires_at = str(payload.get("expires_at") or "").strip()[:32] or None
    raw_key = "sk-od-" + secrets.token_urlsafe(32)
    prefix = raw_key[:12] + "..." + raw_key[-4:]
    now = db.now_str()
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        cur = conn.execute(
            """
            INSERT INTO gateway_keys(
                user_id, group_id, name, key_prefix, key_hash, allowed_ips, allowed_models,
                quota_limit_od, daily_limit_od, weekly_limit_od, used_od, rpm_limit,
                expires_at, enabled, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?,1,?,?)
            """,
            (
                user_id,
                group_id,
                name,
                prefix,
                hash_api_key(raw_key),
                json.dumps(ips, ensure_ascii=False),
                json.dumps(models, ensure_ascii=False),
                quota,
                daily,
                weekly,
                rpm,
                expires_at,
                now,
                now,
            ),
        )
        conn.execute("UPDATE gateway_keys SET sealed_key=?, smart_adapt=? WHERE id=?",
                     (_vault(create=True).encrypt(raw_key.encode()), _smart_adapt(payload, default=True), cur.lastrowid))
        row = conn.execute(
            """
            SELECT k.*, g.name AS group_name, u.username AS username
            FROM gateway_keys k
            JOIN account_groups g ON g.id = k.group_id
            JOIN users u ON u.id = k.user_id
            WHERE k.id = ?
            """,
            (int(cur.lastrowid),),
        ).fetchone()
        result = _serialize_key(conn, row)
    from . import wallet_hub
    wallet_hub.notify(user_id)
    return result, raw_key


def list_gateway_keys(*, user_id: int | None = None) -> list[dict[str, Any]]:
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        if user_id is None:
            rows = conn.execute(
                """
                SELECT k.*, g.name AS group_name, u.username AS username
                FROM gateway_keys k
                JOIN account_groups g ON g.id = k.group_id
                JOIN users u ON u.id = k.user_id
                ORDER BY k.id DESC
                """
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT k.*, g.name AS group_name, u.username AS username
                FROM gateway_keys k
                JOIN account_groups g ON g.id = k.group_id
                JOIN users u ON u.id = k.user_id
                WHERE k.user_id = ?
                ORDER BY k.id DESC
                """,
                (user_id,),
            ).fetchall()
        return [_serialize_key(conn, r) for r in rows]


def update_gateway_key(key_id: int, payload: dict[str, Any], *, user_id: int | None = None) -> dict[str, Any] | None:
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        row = conn.execute("SELECT * FROM gateway_keys WHERE id = ?", (key_id,)).fetchone()
        if not row:
            return None
        if user_id is not None and row["user_id"] != user_id:
            return None
        group_id = int(payload.get("group_id", row["group_id"]) or 0)
        changed_group = group_id != row["group_id"]
        if changed_group:
            owner = conn.execute("SELECT role FROM users WHERE id=?", (row["user_id"],)).fetchone()
            if not owner or not _can_access_group(conn, group_id, row["user_id"], owner["role"] == "superadmin"):
                raise ValueError("无权使用该分组，或分组已停用")
        name = str(payload.get("name", row["name"]) or "").strip()[:64]
        if not name:
            raise ValueError("Key 名称不能为空")
        ips_json = (
            json.dumps(normalize_ip_rules(payload["allowed_ips"]), ensure_ascii=False)
            if "allowed_ips" in payload
            else row["allowed_ips"]
        )
        models_json = (
            json.dumps(normalize_model_list(payload["allowed_models"]), ensure_ascii=False)
            if "allowed_models" in payload
            else row["allowed_models"]
        )
        quota = _key_quota(payload) if "quota_limit_od" in payload or "quota_od" in payload else row["quota_limit_od"]
        daily = _clean_opt_od(payload["daily_limit_od"], "日限额（OD币）") if "daily_limit_od" in payload else row["daily_limit_od"]
        weekly = _clean_opt_od(payload["weekly_limit_od"], "周限额（OD币）") if "weekly_limit_od" in payload else row["weekly_limit_od"]
        rpm = _clean_opt_rpm(payload["rpm_limit"]) if "rpm_limit" in payload else row["rpm_limit"]
        expires_at = (str(payload["expires_at"]).strip()[:32] or None) if "expires_at" in payload else row["expires_at"]
        enabled = int(bool(payload["enabled"])) if "enabled" in payload else row["enabled"]
        prefs_json = (
            json.dumps(_parse_price_prefs(json.dumps(payload["model_price_prefs"])), ensure_ascii=False)
            if "model_price_prefs" in payload
            else (row["model_price_prefs"] if "model_price_prefs" in row.keys() else "{}")
        )
        conn.execute(
            """
            UPDATE gateway_keys
            SET group_id=?, name=?, allowed_ips=?, allowed_models=?, model_price_prefs=?, smart_adapt=?, quota_limit_od=?, daily_limit_od=?,
                weekly_limit_od=?, rpm_limit=?, expires_at=?, enabled=?, updated_at=?
            WHERE id=?
            """,
            (group_id, name, ips_json, models_json, "{}" if changed_group else prefs_json, _smart_adapt(payload, row["smart_adapt"]), quota, daily, weekly, rpm, expires_at, enabled, db.now_str(), key_id),
        )
        updated = conn.execute(
            """
            SELECT k.*, g.name AS group_name, u.username AS username
            FROM gateway_keys k
            JOIN account_groups g ON g.id = k.group_id
            JOIN users u ON u.id = k.user_id
            WHERE k.id = ?
            """,
            (key_id,),
        ).fetchone()
        return _serialize_key(conn, updated)


def delete_gateway_key(key_id: int, *, user_id: int | None = None) -> bool:
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        owner = conn.execute("SELECT user_id FROM gateway_keys WHERE id = ?", (key_id,)).fetchone()
        if user_id is None:
            cur = conn.execute("DELETE FROM gateway_keys WHERE id = ?", (key_id,))
        else:
            cur = conn.execute("DELETE FROM gateway_keys WHERE id = ? AND user_id = ?", (key_id, user_id))
        deleted = cur.rowcount > 0
    if deleted and owner:
        from . import wallet_hub
        wallet_hub.notify(owner['user_id'])
    return deleted


_KEY_LOOKUP_SQL = """
    SELECT k.*, g.name AS group_name, g.enabled AS group_enabled,
           g.price_factor AS group_price_factor,
           g.daily_limit_od AS group_daily_limit_od,
           g.weekly_limit_od AS group_weekly_limit_od,
           g.rpm_limit AS group_rpm_limit,
           g.allowed_models AS group_allowed_models, g.flash_variant, g.flash_style, g.flash_config,
           g.strategy AS group_strategy,
           u.username AS username, u.enabled AS user_enabled,
           u.content_audit AS audit_state, u.role AS user_role, u.balance_od AS user_balance_od
    FROM gateway_keys k
    JOIN account_groups g ON g.id = k.group_id
    JOIN users u ON u.id = k.user_id
"""


def _serialize_key_lookup(conn, row, *, limits_only=False) -> dict[str, Any]:
    from . import flash_variant as fv
    has_key_limit = row["daily_limit_od"] is not None or row["weekly_limit_od"] is not None
    has_group_limit = row["group_daily_limit_od"] is not None or row["group_weekly_limit_od"] is not None
    key_spend = get_key_spend(conn, row["id"]) if not limits_only or has_key_limit else None
    group_spend = get_group_spend(conn, row["group_id"], include_total=False) if not limits_only or has_group_limit else None
    keys = row.keys()
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "username": row["username"],
        "_history": history.context(conn, row["id"], row["user_id"], row["group_id"]),
        "trace_enabled": row["audit_state"] == "active",
        "user_role": row["user_role"] if "user_role" in keys else "viewer",
        "user_balance_od": round(float(row["user_balance_od"] or 0), 8),
        "user_disabled": not bool(row["user_enabled"]),
        "group_id": row["group_id"],
        "group_name": row["group_name"],
        "group_enabled": bool(row["group_enabled"]),
        "group_price_factor": (
            1.0 if ("group_price_factor" not in keys or row["group_price_factor"] is None)
            else round(float(row["group_price_factor"]), 6)
        ),
        "group_daily_limit_od": row["group_daily_limit_od"],
        "group_weekly_limit_od": row["group_weekly_limit_od"],
        "group_rpm_limit": row["group_rpm_limit"],
        "group_allowed_models": normalize_model_list(_parse_json_list(row["group_allowed_models"])),
        "flash_variant": bool(row["flash_variant"]),
        "flash_style": row["flash_style"],
        "flash_config": fv.parse_raw_config(row["flash_config"] if "flash_config" in keys else "{}"),
        "group_strategy": row["group_strategy"],
        "name": row["name"],
        "allowed_ips": _parse_json_list(row["allowed_ips"]),
        "allowed_models": normalize_model_list(_parse_json_list(row["allowed_models"])),
        "smart_adapt": bool(row["smart_adapt"]),
        "model_price_prefs": _parse_price_prefs(row["model_price_prefs"] if "model_price_prefs" in keys else "{}"),
        "quota_limit_od": row["quota_limit_od"],
        "daily_limit_od": row["daily_limit_od"],
        "weekly_limit_od": row["weekly_limit_od"],
        "used_od": round(float(row["used_od"] or 0), 8),
        "daily_used_od": key_spend["daily_od"] if key_spend else None,
        "weekly_used_od": key_spend["weekly_od"] if key_spend else None,
        "group_daily_used_od": group_spend["daily_od"] if group_spend else None,
        "group_weekly_used_od": group_spend["weekly_od"] if group_spend else None,
        "rpm_limit": row["rpm_limit"],
        "expires_at": row["expires_at"],
        "enabled": bool(row["enabled"]),
    }


def lookup_gateway_key(raw_key: str, *, limits_only=False) -> dict[str, Any] | None:
    if not raw_key or not raw_key.startswith("sk-od-"):
        return None
    digest = hash_api_key(raw_key)
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        row = conn.execute(
            _KEY_LOOKUP_SQL + """
            WHERE k.key_hash = ? AND (g.visibility = 'public' OR u.role = 'superadmin'
                OR EXISTS (SELECT 1 FROM group_user_access a WHERE a.group_id=g.id AND a.user_id=u.id))
            """,
            (digest,),
        ).fetchone()
        if not row:
            return None
        return _serialize_key_lookup(conn, row, limits_only=limits_only)


def lookup_gateway_key_by_id(key_id: int, *, user_id: int, limits_only=False) -> dict[str, Any] | None:
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        row = conn.execute(
            _KEY_LOOKUP_SQL + """
            WHERE k.id = ? AND k.user_id = ? AND (g.visibility = 'public' OR u.role = 'superadmin'
                OR EXISTS (SELECT 1 FROM group_user_access a WHERE a.group_id=g.id AND a.user_id=u.id))
            """,
            (int(key_id), int(user_id)),
        ).fetchone()
        if not row:
            return None
        return _serialize_key_lookup(conn, row, limits_only=limits_only)


def get_usage_log_summary(log_id: int, *, user_id: int) -> dict[str, Any] | None:
    """Return non-sensitive user-facing usage metrics for a single recorded gateway log."""
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        row = conn.execute(
            """
            SELECT id, status_code, cost_od, prompt_tokens, completion_tokens,
                   cache_read_tokens, cache_write_tokens, latency_ms, ttft_ms,
                   endpoint, reasoning_effort, error
            FROM gateway_usage_logs
            WHERE id = ? AND user_id = ?
            """,
            (int(log_id), int(user_id)),
        ).fetchone()
        return redact_log(dict(row)) if row else None


# ---------------------------------------------------------------------------
# 模型价格表（官方同步 + 超管覆盖）
# ---------------------------------------------------------------------------


def _listed_price_row(row: sqlite3.Row) -> dict[str, Any]:
    pairs = [
        _sanitize_stored_rate(row["input_per_m"], "input_per_m"),
        _sanitize_stored_rate(row["output_per_m"], "output_per_m"),
        _sanitize_stored_rate(row["cache_read_per_m"], "cache_read_per_m"),
        _sanitize_stored_rate(row["cache_write_per_m"], "cache_write_per_m"),
    ]
    return {
        "model_id": row["model_id"],
        "provider": row["provider"],
        "input_per_m": pairs[0][0],
        "output_per_m": pairs[1][0],
        "cache_read_per_m": pairs[2][0],
        "cache_write_per_m": pairs[3][0],
        "context_window": row["context_window"],
        "max_output": row["max_output"],
        "source": row["source"],
        "is_override": bool(row["is_override"]),
        "updated_at": row["updated_at"],
        **({"price_sanitized": True} if any(item[1] for item in pairs) else {}),
    }


def list_model_prices(*, search: str = "", overrides_only: bool = False, limit: int = 200, offset: int = 0) -> dict[str, Any]:
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        clauses: list[str] = []
        params: list[Any] = []
        if search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(model_id LIKE ? OR provider LIKE ?)")
            params.extend([like, like])
        if overrides_only:
            clauses.append("is_override = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total = conn.execute(f"SELECT COUNT(*) AS c FROM model_prices {where}", params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM model_prices {where} ORDER BY is_override DESC, (source='deepseek') DESC, model_id ASC LIMIT ? OFFSET ?",
            [*params, max(1, min(1000, limit)), max(0, offset)],
        ).fetchall()
        return {
            "total": int(total),
            "items": [_listed_price_row(r) for r in rows],
        }

def _read_model_price_row(conn: sqlite3.Connection, model_id: str) -> dict[str, Any] | None:
    _ensure_gateway_tables(conn)
    r = conn.execute("SELECT * FROM model_prices WHERE model_id = ?", (model_id,)).fetchone()
    return dict(r) if r else None


def get_model_price_row(model_id: str, *, conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
    if conn is not None:
        return _read_model_price_row(conn, model_id)
    with db.db() as c:
        return _read_model_price_row(c, model_id)


def upsert_model_price_override(model_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    mid = registry.canonical(model_id)[:160]
    if not mid:
        raise ValueError("模型 ID 不能为空")
    inp = _clean_opt_od(payload.get("input_per_m", 0), "输入单价（OD币/1M）") or 0.0
    out = _clean_opt_od(payload.get("output_per_m", 0), "输出单价（OD币/1M）") or 0.0
    cr = _clean_opt_od(payload.get("cache_read_per_m", 0), "缓存读取单价") or 0.0
    cw = _clean_opt_od(payload.get("cache_write_per_m", 0), "缓存写入单价") or 0.0
    ctx = _clean_opt_count(payload.get("context_window"), "上下文窗口")
    max_out = _clean_opt_count(payload.get("max_output"), "最大输出")
    provider = str(registry.vendor(mid) or payload.get("provider") or "custom").strip()[:64]
    now = db.now_str()
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        conn.execute(
            """
            INSERT INTO model_prices(
                model_id, provider, input_per_m, output_per_m, cache_read_per_m,
                cache_write_per_m, context_window, max_output, source, is_override, updated_at
            ) VALUES(?,?,?,?,?,?,?,?, 'manual', 1, ?)
            ON CONFLICT(model_id) DO UPDATE SET
                provider=excluded.provider,
                input_per_m=excluded.input_per_m,
                output_per_m=excluded.output_per_m,
                cache_read_per_m=excluded.cache_read_per_m,
                cache_write_per_m=excluded.cache_write_per_m,
                context_window=CASE WHEN excluded.context_window > 0 THEN excluded.context_window ELSE model_prices.context_window END,
                max_output=CASE WHEN excluded.max_output > 0 THEN excluded.max_output ELSE model_prices.max_output END,
                source='manual',
                is_override=1,
                updated_at=excluded.updated_at
            """,
            (mid, provider, inp, out, cr, cw, ctx, max_out, now),
        )
        r = conn.execute("SELECT * FROM model_prices WHERE model_id = ?", (mid,)).fetchone()
        return {**dict(r), "is_override": bool(r["is_override"])}


def delete_model_price(model_id: str) -> bool:
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        cur = conn.execute("DELETE FROM model_prices WHERE model_id = ?", (model_id,))
        return cur.rowcount > 0


def bulk_upsert_official_prices(rows: list[dict[str, Any]]) -> dict[str, int]:
    """同步官方价格：仅更新非超管覆盖项（is_override = 0），绝不冲掉超管单独设定。"""
    now = db.now_str()
    inserted_or_updated = 0
    skipped_overrides = 0
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        override_ids = {
            r["model_id"]
            for r in conn.execute("SELECT model_id FROM model_prices WHERE is_override = 1").fetchall()
        }
        batch = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("model_id") or "").strip()[:160]
            if not mid:
                continue
            if mid in override_ids:
                skipped_overrides += 1
                continue
            try:
                rates = []
                for field in ("input_per_m", "output_per_m", "cache_read_per_m", "cache_write_per_m"):
                    raw = item.get(field, 0)
                    if isinstance(raw, bool):
                        raise ValueError(field)
                    number = float(raw or 0)
                    if not math.isfinite(number) or number < 0 or number > MAX_RATE_PER_M:
                        raise ValueError(field)
                    rates.append(round(number, 6))
                context_window = _clean_opt_count(item.get("context_window"), "上下文窗口")
                max_output = _clean_opt_count(item.get("max_output"), "最大输出")
            except (TypeError, ValueError, OverflowError):
                log.warning("pricing sync: skipped invalid price row %s", mid)
                continue
            batch.append(
                (
                    mid,
                    str(item.get("provider") or "")[:64],
                    rates[0],
                    rates[1],
                    rates[2],
                    rates[3],
                    context_window,
                    max_output,
                    str(item.get("source") or "litellm")[:32],
                    now,
                )
            )
        conn.executemany(
            """
            INSERT INTO model_prices(
                model_id, provider, input_per_m, output_per_m, cache_read_per_m,
                cache_write_per_m, context_window, max_output, source, is_override, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?, 0, ?)
            ON CONFLICT(model_id) DO UPDATE SET
                provider=excluded.provider,
                input_per_m=excluded.input_per_m,
                output_per_m=excluded.output_per_m,
                cache_read_per_m=excluded.cache_read_per_m,
                cache_write_per_m=excluded.cache_write_per_m,
                context_window=excluded.context_window,
                max_output=excluded.max_output,
                source=excluded.source,
                updated_at=excluded.updated_at
            WHERE model_prices.is_override = 0
            """,
            batch,
        )
        inserted_or_updated = len(batch)
    return {"synced": inserted_or_updated, "skipped_overrides": skipped_overrides}


# ---------------------------------------------------------------------------
# 用量日志与 OD币扣费
# ---------------------------------------------------------------------------


class SettlementError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


def _hold_sums(conn: sqlite3.Connection, key_id: int, user_id: int, group_id: int):
    return conn.execute("""
        SELECT COALESCE(SUM(amount_od) FILTER (WHERE user_id=?), 0) AS user_od,
               COALESCE(SUM(amount_od) FILTER (WHERE key_id=?), 0) AS key_od,
               COALESCE(SUM(amount_od) FILTER (WHERE group_id=?), 0) AS group_od
        FROM gateway_charge_holds WHERE expires_at > ?
    """, (user_id, key_id, group_id, int(time.time()))).fetchone()


def _available_charge(conn: sqlite3.Connection, key_id: int, user_id: int, group_id: int) -> float | None:
    row = conn.execute("""
        SELECT k.quota_limit_od, k.used_od, k.daily_limit_od, k.weekly_limit_od,
               g.daily_limit_od AS group_daily, g.weekly_limit_od AS group_weekly,
               u.role, u.balance_od
        FROM gateway_keys k JOIN users u ON u.id=k.user_id JOIN account_groups g ON g.id=k.group_id
        WHERE k.id=? AND k.user_id=? AND k.group_id=?
    """, (key_id, user_id, group_id)).fetchone()
    if not row:
        return None
    holds = _hold_sums(conn, key_id, user_id, group_id)
    limits: list[float] = []
    if row["role"] != "superadmin":
        limits.append(float(row["balance_od"] or 0) - float(holds["user_od"] or 0))
    if row["quota_limit_od"] is not None:
        limits.append(float(row["quota_limit_od"]) - float(row["used_od"] or 0) - float(holds["key_od"] or 0))
    if row["daily_limit_od"] is not None or row["weekly_limit_od"] is not None:
        spend = get_key_spend(conn, key_id)
        if row["daily_limit_od"] is not None:
            limits.append(float(row["daily_limit_od"]) - spend["daily_od"] - float(holds["key_od"] or 0))
        if row["weekly_limit_od"] is not None:
            limits.append(float(row["weekly_limit_od"]) - spend["weekly_od"] - float(holds["key_od"] or 0))
    if row["group_daily"] is not None or row["group_weekly"] is not None:
        spend = get_group_spend(conn, group_id, include_total=False)
        if row["group_daily"] is not None:
            limits.append(float(row["group_daily"]) - spend["daily_od"] - float(holds["group_od"] or 0))
        if row["group_weekly"] is not None:
            limits.append(float(row["group_weekly"]) - spend["weekly_od"] - float(holds["group_od"] or 0))
    if not limits:
        return math.inf
    return max(0.0, min(limits))


def _check_charge(conn: sqlite3.Connection, key_id: int, user_id: int, group_id: int, cost: float) -> None:
    """Run after acquiring the write lock, never hold the lock across network I/O."""
    if isinstance(cost, bool):
        raise SettlementError(503, "计费金额无效")
    try:
        cost = float(cost)
    except (TypeError, ValueError, OverflowError):
        raise SettlementError(503, "计费金额无效") from None
    if not math.isfinite(cost) or cost < 0:
        raise SettlementError(503, "计费金额无效")
    row = conn.execute("""
        SELECT k.quota_limit_od, k.used_od, k.daily_limit_od, k.weekly_limit_od,
               g.daily_limit_od AS group_daily, g.weekly_limit_od AS group_weekly, u.role, u.balance_od
        FROM gateway_keys k JOIN users u ON u.id=k.user_id JOIN account_groups g ON g.id=k.group_id
        WHERE k.id=? AND k.user_id=? AND k.group_id=?
    """, (key_id, user_id, group_id)).fetchone()
    if not row:
        raise SettlementError(403, "API Key 或分组已变更，请重试")
    if getattr(conn, "postgres", False) and (row["group_daily"] is not None or row["group_weekly"] is not None):
        db.pg.lock_scope(conn, ("group", int(group_id)))
    holds = _hold_sums(conn, key_id, user_id, group_id)
    if row["role"] != "superadmin" and round(cost + holds["user_od"], 8) > round(row["balance_od"], 8):
        raise SettlementError(402, "账户 OD币余额不足，本次请求未扣费")
    if row["quota_limit_od"] is not None and round(row["used_od"] + holds["key_od"] + cost, 8) > row["quota_limit_od"]:
        raise SettlementError(429, "本次请求超出 API Key 总额度，未扣费")
    for name, daily, weekly, spend, item_id, pending in (
        ("API Key", row["daily_limit_od"], row["weekly_limit_od"], get_key_spend, key_id, holds["key_od"]),
        ("分组", row["group_daily"], row["group_weekly"],
         lambda c, gid: get_group_spend(c, gid, include_total=False), group_id, holds["group_od"]),
    ):
        if daily is None and weekly is None:
            continue
        used = spend(conn, item_id)
        if daily is not None and round(used["daily_od"] + pending + cost, 8) > daily:
            raise SettlementError(429, f"本次请求超出{name}日限额，未扣费")
        if weekly is not None and round(used["weekly_od"] + pending + cost, 8) > weekly:
            raise SettlementError(429, f"本次请求超出{name}周限额，未扣费")


def _billing_lock_scopes(
    conn,
    *,
    user_id: int | None,
    group_id: int | None,
    account_id: int | None,
    request_id: str | None = None,
) -> list[tuple[str, int]]:
    if not getattr(conn, "postgres", False):
        return []
    scopes: list[tuple[str, int]] = []
    if user_id is not None:
        scopes.append(("user", int(user_id)))
    if group_id is not None:
        grow = conn.execute(
            "SELECT daily_limit_od, weekly_limit_od FROM account_groups WHERE id=?",
            (group_id,),
        ).fetchone()
        if grow and (grow[0] is not None or grow[1] is not None):
            scopes.append(("group", int(group_id)))
    # A withdrawn account may no longer have a hosting row. The in-flight
    # request still owns its original reservation and its original payee.
    if account_id is not None or request_id:
        for aid, owner in conn.execute("""
            SELECT aid, owner FROM hosting WHERE aid=? AND shared=1
            UNION ALL SELECT aid, owner FROM hosting_accounts WHERE aid=?
            UNION ALL SELECT aid, owner FROM hosting_requests WHERE rid=? AND shared=1
            """, (account_id, account_id, request_id)):
            scopes.append(("host", int(aid)))
            if owner is not None:
                scopes.append(("user", int(owner)))
    if not scopes:
        scopes.append(("user", 0))
    return scopes


def reserve_charge(request_id: str, key: dict[str, Any], amount: float, aid=None, image=False, *, est_tokens=0) -> None:
    """Reserve estimated usage across workers. Expire abandoned holds after a crash."""
    if isinstance(amount, bool):
        raise SettlementError(503, "计费金额无效")
    try:
        amount = float(amount)
    except (TypeError, ValueError, OverflowError):
        raise SettlementError(503, "计费金额无效") from None
    if not math.isfinite(amount) or amount < 0 or amount > MAX_OD_AMOUNT:
        raise SettlementError(503, "计费金额无效")
    from . import sharing
    checked=sharing.probe(aid,request_id) if aid else None
    now = int(time.time())
    with db.db() as conn:
        db.pg.lock_scope(
            conn,
            *_billing_lock_scopes(
                conn, user_id=key.get("user_id"), group_id=key.get("group_id"), account_id=aid, request_id=request_id
            ),
        )
        if aid:
            sharing.hold(conn,request_id,aid,key["user_id"],now,checked,image,est_od=amount,est_tokens=est_tokens)
        if not getattr(conn, "postgres", False):
            conn.execute("DELETE FROM gateway_charge_holds WHERE expires_at <= ?", (now,))
        conn.execute("DELETE FROM gateway_charge_holds WHERE request_id=?", (request_id,))
        _check_charge(conn, key["id"], key["user_id"], key["group_id"], amount)
        conn.execute("""INSERT INTO gateway_charge_holds(request_id,key_id,user_id,group_id,amount_od,expires_at)
                        VALUES (?,?,?,?,?,?)""", (request_id, key["id"], key["user_id"], key["group_id"], amount, now + 1200))


def _clear_request_holds(conn: sqlite3.Connection, request_id: str) -> None:
    conn.execute("DELETE FROM hosting_requests WHERE rid=? AND log_id IS NULL",(request_id,))
    conn.execute("DELETE FROM gateway_charge_holds WHERE request_id=?", (request_id,))
    try:
        conn.execute("DELETE FROM hosting_budget_holds WHERE request_id=?", (request_id,))
    except sqlite3.OperationalError:
        pass


def release_charge(request_id: str) -> None:
    with db.db() as conn:
        if getattr(conn, "postgres", False):
            scopes = _billing_lock_scopes(conn, user_id=None, group_id=None, account_id=None, request_id=request_id)
            if scopes != [("user", 0)]:
                db.pg.lock_scope(conn, *scopes)
        _clear_request_holds(conn, request_id)


def record_usage(
    *,
    request_id: str | None = None,
    key_id: int | None,
    user_id: int | None,
    group_id: int | None,
    account_id: int | None,
    protocol: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    cost_od: float = 0.0,
    upstream_cost_od: float = 0.0,
    profit_od: float | None = None,
    pricing_source: str = "optimal",
    billing_mode: str = "standard",
    latency_ms: int = 0,
    ttft_ms: int = 0,
    status_code: int = 200,
    error: str = "",
    client_ip: str = "",
    endpoint: str = "",
    is_stream: bool | None = None,
    reasoning_effort: str = "",
    native_model: str = "", native_app: str = "", native_multiplier: float | None = None,
    price_snapshot: dict | None = None,
    captured: tuple | None = None,
    client: dict[str, Any] | None = None,
    allow_partial: bool = False,
    receipt: dict | None = None,
) -> int:
    def existing_receipt(conn, usage_id):
        if receipt is not None:
            row = conn.execute("SELECT cost_od,prompt_tokens,completion_tokens,cache_read_tokens,cache_write_tokens "
                               "FROM gateway_usage_logs WHERE id=?", (usage_id,)).fetchone()
            if row:
                receipt.update(dict(row))
        return int(usage_id)

    cost_val = _safe_amount(cost_od)
    up_cost_val = _safe_amount(upstream_cost_od)
    profit_val = (_safe_amount(profit_od, allow_negative=True)
                  if profit_od is not None else round(cost_val - up_cost_val, 8))
    prompt_tokens = usage_meter.count(prompt_tokens)
    completion_tokens = usage_meter.count(completion_tokens)
    cache_read_tokens = usage_meter.count(cache_read_tokens)
    cache_write_tokens = usage_meter.count(cache_write_tokens)
    rid = request_id or None
    if isinstance(rid, str) and not rid.strip():
        rid = None
    rejected = None
    error = redact_text(error)[:300]
    if isinstance(price_snapshot, dict):
        price_snapshot = redact_strings(price_snapshot)
    with db.db() as conn:
        db.pg.lock_scope(
            conn,
            *_billing_lock_scopes(
                conn, user_id=user_id, group_id=group_id, account_id=account_id, request_id=rid
            ),
        )
        now = db.now_str()
        if rid:
            done = conn.execute("SELECT id FROM gateway_usage_logs WHERE request_id=?", (rid,)).fetchone()
            if done:
                _clear_request_holds(conn, rid)
                return existing_receipt(conn, done[0])
            done = conn.execute("SELECT log_id FROM hosting_requests WHERE rid=? AND log_id IS NOT NULL", (rid,)).fetchone()
            if done:
                _clear_request_holds(conn, rid)
                return existing_receipt(conn, done[0])
            conn.execute("DELETE FROM gateway_charge_holds WHERE request_id=?", (rid,))
        if cost_val > 0:
            try:
                _check_charge(conn, key_id, user_id, group_id, cost_val)
            except SettlementError as exc:
                if allow_partial:
                    available = _available_charge(conn, key_id, user_id, group_id)
                    if available is None:
                        charged = 0.0
                    elif math.isinf(available):
                        charged = cost_val
                    else:
                        charged = min(cost_val, math.floor(max(0.0, available) * 1e8) / 1e8)
                    charged = round(max(0.0, charged), 8)
                    shortfall = round(cost_val - charged, 8)
                    if shortfall > 0:
                        snapshot = dict(price_snapshot) if isinstance(price_snapshot, dict) else {}
                        snapshot["billing_shortfall"] = {
                            "requested_od": cost_val,
                            "charged_od": charged,
                            "reason": str(exc),
                        }
                        price_snapshot = snapshot
                    cost_val = charged
                    profit_val = round(cost_val - up_cost_val, 8)
                else:
                    # Preserve the actual upstream cost, without claiming an unpaid sale.
                    rejected = exc
                    cost_val, profit_val = 0.0, -up_cost_val
                    status_code, error = exc.status_code, str(exc)
        if rejected or allow_partial:
            error = redact_text(error)[:300]
            if isinstance(price_snapshot, dict):
                price_snapshot = redact_strings(price_snapshot)
        archive = redact_strings(
            history.usage(conn, key_id, user_id, group_id, account_id, native_app, model, captured, client=client)
        )
        from . import sharing
        price_snapshot = dict(price_snapshot or {})
        split = sharing.settle(
            conn, rid, account_id, user_id, cost_val, price_snapshot, archive, now,
            tokens=prompt_tokens + completion_tokens,
            images=1 if protocol == "openai_images" else 0,
        )
        if split:
            profit_val = round(split[2] - up_cost_val, 8)
            billing_mode = "shared"
        if group_id and (price_snapshot or {}).get("factor") is None:
            row = conn.execute("SELECT price_factor FROM account_groups WHERE id=?", (group_id,)).fetchone()
            if row:
                archive["group_factor"] = sanitize_price_factor(
                    row[0], context="分组倍率"
                )
        if type(native_multiplier) in (int, float) and 0 <= native_multiplier < float("inf"):
            archive["native_multiplier"] = native_multiplier
        snapshot_json = json.dumps(_snapshot_safe(price_snapshot)) if price_snapshot else None
        archive_json = history.encode(archive)
        try:
            cur = conn.execute(
                """
                INSERT INTO gateway_usage_logs(
                    request_id, key_id, user_id, group_id, account_id, protocol, model,
                    prompt_tokens, completion_tokens, cache_read_tokens, cache_write_tokens,
                    cost_od, upstream_cost_od, profit_od, pricing_source, billing_mode,
                    latency_ms, ttft_ms, status_code, error, client_ip, created_at, endpoint, is_stream, reasoning_effort, native_model, native_app, price_snapshot, archive_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    rid,
                    key_id,
                    user_id,
                    group_id,
                    account_id,
                    protocol[:24],
                    model[:160],
                    prompt_tokens,
                    completion_tokens,
                    cache_read_tokens,
                    cache_write_tokens,
                    cost_val,
                    up_cost_val,
                    profit_val,
                    str(pricing_source or "optimal")[:32],
                    str(billing_mode or "standard")[:32],
                    max(0, int(latency_ms)),
                    max(0, int(ttft_ms)),
                    int(status_code),
                    error or "",
                    str(client_ip or "")[:64],
                    now, endpoint[:256], is_stream, reasoning_effort[:20], native_model[:256], native_app[:64],
                    snapshot_json,
                    archive_json,
                ),
            )
        except sqlite3.IntegrityError:
            conn.rollback()
            if rid:
                existing = conn.execute("SELECT id FROM gateway_usage_logs WHERE request_id=?", (rid,)).fetchone()
                if existing:
                    _clear_request_holds(conn, rid)
                    return existing_receipt(conn, existing[0])
            raise
        usage_id = int(cur.lastrowid)
        if key_id is not None:
            conn.execute(
                "UPDATE gateway_keys SET used_od = ROUND(used_od + ?, 8), last_used_at = ? WHERE id = ?",
                (cost_val, now, key_id),
            )
        if user_id is not None and cost_val > 0:
            from . import wallet_journal
            wallet_journal.tag(conn, "usage", usage_id)
            conn.execute(
                "UPDATE users SET balance_od = MAX(0, ROUND(balance_od - ?, 8)) WHERE id = ?",
                (cost_val, user_id),
            )
        if user_id is not None:
            from . import auth as _auth
            _auth.touch_user_active(conn, user_id, now)
        from . import reconciliation
        sharing.finish(conn,rid,usage_id,now,split,cost_val,archive)
        if not split:
            reconciliation.enqueue(conn,usage_id,price_snapshot)
    from . import activity as _activity
    _activity.record_completion(
        usage_id=usage_id, created_at=now,
        tokens=prompt_tokens + completion_tokens,
        cost_od=cost_val,
        latency_ms=max(0, int(latency_ms)),
    )
    if cost_val > 0 and user_id:
        from . import wallet_hub
        wallet_hub.notify(user_id)
        if split:
            wallet_hub.notify(split[0])
    if rejected:
        raise rejected
    if receipt is not None:
        receipt.update(cost_od=cost_val, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                       cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens)
    return usage_id


def _usage_scope(ids):
    if ids is None:
        return "", ()
    return " AND account_id IN (" + (",".join("?" for _ in ids) or "NULL") + ")", tuple(ids)


def account_usage_totals(ids=None):
    clause, params = _usage_scope(ids)
    with db.db() as conn:
        rows = conn.execute(f"""SELECT account_id, COUNT(*) calls,
            COALESCE(SUM(prompt_tokens + completion_tokens), 0) tokens
            FROM gateway_usage_logs WHERE account_id IS NOT NULL{clause}
            GROUP BY account_id""", params)
        return {int(r["account_id"]): {"calls": int(r["calls"] or 0), "tokens": int(r["tokens"] or 0)}
                for r in rows}


def account_usage_today(day, ids=None):
    clause, params = _usage_scope(ids)
    with db.db() as conn:
        rows = conn.execute(f"""SELECT account_id, COUNT(*) calls, SUM(prompt_tokens) input,
            SUM(completion_tokens) output, SUM(cache_read_tokens) read, SUM(cache_write_tokens) write
            FROM gateway_usage_logs WHERE created_at>=? AND created_at<? AND account_id IS NOT NULL{clause}
            GROUP BY account_id""", (day, day+" 24:00:00", *params))
        return {r["account_id"]:dict(r) for r in rows}


def _status_summary(item, snapshot):
    """Use the historical decision, without disclosing the private route trace."""
    status = item["status_code"]
    error = item.get("error") or ""
    if item.get("protocol") == "openai_images" and "预核官价" in error:
        return "缺少生图价格", error
    if status == 429:
        return "请求限流", error
    if status == 402:
        return "额度不足", error
    if "11102" in error and "model" in error.lower():
        return "模型不匹配", "上游未识别请求中的模型 ID（11102）"
    if status not in (400, 503) or item.get("account_id") is not None:
        return None, None
    steps = ((snapshot or {}).get("route") or {}).get("steps") or []
    reasons = [step.get("reason", "") for step in steps if isinstance(step, dict)]
    if "policy_denied" in reasons or "11128" in error:
        return "渠道未授权", error
    limits = [r for r in reasons if r.startswith("超出目录长度限制")]
    if limits or "context_length_exceeded" in reasons or "unsupported_options" in reasons:
        if not limits:
            return "参数不匹配", error
        import re
        pairs = [re.search(r"请求输出 (\d+) / 输出上限 (\d+)", r) for r in limits if "输出超限" in r]
        pairs = [(int(m[1]), int(m[2])) for m in pairs if m and int(m[1]) > int(m[2])]
        if pairs:
            msg = f"请求输出 {pairs[0][0]:,}，超限变体最高支持 {max(n for _, n in pairs):,}。请降低输出上限或开启 Key 智能适配。"
        elif any("输入超限" in r or "均超限" in r for r in limits):
            msg = "输入超出模型窗口，请在客户端缩短上下文。"
        else:
            msg = "请求长度超出模型限制，请检查输入和输出上限。"
        if "group_cooling" in reasons or "length_and_cooling" in reasons:
            msg += "其他候选正在冷却或暂不可用。"
        return "参数不匹配", msg + "本次未发送至上游。"
    if "group_cooling" in reasons or "正在冷却" in error:
        return "模型冷却", error
    if "catalog_unavailable" in reasons:
        return "目录未就绪", error
    return None, None


# Only these historical fields may be queried through the log filters.
USAGE_FIELDS = {
    "group": "json_extract(l.archive_json, '$.group_name')",
    "key": "trim(coalesce(json_extract(l.archive_json,'$.key_name'),'') || ' ' || coalesce(json_extract(l.archive_json,'$.key_prefix'),''))",
    "app": "coalesce(nullif(json_extract(l.archive_json,'$.native_label'),''),l.native_app)",
    "model": "l.model", "native": "l.native_model", "endpoint": "l.endpoint",
    "client": "coalesce(nullif(json_extract(l.archive_json,'$.client.name'),''), json_extract(l.archive_json,'$.client.id'))",
    "effort": "l.reasoning_effort", "status": "l.status_code",
    "type": """CASE WHEN l.protocol IN ('ws','websocket') THEN 'WS'
                  WHEN l.protocol='openai_images' THEN '生图' WHEN l.protocol='live' THEN 'Live' WHEN l.is_stream=1 THEN '流式'
                  WHEN l.is_stream=0 THEN '同步' ELSE '—' END""",
    "user": "json_extract(l.archive_json,'$.username')",
}


def usage_facets(uid):
    fields = [k for k in USAGE_FIELDS if k not in ("type", "user") or (k=="user" and uid is None)]
    out = {k:set() for k in fields}
    columns = ", ".join(USAGE_FIELDS[k] for k in fields)
    meta: dict[str, dict[str, Any]] = {
        "group": {},
        "app": {},
        "model": {},
        "native": {},
        "client": {},
    }
    if uid is None:
        meta["user"] = {}
    with db.db() as conn:
        scope = "WHERE l.user_id=?" if uid is not None else ""
        params = (uid,) if uid is not None else ()
        source = f"gateway_usage_logs l {scope}"
        if getattr(conn, "postgres", False):
            source = ("(SELECT id,model,native_model,native_app,endpoint,reasoning_effort,"
                      "status_code,fields AS archive_json FROM gateway_usage_logs l "
                      f"JOIN odai_log_index ON log_id=l.id {scope}) l")
        for row in conn.execute(f"SELECT DISTINCT {columns} FROM {source}", params):
            for k, value in zip(fields, row):
                if value:
                    out[k].add(str(value))
        # Collect icon lookup metadata for facet dropdowns (most recent row wins per value).
        # Collect icon lookup metadata for facet dropdowns (most recent row wins per value).
        seen_clients = set()
        for row in conn.execute(
            f"""
            SELECT l.model, l.native_model, l.native_app,
                   json_extract(l.archive_json, '$.group_name'),
                   json_extract(l.archive_json, '$.group_apps'),
                   coalesce(nullif(json_extract(l.archive_json, '$.native_label'), ''), l.native_app),
                   json_extract(l.archive_json, '$.native_icon'),
                   json_extract(l.archive_json, '$.client'),
                   json_extract(l.archive_json, '$.username'),
                   json_extract(l.archive_json, '$.avatar')
            FROM {source}
            ORDER BY l.id DESC
            LIMIT 2000
            """,
            params,
        ):
            model_id, native_model, native_app, group_name, group_apps_raw, app_label, native_icon, client_raw, username, avatar = row
            if group_name and group_name not in meta["group"] and group_apps_raw:
                try:
                    parsed_apps = json.loads(group_apps_raw)
                    if isinstance(parsed_apps, list) and parsed_apps:
                        meta["group"][str(group_name)] = parsed_apps
                except ValueError:
                    pass
            icon_url = native_icon or (history.app_info(native_app)["icon"] if native_app else "")
            if app_label and app_label not in meta["app"]:
                meta["app"][str(app_label)] = {"id": native_app or "", "icon": icon_url}
            if model_id and model_id not in meta["model"] and (native_app or icon_url):
                meta["model"][str(model_id)] = {"app": native_app or "", "icon": icon_url}
            if native_model and native_model not in meta["native"] and (native_app or icon_url):
                meta["native"][str(native_model)] = {"app": native_app or "", "icon": icon_url}
            if client_raw and client_raw not in seen_clients:
                seen_clients.add(client_raw)
                try:
                    cobj = client_detect.enrich_client_view(json.loads(client_raw))
                    cname = cobj.get("name") or cobj.get("id") or ""
                    if cname and cname not in meta["client"]:
                        meta["client"][str(cname)] = cobj.get("id") or ""
                except ValueError:
                    pass
            if uid is None and username and username not in meta["user"]:
                meta["user"][str(username)] = avatar or ""
    result: dict[str, Any] = {k: sorted(v) for k, v in out.items()}
    result["meta"] = meta
    return result


def usage_activity(uid: int | None, *, is_superadmin: bool) -> list[dict[str, Any]]:
    """Only the fields used by the activity grid and calendar, from the original snapshots."""
    scope = "WHERE user_id=?" if uid is not None else ""
    with db.db() as conn:
        rows = conn.execute(
            f"""SELECT created_at, group_id, model, native_model, native_app,
                       prompt_tokens, completion_tokens, cost_od, archive_json
                FROM gateway_usage_logs {scope} ORDER BY id DESC LIMIT 300""",
            (uid,) if uid is not None else (),
        ).fetchall()
    fields = ("group_name", "group_apps", "key_name", "key_prefix", "native_icon", "native_label")
    if is_superadmin:
        fields += ("icon_app",)
    scrub = lru_cache(maxsize=1024)(redact_text)
    result = []
    for row in rows:
        item = dict(row)
        archive = json.loads(item.pop("archive_json") or "{}")
        if isinstance(archive, dict):
            item.update({k: archive[k] for k in fields if k in archive})
        result.append(redact_strings(item, scrub=scrub))
    return result


def today_usage_summary(uid: int | None) -> dict[str, Any]:
    """Return complete, uncapped today-only usage summary and timestamped points (Beijing date)."""
    today = db.today_str()
    start = f"{today} 00:00:00"
    end = f"{today} 23:59:59"
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        clauses = ["created_at >= ?", "created_at <= ?"]
        params: list[Any] = [start, end]
        if uid is not None:
            clauses.append("user_id = ?")
            params.append(uid)
        cursor = conn.execute(
            f"""
            SELECT created_at, cost_od, prompt_tokens, completion_tokens,
                   cache_read_tokens, cache_write_tokens, latency_ms, status_code
            FROM gateway_usage_logs
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at ASC, id ASC
            """,
            params,
        )
        # Fixed-order columns below do not need a sqlite3.Row wrapper per row.
        cursor.row_factory = None
        rows = cursor.fetchall()

    cost = 0.0
    tokens = 0
    requests = 0
    success = 0
    latency_sum = 0.0
    latency_count = 0
    prompt_total = 0
    cache_read_total = 0
    cache_write_total = 0

    collapse_minute = len(rows) > 3000
    minute_buckets: dict[str, dict[str, Any]] = {}
    points: list[dict[str, Any]] = []

    for (raw_created_at, raw_cost, raw_prompt, raw_completion,
         raw_read, raw_write, raw_latency, raw_status) in rows:
        created_at = str(raw_created_at or "")
        cost += float(raw_cost or 0.0)
        prompt = max(0, int(raw_prompt or 0))
        completion = max(0, int(raw_completion or 0))
        read = max(0, int(raw_read or 0))
        write = max(0, int(raw_write or 0))
        uncached = max(0, prompt - read - write)
        latency = float(raw_latency or 0.0)
        status = int(raw_status or 0)

        tokens += prompt + completion
        requests += 1
        if 200 <= status < 300:
            success += 1
        if latency > 0:
            latency_sum += latency
            latency_count += 1
        prompt_total += prompt
        cache_read_total += read
        cache_write_total += write

        if not created_at:
            continue
        if collapse_minute:
            key = created_at[:16] + ":00"
            slot = minute_buckets.get(key)
            if slot is None:
                slot = {"t": key, "i": 0, "o": 0, "r": 0, "w": 0, "n": 0}
                minute_buckets[key] = slot
                points.append(slot)
            slot["i"] += uncached
            slot["o"] += completion
            slot["r"] += read
            slot["w"] += write
            slot["n"] += 1
        else:
            points.append({"t": created_at, "i": uncached, "o": completion, "r": read, "w": write, "n": 1})

    return {
        "today": today,
        "summary": {
            "cost": cost,
            "tokens": tokens,
            "requests": requests,
            "success": success,
            "failed": max(0, requests - success),
            "avg_latency": (latency_sum / latency_count) if latency_count else 0.0,
            "prompt": prompt_total,
            "cache_read": cache_read_total,
            "cache_write": cache_write_total,
            "cache_hit_rate": min(100.0, (cache_read_total * 100.0) / prompt_total) if prompt_total > 0 else 0.0,
        },
        "points": points,
    }


def user_token_milestone(user_id: int) -> dict[str, Any]:
    """Compute lifetime token total and privacy-safe user ranking/avatars for a single user."""
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        rows = conn.execute(
            """
            SELECT u.id, u.avatar,
                   COALESCE(SUM(l.prompt_tokens + l.completion_tokens), 0) AS total_tokens,
                   COUNT(l.id) AS total_requests
            FROM users u
            LEFT JOIN gateway_usage_logs l ON l.user_id = u.id
            WHERE u.enabled = 1
            GROUP BY u.id
            ORDER BY total_tokens DESC, u.id ASC
            """
        ).fetchall()

    my_tokens = 0
    my_requests = 0
    rank = 1
    total_users = len(rows)
    others: list[dict[str, Any]] = []
    for idx, r in enumerate(rows, start=1):
        uid = int(r["id"])
        tok = int(r["total_tokens"] or 0)
        if uid == int(user_id):
            my_tokens = tok
            my_requests = int(r["total_requests"] or 0)
            rank = idx
        else:
            others.append({"avatar": str(r["avatar"] or "").strip(), "tokens": tok})

    surpassed = [o for o in others if o["tokens"] < my_tokens]
    beat_count = len(surpassed)
    other_count = len(others)
    if other_count == 0:
        beat_pct = 100.0 if my_tokens > 0 else 0.0
    else:
        beat_pct = round((beat_count / other_count) * 100.0, 1)

    avatars: list[str] = []
    for o in surpassed:
        av = o["avatar"]
        if av and av not in avatars:
            avatars.append(av)
        if len(avatars) >= 4:
            break
    target_avatars = min(beat_count, 4)
    if len(avatars) < target_avatars:
        for fallback in db.DEFAULT_AVATARS:
            if fallback not in avatars:
                avatars.append(fallback)
            if len(avatars) >= target_avatars:
                break

    return {
        "total_tokens": my_tokens,
        "total_requests": my_requests,
        "rank": rank,
        "total_users": total_users,
        "beat_count": beat_count,
        "beat_pct": beat_pct,
        "peer_avatars": avatars,
    }


HEALTH_TOP_ERROR_LIMIT = 5
HEALTH_ERROR_KEYS = (
    "client_4xx",
    "rate_limited_429",
    "upstream_5xx",
    "interrupted_499",
    "other",
)


def _percentile_point(
    conn: sqlite3.Connection,
    column: str,
    start: str,
    end: str,
    samples: int,
    percentile: int,
) -> int | None:
    """Return a nearest-rank percentile using one ordered LIMIT/OFFSET point query."""
    if samples <= 0:
        return None
    if column not in ("latency_ms", "ttft_ms"):
        raise ValueError("unsupported percentile column")
    rank = (samples * percentile + 99) // 100
    offset = max(0, min(samples - 1, rank - 1))
    row = conn.execute(
        f"""
        SELECT {column} FROM gateway_usage_logs
        WHERE created_at >= ? AND created_at <= ? AND {column} > 0
        ORDER BY {column} ASC LIMIT 1 OFFSET ?
        """,
        (start, end, offset),
    ).fetchone()
    return int(row[0]) if row else None


def _percentile_pair(
    conn: sqlite3.Connection,
    column: str,
    start: str,
    end: str,
    samples: int,
) -> tuple[int | None, int | None]:
    """Return exact nearest-rank P50/P95 from one ordered slice."""
    if samples <= 0:
        return None, None
    if column not in ("latency_ms", "ttft_ms"):
        raise ValueError("unsupported percentile column")
    offsets = [
        max(0, min(samples - 1, (samples * p + 99) // 100 - 1))
        for p in (50, 95)
    ]
    span = offsets[1] - offsets[0] + 1
    row = conn.execute(
        f"""
        SELECT COUNT(*), MIN(value), MAX(value)
        FROM (
            SELECT {column} AS value FROM gateway_usage_logs
            WHERE created_at >= ? AND created_at <= ? AND {column} > 0
            ORDER BY {column} ASC LIMIT ? OFFSET ?
        )
        """,
        (start, end, span, offsets[0]),
    ).fetchone()
    # The counts were queried earlier; concurrent deletion may leave the
    # requested P95 offset beyond the available rows. Do not report the
    # largest remaining value as P95 unless its requested rank is present.
    if not row or not row[0]:
        return None, None
    return int(row[1]), int(row[2]) if row[0] == span else None


def _top_error_values(
    conn: sqlite3.Connection,
    column: str,
    start: str,
    end: str,
    limit: int,
) -> list[dict[str, Any]]:
    if column not in ("model", "account_id"):
        raise ValueError("unsupported top error column")
    status = "COALESCE(status_code, 0)"
    extra = " AND model != ''" if column == "model" else " AND account_id IS NOT NULL"
    rows = conn.execute(
        f"""
        SELECT {column} AS value, COUNT(*) AS count
        FROM gateway_usage_logs
        WHERE created_at >= ? AND created_at <= ?
          AND NOT ({status} BETWEEN 200 AND 299){extra}
        GROUP BY {column}
        ORDER BY count DESC, {column} ASC
        LIMIT ?
        """,
        (start, end, limit),
    ).fetchall()
    key = "model" if column == "model" else "account_id"
    out: list[dict[str, Any]] = []
    for row in rows:
        value = row["value"]
        out.append({
            key: int(value) if key == "account_id" else str(value),
            "count": int(row["count"] or 0),
        })
    return out


def _window_health_summary(
    conn: sqlite3.Connection,
    start: str,
    end: str,
    *,
    top_limit: int = HEALTH_TOP_ERROR_LIMIT,
) -> dict[str, Any]:
    status = "COALESCE(status_code, 0)"
    row = conn.execute(
        f"""
        SELECT
            COUNT(*) AS total,
            COALESCE(SUM(CASE WHEN {status} BETWEEN 200 AND 299 THEN 1 ELSE 0 END), 0) AS success,
            COALESCE(SUM(CASE WHEN {status} BETWEEN 400 AND 499
                               AND {status} NOT IN (429, 499) THEN 1 ELSE 0 END), 0) AS client_4xx,
            COALESCE(SUM(CASE WHEN {status} = 429 THEN 1 ELSE 0 END), 0) AS rate_limited_429,
            COALESCE(SUM(CASE WHEN {status} BETWEEN 500 AND 599 THEN 1 ELSE 0 END), 0) AS upstream_5xx,
            COALESCE(SUM(CASE WHEN {status} = 499 THEN 1 ELSE 0 END), 0) AS interrupted_499,
            COALESCE(SUM(CASE WHEN NOT ({status} BETWEEN 200 AND 299)
                               AND NOT ({status} BETWEEN 400 AND 499)
                               AND NOT ({status} BETWEEN 500 AND 599) THEN 1 ELSE 0 END), 0) AS other,
            COALESCE(SUM(CASE WHEN latency_ms > 0 THEN 1 ELSE 0 END), 0) AS latency_samples,
            COALESCE(SUM(CASE WHEN ttft_ms > 0 THEN 1 ELSE 0 END), 0) AS ttft_samples
        FROM gateway_usage_logs
        WHERE created_at >= ? AND created_at <= ?
        """,
        (start, end),
    ).fetchone()
    total = int(row["total"] or 0)
    success = int(row["success"] or 0)
    failed = total - success
    errors: dict[str, int] = {"total": failed}
    for key in HEALTH_ERROR_KEYS:
        errors[key] = int(row[key] or 0)
    latency_samples = int(row["latency_samples"] or 0)
    ttft_samples = int(row["ttft_samples"] or 0)
    ttft_p50, ttft_p95 = _percentile_pair(conn, "ttft_ms", start, end, ttft_samples)
    latency_p50, latency_p95 = _percentile_pair(conn, "latency_ms", start, end, latency_samples)
    return {
        "total": total,
        "success": success,
        "failed": failed,
        "success_rate": round(success / total, 4) if total else None,
        "ttft_ms": {
            "p50": ttft_p50,
            "p95": ttft_p95,
            "samples": ttft_samples,
        },
        "latency_ms": {
            "p50": latency_p50,
            "p95": latency_p95,
            "samples": latency_samples,
        },
        "errors": errors,
        "top_error_models": _top_error_values(conn, "model", start, end, top_limit),
        "top_error_accounts": _top_error_values(conn, "account_id", start, end, top_limit),
    }


def gateway_health_summary(
    now: datetime | None = None,
    *,
    top_limit: int = HEALTH_TOP_ERROR_LIMIT,
) -> dict[str, Any]:
    """Aggregate gateway health for the trailing 1h and 24h windows.

    Success is strictly 2xx (200 <= status_code < 300). Every non-2xx result is
    a failure and is classified exactly once: 499 -> interrupted_499, 429 ->
    rate_limited_429, other 4xx -> client_4xx, 5xx -> upstream_5xx, and all
    remaining non-2xx (1xx/3xx/other) -> other. Percentiles use only >0 samples
    and return None when a metric has no samples. Each window uses the inclusive
    Beijing-time string range [start, end], with start/end derived from now_cn().
    """
    current = now or db.now_cn()
    if current.tzinfo is None:
        current = current.replace(tzinfo=db.TZ)
    end = current.strftime("%Y-%m-%d %H:%M:%S")
    limit = max(1, min(20, int(top_limit)))
    windows: dict[str, dict[str, Any]] = {}
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        for label, hours in (("1h", 1), ("24h", 24)):
            start = (current - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
            windows[label] = _window_health_summary(conn, start, end, top_limit=limit)
    return {"generated_at": end, "windows": windows}


def list_usage_logs(
    *,
    user_id: int | None = None,
    key_id: int | None = None,
    group_id: int | None = None,
    limit: int = 100,
    filters=None,
    is_superadmin: bool = True,
) -> list[dict[str, Any]]:
    with db.db() as conn:
        _ensure_gateway_tables(conn)
        clauses: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            clauses.append("l.user_id = ?")
            params.append(user_id)
        if key_id is not None:
            clauses.append("l.key_id = ?")
            params.append(key_id)
        if group_id is not None:
            clauses.append("l.group_id = ?")
            params.append(group_id)
        for field, value in (filters or {}).items():
            if not value:
                continue
            if field in ("from", "to"):
                clauses.append("l.created_at>=?" if field=="from" else "l.created_at<=?")
                params.append(value if field=="from" else value+" 23:59:59")
            elif field in USAGE_FIELDS and (field!="user" or user_id is None):
                clauses.append(USAGE_FIELDS[field]+"=?")
                params.append(value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        index_join = ""
        if getattr(conn, "postgres", False) and "json_extract(l.archive_json" in where:
            # Same transactionally maintained snapshot projection as usage_facets.
            index_join = "JOIN odai_log_index idx ON idx.log_id=l.id"
        rows = conn.execute(
            f"""
            SELECT l.*, k.smart_adapt AS _live_key_smart_adapt
            FROM gateway_usage_logs l
            LEFT JOIN gateway_keys k ON k.id = l.key_id
            {index_join}
            {where}
            ORDER BY l.id DESC LIMIT ?
            """,
            [*params, max(1, min(500, limit))],
        ).fetchall()
    # Repeated labels and route steps dominate scanning. Never retain values between requests.
    scrub = lru_cache(maxsize=2048)(redact_text)
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        live_smart_adapt = item.pop("_live_key_smart_adapt", None)
        snapshot = item.pop("price_snapshot",None)
        parsed = json.loads(snapshot) if snapshot else {}
        if isinstance(parsed, dict):
            parsed = redact_strings(parsed, scrub=scrub)
        if item.get("error"):
            item["error"] = redact_text(item["error"])
        for step in reversed((parsed.get("route") or {}).get("steps") or []):
            if step.get("account") == item["account_id"] and ("model" in step and step.get("reason","").startswith("调用") or "effort_plan" in step):
                actual = (step.get("effort_plan") or {}).get("effective")
                if actual and actual != item["reasoning_effort"]:
                    item["effective_effort"] = actual
                break
        if is_superadmin and snapshot:
            item["price_snapshot"] = parsed
            if parsed.get("version") == 2 and not parsed.get("meter", {}).get("known"):
                item["profit_od"] = item["upstream_cost_od"] = None
        if item["status_code"] >= 400:
            item["status_label"], item["status_hint"] = _status_summary(item, parsed)
        archived = json.loads(item.pop("archive_json") or "{}")
        if isinstance(archived, dict):
            archived = redact_strings(archived, scrub=scrub)
        item.update(archived)
        if "key_smart_adapt" in item and item["key_smart_adapt"] is not None:
            item["key_smart_adapt"] = bool(item["key_smart_adapt"])
        elif live_smart_adapt is not None:
            item["key_smart_adapt"] = bool(live_smart_adapt)
        else:
            item["key_smart_adapt"] = None
        if parsed.get("version") == 2 and parsed.get("factor") is not None:
            item["group_factor"] = parsed["factor"]
        raw_client = client_detect.enrich_client_view(item.pop("client", None))
        if raw_client:
            item["client_id"] = raw_client.get("id") or ""
            item["client_name"] = raw_client.get("name") or ""
            item["client_version"] = raw_client.get("version") or ""
            item["client_ua"] = raw_client.get("user-agent") or ""
            if is_superadmin:
                item["client"] = raw_client
        else:
            item["client_id"] = ""
            item["client_name"] = ""
            item["client_version"] = ""
            item["client_ua"] = ""
        for field in ("key_name","key_prefix","group_name","account_name","username","icon_app"):
            item.setdefault(field,None)
        if not is_superadmin:
            redact_log(item)
            for secret_k in ("avatar","icon_app", "account_name", "native_multiplier", "upstream_cost_od", "profit_od", "billing_mode", "client_ip", "client_ua"):
                if secret_k not in ("client_ip", "client_ua") or user_id is None:
                    item.pop(secret_k, None)
        out.append(item)
    return out
