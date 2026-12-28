"""Independent user-facing API Key model capability explorer & real-billed connection test."""

from __future__ import annotations

import asyncio
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, AsyncIterator

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from . import flash_variant as fv
from . import (
    auth,
    chat,
    client_detect,
    db,
    dot_bridge,
    gateway_db,
    gateway_protocols as proto,
    gateway_router as router_mod,
    model_registry as registry,
    native_stream,
    openai_provider,
    platform_db,
    pricing,
    route_modes,
)

from .gateway_errors import public_error

router = APIRouter()

_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")

_DEEPSEEK_ALIASES = {
    "none": "关闭思考",
    "minimal": "→ low",
    "medium": "→ high",
    "xhigh": "→ high",
    "ultra": "→ max",
}


def _req_ip(request: Request) -> str:
    return router_mod.extract_client_ip(
        request.headers, request.client.host if request.client else ""
    )


def _family_defaults(mid: str) -> dict[str, Any]:
    """Documented model-family capability defaults; always overridden by live upstream metadata."""
    k = registry.canonical(mid).lower()

    # OpenAI image models
    if k in openai_provider.IMAGE_TEST_MODELS or re.match(r"^(?:gpt-image-|dall-e-)", k):
        return {
            "kind": "image",
            "context_window": None,
            "max_output": None,
            "reasoning": {"supported": False, "levels": [], "default": None, "can_disable": None, "aliases": {}},
            "modalities": {"vision": False, "video": False, "pdf": False, "audio": False, "tools": False, "compact": False},
        }

    # OpenAI Dot plain-text bridge
    if k == dot_bridge.MODEL:
        return {
            "kind": "chat",
            "context_window": 128000,
            "max_output": 16384,
            "reasoning": {"supported": False, "levels": [], "default": None, "can_disable": None, "aliases": {}},
            "modalities": {"vision": False, "video": False, "pdf": False, "audio": False, "tools": False, "compact": True},
        }

    # OpenAI GPT-5 / GPT-6 / Codex / o-series
    if re.match(r"^(?:gpt-[56]|codex-|o[134](?:-|$))", k):
        is_o = re.match(r"^o[134](?:-|$)", k) is not None
        is_modern = re.match(r"^(?:gpt-5\.[1-9]|gpt-6|codex-)", k) is not None
        levels = ["low", "medium", "high"] if is_o else (["low", "medium", "high", "xhigh"] if is_modern else ["minimal", "low", "medium", "high"])
        return {
            "kind": "chat",
            "context_window": 400000 if k.startswith("gpt-5") else (272000 if k.startswith("gpt-6") else 200000),
            "max_output": 128000 if k.startswith(("gpt-5", "gpt-6")) else 100000,
            "reasoning": {
                "supported": True,
                "levels": levels,
                "default": "medium",
                "can_disable": not is_o,
                "aliases": {},
                "param": "reasoning_effort / reasoning.effort",
            },
            "modalities": {"vision": True, "video": False, "pdf": True, "audio": False, "tools": True, "compact": True},
        }

    # OpenAI GPT-4o / GPT-4.1
    if re.match(r"^(?:gpt-4|chatgpt-4)", k):
        return {
            "kind": "chat",
            "context_window": 1000000 if "4.1" in k else 128000,
            "max_output": 32768 if "4.1" in k else 16384,
            "reasoning": {"supported": False, "levels": [], "default": None, "can_disable": None, "aliases": {}},
            "modalities": {"vision": True, "video": False, "pdf": "4.1" in k, "audio": False, "tools": True, "compact": True},
        }

    # Anthropic Claude
    if k.startswith("claude-"):
        is_4x = bool(re.search(r"claude-(?:opus|sonnet|haiku)-4", k))
        is_37 = "3-7" in k or "3.7" in k
        is_46_plus = bool(re.search(r"-4-[6789]|-4\.[6789]", k))
        reasoning = (
            {
                "supported": True,
                "levels": ["low", "medium", "high", "max"] if is_46_plus else ["low", "medium", "high"],
                "default": "high",
                "can_disable": True,
                "aliases": {},
                "param": "reasoning_effort / thinking.type",
            }
            if (is_4x or is_37)
            else {"supported": False, "levels": [], "default": None, "can_disable": None, "aliases": {}}
        )
        return {
            "kind": "chat",
            "context_window": 200000,
            "max_output": 128000 if ("opus-4-6" in k or "opus-4-7" in k) else (64000 if is_4x else 8192),
            "reasoning": reasoning,
            "modalities": {"vision": True, "video": False, "pdf": True, "audio": False, "tools": True, "compact": True},
        }

    # Google Gemini
    if k.startswith("gemini-"):
        is_think = bool(re.search(r"gemini-(?:2\.5|3)", k))
        is_pro = "pro" in k
        return {
            "kind": "chat",
            "context_window": 1048576,
            "max_output": 65536,
            "reasoning": (
                {
                    "supported": True,
                    "levels": ["low", "medium", "high"] if is_pro else ["minimal", "low", "medium", "high"],
                    "default": "medium",
                    "can_disable": not is_pro,
                    "aliases": {},
                    "param": "reasoning_effort / thinkingLevel",
                }
                if is_think
                else {"supported": False, "levels": [], "default": None, "can_disable": None, "aliases": {}}
            ),
            "modalities": {"vision": True, "video": True, "pdf": True, "audio": True, "tools": True, "compact": True},
        }

    # DeepSeek
    if k.startswith("deepseek-"):
        if k in ("deepseek-flash", "deepseek-v4-pro") or "v4" in k:
            return {
                "kind": "chat",
                "context_window": 1000000,
                "max_output": 64000,
                "reasoning": {
                    "supported": True,
                    "levels": ["low", "high", "max"],
                    "default": "high",
                    "can_disable": True,
                    "aliases": dict(_DEEPSEEK_ALIASES),
                    "param": "reasoning_effort / thinking.type",
                },
                "modalities": {"vision": True, "video": False, "pdf": True, "audio": False, "tools": True, "compact": True},
            }
        is_r = "reasoner" in k or "r1" in k
        return {
            "kind": "chat",
            "context_window": 128000,
            "max_output": 64000 if is_r else 8192,
            "reasoning": {
                "supported": is_r,
                "levels": [],
                "default": "high" if is_r else None,
                "can_disable": False if is_r else None,
                "aliases": {},
                "param": "thinking.type" if is_r else "",
            },
            "modalities": {"vision": False, "video": False, "pdf": False, "audio": False, "tools": True, "compact": True},
        }

    # Zhipu GLM
    if k.startswith("glm-"):
        is_v5 = bool(re.match(r"^glm-5", k))
        return {
            "kind": "chat",
            "context_window": 200000 if is_v5 else 128000,
            "max_output": 65536 if is_v5 else 16384,
            "reasoning": (
                {
                    "supported": True,
                    "levels": ["high", "max"] if k == "glm-5.2" else ["low", "high", "max"],
                    "default": "max",
                    "can_disable": k == "glm-5.2",
                    "aliases": {},
                    "param": "reasoning_effort",
                }
                if is_v5 or "4.5" in k or "4.7" in k
                else {"supported": False, "levels": [], "default": None, "can_disable": None, "aliases": {}}
            ),
            "modalities": {"vision": is_v5 or "v" in k, "video": False, "pdf": is_v5, "audio": False, "tools": True, "compact": True},
        }

    # Alibaba Qwen / QwQ
    if k.startswith(("qwen", "qwq", "qvq")):
        is_omni = "omni" in k
        is_vl = "vl" in k or is_omni or bool(re.match(r"^qwen(?:3\.8|4)", k))
        is_think = bool(re.match(r"^(?:qwq|qvq|qwen(?:3|4))", k)) and "flash" not in k
        return {
            "kind": "chat",
            "context_window": 256000 if re.match(r"^qwen(?:3\.8|4)", k) else 128000,
            "max_output": 32768,
            "reasoning": (
                {
                    "supported": True,
                    "levels": ["low", "medium", "high"],
                    "default": "medium",
                    "can_disable": True,
                    "aliases": {},
                    "param": "reasoning_effort / thinking.type",
                }
                if is_think
                else {"supported": False, "levels": [], "default": None, "can_disable": None, "aliases": {}}
            ),
            "modalities": {"vision": is_vl, "video": is_omni or "vl" in k, "pdf": is_vl, "audio": is_omni, "tools": True, "compact": True},
        }

    # MiniMax
    if k.startswith("minimax-"):
        return {
            "kind": "chat",
            "context_window": 400000 if "m4" in k else 204800,
            "max_output": 65536,
            "reasoning": {
                "supported": True,
                "levels": [],
                "default": "max",
                "can_disable": False,
                "aliases": {},
                "param": "默认开启思考（不可关闭）",
            },
            "modalities": {"vision": False, "video": False, "pdf": False, "audio": False, "tools": True, "compact": True},
        }

    # Moonshot Kimi
    if k.startswith(("kimi-", "moonshot-")):
        is_k3 = bool(re.match(r"^kimi-k(?:2\.5|3)", k))
        return {
            "kind": "chat",
            "context_window": 262144 if is_k3 else 128000,
            "max_output": 65536 if is_k3 else 16384,
            "reasoning": (
                {
                    "supported": True,
                    "levels": ["low", "high", "max"],
                    "default": "high",
                    "can_disable": True,
                    "aliases": {},
                    "param": "reasoning_effort / thinking.type",
                }
                if is_k3 or "thinking" in k
                else {"supported": False, "levels": [], "default": None, "can_disable": None, "aliases": {}}
            ),
            "modalities": {"vision": is_k3, "video": is_k3, "pdf": is_k3, "audio": False, "tools": True, "compact": True},
        }

    # Tencent Hunyuan (hy4flash / hy4std / hunyuan-*)
    if k.startswith(("hy4", "hunyuan-")):
        is_think = "t1" in k or "think" in k
        return {
            "kind": "chat",
            "context_window": 256000 if k.startswith("hy4") else 128000,
            "max_output": 32768 if k.startswith("hy4") else 16384,
            "reasoning": (
                {"supported": True, "levels": ["low", "high"], "default": "high", "can_disable": True, "aliases": {}, "param": "reasoning_effort"}
                if is_think
                else {"supported": False, "levels": [], "default": None, "can_disable": None, "aliases": {}}
            ),
            "modalities": {"vision": k.startswith("hy4") or "vision" in k, "video": False, "pdf": False, "audio": False, "tools": True, "compact": True},
        }

    # ByteDance Doubao / Seed
    if k.startswith(("doubao-", "seed-")):
        is_seed2 = "seed-2" in k or "thinking" in k
        return {
            "kind": "chat",
            "context_window": 256000 if is_seed2 else 128000,
            "max_output": 32768 if is_seed2 else 16384,
            "reasoning": (
                {"supported": True, "levels": ["minimal", "low", "medium", "high"], "default": "medium", "can_disable": True, "aliases": {}, "param": "reasoning_effort"}
                if is_seed2
                else {"supported": False, "levels": [], "default": None, "can_disable": None, "aliases": {}}
            ),
            "modalities": {"vision": True, "video": is_seed2, "pdf": is_seed2, "audio": False, "tools": True, "compact": True},
        }

    # xAI Grok
    if k.startswith("grok-"):
        is_think = bool(re.search(r"grok-[34]|mini|reason", k))
        return {
            "kind": "chat",
            "context_window": 256000 if "grok-4" in k else 131072,
            "max_output": 65536 if "grok-4" in k else 32768,
            "reasoning": (
                {"supported": True, "levels": ["low", "high"], "default": "high", "can_disable": True, "aliases": {}, "param": "reasoning_effort"}
                if is_think
                else {"supported": False, "levels": [], "default": None, "can_disable": None, "aliases": {}}
            ),
            "modalities": {"vision": True, "video": False, "pdf": "grok-4" in k, "audio": False, "tools": True, "compact": True},
        }

    # Generic fallback
    return {
        "kind": "chat",
        "context_window": None,
        "max_output": None,
        "reasoning": {"supported": False, "levels": [], "default": None, "can_disable": None, "aliases": {}},
        "modalities": {"vision": False, "video": False, "pdf": False, "audio": False, "tools": True, "compact": True},
    }


