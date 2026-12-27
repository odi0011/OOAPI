"""New hosting domain package.

Phase T1a is additive only: the legacy hosting code still owns all live writes.
"""

from .budget import (
    HOLD_TTL_SECONDS,
    HostingBudgetError,
    SUBSCRIPTION_DAILY_BUDGET_CAP_OD,
    SUBSCRIPTION_REFERENCE_DAYS,
    SUBSCRIPTION_REFERENCE_DEFAULT_OD,
    daily_usage,
    effective_daily_budget,
    expire_holds,
    release,
    remaining_budget,
    reserve,
    settle,
)
from .degraded import (
    DEFAULT_THRESHOLDS,
    evaluate_account,
    evaluate_all,
    normalize_thresholds,
    review_flags,
)
from .ledger import (
    HostingLedgerError,
    HostingLedgerNotFound,
    admin_earnings,
    list_detailed_entries,
    list_entries,
    mature_pending,
    owner_daily,
    owner_earnings,
    owner_summary,
    owner_totals,
    platform_summary,
    recent_refunds,
    record_earn,
    refund_earn,
    settlement_available_at,
)
from .migrate import migrate_legacy
from .policy import (
    APP_POLICY_FIELDS,
    DEFAULT_POLICY,
    app_policy,
    normalize_policy,
    validate_policy,
)
from .precheck import latest_precheck, latest_prechecks, run_precheck
from .quality import neutral_quality, quality_score, quality_scores
from .schema import ensure_schema
from .state import (
    LEGAL_TRANSITIONS,
    HostingStateError,
    can_transition,
    transition,
)

__all__ = [
    "APP_POLICY_FIELDS",
    "DEFAULT_POLICY",
    "DEFAULT_THRESHOLDS",
    "HOLD_TTL_SECONDS",
    "HostingBudgetError",
    "HostingLedgerError",
    "HostingLedgerNotFound",
    "HostingStateError",
    "LEGAL_TRANSITIONS",
    "SUBSCRIPTION_DAILY_BUDGET_CAP_OD",
    "SUBSCRIPTION_REFERENCE_DAYS",
    "SUBSCRIPTION_REFERENCE_DEFAULT_OD",
    "admin_earnings",
    "app_policy",
    "normalize_policy",
    "validate_policy",
    "can_transition",
    "daily_usage",
    "effective_daily_budget",
    "ensure_schema",
    "evaluate_account",
    "evaluate_all",
    "expire_holds",
    "list_detailed_entries",
    "list_entries",
    "latest_precheck",
    "latest_prechecks",
    "mature_pending",
    "migrate_legacy",
    "neutral_quality",
    "normalize_thresholds",
    "owner_daily",
    "owner_earnings",
    "owner_summary",
    "owner_totals",
    "platform_summary",
    "quality_score",
    "quality_scores",
    "recent_refunds",
    "record_earn",
    "refund_earn",
    "release",
    "review_flags",
    "settlement_available_at",
    "remaining_budget",
    "reserve",
    "run_precheck",
    "settle",
    "transition",
]
