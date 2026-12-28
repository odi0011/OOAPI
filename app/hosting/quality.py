"""Quality scoring for hosted accounts (phase-three routing weight).

The score is a 0..100 weight hint for routing only; it is never used as a hard
filter.  Hard admission stays in ``sharing.candidates`` (state / budget /
concurrency).

Scoring formula (all component values normalized to 0..1, then weighted):

    score = 100 * (
        0.60 * success_component          # 近 24h 归因后有效成功率（主权重）
      + 0.20 * ttft_component             # 成功请求 TTFT 中位数（次权重）
      + 0.10 * budget_component           # 日预算剩余比例（小权重）
      + 0.10 * concurrency_component      # 1 - 在途占用比例（小权重）
    )

24h usage logs are attributed conservatively before computing the success
rate:

* 2xx responses are successes.
* Owner faults (full weight): HTTP 401/403, or error text with explicit
  credential/account keywords (unauthorized, invalid api key/token, token
  expired, authentication failed, 凭据, 登录失效, 账号被封/禁用, ...).
* Upstream faults (excluded from both numerator and denominator): HTTP
  500/502/503/504, or explicit upstream/timeout/service-unavailable keywords
  (timeout, timed out, 连接超时, upstream, 上游故障, 服务不可用, ...), unless
  the text is credential-related.  For 429, explicit upstream rate limits are
  upstream faults, while explicit account rate limits / quota exhaustion are
  owner faults.
* Other failures (400/404/429 without explicit attribution/unknown) count as
  half (0.5) failures.

The effective success rate is::

    successes / (successes + owner_faults + 0.5 * unknown_faults)

Upstream faults stay out of the denominator.  ``samples`` and ``selected_24h``
keep their original raw 24h log-count meaning for visibility/diagnostics;
``attributed_samples`` is the weighted denominator above.  When there are no
attributed samples (no logs, or only upstream faults), the score remains the
neutral 70.

Missing signals use a neutral component value of 0.70 instead of punishing
new/legacy accounts.  Accounts with no effective samples in the last 24h
always receive the neutral score 70 (components are still returned as
diagnostic detail).  The final score is clamped to 0..100.

Usage logs are read from ``gateway_usage_logs`` using Shanghai wall-clock text
``%Y-%m-%d %H:%M:%S``.  Missing legacy tables never raise; each unavailable
component falls back to its neutral value.  Legacy logs without an ``error``
column fall back to the original raw 2xx/all-logs behavior (non-2xx failures
count conservatively at owner weight) so old databases never raise.
"""

from __future__ import annotations

import math
import sqlite3
import statistics
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Final
from zoneinfo import ZoneInfo

_TZ: Final = ZoneInfo("Asia/Shanghai")
_TIME_FORMAT: Final = "%Y-%m-%d %H:%M:%S"
_STEP: Final = Decimal("0.00000001")

NEUTRAL_SCORE: Final = 70.0
NEUTRAL_COMPONENT: Final = 0.70
DEFAULT_CONCURRENCY_LIMIT: Final = 3

WEIGHT_SUCCESS: Final = 0.60
WEIGHT_TTFT: Final = 0.20
WEIGHT_BUDGET: Final = 0.10
WEIGHT_CONCURRENCY: Final = 0.10

TTFT_GOOD_MS: Final = 500.0
TTFT_BAD_MS: Final = 5000.0

# Attribution labels returned by ``classify_usage``.
ATTRIBUTION_SUCCESS: Final = "success"
ATTRIBUTION_OWNER: Final = "owner"
ATTRIBUTION_UPSTREAM: Final = "upstream"
ATTRIBUTION_UNKNOWN: Final = "unknown"

# Keyword lists are normalized (lowercase, separators collapsed to spaces) and
# only used for conservative attribution; matched error text is never exposed.
_CREDENTIAL_KEYWORDS: Final = (
    "unauthorized",
    "invalid api key",
    "invalid apikey",
    "invalid token",
    "token expired",
    "token invalid",
    "token 过期",
    "token 无效",
    "api key invalid",
    "api key expired",
    "api key 无效",
    "api key 过期",
    "authentication failed",
    "authentication failure",
    "auth failed",
    "invalid credential",
    "credential invalid",
    "credential expired",
    "credentials expired",
    "凭据",
    "凭证",
    "登录失效",
    "登录已失效",
    "登录过期",
    "认证失败",
    "鉴权失败",
    "密钥无效",
    "密钥失效",
    "密钥过期",
    "令牌过期",
    "令牌无效",
    "账号被封",
    "账号封禁",
    "账号被禁",
    "账号禁用",
    "账号被禁用",
    "账号已禁用",
    "账号冻结",
    "账号被冻结",
    "帐号被封",
    "帐号禁用",
    "帐号被禁用",
    "account banned",
    "account suspended",
    "account disabled",
    "account deactivated",
)