def _warm_group_for_key(group: dict[str, Any]) -> None:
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
    if len(missing) > 8:
        ids = set(missing)
        reps: dict[str, int] = {}
        for m in group["members"]:
            if m["account_id"] in ids:
                reps.setdefault(m["app"], m["account_id"])
        missing = list(reps.values())[:8]
    if missing:
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = [pool.submit(chat.fetch_models_for_account, aid) for aid in missing]
            for job in jobs:
                job.exception()


def _merge_model_spec(
    mid: str,
    member_entries: list[tuple[str, dict[str, Any]]],
    route_row: dict[str, Any] | None,
    image_price: float | None,
    prefix: str,
) -> dict[str, Any]:
    spec = _family_defaults(mid)
    kind = spec["kind"]
    icon_app = (route_row or {}).get("icon_app") or (member_entries[0][0] if member_entries else "gateway")

    live_ctx: list[int] = []
    live_out: list[int] = []
    live_levels_sets: list[list[str]] = []
    live_defaults: list[str] = []
    live_switches: list[bool] = []
    live_supports_reasoning: list[bool] = []
    live_supports_images: list[bool] = []
    live_supports_tools: list[bool] = []

    for app_id, meta in member_entries:
        if meta.get("kind") == "image":
            kind = "image"
        variants = meta.get("_variants") or [meta]
        for v in variants:
            ctx = v.get("context_length")
            if isinstance(ctx, int) and ctx > 0:
                live_ctx.append(ctx)
            out_max = v.get("max_output_tokens")
            if isinstance(out_max, int) and out_max > 0:
                live_out.append(out_max)
            wb_r = v.get("wb_reasoning") if isinstance(v.get("wb_reasoning"), dict) else {}
            reg_cap = registry.capability(mid, app_id)
            cap = v.get("reasoning_cap") or wb_r or reg_cap
            if isinstance(cap.get("levels"), list) and cap["levels"]:
                live_levels_sets.append([str(x) for x in cap["levels"]])
            if cap.get("default"):
                live_defaults.append(str(cap["default"]))
            if isinstance(cap.get("switch"), bool):
                live_switches.append(cap["switch"])
            if isinstance(v.get("supports_reasoning"), bool):
                live_supports_reasoning.append(v["supports_reasoning"])
            if isinstance(v.get("supports_images"), bool):
                live_supports_images.append(v["supports_images"])
            if isinstance(v.get("supports_tools"), bool):
                live_supports_tools.append(v["supports_tools"])

    # Also consult gateway-level canonical capability validator so displayed levels never contradict gateway validation
    gw_cap = registry.capability(mid)
    if gw_cap:
        if isinstance(gw_cap.get("levels"), list) and gw_cap["levels"] and not live_levels_sets:
            live_levels_sets.append([str(x) for x in gw_cap["levels"]])
        if gw_cap.get("default") and not live_defaults:
            live_defaults.append(str(gw_cap["default"]))
        if isinstance(gw_cap.get("switch"), bool) and not live_switches:
            live_switches.append(gw_cap["switch"])

    # Context window & max output: live -> model_prices DB -> family default
    price_row = pricing.resolve_model_price(mid) if kind != "image" else None
    db_ctx = int((price_row or {}).get("context_window") or 0)
    db_out = int((price_row or {}).get("max_output") or 0)

    context_window = max(live_ctx) if live_ctx else (db_ctx if db_ctx > 0 else spec["context_window"])
    max_output = max(live_out) if live_out else (db_out if db_out > 0 else spec["max_output"])

    reasoning = dict(spec["reasoning"])
    modalities = dict(spec["modalities"])

    if kind == "image":
        reasoning = {"supported": False, "levels": [], "default": None, "can_disable": None, "aliases": {}, "param": ""}
        modalities = {"vision": False, "video": False, "pdf": False, "audio": False, "tools": False, "compact": False}
    else:
        if live_levels_sets:
            chosen = set().union(*live_levels_sets)
            reasoning["default"] = None
            reasoning["partial"] = sorted(chosen - set.intersection(*map(set, live_levels_sets)))
            ordered = [lv for lv in _EFFORT_ORDER if lv in chosen] + sorted(lv for lv in chosen if lv not in _EFFORT_ORDER)
            reasoning["supported"] = True
            reasoning["levels"] = ordered
        if live_defaults:
            reasoning["default"] = live_defaults[0] if len(set(live_defaults)) == 1 else None
        if live_switches:
            # If any channel forbids disabling thinking, warn conservatively unless all allow
            reasoning["can_disable"] = all(live_switches)
        if live_supports_reasoning:
            if not any(live_supports_reasoning):
                reasoning = {"supported": False, "levels": [], "default": None, "can_disable": None, "aliases": {}, "param": ""}
            elif not reasoning.get("supported"):
                reasoning["supported"] = True
        if live_supports_images:
            modalities["vision"] = any(live_supports_images)
        if live_supports_tools:
            modalities["tools"] = any(live_supports_tools)
        if registry.canonical(mid).lower() == dot_bridge.MODEL:
            modalities["tools"] = False

    # User-facing effective pricing (never leaks upstream costs)
    sale_pricing: dict[str, Any] | None = None
    if kind == "image":
        sale_pricing = {
            "mode": "per_call",
            "per_call_od": image_price,
        }
    elif route_row and route_row.get("routes"):
        routes = route_row["routes"]
        pref_mode = None
        sample = routes.get("price") or routes.get("balanced") or next(iter(routes.values()), None)
        if sample and sample.get("sale"):
            sale = sample["sale"]
            sale_pricing = {
                "mode": "tokens",
                "unified": bool(route_row.get("unified")),
                "input_per_m": sale.get("input_per_m"),
                "output_per_m": sale.get("output_per_m"),
                "cache_read_per_m": sale.get("cache_read_per_m"),
                "cache_write_per_m": sale.get("cache_write_per_m"),
            }

    endpoints = (
        [f"{prefix}/images/generations"]
        if kind == "image"
        else [f"{prefix}/chat/completions", f"{prefix}/responses", f"{prefix}/responses/compact", f"{prefix}/messages"]
    )

    image_params = (
        {
            "sizes": ["auto", "1024x1024", "1536x1024", "1024x1536"],
            "qualities": ["auto", "low", "medium", "high"],
            "output_format": "png",
            "response_format": "b64_json",
            "max_prompt_length": 1000,
            "n": 1,
            "stream": False,
        }
        if kind == "image"
        else None
    )

    return {
        "model_id": mid,
        "name": mid,
        "vendor": registry.vendor(mid) or "",
        "icon_app": icon_app,
        "kind": kind,
        "context_window": context_window,
        "max_output": max_output,
        "reasoning": reasoning,
        "modalities": modalities,
        "image_params": image_params,
        "endpoints": endpoints,
        "pricing": sale_pricing,
    }


