#!/usr/bin/env python3
"""Release gate: verify frontend consistency, backend tests and app import.

Only the standard library is used by this script itself.  The full backend
suite runs in a subprocess selected by ``ODAI_GATE_PYTHON`` (default: the
current interpreter) with temporary data/HOME directories.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DEPLOY_DIR = Path(__file__).resolve().parent
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))

from frontend_fingerprint import (  # noqa: E402
    FrontendFingerprintError,
    compute_fingerprint,
)

DEFAULT_GATE_TIMEOUT_SEC = 900
IMPORT_TIMEOUT_SEC = 60
SHARD_KILL_GRACE_SEC = 5.0
MAX_GATE_WORKERS = 16
INDEX_ASSET_RE = re.compile(
    r"""(?:src|href)\s*=\s*["'](/static/app/assets/[^"'<>\s]+)["']"""
)


def parse_index_asset_refs(html):
    """Return sorted unique ``/static/app/assets/...`` references in index.html."""
    refs = set()
    for match in INDEX_ASSET_RE.finditer(html):
        ref = match.group(1).split("#", 1)[0].split("?", 1)[0]
        refs.add(ref)
    return sorted(refs)


def asset_ref_to_path(root, ref):
    """Map a ``/static/...`` URL reference to a path inside the release root."""
    relative = ref.lstrip("/")
    parts = Path(relative).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError("invalid static asset reference: %s" % ref)
    if parts[0] != "static":
        raise ValueError("asset reference is outside static/: %s" % ref)
    return Path(root).joinpath(*parts)


def verify_frontend(root, out=None, err=None):
    """Check frontend fingerprint manifest and index asset references."""
    out = out or sys.stdout
    err = err or sys.stderr
    root = Path(root)
    print("[gate] 1/3 frontend consistency", file=out, flush=True)

    manifest_path = root / "static" / "app" / "build-manifest.json"
    if not manifest_path.is_file():
        print("frontend gate failed: missing %s" % manifest_path, file=err, flush=True)
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(
            "frontend gate failed: cannot parse %s: %s" % (manifest_path, exc),
            file=err,
            flush=True,
        )
        return False
    if not isinstance(manifest, dict) or not isinstance(manifest.get("fingerprint"), str):
        print(
            "frontend gate failed: %s is missing a string fingerprint field"
            % manifest_path,
            file=err,
            flush=True,
        )
        return False

    try:
        actual = compute_fingerprint(root / "frontend")
    except FrontendFingerprintError as exc:
        print("frontend gate failed: %s" % exc, file=err, flush=True)
        return False

    expected = manifest["fingerprint"]
    if actual != expected:
        print(
            "frontend gate failed: source fingerprint mismatch "
            "(manifest %s, actual %s); rebuild frontend and commit static/app"
            % (expected, actual),
            file=err,
            flush=True,
        )
        return False
    print("frontend fingerprint ok: %s" % actual, file=out, flush=True)

    index_path = root / "static" / "app" / "index.html"
    if not index_path.is_file():
        print("frontend gate failed: missing %s" % index_path, file=err, flush=True)
        return False
    try:
        html = index_path.read_text(encoding="utf-8")
    except OSError as exc:
        print("frontend gate failed: cannot read %s: %s" % (index_path, exc), file=err, flush=True)
        return False

    refs = parse_index_asset_refs(html)
    missing = []
    for ref in refs:
        try:
            target = asset_ref_to_path(root, ref)
        except ValueError as exc:
            missing.append("%s (%s)" % (ref, exc))
            continue
        if not target.is_file():
            missing.append(ref)
    if missing:
        print(
            "frontend gate failed: index.html references missing assets: %s"
            % ", ".join(missing),
            file=err,
            flush=True,
        )
        return False
    print("index asset references ok: %d files" % len(refs), file=out, flush=True)
    return True


def gate_python():
    return os.environ.get("ODAI_GATE_PYTHON") or sys.executable


def gate_timeout():
    raw = os.environ.get("ODAI_GATE_TIMEOUT_SEC", str(DEFAULT_GATE_TIMEOUT_SEC))
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_GATE_TIMEOUT_SEC
    if value <= 0:
        return DEFAULT_GATE_TIMEOUT_SEC
    return value


def default_gate_workers():
    return max(1, min(4, os.cpu_count() or 1))


def gate_workers():
    """Parse ODAI_GATE_WORKERS; invalid values fall back to the default.

    release.sh invokes this script with the inherited environment, so setting
    ODAI_GATE_WORKERS=1 there (or in the caller) restores serial execution.
    """
    raw = os.environ.get("ODAI_GATE_WORKERS")
    if raw is None:
        return default_gate_workers()
    try:
        value = int(raw.strip())
    except (AttributeError, ValueError):
        return default_gate_workers()
    if value < 1:
        return default_gate_workers()
    return min(value, MAX_GATE_WORKERS)


def discover_test_files(root):
    """Return sorted test file paths relative to ``root`` under tests/."""
    root = Path(root)
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return []
    found = []
    for dirpath, dirnames, filenames in os.walk(tests_dir):
        dirnames[:] = sorted(
            name for name in dirnames if name != "__pycache__" and not name.startswith(".")
        )
        current = Path(dirpath)
        for name in sorted(filenames):
            if not name.endswith(".py"):
                continue
            if name.startswith("test_") or name.endswith("_test.py"):
                found.append((current / name).relative_to(root).as_posix())
    return sorted(found)


def shard_test_files(root, test_files, workers):
    """Greedily partition test files by size into ``workers`` balanced shards."""
    root = Path(root)
    files = list(test_files)
    if not files:
        return []
    count = max(1, min(int(workers), len(files)))
    sizes = {}
    for relpath in files:
        try:
            sizes[relpath] = (root / relpath).stat().st_size
        except OSError:
            sizes[relpath] = 0
    ordered = sorted(files, key=lambda relpath: (-sizes[relpath], relpath))
    shards = [[] for _ in range(count)]
    loads = [0 for _ in range(count)]
    for relpath in ordered:
        index = min(range(count), key=lambda i: (loads[i], i))
        shards[index].append(relpath)
        loads[index] += sizes[relpath]
    return [sorted(shard) for shard in shards if shard]


def _shard_env(base_env, shard_root):
    data_dir = Path(shard_root) / "data"
    home_dir = Path(shard_root) / "home"
    data_dir.mkdir(parents=True, exist_ok=True)
    home_dir.mkdir(parents=True, exist_ok=True)
    env = dict(base_env)
    env["SIGNIN_PANEL_DATA_DIR"] = str(data_dir)
    env["HOME"] = str(home_dir)
    return env


def _signal_process(proc, sig):
    """Signal the whole process group, falling back to the direct child."""
    pid = getattr(proc, "pid", None)
    if pid is not None and hasattr(os, "killpg"):
        try:
            os.killpg(pid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        if sig == signal.SIGKILL:
            proc.kill()
        else:
            proc.terminate()
    except OSError:
        pass


def _terminate_processes(entries):
    """Terminate and reap all shard processes (including their groups)."""
    procs = [entry["proc"] for entry in entries]
    active = [proc for proc in procs if proc.poll() is None]
    for proc in active:
        _signal_process(proc, signal.SIGTERM)
    grace_deadline = time.monotonic() + SHARD_KILL_GRACE_SEC
    for proc in active:
        if proc.poll() is None:
            timeout = max(0.0, grace_deadline - time.monotonic())
            try:
                proc.wait(timeout=timeout)
            except (subprocess.TimeoutExpired, OSError):
                pass
    for proc in active:
        if proc.poll() is None:
            _signal_process(proc, signal.SIGKILL)
    for proc in active:
        if proc.poll() is None:
            try:
                proc.wait(timeout=1.0)
            except (subprocess.TimeoutExpired, OSError):
                pass


def _gate_env(temp_root):
    data_dir = temp_root / "data"
    home_dir = temp_root / "home"
    data_dir.mkdir(parents=True, exist_ok=True)
    home_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["SIGNIN_PANEL_DATA_DIR"] = str(data_dir)
    env["HOME"] = str(home_dir)
    return env


def check_pytest_available(python, root, env):
    try:
        probe = subprocess.run(
            [python, "-c", "import pytest"],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "").strip()
        return False, detail or "import pytest exited with %d" % probe.returncode
    return True, ""


def _run_backend_tests_serial(root, python, env, timeout, out, err):
    print(
        "[gate] running %s -m pytest tests -q (timeout %ss)" % (python, timeout),
        file=out,
        flush=True,
    )
    started = time.monotonic()
    try:
        result = subprocess.run(
            [python, "-m", "pytest", "tests", "-q"],
            cwd=root,
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        print(
            "backend test gate failed: pytest timed out after %ss" % timeout,
            file=err,
            flush=True,
        )
        return False
    except OSError as exc:
        print(
            "backend test gate failed: cannot run %s: %s" % (python, exc),
            file=err,
            flush=True,
        )
        return False
    elapsed = time.monotonic() - started
    if result.returncode != 0:
        print(
            "backend test gate failed: pytest exited with %d" % result.returncode,
            file=err,
            flush=True,
        )
        print(
            "[gate] backend tests total %.1fs (workers=1, serial)" % elapsed,
            file=out,
            flush=True,
        )
        return False
    print(
        "[gate] backend tests total %.1fs (workers=1, serial)" % elapsed,
        file=out,
        flush=True,
    )
    print("backend tests ok", file=out, flush=True)
    return True


def _run_backend_tests_parallel(root, python, env, timeout, workers, out, err):
    test_files = discover_test_files(root)
    if not test_files:
        return _run_backend_tests_serial(root, python, env, timeout, out, err)
    shards = shard_test_files(root, test_files, workers)
    total_started = time.monotonic()
    deadline = total_started + timeout
    print(
        "[gate] running %d shards with %s -m pytest -q -p no:cacheprovider "
        "(workers=%d, timeout %ss)" % (len(shards), python, workers, timeout),
        file=out,
        flush=True,
    )
    entries = []
    with tempfile.TemporaryDirectory(prefix="odai-gate-shards-") as shard_tmp:
        for index, shard_files in enumerate(shards, 1):
            shard_env = _shard_env(env, Path(shard_tmp) / ("shard-%d" % index))
            cmd = [
                python,
                "-m",
                "pytest",
                *shard_files,
                "-q",
                "-p",
                "no:cacheprovider",
            ]
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=root,
                    env=shard_env,
                    start_new_session=True,
                )
            except OSError as exc:
                _terminate_processes(entries)
                print(
                    "backend test gate failed: shard %d/%d failed to start: %s "
                    "(files: %s)"
                    % (index, len(shards), exc, " ".join(shard_files)),
                    file=err,
                    flush=True,
                )
                print(
                    "[gate] backend tests total %.1fs (workers=%d, shards=%d, files=%d)"
                    % (
                        time.monotonic() - total_started,
                        workers,
                        len(shards),
                        len(test_files),
                    ),
                    file=out,
                    flush=True,
                )
                return False
            entries.append(
                {
                    "index": index,
                    "proc": proc,
                    "files": shard_files,
                    "started": time.monotonic(),
                    "finished": None,
                }
            )

        timed_out = False
        while True:
            now = time.monotonic()
            for entry in entries:
                if entry["finished"] is None and entry["proc"].poll() is not None:
                    entry["finished"] = now
            if all(entry["finished"] is not None for entry in entries):
                break
            remaining = deadline - now
            if remaining <= 0:
                timed_out = True
                break
            time.sleep(min(0.05, remaining))

        if timed_out:
            for entry in entries:
                if entry["proc"].poll() is None:
                    entry["timed_out"] = True
            _terminate_processes(entries)
            finished_at = time.monotonic()
            for entry in entries:
                if entry["finished"] is None:
                    entry["finished"] = finished_at

        failed = False
        for entry in entries:
            rc = entry["proc"].poll()
            duration = entry["finished"] - entry["started"]
            files_text = " ".join(entry["files"])
            if entry.get("timed_out"):
                failed = True
                print(
                    "backend test gate failed: shard %d/%d timed out after %ss "
                    "in %.1fs (files: %s)"
                    % (
                        entry["index"],
                        len(shards),
                        timeout,
                        duration,
                        files_text,
                    ),
                    file=err,
                    flush=True,
                )
                continue
            if rc is None:
                rc = entry["proc"].returncode
            if rc != 0:
                failed = True
                print(
                    "backend test gate failed: shard %d/%d exited with %s in %.1fs "
                    "(files: %s)"
                    % (
                        entry["index"],
                        len(shards),
                        rc,
                        duration,
                        files_text,
                    ),
                    file=err,
                    flush=True,
                )
                continue
            print(
                "[gate] shard %d/%d ok in %.1fs (%d files)"
                % (entry["index"], len(shards), duration, len(entry["files"])),
                file=out,
                flush=True,
            )

        print(
            "[gate] backend tests total %.1fs (workers=%d, shards=%d, files=%d)"
            % (
                time.monotonic() - total_started,
                workers,
                len(shards),
                len(test_files),
            ),
            file=out,
            flush=True,
        )
        if failed:
            print(
                "backend test gate failed: one or more pytest shards failed",
                file=err,
                flush=True,
            )
            return False
    print("backend tests ok", file=out, flush=True)
    return True


def run_backend_tests(root, python, env, timeout, out=None, err=None):
    out = out or sys.stdout
    err = err or sys.stderr
    print("[gate] 2/3 backend tests", file=out, flush=True)
    available, detail = check_pytest_available(python, root, env)
    if not available:
        print(
            "backend test gate failed: pytest is not available for %s (%s). "
            "Prepare /opt/signin-panel/.gate-packages with pytest or set "
            "ODAI_GATE_PYTHON to an interpreter that has pytest; "
            "use --skip-tests only for local rehearsal." % (python, detail),
            file=err,
            flush=True,
        )
        return False
    workers = gate_workers()
    if workers <= 1:
        return _run_backend_tests_serial(root, python, env, timeout, out, err)
    return _run_backend_tests_parallel(root, python, env, timeout, workers, out, err)


def run_import_check(root, python, env, out=None, err=None):
    out = out or sys.stdout
    err = err or sys.stderr
    print("[gate] 3/3 import app.main", file=out, flush=True)
    try:
        result = subprocess.run(
            [python, "-c", "import app.main"],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=IMPORT_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        print(
            "import gate failed: import app.main timed out after %ss"
            % IMPORT_TIMEOUT_SEC,
            file=err,
            flush=True,
        )
        return False
    except OSError as exc:
        print(
            "import gate failed: cannot run %s: %s" % (python, exc),
            file=err,
            flush=True,
        )
        return False
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        print(
            "import gate failed: import app.main exited with %d%s"
            % (result.returncode, (": " + detail) if detail else ""),
            file=err,
            flush=True,
        )
        return False
    print("import app.main ok", file=out, flush=True)
    return True


def run_gate(root, skip_tests=False, out=None, err=None):
    """Run all gate steps and return 0 on success, 1 on failure."""
    out = out or sys.stdout
    err = err or sys.stderr
    root = Path(root).resolve()
    print("[gate] release root: %s" % root, file=out, flush=True)

    if not verify_frontend(root, out, err):
        return 1

    python = gate_python()
    with tempfile.TemporaryDirectory(prefix="odai-gate-") as tmp:
        temp_root = Path(tmp)
        env = _gate_env(temp_root)
        if skip_tests:
            print("[gate] 2/3 backend tests skipped (--skip-tests)", file=out, flush=True)
        elif not run_backend_tests(root, python, env, gate_timeout(), out, err):
            return 1
        if not run_import_check(root, python, env, out, err):
            return 1
    print("[gate] PASS", file=out, flush=True)
    return 0


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Verify a prepared release directory")
    parser.add_argument(
        "--root",
        default=".",
        help="release root directory (default: current directory)",
    )
    parser.add_argument(
        "--skip-tests",
        action="store_true",
        help="skip backend pytest suite (local rehearsal only; release.sh never uses this)",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    try:
        return run_gate(args.root, skip_tests=args.skip_tests)
    except Exception as exc:  # fail closed on unexpected gate errors
        print("release gate failed unexpectedly: %s" % exc, file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
