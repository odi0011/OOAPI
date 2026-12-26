"""New hosting domain package.

Phase T1a is additive only: the legacy hosting code still owns all live writes.
"""

from .budget import (
    HOLD_TTL_SECONDS,
    HostingBudgetError,
    daily_usage,
    effective_daily_budget,
    expire_holds,
    release,
    remaining_budget,
    reserve,
    settle,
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
from .quality import neutral_quality, quality_score, quality_scores
from .schema import ensure_schema
from .state import (
    LEGAL_TRANSITIONS,
    HostingStateError,
    can_transition,
    transition,
)

__all__ = [
    "HOLD_TTL_SECONDS",
    "HostingBudgetError",
    "HostingLedgerError",
    "HostingLedgerNotFound",
    "HostingStateError",
    "LEGAL_TRANSITIONS",
    "admin_earnings",
    "can_transition",
    "daily_usage",
    "effective_daily_budget",
    "ensure_schema",
    "expire_holds",
    "list_detailed_entries",
    "list_entries",
    "mature_pending",
    "migrate_legacy",
    "neutral_quality",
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
    "settlement_available_at",
    "remaining_budget",
    "reserve",
    "settle",
    "transition",
]
