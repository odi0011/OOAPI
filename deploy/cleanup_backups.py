#!/usr/bin/env python3
"""Prune old timestamped backup directories under a backups base directory.

Only directories directly under --base named YYYYMMDD-HHMMSS (a valid
date/time) are candidates. The newest --keep timestamp directories are kept;
non-timestamp entries (such as auto or *.bak), files, and symlinks are never
removed. Symlinks are never followed when estimating size or deleting.
"""

import argparse
import datetime
import os
import re
import shutil
import stat
import sys

TIMESTAMP_RE = re.compile(r"^\d{8}-\d{6}$")
TIMESTAMP_FORMAT = "%Y%m%d-%H%M%S"


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Clean up old timestamped backup directories"
    )
    parser.add_argument(
        "--base",
        default="/root/odai-backups",
        help="backup base directory (default: %(default)s)",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=10,
        help="number of newest timestamped backup directories to keep "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would be removed without deleting anything",
    )
    args = parser.parse_args(argv)
    if args.keep < 1:
        parser.error("--keep must be at least 1")
    return args


def _parse_backup_time(name):
    if not TIMESTAMP_RE.fullmatch(name):
        return None
    try:
        return datetime.datetime.strptime(name, TIMESTAMP_FORMAT)
    except ValueError:
        return None


def _validate_removal_target(path, base_real):
    if os.path.islink(path):
        raise ValueError("refusing to remove symlink: %s" % path)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError("refusing to remove non-directory: %s" % path)
    real = os.path.realpath(path)
    if real == base_real:
        raise ValueError("refusing to remove base directory: %s" % path)
    if os.path.dirname(real) != base_real:
        raise ValueError("refusing to remove path outside base: %s" % path)


def _estimate_bytes(path):
    total = 0
    for root, dirs, files in os.walk(path, topdown=True, followlinks=False):
        dirs[:] = [
            name
            for name in dirs
            if not os.path.islink(os.path.join(root, name))
        ]
        for name in files:
            full = os.path.join(root, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total


def main(argv=None):
    args = _parse_args(argv)
    base = os.path.abspath(args.base)
    if not os.path.isdir(base):
        print(
            "error: base directory does not exist: %s" % base,
            file=sys.stderr,
        )
        return 1

    base_real = os.path.realpath(base)

    candidates = []
    with os.scandir(base) as entries:
        for entry in entries:
            parsed = _parse_backup_time(entry.name)
            if parsed is None:
                continue
            if entry.is_symlink():
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISDIR(st.st_mode):
                continue
            candidates.append((parsed, entry.name, entry.path))

    # Newest first, with name as a deterministic tie-breaker.
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)

    kept = 0
    removed = 0
    would_remove = 0
    freed_bytes = 0
    had_error = False
    for index, (_parsed, _name, path) in enumerate(candidates):
        if index < args.keep:
            kept += 1
            print("kept %s" % path)
            continue
        if args.dry_run:
            would_remove += 1
            freed_bytes += _estimate_bytes(path)
            print("would-remove %s" % path)
            continue
        try:
            _validate_removal_target(path, base_real)
            size = _estimate_bytes(path)
            shutil.rmtree(path)
        except Exception as exc:  # keep cleaning remaining backups
            print(
                "warning: failed to remove %s: %s" % (path, exc),
                file=sys.stderr,
            )
            had_error = True
            continue
        removed += 1
        freed_bytes += size
        print("removed %s" % path)

    if args.dry_run:
        print(
            "summary: kept=%d removed=%d would_remove=%d freed_bytes=%d"
            % (kept, removed, would_remove, freed_bytes)
        )
    else:
        print(
            "summary: kept=%d removed=%d freed_bytes=%d"
            % (kept, removed, freed_bytes)
        )
    return 1 if had_error else 0


if __name__ == "__main__":
    sys.exit(main())
