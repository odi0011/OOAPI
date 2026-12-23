"""官方模型价格同步引擎与高精度 OD币（1 OD币 = 1 USD）计费模块。"""

from __future__ import annotations

import math
import re
import time
from decimal import Decimal
from typing import Any

import httpx

import json
from . import official_rates, db, dot_bridge, gateway_db, model_registry as registry, platform_db

LITELLM_PRICING_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"

_ONE_MILLION = Decimal("1000000")


def _to_per_m(per_token: Any) -> float:
    if per_token is None or per_token == "" or isinstance(per_token, bool):
        return 0.0
    try:
        val = Decimal(str(per_token)) * _ONE_MILLION
    except Exception:
        return 0.0
    if val < 0 or val > Decimal("1000000"):
        return 0.0
    return float(val.quantize(Decimal("0.000001")))


def _fetch_litellm(proxy: str | None = None) -> list[dict[str, Any]]:
    with httpx.Client(timeout=30.0, follow_redirects=True, proxy=proxy or None) as client:
        resp = client.get(LITELLM_PRICING_URL, headers={"User-Agent": "ODAI/1.0"})
        resp.raise_for_status()
        raw = resp.json()
    if not isinstance(raw, dict):
        return []
    rows: list[dict[str, Any]] = []
    for model_id, info in raw.items():
        if model_id == "sample_spec" or not isinstance(info, dict):
            continue
        mode = str(info.get("mode") or "chat").lower()
        if mode not in ("chat", "completion", "responses", ""):
            continue
        inp = _to_per_m(info.get("input_cost_per_token"))
        out = _to_per_m(info.get("output_cost_per_token"))
        if inp == 0.0 and out == 0.0:
            continue
        rows.append(
            {
                "model_id": str(model_id).strip(),
                "provider": str(info.get("litellm_provider") or "").strip(),
                "input_per_m": inp,
                "output_per_m": out,
                "cache_read_per_m": _to_per_m(info.get("cache_read_input_token_cost",info.get("input_cost_per_token"))),
                "cache_write_per_m": _to_per_m(info.get("cache_creation_input_token_cost")),
                "context_window": int(info.get("max_input_tokens") or info.get("max_tokens") or 0),
                "max_output": int(info.get("max_output_tokens") or 0),
                "source": "litellm",
            }
        )
    return rows


def _fetch_openrouter(proxy: str | None = None) -> list[dict[str, Any]]:
    with httpx.Client(timeout=30.0, follow_redirects=True, proxy=proxy or None) as client:
        resp = client.get(OPENROUTER_MODELS_URL, headers={"User-Agent": "ODAI/1.0"})
        resp.raise_for_status()
        payload = resp.json()
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
        if not mid or not pricing:
            continue
        inp = _to_per_m(pricing.get("prompt"))
        out = _to_per_m(pricing.get("completion"))
        if inp == 0.0 and out == 0.0:
            continue
        provider = mid.split("/", 1)[0] if "/" in mid else "openrouter"
        top_provider = item.get("top_provider") if isinstance(item.get("top_provider"), dict) else {}
        row = {
            "model_id": mid,
            "provider": provider,
            "input_per_m": inp,
            "output_per_m": out,
            "cache_read_per_m": _to_per_m(pricing.get("input_cache_read",pricing.get("prompt"))),
            "cache_write_per_m": _to_per_m(pricing.get("input_cache_write")),
            "context_window": int(item.get("context_length") or 0),
            "max_output": int(top_provider.get("max_completion_tokens") or 0),
            "source": "openrouter",
        }
        rows.append(row)
        seen.add(mid)
        if "/" in mid:
            bare = mid.split("/", 1)[1]
            if bare and ":" not in bare and bare not in seen:
                rows.append({**row, "model_id": bare})
                seen.add(bare)
    return rows


