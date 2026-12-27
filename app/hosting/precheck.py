"""Submission pre-checks for hosted accounts (phase-three task 3).

The checks are intentionally offline: they inspect stored credentials, proxy
configuration, identity fingerprints and the most recent quota snapshot.  A
successful quota read within the last ten minutes is the evidence that the
credential and proxy work, so this module never touches the network.

``run_precheck`` owns no transaction and writes ``hosting_prechecks`` on a
best-effort basis so old databases without the new table keep working.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from datetime import datetime
from decimal import Decimal
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from .. import db

log = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Shanghai")
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
CHECK_NAMES = ("identity", "credential", "proxy", "balance")

_CREDENTIAL_FIELDS = (
    "api_key",
    "access_token",
    "accessToken",
    "token",
    "cookie",
    "session_key",
    "refresh_token",
    "refreshToken",
)
_OFFICIAL_FIELDS = (
    "official_key_v1",
    "official_oauth_v1",
    "official_access_token",
    "official_refresh_token",
)


def _normalize_now(now: object) -> datetime:
    if now is None:
        return datetime.now(TZ)
    if isinstance(now, datetime):
        moment = now
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=TZ)
        return moment.astimezone(TZ)
    if isinstance(now, bool):
        return datetime.now(TZ)
    if isinstance(now, (int, float, Decimal)):
        try:
            epoch = float(now)
            if not math.isfinite(epoch):
                raise ValueError
            return datetime.fromtimestamp(epoch, TZ)
        except (OverflowError, OSError, TypeError, ValueError):
            return datetime.now(TZ)
    if isinstance(now, str):
        text = now.strip()
        for fmt in (TIME_FORMAT, "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(text, fmt).replace(tzinfo=TZ)
            except ValueError:
                continue
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return datetime.now(TZ)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=TZ)
        return moment.astimezone(TZ)
    return datetime.now(TZ)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone() is not None
    except sqlite3.Error:
        return False


def _row_value(row: Any, index: int) -> Any:
    try:
        return row[index]
    except (IndexError, KeyError, TypeError):
        try:
            return row[str(index)]
        except Exception:
            return None


def _nonempty(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (dict, list, tuple, set)):
        return bool(value)
    return value is not None and value is not False and value != 0


def _check_identity(conn: sqlite3.Connection, aid: int) -> dict[str, Any]:
    if not _table_exists(conn, "hosting_identity"):
        return {"passed": False, "detail": "身份指纹表不可用，无法确认身份"}
    try:
        rows = conn.execute(
            "SELECT fp FROM hosting_identity WHERE aid=?", (aid,)
        ).fetchall()
    except sqlite3.Error as exc:
        log.warning("identity precheck query failed: aid=%s: %s", aid, exc)
        return {"passed": False, "detail": "身份指纹读取失败"}
    fingerprints = [str(_row_value(row, 0)) for row in rows if _row_value(row, 0)]
    if not fingerprints:
        return {
            "passed": False,
            "detail": "未找到该账户的身份指纹（不阻断提交）",
        }
    placeholders = ",".join("?" for _ in fingerprints)
    try:
        conflicts = conn.execute(
            f"""SELECT DISTINCT aid FROM hosting_identity
                 WHERE fp IN ({placeholders}) AND aid<>?""",
            [*fingerprints, aid],
        ).fetchall()
    except sqlite3.Error as exc:
        log.warning("identity conflict precheck failed: aid=%s: %s", aid, exc)
        return {"passed": False, "detail": "身份指纹冲突检查失败"}
    conflict_aids = sorted(
        {_row_value(row, 0) for row in conflicts if _row_value(row, 0) is not None}
    )
    if conflict_aids:
        return {
            "passed": False,
            "detail": "身份指纹与其他账户冲突：" + ",".join(
                str(item) for item in conflict_aids
            ),
        }
    return {
        "passed": True,
        "detail": f"身份指纹正常（{len(fingerprints)} 项）",
    }


def _check_credential(conn: sqlite3.Connection, aid: int) -> dict[str, Any]:
    if not _table_exists(conn, "accounts"):
        return {"passed": False, "detail": "账户凭据不可读取"}
    try:
        row = conn.execute(
            "SELECT credential FROM accounts WHERE id=?", (aid,)
        ).fetchone()
    except sqlite3.Error as exc:
        log.warning("credential precheck query failed: aid=%s: %s", aid, exc)
        return {"passed": False, "detail": "账户凭据读取失败"}
    if row is None:
        return {"passed": False, "detail": "账户不存在"}
    raw = _row_value(row, 0)
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {"passed": False, "detail": "凭据 JSON 无法解析"}
    if not isinstance(raw, str) or not raw.strip():
        return {"passed": False, "detail": "凭据为空"}
    credential = db.parse_credential(raw)
    if not credential and raw.strip() not in ("{}",):
        return {"passed": False, "detail": "凭据 JSON 无法解析"}
    if not isinstance(credential, dict):
        return {"passed": False, "detail": "凭据格式无效"}

    present: list[str] = []
    for field in _CREDENTIAL_FIELDS:
        if _nonempty(credential.get(field)):
            present.append(field)
    official = False
    for field in _OFFICIAL_FIELDS:
        if _nonempty(credential.get(field)):
            official = True
            break
    if not official:
        nested = credential.get("official")
        if isinstance(nested, Mapping):
            official = any(_nonempty(value) for value in nested.values())
        elif isinstance(nested, (list, tuple)):
            official = bool(nested)
    if not present and not official:
        return {"passed": False, "detail": "凭据缺少有效凭据字段"}
    labels = list(present)
    if official:
        labels.append("official")
    return {
        "passed": True,
        "detail": "凭据字段有效：" + ",".join(labels),
    }


def _load_settings(conn: sqlite3.Connection, settings: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if settings is not None:
        return settings
    try:
        return db.load_settings(conn)
    except TypeError:
        # Tolerate tests/callers patching load_settings without the conn arg.
        return db.load_settings()


def _check_proxy(
    conn: sqlite3.Connection,
    aid: int,
    settings: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if not _table_exists(conn, "accounts"):
        return {"passed": False, "detail": "账户信息不可读取"}
    try:
        row = conn.execute(
            "SELECT profile FROM accounts WHERE id=?", (aid,)
        ).fetchone()
    except sqlite3.Error as exc:
        log.warning("proxy precheck profile query failed: aid=%s: %s", aid, exc)
        return {"passed": False, "detail": "账户代理配置读取失败"}
    if row is None:
        return {"passed": False, "detail": "账户不存在"}
    raw_profile = _row_value(row, 0)
    if raw_profile is None or raw_profile == "":
        profile: dict[str, Any] = {}
    else:
        if isinstance(raw_profile, (bytes, bytearray)):
            try:
                raw_profile = bytes(raw_profile).decode("utf-8")
            except UnicodeDecodeError:
                return {"passed": False, "detail": "代理配置 JSON 无法解析"}
        profile = db.parse_profile(raw_profile)
        if not isinstance(profile, dict):
            return {"passed": False, "detail": "代理配置格式无效"}
        if (not profile and isinstance(raw_profile, str)
                and raw_profile.strip() not in ("", "{}")):
            return {"passed": False, "detail": "代理配置 JSON 无法解析"}

    try:
        resolved_settings = _load_settings(conn, settings)
        if not isinstance(resolved_settings, Mapping):
            raise ValueError("invalid settings")
    except Exception as exc:
        log.warning("proxy precheck settings unavailable: aid=%s: %s", aid, type(exc).__name__)
        return {"passed": False, "detail": "settings 读取失败，代理状态 unknown"}

    proxy_id = str(profile.get("proxy_id") or "").strip()
    if proxy_id:
        item = None
        proxies = resolved_settings.get("proxies")
        if isinstance(proxies, (list, tuple)):
            for candidate in proxies:
                if (
                    isinstance(candidate, Mapping)
                    and str(candidate.get("id") or "") == proxy_id
                ):
                    item = candidate
                    break
        if item is None:
            return {"passed": False, "detail": f"代理节点不存在：{proxy_id}"}
        if not bool(item.get("enabled", True)):
            return {"passed": False, "detail": f"代理节点已停用：{proxy_id}"}
        return {"passed": True, "detail": f"代理节点可用：{proxy_id}"}

    mode = str(profile.get("proxy_mode") or "").strip().lower()
    if not mode or mode in ("default", "direct"):
        return {"passed": True, "detail": "直连（无代理配置）"}
    if mode == "custom":
        proxy_url = profile.get("proxy_url")
        if isinstance(proxy_url, (list, tuple)):
            has_url = any(str(part).strip() for part in proxy_url)
        else:
            has_url = isinstance(proxy_url, str) and bool(proxy_url.strip())
        if not has_url:
            return {"passed": False, "detail": "自定义代理缺少 proxy_url"}
        return {"passed": True, "detail": "自定义代理配置有效"}
    return {"passed": False, "detail": f"代理模式无效：{mode}"}


def _load_precheck_policy(conn: sqlite3.Connection) -> dict[str, Any]:
    """Read the hosting policy for precheck, tolerating legacy databases."""
    try:
        from .policy import normalize_policy
    except Exception:
        return {}
    try:
        if not _table_exists(conn, "hosting_policy"):
            return normalize_policy({})
        row = conn.execute(
            "SELECT value FROM hosting_policy WHERE id=1"
        ).fetchone()
        if row is None:
            return normalize_policy({})
        raw = _row_value(row, 0)
        if isinstance(raw, (str, bytes, bytearray)):
            data = json.loads(raw)
        else:
            data = raw
        return normalize_policy(data if isinstance(data, Mapping) else {})
    except Exception:
        try:
            return normalize_policy({})
        except Exception:
            return {}


def _account_app(conn: sqlite3.Connection, aid: int) -> str | None:
    if not _table_exists(conn, "accounts"):
        return None
    try:
        row = conn.execute(
            "SELECT app FROM accounts WHERE id=?", (aid,)
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    app = _row_value(row, 0)
    return app if isinstance(app, str) and app else None


def _effective_min_balance(
    conn: sqlite3.Connection,
    aid: int,
    policy_cfg: Mapping[str, Any] | None,
) -> float:
    app = _account_app(conn, aid)
    if not app:
        return 0.0
    try:
        from .policy import app_policy
        value = app_policy(policy_cfg, app).get("min_balance", 0)
    except Exception:
        return 0.0
    if isinstance(value, bool):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number) or number < 0:
        return 0.0
    return number


def _balance_outcome(
    kind: Any,
    amount: Any,
    source: str,
    min_balance: float = 0.0,
) -> dict[str, Any]:
    kind_text = str(kind or "").strip()
    if not kind_text or kind_text.lower() == "unknown":
        return {"passed": False, "detail": f"{source} 余额类型未知"}
    number: float | None = None
    if amount is not None and not isinstance(amount, bool):
        try:
            number = float(amount)
        except (TypeError, ValueError):
            number = None
        if number is not None and not math.isfinite(number):
            number = None
    min_value = max(0.0, float(min_balance or 0.0))
    min_display = int(min_value) if min_value.is_integer() else round(min_value, 8)
    if number is not None and abs(number) <= 1e-12:
        detail = f"{source} 余额为 0（不阻断提交）"
        if min_value > 0:
            detail = (
                f"{source} 余额为 0，低于最低要求 {min_display}（不阻断提交）"
            )
        return {"passed": False, "detail": detail}
    if number is not None and number < 0:
        return {"passed": False, "detail": f"{source} 余额无效"}
    if number is not None and min_value > 0 and number + 1e-12 < min_value:
        display = int(number) if number.is_integer() else round(number, 8)
        return {
            "passed": False,
            "detail": (
                f"{source} 余额 {display} 低于最低要求 {min_display}（不阻断提交）"
            ),
        }
    if number is None:
        return {"passed": True, "detail": f"{source} 余额可用（{kind_text}）"}
    display = int(number) if number.is_integer() else round(number, 8)
    return {"passed": True, "detail": f"{source} 余额可用（{kind_text} {display}）"}


def _check_balance(
    conn: sqlite3.Connection,
    aid: int,
    quota: Mapping[str, Any] | None,
    min_balance: float = 0.0,
) -> dict[str, Any]:
    if isinstance(quota, Mapping):
        kind = quota.get("kind")
        if str(kind or "").strip().lower() == "unknown":
            return {"passed": False, "detail": "quota 余额类型未知"}
        return _balance_outcome(kind, quota.get("amount"), "quota", min_balance)
    if not _table_exists(conn, "hosting_quota_snapshots"):
        return {"passed": False, "detail": "无余额快照"}
    try:
        row = conn.execute(
            """SELECT kind, amount FROM hosting_quota_snapshots
                WHERE aid=?
                ORDER BY captured_at DESC, rowid DESC
                LIMIT 1""",
            (aid,),
        ).fetchone()
    except sqlite3.Error as exc:
        log.warning("balance precheck snapshot query failed: aid=%s: %s", aid, exc)
        return {"passed": False, "detail": "余额快照读取失败"}
    if row is None:
        return {"passed": False, "detail": "无余额快照"}
    return _balance_outcome(
        _row_value(row, 0), _row_value(row, 1), "快照", min_balance
    )


def _persist_precheck(
    conn: sqlite3.Connection,
    aid: int,
    checked_at: str,
    passed: bool,
    checks: Mapping[str, Any],
) -> bool:
    if not _table_exists(conn, "hosting_prechecks"):
        return False
    detail = json.dumps(dict(checks), ensure_ascii=False)
    savepoint = "hosting_precheck_write"
    try:
        conn.execute(f"SAVEPOINT {savepoint}")
    except sqlite3.Error as exc:
        log.warning("precheck savepoint failed: aid=%s: %s", aid, exc)
        return False
    try:
        conn.execute(
            """INSERT INTO hosting_prechecks(aid, checked_at, passed, detail_json)
                   VALUES(?,?,?,?)
                   ON CONFLICT(aid) DO UPDATE SET
                       checked_at=excluded.checked_at,
                       passed=excluded.passed,
                       detail_json=excluded.detail_json""",
            (aid, checked_at, int(bool(passed)), detail),
        )
    except Exception as exc:
        try:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        except sqlite3.Error:
            pass
        log.warning("precheck persistence skipped: aid=%s: %s", aid, exc)
        return False
    try:
        conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except sqlite3.Error as exc:
        log.warning("precheck savepoint release failed: aid=%s: %s", aid, exc)
    return True


def run_precheck(
    conn: sqlite3.Connection,
    aid: int,
    quota: Mapping[str, Any] | None = None,
    now: object = None,
    settings: Mapping[str, Any] | None = None,
    policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the four offline submission checks and persist the result."""
    try:
        aid_int = int(aid)
    except (TypeError, ValueError):
        aid_int = aid
    checked_at = _normalize_now(now).strftime(TIME_FORMAT)
    policy_cfg = policy if isinstance(policy, Mapping) else _load_precheck_policy(conn)
    min_balance = _effective_min_balance(conn, aid_int, policy_cfg)

    def _safe(check, *args) -> dict[str, Any]:
        try:
            result = check(*args)
            if not isinstance(result, dict):
                raise TypeError("check result must be dict")
            return {
                "passed": bool(result.get("passed")),
                "detail": str(result.get("detail") or ""),
            }
        except Exception as exc:
            log.warning("hosting precheck failed: aid=%s check=%s: %s", aid_int, check.__name__, exc)
            return {"passed": False, "detail": "预检异常"}

    checks = {
        "identity": _safe(_check_identity, conn, aid_int),
        "credential": _safe(_check_credential, conn, aid_int),
        "proxy": _safe(_check_proxy, conn, aid_int, settings),
        "balance": _safe(_check_balance, conn, aid_int, quota, min_balance),
    }
    passed = all(bool(item.get("passed")) for item in checks.values())
    result = {
        "passed": passed,
        "checked_at": checked_at,
        "checks": checks,
    }

    try:
        _persist_precheck(
            conn, aid_int, checked_at, passed, checks
        )
    except Exception as exc:
        log.warning("precheck persistence failed: aid=%s: %s", aid_int, exc)
    return result


