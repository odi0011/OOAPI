"""Hosting policy normalization and per-app effective policy (phase-three task 4).

Canonical shape::

    {
        "fee": 5,
        "limit": 0,
        "apps": [],
        "settlement_hours": 24,
        "auto_approve": False,
        "per_user_limit": 0,
        "reject_cooldown_hours": 0,
        "apps_policy": {
            "workbuddy": {
                "fee": 5,
                "enabled": True,
                "auto_approve": False,
                "min_balance": 0,
                "max_concurrency": None,
            }
        },
    }

``apps_policy`` entries always contain all five fields.  Missing fields are
resolved when normalizing: ``fee`` inherits the global fee, ``enabled``
defaults to whether the app is in ``apps``, ``auto_approve`` inherits the
global switch, ``min_balance`` defaults to 0, and ``max_concurrency`` defaults
to ``None`` (no extra limit beyond the account's own concurrency limit).
"""

from __future__ import annotations

import math
from typing import Any, Mapping

DEFAULT_FEE = 5
DEFAULT_LIMIT = 0
DEFAULT_SETTLEMENT_HOURS = 24
DEFAULT_AUTO_APPROVE = False
DEFAULT_REJECT_COOLDOWN_HOURS = 0
DEFAULT_MIN_BALANCE = 0

APP_POLICY_FIELDS = (
    "fee",
    "enabled",
    "auto_approve",
    "min_balance",
    "max_concurrency",
)

DEFAULT_POLICY: dict[str, Any] = {
    "fee": DEFAULT_FEE,
    "limit": DEFAULT_LIMIT,
    "apps": [],
    "settlement_hours": DEFAULT_SETTLEMENT_HOURS,
    "auto_approve": DEFAULT_AUTO_APPROVE,
    "per_user_limit": DEFAULT_LIMIT,
    "reject_cooldown_hours": DEFAULT_REJECT_COOLDOWN_HOURS,
    "apps_policy": {},
}


def _is_number(value: Any) -> bool:
    return (
        type(value) in (int, float)
        and math.isfinite(value)
    )


def _is_fee(value: Any) -> bool:
    return _is_number(value) and 0 <= value <= 100


def _is_nonneg_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _is_hours(value: Any) -> bool:
    return _is_number(value) and 0 <= value <= 720


def _is_min_balance(value: Any) -> bool:
    return _is_number(value) and value >= 0


def _is_max_concurrency(value: Any) -> bool:
    return type(value) is int and 1 <= value <= 10


def _provider_apps() -> set[str]:
    try:
        from .. import providers
        apps = providers.APPS
        if isinstance(apps, Mapping):
            return {str(key) for key in apps.keys()}
    except Exception:
        pass
    return set()


def _valid_apps_set(valid_apps: Any) -> set[str]:
    if isinstance(valid_apps, Mapping):
        values = valid_apps.keys()
    elif isinstance(valid_apps, (list, tuple, set, frozenset)):
        values = valid_apps
    else:
        try:
            values = list(valid_apps)
        except Exception:
            values = []
    return {value for value in values if isinstance(value, str) and value}


def _normalize_apps(raw_apps: Any, valid_apps: set[str] | None = None) -> list[str]:
    if not isinstance(raw_apps, (list, tuple)):
        return []
    known = _provider_apps() if valid_apps is None else valid_apps
    result: list[str] = []
    seen: set[str] = set()
    for item in raw_apps:
        if not isinstance(item, str) or item not in known or item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


def _normalize_app_entry(
    item: Mapping[str, Any],
    *,
    app: str,
    apps: list[str],
    fee: Any,
    auto_approve: bool,
) -> dict[str, Any]:
    raw_fee = item.get("fee")
    raw_enabled = item.get("enabled")
    raw_auto = item.get("auto_approve")
    raw_min = item.get("min_balance")
    raw_max = item.get("max_concurrency")
    return {
        "fee": raw_fee if _is_fee(raw_fee) else fee,
        "enabled": raw_enabled if type(raw_enabled) is bool else app in apps,
        "auto_approve": raw_auto if type(raw_auto) is bool else auto_approve,
        "min_balance": raw_min if _is_min_balance(raw_min) else DEFAULT_MIN_BALANCE,
        "max_concurrency": raw_max if _is_max_concurrency(raw_max) else None,
    }