_UPSTREAM_KEYWORDS: Final = (
    "timeout",
    "timed out",
    "time out",
    "deadline exceeded",
    "超时",
    "upstream",
    "上游",
    "service unavailable",
    "temporarily unavailable",
    "服务不可用",
    "服务暂不可用",
    "服务暂时不可用",
    "暂时不可用",
    "bad gateway",
    "gateway timeout",
    "internal server error",
    "connection reset",
    "connection refused",
)

_OWNER_LIMIT_KEYWORDS: Final = (
    "账号限流",
    "账号被限流",
    "帐号限流",
    "账户限流",
    "账户被限流",
    "帐户限流",
    "用户限流",
    "账号限速",
    "帐号限速",
    "账户限速",
    "账号额度",
    "账户额度",
    "额度不足",
    "余额不足",
    "配额不足",
    "额度耗尽",
    "额度已用尽",
    "account rate limit",
    "account throttl",
    "user rate limit",
    "key rate limit",
    "insufficient quota",
    "quota exceeded",
    "quota exhausted",
    "quota insufficient",
    "exceeded your current quota",
    "out of quota",
)


def _normalize_error_text(error: object) -> str:
    if error is None:
        return ""
    if isinstance(error, bytes):
        text = error.decode("utf-8", errors="ignore")
    else:
        text = str(error)
    text = text.lower()
    for separator in ("_", "-", "/", ":", "\t", "\r", "\n"):
        text = text.replace(separator, " ")
    return " ".join(text.split())


def _coerce_status_code(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            return None


def _contains_keyword(text: str, keywords: tuple[str, ...]) -> bool:
    return bool(text) and any(keyword in text for keyword in keywords)


def classify_usage(status_code: object, error: object = None) -> str:
    """Classify one usage log for quality attribution.

    Returns ``success`` / ``owner`` / ``upstream`` / ``unknown``.  ``error`` is
    only matched against keyword lists; it is never returned or logged.
    """
    status = _coerce_status_code(status_code)
    if status is not None and 200 <= status <= 299:
        return ATTRIBUTION_SUCCESS
    text = _normalize_error_text(error)
    if status in (401, 403) or _contains_keyword(text, _CREDENTIAL_KEYWORDS):
        return ATTRIBUTION_OWNER
    if status == 429:
        if _contains_keyword(text, _UPSTREAM_KEYWORDS):
            return ATTRIBUTION_UPSTREAM
        if _contains_keyword(text, _OWNER_LIMIT_KEYWORDS):
            return ATTRIBUTION_OWNER
        return ATTRIBUTION_UNKNOWN
    if status in (500, 502, 503, 504) or _contains_keyword(
        text, _UPSTREAM_KEYWORDS
    ):
        return ATTRIBUTION_UPSTREAM
    return ATTRIBUTION_UNKNOWN


def _legacy_attribution(status_code: object) -> str:
    """Original 2xx/all-logs behavior for logs lacking an error column."""
    status = _coerce_status_code(status_code)
    if status is not None and 200 <= status <= 299:
        return ATTRIBUTION_SUCCESS
    return ATTRIBUTION_OWNER


def _stored_decimal(value: object) -> Decimal:
    if value is None:
        return Decimal(0)
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(0)
    return result if result.is_finite() else Decimal(0)


def _round_money(value: Decimal) -> Decimal:
    return value.quantize(_STEP, rounding=ROUND_HALF_UP)


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    if not math.isfinite(value):
        return NEUTRAL_COMPONENT
    return max(low, min(high, value))


def _concurrency_limit(value: object) -> int:
    if value is None or isinstance(value, bool):
        return DEFAULT_CONCURRENCY_LIMIT
    try:
        number = float(value)
    except (TypeError, ValueError):
        return DEFAULT_CONCURRENCY_LIMIT
    if not math.isfinite(number):
        return DEFAULT_CONCURRENCY_LIMIT
    return max(1, min(10, int(number)))


def _normalize_now(now: object) -> datetime:
    if now is None:
        return datetime.now(_TZ)
    if isinstance(now, datetime):
        moment = now
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_TZ)
        return moment.astimezone(_TZ)
    if isinstance(now, bool):
        raise ValueError("invalid now")
    if isinstance(now, (int, float, Decimal)):
        epoch = float(now)
        if not math.isfinite(epoch):
            raise ValueError("invalid now")
        return datetime.fromtimestamp(epoch, _TZ)
    if isinstance(now, str):
        text = now.strip()
        for fmt in (_TIME_FORMAT, "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(text, fmt).replace(tzinfo=_TZ)
            except ValueError:
                continue
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            raise ValueError(f"invalid now: {now!r}") from None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_TZ)
        return moment.astimezone(_TZ)
    raise ValueError(f"invalid now: {now!r}")


