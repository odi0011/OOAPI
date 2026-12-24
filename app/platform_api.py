"""平台工程化 API 路由：个人中心、统一审计日志、OD币兑换码、账户计费规则、分组统一计价与 Key 首选价。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from . import auth, chat, db, gateway_db, gateway_router, platform_db, pricing

router = APIRouter()


def _req_ip(request: Request) -> str:
    return gateway_router.extract_client_ip(
        request.headers, request.client.host if request.client else ""
    )


def _require_superadmin(user: dict[str, Any] = Depends(auth.get_current_user)) -> dict[str, Any]:
    if user.get("role") != "superadmin":
        raise HTTPException(status_code=403, detail="仅超级管理员可执行此操作")
    return user


# ---------------------------------------------------------------------------
# 个人中心汇总
# ---------------------------------------------------------------------------


@router.get("/api/me/summary")
def api_me_summary(
    request: Request,
    user: dict[str, Any] = Depends(auth.get_current_user),
) -> dict[str, Any]:
    is_admin = user["role"] == "superadmin"
    uid = user["id"]
    groups = gateway_db.list_groups(user_id=uid, is_superadmin=is_admin)
    totals = platform_db.user_totals(uid)
    gw = db.load_settings().get("gateway") or {}
    return {
        "user": user,
        **totals,
        "groups": groups,
        "permissions_meta": auth.PERMISSION_META,
        "currency_name": gw.get("currency_name") or "OD币",
        "gateway": {
            "enabled": bool(gw.get("enabled", True)),
            "api_prefix": gw.get("api_prefix") or "/v1",
            "public_base_url": gw.get("public_base_url") or "",
        },
    }


# ---------------------------------------------------------------------------
# 统一审计日志（个人 / 超管全局）
# ---------------------------------------------------------------------------


@router.get("/api/logs/facets")
def log_facets(global_view: bool = False, user: dict = Depends(auth.get_current_user)):
    if global_view and user["role"] != "superadmin":
        raise HTTPException(403, "无权读取全局日志")
    data = gateway_db.usage_facets(None if global_view else user["id"])
    settings = db.load_settings()
    data["model_icons"] = settings.get("model_icons") or {}
    data["client_icons"] = settings.get("client_icons") or {}
    return data


@router.get("/api/logs/today")
def log_today_usage(global_view: bool = False, user: dict = Depends(auth.get_current_user)):
    if global_view and user["role"] != "superadmin":
        raise HTTPException(403, "无权读取全局日志")
    return gateway_db.today_usage_summary(None if global_view else user["id"])


def _log_filters(request: Request):
    return {k[2:]: v for k,v in request.query_params.items() if k.startswith("f_")}


@router.get("/api/logs/my")
def api_my_logs(
    request: Request,
    category: str = Query(default="all"),
    q: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=500),
    user: dict[str, Any] = Depends(auth.get_current_user),
) -> dict[str, Any]:
    is_admin = user["role"] == "superadmin"
    cat = None if category in ("", "all") else category
    audit_items = (
        []
        if cat == "usage"
        else platform_db.list_audit_logs(
            user_id=user["id"], category=cat, q=q, limit=limit, is_superadmin=is_admin
        )
    )
    usage_items = (
        gateway_db.list_usage_logs(filters=_log_filters(request), user_id=user["id"], limit=limit, is_superadmin=is_admin)
        if cat in (None, "usage")
        else []
    )
    settings = db.load_settings()
    return {
        "audit_logs": audit_items,
        "usage_logs": usage_items,
        "model_icons": settings.get("model_icons") or {},
        "client_icons": settings.get("client_icons") or {},
    }


@router.get("/api/admin/logs/{log_id}/trace")
def test_trace(log_id: int, user: dict = Depends(_require_superadmin)):
    from . import trace_store
    from fastapi.responses import JSONResponse
    return JSONResponse({"trace":trace_store.read_admin(log_id)}, headers={"Cache-Control":"no-store"})


@router.get("/api/admin/logs")
def api_admin_logs(
    request: Request,
    category: str = Query(default="all"),
    user_id: int | None = Query(default=None),
    q: str = Query(default=""),
    limit: int = Query(default=150, ge=1, le=500),
    _admin: dict[str, Any] = Depends(_require_superadmin),
) -> dict[str, Any]:
    cat = None if category in ("", "all") else category
    audit_items = (
        []
        if cat == "usage"
        else platform_db.list_audit_logs(
            user_id=user_id, category=cat, q=q, limit=limit, is_superadmin=True
        )
    )
    usage_items = (
        gateway_db.list_usage_logs(filters=_log_filters(request), user_id=user_id, limit=limit, is_superadmin=True)
        if cat in (None, "usage")
        else []
    )
    settings = db.load_settings()
    return {
        "audit_logs": audit_items,
        "usage_logs": usage_items,
        "model_icons": settings.get("model_icons") or {},
        "client_icons": settings.get("client_icons") or {},
    }


# ---------------------------------------------------------------------------
# OD币兑换码模块（用户兑换 + 超管管理）
# ---------------------------------------------------------------------------


@router.post("/api/redeem")
def api_redeem_code(
    request: Request,
    body: dict[str, Any] = Body(...),
    user: dict[str, Any] = Depends(auth.get_current_user),
) -> dict[str, Any]:
    auth.limit_attempts(request, 'redeem', str(user['id']))
    try:
        res = platform_db.redeem_code_for_user(
            str(body.get("code") or ""),
            user_id=user["id"],
            username=user["username"],
            ip=_req_ip(request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return res


@router.get("/api/redeem/my-logs")
def api_my_redeem_logs(
    limit: int = Query(default=100, ge=1, le=500),
    user: dict[str, Any] = Depends(auth.get_current_user),
) -> dict[str, Any]:
    return {
        "balance_od": platform_db.get_user_balance(user["id"]),
        "logs": platform_db.list_redeem_logs(user_id=user["id"], limit=limit),
    }


@router.get("/api/admin/redeem-codes")
def api_admin_list_redeem_codes(
    _admin: dict[str, Any] = Depends(_require_superadmin),
) -> dict[str, Any]:
    return {
        "codes": platform_db.list_redeem_codes(),
        "logs": platform_db.list_redeem_logs(limit=100),
    }


@router.post("/api/admin/redeem-codes")
def api_admin_create_redeem_codes(
    request: Request,
    body: dict[str, Any] = Body(...),
    admin: dict[str, Any] = Depends(_require_superadmin),
) -> dict[str, Any]:
    try:
        created = platform_db.create_redeem_codes(
            body, created_by=admin["id"], creator_name=admin["username"], ip=_req_ip(request)
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"codes": created}


@router.patch("/api/admin/redeem-codes/{code_id}")
def api_admin_update_redeem_code(
    request: Request,
    code_id: int,
    body: dict[str, Any] = Body(...),
    admin: dict[str, Any] = Depends(_require_superadmin),
) -> dict[str, Any]:
    updated = platform_db.update_redeem_code(code_id, body)
    if not updated:
        raise HTTPException(status_code=404, detail="兑换码不存在")
    platform_db.log_audit(
        user_id=admin["id"],
        username=admin["username"],
        category="mutate",
        action="redeem_code_update",
        target_type="redeem_code",
        target_id=code_id,
        summary=f"修改兑换码 #{code_id}（启用={updated['enabled']}）",
        ip=_req_ip(request),
    )
    return {"code": updated}


@router.delete("/api/admin/redeem-codes/{code_id}")
def api_admin_delete_redeem_code(
    request: Request,
    code_id: int,
    admin: dict[str, Any] = Depends(_require_superadmin),
) -> dict[str, Any]:
    with db.db() as conn:
        previous = conn.execute("SELECT name FROM redeem_codes WHERE id=?", (code_id,)).fetchone()
    if not platform_db.delete_redeem_code(code_id):
        raise HTTPException(status_code=404, detail="兑换码不存在")
    platform_db.log_audit(
        user_id=admin["id"],
        username=admin["username"],
        category="mutate",
        action="redeem_code_delete",target_name=previous[0] if previous else "",
        target_type="redeem_code",
        target_id=code_id,
        summary=f"删除兑换码 #{code_id}",
        ip=_req_ip(request),
    )
    return {"ok": True}


# ---------------------------------------------------------------------------
# 超管手动调账用户余额
# ---------------------------------------------------------------------------


@router.post("/api/admin/users/{user_id}/balance")
def api_admin_adjust_balance(
    request: Request,
    user_id: int,
    body: dict[str, Any] = Body(...),
    admin: dict[str, Any] = Depends(_require_superadmin),
) -> dict[str, Any]:
    try:
        res = platform_db.adjust_user_balance(
            user_id,
            float(body.get("delta_od") or 0),
            operator_id=admin["id"],
            operator_name=admin["username"],
            reason=str(body.get("reason") or "").strip()[:120],
            ip=_req_ip(request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return res


# ---------------------------------------------------------------------------
# 账户级计费规则（成本计费 / 普通计费 + 逐模型成本/销售价预览）
# ---------------------------------------------------------------------------


def _build_account_pricing_preview(account_id: int, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    cmap = pricing._account_cached_models_map(account_id)
    if not cmap:
        try:
            models = chat.fetch_models_for_account(account_id, force=False)
            cmap = {str(m["id"]): m for m in models if isinstance(m, dict) and m.get("id")}
        except Exception:
            cmap = {}
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for mid, meta in cmap.items():
        seen.add(mid)
        mult = meta.get("multiplier") if isinstance(meta, dict) else None
        q = pricing.compute_account_model_pricing(account_id, mid, billing=cfg, credit_multiplier=mult)
        rows.append({**q, "name": str((meta or {}).get("name") or mid)})
    for mid in (cfg.get("model_overrides") or {}).keys():
        if mid not in seen:
            q = pricing.compute_account_model_pricing(account_id, mid, billing=cfg)
            rows.append({**q, "name": mid})
    return rows


@router.get("/api/accounts/{account_id}/billing")
def api_get_account_billing(
    account_id: int,
    _admin: dict[str, Any] = Depends(_require_superadmin),
) -> dict[str, Any]:
    cfg = platform_db.get_account_billing(account_id)
    return {"billing": cfg, "preview": _build_account_pricing_preview(account_id, cfg)}


@router.post("/api/accounts/{account_id}/billing/preview")
def api_preview_account_billing(
    account_id: int,
    body: dict[str, Any] = Body(...),
    _admin: dict[str, Any] = Depends(_require_superadmin),
) -> dict[str, Any]:
    try:
        cfg = platform_db.normalize_account_billing(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"billing": cfg, "preview": _build_account_pricing_preview(account_id, cfg)}


@router.put("/api/accounts/{account_id}/billing")
def api_save_account_billing(
    request: Request,
    account_id: int,
    body: dict[str, Any] = Body(...),
    admin: dict[str, Any] = Depends(_require_superadmin),
) -> dict[str, Any]:
    try:
        saved = platform_db.save_account_billing(account_id, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    platform_db.log_audit(
        user_id=admin["id"],
        username=admin["username"],
        category="mutate",
        action="account_billing_update",
        target_type="account",
        target_id=account_id,
        summary=f"更新账户 #{account_id} 计费规则（模式={saved['mode']}，成本={saved['account_cost_od']}，初始积分={saved['initial_credits']}）",
        ip=_req_ip(request),
    )
    return {"billing": saved, "preview": _build_account_pricing_preview(account_id, saved)}


# ---------------------------------------------------------------------------
# 分组模型计价视图、统一计价与 Key 级首选价
# ---------------------------------------------------------------------------


@router.get("/api/groups/{group_id}/model-pricing")
def api_group_model_pricing(
    group_id: int,
    warm: bool = False,
    key_id: int | None = Query(default=None),
    user: dict[str, Any] = Depends(auth.require_permission("keys:manage")),
) -> dict[str, Any]:
    is_admin = user["role"] == "superadmin"
    if not gateway_db.user_can_access_group(group_id, user["id"], is_admin):
        raise HTTPException(status_code=403, detail="无权访问该分组")
    key_prefs = {}
    if key_id is not None:
        keys = gateway_db.list_gateway_keys(user_id=None if is_admin else user["id"])
        hit = next((k for k in keys if int(k["id"]) == int(key_id) and int(k["group_id"]) == int(group_id)), None)
        if not hit:
            raise HTTPException(404, "Key 不存在或不属于当前分组")
        key_prefs = hit.get("model_price_prefs") or {}
    if warm or key_id is not None:
        from concurrent.futures import ThreadPoolExecutor
        group = gateway_db.get_group(group_id) or {}
        missing = []
        for m in group.get("members", []):
            if not m["enabled"]:
                continue
            aid = m["account_id"]
            if m["app"] == db.OPENAI_APP:
                if db.official_keys_enabled() and not pricing.official_catalog_fresh(aid):
                    missing.append(aid)
            elif not m.get("model_routes") and chat.cached_model_ids(aid) is None:
                missing.append(aid)
        # Bound cold starts even for large pools.
        if len(missing) > 8:
            ids = set(missing)
            reps = {}
            for member in group["members"]:
                if member["account_id"] in ids:
                    reps.setdefault(member["app"], member["account_id"])
            missing = list(reps.values())[:8]
        if missing:
            with ThreadPoolExecutor(max_workers=4) as pool:
                jobs = [pool.submit(chat.fetch_models_for_account, aid) for aid in missing]
                for job in jobs:
                    job.exception()  # Keep the available models if one provider fails.
    if key_id is not None or not is_admin or warm:
        from . import route_modes
        models = route_modes.preview(group_id, key_prefs, hit.get("allowed_models") if key_id is not None else None,
                                     with_routes=key_id is not None)
        return {"group_id":group_id, "models":models}
    models = pricing.compute_group_model_catalog(
        group_id, is_superadmin=is_admin, key_prefs=key_prefs
    )
    return {"group_id": group_id, "models": models}


@router.post("/api/admin/groups/{group_id}/unified-price/preview")
def api_preview_group_unified_price(
    group_id: int,
    body: dict[str, Any] = Body(...),
    _admin: dict[str, Any] = Depends(_require_superadmin),
) -> dict[str, Any]:
    mid = str(body.get("model_id") or "").strip()
    if not mid:
        raise HTTPException(status_code=400, detail="请指定模型 ID")
    try:
        markup = float(body.get("target_markup_pct") if body.get("target_markup_pct") is not None else 20.0)
        if not 0 <= markup <= 1000:
            raise ValueError
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="目标加价率应在 0–1000 之间") from None
    try:
        return pricing.compute_optimal_unified_price(group_id, mid, target_markup_pct=markup)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.put("/api/admin/groups/{group_id}/unified-price/{model_id:path}")
def api_upsert_group_unified_price(
    request: Request,
    group_id: int,
    model_id: str,
    body: dict[str, Any] = Body(...),
    admin: dict[str, Any] = Depends(_require_superadmin),
) -> dict[str, Any]:
    try:
        if body.get("auto_compute"):
            calc = pricing.compute_optimal_unified_price(
                group_id, model_id, target_markup_pct=float(body.get("target_markup_pct") or 20.0)
            )
            payload = {**calc, "enabled": bool(body.get("enabled", True)), "auto_computed": True}
        else:
            payload = body
        item = platform_db.upsert_group_unified_price(group_id, model_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    platform_db.log_audit(
        user_id=admin["id"],
        username=admin["username"],
        category="mutate",
        action="group_unified_price",
        target_type="group",
        target_id=f"{group_id}:{model_id}",
        summary=f"设置分组 #{group_id} 模型 {model_id} 统一计价（输入 {item['sale_input_per_m']} / 输出 {item['sale_output_per_m']} OD币/1M）",
        ip=_req_ip(request),
    )
    return {"item": item}


@router.delete("/api/admin/groups/{group_id}/unified-price/{model_id:path}")
def api_delete_group_unified_price(
    request: Request,
    group_id: int,
    model_id: str,
    admin: dict[str, Any] = Depends(_require_superadmin),
) -> dict[str, Any]:
    platform_db.delete_group_unified_price(group_id, model_id)
    platform_db.log_audit(
        user_id=admin["id"],
        username=admin["username"],
        category="mutate",
        action="group_unified_price_delete",
        target_type="group",
        target_id=f"{group_id}:{model_id}",
        summary=f"取消分组 #{group_id} 模型 {model_id} 统一计价",
        ip=_req_ip(request),
    )
    return {"ok": True}


@router.put("/api/my/keys/{key_id}/price-prefs")
def api_update_key_price_prefs(
    request: Request,
    key_id: int,
    body: dict[str, Any] = Body(...),
    user: dict[str, Any] = Depends(auth.require_permission("keys:manage")),
) -> dict[str, Any]:
    is_admin = user["role"] == "superadmin"
    uid = None if is_admin else user["id"]
    keys = gateway_db.list_gateway_keys(user_id=uid)
    target = next((k for k in keys if int(k["id"]) == int(key_id)), None)
    if not target:
        raise HTTPException(status_code=404, detail="API Key 不存在或无权修改")
    cleaned = body.get("model_price_prefs")
    if not isinstance(cleaned, dict) or any(not k.strip() or len(k)>160 or v not in gateway_db.ROUTE_MODES
                                            for k,v in cleaned.items()):
        raise HTTPException(400, "请选择有效的模型路线")
    updated = gateway_db.update_gateway_key(key_id, {"model_price_prefs": cleaned}, user_id=uid)
    platform_db.log_audit(
        user_id=user["id"],
        username=user["username"],
        category="mutate",
        action="key_price_prefs_update",
        target_type="gateway_key",
        target_id=key_id,
        summary=f"更新 API Key #{key_id} 的模型路线（{len(cleaned)} 项）",
        ip=_req_ip(request),
    )
    return {"key": updated}


from . import key_test as _key_test  # noqa: E402

router.include_router(_key_test.router)
from . import oauth as _oauth  # noqa: E402

router.include_router(_oauth.router)
