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
from .migrate import migrate_legacy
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
    "HostingStateError",
    "LEGAL_TRANSITIONS",
    "can_transition",
    "daily_usage",
    "effective_daily_budget",
    "ensure_schema",
    "expire_holds",
    "migrate_legacy",
    "release",
    "remaining_budget",
    "reserve",
    "settle",
    "transition",
]