def _existing_tables(conn: sqlite3.Connection, names) -> set[str]:
    names = tuple(dict.fromkeys(names))
    if not names:
        return set()
    placeholders = ",".join("?" for _ in names)
    try:
        return {
            str(row[0])
            for row in conn.execute(
                f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({placeholders})",
                names,
            )
        }
    except sqlite3.OperationalError:
        return set()


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {
            str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")
        }
    except sqlite3.Error:
        return set()


def _neutral_components() -> dict:
    return {
        "success_rate": {
            "weight": WEIGHT_SUCCESS,
            "value": None,
            "component": NEUTRAL_COMPONENT,
            "neutral": True,
        },
        "ttft": {
            "weight": WEIGHT_TTFT,
            "value": None,
            "component": NEUTRAL_COMPONENT,
            "neutral": True,
        },
        "budget": {
            "weight": WEIGHT_BUDGET,
            "value": None,
            "component": NEUTRAL_COMPONENT,
            "neutral": True,
        },
        "concurrency": {
            "weight": WEIGHT_CONCURRENCY,
            "value": None,
            "component": NEUTRAL_COMPONENT,
            "neutral": True,
        },
    }


_COMPONENT_LABELS: Final = {
    "success_rate": "成功率",
    "ttft": "TTFT 延迟",
    "budget": "预算余量",
    "concurrency": "并发占用",
}
_COMPONENT_DEFAULTS: Final = {
    "success_rate": WEIGHT_SUCCESS,
    "ttft": WEIGHT_TTFT,
    "budget": WEIGHT_BUDGET,
    "concurrency": WEIGHT_CONCURRENCY,
}


def _recovery_condition(thresholds=None) -> dict:
    try:
        from .degraded import normalize_thresholds

        limits = normalize_thresholds(thresholds)
    except Exception:
        limits = {
            "recover_success_rate": 0.8,
            "recover_min_samples": 10,
            "ttft_median_ms": 15000,
            "probe_success_streak": 3,
        }
    success_pct = round(float(limits["recover_success_rate"]) * 100, 2)
    success_text = f"{success_pct:g}%"
    text = (
        f"近24h有效样本数达到 {limits['recover_min_samples']} 且成功率不低于 "
        f"{success_text}（同时 TTFT 中位数低于 {limits['ttft_median_ms']:g}ms），"
        f"或最近连续探测成功达到 {limits['probe_success_streak']} 次后自动恢复。"
    )
    return {
        "success_rate_min": float(limits["recover_success_rate"]),
        "success_rate_min_percent": success_pct,
        "min_samples": int(limits["recover_min_samples"]),
        "ttft_median_ms_max": float(limits["ttft_median_ms"]),
        "probe_success_streak": int(limits["probe_success_streak"]),
        "text": text,
    }


def _format_pct(value: object, digits: int = 1) -> str:
    try:
        number = float(value) * 100.0
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(number):
        return "—"
    return f"{number:.{digits}f}%"


