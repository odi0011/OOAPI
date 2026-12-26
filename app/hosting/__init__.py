"""New hosting domain package.

Phase T1a is additive only: the legacy hosting code still owns all live writes.
"""

from .migrate import migrate_legacy
from .schema import ensure_schema

__all__ = ["ensure_schema", "migrate_legacy"]
