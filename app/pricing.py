"""官方模型价格同步引擎与高精度 OD币（1 OD币 = 1 USD）计费模块。"""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import time
from decimal import Decimal
from typing import Any

import httpx

from . import official_rates, db, dot_bridge, gateway_db, model_registry as registry, platform_db, relay_http, usage as usage_meter

LITELLM_PRICING_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"

_ONE_MILLION = Decimal("1000000")
_MAX_RATE = Decimal("1000000000")
_MAX_MONEY = Decimal("1000000000000000")
MAX_COST_OD = float(_MAX_MONEY)
RATE_FIELDS = ("input_per_m", "output_per_m", "cache_read_per_m", "cache_write_per_m")
IMAGE_BASE = 0.05
log = logging.getLogger(__name__)


def _to_per_m(per_token: Any) -> float:
    if per_token is None or per_token == "" or isinstance(per_token, bool):
        return 0.0
    try:
        val = Decimal(str(per_token)) * _ONE_MILLION
    except Exception:
        return 0.0
    if not val.is_finite() or val < 0 or val > Decimal("1000000"):
        return 0.0
    try:
        return float(val.quantize(Decimal("0.000001")))
    except Exception:
        return 0.0


def _to_count(value: Any, *, maximum: int = 10_000_000_000) -> int:
    if value is None or value == "" or isinstance(value, bool):
        return 0
    try:
        if isinstance(value, float) and not math.isfinite(value):
            return 0
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(maximum, number))


def _fetch_litellm(proxy: str | None = None) -> list[dict[str, Any]]:
    with httpx.Client(
        timeout=30.0, follow_redirects=True, proxy=proxy or None,
        trust_env=False, event_hooks=relay_http.request_hooks(proxy or None),
    ) as client:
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
                "context_window": _to_count(info.get("max_input_tokens") or info.get("max_tokens") or 0),
                "max_output": _to_count(info.get("max_output_tokens") or 0),
                "source": "litellm",
            }
        )
    return rows


def _fetch_openrouter(proxy: str | None = None) -> list[dict[str, Any]]:
    with httpx.Client(
        timeout=30.0, follow_redirects=True, proxy=proxy or None,
        trust_env=False, event_hooks=relay_http.request_hooks(proxy or None),
    ) as client:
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
            "context_window": _to_count(item.get("context_length") or 0),
            "max_output": _to_count(top_provider.get("max_completion_tokens") or 0),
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
            return _sanitize_market_row(official_rates.current(row,timestamp), warnings=[], model_id=raw)
    if raw in official_rates.BASE:
        return _sanitize_market_row(official_rates.official(raw,timestamp), warnings=[], model_id=raw)

    gw = (db.load_settings().get("gateway") or {})
    warnings: list[str] = []
    return {
        "model_id": raw,
        "provider": "fallback",
        "input_per_m": _setting_rate(gw.get("fallback_input_per_m", 1.0), 1.0,
                                     "fallback_input_per_m", warnings),
        "output_per_m": _setting_rate(gw.get("fallback_output_per_m", 3.0), 3.0,
                                      "fallback_output_per_m", warnings),
        "cache_read_per_m": 0.0,
        "cache_write_per_m": 0.0,
        "source": "fallback",
        "is_override": False,
        **({"_warnings": warnings} if warnings else {}),
    }


def _dec(v: Any, default: str = "0") -> Decimal:
    if v is None or v == "" or isinstance(v, bool):
        return Decimal(default)
    try:
        d = Decimal(str(v))
        return d if d.is_finite() else Decimal(default)
    except Exception:
        return Decimal(default)


def _note_warning(warnings: list[str] | None, message: str) -> None:
    log.warning("pricing sanitize: %s", message)
    if warnings is not None and message not in warnings:
        warnings.append(message)


def _rate_dec(value: Any, *, field: str = "rate", warnings: list[str] | None = None) -> Decimal:
    if value is None or value == "":
        return Decimal(0)
    if isinstance(value, bool):
        _note_warning(warnings, f"{field} 类型无效，按 0 处理")
        return Decimal(0)
    try:
        d = Decimal(str(value))
    except Exception:
        _note_warning(warnings, f"{field} 无法解析，按 0 处理")
        return Decimal(0)
    if not d.is_finite():
        _note_warning(warnings, f"{field} 非有限数值，按 0 处理")
        return Decimal(0)
    if d < 0:
        _note_warning(warnings, f"{field} 为负价，按 0 处理")
        return Decimal(0)
    if d > _MAX_RATE:
        _note_warning(warnings, f"{field} 超出上限，已钳制")
        return _MAX_RATE
    return d


