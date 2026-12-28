#!/usr/bin/env python3
"""Validate the stable venv symlink, its Python version and lock consistency.

The production venv is a stable symlink (``/opt/signin-panel/.venv``) pointing
at a versioned directory (for example ``.venv-20261228c``).  This helper is
stdlib-only and is used before publishing/rolling back a release and by the
release gate.  It checks that:

* the venv path exists and (unless explicitly allowed for a local override) is
  a symlink to an existing directory;
* the venv Python executable runs and reports its version;
* the target release's requirements.lock (and requirements.txt lower bounds)
  match the packages installed in that venv.

A missing venv can be explicitly allowed for local/no-venv runs; production
missing, non-symlink, broken or mismatched venvs fail closed.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

DEPLOY_DIR = Path(__file__).resolve().parent
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))

import check_lock  # noqa: E402

DEFAULT_VENV_DIR = "/opt/signin-panel/.venv"
DEFAULT_CHECKER = DEPLOY_DIR / "check_lock.py"
PYTHON_VERSION_TIMEOUT_SEC = 20
LOCK_CHECK_TIMEOUT_SEC = 120


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Validate venv symlink target, Python version and lock consistency"
    )
    parser.add_argument(
        "--venv",
        default=os.environ.get("ODAI_VENV_DIR") or DEFAULT_VENV_DIR,
        help="stable venv path, usually a symlink (default: %(default)s)",
    )
    parser.add_argument(
        "--python",
        help="venv Python executable (default: <venv>/bin/python)",
    )
    parser.add_argument(
        "--lock",
        default="requirements.lock",
        help="path to the release requirements.lock (default: %(default)s)",
    )
    parser.add_argument(
        "--requirements",
        help="optional requirements.txt path whose lower bounds must be satisfied",
    )
    parser.add_argument(
        "--checker",
        default=str(DEFAULT_CHECKER),
        help="path to check_lock.py (default: %(default)s)",
    )
    parser.add_argument(
        "--allow-missing",
        action="store_true",
        help="warn and skip when the venv path is absent (local/no-venv mode)",
    )
    parser.add_argument(
        "--allow-non-symlink",
        action="store_true",
        help="warn and continue when an explicitly overridden venv path is a real directory",
    )
    parser.add_argument(
        "--label",
        default="venv",
        help="context label printed in the validation record (default: %(default)s)",
    )
    return parser.parse_args(argv)


def inspect_symlink(venv_path):
    """Inspect a stable venv path and return a dict describing its link state."""
    info = {
        "path": venv_path,
        "exists": os.path.lexists(venv_path),
        "is_symlink": os.path.islink(venv_path),
        "raw_target": None,
        "resolved": None,
        "target_exists": False,
    }
    if not info["exists"]:
        return info
    if info["is_symlink"]:
        try:
            info["raw_target"] = os.readlink(venv_path)
        except OSError:
            info["raw_target"] = None
        info["resolved"] = os.path.realpath(venv_path)
        info["target_exists"] = os.path.isdir(info["resolved"])
    else:
        info["resolved"] = os.path.realpath(venv_path)
        info["target_exists"] = os.path.isdir(info["resolved"])
    return info


def python_version(python_path):
    """Return the target interpreter's Python version string."""
    if not os.path.isfile(python_path) or not os.access(python_path, os.X_OK):
        raise RuntimeError("python executable not found or not executable: %s" % python_path)
    try:
        proc = subprocess.run(
            [python_path, "-c", "import platform; print(platform.python_version())"],
            capture_output=True,
            text=True,
            timeout=PYTHON_VERSION_TIMEOUT_SEC,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("cannot run python %s: %s" % (python_path, exc)) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            "python %s exited with %d%s"
            % (python_path, proc.returncode, (": " + detail) if detail else "")
        )
    version = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    if not version:
        raise RuntimeError("python %s did not report a version" % python_path)
    return version


def _count_mismatches(stderr):
    return sum(
        1
        for line in stderr.splitlines()
        if line.startswith("missing: ") or line.startswith("mismatch: ")
    )