def sync_official_prices(source: str | None = None) -> dict[str, Any]:
    """从官方数据源同步模型价格（OD币/1M tokens，1 OD币 = 1 USD），保留超管手动覆盖项。"""
    settings = db.load_settings()
    gw = settings.get("gateway") or {}
    chosen = (source or gw.get("price_sync_source") or "litellm").strip().lower()
    if chosen not in ("litellm", "openrouter", "both"):
        raise ValueError("官方定价同步源只能是 litellm、openrouter 或 both")
    proxy = (settings.get("international_proxy") or settings.get("default_proxy") or "").splitlines()
    proxy_url = next((p.strip() for p in proxy if p.strip()), None)

    merged: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    if chosen in ("litellm", "both"):
        try:
            for row in _fetch_litellm(proxy_url):
                merged[row["model_id"]] = row
        except Exception as exc:
            errors.append(f"LiteLLM: {type(exc).__name__}")
    if chosen in ("openrouter", "both"):
        try:
            for row in _fetch_openrouter(proxy_url):
                merged.setdefault(row["model_id"], row)
        except Exception as exc:
            errors.append(f"OpenRouter: {type(exc).__name__}")

    if not merged:
        raise RuntimeError(f"同步官方模型定价失败（{'; '.join(errors) or '无可用数据'}）")

    normalized = {}
    for native, row in merged.items():
        # Explicit crosswalks for provider-specific price feeds only.
        if native.lower().endswith((':free','-free')):
            continue
        mid = {
            'dashscope/qwen3.8-max': 'qwen3.8-max',
            'moonshot/kimi-k3.1-pro-highspeed': 'kimi-k3.1-pro-highspeed',
            'tencent/hy4-flash': 'hy4flash', 'tencent/hy4': 'hy4std',
            'deepseek/deepseek-chat-v3-0324': 'deepseek-v3-0324',
            'deepseek-chat-v3-0324': 'deepseek-v3-0324',
        }.get(native,registry.canonical(native))
        if mid not in normalized or mid == native:
            normalized[mid] = {**row, 'model_id': mid, 'provider': registry.vendor(mid) or row['provider']}
    for mid in official_rates.BASE:
        normalized[mid] = {**normalized.get(mid,{}), **official_rates.official(mid)}
    result = gateway_db.bulk_upsert_official_prices(list(normalized.values()))
    gw["last_price_sync_at"] = db.now_str()
    gw["last_price_sync_count"] = result["synced"]
    settings["gateway"] = gw
    db.save_settings(settings)
    return {
        "source": chosen,
        "synced": result["synced"],
        "skipped_overrides": result["skipped_overrides"],
        "synced_at": gw["last_price_sync_at"],
        "warnings": errors,
    }


def resolve_model_price(model_id: str, timestamp=None) -> dict[str, Any]:
    """Never infer a price by dropping an unknown version or namespace."""
    raw = registry.canonical(model_id or '')
    for cand in dict.fromkeys((raw,raw.lower())):
        row = gateway_db.get_model_price_row(cand)
        if row:
            return official_rates.current(row,timestamp)
    if raw in official_rates.BASE:
        return official_rates.official(raw,timestamp)

    gw = (db.load_settings().get("gateway") or {})
    return {
        "model_id": raw,
        "provider": "fallback",
        "input_per_m": float(gw.get("fallback_input_per_m", 1.0)),
        "output_per_m": float(gw.get("fallback_output_per_m", 3.0)),
        "cache_read_per_m": 0.0,
        "cache_write_per_m": 0.0,
        "source": "fallback",
        "is_override": False,
    }


def _dec(v: Any, default: str = "0") -> Decimal:
    if v is None or v == "" or isinstance(v, bool):
        return Decimal(default)
    try:
        d = Decimal(str(v))
        return d if d.is_finite() else Decimal(default)
    except Exception:
        return Decimal(default)


def _r6(d: Decimal) -> float:
    return float(d.quantize(Decimal("0.000001")))


def _r8(d: Decimal) -> float:
    return float(d.quantize(Decimal("0.00000001")))


def _composite(price: dict[str, Any]) -> float:
    inp = _dec(price.get("input_per_m"))
    out = _dec(price.get("output_per_m"))
    return _r6(inp * Decimal("0.7") + out * Decimal("0.3"))


