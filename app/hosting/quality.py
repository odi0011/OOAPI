"""Quality scoring for hosted accounts (phase-three routing weight).

The score is a 0..100 weight hint for routing only; it is never used as a hard
filter.  Hard admission stays in ``sharing.candidates`` (state / budget /
concurrency).

Scoring formula (all component values normalized to 0..1, then weighted):

    score = 100 * (
        0.60 * success_component          # 近 24h 成功率（主权重）
      + 0.20 * ttft_component             # 成功请求 TTFT 中位数（次权重）
      + 0.10 * budget_component           # 日预算剩余比例（小权重）
      + 0.10 * concurrency_component      # 1 - 在途占用比例（小权重）
    )

Missing signals use a neutral component value of 0.70 instead of punishing
new/legacy accounts.  Accounts with no samples in the last 24h always receive
the neutral score 70 (components are still returned as diagnostic detail).
The final score is clamped to 0..100.

Usage logs are read from ``gateway_usage_logs`` using Shanghai wall-clock text
``%Y-%m-%d %H:%M:%S``.  Missing legacy tables never raise; each unavailable
component falls back to its neutral value.
"""

from __future__ import annotations

import math
import sqlite3
import statistics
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


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return False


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


def neutral_quality(*, state: str | None = None) -> dict:
    """Return the neutral quality payload for new/legacy/missing data."""
    return {
        "score": NEUTRAL_SCORE,
        "success_rate": None,
        "samples": 0,
        "ttft_median_ms": None,
        "budget_remaining_ratio": None,
        "in_flight": 0,
        "concurrency_limit": DEFAULT_CONCURRENCY_LIMIT,
        "selected_24h": 0,
        "state": state,
        "components": _neutral_components(),
    }


def _ttft_component(median_ms: float | None) -> float:
    if median_ms is None:
        return NEUTRAL_COMPONENT
    if median_ms <= TTFT_GOOD_MS:
        return 1.0
    if median_ms >= TTFT_BAD_MS:
        return 0.0
    return _clamp((TTFT_BAD_MS - median_ms) / (TTFT_BAD_MS - TTFT_GOOD_MS))


def _account_rows(conn: sqlite3.Connection, aids: list[int]) -> dict[int, dict]:
    if not aids or not _table_exists(conn, "hosting_accounts"):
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
    conn: sqlite3.Connection, aids: list[int]
) -> dict[int, object]:
    if not aids or not _table_exists(conn, "hosting_quota_snapshots"):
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
    conn: sqlite3.Connection, aids: list[int], day: str
) -> dict[int, object]:
    if not aids or not _table_exists(conn, "hosting_daily_usage"):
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
    conn: sqlite3.Connection, aids: list[int], now_epoch: float
) -> tuple[dict[int, int], dict[int, object]]:
    """Return unexpired hold counts and reserved OD sums per account."""
    if not aids or not _table_exists(conn, "hosting_budget_holds"):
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
) -> tuple[dict[int, tuple[int, int]], dict[int, list[float]]]:
    """Aggregate 24h usage counts and successful TTFT samples in two queries."""
    if not aids or not _table_exists(conn, "gateway_usage_logs"):
        return {}, {}
    placeholders = ",".join("?" for _ in aids)
    counts: dict[int, tuple[int, int]] = {}
    ttfts: dict[int, list[float]] = {}
    try:
        rows = conn.execute(
            f"""SELECT account_id, COUNT(*),
                       COALESCE(SUM(CASE WHEN status_code BETWEEN 200 AND 299
                                         THEN 1 ELSE 0 END), 0)
                  FROM gateway_usage_logs
                 WHERE account_id IN ({placeholders})
                   AND created_at >= ? AND created_at <= ?
                 GROUP BY account_id""",
            [*aids, start_text, end_text],
        ).fetchall()
        for row in rows:
            try:
                aid = int(row[0])
            except (TypeError, ValueError):
                continue
            counts[aid] = (int(row[1] or 0), int(row[2] or 0))
    except sqlite3.OperationalError:
        counts = {}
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
    except sqlite3.OperationalError:
        ttfts = {}
    return counts, ttfts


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


def _build_quality(
    aid: int,
    *,
    now_dt: datetime,
    now_epoch: float,
    account: dict | None,
    usage_counts: dict[int, tuple[int, int]],
    ttft_samples: dict[int, list[float]],
    snapshot_amount: object,
    daily_used: object,
    in_flight: int,
    reserved_od: object,
    holds_available: bool,
) -> dict:
    samples, successes = usage_counts.get(aid, (0, 0))
    samples = max(0, int(samples))
    successes = max(0, min(samples, int(successes)))

    if samples > 0:
        success_rate = round(successes / samples, 6)
        selected_24h = samples
    else:
        success_rate = None
        selected_24h = 0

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
    if samples == 0:
        # New accounts have no evidence yet: keep the neutral 70 instead of
        # letting low budget / busy holds (or missing signals) punish them.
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
            "neutral": samples == 0,
        },
    }
    return {
        "score": score,
        "success_rate": success_rate,
        "samples": samples,
        "ttft_median_ms": ttft_median_ms,
        "budget_remaining_ratio": budget_ratio,
        "in_flight": in_flight,
        "concurrency_limit": concurrency_limit,
        "selected_24h": selected_24h,
        "state": state,
        "components": components,
    }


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
    if not _table_exists(conn, "hosting_accounts"):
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

    accounts = _account_rows(conn, aid_list)
    snapshots = _latest_snapshots(conn, aid_list)
    daily_used = _daily_used(conn, aid_list, day)
    in_flight_map, reserved_map = _hold_rows(conn, aid_list, now_epoch)
    holds_available = _table_exists(conn, "hosting_budget_holds")
    usage_counts, ttft_samples = _usage_batch(
        conn, aid_list, start_text, end_text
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
