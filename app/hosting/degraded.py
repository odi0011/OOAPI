"""Automatic degraded / recovery transitions and review flags (phase-three).

The evaluator only acts on accounts that have a redesigned ``hosting_accounts``
row in ``active`` or ``degraded`` state.  Platform/legacy accounts without a
row are never touched.  ``evaluate_account`` is pure (read-only); the caller
can use ``evaluate_all`` to apply transitions and notifications, leaving
transaction ownership to the caller (the scheduler wraps it in
``BEGIN IMMEDIATE``).

Conservative defaults intentionally require a meaningful sample size before
demoting an account, and recovery is stricter than demotion so an account
does not flap between ``active`` and ``degraded`` on every round.
"""

from __future__ import annotations

import logging
import math
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo

from . import quality as _quality
from . import state as _state

log = logging.getLogger("signin_panel.hosting.degraded")

_TZ: Final = ZoneInfo("Asia/Shanghai")
_TIME_FORMAT: Final = "%Y-%m-%d %H:%M:%S"
_REVIEW_WINDOW_SECONDS: Final = 24 * 3600

DEFAULT_THRESHOLDS: Final[dict[str, Any]] = {
    "min_samples": 20,
    "failure_rate": 0.5,
    "ttft_median_ms": 15000,
    "recover_success_rate": 0.8,
    "recover_min_samples": 10,
    "zero_balance_days": 3,
    "probe_success_streak": 3,
    "credential_failure_rate": 0.5,
    "credential_min_samples": 10,
}

_INT_THRESHOLDS: Final = {
    "min_samples": 100000,
    "recover_min_samples": 100000,
    "credential_min_samples": 100000,
    "probe_success_streak": 100000,
    "zero_balance_days": 3650,
}
_RATE_THRESHOLDS: Final = frozenset(
    {"failure_rate", "recover_success_rate", "credential_failure_rate"}
)


