"""Read-only aggregate billing consistency audit for a local/copied panel DB.

The audit never returns per-user or per-key details: every metric is an
aggregate count, sum or status.  It opens SQLite with ``mode=ro`` and
``PRAGMA query_only=ON`` so it cannot modify the inspected database.

This module complements ``app.reconciliation``: that module reconciles
upstream relay receipts against our recorded cost, while this module audits
the internal billing invariants across holds, usage logs, hosting ledger
refunds and wallet balance flows.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
STEP = Decimal("0.00000001")
TOL = Decimal("0.000001")
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

EXIT_OK = 0
EXIT_WARN = 1
EXIT_FAIL = 2
EXIT_ERROR = 3

STATUS_RANK = {"ok": 0, "warn": 1, "fail": 2}


def _d(value: Any, default: str = "0") -> Decimal:
    if value is None or isinstance(value, bool):
        return Decimal(default)
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(default)
    return number if number.is_finite() else Decimal(default)


def _money(value: Any) -> float:
    return float(_d(value).quantize(STEP, rounding=ROUND_HALF_UP))


def _rate(numerator: Any, denominator: Any, scale: Decimal = Decimal(100)) -> float | None:
    den = _d(denominator)
    if den == 0:
        return None
    return float((_d(numerator) / den * scale).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))


def _now_datetime(now: Any = None) -> datetime:
    if now is None:
        return datetime.now(TZ)
    if isinstance(now, datetime):
        return now.astimezone(TZ) if now.tzinfo else now.replace(tzinfo=TZ)
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return datetime.fromtimestamp(float(now), TZ)
    if isinstance(now, str):
        try:
            return datetime.strptime(now, TIME_FORMAT).replace(tzinfo=TZ)
        except ValueError:
            pass
    raise ValueError("now must be None, datetime, epoch seconds or YYYY-MM-DD HH:MM:SS")


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.OperationalError:
        return set()


def _worst(statuses: Iterable[str]) -> str:
    worst = "ok"
    for status in statuses:
        if STATUS_RANK.get(status, 0) > STATUS_RANK[worst]:
            worst = status
    return worst


def _exit_code(status: str) -> int:
    if status == "fail":
        return EXIT_FAIL
    if status == "warn":
        return EXIT_WARN
    return EXIT_OK


def _sub(
    check_id: str,
    status: str,
    threshold: str,
    metrics: dict[str, Any],
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": check_id,
        "status": status,
        "threshold": threshold,
        "metrics": metrics,
    }
    if reason:
        item["reason"] = reason
    return item


def _section(
    check_id: str,
    title: str,
    subchecks: list[dict[str, Any]],
    *,
    metrics: dict[str, Any] | None = None,
    notes: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "title": title,
        "status": _worst(item["status"] for item in subchecks) if subchecks else "ok",
        "metrics": metrics or {},
        "subchecks": subchecks,
        "notes": notes or [],
    }


def _chunks(values: list[Any], size: int = 400):
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _json_object(raw: Any) -> dict[str, Any]:
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {}
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _int_value(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


_RATE_FIELDS = ("input_per_m", "output_per_m", "cache_read_per_m", "cache_write_per_m")


def _snapshot_price_signal(raw: Any, *, model: Any = None) -> str:
    """Classify a frozen price_snapshot as positive, zero, missing or unpriced.

    ``sale`` rates describe what the customer should be charged, so they take
    precedence over ``market`` rates: a 0-factor/free group still carries a
    non-zero market price in its snapshot while its sale price is zero.
    """
    if raw is None:
        return "missing"
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return "unpriced"
    if isinstance(raw, str):
        if not raw.strip():
            return "missing"
        try:
            obj = json.loads(raw)
        except (TypeError, ValueError):
            return "unpriced"
    elif isinstance(raw, dict):
        obj = raw
    else:
        return "unpriced"
    if not isinstance(obj, dict):
        return "unpriced"

    # Per-call image snapshots charge the customer-facing unit_price_od;
    # base_per_call is only the pre-factor base price.
    if "unit_price_od" in obj:
        unit_price = _d(obj.get("unit_price_od"))
        if unit_price > 0:
            return "positive"
        if unit_price == 0:
            return "zero"
        return "unpriced"

    for field in ("sale", "sale_rates"):
        rates = obj.get(field)
        if isinstance(rates, dict) and any(name in rates for name in _RATE_FIELDS):
            if any(_d(rates.get(name)) > 0 for name in _RATE_FIELDS):
                return "positive"
            return "zero"
    if any(name in obj for name in _RATE_FIELDS):
        if any(_d(obj.get(name)) > 0 for name in _RATE_FIELDS):
            return "positive"
        return "zero"

    model_names = [str(obj.get("model") or ""), str(model or "")]
    if any(name.strip().lower().endswith(("-free", ":free")) for name in model_names):
        return "zero"
    if "factor" in obj and _d(obj.get("factor")) == 0:
        return "zero"

    market = obj.get("market")
    if isinstance(market, dict) and any(name in market for name in _RATE_FIELDS):
        if any(_d(market.get(name)) > 0 for name in _RATE_FIELDS):
            return "positive"
        return "zero"
    if "base_per_call" in obj:
        base_price = _d(obj.get("base_per_call"))
        if base_price > 0:
            return "positive"
        if base_price == 0:
            return "zero"
    return "unpriced"


def _snapshot_zero_sale_positive_market(raw: Any) -> bool:
    """Whether sale/cost rates are all zero while the market rates are positive."""
    if raw is None:
        return False
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return False
    if isinstance(raw, str):
        if not raw.strip():
            return False
        try:
            obj = json.loads(raw)
        except (TypeError, ValueError):
            return False
    elif isinstance(raw, dict):
        obj = raw
    else:
        return False
    if not isinstance(obj, dict):
        return False
    rate_sets = []
    for field in ("sale", "sale_rates", "cost", "cost_rates"):
        rates = obj.get(field)
        if isinstance(rates, dict) and any(name in rates for name in _RATE_FIELDS):
            rate_sets.append(rates)
    if not rate_sets and any(name in obj for name in _RATE_FIELDS):
        rate_sets.append(obj)
    if not rate_sets:
        return False
    if any(
        _d(rates.get(name)) > 0
        for rates in rate_sets
        for name in _RATE_FIELDS
    ):
        return False
    market = obj.get("market")
    if not isinstance(market, dict) or not any(name in market for name in _RATE_FIELDS):
        return False
    return any(_d(market.get(name)) > 0 for name in _RATE_FIELDS)


# ---------------------------------------------------------------------------
# Holds vs settlement
# ---------------------------------------------------------------------------


def _audit_holds(conn: sqlite3.Connection, now_dt: datetime) -> dict[str, Any]:
    now_epoch = int(now_dt.timestamp())
    hold_grace_seconds = 3600
    hold_grace_cutoff = now_epoch - hold_grace_seconds
    subchecks: list[dict[str, Any]] = []
    notes = [
        "Only holds still present in the DB are observable; released holds have no history row.",
        "Difference distribution covers holds that remain while the same request_id has a settled usage log.",
    ]
    metrics: dict[str, Any] = {
        "gateway_holds_available": _table_exists(conn, "gateway_charge_holds"),
        "hosting_holds_available": _table_exists(conn, "hosting_budget_holds"),
    }

    if metrics["gateway_holds_available"]:
        (
            total_count,
            total_amount,
            expired_count,
            expired_amount,
            active_count,
            active_amount,
            expired_within_grace_count,
            expired_within_grace_amount,
            expired_beyond_grace_count,
            expired_beyond_grace_amount,
        ) = conn.execute(
            """SELECT COUNT(*), COALESCE(SUM(amount_od),0),
                      COALESCE(SUM(CASE WHEN expires_at <= ? THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN expires_at <= ? THEN amount_od ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN expires_at > ? THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN expires_at > ? THEN amount_od ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN expires_at <= ? AND expires_at >= ? THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN expires_at <= ? AND expires_at >= ? THEN amount_od ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN expires_at < ? THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN expires_at < ? THEN amount_od ELSE 0 END),0)
                 FROM gateway_charge_holds""",
            (
                now_epoch,
                now_epoch,
                now_epoch,
                now_epoch,
                now_epoch,
                hold_grace_cutoff,
                now_epoch,
                hold_grace_cutoff,
                hold_grace_cutoff,
                hold_grace_cutoff,
            ),
        ).fetchone()
        expired_within_grace_count = int(expired_within_grace_count or 0)
        expired_beyond_grace_count = int(expired_beyond_grace_count or 0)
        metrics["gateway_holds"] = {
            "total_count": int(total_count or 0),
            "total_amount_od": _money(total_amount),
            "active_count": int(active_count or 0),
            "active_amount_od": _money(active_amount),
            "expired_count": int(expired_count or 0),
            "expired_amount_od": _money(expired_amount),
            "expired_within_grace_count": expired_within_grace_count,
            "expired_within_grace_amount_od": _money(expired_within_grace_amount),
            "expired_beyond_grace_count": expired_beyond_grace_count,
            "expired_beyond_grace_amount_od": _money(expired_beyond_grace_amount),
            "grace_seconds": hold_grace_seconds,
        }
        if expired_beyond_grace_count > 0:
            expired_gateway_status = "fail"
        elif int(expired_count or 0) > 0:
            expired_gateway_status = "warn"
        else:
            expired_gateway_status = "ok"
        subchecks.append(
            _sub(
                "expired_gateway_holds",
                expired_gateway_status,
                "ok: count=0; warn: expired (expires_at <= now) within 1h grace; fail: any expired hold older than 1h",
                {
                    "expired_count": int(expired_count or 0),
                    "expired_amount_od": _money(expired_amount),
                    "expired_within_grace_count": expired_within_grace_count,
                    "expired_within_grace_amount_od": _money(expired_within_grace_amount),
                    "expired_beyond_grace_count": expired_beyond_grace_count,
                    "expired_beyond_grace_amount_od": _money(expired_beyond_grace_amount),
                    "grace_seconds": hold_grace_seconds,
                },
            )
        )

        residual_count = residual_amount = 0
        if _table_exists(conn, "gateway_usage_logs"):
            residual_count, residual_amount = conn.execute(
                """SELECT COUNT(*), COALESCE(SUM(h.amount_od),0)
                     FROM gateway_charge_holds h
                    WHERE EXISTS (
                        SELECT 1 FROM gateway_usage_logs l
                         WHERE l.request_id=h.request_id
                           AND l.request_id IS NOT NULL
                           AND TRIM(l.request_id)<>''
                    )"""
            ).fetchone()
        metrics["gateway_residual_settled_holds"] = {
            "count": int(residual_count or 0),
            "amount_od": _money(residual_amount),
        }
        subchecks.append(
            _sub(
                "settled_residual_gateway_holds",
                "ok" if int(residual_count or 0) == 0 else "fail",
                "ok: count=0; fail: any hold whose request_id already has a usage log",
                {
                    "count": int(residual_count or 0),
                    "amount_od": _money(residual_amount),
                },
            )
        )

        if _table_exists(conn, "gateway_usage_logs"):
            row = conn.execute(
                """SELECT COUNT(*),
                          COALESCE(SUM(CASE WHEN ABS(h.amount_od-u.cost_od) <= ? THEN 1 ELSE 0 END),0),
                          COALESCE(SUM(CASE WHEN h.amount_od-u.cost_od > ? THEN 1 ELSE 0 END),0),
                          COALESCE(SUM(CASE WHEN u.cost_od-h.amount_od > ? THEN 1 ELSE 0 END),0),
                          COALESCE(SUM(CASE WHEN ABS(h.amount_od-u.cost_od) > ? AND ABS(h.amount_od-u.cost_od) <= 0.01 THEN 1 ELSE 0 END),0),
                          COALESCE(SUM(CASE WHEN ABS(h.amount_od-u.cost_od) > 0.01 AND ABS(h.amount_od-u.cost_od) <= 1 THEN 1 ELSE 0 END),0),
                          COALESCE(SUM(CASE WHEN ABS(h.amount_od-u.cost_od) > 1 THEN 1 ELSE 0 END),0),
                          COALESCE(SUM(h.amount_od-u.cost_od),0),
                          COALESCE(SUM(ABS(h.amount_od-u.cost_od)),0),
                          COALESCE(MIN(h.amount_od-u.cost_od),0),
                          COALESCE(MAX(h.amount_od-u.cost_od),0)
                     FROM gateway_charge_holds h
                     JOIN (
                           SELECT request_id, MIN(cost_od) AS cost_od
                             FROM gateway_usage_logs
                            WHERE request_id IS NOT NULL AND TRIM(request_id)<>''
                            GROUP BY request_id
                     ) u ON u.request_id=h.request_id""",
                (float(TOL), float(TOL), float(TOL), float(TOL)),
            ).fetchone()
            matched = int(row[0] or 0)
            dist = {
                "matched_count": matched,
                "equal_count": int(row[1] or 0),
                "hold_exceeds_settled_count": int(row[2] or 0),
                "hold_below_settled_count": int(row[3] or 0),
                "buckets_abs_diff": {
                    "gt_0_le_0_01": int(row[4] or 0),
                    "gt_0_01_le_1": int(row[5] or 0),
                    "gt_1": int(row[6] or 0),
                },
                "net_diff_od": _money(row[7]),
                "total_abs_diff_od": _money(row[8]),
                "min_diff_od": _money(row[9]),
                "max_diff_od": _money(row[10]),
            }
            metrics["hold_vs_settlement_difference"] = dist
            diff_fail = matched > 0 and _d(dist["total_abs_diff_od"]) > TOL
            subchecks.append(
                _sub(
                    "hold_vs_settlement_difference",
                    "fail" if diff_fail else "ok",
                    "ok: no matched residual hold or all |hold - settled| <= 0.000001; fail: any matched difference > 0.000001",
                    dist,
                )
            )
        else:
            metrics["hold_vs_settlement_difference"] = {
                "matched_count": 0,
                "note": "gateway_usage_logs table missing",
            }
    else:
        subchecks.append(
            _sub(
                "expired_gateway_holds",
                "ok",
                "ok: table missing / not applicable",
                {"available": False},
            )
        )

    if metrics["hosting_holds_available"]:
        (
            total_count,
            total_amount,
            expired_count,
            expired_amount,
            active_count,
            active_amount,
            expired_within_grace_count,
            expired_within_grace_amount,
            expired_beyond_grace_count,
            expired_beyond_grace_amount,
        ) = conn.execute(
            """SELECT COUNT(*), COALESCE(SUM(amount_od),0),
                      COALESCE(SUM(CASE WHEN expires_at <= ? THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN expires_at <= ? THEN amount_od ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN expires_at > ? THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN expires_at > ? THEN amount_od ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN expires_at <= ? AND expires_at >= ? THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN expires_at <= ? AND expires_at >= ? THEN amount_od ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN expires_at < ? THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN expires_at < ? THEN amount_od ELSE 0 END),0)
                 FROM hosting_budget_holds""",
            (
                now_epoch,
                now_epoch,
                now_epoch,
                now_epoch,
                now_epoch,
                hold_grace_cutoff,
                now_epoch,
                hold_grace_cutoff,
                hold_grace_cutoff,
                hold_grace_cutoff,
            ),
        ).fetchone()
        expired_within_grace_count = int(expired_within_grace_count or 0)
        expired_beyond_grace_count = int(expired_beyond_grace_count or 0)
        metrics["hosting_holds"] = {
            "total_count": int(total_count or 0),
            "total_amount_od": _money(total_amount),
            "active_count": int(active_count or 0),
            "active_amount_od": _money(active_amount),
            "expired_count": int(expired_count or 0),
            "expired_amount_od": _money(expired_amount),
            "expired_within_grace_count": expired_within_grace_count,
            "expired_within_grace_amount_od": _money(expired_within_grace_amount),
            "expired_beyond_grace_count": expired_beyond_grace_count,
            "expired_beyond_grace_amount_od": _money(expired_beyond_grace_amount),
            "grace_seconds": hold_grace_seconds,
        }
        if expired_beyond_grace_count > 0:
            expired_hosting_status = "fail"
        elif int(expired_count or 0) > 0:
            expired_hosting_status = "warn"
        else:
            expired_hosting_status = "ok"
        subchecks.append(
            _sub(
                "expired_hosting_holds",
                expired_hosting_status,
                "ok: count=0; warn: expired (expires_at <= now) within 1h grace; fail: any expired hosting budget hold older than 1h",
                {
                    "expired_count": int(expired_count or 0),
                    "expired_amount_od": _money(expired_amount),
                    "expired_within_grace_count": expired_within_grace_count,
                    "expired_within_grace_amount_od": _money(expired_within_grace_amount),
                    "expired_beyond_grace_count": expired_beyond_grace_count,
                    "expired_beyond_grace_amount_od": _money(expired_beyond_grace_amount),
                    "grace_seconds": hold_grace_seconds,
                },
            )
        )
        conditions = []
        if _table_exists(conn, "gateway_usage_logs"):
            conditions.append(
                "EXISTS (SELECT 1 FROM gateway_usage_logs l "
                "WHERE l.request_id=b.request_id AND l.request_id IS NOT NULL "
                "AND TRIM(l.request_id)<>'')"
            )
        if _table_exists(conn, "hosting_requests"):
            conditions.append(
                "EXISTS (SELECT 1 FROM hosting_requests r "
                "WHERE r.rid=b.request_id AND r.log_id IS NOT NULL)"
            )
        if conditions:
            hosting_residual_count, hosting_residual_amount = conn.execute(
                f"""SELECT COUNT(*), COALESCE(SUM(b.amount_od),0)
                      FROM hosting_budget_holds b
                     WHERE {' OR '.join(conditions)}"""
            ).fetchone()
        else:
            hosting_residual_count, hosting_residual_amount = 0, 0
        metrics["hosting_residual_settled_holds"] = {
            "count": int(hosting_residual_count or 0),
            "amount_od": _money(hosting_residual_amount),
        }
        subchecks.append(
            _sub(
                "settled_residual_hosting_holds",
                "ok" if int(hosting_residual_count or 0) == 0 else "fail",
                "ok: count=0; fail: any hosting budget hold with a settled log/request",
                {
                    "count": int(hosting_residual_count or 0),
                    "amount_od": _money(hosting_residual_amount),
                },
            )
        )
    else:
        subchecks.append(
            _sub(
                "expired_hosting_holds",
                "ok",
                "ok: table missing / not applicable",
                {"available": False},
            )
        )

    return _section("holds", "Pre-charge holds vs settlement", subchecks, metrics=metrics, notes=notes)


# ---------------------------------------------------------------------------
# Usage logs
# ---------------------------------------------------------------------------


def _audit_usage_logs(conn: sqlite3.Connection) -> dict[str, Any]:
    if not _table_exists(conn, "gateway_usage_logs"):
        return _section(
            "usage_logs",
            "Usage logs consistency",
            [_sub("usage_logs_table", "ok", "ok: table missing / not applicable", {"available": False})],
            metrics={"available": False},
        )
    cols = _columns(conn, "gateway_usage_logs")
    subchecks: list[dict[str, Any]] = []

    total, blank_rid = conn.execute(
        """SELECT COUNT(*),
                  COALESCE(SUM(CASE WHEN request_id IS NULL OR TRIM(request_id)='' THEN 1 ELSE 0 END),0)
             FROM gateway_usage_logs"""
    ).fetchone()
    total = int(total or 0)
    duplicate_groups, duplicate_extra = conn.execute(
        """SELECT COALESCE(SUM(CASE WHEN c > 1 THEN 1 ELSE 0 END),0),
                  COALESCE(SUM(CASE WHEN c > 1 THEN c - 1 ELSE 0 END),0)
             FROM (
                   SELECT COUNT(*) AS c
                     FROM gateway_usage_logs
                    WHERE request_id IS NOT NULL AND TRIM(request_id)<>''
                    GROUP BY request_id
             )"""
    ).fetchone()
    duplicate_groups, duplicate_extra = int(duplicate_groups or 0), int(duplicate_extra or 0)
    metrics: dict[str, Any] = {
        "total_rows": total,
        "blank_request_id_rows": int(blank_rid or 0),
        "duplicate_groups": duplicate_groups,
        "duplicate_extra_rows": duplicate_extra,
    }
    subchecks.append(
        _sub(
            "duplicate_request_id",
            "ok" if duplicate_extra == 0 else "fail",
            "ok: duplicate rows=0; fail: any non-empty request_id repeated",
            {"duplicate_groups": duplicate_groups, "duplicate_extra_rows": duplicate_extra},
        )
    )

    if "upstream_cost_od" in cols:
        upstream_count_expr = "COALESCE(SUM(CASE WHEN upstream_cost_od < 0 THEN 1 ELSE 0 END),0)"
        upstream_sum_expr = "COALESCE(SUM(CASE WHEN upstream_cost_od < 0 THEN upstream_cost_od ELSE 0 END),0)"
    else:
        upstream_count_expr = "0"
        upstream_sum_expr = "0"
    neg_cost_count, neg_cost_sum, neg_upstream_count, neg_upstream_sum, neg_token_rows, neg_token_sum = conn.execute(
        f"""SELECT
             COALESCE(SUM(CASE WHEN cost_od < 0 THEN 1 ELSE 0 END),0),
             COALESCE(SUM(CASE WHEN cost_od < 0 THEN cost_od ELSE 0 END),0),
             {upstream_count_expr},
             {upstream_sum_expr},
             COALESCE(SUM(CASE WHEN prompt_tokens < 0 OR completion_tokens < 0
                                OR cache_read_tokens < 0 OR cache_write_tokens < 0 THEN 1 ELSE 0 END),0),
             COALESCE(SUM(CASE WHEN prompt_tokens < 0 THEN prompt_tokens ELSE 0 END),0)
             + COALESCE(SUM(CASE WHEN completion_tokens < 0 THEN completion_tokens ELSE 0 END),0)
             + COALESCE(SUM(CASE WHEN cache_read_tokens < 0 THEN cache_read_tokens ELSE 0 END),0)
             + COALESCE(SUM(CASE WHEN cache_write_tokens < 0 THEN cache_write_tokens ELSE 0 END),0)
           FROM gateway_usage_logs"""
    ).fetchone()
    neg_metrics = {
        "negative_cost_rows": int(neg_cost_count or 0),
        "negative_cost_od": _money(neg_cost_sum),
        "negative_upstream_cost_rows": int(neg_upstream_count or 0),
        "negative_upstream_cost_od": _money(neg_upstream_sum),
        "negative_token_rows": int(neg_token_rows or 0),
        "negative_token_sum": int(neg_token_sum or 0),
    }
    metrics["negative_values"] = neg_metrics
    subchecks.append(
        _sub(
            "negative_amount_or_tokens",
            "ok" if not any(
                neg_metrics[key]
                for key in (
                    "negative_cost_rows",
                    "negative_upstream_cost_rows",
                    "negative_token_rows",
                )
            ) else "fail",
            "ok: no negative cost/upstream_cost/token values; fail: any negative value",
            neg_metrics,
        )
    )

    success_zero_count = 0
    zero_positive_price_rows = 0
    zero_free_snapshot_rows = 0
    zero_sale_positive_market_rows = 0
    zero_no_token_rows = 0
    zero_no_snapshot_rows = 0
    zero_unpriced_snapshot_rows = 0
    snapshot_col = "price_snapshot" if "price_snapshot" in cols else "NULL"
    for row in conn.execute(
        f"""SELECT prompt_tokens, completion_tokens, cache_read_tokens,
                   cache_write_tokens, {snapshot_col}, model
              FROM gateway_usage_logs
             WHERE status_code BETWEEN 200 AND 299
               AND (cost_od IS NULL OR ABS(cost_od) < 0.0000000001)"""
    ):
        success_zero_count += 1
        has_tokens = any(
            _d(row[index]) != 0 for index in (0, 1, 2, 3)
        )
        if not has_tokens:
            zero_no_token_rows += 1
            continue
        signal = _snapshot_price_signal(row[4], model=row[5])
        if signal == "positive":
            zero_positive_price_rows += 1
        elif signal == "zero":
            zero_free_snapshot_rows += 1
            if _snapshot_zero_sale_positive_market(row[4]):
                zero_sale_positive_market_rows += 1
        elif signal == "missing":
            zero_no_snapshot_rows += 1
        else:
            zero_unpriced_snapshot_rows += 1

    metrics["success_zero_cost_rows"] = success_zero_count
    success_zero_metrics = {
        "rows": success_zero_count,
        "positive_price_rows": zero_positive_price_rows,
        "zero_cost_no_snapshot_rows": zero_no_snapshot_rows,
        "zero_cost_no_token_rows": zero_no_token_rows,
        "zero_cost_free_snapshot_rows": zero_free_snapshot_rows,
        "zero_sale_positive_market_rows": zero_sale_positive_market_rows,
        "zero_cost_unpriced_snapshot_rows": zero_unpriced_snapshot_rows,
    }
    if zero_positive_price_rows > 0:
        success_zero_status = "fail"
    elif zero_no_snapshot_rows > 0 or zero_unpriced_snapshot_rows > 0:
        success_zero_status = "warn"
    else:
        success_zero_status = "ok"
    subchecks.append(
        _sub(
            "success_with_zero_cost",
            success_zero_status,
            "ok: no 2xx zero-cost row with token usage and a positive price_snapshot; "
            "warn: zero_cost_no_snapshot_rows (historical missing snapshot) or unpriced snapshot rows > 0; "
            "fail: any row with token usage, cost_od == 0 and a positive price_snapshot; "
            "zero-token, zero/free-price snapshot and zero-sale-positive-market rows are counted separately and stay ok",
            success_zero_metrics,
        )
    )

    if "price_snapshot" in cols:
        snap_expr = """price_snapshot IS NOT NULL AND TRIM(price_snapshot)<>''
                       AND json_valid(price_snapshot)
                       AND json_type(price_snapshot,'$.stream_failure') IS NOT NULL"""
    else:
        snap_expr = "0"
    failure_rows, failure_amount, allowed_rows, allowed_amount = conn.execute(
        f"""SELECT COUNT(*), COALESCE(SUM(cost_od),0),
                   COALESCE(SUM(CASE WHEN {snap_expr} THEN 1 ELSE 0 END),0),
                   COALESCE(SUM(CASE WHEN {snap_expr} THEN cost_od ELSE 0 END),0)
              FROM gateway_usage_logs
             WHERE NOT (status_code BETWEEN 200 AND 299)
               AND cost_od > 0"""
    ).fetchone()
    failure_rows, allowed_rows = int(failure_rows or 0), int(allowed_rows or 0)
    anomaly_rows = max(0, failure_rows - allowed_rows)
    anomaly_amount = _d(failure_amount) - _d(allowed_amount)
    failure_metrics = {
        "non_success_positive_cost_rows": failure_rows,
        "non_success_positive_cost_od": _money(failure_amount),
        "documented_partial_stream_rows": allowed_rows,
        "documented_partial_stream_od": _money(allowed_amount),
        "unexplained_non_success_positive_cost_rows": anomaly_rows,
        "unexplained_non_success_positive_cost_od": _money(anomaly_amount),
    }
    metrics["failure_positive_cost"] = failure_metrics
    subchecks.append(
        _sub(
            "failure_with_positive_cost",
            "ok" if anomaly_rows == 0 else "fail",
            "ok: non-2xx positive cost only for rows carrying price_snapshot.stream_failure; fail: any unexplained row",
            failure_metrics,
        )
    )

    if "price_snapshot" in cols:
        missing, invalid = conn.execute(
            """SELECT
                 COALESCE(SUM(CASE WHEN price_snapshot IS NULL OR TRIM(price_snapshot)='' THEN 1 ELSE 0 END),0),
                 COALESCE(SUM(CASE WHEN price_snapshot IS NOT NULL AND TRIM(price_snapshot)<>''
                                    AND NOT json_valid(price_snapshot) THEN 1 ELSE 0 END),0)
                 FROM gateway_usage_logs"""
        ).fetchone()
        era_row = conn.execute(
            """SELECT MIN(created_at) FROM gateway_usage_logs
                WHERE price_snapshot IS NOT NULL AND TRIM(price_snapshot)<>''"""
        ).fetchone()
        snapshot_era_start = era_row[0] if era_row and era_row[0] else None
        missing_where = "(price_snapshot IS NULL OR TRIM(price_snapshot)='')"
    else:
        missing, invalid = total, 0
        snapshot_era_start = None
        missing_where = "1=1"
    missing, invalid = int(missing or 0), int(invalid or 0)
    missing_rate = (round(missing / total, 6) if total else 0.0)
    (
        missing_success_before_era,
        missing_success_after_era,
        missing_failure_rows,
    ) = conn.execute(
        f"""SELECT
              COALESCE(SUM(CASE WHEN status_code BETWEEN 200 AND 299
                                 AND (CAST(? AS TEXT) IS NULL OR created_at IS NULL OR created_at < ?)
                                THEN 1 ELSE 0 END),0),
              COALESCE(SUM(CASE WHEN status_code BETWEEN 200 AND 299
                                 AND CAST(? AS TEXT) IS NOT NULL AND created_at IS NOT NULL AND created_at >= ?
                                THEN 1 ELSE 0 END),0),
              COALESCE(SUM(CASE WHEN status_code IS NULL OR NOT (status_code BETWEEN 200 AND 299)
                                THEN 1 ELSE 0 END),0)
            FROM gateway_usage_logs
           WHERE {missing_where}""",
        (
            snapshot_era_start,
            snapshot_era_start,
            snapshot_era_start,
            snapshot_era_start,
        ),
    ).fetchone()
    missing_success_before_era = int(missing_success_before_era or 0)
    missing_success_after_era = int(missing_success_after_era or 0)
    missing_failure_rows = int(missing_failure_rows or 0)
    snapshot_metrics = {
        "total_rows": total,
        "missing_rows": missing,
        "missing_rate": missing_rate,
        "invalid_json_rows": invalid,
        "missing_success_before_snapshot_era": missing_success_before_era,
        "missing_success_after_snapshot_era": missing_success_after_era,
        "missing_failure_rows": missing_failure_rows,
    }
    metrics["price_snapshot"] = snapshot_metrics
    if invalid > 0:
        snapshot_status = "fail"
    elif missing_success_after_era > 0:
        snapshot_status = "warn"
    else:
        snapshot_status = "ok"
    subchecks.append(
        _sub(
            "price_snapshot_presence",
            snapshot_status,
            "ok: invalid=0 and no 2xx success missing snapshot at/after the first non-empty snapshot era; "
            "warn: any 2xx success missing snapshot at/after snapshot era (new regression); "
            "fail: any invalid JSON; historical before-era and non-2xx failure missing rows stay report-only and ok",
            snapshot_metrics,
        )
    )
    notes = [
        "success_with_zero_cost treats 2xx zero-cost rows with token usage and a positive sale price_snapshot as current undercharge failures.",
        "zero_sale_positive_market_rows are historical retail-price configuration rows whose snapshot sale/cost rates are all zero while market rates are positive; they were charged zero under the configured rules and are not back-charged.",
        "Rows counted in zero_cost_no_snapshot_rows are historical pricing gaps without a price_snapshot: they require manual confirmation and are not evidence of a current undercharge; zero-cost rows are not all missing snapshots.",
        "2xx zero-cost rows with zero token usage, a zero/free price_snapshot, or a free model are counted separately and do not alert.",
        "price_snapshot_presence uses the first non-empty snapshot created_at as era start; only success rows missing a snapshot at/after that era warn, invalid JSON fails, and historical/failure gaps remain visible but ok.",
    ]
    return _section(
        "usage_logs", "Usage logs consistency", subchecks, metrics=metrics, notes=notes
    )


# ---------------------------------------------------------------------------
# Refunds (hosting ledger reversals)
# ---------------------------------------------------------------------------


def _audit_refunds(conn: sqlite3.Connection) -> tuple[dict[str, Any], dict[str, Any]]:
    if not _table_exists(conn, "hosting_ledger"):
        empty_metrics = {"available": False, "refund_count": 0}
        subchecks = [
            _sub("refund_linkage", "ok", "ok: table missing / not applicable", empty_metrics),
        ]
        return empty_metrics, {
            "available": False,
            "subchecks": subchecks,
        }

    refund_rows = conn.execute(
        """SELECT id, usage_log_id, charge_od, fee_od, income_od, state, detail_json
             FROM hosting_ledger
            WHERE kind='refund'
            ORDER BY id"""
    ).fetchall()
    records: list[dict[str, Any]] = []
    for row in refund_rows:
        detail = _json_object(row["detail_json"])
        records.append(
            {
                "id": int(row["id"]),
                "usage_log_id": row["usage_log_id"],
                "charge": _d(row["charge_od"]),
                "fee": _d(row["fee_od"]),
                "income": _d(row["income_od"]),
                "state": row["state"],
                "detail": detail,
                "refund_of": _int_value(detail.get("refund_of")),
                "original_state": detail.get("original_state"),
                "detail_usage": _int_value(detail.get("usage_log_id")),
            }
        )

    target_ids = sorted({r["refund_of"] for r in records if r["refund_of"] is not None})
    usage_ids = sorted(
        {r["usage_log_id"] for r in records if r["usage_log_id"] is not None}
    )
    earns_by_id: dict[int, dict[str, Any]] = {}
    earns_by_usage: dict[Any, dict[str, Any]] = {}
    for chunk in _chunks(target_ids):
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"""SELECT id, usage_log_id, charge_od, fee_od, income_od, state
                  FROM hosting_ledger
                 WHERE kind='earn' AND id IN ({marks})""",
            chunk,
        ).fetchall():
            earns_by_id[int(row["id"])] = {
                "id": int(row["id"]),
                "usage_log_id": row["usage_log_id"],
                "charge": _d(row["charge_od"]),
                "fee": _d(row["fee_od"]),
                "income": _d(row["income_od"]),
                "state": row["state"],
            }
    for chunk in _chunks(usage_ids):
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"""SELECT id, usage_log_id, charge_od, fee_od, income_od, state
                  FROM hosting_ledger
                 WHERE kind='earn' AND usage_log_id IN ({marks})""",
            chunk,
        ).fetchall():
            earns_by_usage[row["usage_log_id"]] = {
                "id": int(row["id"]),
                "usage_log_id": row["usage_log_id"],
                "charge": _d(row["charge_od"]),
                "fee": _d(row["fee_od"]),
                "income": _d(row["income_od"]),
                "state": row["state"],
            }

    orphan_count = missing_refund_of = usage_link_mismatch = detail_usage_mismatch = 0
    orphan_charge = orphan_income = Decimal(0)
    sign_mismatch = state_mismatch = 0
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}

    for record in records:
        target = record["refund_of"]
        original = earns_by_id.get(target) if target is not None else None
        if target is None:
            missing_refund_of += 1
            if record["usage_log_id"] is not None:
                original = earns_by_usage.get(record["usage_log_id"])
        if original is None:
            orphan_count += 1
            orphan_charge += -record["charge"]
            orphan_income += -record["income"]
        if (
            original is not None
            and record["usage_log_id"] is not None
            and original["usage_log_id"] is not None
            and record["usage_log_id"] != original["usage_log_id"]
        ):
            usage_link_mismatch += 1
        if (
            record["detail_usage"] is not None
            and record["usage_log_id"] is not None
            and record["detail_usage"] != record["usage_log_id"]
        ):
            detail_usage_mismatch += 1
        if record["charge"] > 0 or record["fee"] > 0 or record["income"] > 0:
            sign_mismatch += 1

        if original is not None:
            if record["original_state"] in ("pending", "available"):
                expected_original = (
                    "voided" if record["original_state"] == "pending" else "available"
                )
                expected_refund = (
                    "voided" if record["original_state"] == "pending" else "available"
                )
            elif original["state"] == "voided":
                expected_original, expected_refund = "voided", "voided"
            else:
                expected_original, expected_refund = "available", "available"
            if (
                original["state"] != expected_original
                or record["state"] != expected_refund
            ):
                state_mismatch += 1
            key = ("earn", original["id"])
        elif record["usage_log_id"] is not None:
            key = ("usage", record["usage_log_id"])
        elif target is not None:
            key = ("orphan_target", target)
        else:
            key = ("row", record["id"])
        groups.setdefault(key, []).append(record)

    duplicate_groups = duplicate_extra = 0
    duplicate_extra_charge = duplicate_extra_income = Decimal(0)
    over_refund_groups = 0
    over_refund_excess_charge = over_refund_excess_income = Decimal(0)
    for key, items in groups.items():
        if len(items) > 1:
            duplicate_groups += 1
            duplicate_extra += len(items) - 1
            for extra in items[1:]:
                duplicate_extra_charge += -extra["charge"]
                duplicate_extra_income += -extra["income"]
        if key and key[0] == "earn":
            original = earns_by_id.get(int(key[1]))
            if original is None:
                # keep grouping but no original lookup (should not happen)
                continue
            reversed_charge = sum((-item["charge"] for item in items), Decimal(0))
            reversed_income = sum((-item["income"] for item in items), Decimal(0))
            excess_charge = reversed_charge - original["charge"]
            excess_income = reversed_income - original["income"]
            if excess_charge > TOL or excess_income > TOL:
                over_refund_groups += 1
                over_refund_excess_charge += max(Decimal(0), excess_charge)
                over_refund_excess_income += max(Decimal(0), excess_income)

    total_charge = sum((r["charge"] for r in records), Decimal(0))
    total_fee = sum((r["fee"] for r in records), Decimal(0))
    total_income = sum((r["income"] for r in records), Decimal(0))
    refund_metrics = {
        "refund_count": len(records),
        "refund_charge_od": _money(total_charge),
        "refund_fee_od": _money(total_fee),
        "refund_income_od": _money(total_income),
        "reversed_charge_od": _money(-total_charge),
        "reversed_fee_od": _money(-total_fee),
        "reversed_income_od": _money(-total_income),
        "orphan_refund_rows": orphan_count,
        "orphan_refund_charge_od": _money(orphan_charge),
        "orphan_refund_income_od": _money(orphan_income),
        "missing_refund_of_rows": missing_refund_of,
        "usage_link_mismatch_rows": usage_link_mismatch,
        "detail_usage_mismatch_rows": detail_usage_mismatch,
        "duplicate_refund_groups": duplicate_groups,
        "duplicate_refund_extra_rows": duplicate_extra,
        "duplicate_refund_extra_charge_od": _money(duplicate_extra_charge),
        "duplicate_refund_extra_income_od": _money(duplicate_extra_income),
        "over_refund_groups": over_refund_groups,
        "over_refund_excess_charge_od": _money(over_refund_excess_charge),
        "over_refund_excess_income_od": _money(over_refund_excess_income),
        "state_mismatch_rows": state_mismatch,
        "sign_mismatch_rows": sign_mismatch,
    }
    linkage_ok = (
        orphan_count == 0
        and missing_refund_of == 0
        and usage_link_mismatch == 0
        and detail_usage_mismatch == 0
    )
    subchecks = [
        _sub(
            "refund_correspondence",
            "ok" if linkage_ok else "fail",
            "ok: every refund links to an existing earn with matching usage_log_id; fail: any orphan/missing/mismatched link",
            {
                "orphan_refund_rows": orphan_count,
                "missing_refund_of_rows": missing_refund_of,
                "usage_link_mismatch_rows": usage_link_mismatch,
                "detail_usage_mismatch_rows": detail_usage_mismatch,
                "orphan_refund_charge_od": _money(orphan_charge),
                "orphan_refund_income_od": _money(orphan_income),
            },
        ),
        _sub(
            "refund_not_exceeding_original",
            "ok" if over_refund_groups == 0 else "fail",
            "ok: summed refund <= original earn charge/income (+0.000001); fail: any over-refund",
            {
                "over_refund_groups": over_refund_groups,
                "over_refund_excess_charge_od": _money(over_refund_excess_charge),
                "over_refund_excess_income_od": _money(over_refund_excess_income),
            },
        ),
        _sub(
            "duplicate_refunds",
            "ok" if duplicate_groups == 0 else "fail",
            "ok: at most one refund row per original earn; fail: any duplicate group",
            {
                "duplicate_refund_groups": duplicate_groups,
                "duplicate_refund_extra_rows": duplicate_extra,
                "duplicate_refund_extra_charge_od": _money(duplicate_extra_charge),
                "duplicate_refund_extra_income_od": _money(duplicate_extra_income),
            },
        ),
        _sub(
            "refund_state_and_sign",
            "ok" if state_mismatch == 0 and sign_mismatch == 0 else "fail",
            "ok: pending->voided pair and available->available pair, refund amounts <= 0; fail: any mismatch",
            {
                "state_mismatch_rows": state_mismatch,
                "sign_mismatch_rows": sign_mismatch,
            },
        ),
    ]
    return refund_metrics, {"available": True, "subchecks": subchecks}


def _audit_refund_section(conn: sqlite3.Connection) -> dict[str, Any]:
    metrics, info = _audit_refunds(conn)
    subchecks = info["subchecks"]
    return _section(
        "refunds",
        "Refund / reversal consistency",
        subchecks,
        metrics=metrics,
        notes=["Refunds are append-only hosting_ledger rows with kind='refund'."],
    )


# ---------------------------------------------------------------------------
# Hosting ledger
# ---------------------------------------------------------------------------


def _audit_hosting_ledger(conn: sqlite3.Connection, now_dt: datetime) -> dict[str, Any]:
    if not _table_exists(conn, "hosting_ledger"):
        return _section(
            "hosting_ledger",
            "Hosting ledger consistency",
            [_sub("hosting_ledger_table", "ok", "ok: table missing / not applicable", {"available": False})],
            metrics={"available": False},
        )
    subchecks: list[dict[str, Any]] = []
    by_state = {
        state: {
            "count": 0,
            "charge_od": Decimal(0),
            "fee_od": Decimal(0),
            "income_od": Decimal(0),
        }
        for state in ("pending", "available", "voided")
    }
    by_kind = {
        kind: {
            "count": 0,
            "charge_od": Decimal(0),
            "fee_od": Decimal(0),
            "income_od": Decimal(0),
        }
        for kind in ("earn", "fee", "refund", "adjust")
    }
    unknown_state_count = unknown_kind_count = 0
    for row in conn.execute(
        """SELECT state, kind, COUNT(*),
                  COALESCE(SUM(charge_od),0), COALESCE(SUM(fee_od),0),
                  COALESCE(SUM(income_od),0)
             FROM hosting_ledger
            GROUP BY state, kind"""
    ).fetchall():
        state, kind = row[0], row[1]
        count = int(row[2] or 0)
        values = {
            "count": count,
            "charge_od": _d(row[3]),
            "fee_od": _d(row[4]),
            "income_od": _d(row[5]),
        }
        if state in by_state:
            target = by_state[state]
            for field in ("count", "charge_od", "fee_od", "income_od"):
                target[field] += values[field]
        else:
            unknown_state_count += count
        if kind in by_kind:
            target = by_kind[kind]
            for field in ("count", "charge_od", "fee_od", "income_od"):
                target[field] += values[field]
        else:
            unknown_kind_count += count
    by_state_out = {
        state: {
            "count": int(values["count"]),
            "charge_od": _money(values["charge_od"]),
            "fee_od": _money(values["fee_od"]),
            "income_od": _money(values["income_od"]),
        }
        for state, values in by_state.items()
    }
    by_kind_out = {
        kind: {
            "count": int(values["count"]),
            "charge_od": _money(values["charge_od"]),
            "fee_od": _money(values["fee_od"]),
            "income_od": _money(values["income_od"]),
        }
        for kind, values in by_kind.items()
    }
    metrics: dict[str, Any] = {
        "by_state": by_state_out,
        "by_kind": by_kind_out,
        "unknown_state_rows": unknown_state_count,
        "unknown_kind_rows": unknown_kind_count,
    }
    subchecks.append(
        _sub(
            "ledger_state_structure",
            "ok" if unknown_state_count == 0 and unknown_kind_count == 0 else "fail",
            "ok: only pending/available/voided and earn/fee/refund/adjust; fail: any unknown value",
            {
                "unknown_state_rows": unknown_state_count,
                "unknown_kind_rows": unknown_kind_count,
            },
        )
    )

    now_wall = now_dt.replace(tzinfo=None)
    grace_seconds = 300
    grace_cutoff = now_wall - timedelta(seconds=grace_seconds)
    future_count = future_income = Decimal(0)
    within_count = within_income = Decimal(0)
    overdue_count = overdue_income = Decimal(0)
    beyond_count = beyond_income = Decimal(0)
    invalid_count = invalid_income = Decimal(0)
    for row in conn.execute(
        "SELECT available_at, income_od FROM hosting_ledger WHERE state='pending'"
    ).fetchall():
        raw = row[0]
        income = _d(row[1])
        parsed = None
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = datetime.strptime(raw.strip(), TIME_FORMAT)
            except ValueError:
                parsed = None
        if parsed is None:
            invalid_count += 1
            invalid_income += income
        elif parsed > now_wall:
            future_count += 1
            future_income += income
        elif parsed <= grace_cutoff:
            overdue_count += 1
            overdue_income += income
            beyond_count += 1
            beyond_income += income
        else:
            overdue_count += 1
            overdue_income += income
            within_count += 1
            within_income += income
    overdue_metrics = {
        "pending_count": int(future_count + overdue_count + invalid_count),
        "future_count": int(future_count),
        "future_income_od": _money(future_income),
        "overdue_within_grace_count": int(within_count),
        "overdue_within_grace_income_od": _money(within_income),
        "overdue_beyond_grace_count": int(beyond_count),
        "overdue_beyond_grace_income_od": _money(beyond_income),
        "overdue_total_count": int(overdue_count),
        "overdue_total_income_od": _money(overdue_income),
        "invalid_available_at_count": int(invalid_count),
        "invalid_available_at_income_od": _money(invalid_income),
        "grace_seconds": grace_seconds,
    }
    metrics["pending_overdue"] = overdue_metrics
    if beyond_count > 0:
        overdue_status = "fail"
    elif overdue_count > 0:
        overdue_status = "warn"
    else:
        overdue_status = "ok"
    subchecks.append(
        _sub(
            "pending_due_not_matured",
            overdue_status,
            "ok: overdue=0; warn: due within 300s grace; fail: any pending available_at older than 300s",
            {
                "overdue_total_count": int(overdue_count),
                "overdue_total_income_od": _money(overdue_income),
                "overdue_within_grace_count": int(within_count),
                "overdue_beyond_grace_count": int(beyond_count),
                "overdue_beyond_grace_income_od": _money(beyond_income),
                "grace_seconds": grace_seconds,
            },
        )
    )
    subchecks.append(
        _sub(
            "pending_invalid_available_at",
            "ok" if invalid_count == 0 else "fail",
            "ok: count=0; fail: any pending row with missing/unparseable available_at",
            {
                "count": int(invalid_count),
                "income_od": _money(invalid_income),
            },
        )
    )

    row = conn.execute(
        """SELECT COUNT(*),
                  COALESCE(SUM(charge_od),0), COALESCE(SUM(fee_od),0),
                  COALESCE(SUM(income_od),0),
                  COALESCE(SUM(charge_od * fee_rate / 100.0),0),
                  COALESCE(SUM(CASE WHEN ABS(fee_od - charge_od * fee_rate / 100.0) > ? THEN 1 ELSE 0 END),0),
                  COALESCE(SUM(CASE WHEN ABS((charge_od - fee_od) - income_od) > ? THEN 1 ELSE 0 END),0)
             FROM hosting_ledger
            WHERE kind IN ('earn','refund') AND state <> 'voided'""",
        (float(TOL), float(TOL)),
    ).fetchone()
    count = int(row[0] or 0)
    total_charge, total_fee, total_income = _d(row[1]), _d(row[2]), _d(row[3])
    expected_fee = _d(row[4])
    fee_diff = total_fee - expected_fee
    fee_mismatch_rows = int(row[5] or 0)
    identity_mismatch_rows = int(row[6] or 0)
    fee_metrics = {
        "non_voided_earn_refund_rows": count,
        "charge_od": _money(total_charge),
        "fee_od": _money(total_fee),
        "income_od": _money(total_income),
        "expected_fee_od_from_fee_rate": _money(expected_fee),
        "fee_diff_od": _money(fee_diff),
        "fee_mismatch_rows": fee_mismatch_rows,
        "income_identity_mismatch_rows": identity_mismatch_rows,
        "effective_fee_rate_pct": _rate(total_fee, total_charge),
        "weighted_fee_rate_pct": _rate(expected_fee, total_charge),
    }
    metrics["fee_and_amount_identity"] = fee_metrics
    if fee_mismatch_rows > 0 or abs(fee_diff) > Decimal("0.001"):
        fee_status = "fail"
    elif abs(fee_diff) > TOL:
        fee_status = "warn"
    else:
        fee_status = "ok"
    subchecks.append(
        _sub(
            "fee_rate_consistency",
            fee_status,
            "ok: every row fee_od == charge_od*fee_rate/100 within 0.000001 and aggregate diff <= 0.000001; warn: aggregate drift <= 0.001; fail: any row mismatch or aggregate diff > 0.001",
            fee_metrics,
        )
    )
    subchecks.append(
        _sub(
            "income_equals_charge_minus_fee",
            "ok" if identity_mismatch_rows == 0 else "fail",
            "ok: rows=0; fail: any non-voided earn/refund where |charge-fee-income| > 0.000001",
            {
                "mismatch_rows": identity_mismatch_rows,
                "charge_od": _money(total_charge),
                "fee_od": _money(total_fee),
                "income_od": _money(total_income),
            },
        )
    )

    if _table_exists(conn, "gateway_usage_logs"):
        row = conn.execute(
            """SELECT COUNT(*), COALESCE(SUM(h.charge_od),0),
                      COALESCE(SUM(l.cost_od),0),
                      COALESCE(SUM(CASE WHEN ABS(h.charge_od - l.cost_od) > ? THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(ABS(h.charge_od - l.cost_od)),0)
                 FROM hosting_ledger h
                 JOIN gateway_usage_logs l ON l.id = h.usage_log_id
                WHERE h.kind='earn'""",
            (float(TOL),),
        ).fetchone()
        linked_count = int(row[0] or 0)
        ledger_charge, usage_cost = _d(row[1]), _d(row[2])
        charge_diff = ledger_charge - usage_cost
        mismatch_rows = int(row[3] or 0)
        unlinked = int(
            conn.execute(
                """SELECT COUNT(*)
                     FROM hosting_ledger h
                    WHERE h.kind='earn'
                      AND (h.usage_log_id IS NULL OR NOT EXISTS (
                           SELECT 1 FROM gateway_usage_logs l WHERE l.id=h.usage_log_id))"""
            ).fetchone()[0]
            or 0
        )
        charge_metrics = {
            "linked_earn_rows": linked_count,
            "unlinked_earn_rows": unlinked,
            "ledger_charge_od": _money(ledger_charge),
            "usage_log_cost_od": _money(usage_cost),
            "charge_diff_od": _money(charge_diff),
            "mismatch_rows": mismatch_rows,
            "total_abs_diff_od": _money(row[4]),
        }
        metrics["charge_vs_usage"] = charge_metrics
        if mismatch_rows > 0 or abs(charge_diff) > Decimal("0.001"):
            charge_status = "fail"
        elif abs(charge_diff) > TOL:
            charge_status = "warn"
        else:
            charge_status = "ok"
        subchecks.append(
            _sub(
                "charge_vs_usage_cost",
                charge_status,
                "ok: linked earn charges equal usage cost within 0.000001 per row and 0.001 aggregate; warn: aggregate drift <= 0.001; fail: row mismatch or aggregate diff > 0.001",
                charge_metrics,
            )
        )
        subchecks.append(
            _sub(
                "unlinked_earn_rows",
                "ok" if unlinked == 0 else "warn",
                "ok: 0; warn: any earn row whose usage log is absent (e.g. historical retention)",
                {"unlinked_earn_rows": unlinked},
            )
        )
    else:
        metrics["charge_vs_usage"] = {"available": False}

    refund_metrics, refund_info = _audit_refunds(conn)
    reversal_status = _worst(item["status"] for item in refund_info["subchecks"])
    metrics["reversals"] = refund_metrics
    subchecks.append(
        _sub(
            "reversal_original_linkage",
            reversal_status,
            "same thresholds as refunds check: linkage, no over-refund, no duplicates, consistent state/sign",
            {
                key: refund_metrics.get(key)
                for key in (
                    "refund_count",
                    "orphan_refund_rows",
                    "missing_refund_of_rows",
                    "duplicate_refund_groups",
                    "over_refund_groups",
                    "state_mismatch_rows",
                    "sign_mismatch_rows",
                )
            },
        )
    )

    return _section(
        "hosting_ledger",
        "Hosting ledger consistency",
        subchecks,
        metrics=metrics,
        notes=[
            "State sums include all rows; fee-rate checks exclude voided rows.",
            "Pending overdue grace is 300 seconds before it becomes a failure.",
        ],
    )


# ---------------------------------------------------------------------------
# Wallet balance conservation
# ---------------------------------------------------------------------------


def _audit_wallet(conn: sqlite3.Connection) -> dict[str, Any]:
    subchecks: list[dict[str, Any]] = []
    notes = [
        "There is no unified opening-balance ledger; this reconciles currently observable flows.",
        "Historical direct balance writes, missing audit logs and MAX(0, ...) charge clamping can leave an irreconcilable difference.",
    ]
    caveats: list[str] = []

    if not _table_exists(conn, "users"):
        return _section(
            "wallet_conservation",
            "Wallet balance conservation",
            [_sub("users_table", "warn", "warn: users table missing; cannot reconcile", {"available": False}, reason="missing_users_table")],
            metrics={"available": False},
            notes=notes,
        )
    user_cols = _columns(conn, "users")
    balance_col = "balance_od" if "balance_od" in user_cols else None
    if balance_col is None:
        caveats.append("users_balance_column_missing")
    users: dict[int, Decimal] = {}
    if "id" in user_cols:
        expr = balance_col or "0"
        for row in conn.execute(f"SELECT id, {expr} FROM users").fetchall():
            if row[0] is None:
                continue
            users[int(row[0])] = _d(row[1])
    actual_total = sum(users.values(), Decimal(0))

    redeem_by_user: dict[int, Decimal] = {}
    redeem_rows_total = 0
    redeem_orphan_rows = 0
    redeem_orphan_total = Decimal(0)
    if _table_exists(conn, "redeem_logs"):
        rcols = _columns(conn, "redeem_logs")
        if {"user_id", "amount_od"} <= rcols:
            for row in conn.execute(
                "SELECT user_id, COUNT(*), COALESCE(SUM(amount_od),0) FROM redeem_logs GROUP BY user_id"
            ).fetchall():
                uid, count, amount = row[0], int(row[1] or 0), _d(row[2])
                redeem_rows_total += count
                if uid is not None and int(uid) in users:
                    redeem_by_user[int(uid)] = redeem_by_user.get(int(uid), Decimal(0)) + amount
                else:
                    redeem_orphan_rows += count
                    redeem_orphan_total += amount
        else:
            caveats.append("redeem_logs_schema_incomplete")
    else:
        caveats.append("missing_table:redeem_logs")

    usage_by_user: dict[int, Decimal] = {}
    usage_rows_total = 0
    usage_orphan_rows = 0
    usage_orphan_total = Decimal(0)
    if _table_exists(conn, "gateway_usage_logs"):
        ucols = _columns(conn, "gateway_usage_logs")
        if {"user_id", "cost_od"} <= ucols:
            for row in conn.execute(
                "SELECT user_id, COUNT(*), COALESCE(SUM(cost_od),0) FROM gateway_usage_logs GROUP BY user_id"
            ).fetchall():
                uid, count, amount = row[0], int(row[1] or 0), _d(row[2])
                usage_rows_total += count
                if uid is not None and int(uid) in users:
                    usage_by_user[int(uid)] = usage_by_user.get(int(uid), Decimal(0)) + amount
                else:
                    usage_orphan_rows += count
                    usage_orphan_total += amount
        else:
            caveats.append("gateway_usage_logs_schema_incomplete")
    else:
        caveats.append("missing_table:gateway_usage_logs")

    hosting_by_user: dict[int, Decimal] = {}
    hosting_rows_total = 0
    hosting_orphan_rows = 0
    hosting_orphan_total = Decimal(0)
    if _table_exists(conn, "hosting_ledger"):
        hcols = _columns(conn, "hosting_ledger")
        if {"owner", "income_od", "state", "kind"} <= hcols:
            for row in conn.execute(
                """SELECT owner, COUNT(*), COALESCE(SUM(income_od),0)
                     FROM hosting_ledger
                    WHERE state='available' AND kind IN ('earn','refund')
                    GROUP BY owner"""
            ).fetchall():
                uid, count, amount = row[0], int(row[1] or 0), _d(row[2])
                hosting_rows_total += count
                if uid is not None and int(uid) in users:
                    hosting_by_user[int(uid)] = hosting_by_user.get(int(uid), Decimal(0)) + amount
                else:
                    hosting_orphan_rows += count
                    hosting_orphan_total += amount
        else:
            caveats.append("hosting_ledger_schema_incomplete")
    else:
        caveats.append("missing_table:hosting_ledger")

    adjust_by_user: dict[int, Decimal] = {}
    adjustment_events = 0
    adjustment_total = Decimal(0)
    adjustment_invalid = 0
    adjustment_orphan_rows = 0
    adjustment_orphan_total = Decimal(0)
    if _table_exists(conn, "audit_logs"):
        acols = _columns(conn, "audit_logs")
        if {"action", "target_type", "target_id", "details_json"} <= acols:
            rows = conn.execute(
                """SELECT target_id, details_json
                     FROM audit_logs
                    WHERE action='balance_adjust'"""
            ).fetchall()
            for row in rows:
                target = _int_value(row[0])
                details = _json_object(row[1])
                if target is None:
                    adjustment_invalid += 1
                    continue
                before = details.get("before_od")
                after = details.get("after_od")
                if before is not None and after is not None:
                    delta = _d(after) - _d(before)
                elif details.get("delta_od") is not None:
                    delta = _d(details.get("delta_od"))
                else:
                    adjustment_invalid += 1
                    continue
                adjustment_events += 1
                adjustment_total += delta
                if target in users:
                    adjust_by_user[target] = adjust_by_user.get(target, Decimal(0)) + delta
                else:
                    adjustment_orphan_rows += 1
                    adjustment_orphan_total += delta
        else:
            caveats.append("audit_logs_schema_incomplete")
    else:
        caveats.append("missing_table:audit_logs")

    if redeem_orphan_rows or usage_orphan_rows or hosting_orphan_rows or adjustment_orphan_rows:
        caveats.append("flows_reference_missing_users_excluded_from_expected")
    if adjustment_invalid:
        caveats.append("invalid_balance_adjust_audit_rows_skipped")

    mismatched_users = 0
    matched_users = 0
    max_abs_user_diff = Decimal(0)
    sum_abs_user_diff = Decimal(0)
    expected_total = Decimal(0)
    for uid, actual in users.items():
        expected = (
            redeem_by_user.get(uid, Decimal(0))
            + adjust_by_user.get(uid, Decimal(0))
            + hosting_by_user.get(uid, Decimal(0))
            - usage_by_user.get(uid, Decimal(0))
        )
        expected_total += expected
        diff = actual - expected
        if abs(diff) <= TOL:
            matched_users += 1
        else:
            mismatched_users += 1
            sum_abs_user_diff += abs(diff)
            if abs(diff) > max_abs_user_diff:
                max_abs_user_diff = abs(diff)
    difference = actual_total - expected_total
    redeem_total = sum(redeem_by_user.values(), Decimal(0)) + redeem_orphan_total
    usage_total = sum(usage_by_user.values(), Decimal(0)) + usage_orphan_total
    hosting_total = sum(hosting_by_user.values(), Decimal(0)) + hosting_orphan_total
    observable_flow_rows = redeem_rows_total + usage_rows_total + hosting_rows_total + adjustment_events
    insufficient_history = observable_flow_rows == 0 and (abs(actual_total) > TOL or bool(users))

    metrics = {
        "users_checked": len(users),
        "users_matched": matched_users,
        "users_mismatched": mismatched_users,
        "matched_ratio": round(matched_users / len(users), 6) if users else 1.0,
        "actual_balance_total_od": _money(actual_total),
        "expected_balance_total_od": _money(expected_total),
        "difference_od": _money(difference),
        "sum_abs_user_difference_od": _money(sum_abs_user_diff),
        "max_abs_user_difference_od": _money(max_abs_user_diff),
        "flows": {
            "redeem_rows": redeem_rows_total,
            "redeem_total_od": _money(redeem_total),
            "usage_rows": usage_rows_total,
            "usage_charge_total_od": _money(usage_total),
            "hosting_credit_rows": hosting_rows_total,
            "hosting_credit_net_od": _money(hosting_total),
            "balance_adjust_events": adjustment_events,
            "balance_adjust_total_od": _money(adjustment_total),
            "invalid_adjustment_audit_rows": adjustment_invalid,
        },
        "orphan_flows": {
            "redeem_rows": redeem_orphan_rows,
            "redeem_total_od": _money(redeem_orphan_total),
            "usage_rows": usage_orphan_rows,
            "usage_charge_total_od": _money(usage_orphan_total),
            "hosting_credit_rows": hosting_orphan_rows,
            "hosting_credit_net_od": _money(hosting_orphan_total),
            "adjustment_events": adjustment_orphan_rows,
            "adjustment_total_od": _money(adjustment_orphan_total),
        },
        "caveats": caveats,
    }

    balanced = abs(difference) <= TOL and mismatched_users == 0
    if balanced:
        status, reason = "ok", None
    elif insufficient_history:
        status, reason = "warn", "insufficient_flow_history"
        notes.append("All observable flow counts are zero while balances are non-zero; cannot attribute historical opening balances.")
    else:
        status, reason = "fail", "observed_flow_mismatch"
        notes.append("Observable flows do not match user balances within 0.000001 OD tolerance; see caveats for historical/irreconcilable sources.")
    subchecks.append(
        _sub(
            "wallet_flows_vs_balances",
            status,
            "ok: |actual-expected| <= 0.000001 and no mismatched user; warn: non-zero balances with zero observable flow history; fail: observed flows do not match",
            metrics,
            reason=reason,
        )
    )
    if getattr(conn, "postgres", False) and conn.raw.execute(
            "SELECT to_regclass('wallet_journal')").fetchone()[0]:
        from . import wallet_journal
        journal = wallet_journal.check(conn)
        journal_status = ("fail" if journal["broken_links"] or journal["balance_mismatches"]
                          else "warn" if journal["unattributed"] else "ok")
        subchecks.append(_sub("wallet_journal", journal_status,
                              "All balances match changes since opening, with attributed sources", journal))
    return _section(
        "wallet_conservation",
        "Wallet balance conservation",
        subchecks,
        metrics={
            "actual_balance_total_od": _money(actual_total),
            "expected_balance_total_od": _money(expected_total),
            "difference_od": _money(difference),
            "users_checked": len(users),
            "users_mismatched": mismatched_users,
        },
        notes=notes,
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def collect_report(db_path: str | Path, *, now: Any = None) -> dict[str, Any]:
    """Audit the panel DB read-only and return an aggregate-only report."""
    from . import db
    path = Path(db_path)
    postgres = path.resolve() == db.DB_PATH.resolve() and db.pg.configured()
    if not postgres and not path.is_file():
        raise FileNotFoundError("database file not found")
    now_dt = _now_datetime(now)
    uri = "file:" + quote(str(path.resolve()), safe="/") + "?mode=ro"
    conn = db.read_only(15) if postgres else sqlite3.connect(uri, uri=True, timeout=15)
    try:
        conn.row_factory = sqlite3.Row
        if not postgres:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN")
        checks = [
            _audit_holds(conn, now_dt),
            _audit_usage_logs(conn),
            _audit_refund_section(conn),
            _audit_hosting_ledger(conn, now_dt),
            _audit_wallet(conn),
        ]
    finally:
        conn.close()

    overall = _worst(check["status"] for check in checks)
    counts = {status: 0 for status in ("ok", "warn", "fail")}
    for check in checks:
        counts[check["status"]] += 1
    return {
        "schema_version": 1,
        "mode": "read_only",
        "database": path.name,
        "generated_at": now_dt.strftime(TIME_FORMAT),
        "overall_status": overall,
        "exit_code": _exit_code(overall),
        "summary": {
            "ok": counts["ok"],
            "warn": counts["warn"],
            "fail": counts["fail"],
            "failed_checks": [check["id"] for check in checks if check["status"] == "fail"],
            "warn_checks": [check["id"] for check in checks if check["status"] == "warn"],
        },
        "checks": checks,
    }


def format_text(report: dict[str, Any]) -> str:
    """Render a human-readable aggregate summary (no per-row identifiers)."""
    summary = report.get("summary") or {}
    lines = [
        "Billing consistency audit (read-only)",
        f"database: {report.get('database', '-')}  generated_at: {report.get('generated_at', '-')}",
        f"overall: {str(report.get('overall_status', 'ok')).upper()} (exit {report.get('exit_code', 0)}) "
        f"ok={summary.get('ok', 0)} warn={summary.get('warn', 0)} fail={summary.get('fail', 0)}",
        "",
    ]
    for check in report.get("checks", []):
        lines.append(f"[{str(check['status']).upper()}] {check['id']}: {check.get('title', '')}")
        for note in check.get("notes") or []:
            lines.append(f"  note: {note}")
        for item in check.get("subchecks", []):
            lines.append(
                f"  - [{str(item['status']).upper()}] {item['id']} "
                f"(threshold: {item.get('threshold', '')})"
            )
            metrics = item.get("metrics") or {}
            if metrics:
                parts = []
                for key in sorted(metrics):
                    value = metrics[key]
                    if isinstance(value, dict):
                        nested = ", ".join(
                            f"{k}={v}" for k, v in sorted(value.items())
                            if not isinstance(v, (dict, list))
                        )
                        if nested:
                            parts.append(f"{key}{{{nested}}}")
                    elif isinstance(value, list):
                        if value:
                            parts.append(f"{key}={','.join(str(v) for v in value)}")
                    else:
                        parts.append(f"{key}={value}")
                if parts:
                    lines.append("      " + "; ".join(parts))
            if item.get("reason"):
                lines.append(f"      reason: {item['reason']}")
        lines.append("")
    if summary.get("failed_checks"):
        lines.append("failed checks: " + ", ".join(summary["failed_checks"]))
    if summary.get("warn_checks"):
        lines.append("warn checks: " + ", ".join(summary["warn_checks"]))
    return "\n".join(lines).rstrip() + "\n"
