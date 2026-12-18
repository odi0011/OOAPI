"""Read-only, point-in-time safety check before switching community releases.

Exit 0: observed idle; 1: occupied/active; 2: indeterminate. Does not
pause joins or hold a lock across deployment. Does not print private data.
"""
import argparse
import json
from pathlib import Path
import sqlite3
from contextlib import closing


def inspect_idle(data_dir):
    """Return (exit code, public diagnostic). A missing/invalid DB never passes."""
    path = Path(data_dir).resolve() / "community.sqlite"
    if not path.is_file():
        return 2, "UNKNOWN: community.sqlite missing; verify the service data directory and first-use status"
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            rows = conn.execute("SELECT k,v FROM kv WHERE k IN ('room','room2') ORDER BY k").fetchall()
            if not rows:
                return 2, "UNKNOWN: no recognized room snapshot"
            status = []
            busy = False
            for key, value in rows:
                room = json.loads(value)
                if not isinstance(room, dict):
                    return 2, f"UNKNOWN: invalid {key} snapshot"
                phase, stage = room.get("phase"), room.get("stage")
                seats, queue = room.get("seats"), room.get("queue")
                if phase not in ("waiting", "playing", "cooldown") or not isinstance(stage, str):
                    return 2, f"UNKNOWN: invalid {key} phase/stage"
                if not isinstance(seats, list) or not isinstance(queue, list):
                    return 2, f"UNKNOWN: invalid {key} seats/queue"
                if phase == "waiting" and stage:
                    return 2, f"UNKNOWN: contradictory {key} waiting snapshot"
                busy |= phase != "waiting" or bool(seats) or bool(queue)
                status.append(f"{key}: {phase}, {len(seats)} seated, {len(queue)} queued")
            return (1 if busy else 0), ("BUSY: " if busy else "IDLE: ") + "; ".join(status)
    except (sqlite3.Error, ValueError, TypeError, OSError):
        return 2, "UNKNOWN: locked, unreadable, or invalid community database; do not switch"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True,
                        help="Exact active SIGNIN_PANEL_DATA_DIR (no implicit default)")
    code, msg = inspect_idle(parser.parse_args().data_dir)
    print(msg)
    raise SystemExit(code)
