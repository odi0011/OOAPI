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


def resolve_model_price(
    model_id: str, timestamp=None, *, conn: sqlite3.Connection | None = None
) -> dict[str, Any]:
    """Never infer a price by dropping an unknown version or namespace."""
    raw = registry.canonical(model_id or '')
    for cand in dict.fromkeys((raw,raw.lower())):
        if conn is not None:
            _ensure = getattr(gateway_db, "_read_model_price_row", None)
            row = _ensure(conn, cand) if _ensure is not None else gateway_db.get_model_price_row(cand)
        else:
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
    mid = registry.canonical(public)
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
        return None
    for k in ("input_per_m","output_per_m","cache_read_per_m","cache_write_per_m"):
        value = market.get(k,0 if k=="cache_write_per_m" else None)
        if type(value) not in (float,int) or not math.isfinite(value) or value < 0:
            return None
    return official_rates.current(dict(market))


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


RATE_FIELDS = ("input_per_m", "output_per_m", "cache_read_per_m", "cache_write_per_m")
IMAGE_BASE = 0.05


def tariff(mid, factor, *, timestamp=None, market=None, image=False,
           conn: sqlite3.Connection | None = None):
    if image:
        return dict(version=2, factor=factor, base_per_call=IMAGE_BASE,
                    unit_price_od=_r8(_dec(IMAGE_BASE)*_dec(factor)))
    if market or conn is None:
        market = market or resolve_model_price(mid, timestamp)
    else:
        market = resolve_model_price(mid, timestamp, conn=conn)
    rates = {k:float(_dec(market.get(k)) * _dec(factor)) for k in RATE_FIELDS}
    return dict(version=2, factor=factor, market={k:market.get(k) for k in
                (*RATE_FIELDS,"model_id","source","rate_band","is_override")}, sale=rates)


def request_tariff(gid, mid, timestamp, market=None, *, conn: sqlite3.Connection | None = None):
    def _read(c):
        row = c.execute("SELECT price_factor FROM account_groups WHERE id=?", (gid,)).fetchone()
        if not row:
            raise gateway_db.SettlementError(503, "分组不存在")
        return tariff(mid, row[0], timestamp=timestamp, market=market, conn=c)
    if conn is not None:
        return _read(conn)
    with db.db() as c:
        return _read(c)


def calculate_request_billing(group_id, account_id, model_id, *, key_prefs=None,
        upstream_credits=None, upstream_model=None, price_at=None, official_market=None,
        frozen=None, cost_config=None, prompt_tokens=0, completion_tokens=0,
        cache_read_tokens=0, cache_write_tokens=0):
    quote = frozen or request_tariff(group_id,model_id,price_at,official_market)
    sale = _calc_tokens_od(quote["sale"], prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                           cache_read_tokens=cache_read_tokens,cache_write_tokens=cache_write_tokens)
    cfg = cost_config or platform_db.get_account_billing(account_id)
    meter = dict(basis="tokens",known=False,mode=cfg["mode"])
    cost = Decimal(0)
    if cfg["mode"] == "balance":
        meter.update(amount=cfg["amount"],units=cfg["units"])
        if _dec(upstream_credits)>0:
            cost = (_dec(upstream_credits)*_dec(cfg["amount"])/_dec(cfg["units"])).quantize(Decimal("0.00000001"))
            meter.update(known=True,basis="credits",credits=str(upstream_credits))
    return dict(sale_cost_od=float(sale), upstream_cost_od=float(cost),
                profit_od=float(sale-cost) if meter["known"] else 0,
                pricing_source="group_factor",billing_mode=cfg["mode"],sale_rates=quote["sale"],
                price_snapshot=dict(quote,model=registry.canonical(model_id),timestamp=price_at,meter=meter))
