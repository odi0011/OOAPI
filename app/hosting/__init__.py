"""New hosting domain package.

Phase T1a is additive only: the legacy hosting code still owns all live writes.
"""

from .migrate import migrate_legacy
from .schema import ensure_schema
from .state import (
    LEGAL_TRANSITIONS,
    HostingStateError,
    can_transition,
    transition,
)

__all__ = [
    "HostingStateError",
    "LEGAL_TRANSITIONS",
    "can_transition",
    "ensure_schema",
    "migrate_legacy",
    "transition",
]