def build_key_model_specs(key_info: dict[str, Any], *, warm: bool = True) -> dict[str, Any]:
    group = gateway_db.get_group(key_info["group_id"])
    if not group or not group["enabled"]:
        return {"models": [], "has_image_models": False}
    if warm:
        _warm_group_for_key(group)

    settings = db.load_settings()
    prefix = str((settings.get("gateway") or {}).get("api_prefix") or "/v1").rstrip("/")

    # Collect live member metadata per public model ID (no account names/IDs exposed!)
    by_model: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    image_prices: dict[str, float] = {}


    for m in group["members"]:
        if not m["enabled"]:
            continue
        aid = m["account_id"]
        try:
            cat = pricing.member_catalog(m)
        except Exception:
            cat = {}
        for mid, meta in cat.items():
            if not router_mod.model_matches_rules(mid, key_info["group_allowed_models"]):
                continue
            if mid == fv.ALIAS:
                continue
            if mid == fv.BASE and fv.available(group) and fv.visible(fv.ALIAS, key_info):
                by_model.setdefault(fv.ALIAS, []).append((m["app"], meta))
            if not router_mod.model_matches_rules(mid, key_info["allowed_models"]):
                continue
            by_model.setdefault(mid, []).append((m["app"], meta))
            if meta.get("kind") == "image":
                image_prices[mid] = pricing.tariff(mid,group.get("price_factor",1),image=True)["unit_price_od"]

    preview_rows = route_modes.preview(
        key_info["group_id"],
        key_info.get("model_price_prefs") or {},
        key_info.get("allowed_models") or None,
        with_routes=True,
    )
    preview_map = {r["model_id"]: r for r in preview_rows}

    all_ids = sorted(set(by_model.keys()) | set(preview_map.keys()), key=str.lower)
    models = [
        dict(_merge_model_spec(fv.BASE if mid == fv.ALIAS else mid, by_model.get(mid, []),
                               preview_map.get(mid), image_prices.get(mid), prefix), model_id=mid, name=mid)
        for mid in all_ids
    ]
    return {
        "api_prefix": prefix,
        "has_image_models": any(m["kind"] == "image" for m in models),
        "models": models,
    }