def _run_checker(python_path, checker_path, lock_path, requirements_path, out, err):
    cmd = [
        python_path,
        str(checker_path),
        "--lock",
        str(lock_path),
    ]
    if requirements_path is not None:
        cmd.extend(["--requirements", str(requirements_path)])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=LOCK_CHECK_TIMEOUT_SEC,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print("venv lock check could not run: %s" % exc, file=err)
        return 2, "", ""
    if proc.stdout:
        out.write(proc.stdout)
        out.flush()
    if proc.stderr:
        err.write(proc.stderr)
        err.flush()
    return proc.returncode, proc.stdout, proc.stderr


def run_validation(
    venv_path,
    python_path=None,
    lock_path=None,
    requirements_path=None,
    checker_path=None,
    allow_missing=False,
    allow_non_symlink=False,
    label="venv",
    out=None,
    err=None,
):
    """Validate the venv record and lock consistency; return a process exit code."""
    out = out or sys.stdout
    err = err or sys.stderr
    prefix = "venv check [%s]" % label
    venv_path = str(venv_path)
    python_path = python_path or os.path.join(venv_path, "bin", "python")
    checker_path = Path(checker_path) if checker_path is not None else DEFAULT_CHECKER

    info = inspect_symlink(venv_path)
    if not info["exists"]:
        if allow_missing:
            print(
                "Warning: venv path %s not found; skipping venv/lock validation "
                "(local/no-venv mode)" % venv_path,
                file=err,
            )
            return 0
        print(
            "%s failed: venv path %s does not exist" % (prefix, venv_path),
            file=err,
        )
        return 1

    if not info["is_symlink"]:
        if not allow_non_symlink:
            print(
                "%s failed: %s is not a symlink; production venv must point to a "
                "versioned directory such as .venv-YYYYMMDD" % (prefix, venv_path),
                file=err,
            )
            return 1
        print(
            "Warning: venv path %s is not a symlink; continuing because an "
            "explicit interpreter override was provided" % venv_path,
            file=err,
        )
        if not info["target_exists"]:
            print(
                "%s failed: venv override %s is not a directory" % (prefix, venv_path),
                file=err,
            )
            return 1
        print("%s: path %s (not a symlink)" % (prefix, info["resolved"]), file=out, flush=True)
    else:
        if not info["target_exists"]:
            print(
                "%s failed: symlink %s -> %s does not point to an existing directory"
                % (prefix, venv_path, info["raw_target"]),
                file=err,
            )
            return 1
        print(
            "%s: symlink %s -> %s (resolved %s)"
            % (prefix, venv_path, info["raw_target"], info["resolved"]),
            file=out,
            flush=True,
        )

    try:
        version = python_version(python_path)
    except RuntimeError as exc:
        print("%s failed: %s" % (prefix, exc), file=err)
        return 1
    print(
        "%s: python %s (Python %s)" % (prefix, python_path, version),
        file=out,
        flush=True,
    )

    if lock_path is None:
        print("%s failed: no lock file provided" % prefix, file=err)
        return 1
    lock_path = Path(lock_path)
    try:
        locked = check_lock.parse_lock(str(lock_path))
    except check_lock.LockError as exc:
        print("%s failed: cannot read lock: %s" % (prefix, exc), file=err)
        return 1
    if not checker_path.is_file():
        print(
            "%s failed: lock checker not found: %s" % (prefix, checker_path),
            file=err,
        )
        return 1
    code, _stdout, stderr = _run_checker(
        python_path,
        checker_path,
        lock_path,
        requirements_path,
        out,
        err,
    )
    if code != 0:
        mismatches = _count_mismatches(stderr)
        print(
            "%s: lock FAILED (%s, %d packages, %d mismatches, checker exit %d)"
            % (prefix, lock_path, len(locked), mismatches, code),
            file=err,
        )
        return 1
    print(
        "%s: lock ok (%s, %d packages, 0 mismatches)"
        % (prefix, lock_path, len(locked)),
        file=out,
        flush=True,
    )
    return 0


def main(argv=None):
    args = _parse_args(argv)
    return run_validation(
        args.venv,
        python_path=args.python,
        lock_path=args.lock,
        requirements_path=args.requirements,
        checker_path=args.checker,
        allow_missing=args.allow_missing,
        allow_non_symlink=args.allow_non_symlink,
        label=args.label,
    )


if __name__ == "__main__":
    sys.exit(main())
