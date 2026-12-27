#!/usr/bin/env python3
"""Verify installed distributions in a Python interpreter against requirements.lock.

Only the standard library is used. The lock file lists exact runtime package
versions (one ``name==version`` per line); extra installed packages such as
pytest or pip are ignored, while missing or mismatched packages fail with
exit code 1. Optionally, ``--requirements`` also verifies that every direct
``name>=version`` lower bound is satisfied by the locked version (missing or
too-old locked packages fail with exit code 1; malformed files fail with
exit code 2).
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
REQUIREMENT_LINE_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"(?:\[[A-Za-z0-9._,\s-]+\])?"
    r"\s*>=\s*(?P<version>[A-Za-z0-9][A-Za-z0-9._+!-]*)$"
)


class LockError(ValueError):
    """Raised when a lock file is missing or malformed."""


class RequirementError(ValueError):
    """Raised when a requirements file is missing or malformed."""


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


def parse_requirements(path):
    """Parse direct ``name[extras]>=version`` lower bounds from requirements.txt."""
    requirements = {}
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError as exc:
        raise RequirementError(
            "cannot read requirements file %s: %s" % (path, exc)
        ) from exc

    for lineno, raw in enumerate(lines, 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = REQUIREMENT_LINE_RE.fullmatch(line)
        if not match:
            raise RequirementError(
                "%s:%d: expected 'name>=minimum-version', got %r"
                % (path, lineno, raw.rstrip("\n"))
            )
        name = normalize_name(match.group("name"))
        version = match.group("version")
        if not NAME_RE.fullmatch(match.group("name")) or not VERSION_RE.fullmatch(version):
            raise RequirementError(
                "%s:%d: invalid package name or version" % (path, lineno)
            )
        if name in requirements:
            if requirements[name] != version:
                raise RequirementError(
                    "%s:%d: conflicting lower bounds for %s (%s and %s)"
                    % (path, lineno, name, requirements[name], version)
                )
            continue
        requirements[name] = version

    if not requirements:
        raise RequirementError("requirements file %s contains no requirements" % path)
    return requirements


def parse_version(version):
    """Parse a dot-separated version into comparable components.

    Numeric segments compare numerically. Non-numeric segments are handled
    conservatively: they sort below numeric segments at the same position so
    suffix-marked versions (for example ``1.0rc1`` or ``1.0.post1``) do not
    satisfy a plain numeric floor at that position. Two non-numeric segments
    compare case-insensitively as strings.
    """
    parts = []
    for raw in version.strip().split("."):
        if raw.isdigit():
            parts.append((1, int(raw), ""))
        else:
            parts.append((0, 0, raw.lower()))
    return parts


def compare_versions(left, right):
    """Return -1, 0, or 1 comparing two dot-separated versions.

    Missing trailing segments count as numeric zero, so ``0.169`` equals
    ``0.169.0`` while ``8.3`` is less than ``8.3.1``.
    """
    left_parts = parse_version(left)
    right_parts = parse_version(right)
    zero = (1, 0, "")
    for index in range(max(len(left_parts), len(right_parts))):
        left_part = left_parts[index] if index < len(left_parts) else zero
        right_part = right_parts[index] if index < len(right_parts) else zero
        if left_part == right_part:
            continue
        return 1 if left_part > right_part else -1
    return 0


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


def compare_requirement_bounds(requirements, locked):
    """Return (missing, below_minimum) for direct lower bounds vs lock versions.

    missing: [(name, minimum_version)]
    below_minimum: [(name, minimum_version, locked_version)]
    """
    missing = []
    below_minimum = []
    for name in sorted(requirements):
        minimum = requirements[name]
        locked_version = locked.get(name)
        if locked_version is None:
            missing.append((name, minimum))
        elif compare_versions(locked_version, minimum) < 0:
            below_minimum.append((name, minimum, locked_version))
    return missing, below_minimum


def run_check(
    lock_path,
    distributions=None,
    out=None,
    err=None,
    requirements_path=None,
):
    """Check a lock file against installed distributions and return exit code."""
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        required = parse_lock(lock_path)
    except LockError as exc:
        print("error: %s" % exc, file=err)
        return 2

    direct_requirements = None
    if requirements_path is not None:
        try:
            direct_requirements = parse_requirements(requirements_path)
        except RequirementError as exc:
            print("error: %s" % exc, file=err)
            return 2

    installed = collect_installed(distributions)
    missing, mismatched = compare_requirements(required, installed)

    requirement_missing = []
    requirement_below = []
    if direct_requirements is not None:
        requirement_missing, requirement_below = compare_requirement_bounds(
            direct_requirements, required
        )

    for name, expected in missing:
        print("missing: %s==%s is not installed" % (name, expected), file=err)
    for name, expected, actual in mismatched:
        print(
            "mismatch: %s: lock requires %s, installed %s" % (name, expected, actual),
            file=err,
        )
    for name, minimum in requirement_missing:
        print(
            "requirement missing: %s>=%s is not present in lock" % (name, minimum),
            file=err,
        )
    for name, minimum, locked_version in requirement_below:
        print(
            "requirement below minimum: %s: lock has %s, requirements requires >=%s"
            % (name, locked_version, minimum),
            file=err,
        )
    if missing or mismatched or requirement_missing or requirement_below:
        if missing or mismatched:
            print(
                "dependency lock check failed: %d missing, %d mismatched (%s)"
                % (len(missing), len(mismatched), lock_path),
                file=err,
            )
        if requirement_missing or requirement_below:
            print(
                "dependency requirement check failed: %d missing, %d below minimum (%s)"
                % (len(requirement_missing), len(requirement_below), requirements_path),
                file=err,
            )
        return 1

    print("dependency lock ok: %d packages match (%s)" % (len(required), lock_path), file=out)
    if direct_requirements is not None:
        print(
            "dependency requirements ok: %d lower bounds satisfied (%s)"
            % (len(direct_requirements), requirements_path),
            file=out,
        )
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
        "--requirements",
        help="optional requirements.txt path whose >= lower bounds must be satisfied by the lock",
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
        if args.requirements is not None:
            cmd.extend(["--requirements", os.path.abspath(args.requirements)])
        try:
            return subprocess.call(cmd)
        except OSError as exc:
            print("error: cannot run target interpreter %s: %s" % (args.python, exc), file=sys.stderr)
            return 2
    return run_check(args.lock, requirements_path=args.requirements)


if __name__ == "__main__":
    sys.exit(main())