@router.get("/api/keys/{key_id}/models")
def api_key_models(
    key_id: int,
    warm: bool = True,
    user: dict[str, Any] = Depends(auth.require_permission("keys:manage")),
) -> dict[str, Any]:
    key_info = gateway_db.lookup_gateway_key_by_id(key_id, user_id=user["id"])
    if not key_info:
        raise HTTPException(404, "API Key 不存在或无权访问")
    result = build_key_model_specs(key_info, warm=warm)
    return {
        "key_id": key_info["id"],
        "key_name": key_info["name"],
        "group_id": key_info["group_id"],
        "group_name": key_info["group_name"],
        "balance_od": platform_db.get_user_balance(user["id"]),
        **result,
    }


def _extract_compact_preview(payload: dict[str, Any]) -> str:
    if not isinstance(payload, dict):
        return ""
    if isinstance(payload.get("output_text"), str) and payload["output_text"].strip():
        return payload["output_text"].strip()
    parts: list[str] = []
    for item in payload.get("output") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "compaction":
            enc = str(item.get("encrypted_content") or "")
            parts.append(f"已生成上下文压缩包（{len(enc):,} 字符）")
        elif item.get("type") == "message":
            for blk in item.get("content") or []:
                if isinstance(blk, dict) and isinstance(blk.get("text"), str) and blk["text"].strip():
                    parts.append(blk["text"].strip())
    return "\n".join(parts) or "上下文压缩验证通过"


