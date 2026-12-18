"""统一 AI 网关调度与链路优化引擎：鉴权/IP/额度/RPM 校验、EWMA 健康分、熔断器与连接池。"""

from __future__ import annotations

import ipaddress
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import httpx

from . import db, gateway_db, model_registry as registry, relay_http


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
    denied_until: float = 0.0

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
        self._routes = {}
        self._rr_cursor: dict[int, dict[int, int]] = {}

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

    def route(self, aid, scope):
        # Bound memory even when callers use many public model IDs.
        with self._lock:
            key = (aid,scope)
            if key not in self._routes and len(self._routes) >= 4096:
                self._routes.pop(next(iter(self._routes)))
            return self._routes.setdefault(key, AccountHealth())

    def deny_channel(self, aid, scope):
        state = self.route(aid, scope)
        with self._lock:
            state.denied_until = time.monotonic() + 900

    def outcome(self, aid, scope, *, ok, latency=0, first=0, threshold=3, cooldown=60):
        h = self.route(aid,scope)
        with self._lock:
            if ok:
                alpha = 0.3 if h.success_count else 1.0
                h.ewma_ms += alpha * (max(1,latency)-h.ewma_ms)
                h.ewma_ttft_ms += alpha * (max(1,first or latency)-h.ewma_ttft_ms)
                h.success_count += 1
                h.open_until = h.consecutive_errors = 0
            else:
                h.error_count += 1
                h.consecutive_errors += 1
                if h.consecutive_errors >= max(1,threshold):
                    h.open_until = time.monotonic()+max(5,cooldown)

    def weighted_first(self, group_id: int, members: list[dict[str, Any]]) -> int:
        """Smooth weighted round-robin without duplicating failover candidates."""
        weights = {m["account_id"]: max(1, int(m["weight"])) for m in members}
        with self._lock:
            prev = self._rr_cursor.get(group_id, {})
            scores = {aid: prev.get(aid, 0) + w for aid, w in weights.items()}
            winner = max(scores, key=scores.get)
            scores[winner] -= sum(weights.values())
            self._rr_cursor[group_id] = scores
            return winner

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
    key_prefs: dict[str, int] | None = None,
    allowed_apps: set[str] | None = None,
    scope: tuple | None = None, affinity=None, trace=None, input_estimate=0, output_limit=0,
    options=None, requested_effort="",
) -> list[dict[str, Any]]:
    """按分组策略 + 模型亲和度 + 计价调控（Key首选价 / 统一计价成本优先 / 默认最优最低销售价）+ 健康分返回候选列表。"""
    from . import chat, platform_db, pricing

    group = gateway_db.get_group(group_id)
    if not group or not group["enabled"]:
        raise GatewayError("账户分组不存在或已停用", status_code=503, code="group_unavailable")
    gw = (db.load_settings().get("gateway") or {})
    strat = (strategy or group["strategy"] or gw.get("default_strategy") or "smart").lower()
    max_attempts = int(gw.get("max_failover_attempts") or 3)

    raw_model = registry.canonical(model or '')
    target_model = raw_model.lower()
    members = [dict(m) for m in group['members'] if m['enabled']]
    if not members:
        raise GatewayError("该分组尚未绑定任何可用上游账户", status_code=503, code="no_group_members")

    # Explicit administrator mappings remain authoritative even on a cold cache.
    confirmed, unknown, oversized, incompatible = [], [], [], []
    for m in members:
        if not target_model:
            confirmed.append(m)
            continue
        aid = m['account_id']
        if not m.get('model_routes') and chat.cached_model_ids(aid) is None:
            unknown.append(m)
            continue
        cmap = pricing.member_catalog(m)
        meta = cmap.get(raw_model) or next((v for k,v in cmap.items() if k.lower() == target_model), None)
        if meta:
            if m["app"] in chat.WB_APPS and options is not None:
                current = chat.wb_cached_meta(aid,meta["_native"])
                try:
                    if scope and scope[3] and current.get("supports_tools") is False:
                        raise ValueError("该上游模型不支持工具调用")
                    if scope and len(scope)>6 and scope[6] and current.get("supports_images") is False:
                        raise ValueError("该上游模型不支持图片")
                    m["_wb_options"] = chat.wb_options(options, current, requested_effort)
                except ValueError as exc:
                    incompatible.append(str(exc))
                    if trace is not None:
                        trace.append(dict(account=aid, reason=str(exc)))
                    continue
            context, maximum = meta.get('context_length'), meta.get('max_output_tokens')
            if ((type(context) is int and 0 < context < input_estimate) or
                    (type(maximum) is int and 0 < maximum < output_limit)):
                oversized.append(m)
                if trace is not None:
                    trace.append(dict(account=aid, reason="超出目录长度限制"))
                continue
            m['upstream_model'] = meta['_native']
            m['_multiplier'] = meta.get('multiplier')
            confirmed.append(m)

    # A failed catalogue refresh must never displace known compatible routes,
    # even when a stale key preference or lower reference price points there.
    if not confirmed and not unknown and incompatible:
        raise GatewayError("；".join(dict.fromkeys(incompatible)),status_code=400,code="unsupported_options")
    if not confirmed and not unknown and oversized:
        raise GatewayError("请求超过当前分组模型目录的输入或输出限制",status_code=400,code="context_length_exceeded")
    if not confirmed and not unknown:
        raise GatewayError('分组内没有支持该模型的账户', status_code=404, code='model_not_found')
    def note(member, reason):
        if trace is not None:
            trace.append(dict(account=member["account_id"], app=member["app"], reason=reason))

    if allowed_apps is not None:
        for m in confirmed + unknown:
            if m["app"] not in allowed_apps:
                note(m, "适配器无法传递参数")
        confirmed = [m for m in confirmed if m['app'] in allowed_apps]
        unknown = [m for m in unknown if m['app'] in allowed_apps]
    members = confirmed or unknown
    if not members:
        required = []
        if scope and scope[3]:
            required.append('工具调用')
        if scope and len(scope) > 4 and scope[4]:
            required.append('显式推理参数')
        feature = '和'.join(required) or '所需参数'
        raise GatewayError(f'分组中匹配模型的适配器均无法传递{feature}，请检查分组绑定和接口能力',
                           status_code=400, code='unsupported_options')

    now = time.monotonic()
    pool = []
    denied = []
    for m in members:
        aid = m['account_id']
        h = health_tracker.route(aid,scope) if scope else health_tracker.get(aid)
        # Do not begin a tool exchange whose result cannot be submitted.
        follow = None
        if scope and len(scope)>=6 and scope[3] and not scope[5]:
            follow = health_tracker.route(aid,scope[:5]+(True,)+scope[6:])
        until = max(h.denied_until,follow.denied_until if follow else 0)
        if until > now:
            note(m, "11128 工具回传拒绝" if h.denied_until<=now else "11128 授权拒绝")
            denied.append(until)
            continue
        if h.open_until > now or (follow and follow.open_until > now):
            note(m, "请求或工具回传冷却")
            continue
        if m['app'] in ('qoder', 'qoder_global') and db.model_backoff(aid):
            note(m, "目录冷却")
            continue
        pool.append((m,h))
    if not pool and len(denied) == len(members):
        minutes = max(1, int((min(denied) - now + 59) // 60))
        raise GatewayError(
            f'当前分组匹配渠道均已拒绝该类请求（11128）。请核实上游 API 授权。约 {minutes} 分钟后解除本地暂停。',
            status_code=400, code='policy_denied')
    if not pool:
        raise GatewayError('支持该模型的账户正在冷却，请稍后再试', status_code=503, code='group_cooling')

    unified_map = platform_db.list_group_unified_prices(group_id) if raw_model else {}
    u_row = unified_map.get(raw_model) or unified_map.get(target_model)
    is_unified = bool(u_row and u_row.get("enabled"))
    preferred_aid = None
    if not is_unified and raw_model and key_prefs:
        preferred_aid = key_prefs.get(raw_model) or key_prefs.get(target_model)

    metrics = {}
    if raw_model and strat not in ("lowest_latency","priority","weighted_rr"):
        billings = platform_db.list_account_billings()
        for m, _ in pool:
            aid = m["account_id"]
            q = pricing.compute_account_model_pricing(aid, raw_model, billing=billings.get(aid),
                                                       credit_multiplier=m.get('_multiplier'))
            metrics[aid] = q["composite_cost" if is_unified else "composite_sale"]
    for m, _ in pool:
        m.pop('_multiplier',None)

    def _pref_rank(aid: int) -> int:
        return 0 if (preferred_aid is not None and int(aid) == int(preferred_aid)) else 1

    def delay(h):
        return h.ewma_ttft_ms if scope and scope[1] else h.ewma_ms

    if strat == "lowest_latency":
        pool.sort(key=lambda pair: (_pref_rank(pair[0]["account_id"]), delay(pair[1]), -pair[0]["priority"], -pair[0]["weight"]))
    elif strat == "priority":
        pool.sort(key=lambda pair: (_pref_rank(pair[0]["account_id"]), -pair[0]["priority"], -pair[0]["weight"], delay(pair[1])))
    elif strat == "weighted_rr":
        pool.sort(key=lambda pair: (_pref_rank(pair[0]["account_id"]), -pair[0]["priority"], -pair[0]["weight"], pair[0]["account_id"]))
        if len(pool) > 1 and _pref_rank(pool[0][0]['account_id']):
            first = health_tracker.weighted_first(group_id, [m for m,_ in pool])
            pool.sort(key=lambda pair: pair[0]['account_id'] != first)
    else:
        # smart:
        # 1) 若 Key 设定了首选价且非统一计价，首选账户置顶；
        # 2) 若开启分组统一计价（价格统一但底层各账户成本不统一），后台优先路由给真实成本最低且健康的账户；
        # 3) 否则默认优先路由给对外销售价最低的最优解账户。
        def _smart_key(pair: tuple[dict[str, Any], AccountHealth]):
            m, h = pair
            aid = int(m["account_id"])
            price_metric = metrics.get(aid, 0.0)
            score = (m["weight"] * h.success_rate) / (1.0 + delay(h) / 1500.0)
            complex_request = scope and len(scope)>4 and (scope[3] or scope[4])
            unverified = bool(complex_request and not h.success_count)
            return (bool(h.consecutive_errors), _pref_rank(aid), unverified, delay(h) > 10000,
                    round(price_metric, 6), -m["priority"], -score)

        pool.sort(key=_smart_key)
        if affinity and not preferred_aid:
            pool.sort(key=lambda pair: (bool(pair[1].consecutive_errors), pair[0]["account_id"] != affinity))
    for i, (member, _) in enumerate(pool[:max(1, max_attempts)]):
        note(member, f"{strat} 候选 {i+1}")

    return [pair[0] for pair in pool[:max(1, max_attempts)]]


# ---------------------------------------------------------------------------
# 共享 AsyncClient 连接池（链路优化：Keep-Alive + HTTP/2 复用）
# ---------------------------------------------------------------------------

_pool_lock = threading.Lock()
_async_clients: dict[tuple, httpx.AsyncClient] = {}


def get_async_client(proxy: str | None, timeout_sec: float, base_url: str) -> httpx.AsyncClient:
    # Never reuse a pinned TLS connection for a different hostname at the same IP.
    key = (proxy, timeout_sec, httpx.URL(base_url).netloc)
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
            follow_redirects=False,
            trust_env=False,
            event_hooks=relay_http.request_hooks(proxy, asynchronous=True),
        )
        _async_clients[key] = client
        return client
