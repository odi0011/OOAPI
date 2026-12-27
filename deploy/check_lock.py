#!/usr/bin/env python3
"""Verify installed distributions in a Python interpreter against requirements.lock.

Only the standard library is used. The lock file lists exact runtime package
versions (one ``name==version`` per line); extra installed packages such as
pytest or pip are ignored, while missing or mismatched packages fail with
exit code 1.
"""

import argparse
import importlib.metadata
import os
import re
import subprocess
import sys

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+!-]*$")
LOCK_LINE_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"(?:\[[A-Za-z0-9._,\s-]+\])?"
    r"\s*==\s*(?P<version>[A-Za-z0-9][A-Za-z0-9._+!-]*)$"
)


class LockError(ValueError):
    """Raised when a lock file is missing or malformed."""


def normalize_name(name):
    """Normalize a distribution name per PEP 503 (-/_/case-insensitive)."""
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def parse_lock(path):
    """Parse a lock file into a normalized-name -> version mapping."""
    requirements = {}
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError as exc:
        raise LockError("cannot read lock file %s: %s" % (path, exc)) from exc

    for lineno, raw in enumerate(lines, 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = LOCK_LINE_RE.fullmatch(line)
        if not match:
            raise LockError(
                "%s:%d: expected 'name==exact-version', got %r"
                % (path, lineno, raw.rstrip("\n"))
            )
        name = normalize_name(match.group("name"))
        version = match.group("version")
        if not NAME_RE.fullmatch(match.group("name")) or not VERSION_RE.fullmatch(version):
            raise LockError("%s:%d: invalid package name or version" % (path, lineno))
        if name in requirements:
            if requirements[name] != version:
                raise LockError(
                    "%s:%d: conflicting versions for %s (%s and %s)"
                    % (path, lineno, name, requirements[name], version)
                )
            continue
        requirements[name] = version

    if not requirements:
        raise LockError("lock file %s contains no packages" % path)
    return requirements


def collect_installed(distributions=None):
    """Return normalized-name -> installed version for the given distributions."""
    if distributions is None:
        distributions = importlib.metadata.distributions()
    installed = {}
    for dist in distributions:
        try:
            name = dist.metadata["Name"]
        except (KeyError, TypeError):
            continue
        if not name:
            continue
        installed[normalize_name(name)] = str(dist.version)
    return installed


def compare_requirements(required, installed):
    """Return (missing, mismatched) lists for required vs installed versions.

    missing: [(name, expected_version)]
    mismatched: [(name, expected_version, installed_version)]
    Extra installed packages are intentionally ignored.
    """
    missing = []
    mismatched = []
    for name in sorted(required):
        expected = required[name]
        actual = installed.get(name)
        if actual is None:
            missing.append((name, expected))
        elif actual != expected:
            mismatched.append((name, expected, actual))
    return missing, mismatched


def run_check(lock_path, distributions=None, out=None, err=None):
    """Check a lock file against installed distributions and return exit code."""
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        required = parse_lock(lock_path)
    except LockError as exc:
        print("error: %s" % exc, file=err)
        return 2

    installed = collect_installed(distributions)
    missing, mismatched = compare_requirements(required, installed)

    for name, expected in missing:
        print("missing: %s==%s is not installed" % (name, expected), file=err)
    for name, expected, actual in mismatched:
        print(
            "mismatch: %s: lock requires %s, installed %s" % (name, expected, actual),
            file=err,
        )
    if missing or mismatched:
        print(
            "dependency lock check failed: %d missing, %d mismatched (%s)"
            % (len(missing), len(mismatched), lock_path),
            file=err,
        )
        return 1

    print("dependency lock ok: %d packages match (%s)" % (len(required), lock_path), file=out)
    return 0


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Check installed packages in this Python against requirements.lock"
    )
    parser.add_argument(
        "--lock",
        default="requirements.lock",
        help="path to requirements.lock (default: requirements.lock)",
    )
    parser.add_argument(
        "--python",
        help="target interpreter: forward this check to that Python executable",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    if args.python:
        cmd = [
            args.python,
            os.path.abspath(__file__),
            "--lock",
            os.path.abspath(args.lock),
        ]
        try:
            return subprocess.call(cmd)
        except OSError as exc:
            print("error: cannot run target interpreter %s: %s" % (args.python, exc), file=sys.stderr)
            return 2
    return run_check(args.lock)


if __name__ == "__main__":
    sys.exit(main())