def _calc_tokens_od(
    rates: dict[str, Any],
    *,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> Decimal:
    # The gateway normalizes prompt tokens to include cache reads and writes.
    input_rate = _dec(rates.get('input_per_m'))
    prompt_total = max(0, int(prompt_tokens))
    cached = min(max(0, int(cache_read_tokens)), prompt_total)
    written = min(max(0, int(cache_write_tokens)), max(0, prompt_total - cached))
    write_rate = _dec(rates.get("cache_write_per_m"))
    # A configured cache-write price replaces the normal input price for those
    # tokens; without one, keep charging them as ordinary input tokens.
    billed_input = prompt_total - cached - (written if write_rate > 0 else 0)
    in_cost = Decimal(max(0, billed_input)) * input_rate / _ONE_MILLION
    out_cost = Decimal(max(0, int(completion_tokens))) * _dec(rates.get("output_per_m")) / _ONE_MILLION
    cr_cost = Decimal(cached) * _dec(rates.get('cache_read_per_m', input_rate)) / _ONE_MILLION
    cw_cost = Decimal(written) * write_rate / _ONE_MILLION
    return (in_cost + out_cost + cr_cost + cw_cost).quantize(Decimal("0.00000001"))


def calculate_cost_od(
    model_id: str,
    *,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> tuple[float, dict[str, Any]]:
    """高精度计算本次请求消耗的 OD币（1 OD币 = 1 USD）。"""
    price = resolve_model_price(model_id)
    total = _calc_tokens_od(
        price,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
    )
    return float(total), price


def _auto_optimal_sale(
    cost_rates: dict[str, float],
    market_rates: dict[str, Any],
    *,
    markup_pct: Decimal,
    cap_market: bool,
) -> dict[str, float]:
    """根据成本价自动计算最优对外销售价：
    - 至少满足 cost * (1 + markup_pct/100) 回本盈利；
    - 若开启市场参考优化且市场价 > 成本价，则取 min(cost*(1+markup), market*0.95) 且不低于 cost*1.05，
      同时具备低于市场价的最优竞争力且确保不亏本。
    """
    factor = Decimal("1") + max(Decimal("0"), markup_pct) / Decimal("100")
    min_safe = Decimal("1.05")
    out: dict[str, float] = {}
    for field in ("input_per_m", "output_per_m", "cache_read_per_m", "cache_write_per_m"):
        c = max(Decimal("0"), _dec(cost_rates.get(field)))
        target = c * factor
        if cap_market and c > 0:
            m = _dec(market_rates.get(field))
            if m > c * min_safe:
                competitive = m * Decimal("0.95")
                if competitive < target:
                    target = max(c * min_safe, competitive)
        out[field] = _r6(target)
    return out


def compute_account_model_pricing(
    account_id: int,
    model_id: str,
    *,
    billing: dict[str, Any] | None = None,
    credit_multiplier: float | None = None,
    price_at: float | None = None,
    market=None,
) -> dict[str, Any]:
    """计算某账户下某模型的【成本价】与【自动最优销售价】（OD币 / 1M tokens）。"""
    native_id = model_id
    model_id = registry.canonical(model_id)
    cfg = billing if billing is not None else platform_db.get_account_billing(account_id)
    mode = str(cfg.get("mode") or "standard").lower()
    market = market or resolve_model_price(model_id,price_at)
    overrides = cfg.get("model_overrides") if isinstance(cfg.get("model_overrides"), dict) else {}
    ov = overrides.get(model_id) or overrides.get(model_id.lower()) or overrides.get(native_id) or next(
        (v for k, v in overrides.items() if registry.canonical(k) == model_id), {})

    markup_pct = _dec(ov.get("sale_markup_pct", cfg.get("sale_markup_pct", 20.0)), "20")
    cap_market = bool(cfg.get("auto_optimal_cap_market", True))
    unit_credit_cost = Decimal("0")
    eff_mult: float | None = credit_multiplier

    if mode == "cost":
        acct_cost = _dec(cfg.get("account_cost_od", 0))
        init_credits = _dec(cfg.get("initial_credits", 0))
        tokens_per_credit = max(Decimal("1"), _dec(ov.get("tokens_per_credit", cfg.get("tokens_per_credit", 100000)), "100000"))
        out_w = max(Decimal("0"), _dec(ov.get("output_weight", cfg.get("output_weight", 3.0)), "3"))
        cr_w = max(Decimal("0"), _dec(ov.get("cache_read_weight", cfg.get("cache_read_weight", 0.1)), "0.1"))
        cw_w = max(Decimal("0"), _dec(ov.get("cache_write_weight", cfg.get("cache_write_weight", 1.25)), "1.25"))
        if ov.get("credit_multiplier") is not None:
            eff_mult = float(ov["credit_multiplier"])
        mult_dec = _dec(eff_mult if eff_mult is not None else 1.0, "1")

        if acct_cost > 0 and init_credits > 0:
            unit_credit_cost = acct_cost / init_credits
            base_in = (_ONE_MILLION / tokens_per_credit) * mult_dec * unit_credit_cost
            cost_rates = {
                "input_per_m": _r6(_dec(ov["cost_input_per_m"]) if "cost_input_per_m" in ov else base_in),
                "output_per_m": _r6(_dec(ov["cost_output_per_m"]) if "cost_output_per_m" in ov else base_in * out_w),
                "cache_read_per_m": _r6(_dec(ov["cost_cache_read_per_m"]) if "cost_cache_read_per_m" in ov else base_in * cr_w),
                "cache_write_per_m": _r6(_dec(ov["cost_cache_write_per_m"]) if "cost_cache_write_per_m" in ov else base_in * cw_w),
            }
        else:
            # 成本参数未填全时回退标准市场价作为成本基准
            cost_rates = {
                "input_per_m": _r6(_dec(ov.get("cost_input_per_m", market["input_per_m"]))),
                "output_per_m": _r6(_dec(ov.get("cost_output_per_m", market["output_per_m"]))),
                "cache_read_per_m": _r6(_dec(ov.get("cost_cache_read_per_m", market.get("cache_read_per_m", 0)))),
                "cache_write_per_m": _r6(_dec(ov.get("cost_cache_write_per_m", market.get("cache_write_per_m", 0)))),
            }
    else:
        cost_rates = {
            "input_per_m": _r6(_dec(ov.get("cost_input_per_m", market["input_per_m"]))),
            "output_per_m": _r6(_dec(ov.get("cost_output_per_m", market["output_per_m"]))),
            "cache_read_per_m": _r6(_dec(ov.get("cost_cache_read_per_m", market.get("cache_read_per_m", 0)))),
            "cache_write_per_m": _r6(_dec(ov.get("cost_cache_write_per_m", market.get("cache_write_per_m", 0)))),
        }

    auto_sale = _auto_optimal_sale(cost_rates, market, markup_pct=markup_pct, cap_market=cap_market)
    sale_rates = {
        "input_per_m": _r6(_dec(ov["sale_input_per_m"])) if "sale_input_per_m" in ov else auto_sale["input_per_m"],
        "output_per_m": _r6(_dec(ov["sale_output_per_m"])) if "sale_output_per_m" in ov else auto_sale["output_per_m"],
        "cache_read_per_m": _r6(_dec(ov["sale_cache_read_per_m"])) if "sale_cache_read_per_m" in ov else auto_sale["cache_read_per_m"],
        "cache_write_per_m": _r6(_dec(ov["sale_cache_write_per_m"])) if "sale_cache_write_per_m" in ov else auto_sale["cache_write_per_m"],
    }

    comp_cost = _composite(cost_rates)
    comp_sale = _composite(sale_rates)
    margin_pct = round(((comp_sale - comp_cost) / comp_sale * 100.0), 2) if comp_sale > 0 else 0.0
    return {
        "account_id": account_id,
        "model_id": model_id,
        "mode": mode,
        "credit_multiplier": eff_mult,
        "unit_credit_cost_od": _r6(unit_credit_cost),
        "cost": cost_rates,
        "sale": sale_rates,
        "market": {
            "input_per_m": float(market["input_per_m"]),
            "output_per_m": float(market["output_per_m"]),
            "cache_read_per_m": float(market.get("cache_read_per_m") or 0),
            "cache_write_per_m": float(market.get("cache_write_per_m") or 0),
            "source": market.get("source", "fallback"),
            "rate_band": market.get("rate_band"),
            "reference_version": market.get("reference_version"),
        },
        "composite_cost": comp_cost,
        "composite_sale": comp_sale,
        "margin_pct": margin_pct,
    }


def _account_cached_models_map(account_id: int) -> dict[str, dict[str, Any]]:
    from . import chat

    with chat._models_lock:
        cached = chat._models_cache.get(account_id)
    if not cached or time.time() - cached[0] >= chat.MODELS_TTL:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for m in cached[1]:
        if isinstance(m, dict) and m.get("id"):
            out[str(m["id"])] = m
    return out


def official_catalog_fresh(account_id: int) -> bool:
    from . import chat
    return chat.cached_official_catalog(account_id) is not None


def official_member_catalog(member: dict[str, Any]) -> tuple[str, dict[str, dict[str, Any]]] | None:
    """Return the revision and public mapping from the same verified project directory."""
    from . import chat
    aid = member["account_id"]
    snapshot = chat.official_gateway_catalog(aid)
    dots_enabled = member.get("_dots_enabled") is True
    if snapshot is None:
        if not dots_enabled:
            return None
        revision = db.official_credential_revision(aid)
        if revision is None:
            return None
        rows = []
    else:
        revision, rows = snapshot
    native = {r["id"]: r for r in rows if isinstance(r, dict)
              and r.get("_official_openai") is True and isinstance(r.get("id"), str) and r["id"]}
    if dots_enabled:
        native.setdefault(dot_bridge.MODEL, dot_bridge.model_row())
    routes = member.get("model_routes")
    if routes:
        # Registry.catalog treats {} as "use all"; never broaden a disjoint explicit map.
        routes = {public: mid for public, mid in routes.items() if mid in native}
        if not routes:
            return revision, {}
    return revision, registry.catalog(db.OPENAI_APP, list(native.values()), routes)


def official_market_price(native: str, public: str, billing: dict[str, Any]) -> dict[str, Any] | None:
    """Freeze a concrete native tariff, never the generic unknown-model or subscription-credit estimate."""
    if (billing.get('mode') or 'standard') != 'standard':
        return None
    mid = registry.canonical(public)
    overrides = billing.get('model_overrides') or {}
    override = next((v for k, v in overrides.items() if registry.canonical(k).lower() == mid.lower()), {})
    # Match the upstream ID exactly. ODAI aliases here can point to differently priced upstreams.
    market = gateway_db.get_model_price_row(native)
    is_dot = native == dot_bridge.MODEL
    if is_dot and (not market or market.get('source') in (None, '', 'unknown', 'fallback')):
        gw = db.load_settings().get('gateway') or {}
        def _default_rate(field: str, fallback: float) -> float:
            value = gw.get(field, fallback)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                return fallback
            return float(value)
        market = {
            'model_id': dot_bridge.MODEL,
            'source': 'dot_builtin',
            'input_per_m': _default_rate('fallback_input_per_m', 1.0),
            'output_per_m': _default_rate('fallback_output_per_m', 3.0),
            'cache_read_per_m': 0.0,
            'cache_write_per_m': 0.0,
        }
    elif not market or market.get('source') in (None, '', 'unknown', 'fallback'):
        market = {'model_id': native, 'source': 'account_override', 'cache_write_per_m': 0.0}
    else:
        market = dict(market)
    keys = ('input_per_m', 'output_per_m', 'cache_read_per_m')
    for k in keys:
        v = override.get('cost_' + k, market.get(k))
        if type(v) not in (float, int) or not math.isfinite(v) or v < 0:
            return None
        market[k] = v
    # Preserve the per-model quote selected for this attempt through reserve and settlement.
    market['_billing'] = {'mode': 'standard', 'sale_markup_pct': billing.get('sale_markup_pct', 20),
                          'auto_optimal_cap_market': billing.get('auto_optimal_cap_market', True),
                          'model_overrides': {mid: dict(override)}}
    return market


def member_catalog(member: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Project the account catalog onto the group's stable public model IDs."""
    app = member['app']
    routes = member.get('model_routes')
    if app == db.OPENAI_APP:
        official = official_member_catalog(member)
        return official[1] if official is not None else {}
    cached = _account_cached_models_map(member['account_id'])
    if routes and cached and app in db.NEWAPI_FAMILY_APPS and any(x.get('_tokenrouter') for x in cached.values()):
        # A stale bare TokenRouter name must never override an entitled, dated free ID.
        routes = dict(routes)
        for public, native in routes.items():
            if native in cached or not native.startswith('deepseek/'):
                continue
            free = [mid for mid in cached if mid.startswith(native+'-') and mid.endswith('-free')
                    and registry.canonical(mid,app)==registry.canonical(native,app)]
            if len(free)==1:
                routes[public]=free[0]
    return registry.catalog(app, list(cached.values()), routes)


def compute_optimal_unified_price(
    group_id: int,
    model_id: str,
    *,
    target_markup_pct: float = 20.0,
) -> dict[str, Any]:
    """为分组内某模型自动计算统一计价的最优销售价：
    结合各成员账户权重计算加权成本，并确保不低于最高成本成员的 1.05× 回本保护底线。
    """
    model_id = registry.canonical(model_id)
    group = gateway_db.get_group(group_id)
    if not group:
        raise ValueError("分组不存在")
    members = [m for m in group["members"] if m["enabled"]]
    billings = platform_db.list_account_billings()
    quotes: list[tuple[int, dict[str, Any]]] = []
    for m in members:
        aid = int(m["account_id"])
        cmap = member_catalog(m)
        if (cmap or m.get("app") == "openai") and model_id not in cmap and model_id.lower() not in {k.lower() for k in cmap}:
            continue
        meta = cmap.get(model_id) or next((v for k, v in cmap.items() if k.lower() == model_id.lower()), None)
        mult = meta.get("multiplier") if isinstance(meta, dict) else None
        market = None
        if m.get("app") == "openai":
            market = official_market_price(meta["_native"], model_id, billings.get(aid) or {})
            if market is None:
                continue
        q = compute_account_model_pricing(aid, model_id, billing=billings.get(aid), credit_multiplier=mult, market=market)
        quotes.append((max(1, int(m.get("weight") or 100)), q))
    if not quotes:
        raise ValueError('该分组没有支持此模型的可用账户')

    total_w = Decimal(sum(w for w, _ in quotes))
    factor = Decimal("1") + max(Decimal("0"), _dec(target_markup_pct, "20")) / Decimal("100")
    result: dict[str, float] = {}
    weighted_rates: dict[str, float] = {}
    max_rates: dict[str, float] = {}
    for field in ("input_per_m", "output_per_m", "cache_read_per_m", "cache_write_per_m"):
        weighted_cost = sum(Decimal(w) * _dec(q["cost"][field]) for w, q in quotes) / total_w
        max_cost = max(_dec(q["cost"][field]) for _, q in quotes)
        weighted_rates[field] = _r6(weighted_cost)
        max_rates[field] = _r6(max_cost)
        # 既按加权成本加价，又守住最高成本节点的 1.05x 回本底线
        sale = max(weighted_cost * factor, max_cost * Decimal("1.05"))
        result[f"sale_{field}"] = _r6(sale)
    return {
        "group_id": group_id,
        "model_id": model_id,
        "member_count": len(quotes),
        "min_composite_cost": min(q["composite_cost"] for _, q in quotes),
        "max_composite_cost": max(q["composite_cost"] for _, q in quotes),
        "weighted_cost": weighted_rates,
        "max_cost": max_rates,
        **result,
    }


def compute_group_model_catalog(
    group_id: int,
    *,
    is_superadmin: bool = False,
    key_prefs: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """聚合分组内全部可用模型及其多账户计价 / 统一计价视图。
    - 普通用户只能看到销售价、是否统一价、可选销售档位（脱敏）和 Key 首选状态；
    - 超管可看到真实账户名、成本价、毛利率、计费模式。
    """
    from . import gateway_router as router

    group = gateway_db.get_group(group_id)
    if not group:
        return []
    members = [m for m in group["members"] if m["enabled"]]
    allowed = group.get("allowed_models") or []
    billings = platform_db.list_account_billings()
    unified_map = platform_db.list_group_unified_prices(group_id)
    prefs = key_prefs or {}

    # 汇总分组内每个模型被哪些成员支持
    model_members: dict[str, list[tuple[dict[str, Any], dict[str, Any] | None]]] = {}
    for m in members:
        aid = int(m["account_id"])
        cmap = member_catalog(m)
        for mid, meta in cmap.items():
            if not router.model_matches_rules(mid, allowed):
                continue
            model_members.setdefault(mid, []).append((m, meta))
    # 确保已配置统一计价或显式白名单的模型也在目录中可见
    for mid in list(unified_map.keys()) + [x for x in allowed if "*" not in x]:
        if mid not in model_members and router.model_matches_rules(mid, allowed):
            possible = [(m, None) for m in members if m.get('app') != 'openai'
                        and (not m.get('model_routes') or mid.lower() in m['model_routes'])]
            if possible:
                model_members[mid] = possible

    catalog: list[dict[str, Any]] = []
    for mid in sorted(model_members.keys(), key=str.lower):
        pairs = model_members[mid]
        options: list[dict[str, Any]] = []
        icon_app = None
        display_name = mid
        for m, meta in pairs:
            aid = int(m["account_id"])
            if isinstance(meta, dict) and meta.get("name"):
                display_name = str(meta["name"])
            mult = meta.get("multiplier") if isinstance(meta, dict) else None
            market = None
            if m.get("app") == "openai":
                market = official_market_price(meta["_native"], mid, billings.get(aid) or {})
                if market is None:
                    continue
            q = compute_account_model_pricing(aid, mid, billing=billings.get(aid), credit_multiplier=mult, market=market)
            opt: dict[str, Any] = {
                "option_id": aid,
                "sale": q["sale"],
                "composite_sale": q["composite_sale"],
            }
            if is_superadmin:
                opt.update(
                    {
                        "account_id": aid,
                        "account_name": m.get("account_name") or f"#{aid}",
                        "account_app": m.get("account_app") or "",
                        "mode": q["mode"],
                        "credit_multiplier": q["credit_multiplier"],
                        "cost": q["cost"],
                        "composite_cost": q["composite_cost"],
                        "margin_pct": q["margin_pct"],
                    }
                )
            options.append(opt)
            if icon_app is None:
                icon_app = m['app']

        if not options:
            continue
        options.sort(key=lambda x: (x["composite_sale"], x["option_id"]))
        for idx, opt in enumerate(options, start=1):
            opt["label"] = f"通道 {idx}" + ("（最优最低价）" if idx == 1 else "")
            opt["is_optimal"] = idx == 1

        u_row = unified_map.get(mid)
        is_unified = bool(u_row and u_row.get("enabled"))
        if is_unified:
            effective_sale = {
                "input_per_m": u_row["sale_input_per_m"],
                "output_per_m": u_row["sale_output_per_m"],
                "cache_read_per_m": u_row["sale_cache_read_per_m"],
                "cache_write_per_m": u_row["sale_cache_write_per_m"],
            }
            entry: dict[str, Any] = {
                "model_id": mid,
                "name": display_name,
                "unified": True,
                "can_select_price": False,
                "effective_sale": effective_sale,
                "composite_sale": _composite(effective_sale),
                "selected_option_id": None,
                "options": options if is_superadmin else [],
            }
        else:
            pref_aid = prefs.get(mid)
            chosen = next((o for o in options if o["option_id"] == pref_aid), None) if pref_aid else None
            default_opt = chosen or (options[0] if options else None)
            entry = {
                "model_id": mid,
                "name": display_name,
                "unified": False,
                "can_select_price": len(options) > 1,
                "effective_sale": default_opt["sale"] if default_opt else {"input_per_m": 0, "output_per_m": 0, "cache_read_per_m": 0, "cache_write_per_m": 0},
                "composite_sale": default_opt["composite_sale"] if default_opt else 0.0,
                "selected_option_id": chosen["option_id"] if chosen else None,
                "options": options,
            }
        entry["icon_app"] = icon_app
        catalog.append(entry)
    return catalog


def _credit_adjustment(account_id, native, rates, unit, prompt, cached, output, band):
    """Only use comparable measured requests, never prior predictions."""
    from statistics import median
    if not prompt or not unit:
        return None
    with db.db() as conn:
        rows = conn.execute("""SELECT prompt_tokens,cache_read_tokens,completion_tokens,price_snapshot
            FROM gateway_usage_logs WHERE account_id=? AND native_model=? AND status_code=200
            AND native_app IN ('workbuddy','workbuddy_ai')
            AND json_extract(price_snapshot,'$.market.rate_band') IS ?
            AND json_extract(price_snapshot,'$.meter.basis')='credits' AND created_at>=datetime('now','-7 days','+8 hours')
            ORDER BY id DESC LIMIT 120""",(account_id,native,band)).fetchall()
    factors=[]
    for n,hit,out,snapshot in rows:
        if not n or not snapshot or abs(hit/n-cached/prompt)>.12 or abs(out/n-output/prompt)>.10:
            continue
        try:
            snap=json.loads(snapshot)
            m=snap['meter']
            if m.get('basis')!='credits' or snap['cost']!=rates or _dec(m['unit_credit_cost_od'])!=_dec(unit):
                continue
            estimated=_dec(m['token_estimate_od'])
            if estimated>0 and _dec(m['credits'])>=Decimal('0.1'):
                factors.append(_dec(m['credits'])*_dec(unit)/estimated)
        except (KeyError,ValueError,TypeError):
            continue
    if len(factors)<8:
        return None
    factor=median(factors)
    if not Decimal('0.25') <= factor <= 4 or median(abs(x-factor) for x in factors)>factor*Decimal('.25'):
        return None
    return factor.quantize(Decimal('.000001')),len(factors)


def calculate_request_billing(
    group_id: int,
    account_id: int,
    model_id: str,
    *,
    key_prefs: dict[str, str] | None = None,
    upstream_credits: float | None = None,
    upstream_model: str | None = None,
    price_at: float | None = None,
    official_market: dict[str, Any] | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> dict[str, Any]:
    """一次真实网关请求结算：同时精确计算【用户销售扣费】、【上游真实成本】与【毛利】。"""
    model_id = registry.canonical(model_id)
    cmap = _account_cached_models_map(account_id)
    native_id = upstream_model or model_id
    meta = cmap.get(native_id) or next((v for k, v in cmap.items() if k.lower() == native_id.lower()), None)
    mult = meta.get("multiplier") if isinstance(meta, dict) else None
    acct_q = compute_account_model_pricing(account_id, model_id, credit_multiplier=mult, price_at=price_at,
                                           **({'market': official_market, 'billing': official_market['_billing']}
                                              if official_market is not None else {}))
    upstream_cost = _calc_tokens_od(
        acct_q["cost"],
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
    )

    # A positive upstream credit meter already includes the actual model multiplier.
    # Rounded zero values on short requests still need the amortized estimate.
    by_credit = official_market is None and acct_q['mode'] == 'cost' and _dec(upstream_credits) > 0 and acct_q['unit_credit_cost_od'] > 0
    meter = {
        'credits': None if upstream_credits is None else str(_dec(upstream_credits)),
        'unit_credit_cost_od': str(acct_q['unit_credit_cost_od']),
        'basis': 'credits' if by_credit else 'tokens',
        'token_estimate_od': str(upstream_cost),
    }
    if by_credit:
        upstream_cost = (_dec(upstream_credits) * _dec(acct_q['unit_credit_cost_od'])).quantize(Decimal('0.00000001'))

    elif acct_q['mode']=='cost' and upstream_cost>0 and acct_q['unit_credit_cost_od']>0:
        correction=_credit_adjustment(account_id,native_id,acct_q['cost'],acct_q['unit_credit_cost_od'],
                                      prompt_tokens,cache_read_tokens,completion_tokens,acct_q['market'].get('rate_band'))
        if correction:
            factor,samples=correction
            upstream_cost=(upstream_cost*factor).quantize(Decimal('0.00000001'))
            meter.update(basis='calibrated',factor=str(factor),samples=samples)

    if official_market is not None and '_unified' in official_market:
        u_row = official_market['_unified']
    else:
        unified_map = platform_db.list_group_unified_prices(group_id)
        u_row = unified_map.get(model_id) or unified_map.get(model_id.lower())
    if u_row and u_row.get("enabled"):
        sale_rates = {
            "input_per_m": u_row["sale_input_per_m"],
            "output_per_m": u_row["sale_output_per_m"],
            "cache_read_per_m": u_row["sale_cache_read_per_m"],
            "cache_write_per_m": u_row["sale_cache_write_per_m"],
        }
        pricing_source = "unified"
    else:
        sale_rates = acct_q["sale"]
        pricing_source = "key_preferred" if (key_prefs or {}).get(model_id) in gateway_db.ROUTE_MODES else "optimal"

    sale_cost = _calc_tokens_od(
        sale_rates,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
    )
    profit = (sale_cost - upstream_cost).quantize(Decimal("0.00000001"))
    return {
        "sale_cost_od": float(sale_cost),
        "upstream_cost_od": float(upstream_cost),
        "profit_od": float(profit),
        "pricing_source": pricing_source,
        "price_snapshot": {"model":model_id, "timestamp":price_at, "market":acct_q["market"],
                           "meter":meter, "sale":sale_rates, "cost":acct_q["cost"], "source":pricing_source},
        "billing_mode": acct_q["mode"],
        "sale_rates": sale_rates,
        "cost_rates": acct_q["cost"],
    }


def image_quote(config, model, usage):
    # Standard text-to-image only. https://developers.openai.com/api/docs/models/gpt-image-2.6-sunburst
    if config.get("image_mode") == "per_call":
        return {"mode": "per_call", "amount_od": config["image_per_call"]}
    pending = {"mode": "official", "amount_od": None}
    rates = {"gpt-image-1": (5, 1.25, 40),
             **{f"gpt-image-{v}-{name}": (5, 1.25, 30)
                for v in ("2.5", "2.6") for name in ("flare", "sunburst")}}
    if model not in rates:
        return pending
    n, out, cached = (usage.get(k) for k in ("input_tokens", "output_tokens", "cached_tokens"))
    if any(type(x) is not int or x < 0 for x in (n, out, cached)) or cached > n or not out:
        return pending
    text, cache, image = rates[model]
    return {"mode": "official", "rates_per_m": rates[model],
            "amount_od": round(((n-cached)*text + cached*cache + out*image)/1e6, 10)}
