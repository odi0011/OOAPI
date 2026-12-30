"""Low-frequency SQLite maintenance: WAL checkpoints and cached integrity checks.

Integrity checks are intentionally *not* executed inside ``/healthz``. The
scheduler runs them daily, stores the compact result in ``health_cache`` (plus
an in-process copy), and ``/healthz`` only reads that cached record. Checkpoint
and integrity failures are logged and reported, never raised to the scheduler.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import db
from .sqlite_utils import connect as sqlite_connect

log = logging.getLogger("signin_panel.db_maintenance")

WAL_CHECKPOINT_INTERVAL = 3600.0
INTEGRITY_CHECK_INTERVAL = 24 * 3600.0
CHECKPOINT_TIMEOUT_SEC = 0.25
INTEGRITY_TIMEOUT_SEC = 1.0
INTEGRITY_CACHE_KEY = "integrity"
INTEGRITY_CACHE_TABLE = "health_cache"
MAX_INTEGRITY_FAILURES = 5
MAX_FAILURE_CHARS = 200

_state_lock = threading.Lock()
_last_result: dict[str, Any] | None = None
_last_result_path: str | None = None


def wal_size_bytes(path: Any = None) -> int:
    target = Path(path or db.DB_PATH)
    try:
        return max(0, int(Path(str(target) + "-wal").stat().st_size))
    except OSError:
        return 0


def _sanitize_failure(value: Any, *, label: str = "") -> str:
    text = " ".join(str(value or "").split())
    # Never expose filesystem paths or database filenames in cached summaries.
    for raw in (str(db.DATA_DIR), str(db.DB_PATH), str(Path(db.DB_PATH).parent)):
        if raw and raw not in (".", "/"):
            text = text.replace(raw, "")
    text = re.sub(r"\S*/\S*", "[path]", text)
    text = text.replace("panel.db", "main")
    text = text.replace("community.sqlite", "community")
    text = re.sub(r"sqlite", "db", text, flags=re.IGNORECASE)
    text = text.strip(" :;")
    if label and not text.lower().startswith(label.lower()):
        text = f"{label}: {text}" if text else label
    if len(text) > MAX_FAILURE_CHARS:
        text = text[: MAX_FAILURE_CHARS - 3] + "..."
    return text or (label or "check_failed")


def _checkpoint_one(path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": False,
        "busy": 0,
        "log": 0,
        "checkpointed": 0,
        "wal_size_bytes": wal_size_bytes(path),
    }
    if not path.is_file() or wal_size_bytes(path) == 0:
        result["ok"] = True
        return result
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite_connect(str(path), timeout=CHECKPOINT_TIMEOUT_SEC, slow_query=False)
        conn.execute(f"PRAGMA busy_timeout = {int(CHECKPOINT_TIMEOUT_SEC * 1000)}")
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row is not None:
            result["busy"] = int(row[0] or 0)
            result["log"] = int(row[1] or 0)
            result["checkpointed"] = int(row[2] or 0)
        result["ok"] = result["busy"] == 0
        result["wal_size_bytes"] = wal_size_bytes(path)
        if not result["ok"]:
            log.warning(
                "WAL checkpoint busy/incomplete: file=%s busy=%s log=%s checkpointed=%s",
                path.name,
                result["busy"],
                result["log"],
                result["checkpointed"],
            )
        return result
    except Exception as exc:
        log.warning("WAL checkpoint 失败: %s", type(exc).__name__)
        result["error"] = type(exc).__name__
        result["wal_size_bytes"] = wal_size_bytes(path)
        return result
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def checkpoint_wal(path: Any = None) -> dict[str, Any]:
    """Run one bounded ``wal_checkpoint(TRUNCATE)``; never raises."""
    try:
        if Path(path or db.DB_PATH) == db.DB_PATH and db.pg.configured():
            return {"ok": True, "managed_by": "postgresql", "wal_size_bytes": 0}
        return _checkpoint_one(Path(path or db.DB_PATH))
    except Exception as exc:
        log.warning("WAL checkpoint 失败: %s", type(exc).__name__)
        return {"ok": False, "busy": 0, "error": type(exc).__name__, "wal_size_bytes": 0}


def checkpoint_all_wals() -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for label, path in (
        ("main", Path(db.DB_PATH)),
        ("community", Path(db.DATA_DIR) / "community.sqlite"),
    ):
        if path.is_file():
            results[label] = checkpoint_wal(path)
    return results


def _check_file_integrity(path: Path, label: str) -> list[str]:
    failures: list[str] = []
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite_connect(str(path), timeout=INTEGRITY_TIMEOUT_SEC, slow_query=False)
        conn.execute(f"PRAGMA busy_timeout = {int(INTEGRITY_TIMEOUT_SEC * 1000)}")
        conn.execute("PRAGMA query_only = ON")
        rows = conn.execute(f"PRAGMA integrity_check({MAX_INTEGRITY_FAILURES})").fetchall()
        values = [str(row[0]) for row in rows if row and row[0] is not None]
        if not values or [value.strip().lower() for value in values] != ["ok"]:
            for value in values or ["integrity_check returned no result"]:
                failures.append(_sanitize_failure(value, label=label))
                if len(failures) >= MAX_INTEGRITY_FAILURES:
                    break
        fk_rows = conn.execute("PRAGMA foreign_key_check").fetchmany(MAX_INTEGRITY_FAILURES)
        for row in fk_rows:
            table = str(row[0]) if len(row) > 0 and row[0] is not None else "?"
            rowid = row[1] if len(row) > 1 else "?"
            parent = str(row[2]) if len(row) > 2 and row[2] is not None else "?"
            failures.append(
                _sanitize_failure(
                    f"foreign_key violation table={table} rowid={rowid} parent={parent}",
                    label=label,
                )
            )
            if len(failures) >= MAX_INTEGRITY_FAILURES:
                break
    except Exception as exc:
        failures.append(_sanitize_failure(f"check_failed {type(exc).__name__}", label=label))
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return failures[:MAX_INTEGRITY_FAILURES]


def _normalize_timestamp(now: Any) -> str:
    if now is None:
        return db.now_str()
    if isinstance(now, datetime):
        return now.strftime("%Y-%m-%d %H:%M:%S")
    return str(now)[:19]


def _cache_path_key(path: Any = None) -> str:
    try:
        return str(Path(path or db.DB_PATH).resolve())
    except OSError:
        return str(path or db.DB_PATH)


def _store_cache(result: dict[str, Any], path: Any = None) -> None:
    global _last_result, _last_result_path
    key = _cache_path_key(path)
    with _state_lock:
        _last_result = dict(result)
        _last_result_path = key
    try:
        # db.db() always writes the primary; alternate checks are in-memory only.
        if key != _cache_path_key():
            return
        payload = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        with db.db() as conn:
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {INTEGRITY_CACHE_TABLE} ("
                "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            conn.execute(
                f"INSERT INTO {INTEGRITY_CACHE_TABLE}(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (INTEGRITY_CACHE_KEY, payload),
            )
    except Exception as exc:
        # A damaged database may be unwritable; the in-process copy still lets
        # the current worker report the failure until it can be persisted.
        log.warning("integrity cache save failed: %s", type(exc).__name__)


def _read_cache_from_db(path: Any = None) -> dict[str, Any] | None:
    path = Path(path or db.DB_PATH)
    if not path.is_file() and not db.pg.configured():
        return None
    conn: sqlite3.Connection | None = None
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        conn = db.read_only(0.5) if db.pg.configured() and path == db.DB_PATH else sqlite_connect(uri, uri=True, timeout=0.5, slow_query=False)
        row = conn.execute(
            f"SELECT value FROM {INTEGRITY_CACHE_TABLE} WHERE key=?",
            (INTEGRITY_CACHE_KEY,),
        ).fetchone()
        if not row or not row[0]:
            return None
        parsed = json.loads(row[0])
        if not isinstance(parsed, dict) or not isinstance(parsed.get("ok"), bool):
            return None
        failures = parsed.get("failures")
        if not isinstance(failures, list):
            failures = []
        return {
            "ok": parsed["ok"],
            "checked_at": str(parsed.get("checked_at") or "")[:19] or None,
            "failures": [str(item)[:MAX_FAILURE_CHARS] for item in failures[:MAX_INTEGRITY_FAILURES]],
        }
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def cached_integrity_result(path: Any = None) -> dict[str, Any] | None:
    key = _cache_path_key(path)
    with _state_lock:
        if _last_result_path == key and _last_result is not None:
            return dict(_last_result)
    return _read_cache_from_db(path)


def run_integrity_check(now: Any = None, path: Any = None) -> dict[str, Any]:
    """Check panel.db (and community.sqlite if present), cache and return result.

    ``PRAGMA integrity_check`` is chosen over quick_check for the daily slot so
    index/table consistency is covered too; the ~21MB database keeps the run
    short and it never executes in the request/health path. ``foreign_key_check``
    is always run as well because integrity_check does not cover FK violations.
    """
    started = time.perf_counter()
    target = Path(path or db.DB_PATH)
    failures: list[str] = []
    databases: dict[str, str] = {}
    if target == db.DB_PATH and db.pg.configured():
        main_failures = []
        try:
            probe = db.health_probe()
            with db.db() as conn:
                if not probe["ok"] or conn.execute(
                    "SELECT 1 FROM pg_index WHERE NOT indisvalid LIMIT 1"
                ).fetchone():
                    main_failures.append("PostgreSQL schema or index unavailable")
        except Exception:
            main_failures.append("PostgreSQL health check failed")
    else:
        main_failures = _check_file_integrity(target, "main") if target.is_file() else [
            _sanitize_failure("check_failed database file missing", label="main")
        ]
    failures.extend(main_failures)
    databases["main"] = "ok" if not main_failures else "failed"
    community = Path(db.DATA_DIR) / "community.sqlite"
    if target == db.DB_PATH and db.pg.configured():
        databases["community"] = databases["main"]
    elif community.is_file():
        community_failures = _check_file_integrity(community, "community")
        failures.extend(community_failures)
        databases["community"] = "ok" if not community_failures else "failed"
    else:
        databases["community"] = "not_present"
    failures = failures[:MAX_INTEGRITY_FAILURES]
    result: dict[str, Any] = {
        "ok": not failures,
        "checked_at": _normalize_timestamp(now),
        "failures": failures,
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 1),
        "databases": databases,
    }
    _store_cache(result, target)
    return result


def integrity_status(path: Any = None) -> dict[str, Any]:
    """Read-only healthz view of the last cached integrity result + current WAL size."""
    target = Path(path or db.DB_PATH)
    cached = cached_integrity_result(target) or {}
    failures = cached.get("failures") if isinstance(cached, dict) else None
    failures = [str(item)[:MAX_FAILURE_CHARS] for item in (failures or [])][:MAX_INTEGRITY_FAILURES]
    verified = isinstance(cached, dict) and isinstance(cached.get("ok"), bool)
    detail = "; ".join(failures)[:300] if failures else None
    return {
        "ok": bool(cached["ok"]) if verified else None,
        "last_check_at": cached.get("checked_at") if verified else None,
        "failures": failures if verified else [],
        "detail": detail if verified else None,
        "wal_size_bytes": wal_size_bytes(target),
    }