@router.post("/api/keys/{key_id}/test/chat")
async def api_key_test_chat(
    request: Request,
    key_id: int,
    body: dict[str, Any] = Body(...),
    user: dict[str, Any] = Depends(auth.require_permission("keys:manage")),
):
    from . import gateway_api

    client_ip = _req_ip(request)
    mode = str(body.get("mode") or "chat").strip().lower()
    if mode not in ("chat", "compact"):
        raise HTTPException(400, "测试模式仅支持 chat 或 compact")

    model = str(body.get("model") or "").strip()
    prompt = str(body.get("prompt") or "").strip()
    if not model:
        raise HTTPException(400, "请选择测试模型")
    if not prompt or len(prompt) > 4000:
        raise HTTPException(400, "请输入 1 至 4000 字的测试提示词")

    reasoning_effort = str(body.get("reasoning_effort") or "").strip().lower()
    thinking_disabled = bool(body.get("thinking_disabled"))

    settings = await asyncio.to_thread(db.load_settings)
    prefix = str((settings.get("gateway") or {}).get("api_prefix") or "/v1").rstrip("/")

    try:
        key_info = await asyncio.to_thread(
            router_mod.precheck_gateway_key_id, key_id, user_id=user["id"], client_ip=client_ip
        )
        client_meta = client_detect.extract_client(request)
        key_info["_client"] = client_meta
        if isinstance(key_info.get("_history"), tuple) and len(key_info["_history"]) == 2 and client_meta:
            hist_base, hist_members = key_info["_history"]
            key_info["_history"] = ({**hist_base, "client": client_meta}, hist_members)

        if mode == "compact":
            gw_body: dict[str, Any] = {
                "model": model,
                "input": [
                    {"role": "user", "content": prompt},
                ],
            }
            canonical = proto.parse_openai_responses_compact(gw_body)
            canonical.endpoint = f"{prefix}/responses/compact"
        else:
            gw_body = {
                "model": model,
                "stream": True,
                "messages": [{"role": "user", "content": prompt}],
            }
            if thinking_disabled:
                gw_body["thinking"] = {"type": "disabled"}
            elif reasoning_effort:
                gw_body["reasoning_effort"] = reasoning_effort
            canonical = proto.parse_openai_chat(gw_body)
            canonical.endpoint = f"{prefix}/chat/completions"

        canonical.native_input = native_stream.safe_fields(canonical.protocol, gw_body)
        canonical.reasoning_effort = gateway_api._effort(gw_body)
        canonical.model = registry.canonical(canonical.model)
        fv.resolve(canonical, key_info)
        if canonical.model in openai_provider.IMAGE_TEST_MODELS:
            raise router_mod.GatewayError("生图模型请切换到「生图」模式测试", status_code=400, code="wrong_endpoint")
        try:
            canonical.extra = registry.reasoning_options(canonical.model, gw_body)
        except ValueError as exc:
            raise router_mod.GatewayError(str(exc), status_code=400, code="invalid_request") from None

        await asyncio.to_thread(router_mod.finalize_gateway_request, key_info, model=canonical.model)
        key_info["_ip"] = client_ip
        key_info["_official_unsupported"] = openai_provider.unsupported_options(canonical.protocol, gw_body)
        key_info["_official_unsupported_oauth"] = openai_provider.unsupported_options(
            canonical.protocol, gw_body, auth_mode="chatgpt_oauth"
        )
        key_info["_official_invalid_limit"] = openai_provider.invalid_requested_limit(canonical.protocol, gw_body)
        key_info["_session"] = gateway_api._session_key(request.headers, key_info, canonical)

        t0 = time.monotonic()
        if mode == "compact":
            resp = await gateway_api._execute_nonstream(canonical, key_info, client_ip)
            raw_payload = json.loads(resp.body.decode("utf-8")) if resp.body else {}
            if resp.status_code >= 400:
                err_msg = (raw_payload.get("error") or {}).get("message") if isinstance(raw_payload, dict) else ""
                raise HTTPException(resp.status_code, err_msg or f"压缩请求失败（HTTP {resp.status_code}）")
            log_row = (
                await asyncio.to_thread(gateway_db.get_usage_log_summary, key_info["_log_id"], user_id=user["id"])
                if key_info.get("_log_id")
                else None
            )
            bal = await asyncio.to_thread(platform_db.get_user_balance, user["id"])
            return {
                "ok": True,
                "mode": "compact",
                "endpoint": canonical.endpoint,
                "text": _extract_compact_preview(raw_payload),
                "latency_ms": (log_row or {}).get("latency_ms") or int((time.monotonic() - t0) * 1000),
                "prompt_tokens": int((log_row or {}).get("prompt_tokens") or 0),
                "completion_tokens": int((log_row or {}).get("completion_tokens") or 0),
                "total_tokens": int((log_row or {}).get("prompt_tokens") or 0) + int((log_row or {}).get("completion_tokens") or 0),
                "cost_od": float((log_row or {}).get("cost_od") or 0.0),
                "balance_od": bal,
            }

        resp = await gateway_api._execute_stream(canonical, key_info, client_ip)
        if isinstance(resp, JSONResponse):
            raw_payload = json.loads(resp.body.decode("utf-8")) if resp.body else {}
            err_msg = (raw_payload.get("error") or {}).get("message") if isinstance(raw_payload, dict) else ""
            raise HTTPException(resp.status_code, err_msg or f"对话请求失败（HTTP {resp.status_code}）")

        async def _relay_sse() -> AsyncIterator[str]:
            yield f"data: {json.dumps({'type': 'start', 'endpoint': canonical.endpoint}, ensure_ascii=False)}\n\n"
            buf = ""
            stream_err = ""
            try:
                async for raw_chunk in resp.body_iterator:
                    piece = raw_chunk.decode("utf-8", errors="replace") if isinstance(raw_chunk, (bytes, bytearray)) else str(raw_chunk)
                    buf += piece
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        line = line.strip()
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue
                        try:
                            obj = json.loads(data_str)
                        except ValueError:
                            continue
                        if isinstance(obj, dict) and obj.get("error"):
                            err_obj = obj["error"]
                            stream_err = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                            yield f"data: {json.dumps({'type': 'error', 'message': stream_err}, ensure_ascii=False)}\n\n"
                            continue
                        choices = obj.get("choices") if isinstance(obj, dict) else None
                        if isinstance(choices, list) and choices:
                            delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
                            if isinstance(delta, dict):
                                if delta.get("reasoning_content"):
                                    yield f"data: {json.dumps({'type': 'reasoning', 'text': str(delta['reasoning_content'])}, ensure_ascii=False)}\n\n"
                                if delta.get("content"):
                                    yield f"data: {json.dumps({'type': 'delta', 'text': str(delta['content'])}, ensure_ascii=False)}\n\n"
            except Exception as exc:
                stream_err = "流式读取中断"
                yield f"data: {json.dumps({'type': 'error', 'message': stream_err}, ensure_ascii=False)}\n\n"

            log_row = (
                await asyncio.to_thread(gateway_db.get_usage_log_summary, key_info["_log_id"], user_id=user["id"])
                if key_info.get("_log_id")
                else None
            )
            bal = await asyncio.to_thread(platform_db.get_user_balance, user["id"])
            done_payload = {
                "type": "done",
                "ok": not bool(stream_err) and int((log_row or {}).get("status_code") or 200) < 400,
                "endpoint": canonical.endpoint,
                "latency_ms": int((log_row or {}).get("latency_ms") or int((time.monotonic() - t0) * 1000)),
                "ttft_ms": int((log_row or {}).get("ttft_ms") or 0),
                "prompt_tokens": int((log_row or {}).get("prompt_tokens") or 0),
                "completion_tokens": int((log_row or {}).get("completion_tokens") or 0),
                "cache_read_tokens": int((log_row or {}).get("cache_read_tokens") or 0),
                "total_tokens": int((log_row or {}).get("prompt_tokens") or 0) + int((log_row or {}).get("completion_tokens") or 0),
                "cost_od": float((log_row or {}).get("cost_od") or 0.0),
                "balance_od": bal,
                "error": stream_err or ((log_row or {}).get("error") if int((log_row or {}).get("status_code") or 200) >= 400 else ""),
            }
            yield f"data: {json.dumps(done_payload, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            _relay_sse(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    except router_mod.GatewayError as exc:
        status, _, message = public_error(exc.status_code, exc.code)
        raise HTTPException(status, message) from None


