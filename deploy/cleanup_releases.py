#!/usr/bin/env python3
"""Prune old release directories under a releases base directory.

Only directories named with 40 hex characters are candidates. The newest
--keep release directories (by mtime) are kept, and the directories currently
referenced by the active/candidate symlinks are never removed.
"""

import argparse
import os
import re
import shutil
import stat
import sys

HEX_RE = re.compile(r"^[0-9a-fA-F]{40}$")
PROTECTED_LINKS = ("active", "candidate")


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Clean up old release directories")
    parser.add_argument(
        "--base",
        default="/opt/signin-panel-releases",
        help="releases base directory (default: /opt/signin-panel-releases)",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=10,
        help="number of newest release directories to keep (default: 10)",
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


def _protected_targets(base):
    targets = set()
    for name in PROTECTED_LINKS:
        link = os.path.join(base, name)
        if os.path.lexists(link):
            targets.add(os.path.realpath(link))
    return targets


def _validate_removal_target(path, base_real):
    if os.path.islink(path):
        raise ValueError("refusing to remove symlink: %s" % path)
    if not os.path.isdir(path):
        raise ValueError("refusing to remove non-directory: %s" % path)
    real = os.path.realpath(path)
    if real == base_real:
        raise ValueError("refusing to remove base directory: %s" % path)
    try:
        inside = os.path.commonpath([base_real, real]) == base_real
    except ValueError:
        inside = False
    if not inside or os.path.dirname(real) != base_real:
        raise ValueError("refusing to remove path outside base: %s" % path)


def main(argv=None):
    args = _parse_args(argv)
    base = os.path.abspath(args.base)
    if not os.path.isdir(base):
        print("error: base directory does not exist: %s" % base, file=sys.stderr)
        return 1

    base_real = os.path.realpath(base)
    protected = _protected_targets(base)

    candidates = []
    with os.scandir(base) as entries:
        for entry in entries:
            if not HEX_RE.fullmatch(entry.name):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISDIR(st.st_mode):
                continue
            candidates.append((st.st_mtime, entry.name, entry.path))

    # Newest first, with name as a deterministic tie-breaker.
    candidates.sort(key=lambda item: (-item[0], item[1]))

    had_error = False
    for index, (_mtime, name, path) in enumerate(candidates):
        real = os.path.realpath(path)
        if index < args.keep or real in protected:
            print("kept %s" % path)
            continue
        if args.dry_run:
            print("would-remove %s" % path)
            continue
        try:
            _validate_removal_target(path, base_real)
            shutil.rmtree(path)
        except Exception as exc:  # keep cleaning remaining releases
            print("warning: failed to remove %s: %s" % (path, exc), file=sys.stderr)
            had_error = True
            continue
        print("removed %s" % path)

    return 1 if had_error else 0


if __name__ == "__main__":
    sys.exit(main())
