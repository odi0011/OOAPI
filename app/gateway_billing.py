"""Universal API-key balance, quota, usage, and group multiplier endpoints.

Compatible with:
- DeepSeek: ``GET /user/balance`` (and ``{prefix}/user/balance``)
- Sub2API: ``GET {prefix}/usage``, ``GET {prefix}/sub2api/billing``, ``GET {prefix}/balance``
- New API / One API: ``GET /api/usage/token`` (with/without trailing slash), ``GET {prefix}/usage/token``
- OpenAI / One API / New API legacy dashboard billing:
  ``GET /dashboard/billing/subscription``, ``GET /dashboard/billing/usage``,
  ``GET /dashboard/billing/credit_grants`` (and ``{prefix}/dashboard/billing/...``)

1 OD币 = 1 USD. New API quota units use standard ``QUOTA_PER_UNIT = 500000`` per USD/OD.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from . import db, gateway_db, gateway_router as router

NEWAPI_QUOTA_PER_UNIT = 500_000

_ROOT_ROUTES: dict[str, str] = {
    "/user/balance": "deepseek_balance",
    "/api/usage/token": "newapi_token",
    "/dashboard/billing/subscription": "openai_subscription",
    "/dashboard/billing/usage": "openai_usage",
    "/dashboard/billing/credit_grants": "openai_credit_grants",
}

_PREFIX_ROUTES: dict[str, str] = {
    "/user/balance": "deepseek_balance",
    "/usage": "sub2api_usage",
    "/sub2api/billing": "sub2api_usage",
    "/balance": "sub2api_usage",
    "/usage/token": "newapi_token",
    "/dashboard/billing/subscription": "openai_subscription",
    "/dashboard/billing/usage": "openai_usage",
    "/dashboard/billing/credit_grants": "openai_credit_grants",
}


def match_billing_route(full_path: str, prefix: str) -> str | None:
    """Return billing handler kind for a request path, or None if unrelated."""
    clean = re.sub(r"/{2,}", "/", "/" + str(full_path or "").strip("/"))
    if clean in _ROOT_ROUTES:
        return _ROOT_ROUTES[clean]
    norm_prefix = re.sub(r"/{2,}", "/", "/" + str(prefix or "/v1").strip("/"))
    if clean.startswith(norm_prefix + "/"):
        sub = clean[len(norm_prefix):]
        if sub in _PREFIX_ROUTES:
            return _PREFIX_ROUTES[sub]
        redundant = tuple(dict.fromkeys(p for p in (norm_prefix, "/v1") if p and p != "/"))
        cand = sub
        for _ in range(2):
            stripped = False
            for seg in redundant:
                if cand.startswith(seg + "/"):
                    cand = cand[len(seg):]
                    stripped = True
                    break
            if not stripped:
                break
            if cand in _PREFIX_ROUTES:
                return _PREFIX_ROUTES[cand]
    return None


def _expires_epoch(expires_at: Any) -> int:
    if not expires_at:
        return 0
    text = str(expires_at).strip()
    if not text:
        return 0
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text[:19], fmt).replace(tzinfo=db.TZ)
            return max(0, int(dt.timestamp()))
        except ValueError:
            continue
    return 0


def _format_balance_str(amount: float) -> str:
    val = max(0.0, float(amount or 0.0))
    if val == 0.0 or val >= 0.01:
        return f"{val:.2f}"
    text = f"{val:.6f}".rstrip("0").rstrip(".")
    return text if "." in text else f"{val:.2f}"


def _snapshot(key_info: dict[str, Any]) -> dict[str, Any]:
    account_balance = round(max(0.0, float(key_info.get("user_balance_od") or 0.0)), 8)
    raw_quota = key_info.get("quota_limit_od")
    key_quota_limit = None if raw_quota is None else round(max(0.0, float(raw_quota)), 8)
    key_used = round(max(0.0, float(key_info.get("used_od") or 0.0)), 8)
    if key_quota_limit is not None:
        key_remaining = round(max(0.0, key_quota_limit - key_used), 8)
        effective_remaining = round(min(account_balance, key_remaining), 8)
    else:
        key_remaining = None
        effective_remaining = account_balance
    effective_total = round(key_used + effective_remaining, 8)

    raw_factor = key_info.get("group_price_factor")
    price_factor = 1.0 if raw_factor is None else round(float(raw_factor), 6)
    group_id = int(key_info["group_id"])
    group_name = str(key_info.get("group_name") or "")
    is_superadmin = key_info.get("user_role") == "superadmin"
    is_available = (
        effective_remaining > 0
        or (is_superadmin and (key_remaining is None or key_remaining > 0))
    )
    expires_ts = _expires_epoch(key_info.get("expires_at"))

    allowed = list(key_info.get("allowed_models") or [])
    if not allowed:
        allowed = list(key_info.get("group_allowed_models") or [])
    model_limits = {m: True for m in allowed if m and m != "*"}
    model_limits_enabled = bool(model_limits)

    return {
        "account_balance": account_balance,
        "key_quota_limit": key_quota_limit,
        "key_used": key_used,
        "key_remaining": key_remaining,
        "effective_remaining": effective_remaining,
        "effective_total": effective_total,
        "price_factor": price_factor,
        "group_id": group_id,
        "group_name": group_name,
        "group_ratio": {group_name: price_factor} if group_name else {},
        "group_obj": {
            "id": group_id,
            "name": group_name,
            "price_factor": price_factor,
            "rate_multiplier": price_factor,
        },
        "is_available": is_available,
        "expires_ts": expires_ts,
        "model_limits": model_limits,
        "model_limits_enabled": model_limits_enabled,
    }


def _build_deepseek_balance(snap: dict[str, Any]) -> dict[str, Any]:
    bal_str = _format_balance_str(snap["effective_remaining"])
    return {
        "is_available": snap["is_available"],
        "balance_infos": [
            {
                "currency": "USD",
                "total_balance": bal_str,
                "granted_balance": "0.00",
                "topped_up_balance": bal_str,
            }
        ],
        "currency": "USD",
        "unit": "OD",
        "balance": snap["effective_remaining"],
        "account_balance_od": snap["account_balance"],
        "effective_remaining_od": snap["effective_remaining"],
        "rate_multiplier": snap["price_factor"],
        "price_factor": snap["price_factor"],
        "group": snap["group_obj"],
        "group_ratio": snap["group_ratio"],
    }


def _build_sub2api_usage(key_info: dict[str, Any], snap: dict[str, Any], metrics: dict[str, dict[str, Any]]) -> dict[str, Any]:
    factor = snap["price_factor"]

    def _enrich_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
        actual = round(float(bucket.get("actual_cost") or 0.0), 8)
        base_cost = round(actual / factor, 8) if factor > 0 else 0.0
        return {
            "requests": int(bucket.get("requests") or 0),
            "input_tokens": int(bucket.get("input_tokens") or 0),
            "output_tokens": int(bucket.get("output_tokens") or 0),
            "cache_read_tokens": int(bucket.get("cache_read_tokens") or 0),
            "cache_creation_tokens": int(bucket.get("cache_creation_tokens") or 0),
            "total_tokens": int(bucket.get("total_tokens") or 0),
            "cost": base_cost,
            "actual_cost": actual,
        }

    return {
        "object": "usage",
        "is_active": snap["is_available"],
        "unit": "USD",
        "currency": "USD",
        "plan_name": snap["group_name"],
        "balance": snap["effective_remaining"],
        "account_balance": snap["account_balance"],
        "remaining": snap["effective_remaining"],
        "used": snap["key_used"],
        "quota_limit": snap["key_quota_limit"],
        "unlimited_quota": snap["key_quota_limit"] is None,
        "rate_multiplier": factor,
        "price_factor": factor,
        "group_rate_multiplier": factor,
        "group": snap["group_obj"],
        "group_ratio": snap["group_ratio"],
        "key": {
            "id": int(key_info["id"]),
            "name": str(key_info.get("name") or ""),
            "smart_adapt": bool(key_info.get("smart_adapt")),
            "quota_limit_od": snap["key_quota_limit"],
            "daily_limit_od": key_info.get("daily_limit_od"),
            "weekly_limit_od": key_info.get("weekly_limit_od"),
            "used_od": snap["key_used"],
            "daily_used_od": round(float(key_info.get("daily_used_od") or 0.0), 8),
            "weekly_used_od": round(float(key_info.get("weekly_used_od") or 0.0), 8),
            "remaining_od": snap["effective_remaining"],
            "expires_at": key_info.get("expires_at"),
        },
        "limits": {
            "quota_limit_od": snap["key_quota_limit"],
            "daily_limit_od": key_info.get("daily_limit_od"),
            "weekly_limit_od": key_info.get("weekly_limit_od"),
            "daily_used_od": round(float(key_info.get("daily_used_od") or 0.0), 8),
            "weekly_used_od": round(float(key_info.get("weekly_used_od") or 0.0), 8),
            "group_daily_limit_od": key_info.get("group_daily_limit_od"),
            "group_weekly_limit_od": key_info.get("group_weekly_limit_od"),
            "group_daily_used_od": round(float(key_info.get("group_daily_used_od") or 0.0), 8),
            "group_weekly_used_od": round(float(key_info.get("group_weekly_used_od") or 0.0), 8),
            "rpm_limit": key_info.get("rpm_limit"),
        },
        "usage": {
            "today": _enrich_bucket(metrics["today"]),
            "total": _enrich_bucket(metrics["total"]),
        },
    }


def _build_newapi_token(key_info: dict[str, Any], snap: dict[str, Any]) -> dict[str, Any]:
    total_available_q = int(round(snap["effective_remaining"] * NEWAPI_QUOTA_PER_UNIT))
    total_used_q = int(round(snap["key_used"] * NEWAPI_QUOTA_PER_UNIT))
    total_granted_q = total_available_q + total_used_q
    return {
        "code": True,
        "message": "ok",
        "data": {
            "object": "token_usage",
            "name": str(key_info.get("name") or ""),
            "total_granted": total_granted_q,
            "total_used": total_used_q,
            "total_available": total_available_q,
            "unlimited_quota": False,
            "model_limits": snap["model_limits"],
            "model_limits_enabled": snap["model_limits_enabled"],
            "expires_at": snap["expires_ts"],
            "quota_per_unit": NEWAPI_QUOTA_PER_UNIT,
            "balance": snap["effective_remaining"],
            "account_balance_od": snap["account_balance"],
            "used_od": snap["key_used"],
            "group": snap["group_name"],
            "group_id": snap["group_id"],
            "rate_multiplier": snap["price_factor"],
            "price_factor": snap["price_factor"],
            "group_ratio": snap["group_ratio"],
        },
    }


def _build_openai_subscription(snap: dict[str, Any]) -> dict[str, Any]:
    return {
        "object": "billing_subscription",
        "has_payment_method": True,
        "soft_limit_usd": snap["effective_total"],
        "hard_limit_usd": snap["effective_total"],
        "system_hard_limit_usd": snap["effective_total"],
        "access_until": snap["expires_ts"],
        "account_balance_usd": snap["account_balance"],
        "remaining_usd": snap["effective_remaining"],
        "rate_multiplier": snap["price_factor"],
        "price_factor": snap["price_factor"],
        "group": snap["group_obj"],
        "group_ratio": snap["group_ratio"],
    }


def _build_openai_usage(snap: dict[str, Any]) -> dict[str, Any]:
    return {
        "object": "list",
        "total_usage": round(snap["key_used"] * 100.0, 6),
        "daily_costs": [],
        "used_od": snap["key_used"],
        "remaining_od": snap["effective_remaining"],
        "account_balance_od": snap["account_balance"],
        "rate_multiplier": snap["price_factor"],
        "price_factor": snap["price_factor"],
        "group": snap["group_obj"],
        "group_ratio": snap["group_ratio"],
    }


def _build_openai_credit_grants(snap: dict[str, Any]) -> dict[str, Any]:
    return {
        "object": "credit_summary",
        "total_granted": snap["effective_total"],
        "total_used": snap["key_used"],
        "total_available": snap["effective_remaining"],
        "effective_at": 0,
        "expires_at": snap["expires_ts"],
        "rate_multiplier": snap["price_factor"],
        "price_factor": snap["price_factor"],
        "group": snap["group_obj"],
        "group_ratio": snap["group_ratio"],
    }


async def handle_billing_request(
    request: Request,
    kind: str,
    *,
    settings: dict[str, Any],
) -> Response:
    method = request.method.upper()
    if method == "OPTIONS":
        requested = request.headers.get("access-control-request-headers") or (
            "Authorization, Content-Type, x-api-key, api-key"
        )
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, OPTIONS",
                "Access-Control-Allow-Headers": requested,
                "Access-Control-Max-Age": "600",
            },
        )
    if method != "GET":
        return JSONResponse(
            status_code=405,
            content={"error": {"message": "该余额查询端点仅支持 GET 请求", "type": "invalid_request_error", "code": "method_not_allowed"}},
            headers={"Allow": "GET, OPTIONS", "Cache-Control": "no-store"},
        )

    raw_key = router.extract_api_key(request.headers, request.query_params, allow_query=False)
    client_ip = router.extract_client_ip(request.headers, request.client.host if request.client else "")
    try:
        key_info = await asyncio.to_thread(
            router.authenticate_gateway_key, raw_key, client_ip=client_ip, settings=settings,
        )
    except router.GatewayError as exc:
        headers = {"Cache-Control": "no-store"}
        retry_after = getattr(exc, "retry_after", 0)
        if retry_after:
            headers["Retry-After"] = str(max(1, int(retry_after)))
        if kind == "newapi_token":
            return JSONResponse(
                status_code=exc.status_code,
                content={"code": False, "message": exc.message, "error": {"message": exc.message, "code": exc.code}},
                headers=headers,
            )
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"message": exc.message, "type": "authentication_error" if exc.status_code == 401 else "permission_error", "code": exc.code}},
            headers=headers,
        )

    snap = _snapshot(key_info)
    if kind == "deepseek_balance":
        payload = _build_deepseek_balance(snap)
    elif kind == "sub2api_usage":
        metrics = await asyncio.to_thread(gateway_db.get_key_usage_metrics, key_info["id"])
        payload = _build_sub2api_usage(key_info, snap, metrics)
    elif kind == "newapi_token":
        payload = _build_newapi_token(key_info, snap)
    elif kind == "openai_subscription":
        payload = _build_openai_subscription(snap)
    elif kind == "openai_usage":
        payload = _build_openai_usage(snap)
    else:
        payload = _build_openai_credit_grants(snap)

    return JSONResponse(payload, headers={"Cache-Control": "no-store"})