@router.post("/api/keys/{key_id}/test/image")
async def api_key_test_image(
    request: Request,
    key_id: int,
    body: dict[str, Any] = Body(...),
    user: dict[str, Any] = Depends(auth.require_permission("keys:manage")),
) -> dict[str, Any]:
    from . import gateway_api, image_gateway

    client_ip = _req_ip(request)
    settings = await asyncio.to_thread(db.load_settings)
    prefix = str((settings.get("gateway") or {}).get("api_prefix") or "/v1").rstrip("/")
    endpoint = f"{prefix}/images/generations"

    payload_body = {
        "model": str(body.get("model") or "").strip(),
        "prompt": str(body.get("prompt") or "").strip(),
        "size": str(body.get("size") or "auto"),
        "quality": str(body.get("quality") or "auto"),
        "response_format": "b64_json",
        "output_format": "png",
        "n": 1,
        "stream": False,
    }

    try:
        key_info = await asyncio.to_thread(
            router_mod.precheck_gateway_key_id, key_id, user_id=user["id"], client_ip=client_ip
        )
        client_meta = client_detect.extract_client(request)
        key_info["_client"] = client_meta
        if isinstance(key_info.get("_history"), tuple) and len(key_info["_history"]) == 2 and client_meta:
            hist_base, hist_members = key_info["_history"]
            key_info["_history"] = ({**hist_base, "client": client_meta}, hist_members)

        model = image_gateway.validate(payload_body)
        await asyncio.to_thread(router_mod.finalize_gateway_request, key_info, model=model)
        group = await asyncio.to_thread(gateway_db.get_group, key_info["group_id"])
        if db.official_keys_enabled():
            await gateway_api._prefetch_models([
                m["account_id"] for m in (group or {}).get("members", []) if image_gateway.needs_warmup(m)
            ])

        bal_before = await asyncio.to_thread(platform_db.get_user_balance, user["id"])
        t0 = time.monotonic()
        res = await asyncio.to_thread(image_gateway.execute, payload_body, key_info, endpoint, client_ip)
        latency_ms = int((time.monotonic() - t0) * 1000)
        bal_after = await asyncio.to_thread(platform_db.get_user_balance, user["id"])
        cost_od = round(max(0.0, float(bal_before) - float(bal_after)), 8)
        b64 = ((res.get("data") or [{}])[0]).get("b64_json") or ""
        return {
            "ok": True,
            "endpoint": endpoint,
            "b64_json": b64,
            "created": res.get("created"),
            "latency_ms": latency_ms,
            "cost_od": cost_od,
            "balance_od": bal_after,
        }
    except router_mod.GatewayError as exc:
        status, _, message = public_error(exc.status_code, exc.code)
        raise HTTPException(status, message) from None
