#!/usr/bin/env python3
"""Read-only aggregate billing consistency audit for a local/copied panel DB.

Outputs only aggregate counts, sums and statuses. It never prints user rows,
API keys, credentials or other per-record identifiers.

Exit codes:
  0  all checks ok
  1  at least one warn (no fail)
  2  at least one fail
  3  input/read error
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import billing_audit  # noqa: E402


def _default_db() -> Path:
    data_dir = Path(os.environ.get("SIGNIN_PANEL_DATA_DIR") or (ROOT / "data"))
    return data_dir / "panel.db"


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description=(
            "Read-only aggregate billing reconciliation for an odai panel SQLite DB. "
            "Prints only aggregate numbers/statuses. Exit: 0 ok, 1 warn, 2 fail, 3 error."
        )
    )
    parser.add_argument(
        "--db",
        default=str(_default_db()),
        help="panel.db path (uses configured PostgreSQL for the active data directory)",
    )
    parser.add_argument(
        "--now",
        type=float,
        default=None,
        help="override current epoch seconds for deterministic due/expiry checks",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json", "both"),
        default="text",
        help="output format (default: text human-readable summary)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="shorthand for --format json",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    fmt = "json" if args.json else args.format
    try:
        report = billing_audit.collect_report(args.db, now=args.now)
    except (FileNotFoundError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"billing audit failed: {type(exc).__name__}", file=sys.stderr)
        return billing_audit.EXIT_ERROR
    if fmt in ("json", "both"):
        print(json.dumps(report, ensure_ascii=False, indent=2))
    if fmt == "both":
        print()
    if fmt in ("text", "both"):
        print(billing_audit.format_text(report), end="")
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