def _setting_rate(value: Any, fallback: float, field: str,
                  warnings: list[str] | None = None) -> float:
    if type(value) not in (int, float) or not math.isfinite(float(value)) or value < 0:
        _note_warning(warnings, f"{field} 配置无效，回退默认值")
        return float(fallback)
    if float(value) > float(_MAX_RATE):
        _note_warning(warnings, f"{field} 超出上限，已钳制")
        return float(_MAX_RATE)
    return float(value)


def _sanitize_market_row(row: Any, *, warnings: list[str] | None = None,
                         model_id: str | None = None) -> dict[str, Any]:
    src = dict(row) if isinstance(row, dict) else {}
    out = dict(src)
    if model_id and not out.get("model_id"):
        out["model_id"] = model_id
    for field in RATE_FIELDS:
        out[field] = float(_rate_dec(src.get(field), field=field, warnings=warnings))
    inherited = src.get("_warnings")
    if isinstance(inherited, list):
        for item in inherited:
            if isinstance(item, str) and warnings is not None and item not in warnings:
                warnings.append(item)
    if warnings:
        out["_warnings"] = list(dict.fromkeys(warnings))
    else:
        out.pop("_warnings", None)
    return out


def _sanitize_rates(rates: Any, *, warnings: list[str] | None = None) -> dict[str, float]:
    src = rates if isinstance(rates, dict) else {}
    return {
        field: float(_rate_dec(src.get(field), field=field, warnings=warnings))
        for field in RATE_FIELDS
    }


def _quantize(d: Decimal, exponent: str) -> Decimal:
    if not isinstance(d, Decimal):
        d = _dec(d)
    if not d.is_finite():
        return Decimal(0)
    if d > _MAX_MONEY:
        d = _MAX_MONEY
    if d < -_MAX_MONEY:
        d = -_MAX_MONEY
    try:
        return d.quantize(Decimal(exponent))
    except Exception:
        return Decimal(0)


def _r6(d: Decimal) -> float:
    return float(_quantize(d, "0.000001"))


def _r8(d: Decimal) -> float:
    return float(_quantize(d, "0.00000001"))