def normalize_policy(raw: Any) -> dict[str, Any]:
    """Return a complete canonical policy, tolerating legacy/corrupt input."""
    data: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}

    raw_fee = data.get("fee")
    fee = raw_fee if _is_fee(raw_fee) else DEFAULT_FEE

    raw_limit = data.get("limit")
    limit = raw_limit if _is_nonneg_int(raw_limit) else DEFAULT_LIMIT

    raw_per_user = data.get("per_user_limit")
    per_user_limit = raw_per_user if _is_nonneg_int(raw_per_user) else limit

    apps = _normalize_apps(data.get("apps"))

    raw_hours = data.get("settlement_hours")
    settlement_hours = raw_hours if _is_hours(raw_hours) else DEFAULT_SETTLEMENT_HOURS

    raw_auto = data.get("auto_approve")
    auto_approve = raw_auto if type(raw_auto) is bool else DEFAULT_AUTO_APPROVE

    raw_cooldown = data.get("reject_cooldown_hours")
    reject_cooldown = (
        raw_cooldown if _is_hours(raw_cooldown) else DEFAULT_REJECT_COOLDOWN_HOURS
    )

    apps_policy: dict[str, dict[str, Any]] = {}
    raw_apps_policy = data.get("apps_policy")
    if isinstance(raw_apps_policy, Mapping):
        known_apps = _provider_apps()
        for app, item in raw_apps_policy.items():
            if not isinstance(app, str) or app not in known_apps:
                continue
            if not isinstance(item, Mapping):
                continue
            apps_policy[app] = _normalize_app_entry(
                item,
                app=app,
                apps=apps,
                fee=fee,
                auto_approve=auto_approve,
            )

    return {
        "fee": fee,
        "limit": limit,
        "apps": apps,
        "settlement_hours": settlement_hours,
        "auto_approve": auto_approve,
        "per_user_limit": per_user_limit,
        "reject_cooldown_hours": reject_cooldown,
        "apps_policy": apps_policy,
    }


def validate_policy(body: Any, valid_apps: Any) -> dict[str, Any]:
    """Strictly validate an admin policy body and return its canonical shape.

    Missing top-level fields take their defaults so legacy ``{fee, limit, apps,
    settlement_hours}`` requests remain valid.  Unknown top-level keys are
    ignored for backward compatibility (the legacy UI posts ``groups``), while
    unknown fields inside an ``apps_policy`` entry are rejected.
    """
    if not isinstance(body, Mapping):
        raise ValueError("托管策略必须是对象")
    known_apps = _valid_apps_set(valid_apps)

    if "fee" in body:
        fee = body["fee"]
        if not _is_fee(fee):
            raise ValueError("手续费 fee 必须是 0-100 的有限数值")
    else:
        fee = DEFAULT_FEE

    if "limit" in body:
        limit = body["limit"]
        if not _is_nonneg_int(limit):
            raise ValueError("账户上限 limit 必须是非负整数")
    else:
        limit = DEFAULT_LIMIT

    if "per_user_limit" in body:
        per_user_limit = body["per_user_limit"]
        if not _is_nonneg_int(per_user_limit):
            raise ValueError("每用户上限 per_user_limit 必须是非负整数")
    else:
        per_user_limit = limit

    if "apps" in body:
        raw_apps = body["apps"]
        if not isinstance(raw_apps, list):
            raise ValueError("应用列表 apps 必须是列表")
        apps: list[str] = []
        seen: set[str] = set()
        for item in raw_apps:
            if not isinstance(item, str) or item not in known_apps:
                raise ValueError(f"应用列表 apps 包含非法应用：{item}")
            if item not in seen:
                seen.add(item)
                apps.append(item)
    else:
        apps = []

    if "settlement_hours" in body:
        settlement_hours = body["settlement_hours"]
        if not _is_hours(settlement_hours):
            raise ValueError("结算周期 settlement_hours 必须是 0-720 的有限数值")
    else:
        settlement_hours = DEFAULT_SETTLEMENT_HOURS

    if "auto_approve" in body:
        auto_approve = body["auto_approve"]
        if type(auto_approve) is not bool:
            raise ValueError("自动通过开关 auto_approve 必须是布尔值")
    else:
        auto_approve = DEFAULT_AUTO_APPROVE

    if "reject_cooldown_hours" in body:
        reject_cooldown = body["reject_cooldown_hours"]
        if not _is_hours(reject_cooldown):
            raise ValueError("驳回冷却时间 reject_cooldown_hours 必须是 0-720 的有限数值")
    else:
        reject_cooldown = DEFAULT_REJECT_COOLDOWN_HOURS

    apps_policy: dict[str, dict[str, Any]] = {}
    if "apps_policy" in body:
        raw_apps_policy = body["apps_policy"]
        if not isinstance(raw_apps_policy, dict):
            raise ValueError("按应用策略 apps_policy 必须是对象")
        for app, item in raw_apps_policy.items():
            if not isinstance(app, str) or app not in known_apps:
                raise ValueError(f"按应用策略 apps_policy 包含非法应用：{app}")
            if not isinstance(item, dict):
                raise ValueError(f"应用 {app} 的托管策略必须是对象")
            unknown = [key for key in item if key not in APP_POLICY_FIELDS]
            if unknown:
                raise ValueError(
                    f"应用 {app} 的托管策略包含未知字段：" + ",".join(str(k) for k in unknown)
                )
            if "fee" in item and not _is_fee(item["fee"]):
                raise ValueError(f"应用 {app} 的手续费 fee 必须是 0-100 的有限数值")
            if "enabled" in item and type(item["enabled"]) is not bool:
                raise ValueError(f"应用 {app} 的 enabled 必须是布尔值")
            if "auto_approve" in item and type(item["auto_approve"]) is not bool:
                raise ValueError(f"应用 {app} 的 auto_approve 必须是布尔值")
            if "min_balance" in item and not _is_min_balance(item["min_balance"]):
                raise ValueError(f"应用 {app} 的 min_balance 必须是非负有限数值")
            if "max_concurrency" in item and not _is_max_concurrency(item["max_concurrency"]):
                raise ValueError(f"应用 {app} 的 max_concurrency 必须是 1-10 的整数")
            apps_policy[app] = {
                "fee": item["fee"] if "fee" in item else fee,
                "enabled": item["enabled"] if "enabled" in item else app in apps,
                "auto_approve": (
                    item["auto_approve"] if "auto_approve" in item else auto_approve
                ),
                "min_balance": (
                    item["min_balance"] if "min_balance" in item else DEFAULT_MIN_BALANCE
                ),
                "max_concurrency": (
                    item["max_concurrency"] if "max_concurrency" in item else None
                ),
            }
    else:
        apps_policy = {}

    return {
        "fee": fee,
        "limit": limit,
        "apps": apps,
        "settlement_hours": settlement_hours,
        "auto_approve": auto_approve,
        "per_user_limit": per_user_limit,
        "reject_cooldown_hours": reject_cooldown,
        "apps_policy": apps_policy,
    }


