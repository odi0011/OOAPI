"""统一 AI 网关调度与链路优化引擎：鉴权/IP/额度/RPM 校验、EWMA 健康分、熔断器与连接池。"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import random
import threading
import time
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any

import httpx

from . import db, dot_bridge, gateway_db, model_registry as registry, relay_http, gateway_media


class GatewayError(Exception):
    def __init__(self, message: str, *, status_code: int = 400, code: str = "gateway_error") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def extract_api_key(headers: Any, query_params: Any, *, allow_query: bool = False) -> str:
    """四端统一提取 API Key：Bearer / x-api-key / x-goog-api-key / api-key；仅 Gemini 兼容 ?key=。"""
    auth = str(headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok:
            return tok
    for name in ("x-api-key", "x-goog-api-key", "api-key"):
        val = str(headers.get(name) or "").strip()
        if val:
            return val
    if allow_query:
        q_key = str(query_params.get("key") or "").strip()
        if q_key:
            return q_key
    return ""


def extract_client_ip(headers: Any, fallback_host: str = "") -> str:
    # The ASGI server alone handles the configured trusted reverse proxies.
    return str(fallback_host or "").strip()


def ip_matches_rules(client_ip: str, rules: list[str]) -> bool:
    if not rules:
        return True
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    for rule in rules:
        try:
            if addr in ipaddress.ip_network(rule, strict=False):
                return True
        except ValueError:
            continue
    return False


def model_matches_rules(model: str, rules: list[str]) -> bool:
    if not rules:
        return True
    target = registry.canonical(model or '').lower()
    if not target:
        return False
    for rule in rules:
        r = (registry.canonical(rule) if '*' not in rule else rule.strip()).lower()
        if not r:
            continue
        if r == "*" or r == target:
            return True
        if r.endswith("*") and target.startswith(r[:-1]):
            return True
    return False


# ---------------------------------------------------------------------------
# 滑动窗口 RPM 限流器
# ---------------------------------------------------------------------------


class _SlidingRpmLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def check_and_record(self, bucket: str, limit: int | None) -> bool:
        if not limit or limit <= 0:
            return True
        now = time.monotonic()
        cutoff = now - 60.0
        with self._lock:
            q = self._buckets.setdefault(bucket, deque())
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            return True


_rpm_limiter = _SlidingRpmLimiter()


def _default_key_rpm() -> int | None:
    """Default per-key RPM ceiling when a key has no explicit rpm_limit."""
    raw = os.environ.get("ODAI_GATEWAY_KEY_RPM", "").strip()
    if not raw:
        return 600
    try:
        limit = int(raw)
    except ValueError:
        return 600
    return None if limit <= 0 else limit


def _precheck_key_info(
    key_info: dict[str, Any] | None,
    *,
    client_ip: str,
    missing_msg: str = "API Key 无效",
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate an already looked-up gateway key against enabled state, quotas, IP, and balance."""
    settings = settings if settings is not None else db.load_settings()
    gw = settings.get("gateway") or {}
    if not gw.get("enabled", True):
        raise GatewayError("统一 API 网关已被管理员暂停", status_code=503, code="gateway_disabled")
    if not key_info:
        raise GatewayError(missing_msg, status_code=401, code="invalid_api_key")
    if not key_info["enabled"]:
        raise GatewayError("该 API Key 已停用", status_code=403, code="key_disabled")
    if key_info["user_disabled"]:
        raise GatewayError("所属用户已被停用", status_code=403, code="user_disabled")
    if not key_info["group_enabled"]:
        raise GatewayError("所属账户分组已停用", status_code=403, code="group_disabled")
    if key_info["expires_at"] and db.now_str() > str(key_info["expires_at"]):
        raise GatewayError("该 API Key 已过期", status_code=403, code="key_expired")
    if not ip_matches_rules(client_ip, key_info["allowed_ips"]):
        raise GatewayError(f"当前 IP（{client_ip or 'unknown'}）不在该 Key 的白名单内", status_code=403, code="ip_not_allowed")

    # 用户 OD币余额检查（普通用户余额不足直接拦截，防止零余额透支）
    if key_info.get("user_role") != "superadmin" and float(key_info.get("user_balance_od") or 0) <= 0:
        raise GatewayError("账户 OD币余额不足，请前往「兑换」页面充值兑换码", status_code=402, code="insufficient_balance")

    # OD币额度检查（Key 总/日/周 + 分组 日/周）
    if key_info["quota_limit_od"] is not None and key_info["used_od"] >= key_info["quota_limit_od"]:
        raise GatewayError("该 API Key 的 OD币总额度已用尽", status_code=429, code="quota_exceeded")
    if key_info["daily_limit_od"] is not None and key_info["daily_used_od"] >= key_info["daily_limit_od"]:
        raise GatewayError("该 API Key 今日 OD币日限额已用尽", status_code=429, code="daily_limit_exceeded")
    if key_info["weekly_limit_od"] is not None and key_info["weekly_used_od"] >= key_info["weekly_limit_od"]:
        raise GatewayError("该 API Key 本周 OD币周限额已用尽", status_code=429, code="weekly_limit_exceeded")
    if key_info["group_daily_limit_od"] is not None and key_info["group_daily_used_od"] >= key_info["group_daily_limit_od"]:
        raise GatewayError("所属分组今日 OD币日限额已用尽", status_code=429, code="group_daily_limit_exceeded")
    if key_info["group_weekly_limit_od"] is not None and key_info["group_weekly_used_od"] >= key_info["group_weekly_limit_od"]:
        raise GatewayError("所属分组本周 OD币周限额已用尽", status_code=429, code="group_weekly_limit_exceeded")
    return key_info