def _calc_tokens_od(
    rates: dict[str, Any],
    *,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> Decimal:
    # The gateway normalizes prompt tokens to include cache reads and writes.
    rate_map = rates if isinstance(rates, dict) else {}
    input_rate = _rate_dec(rate_map.get('input_per_m'), field="input_per_m")
    output_rate = _rate_dec(rate_map.get('output_per_m'), field="output_per_m")
    cache_read_raw = rate_map.get('cache_read_per_m', input_rate)
    if cache_read_raw is None or cache_read_raw == "":
        cache_read_raw = input_rate
    cache_read_rate = _rate_dec(cache_read_raw, field="cache_read_per_m")
    write_rate = _rate_dec(rate_map.get("cache_write_per_m"), field="cache_write_per_m")
    prompt_total = usage_meter.count(prompt_tokens)
    cached = min(usage_meter.count(cache_read_tokens), prompt_total)
    written = min(usage_meter.count(cache_write_tokens), max(0, prompt_total - cached))
    completion_total = usage_meter.count(completion_tokens)
    # A configured cache-write price replaces the normal input price for those
    # tokens; without one, keep charging them as ordinary input tokens.
    billed_input = prompt_total - cached - (written if write_rate > 0 else 0)
    in_cost = Decimal(max(0, billed_input)) * input_rate / _ONE_MILLION
    out_cost = Decimal(completion_total) * output_rate / _ONE_MILLION
    cr_cost = Decimal(cached) * cache_read_rate / _ONE_MILLION
    cw_cost = Decimal(written) * write_rate / _ONE_MILLION
    return _quantize(in_cost + out_cost + cr_cost + cw_cost, "0.00000001")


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
        market = {
            'model_id': dot_bridge.MODEL,
            'source': 'dot_builtin',
            'input_per_m': _setting_rate(gw.get('fallback_input_per_m', 1.0), 1.0,
                                         'fallback_input_per_m'),
            'output_per_m': _setting_rate(gw.get('fallback_output_per_m', 3.0), 3.0,
                                          'fallback_output_per_m'),
            'cache_read_per_m': 0.0,
            'cache_write_per_m': 0.0,
        }
    elif not market or market.get('source') in (None, '', 'unknown', 'fallback'):
        return None
    for k in RATE_FIELDS:
        value = market.get(k)
        if k == "cache_write_per_m":
            value = market.get(k, 0)
        if (type(value) not in (float,int) or not math.isfinite(value)
                or value < 0 or value > float(_MAX_RATE)):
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


def tariff(mid, factor, *, timestamp=None, market=None, image=False,
           conn: sqlite3.Connection | None = None):
    warnings: list[str] = []
    safe_factor = gateway_db.sanitize_price_factor(
        factor, default=1.0, context="计价倍率", warnings=warnings
    )
    if image:
        unit_price = _r8(_rate_dec(IMAGE_BASE) * Decimal(str(safe_factor)))
        out = dict(version=2, factor=safe_factor, base_per_call=IMAGE_BASE,
                   unit_price_od=unit_price)
        if warnings:
            out["warnings"] = list(dict.fromkeys(warnings))
        return out
    if market or conn is None:
        market = market or resolve_model_price(mid, timestamp)
    else:
        market = resolve_model_price(mid, timestamp, conn=conn)
    inherited = market.get("_warnings") if isinstance(market, dict) else None
    if isinstance(inherited, list):
        for item in inherited:
            if isinstance(item, str) and item not in warnings:
                warnings.append(item)
    clean = _sanitize_market_row(market, warnings=warnings)
    factor_dec = Decimal(str(safe_factor))
    rates = {
        k: float(_rate_dec(clean.get(k), field=k) * factor_dec)
        for k in RATE_FIELDS
    }
    snapshot_market = {k: clean.get(k) for k in
                       (*RATE_FIELDS, "model_id", "source", "rate_band", "is_override")}
    out = dict(version=2, factor=safe_factor, market=snapshot_market, sale=rates)
    if warnings:
        out["warnings"] = list(dict.fromkeys(warnings))
    return out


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
    source = quote if isinstance(quote, dict) else {}
    warnings: list[str] = []
    inherited = source.get("warnings")
    if isinstance(inherited, list):
        warnings.extend(str(item) for item in inherited if isinstance(item, str))
    quote_clean = dict(source)
    safe_factor = 1.0
    if "factor" in source:
        safe_factor = gateway_db.sanitize_price_factor(
            source.get("factor"), default=1.0, context="计价倍率", warnings=warnings
        )
        quote_clean["factor"] = safe_factor
    sale_rates = _sanitize_rates(source.get("sale"), warnings=warnings)
    quote_clean["sale"] = sale_rates
    market = source.get("market")
    if isinstance(market, dict):
        clean_market = dict(market)
        for field in RATE_FIELDS:
            clean_market[field] = float(_rate_dec(
                market.get(field), field=f"market.{field}", warnings=warnings
            ))
        quote_clean["market"] = clean_market
    if warnings:
        quote_clean["warnings"] = list(dict.fromkeys(warnings))
    else:
        quote_clean.pop("warnings", None)
    sale = _calc_tokens_od(quote_clean["sale"], prompt_tokens=prompt_tokens,
                           completion_tokens=completion_tokens,
                           cache_read_tokens=cache_read_tokens,
                           cache_write_tokens=cache_write_tokens)
    raw_cfg = cost_config if cost_config is not None else platform_db.get_account_billing(account_id)
    cfg = platform_db.sanitize_account_billing(raw_cfg)
    meter = dict(basis="tokens",known=False,mode=cfg["mode"])
    cost = Decimal(0)
    if cfg["mode"] == "balance":
        meter.update(amount=cfg["amount"],units=cfg["units"])
        credits = _dec(upstream_credits)
        if credits > _MAX_MONEY:
            credits = _MAX_MONEY
        if credits > 0:
            amount = _dec(cfg["amount"])
            units = _dec(cfg["units"])
            if amount >= 0 and units > 0:
                cost = _quantize(credits*amount/units, "0.00000001")
                meter.update(known=True,basis="credits",credits=str(upstream_credits))
    profit = float(sale - cost) if meter["known"] else 0
    if not math.isfinite(profit):
        profit = 0.0
    return dict(sale_cost_od=float(sale), upstream_cost_od=float(cost),
                profit_od=profit,
                pricing_source="group_factor",billing_mode=cfg["mode"],sale_rates=quote_clean["sale"],
                price_snapshot=dict(quote_clean,model=registry.canonical(model_id),timestamp=price_at,meter=meter))