def _is_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def normalize_thresholds(thresholds: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Merge overrides onto conservative defaults, rejecting invalid values.

    Each key is validated independently; invalid values silently fall back to
    the default.  If the requested ``recover_success_rate`` is not strictly
    stricter than the demotion failure boundary (``1 - failure_rate``), both
    are reset to defaults to guarantee no same-round flapping.
    """
    result = dict(DEFAULT_THRESHOLDS)
    if isinstance(thresholds, Mapping):
        for key, default in DEFAULT_THRESHOLDS.items():
            if key not in thresholds:
                continue
            value = thresholds[key]
            if key in _INT_THRESHOLDS:
                if (
                    isinstance(value, int)
                    and not isinstance(value, bool)
                    and 1 <= value <= _INT_THRESHOLDS[key]
                ):
                    result[key] = value
            elif key in _RATE_THRESHOLDS:
                if _is_number(value) and 0.0 < float(value) <= 1.0:
                    result[key] = float(value)
            elif key == "ttft_median_ms":
                if _is_number(value) and 0.0 < float(value) <= 3_600_000.0:
                    result[key] = (
                        int(value) if float(value).is_integer() else float(value)
                    )
    if result["recover_success_rate"] <= 1.0 - result["failure_rate"]:
        result["failure_rate"] = DEFAULT_THRESHOLDS["failure_rate"]
        result["recover_success_rate"] = DEFAULT_THRESHOLDS["recover_success_rate"]
    return result


def _normalize_now(now: object) -> datetime:
    try:
        return _quality._normalize_now(now)
    except ValueError:
        return datetime.now(_TZ)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return _quality._table_exists(conn, table)


def _row_value(row: Any, index: int) -> Any:
    try:
        return row[index]
    except (IndexError, KeyError, TypeError):
        return None


def _empty_metrics(state: str | None = None) -> dict[str, Any]:
    return {
        "state": state,
        "samples": 0,
        "raw_samples": 0,
        "attributed_samples": 0.0,
        "successes": 0,
        "success_rate": None,
        "failure_rate": None,
        "owner_faults_24h": 0,
        "upstream_faults_24h": 0,
        "unknown_faults_24h": 0,
        "ttft_median_ms": None,
        "selected_24h": 0,
        "credential_samples": 0,
        "credential_errors": 0,
        "credential_error_rate": None,
        "probe_streak": 0,
        "latest_balance": None,
        "zero_balance_days": 0.0,
        "zero_balance_snapshots": 0,
        "zero_balance_triggered": False,
    }


def _credential_counts(
    conn: sqlite3.Connection, aid: int, start_text: str, end_text: str
) -> tuple[int, int]:
    if not _table_exists(conn, "gateway_usage_logs"):
        return 0, 0
    try:
        row = conn.execute(
            """SELECT COUNT(*),
                      COALESCE(SUM(CASE WHEN status_code IN (401, 403)
                                        THEN 1 ELSE 0 END), 0)
                 FROM gateway_usage_logs
                WHERE account_id = ?
                  AND created_at >= ? AND created_at <= ?""",
            (aid, start_text, end_text),
        ).fetchone()
    except sqlite3.Error:
        return 0, 0
    if row is None:
        return 0, 0
    try:
        return int(row[0] or 0), int(row[1] or 0)
    except (TypeError, ValueError):
        return 0, 0


def _probe_streak(conn: sqlite3.Connection, aid: int, limit: int) -> int:
    if not _table_exists(conn, "runs"):
        return 0
    try:
        rows = conn.execute(
            """SELECT status FROM runs
                WHERE account_id = ? AND kind = 'chat'
                  AND status IN ('success', 'already', 'failed')
                ORDER BY id DESC LIMIT ?""",
            (aid, max(1, int(limit))),
        ).fetchall()
    except sqlite3.Error:
        try:
            rows = conn.execute(
                """SELECT status FROM runs
                    WHERE account_id = ? AND kind = 'chat'
                      AND status IN ('success', 'already', 'failed')
                    ORDER BY rowid DESC LIMIT ?""",
                (aid, max(1, int(limit))),
            ).fetchall()
        except sqlite3.Error:
            return 0
    streak = 0
    for row in rows:
        status = row[0] if row else None
        if status in ("success", "already"):
            streak += 1
        else:
            break
    return streak


def _parse_time(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_TZ)
        return moment.astimezone(_TZ)
    if _is_number(value):
        try:
            return datetime.fromtimestamp(float(value), _TZ)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return _quality._normalize_now(text)
        except ValueError:
            try:
                return datetime.fromtimestamp(float(text), _TZ)
            except (OverflowError, OSError, ValueError):
                return None
    return None


def _amount_number(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _zero_balance_info(
    conn: sqlite3.Connection, aid: int, now_dt: datetime, days_threshold: int
) -> dict[str, Any]:
    info = {
        "latest_balance": None,
        "zero_balance_days": 0.0,
        "zero_balance_snapshots": 0,
        "is_zero": False,
    }
    if not _table_exists(conn, "hosting_quota_snapshots"):
        return info
    try:
        rows = conn.execute(
            """SELECT amount, captured_at
                 FROM hosting_quota_snapshots
                WHERE aid = ?
                ORDER BY captured_at DESC, rowid DESC
                LIMIT 500""",
            (aid,),
        ).fetchall()
    except sqlite3.Error:
        return info
    if not rows:
        return info
    latest_amount = _amount_number(rows[0][0])
    info["latest_balance"] = latest_amount
    if latest_amount is None or abs(latest_amount) > 1e-9:
        return info

    zero_times: list[datetime] = []
    zero_count = 0
    for row in rows:
        amount = _amount_number(row[0])
        if amount is None or abs(amount) > 1e-9:
            break
        zero_count += 1
        moment = _parse_time(row[1])
        if moment is not None:
            zero_times.append(moment)
    info["zero_balance_snapshots"] = zero_count
    if not zero_times:
        return info

    oldest = min(zero_times)
    newest = max(zero_times)
    span_now = max(0.0, (now_dt - oldest).total_seconds() / 86400.0)
    span_snapshots = (
        max(0.0, (newest - oldest).total_seconds() / 86400.0)
        if len(zero_times) >= 2
        else 0.0
    )
    span = max(span_now, span_snapshots)
    info["zero_balance_days"] = round(span, 4)
    info["is_zero"] = (
        span_now >= float(days_threshold)
        or (len(zero_times) >= 2 and span_snapshots >= float(days_threshold))
    )
    return info


def _batch_account_rows(conn: sqlite3.Connection, aids: list[int]) -> dict[int, Any]:
    if not aids or not _table_exists(conn, "hosting_accounts"):
        return {}
    result: dict[int, Any] = {}
    try:
        for start in range(0, len(aids), 400):
            chunk = aids[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT aid, owner, state FROM hosting_accounts WHERE aid IN ({placeholders})",
                chunk,
            ):
                try:
                    result[int(row[0])] = row
                except (TypeError, ValueError):
                    continue
    except sqlite3.Error:
        return {}
    return result


def _batch_credential_counts(
    conn: sqlite3.Connection, aids: list[int], start_text: str, end_text: str
) -> dict[int, tuple[int, int]] | None:
    result = {aid: (0, 0) for aid in aids}
    if not aids:
        return result
    if not _table_exists(conn, "gateway_usage_logs"):
        return result
    try:
        for start in range(0, len(aids), 400):
            chunk = aids[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"""SELECT account_id, COUNT(*),
                          COALESCE(SUM(CASE WHEN status_code IN (401, 403)
                                            THEN 1 ELSE 0 END), 0)
                     FROM gateway_usage_logs
                    WHERE account_id IN ({placeholders})
                      AND created_at >= ? AND created_at <= ?
                    GROUP BY account_id""",
                [*chunk, start_text, end_text],
            ):
                try:
                    result[int(row[0])] = (int(row[1] or 0), int(row[2] or 0))
                except (TypeError, ValueError):
                    continue
    except sqlite3.Error:
        return None
    return result


def _batch_probe_streaks(
    conn: sqlite3.Connection, aids: list[int], limit: int
) -> dict[int, int] | None:
    result = {aid: 0 for aid in aids}
    if not aids:
        return result
    if not _table_exists(conn, "runs"):
        return result
    broken: set[int] = set()
    try:
        for start in range(0, len(aids), 400):
            chunk = aids[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""SELECT account_id, status FROM (
                        SELECT account_id, status,
                               ROW_NUMBER() OVER (
                                   PARTITION BY account_id ORDER BY id DESC
                               ) AS rn
                          FROM runs
                         WHERE account_id IN ({placeholders})
                           AND kind = 'chat'
                           AND status IN ('success', 'already', 'failed')
                    )
                    WHERE rn <= ?
                    ORDER BY account_id, rn""",
                [*chunk, max(1, int(limit))],
            )
            for row in rows:
                try:
                    aid = int(row[0])
                except (TypeError, ValueError):
                    continue
                if aid not in result:
                    continue
                if aid in broken:
                    continue
                if row[1] in ("success", "already"):
                    result[aid] += 1
                else:
                    broken.add(aid)
    except sqlite3.Error:
        return None
    return result