def _precheck_gateway_request(
    raw_key: str, *, client_ip: str, settings: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Validate credentials, permissions and quotas before parsing request bodies."""
    settings = settings if settings is not None else db.load_settings()
    gw = settings.get("gateway") or {}
    if not gw.get("enabled", True):
        raise GatewayError("统一 API 网关已被管理员暂停", status_code=503, code="gateway_disabled")
    if not raw_key:
        raise GatewayError("缺少 API Key", status_code=401, code="missing_api_key")
    key_info = gateway_db.lookup_gateway_key(raw_key, limits_only=True)
    try:
        return _precheck_key_info(key_info, client_ip=client_ip, settings=settings)
    except GatewayError as exc:
        if key_info:
            exc.log_key = key_info
        raise


def precheck_gateway_key_id(key_id: int, *, user_id: int, client_ip: str) -> dict[str, Any]:
    """Validate a user-owned API Key by ID for authenticated console key testing."""
    key_info = gateway_db.lookup_gateway_key_by_id(key_id, user_id=user_id, limits_only=True)
    if not key_info:
        raise GatewayError("API Key 不存在或无权访问", status_code=404, code="key_not_found")
    return _precheck_key_info(key_info, client_ip=client_ip)


def _finalize_gateway_request(key_info: dict[str, Any], *, model: str | None = None) -> None:
    if model is not None:
        if not model_matches_rules(model, key_info["group_allowed_models"]):
            raise GatewayError(f"分组不允许调用模型 {model}", status_code=403, code="model_not_allowed")
        if not model_matches_rules((key_info.get("_variant") or {}).get("alias", model), key_info["allowed_models"]):
            raise GatewayError(f"该 API Key 不允许调用模型 {model}", status_code=403, code="model_not_allowed")
    key_rpm_limit = key_info["rpm_limit"]
    if key_rpm_limit is None:
        key_rpm_limit = _default_key_rpm()
    if not gateway_db.consume_rpm(f"key:{key_info['id']}", key_rpm_limit):
        error = GatewayError("已触发该 API Key 的 RPM 频率限制，请稍后重试", status_code=429, code="key_rpm_limited")
        error.retry_after = 60
        raise error
    if not gateway_db.consume_rpm(f"group:{key_info['group_id']}", key_info["group_rpm_limit"]):
        error = GatewayError("已触发所属分组的 RPM 频率限制，请稍后重试", status_code=429, code="group_rpm_limited")
        error.retry_after = 60
        raise error


def authenticate_gateway_key(
    raw_key: str,
    *,
    client_ip: str,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Authenticate an API key for read-only balance/billing queries without failing on 0 balance or quota limits."""
    settings = settings if settings is not None else db.load_settings()
    gw = settings.get("gateway") or {}
    if not gw.get("enabled", True):
        raise GatewayError("统一 API 网关已被管理员暂停", status_code=503, code="gateway_disabled")
    if not raw_key:
        raise GatewayError("缺少 API Key", status_code=401, code="missing_api_key")
    key_info = gateway_db.lookup_gateway_key(raw_key)
    if not key_info:
        raise GatewayError("API Key 无效", status_code=401, code="invalid_api_key")
    if not key_info["enabled"]:
        raise GatewayError("该 API Key 已停用", status_code=403, code="key_disabled")
    if key_info["user_disabled"]:
        raise GatewayError("所属用户已被停用", status_code=403, code="user_disabled")
    if not key_info["group_enabled"]:
        raise GatewayError("所属账户分组已停用", status_code=403, code="group_disabled")
    if key_info["expires_at"] and db.now_str() > str(key_info["expires_at"]):
        raise GatewayError("该 API Key 已过期", status_code=403, code="key_expired")
    if not ip_matches_rules(client_ip, key_info["allowed_ips"]):
        raise GatewayError(f"当前 IP（{client_ip or 'unknown'}）不在该 Key 的白名单内", status_code=403, code="ip_not_allowed")
    key_rpm_limit = key_info["rpm_limit"]
    if key_rpm_limit is None:
        key_rpm_limit = _default_key_rpm()
    if not gateway_db.consume_rpm(f"key:{key_info['id']}", key_rpm_limit):
        error = GatewayError("已触发该 API Key 的 RPM 频率限制，请稍后重试", status_code=429, code="key_rpm_limited")
        error.retry_after = 60
        raise error
    return key_info


precheck_gateway_request = _precheck_gateway_request
finalize_gateway_request = _finalize_gateway_request


def validate_gateway_request(
    raw_key: str,
    *,
    client_ip: str,
    model: str | None = None,
) -> dict[str, Any]:
    """完整校验 API Key：存在性、启停、过期、IP 白名单、模型白名单、OD币额度与 RPM。"""
    key_info = _precheck_gateway_request(raw_key, client_ip=client_ip)
    try:
        _finalize_gateway_request(key_info, model=model)
    except GatewayError as exc:
        exc.log_key = key_info
        raise
    return key_info


# ---------------------------------------------------------------------------
# EWMA 健康分 + 熔断器 + 多策略调度器
# ---------------------------------------------------------------------------


@dataclass
class AccountHealth:
    ewma_ms: float = 800.0
    ewma_ttft_ms: float = 400.0
    success_count: int = 0
    error_count: int = 0
    consecutive_errors: int = 0
    open_until: float = 0.0
    denied_until: float = 0.0

    @property
    def success_rate(self) -> float:
        total = self.success_count + self.error_count
        if total == 0:
            return 1.0
        # Laplace smoothing so new accounts start strong
        return (self.success_count + 3.0) / (total + 3.0)


class HealthTracker:
    def __init__(self, *, persistent: bool = False) -> None:
        self._lock = threading.Lock()
        self._states: dict[int, AccountHealth] = {}
        self._routes = {}
        self._rr_cursor: dict[Any, dict[Any, float]] = {}
        self.persistent = bool(persistent)

    @staticmethod
    def _scope_key(scope) -> str:
        if scope is None:
            return "null"
        return json.dumps(list(scope), separators=(",", ":"), ensure_ascii=False, default=str)

    @staticmethod
    def _apply_row(state: AccountHealth, row: dict[str, Any]) -> None:
        wall = time.time()
        mono = time.monotonic()
        state.ewma_ms = float(row.get("ewma_ms") or 800.0)
        state.ewma_ttft_ms = float(row.get("ewma_ttft_ms") or 400.0)
        state.success_count = int(row.get("success_count") or 0)
        state.error_count = int(row.get("error_count") or 0)
        state.consecutive_errors = int(row.get("consecutive_errors") or 0)
        opened = float(row.get("open_until") or 0.0)
        denied = float(row.get("denied_until") or 0.0)
        state.open_until = mono + (opened - wall) if opened > wall else 0.0
        state.denied_until = mono + (denied - wall) if denied > wall else 0.0

    def _route_key(self, aid, scope, native: str | None = None):
        return (aid, scope, native) if native else (aid, scope)

    def refresh(self) -> None:
        if not self.persistent:
            return
        self._replace_states(gateway_db.load_health_states())

    def for_candidates(self, ids, scope, follow):
        if not self.persistent:
            return self
        keys = [self._scope_key(scope) if scope else ""]
        if follow:
            keys.append(self._scope_key(follow))
        # Avoid replacing process-wide state with one request's partial view.
        view = HealthTracker()
        view._replace_states(gateway_db.candidate_health_states(ids, keys))
        return view

    def _replace_states(self, rows) -> None:
        states: dict[int, AccountHealth] = {}
        routes = {}
        for row in rows:
            aid = int(row["account_id"])
            scope_key = str(row.get("scope_key") or "")
            native = str(row.get("native_model") or "")
            state = AccountHealth()
            self._apply_row(state, row)
            if scope_key == "" and native == "":
                states[aid] = state
                continue
            try:
                scope = tuple(json.loads(scope_key))
            except (TypeError, ValueError):
                scope = (scope_key,)
            key = (aid, scope, native) if native else (aid, scope)
            routes[key] = state
        with self._lock:
            self._states = states
            self._routes = routes

    def get(self, account_id: int) -> AccountHealth:
        with self._lock:
            return self._states.setdefault(account_id, AccountHealth())

    def record_success(self, account_id: int, *, latency_ms: int, ttft_ms: int = 0) -> None:
        with self._lock:
            h = self._states.setdefault(account_id, AccountHealth())
            h.success_count += 1
            h.consecutive_errors = 0
            h.open_until = 0.0
            alpha = 0.3
            h.ewma_ms = alpha * max(1.0, float(latency_ms)) + (1 - alpha) * h.ewma_ms
            if ttft_ms > 0:
                h.ewma_ttft_ms = alpha * float(ttft_ms) + (1 - alpha) * h.ewma_ttft_ms

    def record_failure(self, account_id: int, *, threshold: int = 3, cooldown_sec: int = 60) -> None:
        with self._lock:
            h = self._states.setdefault(account_id, AccountHealth())
            h.error_count += 1
            h.consecutive_errors += 1
            if h.consecutive_errors >= max(1, threshold):
                h.open_until = time.monotonic() + max(5, cooldown_sec)

    def route(self, aid, scope, native: str | None = None):
        # Bound memory even when callers use many public model IDs.
        key = self._route_key(aid, scope, native)
        with self._lock:
            if key not in self._routes and len(self._routes) >= 4096:
                self._routes.pop(next(iter(self._routes)))
            return self._routes.setdefault(key, AccountHealth())

    def deny_channel(self, aid, scope, native: str | None = None):
        if self.persistent:
            route_state = gateway_db.deny_health_channel(
                int(aid), self._scope_key(scope), str(native or "")
            )
            with self._lock:
                state = self._routes.setdefault(self._route_key(aid, scope, native), AccountHealth())
                self._apply_row(state, route_state)
            return
        state = self.route(aid, scope, native)
        with self._lock:
            state.denied_until = time.monotonic() + 900

    def outcome(self, aid, scope, *, ok, latency=0, first=0, threshold=3, cooldown=60, native: str | None = None):
        if self.persistent:
            route_state, aggregate = gateway_db.apply_health_outcome(
                int(aid), self._scope_key(scope), str(native or ""), ok=bool(ok),
                latency_ms=latency, ttft_ms=first, threshold=threshold, cooldown_sec=cooldown,
            )
            with self._lock:
                h = self._routes.setdefault(self._route_key(aid, scope, native), AccountHealth())
                self._apply_row(h, route_state)
                agg = self._states.setdefault(aid, AccountHealth())
                self._apply_row(agg, aggregate)
            return
        h = self.route(aid, scope, native)
        with self._lock:
            agg = self._states.setdefault(aid, AccountHealth())
            if ok:
                alpha = 0.3 if h.success_count else 1.0
                h.ewma_ms += alpha * (max(1,latency)-h.ewma_ms)
                h.ewma_ttft_ms += alpha * (max(1,first or latency)-h.ewma_ttft_ms)
                h.success_count += 1
                h.open_until = h.consecutive_errors = 0
                aalpha = 0.3 if agg.success_count else 1.0
                agg.ewma_ms += aalpha * (max(1, latency) - agg.ewma_ms)
                agg.ewma_ttft_ms += aalpha * (max(1, first or latency) - agg.ewma_ttft_ms)
                agg.success_count += 1
                agg.open_until = agg.consecutive_errors = 0
            else:
                h.error_count += 1
                h.consecutive_errors += 1
                if h.consecutive_errors >= max(1,threshold):
                    h.open_until = time.monotonic()+max(5,cooldown)
                agg.error_count += 1
                agg.consecutive_errors += 1
                if agg.consecutive_errors >= max(1, threshold):
                    agg.open_until = time.monotonic() + max(5, cooldown)

    def weighted_first(
        self,
        group_id: int,
        members: list[dict[str, Any]],
        *,
        cursor_key: Any = None,
    ) -> int:
        """Smooth weighted round-robin without duplicating failover candidates.

        ``cursor_key`` namespaces independent rotation state (e.g. strategy,
        model scope and health tier); omitting it keeps the legacy per-group
        cursor used by ``weighted_rr``.
        """
        weights = {}
        for member in members:
            try:
                weight = float(member.get("weight", 1))
            except (TypeError, ValueError):
                weight = 1.0
            if not math.isfinite(weight) or weight <= 0:
                weight = 0.0001
            weights[member["account_id"]] = weight
        key = group_id if cursor_key is None else (group_id, cursor_key)
        with self._lock:
            if key not in self._rr_cursor and len(self._rr_cursor) >= 4096:
                self._rr_cursor.pop(next(iter(self._rr_cursor)))
            prev = self._rr_cursor.get(key, {})
            scores = {aid: prev.get(aid, 0) + w for aid, w in weights.items()}
            winner = max(scores, key=scores.get)
            scores[winner] -= sum(weights.values())
            self._rr_cursor[key] = scores
            return winner

    def snapshot(self) -> dict[int, dict[str, Any]]:
        if self.persistent:
            self.refresh()
        now = time.monotonic()
        with self._lock:
            out = {
                aid: {
                    "ewma_ms": round(h.ewma_ms, 1),
                    "ewma_ttft_ms": round(h.ewma_ttft_ms, 1),
                    "success_rate": round(h.success_rate, 3),
                    "consecutive_errors": h.consecutive_errors,
                    "circuit_open": h.open_until > now,
                    "denied": h.denied_until > now,
                }
                for aid, h in self._states.items()
            }
            for (aid, _scope_key, *_), h in self._routes.items():
                if aid not in out:
                    out[aid] = {
                        "ewma_ms": round(h.ewma_ms, 1),
                        "ewma_ttft_ms": round(h.ewma_ttft_ms, 1),
                        "success_rate": round(h.success_rate, 3),
                        "consecutive_errors": h.consecutive_errors,
                        "circuit_open": h.open_until > now,
                        "denied": h.denied_until > now,
                    }
                else:
                    out[aid]["circuit_open"] = out[aid]["circuit_open"] or h.open_until > now
                    out[aid]["denied"] = out[aid].get("denied", False) or h.denied_until > now
            return out


health_tracker = HealthTracker(persistent=True)


def summarize_health(
    snapshot: dict[int, dict[str, Any]],
    *,
    account_id_limit: int = 20,
) -> dict[str, Any]:
    """Summarize tracker snapshot counts with bounded account-id lists."""
    limit = max(0, int(account_id_limit))
    circuit_open = sorted(
        int(aid) for aid, state in snapshot.items() if state.get("circuit_open")
    )
    denied = sorted(
        int(aid) for aid, state in snapshot.items() if state.get("denied")
    )
    consecutive = sorted(
        int(aid) for aid, state in snapshot.items()
        if int(state.get("consecutive_errors") or 0) >= 3
    )
    return {
        "accounts": len(snapshot),
        "circuit_open": len(circuit_open),
        "denied": len(denied),
        "consecutive_errors_ge_3": len(consecutive),
        "account_id_limit": limit,
        "account_ids": {
            "circuit_open": circuit_open[:limit],
            "denied": denied[:limit],
            "consecutive_errors_ge_3": consecutive[:limit],
        },
    }


def _hosting_quality_factor(member: dict[str, Any]) -> float:
    """Return the routing weight multiplier for a hosted account's quality.

    Missing quality (platform/legacy accounts) stays exactly 1.0 so their
    relative routing semantics are unchanged.  Hosted accounts use
    0.5 + score/100 (0.5..1.5); degraded accounts drop one extra tier (*0.3)
    but are still routed.
    """
    raw = member.get("_quality_score")
    quality = member.get("_quality")
    if raw is None and isinstance(quality, dict):
        raw = quality.get("score")
    if raw is None:
        return 1.0
    try:
        score = float(raw)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(score):
        return 1.0
    score = max(0.0, min(100.0, score))
    factor = 0.5 + score / 100.0
    degraded = (
        member.get("state") == "degraded"
        or member.get("_hosting_state") == "degraded"
        or member.get("degraded") is True
    )
    if isinstance(quality, dict) and (
        quality.get("state") == "degraded" or quality.get("degraded")
    ):
        degraded = True
    if degraded:
        factor *= 0.3
    return factor


def _adapt_reasoning_options(
    options: dict[str, Any] | None,
    cap: dict[str, Any] | None,
    *,
    requested_effort: str = "",
    smart_adapt: bool = False,
    supports_reasoning: bool | None = None,
) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
    if not isinstance(options, dict):
        return options, None
    cap = cap if isinstance(cap, dict) else {}
    levels = cap.get("levels") or []
    thinking_type = (options.get("thinking") or {}).get("type")
    requested = options.get("reasoning_effort")
    default_effort = cap.get("default")
    if default_effort and levels and default_effort not in levels:
        default_effort = None

    if thinking_type == "disabled":
        if cap.get("switch") is False and smart_adapt:
            effective = dict(options)
            effective.pop("thinking", None)
            effective.pop("reasoning_effort", None)
            if default_effort:
                effective["reasoning_effort"] = default_effort
            return effective, {"requested": "disabled", "effective": default_effort or "default"}
        return options, None

    if (requested or thinking_type == "enabled") and supports_reasoning is False:
        if smart_adapt:
            effective = dict(options)
            effective.pop("thinking", None)
            effective.pop("reasoning_effort", None)
            return effective, {
                "requested": requested_effort or requested or "enabled",
                "effective": "disabled",
            }
        return options, None

    if requested and levels:
        selected = requested_effort if requested_effort in levels else requested
        plan = None
        if selected not in levels and smart_adapt:
            selected = default_effort
            plan = {"requested": requested_effort or requested, "effective": selected or "default"}
        if selected != requested:
            effective = dict(options)
            effective.pop("reasoning_effort", None)
            if selected:
                effective["reasoning_effort"] = selected
            return effective, plan
        return options, plan

    return options, None


def select_candidates(
    group_id: int,
    *,
    model: str | None = None,
    strategy: str | None = None,
    key_prefs: dict[str, str] | None = None,
    allowed_apps: set[str] | None = None,
    scope: tuple | None = None, affinity=None, trace=None, input_estimate=0, output_limit=0,
    options=None, requested_effort="", smart_adapt=False, caller=None,
    prefetched_group=None, prefetched_members=None, settings=None, seed=None, require_catalog=False,
    required_media=frozenset(),
) -> list[dict[str, Any]]:
    """按分组策略 + 模型亲和度 + 计价调控（Key首选价 / 统一计价成本优先 / 默认最优最低销售价）+ 健康分返回候选列表。"""
    from . import chat, platform_db, pricing

    group = prefetched_group if prefetched_group is not None else gateway_db.get_group(
        group_id, include_spend=False
    )
    if not group or not group["enabled"]:
        raise GatewayError("账户分组不存在或已停用", status_code=503, code="group_unavailable")
    gw = ((settings if settings is not None else db.load_settings()).get("gateway") or {})
    strat = (strategy or group["strategy"] or gw.get("default_strategy") or "smart").lower()

    raw_model = registry.canonical(model or '')
    target_model = raw_model.lower()
    from . import sharing
    if prefetched_members is not None:
        enabled = [m for m in prefetched_members if m.get("enabled", True)]
    else:
        enabled = sharing.candidates([m for m in group['members'] if m['enabled']], caller)
    members = [dict(m) for m in enabled if not m.get("_paused")]
    for member in members:
        quality_factor = _hosting_quality_factor(member)
        if quality_factor != 1.0:
            try:
                base_weight = float(member.get("weight", 1))
            except (TypeError, ValueError):
                base_weight = 1.0
            member["weight"] = base_weight * quality_factor
            member["_quality_factor"] = quality_factor
    if enabled and not members:
        raise GatewayError("分组账户连续四次对话测试失败，对话调度已暂停，等待对话测试成功",
                           status_code=503, code="account_suspended")
    if not members:
        raise GatewayError("该分组尚未绑定任何可用上游账户", status_code=503, code="no_group_members")

    # Explicit administrator mappings remain authoritative even on a cold cache.
    confirmed, unknown, oversized, incompatible = [], [], [], []
    media_mismatch = []
    input_errors = []
    missing_directory = False
    unpriced_official = False
    disabled_official = False
    for m in members:
        if m['app'] == 'openai' and not db.official_keys_enabled():
            disabled_official = True
            if trace is not None:
                trace.append(dict(account=m['account_id'], reason="OpenAI 官方接入未启用"))
            continue
        if not target_model:
            if m['app'] == 'openai':
                incompatible.append("OpenAI 官方接入需要明确指定模型")
                continue
            confirmed.append(m)
            continue
        aid = m['account_id']
        revision = None
        if m['app'] == 'openai':
            snapshot = pricing.official_member_catalog(m)
            if snapshot is None:
                missing_directory = True
                if trace is not None:
                    trace.append(dict(account=aid, reason="官方项目模型目录不可用"))
                continue
            revision, cmap = snapshot
            if not pricing.official_catalog_fresh(aid):
                probe = cmap.get(raw_model) or next(
                    (v for k, v in cmap.items() if k.lower() == target_model), None)
                probe_variants = (probe.get('_variants') or [probe]) if isinstance(probe, dict) else []
                if not probe_variants or any(not v.get('_dot') for v in probe_variants):
                    missing_directory = True
                    if trace is not None:
                        trace.append(dict(account=aid, reason="官方项目模型目录不可用"))
                    continue
        elif not m.get('model_routes') and chat.cached_model_ids(aid) is None:
            # Public aliases on IDE channels are not necessarily native IDs.
            if require_catalog or m["app"] not in db.RELAY_APPS:
                missing_directory = True
                if trace is not None:
                    trace.append(dict(account=aid, reason="目录未就绪，未确认上游模型 ID"))
                continue
            m["_directory_unknown"] = True
            if smart_adapt and options is not None:
                reg_cap = registry.capability(raw_model, m["app"])
                eff_opts, plan = _adapt_reasoning_options(
                    options, reg_cap, requested_effort=requested_effort, smart_adapt=True,
                )
                if eff_opts is not options:
                    m["_effort_options"] = eff_opts
                if plan:
                    m["_effort_plan"] = plan
            unknown.append(m)
            continue
        else:
            cmap = pricing.member_catalog(m)
        meta = cmap.get(raw_model) or next((v for k,v in cmap.items() if k.lower() == target_model), None)
        if not meta:
            continue
        for variant in (meta.get('_variants') or [meta]):
            native_id = variant['_native']
            if variant.get("kind") == "image" or native_id.lower().startswith("gpt-image-"):
                incompatible.append("生图模型请使用 /images/generations")
                continue
            cand = dict(m)
            if m["app"] == "openai":
                is_dot_variant = bool(variant.get("_dot"))
                if is_dot_variant:
                    if scope and (scope[3] or scope[6]):
                        incompatible.append("Dot 模型仅支持纯文本对话，不支持图片或工具调用")
                        if trace is not None:
                            trace.append(dict(account=aid, reason="Dot 模型仅支持纯文本对话，不支持图片或工具调用"))
                        continue
                elif scope and scope[0] not in ('openai', 'openai_responses'):
                    incompatible.append("OpenAI 官方接入仅支持 Chat Completions 和 Responses")
                    if trace is not None:
                        trace.append(dict(account=aid, reason="OpenAI 官方接入仅支持 Chat Completions 和 Responses"))
                    continue
                market = pricing.official_market_price(native_id, raw_model, {})
                if market is None:
                    unpriced_official = True
                    if trace is not None:
                        trace.append(dict(account=aid, reason="官方模型原生费率未配置"))
                    continue
                cand["_official_market"] = market
                cand["_official_revision"] = revision
                cand["_dot_model"] = is_dot_variant
            current = chat.wb_cached_meta(aid, native_id) if m["app"] in chat.WB_APPS else {}
            if required_media:
                media_flags = {**variant, **(current or {})}
                if not gateway_media.supports(media_flags, required_media):
                    reason = "目录明确不支持输入附件 " + ", ".join(sorted(required_media))
                    media_mismatch.append(reason)
                    if trace is not None:
                        trace.append(dict(account=aid, model=native_id, reason=reason))
                    continue
                cand["_media_confirmed"] = gateway_media.confirmed(media_flags, required_media)
            cap = (
                (current.get("wb_reasoning") if isinstance(current, dict) else None)
                or variant.get("reasoning_cap")
                or variant.get("wb_reasoning")
                or registry.capability(raw_model, m["app"])
                or {}
            )
            supports_reasoning = current.get("supports_reasoning") if isinstance(current, dict) else None
            effective_options, effort_plan = _adapt_reasoning_options(
                options,
                cap,
                requested_effort=requested_effort,
                smart_adapt=smart_adapt,
                supports_reasoning=supports_reasoning,
            )
            if effort_plan:
                cand["_effort_plan"] = effort_plan
            if effective_options is not options:
                cand["_effort_options"] = effective_options
            if m["app"] in chat.WB_APPS and options is not None:
                try:
                    if scope and scope[3] and current.get("supports_tools") is False:
                        raise ValueError("该上游模型不支持工具调用")
                    if scope and len(scope)>6 and scope[6] and current.get("supports_images") is False:
                        raise ValueError("该上游模型不支持图片")
                    cand["_wb_options"] = chat.wb_options(
                        effective_options, current, requested_effort, smart_adapt=smart_adapt,
                    )
                except ValueError as exc:
                    incompatible.append(str(exc))
                    if trace is not None:
                        trace.append(dict(account=aid, reason=f"{exc} · {native_id}"))
                    continue
            context, maximum = variant.get('context_length'), variant.get('max_output_tokens')
            context = context if type(context) is int and context > 0 else None
            maximum = maximum if type(maximum) is int and maximum > 0 else None
            # A separate input ceiling alone says nothing about a shared window.
            total = variant.get("shared_context_tokens")
            total = total if type(total) is int and total > 0 else None
            remaining = total - input_estimate if total and input_estimate else None
            over_input = (context is not None and input_estimate > context) or (
                remaining is not None and remaining <= 0)
            if over_input:
                input_errors.append(min(v for v in (context, total) if v))
            effective = min(v for v in (output_limit, maximum, remaining) if v is not None)
            over_output = bool(output_limit and effective < output_limit)
            if over_input or (over_output and not smart_adapt):
                oversized.append(cand)
                if trace is not None:
                    cause = "输入和输出均超限" if over_input and over_output else ("输入超限" if over_input else "输出超限")
                    reason = (f"超出目录长度限制 · {native_id} · {cause} · "
                              f"估算输入 {input_estimate or '未估算'} / 上下文上限 {context or '未设置'} · "
                              f"请求输出 {output_limit or '未指定'} / 输出上限 {maximum or '未设置'}")
                    if total:
                        reason += f" · 共享窗口 {total} / 剩余 {remaining}"
                    trace.append(dict(account=aid, reason=reason))
                continue
            if output_limit:
                cause = "原样" if not over_output else (
                    "共享窗口剩余空间" if effective == remaining else "变体输出上限")
                cand["_output_plan"] = dict(requested=output_limit, effective=effective,
                    maximum=maximum, shared=total, remaining=remaining, input_limit=context,
                    estimated_input=input_estimate, reason=cause)
            cand['upstream_model'] = native_id
            cand['_multiplier'] = variant.get('multiplier')
            cand['_variant_rank'] = variant.get('_rank', (float('inf'), False, native_id))
            confirmed.append(cand)

    # A failed catalogue refresh must never displace known compatible routes,
    # even when a stale key preference or lower reference price points there.
    if not confirmed and not unknown and incompatible:
        raise GatewayError("；".join(dict.fromkeys(incompatible)),status_code=400,code="unsupported_options")
    if not confirmed and not unknown and oversized:
        if len(input_errors) == len(oversized):
            message = f"估算输入 {input_estimate} 词元超出可用空间（最大窗口 {max(input_errors)}），请在客户端压缩或缩短上下文"
        else:
            message = f"没有变体可满足请求长度（估算输入 {input_estimate}，请求输出 {output_limit}），请降低输出上限或在客户端缩短上下文"
        raise GatewayError(message, status_code=400, code="context_length_exceeded")
    if not confirmed and not unknown:
        if media_mismatch and not (missing_directory or unpriced_official):
            raise GatewayError("；".join(dict.fromkeys(media_mismatch)), status_code=400, code="unsupported_media")
        if unpriced_official:
            raise GatewayError("官方模型未配置有效的原生费率，本次未发起请求",
                               status_code=503, code="pricing_unavailable")
        if missing_directory:
            raise GatewayError("模型目录尚未就绪，无法确认上游模型 ID，请稍后重试",
                               status_code=503, code="catalog_unavailable")
        if disabled_official and all(m['app'] == 'openai' for m in members):
            raise GatewayError("OpenAI 官方接入未启用", status_code=503, code="provider_disabled")
        raise GatewayError('分组内没有支持该模型的账户', status_code=404, code='model_not_found')
    def note(member, reason):
        if trace is not None:
            trace.append(dict(account=member["account_id"], app=member["app"], reason=reason))

    if allowed_apps is not None:
        noted_disallowed: set[int] = set()
        for m in confirmed + unknown:
            if m["app"] not in allowed_apps and m["account_id"] not in noted_disallowed:
                noted_disallowed.add(m["account_id"])
                note(m, "适配器无法传递参数")
        confirmed = [m for m in confirmed if m['app'] in allowed_apps]
        unknown = [m for m in unknown if m['app'] in allowed_apps]
    members = confirmed + unknown
    if not members:
        if required_media:
            raise GatewayError("此模型的可用适配器不支持附件类型 " + ", ".join(sorted(required_media)),
                               status_code=400, code="unsupported_media")
        required = []
        if scope and scope[3]:
            required.append('工具调用')
        if scope and len(scope) > 4 and scope[4]:
            required.append('显式推理参数')
        feature = '和'.join(required) or '所需参数'
        raise GatewayError(f'分组中匹配模型的适配器均无法传递{feature}，请检查分组绑定和接口能力',
                           status_code=400, code='unsupported_options')

    fscope = None
    if scope and len(scope) >= 6 and scope[3] and not scope[5]:
        fscope = scope[:5] + (True,) + scope[6:]
    health = health_tracker.for_candidates((m["account_id"] for m in members), scope, fscope)
    now = time.monotonic()
    pool = []
    denied = []
    with ExitStack() as stack:
        backoff_conn = None
        for m in members:
            aid = m['account_id']
            native = m.get('upstream_model')
            suffix = f" · {native}" if native else ""
            hold = m.get("_holds", {}).get(native or raw_model)
            if hold:
                note(m, f"{hold['reason']} · 剩余 {max(1,int(hold['until']-time.time()))} 秒" + suffix)
                continue
            if scope:
                base_h = health.route(aid, scope)
                var_h = health.route(aid, scope, native) if native else None
                # Do not begin a tool exchange whose result cannot be submitted.
                base_follow = var_follow = None
                if fscope:
                    base_follow = health.route(aid, fscope)
                    var_follow = health.route(aid, fscope, native) if native else None
                self_denied = max(base_h.denied_until, var_h.denied_until if var_h else 0)
                follow_denied = max(base_follow.denied_until if base_follow else 0,
                                    var_follow.denied_until if var_follow else 0)
                until = max(self_denied, follow_denied)
                if until > now:
                    note(m, ("11128 工具回传拒绝" if self_denied <= now else "11128 授权拒绝") + suffix)
                    denied.append(until)
                    continue
                self_open = max(base_h.open_until, var_h.open_until if var_h else 0)
                follow_open = max(base_follow.open_until if base_follow else 0,
                                  var_follow.open_until if var_follow else 0)
                if self_open > now or follow_open > now:
                    note(m, "请求或工具回传冷却" + suffix)
                    continue
                h = var_h if (var_h is not None and (var_h.success_count + var_h.error_count) > 0) else base_h
            else:
                h = health.get(aid)
                if h.open_until > now:
                    note(m, "账户冷却" + suffix)
                    continue
            if m['app'] in ('qoder', 'qoder_global'):
                if backoff_conn is None:
                    backoff_conn = stack.enter_context(db.db())
                if db.model_backoff(aid, native or '', conn=backoff_conn):
                    note(m, "目录冷却" + suffix)
                    continue
            pool.append((m, h))
    if not pool and len(denied) == len(members):
        minutes = max(1, int((min(denied) - now + 59) // 60))
        raise GatewayError(
            f'当前分组匹配渠道均已拒绝该类请求（11128）。请核实上游 API 授权。约 {minutes} 分钟后解除本地暂停。',
            status_code=400, code='policy_denied')
    if not pool:
        if oversized:
            advice = ("请在客户端缩短输入" if len(input_errors) == len(oversized) else
                      "请降低最大输出词元数或开启 Key 智能适配")
            raise GatewayError(f"参数不匹配：部分变体超出长度限制，其余暂不可用。{advice}",
                               status_code=503, code="length_and_cooling")
        raise GatewayError('支持该模型的账户正在冷却，请稍后再试', status_code=503, code='group_cooling')

    # Freeze the eligible tier before attempting any request. Runtime errors
    # must never cause a second pass with a relaxed output budget.
    exact = [pair for pair in pool if not pair[0].get("_effort_plan") and pair[0].get("_output_plan", {}).get("effective", output_limit) == output_limit]
    if exact:
        pool = exact

    from . import route_modes
    mode = (key_prefs or {}).get(raw_model) or (key_prefs or {}).get(target_model)
    if mode not in gateway_db.ROUTE_MODES:
        mode = None
    ranks = {}
    if mode and raw_model:
        samples = route_modes.samples(group_id)
        market_cache = {}
        factor = group.get("price_factor", 1)

        def _sale_price(member):
            market = member.get("_official_market")
            if not isinstance(market, dict) or not market:
                if raw_model not in market_cache:
                    market_cache[raw_model] = pricing.resolve_model_price(raw_model)
                market = market_cache[raw_model]
            try:
                sale = pricing.tariff(raw_model, factor, market=market)["sale"]
            except Exception:
                sale = {}
            return route_modes.composite_price(sale)

        for m, h in pool:
            aid = m["account_id"]
            native = m.get("upstream_model")
            stats = samples.get((aid,raw_model,native or raw_model), {})
            price = _sale_price(m) if mode in ("price", "balanced") else 0
            ranks[(aid,native)] = route_modes.rank(mode, stats, price)
        if trace is not None:
            trace.append(dict(account="—",reason="Key 路线 · " + route_modes.LABELS[mode]))

    def _pref_rank(member):
        return ranks.get((member["account_id"],member.get("upstream_model")), ())

    def delay(h):
        return h.ewma_ttft_ms if scope and scope[1] else h.ewma_ms

    def _variant_key(pair: tuple[dict[str, Any], AccountHealth]):
        m, h = pair
        aid = int(m["account_id"])
        native = m.get("upstream_model")
        mult = m.get('_multiplier')
        if type(mult) in (int, float) and math.isfinite(float(mult)) and mult >= 0:
            mult_rank = float(mult)
        else:
            mult_rank = float('inf')
        score = (m["weight"] * h.success_rate) / (1.0 + delay(h) / 1500.0)
        complex_request = scope and len(scope) > 4 and (scope[3] or scope[4])
        unverified = bool(complex_request and not h.success_count)
        return (_pref_rank(m), bool(h.consecutive_errors), unverified, delay(h) > 10000,
                mult_rank, m.get('_variant_rank', ()), -score)

    by_account: dict[int, list[tuple[dict[str, Any], AccountHealth]]] = {}
    for pair in pool:
        by_account.setdefault(int(pair[0]["account_id"]), []).append(pair)
    acct_pool: list[tuple[dict[str, Any], AccountHealth, list[tuple[dict[str, Any], AccountHealth]]]] = []
    for variants in by_account.values():
        variants.sort(key=_variant_key)
        best_m, best_h = variants[0]
        acct_pool.append((best_m, best_h, variants))

    if strat == "lowest_latency":
        acct_pool.sort(key=lambda item: (_pref_rank(item[0]), delay(item[1]), -item[0]["priority"], -item[0]["weight"]))
    elif strat == "priority":
        acct_pool.sort(key=lambda item: (_pref_rank(item[0]), -item[0]["priority"], -item[0]["weight"], delay(item[1])))
    elif strat == "weighted_rr":
        acct_pool.sort(key=lambda item: (_pref_rank(item[0]), -item[0]["priority"], -item[0]["weight"], item[0]["account_id"]))
        eligible = [item[0] for item in acct_pool if _pref_rank(item[0]) == _pref_rank(acct_pool[0][0])]
        if len(eligible) > 1:
            first = health_tracker.weighted_first(
                group_id, eligible,
                cursor_key=("weighted_rr", HealthTracker._scope_key(scope), raw_model),
            )
            acct_pool.sort(key=lambda item: item[0]['account_id'] != first)
    else:
        # smart:
        # Key 路线优先；同健康/优先级分层内按有效权重（优先级、质量分、
        # 健康分与延迟）做平滑加权轮询，避免高质量账户永久霸占流量。
        def _smart_weight(item: tuple[dict[str, Any], AccountHealth, Any]) -> float:
            m, h, _ = item
            return (m["weight"] * h.success_rate) / (1.0 + delay(h) / 1500.0)

        def _smart_tier(item: tuple[dict[str, Any], AccountHealth, Any]):
            m, h, _ = item
            complex_request = scope and len(scope) > 4 and (scope[3] or scope[4])
            unverified = bool(complex_request and not h.success_count)
            return (_pref_rank(m), bool(h.consecutive_errors), unverified,
                    delay(h) > 10000, -m["priority"])

        acct_pool.sort(key=lambda item: (
            _smart_tier(item), -_smart_weight(item), int(item[0]["account_id"])
        ))
        scope_tag = HealthTracker._scope_key(scope)
        index = 0
        while index < len(acct_pool):
            tier = _smart_tier(acct_pool[index])
            end = index + 1
            while end < len(acct_pool) and _smart_tier(acct_pool[end]) == tier:
                end += 1
            tier_items = acct_pool[index:end]
            if len(tier_items) > 1:
                eligible = [
                    {
                        "account_id": item[0]["account_id"],
                        "weight": max(_smart_weight(item), 0.0001),
                    }
                    for item in tier_items
                ]
                first = health_tracker.weighted_first(
                    group_id,
                    eligible,
                    cursor_key=("smart", scope_tag, raw_model, repr(tier)),
                )
                tier_items.sort(key=lambda item: item[0]["account_id"] != first)
                acct_pool[index:end] = tier_items
            index = end

    def _health_tier(item: tuple[dict[str, Any], AccountHealth, Any]) -> int:
        return 1 if (item[0].get("_health") or {}).get("state") == "unhealthy" else 0

    ranked_pool = [item for _, item in sorted(
        enumerate(acct_pool),
        key=lambda pair: (
            1 if pair[1][0].get("_directory_unknown") else 0,
            _health_tier(pair[1]),
            pair[0],
        ))]
    by_app: dict[str, list[tuple[dict[str, Any], AccountHealth, Any]]] = {}
    for item in ranked_pool:
        by_app.setdefault(item[0].get("app") or "", []).append(item)

    first_item = None
    first_app = ""
    if affinity:
        for app, items in by_app.items():
            match = next((item for item in items if item[0]["account_id"] == affinity), None)
            if match is not None:
                first_app = app
                first_item = match
                items.remove(match)
                items.insert(0, match)
                break
    if first_item is None:
        first_item = ranked_pool[0]
        first_app = first_item[0].get("app") or ""
    selected_accounts = [by_app[first_app].pop(0)]

    rest_apps = [app for app, items in by_app.items() if items]
    normal_apps = [app for app in rest_apps if any(_health_tier(item) == 0 for item in by_app[app])]
    unhealthy_apps = [app for app in rest_apps if app not in normal_apps]
    rng = random.Random(seed) if seed is not None else random
    rng.shuffle(normal_apps)
    rng.shuffle(unhealthy_apps)
    app_order = normal_apps + unhealthy_apps
    if first_app in app_order:
        app_order.remove(first_app)
        app_order.append(first_app)
    while app_order:
        next_round = []
        for app in app_order:
            queue = by_app[app]
            if queue:
                selected_accounts.append(queue.pop(0))
            if queue:
                next_round.append(app)
        app_order = next_round

    if selected_accounts:
        anchor, rest = selected_accounts[0], selected_accounts[1:]
        rest.sort(key=lambda item: 1 if item[0].get("_directory_unknown") else 0)
        selected_accounts = [anchor] + rest

    if required_media:
        # Preserve account tiers, then prefer proven variants within each account.
        selected_accounts.sort(key=lambda item: (
            _health_tier(item), not any(m.get("_media_confirmed") for m, _ in item[2]),
        ))
        for _, _, variants in selected_accounts:
            variants.sort(key=lambda pair: not pair[0].get("_media_confirmed"))
    result = [m for _, _, variants in selected_accounts for m, _ in variants]
    for i, member in enumerate(result):
        member.pop('_variant_rank', None)
        native = member.get("upstream_model")
        note(member, f"{strat} 候选 {i+1}" + (f" · {native}" if native else ""))

    return result


# ---------------------------------------------------------------------------
# 共享 AsyncClient 连接池（链路优化：Keep-Alive + HTTP/2 复用）
# ---------------------------------------------------------------------------

_pool_lock = threading.Lock()
_async_clients: dict[tuple, httpx.AsyncClient] = {}


def get_async_client(proxy: str | None, timeout_sec: float, base_url: str) -> httpx.AsyncClient:
    # Never reuse a pinned TLS connection for a different hostname at the same IP.
    # The pool key intentionally excludes timeout_sec: callers pass per-request
    # httpx timeout overrides from their remaining budget, so varying budgets
    # must not create a new connection pool. The client keeps a fixed baseline.
    del timeout_sec
    key = (proxy, httpx.URL(base_url).netloc)
    with _pool_lock:
        client = _async_clients.get(key)
        if client is not None and not client.is_closed:
            return client
        limits = httpx.Limits(max_connections=100, max_keepalive_connections=40, keepalive_expiry=60.0)
        timeout = httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0)
        client = httpx.AsyncClient(
            proxy=proxy or None,
            limits=limits,
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            event_hooks=relay_http.request_hooks(proxy, asynchronous=True),
        )
        _async_clients[key] = client
        return client