def explain_quality_payload(
    payload: Mapping | None,
    *,
    degraded_reason: str | None = None,
    thresholds=None,
) -> dict:
    """Explain a quality payload using the existing attribution caliber.

    This is a read-only projection: it never re-computes or changes the score
    and never exposes raw upstream error text.  Every count/rate comes from
    the same attributed fields returned by ``quality_score`` / ``quality_scores``.
    """
    data = payload if isinstance(payload, Mapping) else {}
    try:
        score = float(data.get("score", NEUTRAL_SCORE))
    except (TypeError, ValueError):
        score = NEUTRAL_SCORE
    if not math.isfinite(score):
        score = NEUTRAL_SCORE

    def count(key: str) -> int:
        try:
            return max(0, int(data.get(key, 0) or 0))
        except (TypeError, ValueError):
            return 0

    samples = count("samples")
    selected = count("selected_24h")
    successes = min(samples, count("successes_24h"))
    owner_faults = count("owner_faults_24h")
    upstream_faults = count("upstream_faults_24h")
    unknown_faults = count("unknown_faults_24h")
    try:
        attributed = float(data.get("attributed_samples", 0) or 0)
    except (TypeError, ValueError):
        attributed = 0.0
    if not math.isfinite(attributed):
        attributed = 0.0
    attributed = max(0.0, attributed)
    success_rate = data.get("success_rate")
    if success_rate is not None:
        try:
            success_rate = float(success_rate)
        except (TypeError, ValueError):
            success_rate = None
        if success_rate is not None and not math.isfinite(success_rate):
            success_rate = None

    raw_components = data.get("components")
    if not isinstance(raw_components, Mapping):
        raw_components = {}
    component_details: dict[str, dict] = {}
    breakdown: list[dict] = []
    for key in ("success_rate", "ttft", "budget", "concurrency"):
        item = raw_components.get(key)
        source = item if isinstance(item, Mapping) else {}
        weight_raw = source.get("weight", _COMPONENT_DEFAULTS[key])
        try:
            weight = float(weight_raw)
        except (TypeError, ValueError):
            weight = float(_COMPONENT_DEFAULTS[key])
        if not math.isfinite(weight) or weight < 0:
            weight = float(_COMPONENT_DEFAULTS[key])
        component_raw = source.get("component", NEUTRAL_COMPONENT)
        try:
            component_value = float(component_raw)
        except (TypeError, ValueError):
            component_value = NEUTRAL_COMPONENT
        if not math.isfinite(component_value):
            component_value = NEUTRAL_COMPONENT
        component_value = max(0.0, min(1.0, component_value))
        value_raw = source.get("value")
        try:
            value = None if value_raw is None else float(value_raw)
        except (TypeError, ValueError):
            value = None
        if value is not None and not math.isfinite(value):
            value = None
        neutral = bool(source.get("neutral", value is None))

        if key == "success_rate":
            if success_rate is None:
                detail = (
                    f"近24h 暂无有效归因样本，按中性值 {NEUTRAL_COMPONENT:.2f} 计"
                    f"（权重 {weight:g}）"
                )
            else:
                detail = (
                    f"归因后有效成功率 {_format_pct(success_rate, 2)}，"
                    f"按权重 {weight:g} 计"
                )
        elif key == "ttft":
            if value is None:
                detail = (
                    f"近24h 暂无成功请求 TTFT 样本，按中性值 "
                    f"{NEUTRAL_COMPONENT:.2f} 计（权重 {weight:g}）"
                )
            else:
                detail = (
                    f"成功请求 TTFT 中位数 {value:.2f}ms"
                    f"（≤{TTFT_GOOD_MS:g}ms 满分，≥{TTFT_BAD_MS:g}ms 为 0），"
                    f"按权重 {weight:g} 计"
                )
        elif key == "budget":
            if value is None:
                detail = (
                    f"暂无可用 OD 日预算口径，按中性值 {NEUTRAL_COMPONENT:.2f} 计"
                    f"（权重 {weight:g}）"
                )
            else:
                detail = (
                    f"今日日预算剩余比例 {_format_pct(value, 2)}，"
                    f"按权重 {weight:g} 计"
                )
        else:
            if value is None:
                detail = (
                    f"暂无并发占用信息，按中性值 {NEUTRAL_COMPONENT:.2f} 计"
                    f"（权重 {weight:g}）"
                )
            else:
                detail = (
                    f"在途并发占用 {_format_pct(value, 2)}（越接近 0% 越好），"
                    f"按权重 {weight:g} 计"
                )

        contribution = round(component_value * weight * 100.0, 2)
        entry = {
            "key": key,
            "label": _COMPONENT_LABELS[key],
            "weight": weight,
            "value": value,
            "component": round(component_value, 6),
            "contribution": contribution,
            "neutral": neutral,
            "explanation": detail,
        }
        component_details[key] = entry
        breakdown.append(entry)

    has_effective_samples = attributed > 0
    recovery = _recovery_condition(thresholds)
    reason_text = str(degraded_reason).strip() if degraded_reason is not None else ""
    reason_value = reason_text or None
    state = data.get("state")
    degraded = state == "degraded" or bool(reason_value)

    if not has_effective_samples:
        if samples > 0 and upstream_faults > 0:
            summary = (
                f"近24h 仅检测到 {upstream_faults} 次上游异常（已排除出归因分母），"
                f"暂无有效样本，质量分按中性值 {NEUTRAL_SCORE:g} 计。"
            )
        else:
            summary = (
                f"近24h 暂无有效样本，质量分按中性值 {NEUTRAL_SCORE:g} 计。"
            )
    else:
        rate_text = (
            _format_pct(success_rate, 1)
            if success_rate is not None
            else _format_pct(
                successes / attributed if attributed else 0, 1
            )
        )
        summary = (
            f"质量分 {score:g}：近24h 有效样本 {attributed:g}（原始 {samples} 条），"
            f"成功 {successes}，号主侧异常 {owner_faults}，未知失败 {unknown_faults}（半权），"
            f"上游异常 {upstream_faults} 不计入分母，有效成功率 {rate_text}。"
        )

    attribution = {
        "owner_faults_24h": owner_faults,
        "upstream_faults_24h": upstream_faults,
        "unknown_faults_24h": unknown_faults,
        "successes_24h": successes,
        "attributed_samples": round(attributed, 6),
        "raw_samples": samples,
        "selected_24h": selected,
        "owner": owner_faults,
        "upstream": upstream_faults,
        "unknown": unknown_faults,
        "successes": successes,
        "attributed": round(attributed, 6),
        "raw": samples,
    }
    demotion = {
        "degraded": degraded,
        "state": state,
        "reason": reason_value,
        "recovery_condition": recovery["text"],
        "recovery_thresholds": recovery,
    }
    return {
        "score": score,
        "level": (
            "low" if score < 60 else "fair" if score < 80 else "good"
        ),
        "summary": summary,
        "has_samples": samples > 0,
        "has_effective_samples": has_effective_samples,
        "neutral": not has_effective_samples,
        "samples": samples,
        "selected_24h": selected,
        "sample_size": {
            "raw_24h": samples,
            "selected_24h": selected,
            "effective": round(attributed, 6),
            "successes": successes,
            "owner_faults": owner_faults,
            "upstream_faults_excluded": upstream_faults,
            "unknown_faults_half_weight": unknown_faults,
        },
        "success_rate": success_rate,
        "success_rate_formula": (
            "successes / (successes + owner_faults + 0.5 * unknown_faults)；"
            "upstream_faults 不计入分子与分母"
        ),
        "faults": attribution,
        "attribution": attribution,
        "components": component_details,
        "breakdown": breakdown,
        "demotion": demotion,
        "recovery_condition": recovery["text"],
        "recovery_thresholds": recovery,
    }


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