def _batch_zero_balance_info(
    conn: sqlite3.Connection,
    aids: list[int],
    now_dt: datetime,
    days_threshold: int,
) -> dict[int, dict[str, Any]] | None:
    base = {
        "latest_balance": None,
        "zero_balance_days": 0.0,
        "zero_balance_snapshots": 0,
        "is_zero": False,
    }
    result = {aid: dict(base) for aid in aids}
    if not aids:
        return result
    if not _table_exists(conn, "hosting_quota_snapshots"):
        return result
    try:
        latest_rows: dict[int, tuple[object, object]] = {}
        for start in range(0, len(aids), 400):
            chunk = aids[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"""SELECT aid, amount, captured_at FROM (
                        SELECT aid, amount, captured_at,
                               ROW_NUMBER() OVER (
                                   PARTITION BY aid
                                   ORDER BY captured_at DESC, rowid DESC
                               ) AS rn
                          FROM hosting_quota_snapshots
                         WHERE aid IN ({placeholders})
                    ) WHERE rn = 1""",
                chunk,
            ):
                try:
                    latest_rows[int(row[0])] = (row[1], row[2])
                except (TypeError, ValueError):
                    continue
    except sqlite3.Error:
        return None
    for aid in aids:
        row = latest_rows.get(aid)
        if row is None:
            continue
        amount = _amount_number(row[0])
        info = dict(base)
        info["latest_balance"] = amount
        if amount is not None and abs(amount) <= 1e-9:
            # Only accounts whose latest balance is zero need the history scan.
            info = _zero_balance_info(conn, aid, now_dt, days_threshold)
        result[aid] = info
    return result


def _account_row(conn: sqlite3.Connection, aid: int) -> Any | None:
    if not _table_exists(conn, "hosting_accounts"):
        return None
    try:
        return conn.execute(
            "SELECT aid, owner, state FROM hosting_accounts WHERE aid = ?", (aid,)
        ).fetchone()
    except sqlite3.Error:
        return None


