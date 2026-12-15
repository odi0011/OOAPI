"""官方模型价格同步引擎与高精度 OD币（1 OD币 = 1 USD）计费模块。"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

import httpx

from . import db, gateway_db

LITELLM_PRICING_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"

_ONE_MILLION = Decimal("1000000")
_DATE_SUFFIX_RE = re.compile(r"-(?:20\d{2}[-.]?\d{2}[-.]?\d{2}|20\d{6}|v\d+(?:\.\d+)?)$", re.IGNORECASE)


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
                "cache_read_per_m": _to_per_m(info.get("cache_read_input_token_cost")),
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
            "cache_read_per_m": _to_per_m(pricing.get("input_cache_read")),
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
            # Retry direct if local proxy is unavailable
            if proxy_url:
                try:
                    for row in _fetch_litellm(None):
                        merged[row["model_id"]] = row
                except Exception as exc2:
                    errors.append(f"LiteLLM: {type(exc2).__name__}")
            else:
                errors.append(f"LiteLLM: {type(exc).__name__}")
    if chosen in ("openrouter", "both"):
        try:
            for row in _fetch_openrouter(proxy_url):
                merged.setdefault(row["model_id"], row)
        except Exception as exc:
            if proxy_url:
                try:
                    for row in _fetch_openrouter(None):
                        merged.setdefault(row["model_id"], row)
                except Exception as exc2:
                    errors.append(f"OpenRouter: {type(exc2).__name__}")
            else:
                errors.append(f"OpenRouter: {type(exc).__name__}")

    if not merged:
        raise RuntimeError(f"同步官方模型定价失败（{'; '.join(errors) or '无可用数据'}）")

    result = gateway_db.bulk_upsert_official_prices(list(merged.values()))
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


def resolve_model_price(model_id: str) -> dict[str, Any]:
    """解析模型单价（OD币/1M tokens）：精确匹配 -> 去厂商前缀 -> 去日期后缀 -> 全局兜底价。"""
    raw = (model_id or "").strip()
    candidates: list[str] = []
    if raw:
        candidates.append(raw)
        low = raw.lower()
        if low != raw:
            candidates.append(low)
        if "/" in low:
            bare = low.split("/", 1)[1]
            candidates.append(bare)
        stripped = _DATE_SUFFIX_RE.sub("", candidates[-1])
        if stripped and stripped not in candidates:
            candidates.append(stripped)

    for cand in candidates:
        row = gateway_db.get_model_price_row(cand)
        if row:
            return row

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
    in_cost = Decimal(max(0, int(prompt_tokens))) * Decimal(str(price["input_per_m"])) / _ONE_MILLION
    out_cost = Decimal(max(0, int(completion_tokens))) * Decimal(str(price["output_per_m"])) / _ONE_MILLION
    cr_cost = Decimal(max(0, int(cache_read_tokens))) * Decimal(str(price.get("cache_read_per_m") or 0)) / _ONE_MILLION
    cw_cost = Decimal(max(0, int(cache_write_tokens))) * Decimal(str(price.get("cache_write_per_m") or 0)) / _ONE_MILLION
    total = (in_cost + out_cost + cr_cost + cw_cost).quantize(Decimal("0.00000001"))
    return float(total), price
