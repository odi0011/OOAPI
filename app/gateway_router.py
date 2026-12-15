"""统一 AI 网关调度与链路优化引擎：鉴权/IP/额度/RPM 校验、EWMA 健康分、熔断器与连接池。"""

from __future__ import annotations

import ipaddress
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import httpx

from . import db, gateway_db


class GatewayError(Exception):
    def __init__(self, message: str, *, status_code: int = 400, code: str = "gateway_error") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def extract_api_key(headers: Any, query_params: Any) -> str:
    """四端统一提取 API Key：Bearer / x-api-key / x-goog-api-key / ?key=。"""
    auth = str(headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok:
            return tok
    for name in ("x-api-key", "x-goog-api-key", "api-key"):
        val = str(headers.get(name) or "").strip()
        if val:
            return val
    q_key = str(query_params.get("key") or "").strip()
    if q_key:
        return q_key
    return ""


def extract_client_ip(headers: Any, fallback_host: str = "") -> str:
    xff = str(headers.get("x-forwarded-for") or "").strip()
    if xff:
        first = xff.split(",", 1)[0].strip()
        if first:
            return first
    xri = str(headers.get("x-real-ip") or "").strip()
    if xri:
        return xri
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
    target = (model or "").strip().lower()
    if not target:
        return False
    for rule in rules:
        r = rule.strip().lower()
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


def validate_gateway_request(
    raw_key: str,
    *,
    client_ip: str,
    model: str | None = None,
) -> dict[str, Any]:
    """完整校验 API Key：存在性、启停、过期、IP 白名单、模型白名单、OD币额度与 RPM。"""
    settings = db.load_settings()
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

    if model is not None:
        if not model_matches_rules(model, key_info["group_allowed_models"]):
            raise GatewayError(f"分组不允许调用模型 {model}", status_code=403, code="model_not_allowed")
        if not model_matches_rules(model, key_info["allowed_models"]):
            raise GatewayError(f"该 API Key 不允许调用模型 {model}", status_code=403, code="model_not_allowed")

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

    if not _rpm_limiter.check_and_record(f"key:{key_info['id']}", key_info["rpm_limit"]):
        raise GatewayError("已触发该 API Key 的 RPM 频率限制，请稍后重试", status_code=429, code="key_rpm_limited")
    if not _rpm_limiter.check_and_record(f"group:{key_info['group_id']}", key_info["group_rpm_limit"]):
        raise GatewayError("已触发所属分组的 RPM 频率限制，请稍后重试", status_code=429, code="group_rpm_limited")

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

    @property
    def success_rate(self) -> float:
        total = self.success_count + self.error_count
        if total == 0:
            return 1.0
        # Laplace smoothing so new accounts start strong
        return (self.success_count + 3.0) / (total + 3.0)


class HealthTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[int, AccountHealth] = {}
        self._rr_cursor: dict[int, int] = {}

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

    def next_rr(self, group_id: int) -> int:
        with self._lock:
            idx = self._rr_cursor.get(group_id, 0)
            self._rr_cursor[group_id] = idx + 1
            return idx

    def snapshot(self) -> dict[int, dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            return {
                aid: {
                    "ewma_ms": round(h.ewma_ms, 1),
                    "ewma_ttft_ms": round(h.ewma_ttft_ms, 1),
                    "success_rate": round(h.success_rate, 3),
                    "consecutive_errors": h.consecutive_errors,
                    "circuit_open": h.open_until > now,
                }
                for aid, h in self._states.items()
            }


health_tracker = HealthTracker()


def select_candidates(
    group_id: int,
    *,
    model: str | None = None,
    strategy: str | None = None,
) -> list[dict[str, Any]]:
    """按分组策略 + 模型亲和度 + 健康分 + 熔断状态返回有序候选上游账户列表。"""
    from . import chat

    group = gateway_db.get_group(group_id)
    if not group or not group["enabled"]:
        raise GatewayError("账户分组不存在或已停用", status_code=503, code="group_unavailable")
    gw = (db.load_settings().get("gateway") or {})
    strat = (strategy or group["strategy"] or gw.get("default_strategy") or "smart").lower()
    max_attempts = int(gw.get("max_failover_attempts") or 3)

    members = [m for m in group["members"] if m["enabled"]]
    if not members:
        raise GatewayError("该分组尚未绑定任何可用上游账户", status_code=503, code="no_group_members")

    target_model = (model or "").strip().lower()

    def _affinity_tier(account_id: int) -> int:
        if not target_model:
            return 0
        ids = chat.cached_model_ids(account_id)
        if ids is None:
            return 1  # uncached: neutral fallback
        return 0 if target_model in ids else 2  # 0=confirmed supports, 2=known mismatch

    now = time.monotonic()
    healthy: list[tuple[dict[str, Any], AccountHealth, int]] = []
    cooling: list[tuple[dict[str, Any], AccountHealth, int]] = []
    for m in members:
        h = health_tracker.get(m["account_id"])
        tier = _affinity_tier(m["account_id"])
        if h.open_until > now:
            cooling.append((m, h, tier))
        else:
            healthy.append((m, h, tier))

    pool = healthy if healthy else sorted(cooling, key=lambda pair: (pair[2], pair[1].open_until))
    # 如果已有明确支持该模型（Tier 0）或未缓存（Tier 1）的候选，不再向明确不支持该模型的节点（Tier 2）无效重试，
    # 避免误触发健康节点熔断并保留真实上游报错。
    if target_model and any(p[2] < 2 for p in pool):
        pool = [p for p in pool if p[2] < 2]

    if strat == "lowest_latency":
        pool.sort(key=lambda pair: (pair[2], -pair[0]["priority"], pair[1].ewma_ms, -pair[0]["weight"]))
    elif strat == "priority":
        pool.sort(key=lambda pair: (pair[2], -pair[0]["priority"], -pair[0]["weight"], pair[1].ewma_ms))
    elif strat == "weighted_rr":
        pool.sort(key=lambda pair: (pair[2], -pair[0]["priority"], -pair[0]["weight"], pair[0]["account_id"]))
        # Rotate within the top affinity tier only
        top_tier = pool[0][2]
        same_tier = [p for p in pool if p[2] == top_tier]
        others = [p for p in pool if p[2] != top_tier]
        if len(same_tier) > 1:
            offset = health_tracker.next_rr(group_id) % len(same_tier)
            same_tier = same_tier[offset:] + same_tier[:offset]
        pool = same_tier + others
    else:
        # smart: model affinity tier -> priority -> composite health score (weight * success_rate / latency_factor)
        def _smart_key(pair: tuple[dict[str, Any], AccountHealth, int]) -> tuple[int, int, float]:
            m, h, tier = pair
            score = (m["weight"] * h.success_rate) / (1.0 + h.ewma_ms / 1500.0)
            return (tier, -m["priority"], -score)

        pool.sort(key=_smart_key)

    return [pair[0] for pair in pool[:max(1, max_attempts)]]


# ---------------------------------------------------------------------------
# 共享 AsyncClient 连接池（链路优化：Keep-Alive + HTTP/2 复用）
# ---------------------------------------------------------------------------

_pool_lock = threading.Lock()
_async_clients: dict[str, httpx.AsyncClient] = {}


def get_async_client(proxy: str | None = None, timeout_sec: float = 120.0) -> httpx.AsyncClient:
    key = proxy or "__direct__"
    with _pool_lock:
        client = _async_clients.get(key)
        if client is not None and not client.is_closed:
            return client
        limits = httpx.Limits(max_connections=100, max_keepalive_connections=40, keepalive_expiry=60.0)
        timeout = httpx.Timeout(connect=10.0, read=timeout_sec, write=30.0, pool=10.0)
        client = httpx.AsyncClient(
            proxy=proxy or None,
            limits=limits,
            timeout=timeout,
            follow_redirects=True,
        )
        _async_clients[key] = client
        return client
