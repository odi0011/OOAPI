"""Rank eligible native routes without publishing upstream account identities."""
from datetime import timedelta
from functools import lru_cache
import math
import time

from . import flash_variant as fv
from . import db, gateway_db, gateway_router, pricing

LABELS = dict(balanced="综合推荐", cache="缓存优先", price="价格优先",
              speed="速度优先", stable="稳定优先")


def samples(group_id):
    return _samples(str(db.DB_PATH), group_id, int(time.time() // 60))


@lru_cache(maxsize=32)
def _samples(database, group_id, minute):
    start = (db.now_cn() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    with db.db() as conn:
        rows = conn.execute("""SELECT account_id, model, native_model, COUNT(*) n,
            SUM(CASE WHEN status_code BETWEEN 200 AND 299 THEN 1 ELSE 0 END) ok,
            AVG(CASE WHEN status_code BETWEEN 200 AND 299
                THEN COALESCE(NULLIF(ttft_ms,0), NULLIF(latency_ms,0)) END) ms,
            SUM(cache_read_tokens) hits, SUM(prompt_tokens) tokens
            FROM gateway_usage_logs WHERE group_id=? AND created_at>=?
            AND account_id IS NOT NULL AND status_code!=499
            GROUP BY account_id, model, native_model""", (group_id, start))
        return {(r["account_id"], r["model"], r["native_model"] or r["model"]): dict(
            hit=min(1, r["hits"]/r["tokens"]) if r["tokens"] else None,
            ms=r["ms"], success=r["ok"]/r["n"], n=r["n"]) for r in rows}


def composite_price(sale):
    if not isinstance(sale, dict):
        return 0.0
    def rate(field):
        value = sale.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0.0
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else 0.0
    return round(rate("input_per_m") * 0.7 + rate("output_per_m") * 0.3, 9)


def rank(mode, stats, price):
    hit, ms, success = (stats.get(k) for k in ("hit","ms","success"))
    try:
        price = float(price)
    except (TypeError, ValueError):
        price = 0.0
    if not math.isfinite(price) or price < 0:
        price = 0.0
    # Shrink sparse samples toward neutral priors for stability and balanced scoring.
    n = stats.get("n", 0)
    stable = ((success or 0)*n + 4) / (n + 5)
    speed = 1/(1+ms/2000) if ms else .5
    balanced = .4*stable + .25*speed + .2/(1+price) + .15*(hit if hit is not None else .5)
    if mode == "price":
        return (price,)
    if mode == "speed":
        return (ms is None, ms or 0)
    if mode == "cache":
        return (hit is None, -(hit or 0))
    if mode == "stable":
        return (-stable,)
    return (-balanced,)


def preview(group_id, prefs, allowed, *, with_routes):
    group = gateway_db.get_group(group_id)
    if not group or not group["enabled"]:
        return []
    requested = allowed
    include_alias = fv.available(group) and gateway_router.model_matches_rules(fv.ALIAS, requested)
    if include_alias and allowed:
        allowed = [*allowed, fv.BASE]
    stats = samples(group_id) if with_routes else {}
    models = {}
    markets = {}
    known_catalog_ids: set[str] = set()
    enabled_members = [m for m in group["members"] if m["enabled"]]
    if not enabled_members:
        return []
    for m in enabled_members:
        aid = m["account_id"]
        catalog = pricing.member_catalog(m)
        for mid, meta in catalog.items():
            known_catalog_ids.add(mid)
            if not all(gateway_router.model_matches_rules(mid, rules)
                       for rules in (allowed, group.get("allowed_models"))):
                continue
            row = models.setdefault(mid, dict(model_id=mid, name=mid, icon_app=m["app"], routes={}))
            if not with_routes:
                continue
            row["unified"] = True
            if meta.get("kind")=="image":
                row["unit_price_od"]=pricing.tariff(mid,group.get("price_factor",1),image=True)["unit_price_od"]
                continue
            if mid not in markets:
                markets[mid] = pricing.resolve_model_price(mid)
            for variant in meta.get("_variants") or [meta]:
                native = variant["_native"]
                if native in m.get("_holds", {}):
                    continue
                market = markets.get(mid)
                if m['app'] == 'openai':
                    market = pricing.official_market_price(native, mid, {})
                    if market is None:
                        continue
                sample = stats.get((aid, mid, native), {})
                sale=pricing.tariff(mid,group.get("price_factor",1),market=market)["sale"]
                price=composite_price(sale)
                for mode in LABELS:
                    score = rank(mode, sample, price) + (price,)
                    best = row["routes"].get(mode)
                    if not best or score < best[0]:
                        row["routes"][mode] = (score, dict(sale=sale, **sample))
    # Legacy route editors intentionally show configured IDs before a directory is warm.
    # An official-only group cannot infer entitlements from a key preference or a price row.
    enabled_apps = {m["app"] for m in enabled_members}
    configured_ids = set(group["allowed_models"])
    if not known_catalog_ids:
        configured_ids |= set(prefs)
    if enabled_apps != {"openai"}:
        for mid in configured_ids:
            if "*" not in mid and all(gateway_router.model_matches_rules(mid, r)
                                       for r in (allowed, group["allowed_models"])):
                models.setdefault(mid, dict(model_id=mid, name=mid, routes={}))
    for row in models.values():
        row["routes"] = {key:value[1] for key,value in row["routes"].items()}
    models.pop(fv.ALIAS, None)
    if include_alias and fv.BASE in known_catalog_ids and fv.BASE in models:
        models[fv.ALIAS] = dict(models[fv.BASE], model_id=fv.ALIAS, name=fv.ALIAS)
    if not gateway_router.model_matches_rules(fv.BASE, requested):
        models.pop(fv.BASE, None)
    return sorted(models.values(), key=lambda r:r["model_id"].lower())
