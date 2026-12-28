#!/usr/bin/env python3
"""Release gate: verify frontend consistency, backend tests and app import.

Only the standard library is used by this script itself.  The full backend
suite runs in a subprocess selected by ``ODAI_GATE_PYTHON`` (default: the
current interpreter) with temporary data/HOME directories.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import py_compile
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

DEPLOY_DIR = Path(__file__).resolve().parent
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))

from check_bundle_budget import check_bundle_budget  # noqa: E402
from check_venv import (  # noqa: E402
    DEFAULT_VENV_DIR,
    run_validation as run_venv_validation,
)
from frontend_fingerprint import (  # noqa: E402
    FrontendFingerprintError,
    compute_fingerprint,
)

DEFAULT_GATE_TIMEOUT_SEC = 900
IMPORT_TIMEOUT_SEC = 60
SHARD_KILL_GRACE_SEC = 5.0
MAX_GATE_WORKERS = 16
DEFAULT_SHARDS_PER_WORKER = 4
MAX_SHARDS_PER_WORKER = 16
PRECOMPILE_DIRS = ("app", "deploy", "tests")
PRECOMPILE_WARN_LIMIT = 5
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


def _venv_configuration():
    env_dir = (os.environ.get("ODAI_VENV_DIR") or "").strip()
    env_python = (os.environ.get("ODAI_VENV_PYTHON") or "").strip()
    if env_dir:
        venv_dir = env_dir
    elif env_python:
        venv_dir = os.path.dirname(os.path.dirname(os.path.abspath(env_python)))
    else:
        venv_dir = DEFAULT_VENV_DIR
    python_path = env_python or os.path.join(venv_dir, "bin", "python")
    return venv_dir, python_path, bool(env_python), bool(env_dir)


def verify_venv(root, out=None, err=None):
    """Validate venv symlink/Python/lock consistency before running the gate.

    Local runs without an installed production venv are explicitly skipped
    rather than failing; an existing broken/mismatched venv fails closed.
    """
    out = out or sys.stdout
    err = err or sys.stderr
    if os.environ.get("ODAI_RELEASE_VENV_CHECKED") == "1":
        print("[gate] venv consistency already checked by release.sh", file=out, flush=True)
        return True

    venv_dir, python_path, overridden_python, overridden_dir = _venv_configuration()
    allow_missing = (
        not overridden_python
        and not overridden_dir
        and not os.path.lexists(venv_dir)
        and not os.path.exists(os.path.dirname(venv_dir))
    )
    if allow_missing:
        print(
            "[gate] venv consistency skipped: %s not present (local/no-venv mode)"
            % venv_dir,
            file=out,
            flush=True,
        )
        return True

    root = Path(root)
    lock_path = root / "requirements.lock"
    requirements_path = root / "requirements.txt"
    checker_path = root / "deploy" / "check_lock.py"
    if not checker_path.is_file():
        checker_path = DEPLOY_DIR / "check_lock.py"
    print("[gate] venv consistency", file=out, flush=True)
    return (
        run_venv_validation(
            venv_dir,
            python_path=python_path,
            lock_path=lock_path,
            requirements_path=requirements_path
            if requirements_path.is_file()
            else None,
            checker_path=checker_path,
            allow_missing=False,
            allow_non_symlink=overridden_python
            and not os.path.islink(venv_dir),
            label="gate",
            out=out,
            err=err,
        )
        == 0
    )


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

    if not check_bundle_budget(root, out, err):
        return False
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


def gate_shards_per_worker():
    """Parse ODAI_GATE_SHARDS_PER_WORKER; invalid values fall back to 4."""
    raw = os.environ.get("ODAI_GATE_SHARDS_PER_WORKER")
    if raw is None:
        return DEFAULT_SHARDS_PER_WORKER
    try:
        value = int(raw.strip())
    except (AttributeError, ValueError):
        return DEFAULT_SHARDS_PER_WORKER
    if value < 1:
        return DEFAULT_SHARDS_PER_WORKER
    return min(value, MAX_SHARDS_PER_WORKER)


def precompile_bytecode(root, out=None, err=None):
    """Best-effort one-time bytecode precompile for gate source trees.

    Returns True when every source file compiled cleanly.  Failures (including
    read-only release directories or syntax errors) are reported as warnings
    and deliberately do not fail the gate by themselves; the subsequent
    pytest/import steps remain authoritative.
    """
    out = out or sys.stdout
    err = err or sys.stderr
    root = Path(root)
    started = time.monotonic()
    files = []
    for dirname in PRECOMPILE_DIRS:
        base = root / dirname
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(
                name
                for name in dirnames
                if name != "__pycache__" and not name.startswith(".")
            )
            current = Path(dirpath)
            for name in sorted(filenames):
                if name.endswith(".py"):
                    files.append(current / name)
    compiled = 0
    failures = []
    for path in files:
        relpath = path.relative_to(root).as_posix()
        try:
            py_compile.compile(str(path), doraise=True, quiet=1)
            compiled += 1
        except Exception as exc:  # best-effort: warn and keep going
            failures.append((relpath, exc))
    elapsed = time.monotonic() - started
    if failures:
        for relpath, exc in failures[:PRECOMPILE_WARN_LIMIT]:
            print(
                "[gate] warning: precompile failed for %s: %s" % (relpath, exc),
                file=err,
                flush=True,
            )
        remaining = len(failures) - PRECOMPILE_WARN_LIMIT
        if remaining > 0:
            print(
                "[gate] warning: precompile failed for %d more files" % remaining,
                file=err,
                flush=True,
            )
        print(
            "[gate] warning: precompile failed for %d/%d files in %.1fs "
            "(continuing; tests/import will validate sources)"
            % (len(failures), len(files), elapsed),
            file=err,
            flush=True,
        )
        return False
    print(
        "[gate] precompile ok: %d files in %.1fs" % (compiled, elapsed),
        file=out,
        flush=True,
    )
    return True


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


def shard_test_files(root, test_files, shard_count):
    """Greedily partition test files by size into up to ``shard_count`` shards."""
    root = Path(root)
    files = list(test_files)
    if not files:
        return []
    count = max(1, min(int(shard_count), len(files)))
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
    env["PYTHONDONTWRITEBYTECODE"] = "1"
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
    env["PYTHONDONTWRITEBYTECODE"] = "1"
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


def _print_backend_total(total_started, workers, shard_count, file_count, out, serial=False):
    mode = ", serial" if serial else ""
    print(
        "[gate] backend tests total %.1fs (workers=%d%s, shards=%d, files=%d)"
        % (
            time.monotonic() - total_started,
            workers,
            mode,
            shard_count,
            file_count,
        ),
        file=out,
        flush=True,
    )


def _run_backend_tests_serial(root, python, env, timeout, out, err):
    file_count = len(discover_test_files(root))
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
        _print_backend_total(started, 1, 1, file_count, out, serial=True)
        return False
    except OSError as exc:
        print(
            "backend test gate failed: cannot run %s: %s" % (python, exc),
            file=err,
            flush=True,
        )
        _print_backend_total(started, 1, 1, file_count, out, serial=True)
        return False
    if result.returncode != 0:
        print(
            "backend test gate failed: pytest exited with %d" % result.returncode,
            file=err,
            flush=True,
        )
        _print_backend_total(started, 1, 1, file_count, out, serial=True)
        return False
    _print_backend_total(started, 1, 1, file_count, out, serial=True)
    print("backend tests ok", file=out, flush=True)
    return True


def _run_backend_tests_parallel(root, python, env, timeout, workers, out, err):
    test_files = discover_test_files(root)
    if not test_files:
        return _run_backend_tests_serial(root, python, env, timeout, out, err)
    shards_per_worker = gate_shards_per_worker()
    shards = shard_test_files(root, test_files, workers * shards_per_worker)
    total_shards = len(shards)
    total_started = time.monotonic()
    deadline = total_started + timeout
    print(
        "[gate] running %d shards with %s -m pytest -q -p no:cacheprovider "
        "(workers=%d, files=%d, shards/worker=%d, timeout %ss)"
        % (
            total_shards,
            python,
            workers,
            len(test_files),
            shards_per_worker,
            timeout,
        ),
        file=out,
        flush=True,
    )
    pending = list(enumerate(shards, 1))
    active = []

    def fill_slots():
        while len(active) < workers and pending:
            index, shard_files = pending[0]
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
                pending.pop(0)
                return (index, shard_files, exc)
            pending.pop(0)
            entry = {
                "index": index,
                "proc": proc,
                "files": shard_files,
                "started": time.monotonic(),
                "finished": None,
                "timed_out": False,
            }
            active.append(entry)
        return None

    def report_startup_failure(startup_error):
        index, shard_files, exc = startup_error
        _terminate_processes(active)
        now = time.monotonic()
        for entry in active:
            if entry["finished"] is None:
                entry["finished"] = now
        print(
            "backend test gate failed: shard %d/%d failed to start: %s "
            "(files: %s)"
            % (index, total_shards, exc, " ".join(shard_files)),
            file=err,
            flush=True,
        )

    failed = False
    with tempfile.TemporaryDirectory(prefix="odai-gate-shards-") as shard_tmp:
        startup_error = fill_slots()
        if startup_error is not None:
            report_startup_failure(startup_error)
            _print_backend_total(
                total_started, workers, total_shards, len(test_files), out
            )
            return False

        while True:
            now = time.monotonic()
            finished_entries = []
            for entry in list(active):
                if entry["proc"].poll() is not None:
                    entry["finished"] = now
                    active.remove(entry)
                    finished_entries.append(entry)

            abort = False
            for entry in finished_entries:
                duration = entry["finished"] - entry["started"]
                rc = entry["proc"].poll()
                files_text = " ".join(entry["files"])
                if rc != 0:
                    failed = True
                    abort = True
                    print(
                        "backend test gate failed: shard %d/%d exited with %s "
                        "in %.1fs (files: %s)"
                        % (
                            entry["index"],
                            total_shards,
                            rc,
                            duration,
                            files_text,
                        ),
                        file=err,
                        flush=True,
                    )
                else:
                    print(
                        "[gate] shard %d/%d ok in %.1fs (%d files)"
                        % (
                            entry["index"],
                            total_shards,
                            duration,
                            len(entry["files"]),
                        ),
                        file=out,
                        flush=True,
                    )
            if abort:
                _terminate_processes(active)
                finished_at = time.monotonic()
                for entry in active:
                    if entry["finished"] is None:
                        entry["finished"] = finished_at
                active.clear()
                break

            if not active and not pending:
                break

            if time.monotonic() >= deadline:
                timed_out_entries = list(active)
                for entry in timed_out_entries:
                    entry["timed_out"] = True
                _terminate_processes(timed_out_entries)
                finished_at = time.monotonic()
                for entry in timed_out_entries:
                    if entry["finished"] is None:
                        entry["finished"] = finished_at
                for entry in timed_out_entries:
                    duration = entry["finished"] - entry["started"]
                    print(
                        "backend test gate failed: shard %d/%d timed out after "
                        "%ss in %.1fs (files: %s)"
                        % (
                            entry["index"],
                            total_shards,
                            timeout,
                            duration,
                            " ".join(entry["files"]),
                        ),
                        file=err,
                        flush=True,
                    )
                if pending:
                    print(
                        "backend test gate failed: %d shard(s) not started "
                        "before timeout" % len(pending),
                        file=err,
                        flush=True,
                    )
                active.clear()
                failed = True
                break

            if len(active) < workers and pending:
                startup_error = fill_slots()
                if startup_error is not None:
                    report_startup_failure(startup_error)
                    failed = True
                    break
                continue

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                continue
            time.sleep(min(0.05, remaining))

        _print_backend_total(
            total_started, workers, total_shards, len(test_files), out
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
    precompile_bytecode(root, out, err)
    workers = gate_workers()
    if workers <= 1:
        return _run_backend_tests_serial(root, python, env, timeout, out, err)
    return _run_backend_tests_parallel(root, python, env, timeout, workers, out, err)


def run_import_check(root, python, env, out=None, err=None):
    out = out or sys.stdout
    err = err or sys.stderr
    print("[gate] 3/3 import app.main", file=out, flush=True)
    import_env = dict(env)
    import_env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        result = subprocess.run(
            [python, "-c", "import app.main"],
            cwd=root,
            env=import_env,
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

    if not verify_venv(root, out, err):
        return 1
    if not verify_frontend(root, out, err):
        return 1

    python = gate_python()
    with tempfile.TemporaryDirectory(prefix="odai-gate-") as tmp:
        temp_root = Path(tmp)
        import_env = _gate_env(temp_root / "import")
        if skip_tests:
            print("[gate] 2/3 backend tests skipped (--skip-tests)", file=out, flush=True)
            if not run_import_check(root, python, import_env, out, err):
                return 1
        else:
            tests_env = _gate_env(temp_root / "tests")
            timeout = gate_timeout()
            if gate_workers() <= 1:
                if not run_backend_tests(root, python, tests_env, timeout, out, err):
                    return 1
                if not run_import_check(root, python, import_env, out, err):
                    return 1
            else:
                import_out = io.StringIO()
                import_err = io.StringIO()
                import_result = {}

                def check_import():
                    try:
                        import_result["ok"] = run_import_check(
                            root, python, import_env, import_out, import_err
                        )
                    except Exception as exc:
                        import_result["ok"] = False
                        print(
                            "import gate failed: unexpected error: %s" % exc,
                            file=import_err,
                            flush=True,
                        )

                import_thread = threading.Thread(
                    target=check_import,
                    name="odai-gate-import",
                )
                import_thread.start()
                try:
                    tests_ok = run_backend_tests(
                        root, python, tests_env, timeout, out, err
                    )
                finally:
                    import_thread.join()
                out.write(import_out.getvalue())
                out.flush()
                err.write(import_err.getvalue())
                err.flush()
                if not tests_ok or not import_result.get("ok", False):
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
