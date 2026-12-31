"""中转站多 Key 选择、倍率排序与模型合并（纯函数，不含网络请求）。"""

from __future__ import annotations

from typing import Any

from . import gateway_media


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _sort_key(item: tuple[int, dict[str, Any]], active_id: str | None) -> tuple[bool, float, int, int]:
    index, entry = item
    multiplier = _number(entry.get("multiplier"))
    return (
        multiplier is None,
        multiplier if multiplier is not None else 0.0,
        0 if active_id and str(entry.get("id")) == active_id else 1,
        index,
    )


def sorted_candidates(credential: dict[str, Any]) -> list[dict[str, Any]]:
    """Return bound relay API keys ordered by effective multiplier (lowest first)."""
    raw = credential.get("relay_keys")
    active_id = str(credential.get("active_key_id") or "") or None
    api_key = str(credential.get("api_key") or "").strip()
    entries: list[dict[str, Any]] = []
    if isinstance(raw, list) and raw:
        bound_ids = [str(item) for item in (credential.get("bound_key_ids") or [])]
        if not bound_ids and active_id:
            bound_ids = [active_id]
        by_id: dict[str, dict[str, Any]] = {}
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            if not key:
                continue
            kid = str(item.get("id") or index)
            by_id[kid] = {
                "id": kid,
                "name": str(item.get("name") or item.get("group") or f"Key {index + 1}")[:60],
                "key": key,
                "group": str(item.get("group") or ""),
                "platform": str(item.get("platform") or ""),
                "multiplier": _number(item.get("multiplier")),
            }
        for kid in bound_ids:
            entry = by_id.get(kid)
            if entry:
                entries.append(entry)
        if not entries and api_key:
            matched = next((item for item in by_id.values() if item["key"] == api_key), None)
            if matched:
                entries.append(matched)
    if not entries and api_key:
        entries.append({
            "id": active_id or "active",
            "name": str(credential.get("key_name") or "默认 Key")[:60],
            "key": api_key,
            "group": str(credential.get("key_group") or ""),
            "platform": str(credential.get("key_platform") or ""),
            "multiplier": _number(credential.get("key_multiplier")),
        })
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in sorted(enumerate(entries), key=lambda pair: _sort_key(pair, active_id)):
        if entry[1]["key"] in seen:
            continue
        seen.add(entry[1]["key"])
        deduped.append(entry[1])
    return deduped


def bound_multipliers(credential: dict[str, Any]) -> list[float]:
    """Unique numeric multipliers of currently bound keys, sorted ascending."""
    entries = sorted_candidates(credential)
    values = {v for entry in entries if (v := _number(entry.get("multiplier"))) is not None}
    return sorted(values)


def cheapest_active_id(keys: list[dict[str, Any]], bound_ids: list[str], preferred: str | None = None) -> str | None:
    by_id = {str(item.get("id")): item for item in keys if isinstance(item, dict) and item.get("id") is not None}
    valid = [str(kid) for kid in bound_ids if str(kid) in by_id]
    if not valid:
        return None
    priced = [(v, kid) for kid in valid if (v := _number(by_id[kid].get("multiplier"))) is not None]
    if priced:
        best = min(value for value, _ in priced)
        cheapest = [kid for value, kid in priced if value == best]
        if preferred in cheapest:
            return preferred
        return cheapest[0]
    if preferred in valid:
        return preferred
    return valid[0]


def merge_model_catalog(
    per_key: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    all_candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, list[str]], bool]:
    """Deduplicate per-key models and build ordered key routes for each model.

    Routes are ordered by the candidates list (already lowest multiplier first).
    Public model multipliers are only exposed when bound keys have different rates.
    """
    order = {str(c.get("id")): index for index, c in enumerate(all_candidates)}
    multiplier_by_id = {str(c.get("id")): _number(c.get("multiplier")) for c in all_candidates}
    distinct_rates = {v for v in multiplier_by_id.values() if v is not None}
    show_multiplier = len(all_candidates) > 1 and (
        len(distinct_rates) > 1 or any(value is None for value in multiplier_by_id.values()))
    merged: dict[str, dict[str, Any]] = {}
    supported: dict[str, list[str]] = {}
    flags: dict[str, list[dict]] = {}
    for candidate, rows in per_key:
        cid = str(candidate.get("id"))
        for row in rows:
            mid = str(row.get("id") or "").strip()
            if not mid:
                continue
            merge_key = mid.lower()
            flags.setdefault(merge_key, []).append(gateway_media.declarations(row))
            current = merged.get(merge_key)
            if current is None:
                current = {
                    "id": mid,
                    "name": str(row.get("name") or mid),
                    "context_length": row.get("context_length"),
                }
                for field in ("max_output_tokens", "shared_context_tokens"):
                    if row.get(field):
                        current[field] = row[field]
                merged[merge_key] = current
            else:
                if row.get("name") and (not current.get("name") or current["name"] == current["id"]):
                    current["name"] = str(row["name"])
                if current.get("context_length") in (None, 0) and row.get("context_length"):
                    current["context_length"] = row["context_length"]
            # A relay may rotate several keys for one native ID. A conflicting
            # limit cannot be treated as a known property of that ID.
            for field in ("max_output_tokens", "shared_context_tokens"):
                if row.get(field) != current.get(field):
                    current.pop(field, None)
            ids = supported.setdefault(mid.lower(), [])
            if cid not in ids:
                ids.append(cid)
    routes: dict[str, list[str]] = {}
    models: list[dict[str, Any]] = []
    for mid, record in merged.items():
        ids = sorted(supported.get(mid, []), key=lambda cid: order.get(cid, 10**6))
        routes[mid] = ids
        # Input can use any bound key with support. Only a unanimous negative
        # excludes the model. Dispatch rechecks every key before an HTTP call.
        for field in gateway_media.FIELDS.values():
            states = [row.get(field) for row in flags[mid]]
            if True in states:
                record[field] = True
            elif all(value is False for value in states):
                record[field] = False
        item = dict(record)
        if show_multiplier:
            prices = [multiplier_by_id[cid] for cid in ids if multiplier_by_id.get(cid) is not None]
            if prices:
                item["multiplier"] = min(prices)
        models.append(item)
    return models, routes, show_multiplier