def quality_explanation(
    conn: sqlite3.Connection,
    aid,
    *,
    now=None,
    thresholds=None,
    payload: Mapping | None = None,
    degraded_reason: str | None = None,
) -> dict:
    """Return the explanation block for one account's quality score."""
    data = payload if isinstance(payload, Mapping) else None
    if data is None:
        data = quality_score(conn, aid, now=now)
    if degraded_reason is None:
        try:
            aid_int = int(aid)
        except (TypeError, ValueError):
            aid_int = None
        degraded_reason = (
            _latest_degraded_reason(conn, aid_int) if aid_int is not None else None
        )
    explanation = explain_quality_payload(
        data, degraded_reason=degraded_reason, thresholds=thresholds
    )
    record = dict(data)
    record["explanation"] = explanation
    return record


def explain_quality(
    conn_or_payload,
    aid=None,
    *,
    now=None,
    thresholds=None,
    payload: Mapping | None = None,
    degraded_reason: str | None = None,
) -> dict:
    """Flexible explanation helper.

    Pass a quality payload mapping to explain it directly, or pass a SQLite
    connection plus an account id to load fresh quality data/explanation.
    """
    if isinstance(conn_or_payload, Mapping):
        return explain_quality_payload(
            conn_or_payload,
            degraded_reason=degraded_reason,
            thresholds=thresholds,
        )
    if aid is None:
        raise TypeError("aid is required when explaining from a database connection")
    return quality_explanation(
        conn_or_payload,
        aid,
        now=now,
        thresholds=thresholds,
        payload=payload,
        degraded_reason=degraded_reason,
    )


def neutral_quality(*, state: str | None = None) -> dict:
    """Return the neutral quality payload for new/legacy/missing data."""
    payload = {
        "score": NEUTRAL_SCORE,
        "success_rate": None,
        "samples": 0,
        "successes_24h": 0,
        "owner_faults_24h": 0,
        "upstream_faults_24h": 0,
        "unknown_faults_24h": 0,
        "attributed_samples": 0.0,
        "ttft_median_ms": None,
        "budget_remaining_ratio": None,
        "in_flight": 0,
        "concurrency_limit": DEFAULT_CONCURRENCY_LIMIT,
        "selected_24h": 0,
        "state": state,
        "components": _neutral_components(),
    }
    payload["explanation"] = explain_quality_payload(payload)
    return payload


def _ttft_component(median_ms: float | None) -> float:
    if median_ms is None:
        return NEUTRAL_COMPONENT
    if median_ms <= TTFT_GOOD_MS:
        return 1.0
    if median_ms >= TTFT_BAD_MS:
        return 0.0
    return _clamp((TTFT_BAD_MS - median_ms) / (TTFT_BAD_MS - TTFT_GOOD_MS))