def _parse_checks(detail_json: Any) -> dict[str, Any]:
    if not isinstance(detail_json, str) or not detail_json.strip():
        return {}
    try:
        parsed = json.loads(detail_json)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    if isinstance(parsed.get("checks"), dict):
        parsed = parsed["checks"]
    return {
        name: parsed[name]
        for name in CHECK_NAMES
        if name in parsed and isinstance(parsed[name], dict)
    }


def latest_prechecks(
    conn: sqlite3.Connection, aids
) -> dict[int, dict[str, Any]]:
    """Return the latest saved precheck payload per aid (best-effort)."""
    try:
        aid_list = list(dict.fromkeys(int(aid) for aid in (aids or [])))
    except (TypeError, ValueError):
        return {}
    if not aid_list or not _table_exists(conn, "hosting_prechecks"):
        return {}
    placeholders = ",".join("?" for _ in aid_list)
    try:
        rows = conn.execute(
            f"""SELECT aid, checked_at, passed, detail_json
                  FROM hosting_prechecks
                 WHERE aid IN ({placeholders})""",
            aid_list,
        ).fetchall()
    except sqlite3.Error as exc:
        log.warning("latest prechecks query failed: %s", exc)
        return {}
    result: dict[int, dict[str, Any]] = {}
    for row in rows:
        aid = _row_value(row, 0)
        try:
            aid_int = int(aid)
        except (TypeError, ValueError):
            continue
        result[aid_int] = {
            "passed": bool(_row_value(row, 2)),
            "checked_at": _row_value(row, 1),
            "checks": _parse_checks(_row_value(row, 3)),
        }
    return result


def latest_precheck(
    conn: sqlite3.Connection, aid: int
) -> dict[str, Any] | None:
    try:
        aid_int = int(aid)
    except (TypeError, ValueError):
        return None
    return latest_prechecks(conn, [aid_int]).get(aid_int)