def app_policy(cfg: Any, app: str) -> dict[str, Any]:
    """Return the effective policy for one app on top of a global policy."""
    data: Mapping[str, Any] = cfg if isinstance(cfg, Mapping) else {}

    raw_fee = data.get("fee")
    fee = raw_fee if _is_fee(raw_fee) else DEFAULT_FEE

    raw_apps = data.get("apps")
    apps = (
        [item for item in raw_apps if isinstance(item, str)]
        if isinstance(raw_apps, (list, tuple))
        else []
    )
    enabled = app in apps

    raw_auto = data.get("auto_approve")
    auto_approve = raw_auto if type(raw_auto) is bool else DEFAULT_AUTO_APPROVE
    min_balance: int | float = DEFAULT_MIN_BALANCE
    max_concurrency: int | None = None

    raw_apps_policy = data.get("apps_policy")
    entry = raw_apps_policy.get(app) if isinstance(raw_apps_policy, Mapping) else None
    if isinstance(entry, Mapping):
        raw_entry_fee = entry.get("fee")
        if _is_fee(raw_entry_fee):
            fee = raw_entry_fee
        raw_enabled = entry.get("enabled")
        if type(raw_enabled) is bool:
            enabled = raw_enabled
        raw_entry_auto = entry.get("auto_approve")
        if type(raw_entry_auto) is bool:
            auto_approve = raw_entry_auto
        raw_min = entry.get("min_balance")
        if _is_min_balance(raw_min):
            min_balance = raw_min
        raw_max = entry.get("max_concurrency")
        if _is_max_concurrency(raw_max):
            max_concurrency = raw_max

    return {
        "fee": fee,
        "enabled": enabled,
        "auto_approve": auto_approve,
        "min_balance": min_balance,
        "max_concurrency": max_concurrency,
    }


__all__ = [
    "APP_POLICY_FIELDS",
    "DEFAULT_POLICY",
    "app_policy",
    "normalize_policy",
    "validate_policy",
]