def _account_rows(
    conn: sqlite3.Connection, aids: list[int], *, available: bool = True
) -> dict[int, dict]:
    if not aids or not available:
        return {}
    placeholders = ",".join("?" for _ in aids)
    try:
        rows = conn.execute(
            f"""SELECT aid, state, daily_budget_kind, daily_budget_value,
                       concurrency_limit
                  FROM hosting_accounts WHERE aid IN ({placeholders})""",
            aids,
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    result = {}
    for row in rows:
        try:
            aid = int(row[0])
        except (TypeError, ValueError):
            continue
        result[aid] = {
            "state": row[1],
            "kind": row[2],
            "value": row[3],
            "concurrency_limit": row[4],
        }
    return result


def _latest_snapshots(
    conn: sqlite3.Connection, aids: list[int], *, available: bool = True
) -> dict[int, object]:
    if not aids or not available:
        return {}
    placeholders = ",".join("?" for _ in aids)
    try:
        rows = conn.execute(
            f"""SELECT aid, amount FROM hosting_quota_snapshots
                 WHERE aid IN ({placeholders})
                 ORDER BY aid ASC, captured_at DESC, rowid DESC""",
            aids,
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    latest: dict[int, object] = {}
    for row in rows:
        try:
            aid = int(row[0])
        except (TypeError, ValueError):
            continue
        if aid not in latest:
            latest[aid] = row[1]
    return latest


def _daily_used(
    conn: sqlite3.Connection, aids: list[int], day: str, *, available: bool = True
) -> dict[int, object]:
    if not aids or not available:
        return {}
    placeholders = ",".join("?" for _ in aids)
    try:
        rows = conn.execute(
            f"""SELECT aid, used_od FROM hosting_daily_usage
                 WHERE aid IN ({placeholders}) AND day = ?""",
            [*aids, day],
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {int(row[0]): row[1] for row in rows if row[0] is not None}


def _hold_rows(
    conn: sqlite3.Connection, aids: list[int], now_epoch: float, *, available: bool = True
) -> tuple[dict[int, int], dict[int, object]]:
    """Return unexpired hold counts and reserved OD sums per account."""
    if not aids or not available:
        return {}, {}
    placeholders = ",".join("?" for _ in aids)
    try:
        rows = conn.execute(
            f"""SELECT aid, COUNT(*), COALESCE(SUM(amount_od), 0)
                  FROM hosting_budget_holds
                 WHERE aid IN ({placeholders}) AND expires_at > ?
                 GROUP BY aid""",
            [*aids, now_epoch],
        ).fetchall()
    except sqlite3.OperationalError:
        return {}, {}
    counts: dict[int, int] = {}
    reserved: dict[int, object] = {}
    for row in rows:
        try:
            aid = int(row[0])
        except (TypeError, ValueError):
            continue
        counts[aid] = int(row[1] or 0)
        reserved[aid] = row[2]
    return counts, reserved


def _usage_batch(
    conn: sqlite3.Connection,
    aids: list[int],
    start_text: str,
    end_text: str,
    *,
    available: bool = True,
) -> tuple[dict[int, dict[str, int]], dict[int, list[float]]]:
    """Aggregate 24h attributed usage counts and successful TTFT samples.

    Uses at most two queries over ``gateway_usage_logs``.  When the legacy
    table lacks an ``error`` column, status-only legacy attribution is used
    (original 2xx/all-logs behavior) instead of raising.
    """
    if not aids or not available:
        return {}, {}
    placeholders = ",".join("?" for _ in aids)
    columns = _table_columns(conn, "gateway_usage_logs")
    has_status = "status_code" in columns
    has_error = "error" in columns
    stats: dict[int, dict[str, int]] = {}
    ttfts: dict[int, list[float]] = {}
    if has_status:
        try:
            if has_error:
                rows = conn.execute(
                    f"""SELECT account_id, status_code, error, COUNT(*)
                          FROM gateway_usage_logs
                         WHERE account_id IN ({placeholders})
                           AND created_at >= ? AND created_at <= ?
                         GROUP BY account_id, status_code, error""",
                    [*aids, start_text, end_text],
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""SELECT account_id, status_code, COUNT(*)
                          FROM gateway_usage_logs
                         WHERE account_id IN ({placeholders})
                           AND created_at >= ? AND created_at <= ?
                         GROUP BY account_id, status_code""",
                    [*aids, start_text, end_text],
                ).fetchall()
            for row in rows:
                try:
                    aid = int(row[0])
                    count = max(1, int(row[3] if has_error else row[2]))
                except (TypeError, ValueError):
                    continue
                status = row[1]
                if has_error:
                    category = classify_usage(status, row[2])
                else:
                    category = _legacy_attribution(status)
                entry = stats.get(aid)
                if entry is None:
                    entry = {
                        "samples": 0,
                        "successes": 0,
                        "owner": 0,
                        "upstream": 0,
                        "unknown": 0,
                    }
                    stats[aid] = entry
                entry["samples"] += count
                if category == ATTRIBUTION_SUCCESS:
                    entry["successes"] += count
                elif category == ATTRIBUTION_OWNER:
                    entry["owner"] += count
                elif category == ATTRIBUTION_UPSTREAM:
                    entry["upstream"] += count
                else:
                    entry["unknown"] += count
        except sqlite3.Error:
            stats = {}
    try:
        rows = conn.execute(
            f"""SELECT account_id, ttft_ms
                  FROM gateway_usage_logs
                 WHERE account_id IN ({placeholders})
                   AND created_at >= ? AND created_at <= ?
                   AND status_code BETWEEN 200 AND 299
                   AND ttft_ms > 0""",
            [*aids, start_text, end_text],
        ).fetchall()
        for row in rows:
            try:
                aid = int(row[0])
                value = float(row[1])
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value > 0:
                ttfts.setdefault(aid, []).append(value)
    except sqlite3.Error:
        ttfts = {}
    return stats, ttfts


def _effective_budget(
    account: dict, snapshot_amount: object
) -> Decimal | None:
    kind = account.get("kind")
    value = _stored_decimal(account.get("value"))
    if kind == "tokens":
        return None
    if kind == "od":
        return _round_money(value)
    if kind == "percent":
        amount = _stored_decimal(snapshot_amount)
        return _round_money(amount * value / Decimal(100))
    return None


def _usage_count(stats: dict[str, int], key: str) -> int:
    try:
        value = int(stats.get(key, 0) or 0)
    except (TypeError, ValueError):
        value = 0
    return max(0, value)


def _build_quality(
    aid: int,
    *,
    now_dt: datetime,
    now_epoch: float,
    account: dict | None,
    usage_counts: dict[int, dict[str, int]],
    ttft_samples: dict[int, list[float]],
    snapshot_amount: object,
    daily_used: object,
    in_flight: int,
    reserved_od: object,
    holds_available: bool,
) -> dict:
    stats = usage_counts.get(aid) or {}
    samples = _usage_count(stats, "samples")
    successes = min(samples, _usage_count(stats, "successes"))
    owner_faults = _usage_count(stats, "owner")
    upstream_faults = _usage_count(stats, "upstream")
    unknown_faults = _usage_count(stats, "unknown")
    attributed_samples = round(
        successes + owner_faults + 0.5 * unknown_faults, 6
    )

    # ``samples``/``selected_24h`` keep raw 24h log count semantics; the
    # success rate uses only effective attributed samples (upstream faults are
    # excluded entirely, unknown failures count at half weight).
    selected_24h = samples
    if attributed_samples > 0:
        success_rate = round(successes / attributed_samples, 6)
    else:
        success_rate = None

    values = ttft_samples.get(aid) or []
    ttft_median_ms = (
        round(float(statistics.median(values)), 2) if values else None
    )

    state = account.get("state") if account is not None else None
    concurrency_limit = (
        _concurrency_limit(account.get("concurrency_limit"))
        if account is not None
        else DEFAULT_CONCURRENCY_LIMIT
    )
    in_flight = max(0, int(in_flight or 0))

    budget_ratio: float | None = None
    budget_available = False
    if account is not None:
        budget = _effective_budget(account, snapshot_amount)
        if budget is not None and budget > 0:
            used = _round_money(_stored_decimal(daily_used))
            reserved = _round_money(_stored_decimal(reserved_od))
            remaining = _round_money(budget - used - reserved)
            budget_ratio = round(float(remaining / budget), 6)
            budget_available = True

    concurrency_available = account is not None and holds_available
    occupancy: float | None = None
    if concurrency_available:
        occupancy = in_flight / concurrency_limit if concurrency_limit else 0.0

    # Component normalization: success rate and remaining budget are already
    # 0..1, TTFT maps 500ms..5000ms onto 1..0, concurrency is 1 - occupancy.
    success_component = (
        NEUTRAL_COMPONENT if success_rate is None else _clamp(success_rate)
    )
    ttft_component = _ttft_component(ttft_median_ms)
    budget_component = (
        NEUTRAL_COMPONENT if budget_ratio is None else _clamp(budget_ratio)
    )
    concurrency_component = (
        NEUTRAL_COMPONENT
        if occupancy is None
        else _clamp(1.0 - occupancy)
    )

    weighted = (
        WEIGHT_SUCCESS * success_component
        + WEIGHT_TTFT * ttft_component
        + WEIGHT_BUDGET * budget_component
        + WEIGHT_CONCURRENCY * concurrency_component
    )
    if attributed_samples <= 0:
        # New accounts -- or accounts with only upstream faults -- have no
        # effective evidence yet: keep the neutral 70 instead of punishing
        # them with low budget / busy holds / missing signals.
        score = NEUTRAL_SCORE
    else:
        score = max(0.0, min(100.0, round(weighted * 100.0, 2)))

    components = {
        "success_rate": {
            "weight": WEIGHT_SUCCESS,
            "value": success_rate,
            "component": round(success_component, 6),
            "neutral": success_rate is None,
        },
        "ttft": {
            "weight": WEIGHT_TTFT,
            "value": ttft_median_ms,
            "component": round(ttft_component, 6),
            "neutral": ttft_median_ms is None,
        },
        "budget": {
            "weight": WEIGHT_BUDGET,
            "value": budget_ratio,
            "component": round(budget_component, 6),
            "neutral": not budget_available,
        },
        "concurrency": {
            "weight": WEIGHT_CONCURRENCY,
            "value": round(occupancy, 6) if occupancy is not None else None,
            "component": round(concurrency_component, 6),
            "neutral": not concurrency_available,
        },
        "overall": {
            "score": score,
            "neutral": attributed_samples <= 0,
        },
    }
    payload = {
        "score": score,
        "success_rate": success_rate,
        "samples": samples,
        "successes_24h": successes,
        "owner_faults_24h": owner_faults,
        "upstream_faults_24h": upstream_faults,
        "unknown_faults_24h": unknown_faults,
        "attributed_samples": attributed_samples,
        "ttft_median_ms": ttft_median_ms,
        "budget_remaining_ratio": budget_ratio,
        "in_flight": in_flight,
        "concurrency_limit": concurrency_limit,
        "selected_24h": selected_24h,
        "state": state,
        "components": components,
    }
    payload["explanation"] = explain_quality_payload(payload)
    return payload


def quality_scores(
    conn: sqlite3.Connection, aids, now=None
) -> dict[int, dict]:
    """Compute quality payloads for many accounts without per-account log scans."""
    try:
        aid_list = list(dict.fromkeys(int(aid) for aid in (aids or [])))
    except (TypeError, ValueError):
        aid_list = []
    if not aid_list:
        return {}
    present = _existing_tables(
        conn,
        ("hosting_accounts", "hosting_quota_snapshots", "hosting_daily_usage",
         "hosting_budget_holds", "gateway_usage_logs"),
    )
    if "hosting_accounts" not in present:
        # Old databases without the redesigned hosting tables stay neutral,
        # even if legacy usage logs happen to exist.
        return {aid: neutral_quality() for aid in aid_list}

    try:
        now_dt = _normalize_now(now)
    except ValueError:
        now_dt = datetime.now(_TZ)
    now_epoch = now_dt.timestamp()
    start_text = (now_dt - timedelta(hours=24)).strftime(_TIME_FORMAT)
    end_text = now_dt.strftime(_TIME_FORMAT)
    day = now_dt.strftime("%Y-%m-%d")

    accounts = _account_rows(conn, aid_list, available=True)
    snapshots = _latest_snapshots(
        conn, aid_list, available="hosting_quota_snapshots" in present
    )
    daily_used = _daily_used(
        conn, aid_list, day, available="hosting_daily_usage" in present
    )
    in_flight_map, reserved_map = _hold_rows(
        conn, aid_list, now_epoch, available="hosting_budget_holds" in present
    )
    holds_available = "hosting_budget_holds" in present
    usage_counts, ttft_samples = _usage_batch(
        conn, aid_list, start_text, end_text,
        available="gateway_usage_logs" in present,
    )

    result = {}
    for aid in aid_list:
        account = accounts.get(aid)
        result[aid] = _build_quality(
            aid,
            now_dt=now_dt,
            now_epoch=now_epoch,
            account=account,
            usage_counts=usage_counts,
            ttft_samples=ttft_samples,
            snapshot_amount=snapshots.get(aid),
            daily_used=daily_used.get(aid),
            in_flight=in_flight_map.get(aid, 0),
            reserved_od=reserved_map.get(aid),
            holds_available=holds_available,
        )
    return result


def quality_score(conn: sqlite3.Connection, aid, now=None) -> dict:
    """Return the quality score payload for one hosted account."""
    result = quality_scores(conn, [aid], now=now)
    try:
        key = int(aid)
    except (TypeError, ValueError):
        key = None
    if key is not None and key in result:
        return result[key]
    return neutral_quality()


QUALITY_BUCKETS: Final = ("<60", "60-80", "80-90", "90+")


def _bucket_for(score: float) -> str:
    if score < 60:
        return "<60"
    if score < 80:
        return "60-80"
    if score < 90:
        return "80-90"
    return "90+"


def quality_distribution(
    conn: sqlite3.Connection,
    aids,
    now=None,
    *,
    scores: dict | None = None,
) -> dict:
    """Bucket quality scores for all ``aids`` (buckets exclude no-data rows).

    Accounts with no 24h usage samples count as ``no_data`` even though the
    quality module returns the neutral 70 placeholder for them. ``scores`` may
    be passed to reuse an already-computed ``quality_scores`` result.
    """
    try:
        aid_list = list(dict.fromkeys(int(aid) for aid in (aids or [])))
    except (TypeError, ValueError):
        aid_list = []
    buckets = {label: 0 for label in QUALITY_BUCKETS}
    if not aid_list:
        return {"buckets": buckets, "no_data": 0, "total": 0}
    if scores is None:
        try:
            scores = quality_scores(conn, aid_list, now=now)
        except Exception:
            scores = {}
    if not isinstance(scores, dict):
        scores = {}
    no_data = 0
    for aid in aid_list:
        payload = scores.get(aid)
        if not isinstance(payload, dict):
            no_data += 1
            continue
        samples = payload.get("samples")
        if samples is None:
            samples = payload.get("selected_24h", 0)
        try:
            has_data = float(samples or 0) > 0
        except (TypeError, ValueError):
            has_data = False
        if not has_data:
            no_data += 1
            continue
        try:
            score = float(payload.get("score"))
        except (TypeError, ValueError):
            score = NEUTRAL_SCORE
        if not math.isfinite(score):
            score = NEUTRAL_SCORE
        buckets[_bucket_for(score)] += 1
    return {"buckets": buckets, "no_data": no_data, "total": len(aid_list)}