def _nonneg_int(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _build_metrics(
    conn: sqlite3.Connection,
    aid: int,
    *,
    thresholds: dict[str, Any],
    now_dt: datetime,
    quality_payload: Mapping[str, Any] | None,
    credential_counts: tuple[int, int] | None = None,
    probe_streak: int | None = None,
    zero_balance_info: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if quality_payload is None:
        try:
            quality_payload = _quality.quality_score(conn, aid, now=now_dt)
        except Exception:
            quality_payload = _quality.neutral_quality()

    raw_samples = _nonneg_int(quality_payload.get("samples", 0))
    success_rate_raw = quality_payload.get("success_rate")
    success_rate = (
        float(success_rate_raw) if _is_number(success_rate_raw) else None
    )
    attributed_raw = quality_payload.get("attributed_samples")
    if _is_number(attributed_raw):
        attributed_samples = round(max(0.0, float(attributed_raw)), 6)
        legacy_payload = False
    else:
        # Older/custom payload without attribution fields: fall back to the
        # original raw sample basis.
        attributed_samples = float(raw_samples)
        legacy_payload = True

    owner_faults = _nonneg_int(quality_payload.get("owner_faults_24h", 0))
    upstream_faults = _nonneg_int(
        quality_payload.get("upstream_faults_24h", 0)
    )
    unknown_faults = _nonneg_int(
        quality_payload.get("unknown_faults_24h", 0)
    )
    successes_raw = quality_payload.get("successes_24h")
    if _is_number(successes_raw):
        successes = _nonneg_int(successes_raw)
    elif success_rate is not None and attributed_samples > 0:
        successes = max(0, int(round(success_rate * attributed_samples)))
    else:
        successes = 0
    if legacy_payload:
        successes = min(raw_samples, successes)
        owner_faults = max(0, raw_samples - successes)
        upstream_faults = 0
        unknown_faults = 0
        attributed_samples = float(raw_samples)

    failure_rate = (
        round(max(0.0, min(1.0, 1.0 - success_rate)), 6)
        if success_rate is not None
        else None
    )
    ttft_raw = quality_payload.get("ttft_median_ms")
    ttft_median_ms = float(ttft_raw) if _is_number(ttft_raw) else None
    selected_raw = quality_payload.get("selected_24h", raw_samples)
    try:
        selected_24h = int(selected_raw or 0)
    except (TypeError, ValueError):
        selected_24h = raw_samples

    start_text = (now_dt - timedelta(hours=24)).strftime(_TIME_FORMAT)
    end_text = now_dt.strftime(_TIME_FORMAT)
    if credential_counts is None:
        cred_total, cred_errors = _credential_counts(conn, aid, start_text, end_text)
    else:
        cred_total, cred_errors = credential_counts
    # Credential review keeps its original raw 401/403 counting basis.
    cred_base = cred_total or raw_samples
    cred_rate = (
        round(cred_errors / cred_base, 6)
        if cred_base > 0 and cred_errors >= 0
        else None
    )

    if probe_streak is None:
        probe_limit = max(100, int(thresholds["probe_success_streak"]))
        probe_streak = _probe_streak(conn, aid, probe_limit)
    if zero_balance_info is None:
        zero_info = _zero_balance_info(
            conn, aid, now_dt, int(thresholds["zero_balance_days"])
        )
    else:
        zero_info = dict(zero_balance_info)

    return {
        "samples": attributed_samples,
        "raw_samples": raw_samples,
        "attributed_samples": attributed_samples,
        "successes": successes,
        "success_rate": success_rate,
        "failure_rate": failure_rate,
        "owner_faults_24h": owner_faults,
        "upstream_faults_24h": upstream_faults,
        "unknown_faults_24h": unknown_faults,
        "ttft_median_ms": ttft_median_ms,
        "selected_24h": selected_24h,
        "credential_samples": cred_total,
        "credential_errors": cred_errors,
        "credential_error_rate": cred_rate,
        "probe_streak": probe_streak,
        "latest_balance": zero_info["latest_balance"],
        "zero_balance_days": zero_info["zero_balance_days"],
        "zero_balance_snapshots": zero_info["zero_balance_snapshots"],
        "zero_balance_triggered": zero_info["is_zero"],
    }


def _evaluate_detail(
    conn: sqlite3.Connection,
    aid: int,
    row: Any,
    *,
    thresholds: dict[str, Any],
    now_dt: datetime,
    quality_payload: Mapping[str, Any] | None = None,
    precomputed: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    state = _row_value(row, 2)
    owner = _row_value(row, 1)
    metrics = _empty_metrics(state)
    empty = {
        "action": "none",
        "reasons": [],
        "metrics": metrics,
        "signals": [],
        "owner": owner,
        "state": state,
    }
    if state not in ("active", "degraded"):
        return empty

    pre = dict(precomputed or {})
    metrics = _build_metrics(
        conn,
        aid,
        thresholds=thresholds,
        now_dt=now_dt,
        quality_payload=quality_payload,
        credential_counts=pre.get("credential_counts"),
        probe_streak=pre.get("probe_streak"),
        zero_balance_info=pre.get("zero_balance_info"),
    )
    metrics["state"] = state
    empty["metrics"] = metrics

    signals: list[tuple[str, str, str]] = []
    cred_samples = metrics["credential_samples"]
    cred_errors = metrics["credential_errors"]
    cred_rate = metrics["credential_error_rate"]
    if (
        cred_samples >= int(thresholds["credential_min_samples"])
        and cred_rate is not None
        and cred_rate >= float(thresholds["credential_failure_rate"])
    ):
        text = (
            f"凭据失效：近24h 401/403 占比 {cred_rate:.4f}"
            f"（credential_failure_rate={cred_rate:.4f}，"
            f"{cred_errors}/{cred_samples}，阈值 {thresholds['credential_failure_rate']}）"
        )
        signals.append(("credential_invalid", "凭据失效", text))

    zero_days = float(metrics["zero_balance_days"])
    latest_balance = metrics["latest_balance"]
    if (
        latest_balance is not None
        and abs(float(latest_balance)) <= 1e-9
        and metrics.get("zero_balance_triggered")
    ):
        text = (
            f"余额长期为零：最近余额 {latest_balance:g}，零快照跨度 {zero_days:.2f} 天"
            f"（zero_balance_days={zero_days:.2f}，"
            f"阈值 {thresholds['zero_balance_days']} 天）"
        )
        signals.append(("zero_balance", "余额长期为零", text))

    if signals:
        empty.update(
            action="flag_review",
            reasons=[item[2] for item in signals],
            signals=signals,
        )
        return empty

    samples_value = metrics.get("samples", 0)
    samples = float(samples_value) if _is_number(samples_value) else 0.0
    samples_text = (
        str(int(samples)) if samples.is_integer() else f"{samples:g}"
    )
    if state == "active":
        reasons: list[str] = []
        if samples >= float(thresholds["min_samples"]):
            failure_rate = metrics["failure_rate"]
            if (
                failure_rate is not None
                and failure_rate >= float(thresholds["failure_rate"])
            ):
                reasons.append(
                    f"近24h失败率 {failure_rate:.4f}（failure_rate={failure_rate:.4f}，"
                    f"samples={samples_text}，阈值 {thresholds['failure_rate']}）"
                )
            ttft = metrics["ttft_median_ms"]
            if ttft is not None and ttft >= float(thresholds["ttft_median_ms"]):
                reasons.append(
                    f"近24h TTFT中位数 {ttft:.2f}ms（ttft_median_ms={ttft:.2f}，"
                    f"samples={samples_text}，阈值 {thresholds['ttft_median_ms']}ms）"
                )
        if reasons:
            empty.update(action="degrade", reasons=reasons)
        return empty

    # state == "degraded": recovery requires stricter success rate, or probes.
    reasons = []
    success_rate = metrics["success_rate"]
    ttft = metrics["ttft_median_ms"]
    success_ok = (
        samples >= float(thresholds["recover_min_samples"])
        and success_rate is not None
        and success_rate >= float(thresholds["recover_success_rate"])
    )
    if (
        success_ok
        and ttft is not None
        and ttft >= float(thresholds["ttft_median_ms"])
    ):
        # Do not recover on success rate alone while latency is still over the
        # demotion threshold, otherwise a TTFT-demoted account would flap.
        success_ok = False
    if success_ok:
        reasons.append(
            f"近24h成功率 {success_rate:.4f}（success_rate={success_rate:.4f}，"
            f"samples={samples_text}，阈值 {thresholds['recover_success_rate']}）"
        )
    probe_streak = int(metrics["probe_streak"])
    if probe_streak >= int(thresholds["probe_success_streak"]):
        reasons.append(
            f"最近连续探测成功 {probe_streak} 次"
            f"（probe_success_streak={probe_streak}，"
            f"阈值 {thresholds['probe_success_streak']}）"
        )
    if reasons:
        empty.update(action="recover", reasons=reasons)
    return empty


_CREDENTIAL_HINTS: Final = (
    "凭据",
    "凭证",
    "认证",
    "授权",
    "登录",
    "密钥",
    "令牌",
    "401",
    "403",
    "unauthorized",
    "invalid api key",
    "token expired",
    "credential",
    "账号被封",
    "账户被封",
    "account banned",
    "account suspended",
    "account disabled",
)

_BALANCE_HINTS: Final = (
    "余额",
    "零快照",
    "zero_balance",
    "zero balance",
    "balance",
)

_WAIT_HINTS: Final = (
    "失败率",
    "成功率",
    "failure_rate",
    "success_rate",
    "ttft",
    "延迟",
    "超时",
    "timeout",
    "探测",
    "自动降权",
    "probe",
)

_MANUAL_HINTS: Final = (
    "管理",
    "停用",
    "复审",
    "风控",
    "封禁",
    "人工",
    "suspend",
    "manual",
    "review",
)


def _latest_degraded_reason(conn: sqlite3.Connection, aid: int) -> str | None:
    if not _table_exists(conn, "hosting_transitions"):
        return None
    try:
        row = conn.execute(
            """SELECT reason FROM hosting_transitions
                WHERE aid = ? AND to_state = 'degraded'
                  AND reason IS NOT NULL AND reason <> ''
                ORDER BY id DESC LIMIT 1""",
            (aid,),
        ).fetchone()
    except sqlite3.Error:
        return None
    return str(row[0]) if row and row[0] is not None else None


def _guidance_reason_matches(text: str, hints: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(hint.lower() in lowered for hint in hints)


def recovery_guidance(
    conn: sqlite3.Connection,
    aid: int,
    *,
    reason: str | None = None,
    state: str | None = None,
    thresholds: Mapping[str, Any] | None = None,
    now: object = None,
) -> dict[str, Any]:
    """Return read-only next-step guidance for a degraded account.

    Guidance only points to safe existing flows (observe / re-authorize the
    stored credential / contact an administrator); it never performs a state
    change and never invents new dangerous operations.
    """
    try:
        aid_int = int(aid)
    except (TypeError, ValueError):
        aid_int = None
    if state is None and aid_int is not None:
        if _table_exists(conn, "hosting_accounts"):
            try:
                row = conn.execute(
                    "SELECT state FROM hosting_accounts WHERE aid = ?", (aid_int,)
                ).fetchone()
                state = str(row[0]) if row and row[0] is not None else None
            except sqlite3.Error:
                state = None
    reason_text = str(reason).strip() if reason is not None else ""
    if reason is None and aid_int is not None:
        reason_text = _latest_degraded_reason(conn, aid_int) or ""
    recovery = _quality._recovery_condition(thresholds)
    if state != "degraded":
        return {
            "needed": False,
            "applicable": False,
            "code": "none",
            "action_code": "none",
            "title": "无需恢复引导",
            "summary": "账户当前不在探测恢复中状态。",
            "steps": [],
            "reason": reason_text or None,
            "recovery_condition": recovery["text"],
            "recovery_thresholds": recovery,
            "wait_expected": False,
            "contact_admin": False,
            "state": state,
        }

    if reason_text and _guidance_reason_matches(reason_text, _CREDENTIAL_HINTS):
        code = "reauthorize"
        title = "重新授权"
        summary = "检测到凭据/授权相关异常，请检查并更新该账户的登录凭据或密钥。"
        steps = [
            "在账户编辑页重新登录或更新该账户的 API Key/登录凭据。",
            "保存后等待下一轮探测与调度器复核，系统会自动评估是否恢复。",
            "若更新凭据后仍无法恢复，请联系管理员复核。",
        ]
        wait_expected = False
    elif reason_text and _guidance_reason_matches(reason_text, _BALANCE_HINTS):
        code = "check_balance"
        title = "检查余额/额度"
        summary = "检测到余额或额度长期不足，请先核实并补充上游账户余额或额度。"
        steps = [
            "在对应上游服务检查账户余额、配额或订阅是否仍有效。",
            "补充余额或恢复有效订阅后，等待系统重新采集快照并复核。",
            "如余额已正常但状态未恢复，请联系管理员复核。",
        ]
        wait_expected = True
    elif reason_text and _guidance_reason_matches(reason_text, _WAIT_HINTS):
        code = "wait_observe"
        title = "等待观察"
        summary = "账户因近期失败率、延迟等指标自动降权，系统会持续探测并在达标后自动恢复。"
        steps = [
            "暂无需重复提交或修改配置，先观察近24h成功率与 TTFT 变化。",
            "保持账户正常可调用，等待探测成功计数或成功率满足恢复条件。",
            "若长时间未恢复，可联系管理员复核。",
        ]
        wait_expected = True
    elif reason_text and _guidance_reason_matches(reason_text, _MANUAL_HINTS):
        code = "contact_admin"
        title = "联系管理员"
        summary = "检测到管理或风控相关标记，请等待管理员复核处理。"
        steps = [
            "查看站内通知中的具体原因，确认是否存在需要补充的材料。",
            "联系管理员复核或按管理员指引处理，不要重复提交。",
            "处理完成后等待系统状态同步。",
        ]
        wait_expected = True
    else:
        code = "contact_admin"
        title = "联系管理员"
        summary = "当前降权原因需要人工确认，请联系管理员复核。"
        steps = [
            "查看站内通知与账户状态说明，确认降权发生时间。",
            "联系管理员提供账户编号以便复核。",
            "复核完成前无需重复操作，系统会保持只读诊断信息。",
        ]
        wait_expected = True

    steps_with_condition = list(steps)
    steps_with_condition.append(f"自动恢复条件：{recovery['text']}")
    return {
        "needed": True,
        "applicable": True,
        "code": code,
        "action_code": code,
        "title": title,
        "summary": summary,
        "steps": steps_with_condition,
        "reason": reason_text or None,
        "recovery_condition": recovery["text"],
        "recovery_thresholds": recovery,
        "wait_expected": wait_expected,
        "contact_admin": code == "contact_admin",
        "state": state,
    }


def degraded_guidance(*args, **kwargs) -> dict[str, Any]:
    """Alias for :func:`recovery_guidance` used by overview/API callers."""
    return recovery_guidance(*args, **kwargs)


def guidance_for_degraded(*args, **kwargs) -> dict[str, Any]:
    """Alias for :func:`recovery_guidance`."""
    return recovery_guidance(*args, **kwargs)


def evaluate_account(
    conn: sqlite3.Connection,
    aid: int,
    thresholds: Mapping[str, Any] | None = None,
    now: object = None,
) -> dict[str, Any]:
    """Return ``{action, reasons, metrics}`` for one hosted account."""
    normalized = normalize_thresholds(thresholds)
    now_dt = _normalize_now(now)
    try:
        aid_int = int(aid)
    except (TypeError, ValueError):
        return {"action": "none", "reasons": [], "metrics": _empty_metrics()}
    row = _account_row(conn, aid_int)
    if row is None:
        return {"action": "none", "reasons": [], "metrics": _empty_metrics()}
    detail = _evaluate_detail(
        conn, aid_int, row, thresholds=normalized, now_dt=now_dt
    )
    return {
        "action": detail["action"],
        "reasons": list(detail["reasons"]),
        "metrics": detail["metrics"],
    }


def review_flags(
    conn: sqlite3.Connection,
    aids,
    thresholds: Mapping[str, Any] | None = None,
    now: object = None,
    *,
    quality_map: Mapping[int, Any] | None = None,
) -> dict[int, dict[str, Any]]:
    """Best-effort read-only review flags for overview/admin display."""
    try:
        aid_list = list(dict.fromkeys(int(aid) for aid in (aids or [])))
    except (TypeError, ValueError):
        return {}
    if not aid_list or not _table_exists(conn, "hosting_accounts"):
        return {}
    normalized = normalize_thresholds(thresholds)
    now_dt = _normalize_now(now)
    if quality_map is None:
        try:
            quality_map = _quality.quality_scores(conn, aid_list, now=now_dt)
        except Exception:
            quality_map = {}
    elif not isinstance(quality_map, Mapping):
        quality_map = {}
    rows = _batch_account_rows(conn, aid_list)
    active_aids = [
        aid for aid in aid_list
        if (row := rows.get(aid)) is not None
        and _row_value(row, 2) in ("active", "degraded")
    ]
    start_text = (now_dt - timedelta(hours=24)).strftime(_TIME_FORMAT)
    end_text = now_dt.strftime(_TIME_FORMAT)
    cred_map = _batch_credential_counts(conn, active_aids, start_text, end_text)
    probe_limit = max(100, int(normalized["probe_success_streak"]))
    probe_map = _batch_probe_streaks(conn, active_aids, probe_limit)
    zero_map = _batch_zero_balance_info(
        conn, active_aids, now_dt, int(normalized["zero_balance_days"])
    )
    result: dict[int, dict[str, Any]] = {}
    for aid in aid_list:
        row = rows.get(aid)
        if row is None:
            continue
        try:
            precomputed: dict[str, Any] = {}
            if cred_map is not None:
                precomputed["credential_counts"] = cred_map.get(aid, (0, 0))
            if probe_map is not None:
                precomputed["probe_streak"] = probe_map.get(aid, 0)
            if zero_map is not None and aid in zero_map:
                precomputed["zero_balance_info"] = zero_map[aid]
            detail = _evaluate_detail(
                conn,
                aid,
                row,
                thresholds=normalized,
                now_dt=now_dt,
                quality_payload=quality_map.get(aid),
                precomputed=precomputed,
            )
        except Exception as exc:
            log.warning("托管复审标记评估跳过 aid=%s: %s", aid, type(exc).__name__)
            continue
        if detail["action"] == "flag_review":
            result[aid] = {
                "flagged": True,
                "codes": [item[0] for item in detail["signals"]],
                "reasons": list(detail["reasons"]),
                "metrics": detail["metrics"],
            }
    return result


def _admin_recipients(conn: sqlite3.Connection) -> list[int]:
    if not _table_exists(conn, "users"):
        return []
    try:
        rows = conn.execute(
            "SELECT id FROM users WHERE role = 'superadmin' AND enabled = 1 ORDER BY id"
        ).fetchall()
    except sqlite3.Error:
        try:
            rows = conn.execute(
                "SELECT id FROM users WHERE role = 'superadmin' ORDER BY id"
            ).fetchall()
        except sqlite3.Error:
            return []
    result = []
    for row in rows:
        if not row or row[0] is None:
            continue
        try:
            result.append(int(row[0]))
        except (TypeError, ValueError):
            continue
    return result


def _notify(
    conn: sqlite3.Connection,
    recipient: object,
    title: str,
    body: str,
    now_dt: datetime,
) -> bool:
    if recipient is None:
        return False
    if not _table_exists(conn, "notices"):
        return False
    try:
        recipient_id = int(recipient)
    except (TypeError, ValueError):
        return False
    created = int(now_dt.timestamp())
    try:
        conn.execute(
            "INSERT INTO notices(recipient, kind, title, body, created) "
            "VALUES (?, 'hosting', ?, ?, ?)",
            (recipient_id, title, body, created),
        )
        return True
    except sqlite3.Error:
        try:
            conn.execute(
                "INSERT INTO notices(recipient, kind, title, body) "
                "VALUES (?, 'hosting', ?, ?)",
                (recipient_id, title, body),
            )
            return True
        except sqlite3.Error:
            return False


def _notice_exists_recent(
    conn: sqlite3.Connection, recipient: int, title: str, cutoff_epoch: float
) -> bool:
    if not _table_exists(conn, "notices"):
        return False
    try:
        row = conn.execute(
            """SELECT 1 FROM notices
                WHERE recipient = ? AND kind = 'hosting' AND title = ?
                  AND created IS NOT NULL AND created > ?
                LIMIT 1""",
            (recipient, title, cutoff_epoch),
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def _notify_review(
    conn: sqlite3.Connection,
    aid: int,
    detail: dict[str, Any],
    now_dt: datetime,
) -> None:
    recipients = _admin_recipients(conn)
    if not recipients:
        return
    cutoff = now_dt.timestamp() - _REVIEW_WINDOW_SECONDS
    for _code, label, text in detail["signals"]:
        title = f"托管账号复审提醒：{label}（#{aid}）"
        body = (
            f"托管账号 #{aid} 触发复审标记（{label}）：{text}。"
            "请前往账户管理复核。"
        )
        for recipient in recipients:
            if _notice_exists_recent(conn, recipient, title, cutoff):
                continue
            _notify(conn, recipient, title, body, now_dt)


def _notify_owner(
    conn: sqlite3.Connection,
    aid: int,
    owner: object,
    action: str,
    reason_text: str,
    now_dt: datetime,
) -> None:
    if action == "degrade":
        title = f"托管账号 #{aid} 已自动降权（探测恢复中）"
        body = (
            f"您的托管账号 #{aid} 已自动降权，原因：{reason_text}。"
            "系统将持续探测，恢复后自动重新启用。"
        )
    else:
        title = f"托管账号 #{aid} 已恢复启用"
        body = f"您的托管账号 #{aid} 已自动恢复为启用状态，原因：{reason_text}。"
    _notify(conn, owner, title, body, now_dt)


def evaluate_all(
    conn: sqlite3.Connection,
    thresholds: Mapping[str, Any] | None = None,
    now: object = None,
) -> list[dict[str, Any]]:
    """Evaluate active/degraded accounts, applying transitions and notices.

    Returns a list of change entries for degrade/recover/flag_review actions.
    The caller owns the transaction.
    """
    normalized = normalize_thresholds(thresholds)
    now_dt = _normalize_now(now)
    if not _table_exists(conn, "hosting_accounts"):
        return []
    try:
        rows = conn.execute(
            """SELECT aid, owner, state FROM hosting_accounts
                WHERE state IN ('active', 'degraded')
                ORDER BY aid ASC"""
        ).fetchall()
    except sqlite3.Error:
        return []
    if not rows:
        return []

    aids: list[int] = []
    accounts: dict[int, Any] = {}
    for row in rows:
        try:
            aid = int(_row_value(row, 0))
        except (TypeError, ValueError):
            continue
        aids.append(aid)
        accounts[aid] = row
    try:
        quality_map = _quality.quality_scores(conn, aids, now=now_dt)
    except Exception:
        quality_map = {}

    can_transition = _table_exists(conn, "hosting_transitions")
    changes: list[dict[str, Any]] = []
    for aid in aids:
        row = accounts[aid]
        state = _row_value(row, 2)
        owner = _row_value(row, 1)
        try:
            detail = _evaluate_detail(
                conn,
                aid,
                row,
                thresholds=normalized,
                now_dt=now_dt,
                quality_payload=quality_map.get(aid),
            )
        except Exception as exc:
            log.warning("托管账号评估跳过 aid=%s: %s", aid, type(exc).__name__)
            continue
        action = detail["action"]
        if action == "none":
            continue

        if action == "flag_review":
            _notify_review(conn, aid, detail, now_dt)
            changes.append(
                {
                    "aid": aid,
                    "action": "flag_review",
                    "reasons": list(detail["reasons"]),
                    "metrics": detail["metrics"],
                    "from_state": state,
                    "to_state": state,
                }
            )
            continue

        if action not in ("degrade", "recover"):
            continue
        if not can_transition:
            log.warning("托管状态迁移表缺失，跳过自动迁移 aid=%s", aid)
            continue
        to_state = "degraded" if action == "degrade" else "active"
        reason_text = "；".join(detail["reasons"])
        full_reason = (
            ("自动降权（探测恢复中）：" if action == "degrade" else "自动恢复：")
            + reason_text
        )
        try:
            _state.transition(
                conn, aid, to_state, "system", "system", full_reason
            )
        except Exception as exc:
            log.warning(
                "托管账号自动迁移跳过 aid=%s -> %s: %s",
                aid,
                to_state,
                type(exc).__name__,
            )
            continue
        _notify_owner(conn, aid, owner, action, full_reason, now_dt)
        changes.append(
            {
                "aid": aid,
                "action": action,
                "reasons": list(detail["reasons"]),
                "metrics": detail["metrics"],
                "from_state": state,
                "to_state": to_state,
            }
        )
    return changes
