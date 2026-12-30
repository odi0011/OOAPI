#!/usr/bin/env python3
"""Rebuild and smoke-test an isolated odai service from a local backup.

The drill copies the runtime code into a new target directory, restores the
SQLite databases into a fresh data directory (supporting optional Fernet
encrypted backups), writes a clearly-marked synthetic env file, starts the
copied service with uvicorn on a random loopback port and verifies /healthz,
/ and the /api/auth/ endpoints.

No production data, backup files or secrets are modified.  The target
directory must not overlap the production data directory or backup directory;
non-empty targets are refused unless --force is given (data directories are
still refused even with --force).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

DEPLOY_DIR = Path(__file__).resolve().parent
REPO_ROOT = DEPLOY_DIR.parent
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))

import restore_drill  # noqa: E402

DEFAULT_BACKUP_DIR = restore_drill.DEFAULT_BACKUP_DIR
DEFAULT_DATA_DIR = restore_drill.DEFAULT_DATA_DIR
DRILL_FAKE_USERNAME = "drill_admin_fake"
DRILL_FAKE_PASSWORD = "drill-only-fake-password-not-production"
STARTUP_POLL_INTERVAL_SEC = 0.1


class RebuildError(Exception):
    """Expected drill failure with a concise, non-sensitive message."""


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Rebuild and verify an isolated odai service from a backup"
    )
    parser.add_argument(
        "--backup-dir",
        "--backup",
        dest="backup_dir",
        default=DEFAULT_BACKUP_DIR,
        help="backup directory, or base directory containing timestamped "
        "backups to choose from (default: %(default)s)",
    )
    parser.add_argument(
        "--target-dir",
        "--work-dir",
        "--output-dir",
        dest="target_dir",
        default=None,
        help="isolated rebuild target directory (default: new temporary "
        "directory)",
    )
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("SIGNIN_PANEL_DATA_DIR") or DEFAULT_DATA_DIR,
        help="existing production data directory that the target must not "
        "overlap (default: $SIGNIN_PANEL_DATA_DIR or %(default)s)",
    )
    parser.add_argument(
        "--code-dir",
        default=str(REPO_ROOT),
        help="source code tree to copy (default: %(default)s)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="allow replacing a non-empty target directory (never a data "
        "directory or overlapping path)",
    )
    parser.add_argument(
        "--report",
        "--report-file",
        dest="report",
        default=None,
        help="write the JSON report to this path",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="stdout report format (default: %(default)s)",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="shortcut for --format json",
    )
    parser.add_argument(
        "--startup-timeout",
        "--timeout",
        dest="startup_timeout",
        type=float,
        default=30.0,
        help="seconds to wait for the local service to become ready "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--keep",
        "--no-cleanup",
        dest="keep",
        action="store_true",
        help="keep an automatically created temporary target directory",
    )
    args = parser.parse_args(argv)
    if args.startup_timeout <= 0:
        parser.error("--startup-timeout must be greater than 0")
    if args.json_output:
        args.format = "json"
    return args


def _resolve_path(path):
    return Path(os.path.realpath(os.path.abspath(os.path.expanduser(str(path)))))


def _is_within(path, parent):
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _paths_overlap(left, right):
    return left == right or _is_within(left, right) or _is_within(right, left)


def _validate_target_path(target_raw, data_dir, backup_dir, code_dir, force):
    expanded = Path(os.path.expanduser(str(target_raw)))
    raw_path = Path(os.path.abspath(str(expanded)))
    if expanded.is_symlink():
        raise RebuildError("refusing target directory that is a symlink")
    target_real = _resolve_path(raw_path)
    data_real = _resolve_path(data_dir)
    backup_real = _resolve_path(backup_dir)
    code_real = _resolve_path(code_dir)
    if target_real == Path(target_real.anchor):
        raise RebuildError("refusing filesystem root as target directory")
    if _paths_overlap(target_real, data_real):
        raise RebuildError(
            "refusing target directory overlapping data directory: %s"
            % target_raw
        )
    if _paths_overlap(target_real, backup_real):
        raise RebuildError(
            "refusing target directory overlapping backup directory: %s"
            % target_raw
        )
    if target_real == code_real or _is_within(code_real, target_real):
        raise RebuildError(
            "refusing target directory that contains the source code tree: %s"
            % target_raw
        )
    if raw_path.exists():
        if not raw_path.is_dir():
            raise RebuildError("target path is not a directory: %s" % target_raw)
        try:
            non_empty = next(raw_path.iterdir(), None) is not None
        except OSError as exc:
            raise RebuildError("cannot inspect target directory: %s" % exc) from None
        if non_empty and not force:
            raise RebuildError(
                "refusing to overwrite non-empty target directory: %s "
                "(use --force)" % target_raw
            )
    return raw_path


def _remove_entry(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


def _materialize_target(target_path, force):
    if target_path.exists():
        if not target_path.is_dir():
            raise RebuildError("target path is not a directory")
        entries = list(target_path.iterdir())
        if entries and not force:
            raise RebuildError(
                "refusing to overwrite non-empty target directory: %s"
                % target_path
            )
        for entry in entries:
            _remove_entry(entry)
    else:
        try:
            target_path.mkdir(mode=0o700, parents=True)
        except OSError as exc:
            raise RebuildError("cannot create target directory: %s" % exc) from None
    try:
        os.chmod(target_path, 0o700)
    except OSError:
        pass
    return target_path


def _copy_code(code_dir, target_dir):
    source = Path(code_dir).expanduser()
    if not source.is_dir():
        raise RebuildError("code directory does not exist: %s" % code_dir)
    code_copy = target_dir / "code"
    code_copy.mkdir(mode=0o700, parents=True, exist_ok=True)
    copied = []
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
    for name in ("app", "static"):
        src = source / name
        if not src.is_dir():
            raise RebuildError("code directory is missing %s/" % name)
        shutil.copytree(
            src,
            code_copy / name,
            ignore=ignore,
            dirs_exist_ok=True,
        )
        copied.append(name)
    for name in ("requirements.txt", "requirements.lock", ".env.example"):
        src = source / name
        if src.is_file():
            shutil.copy2(src, code_copy / name)
            copied.append(name)
    return code_copy, copied


def _restore_data(backup_dir, target_dir):
    data_dir = target_dir / "data"
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(data_dir, 0o700)
    except OSError:
        pass
    entries, encryption_name = restore_drill._load_manifest_payload(backup_dir)
    if any(item["name"] == "panel.dump" for item in entries):
        raise restore_drill.DrillError("PostgreSQL requires deploy/restore_drill.py, not the SQLite service rebuild")
    restore_drill._verify_manifest_files(backup_dir, entries)
    cipher = None
    if encryption_name is not None:
        cipher = restore_drill._load_encryption_cipher()
    copied = restore_drill._copy_to_work_dir(
        backup_dir, data_dir, entries, cipher
    )
    counts = {}
    for name in copied:
        restore_drill._check_integrity(data_dir / name)
        counts[name] = restore_drill._check_tables(data_dir / name, name)
    return data_dir, copied, counts, encryption_name


def _fake_credential_key():
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")


def _write_env_file(path, data_dir, port, credential_key):
    lines = [
        "# LOCAL REBUILD DRILL ONLY - SYNTHETIC FAKE VALUES, NOT PRODUCTION CONFIG OR SECRETS",
        "# Generated by deploy/rebuild_drill.py for isolated service verification.",
        "SIGNIN_PANEL_DATA_DIR=%s" % shlex.quote(str(data_dir)),
        "ODAI_HOST=127.0.0.1",
        "ODAI_PORT=%d" % port,
        "ODAI_SUPERADMIN_USERNAME=%s" % DRILL_FAKE_USERNAME,
        "ODAI_SUPERADMIN_PASSWORD=%s" % DRILL_FAKE_PASSWORD,
        "ODAI_CREDENTIAL_KEY=%s" % credential_key,
        "ODAI_SESSION_TTL_SEC=3600",
        "# End of synthetic drill configuration (do not use in production).",
    ]
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(path, 0o600)
    except OSError as exc:
        raise RebuildError("cannot write drill env file: %s" % exc) from None
    return path


def _pick_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _server_env(code_dir, data_dir, home_dir, tmp_dir, port, credential_key):
    return {
        "PATH": os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin",
        "LANG": os.environ.get("LANG") or "C.UTF-8",
        "LC_ALL": os.environ.get("LC_ALL") or "C.UTF-8",
        "TZ": "UTC",
        "HOME": str(home_dir),
        "TMPDIR": str(tmp_dir),
        "PYTHONPATH": str(code_dir),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "SIGNIN_PANEL_DATA_DIR": str(data_dir),
        "ODAI_HOST": "127.0.0.1",
        "ODAI_PORT": str(port),
        "ODAI_SUPERADMIN_USERNAME": DRILL_FAKE_USERNAME,
        "ODAI_SUPERADMIN_PASSWORD": DRILL_FAKE_PASSWORD,
        "ODAI_CREDENTIAL_KEY": credential_key,
        "ODAI_SESSION_TTL_SEC": "3600",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }


def _direct_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_request(opener, url, timeout=5.0, method="GET", payload=None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        url, data=data, headers=headers, method=method
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def _start_uvicorn(code_dir, env, log_path):
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        env["ODAI_PORT"],
        "--log-level",
        "warning",
        "--no-access-log",
    ]
    try:
        log_handle = open(log_path, "wb")
    except OSError as exc:
        raise RebuildError("cannot open server log file: %s" % exc) from None
    try:
        return subprocess.Popen(
            cmd,
            cwd=str(code_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        raise RebuildError("cannot start local service: %s" % exc) from None
    finally:
        log_handle.close()


def _stop_process(process):
    if process is None:
        return
    if process.poll() is None:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except OSError:
            try:
                process.terminate()
            except OSError:
                pass
        try:
            process.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except OSError:
                try:
                    process.kill()
                except OSError:
                    pass
            try:
                process.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
    else:
        try:
            process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass


def _wait_ready(process, port, timeout):
    opener = _direct_opener()
    url = "http://127.0.0.1:%d/healthz" % port
    deadline = time.monotonic() + timeout
    last_error = "no response"
    while time.monotonic() < deadline:
        exit_code = process.poll()
        if exit_code is not None:
            raise RebuildError(
                "local service exited during startup with code %s" % exit_code
            )
        try:
            status, _headers, _body = _http_request(opener, url, timeout=1.0)
            if status == 200:
                return
            last_error = "healthz returned HTTP %s" % status
        except Exception as exc:
            last_error = type(exc).__name__
        time.sleep(STARTUP_POLL_INTERVAL_SEC)
    raise RebuildError(
        "local service did not become ready within %.1fs (%s)"
        % (timeout, last_error)
    )


def _health_check_ok(checks, name):
    check = checks.get(name) if isinstance(checks, dict) else None
    return isinstance(check, dict) and check.get("ok") is True


def _verify_service(base_url):
    opener = _direct_opener()
    checks = {}

    status, _headers, body = _http_request(opener, base_url + "/healthz")
    try:
        health = json.loads(body.decode("utf-8"))
    except (UnicodeError, ValueError):
        health = None
    health_status = health.get("status") if isinstance(health, dict) else None
    health_checks = health.get("checks") if isinstance(health, dict) else None
    critical_ok = (
        status == 200
        and isinstance(health_checks, dict)
        and _health_check_ok(health_checks, "db")
        and _health_check_ok(health_checks, "schema")
        and _health_check_ok(health_checks, "scheduler")
    )

    venv_warning = None
    health_ok = False
    if critical_ok and health_status == "ok":
        health_ok = all(
            isinstance(check, dict) and check.get("ok") is not False
            for check in health_checks.values()
        )
    elif critical_ok and health_status == "degraded":
        # A local drill may run from an interpreter whose installed packages
        # have drifted from the checked-in lock file.  Accept that single
        # degraded cause (HTTP 200, venv.ok is False, every other check is
        # not False) and record an explicit warning; any other degraded
        # reason still fails the drill.
        venv_check = health_checks.get("venv")
        only_venv_failed = (
            isinstance(venv_check, dict)
            and venv_check.get("ok") is False
            and all(
                isinstance(check, dict) and check.get("ok") is not False
                for name, check in health_checks.items()
                if name != "venv"
            )
        )
        if only_venv_failed:
            health_ok = True
            venv_warning = {
                "code": "venv_lock_mismatch",
                "mismatch_count": venv_check.get("mismatch_count"),
                "package_count": venv_check.get("package_count"),
                "message": "healthz degraded only by venv/lock mismatch",
            }

    checks["healthz"] = {
        "ok": bool(health_ok),
        "status_code": status,
        "status": health_status,
    }
    if venv_warning is not None:
        checks["healthz"]["venv_warning"] = venv_warning
    if not health_ok:
        raise RebuildError(
            "healthz verification failed (status_code=%s status=%s)"
            % (status, checks["healthz"]["status"])
        )

    status, _headers, body = _http_request(opener, base_url + "/")
    home_ok = (
        status == 200
        and len(body) > 0
        and b"<html" in body.lower()
    )
    checks["home"] = {
        "ok": bool(home_ok),
        "status_code": status,
        "bytes": len(body),
    }
    if not home_ok:
        raise RebuildError("homepage verification failed (status_code=%s)" % status)

    status, _headers, body = _http_request(opener, base_url + "/api/auth/me")
    try:
        me = json.loads(body.decode("utf-8"))
    except (UnicodeError, ValueError):
        me = None
    me_ok = (
        status == 200
        and isinstance(me, dict)
        and "authenticated" in me
        and "has_users" in me
        and isinstance(me.get("auth_config"), dict)
    )
    unauth_status, _headers, _body = _http_request(
        opener, base_url + "/api/auth/sessions"
    )
    login_status, _headers, _body = _http_request(
        opener,
        base_url + "/api/auth/login",
        method="POST",
        payload={"username": "drill_probe_user", "password": "wrong-password"},
    )
    unauth_ok = unauth_status == 401
    login_ok = login_status == 401
    auth_ok = me_ok and unauth_ok and login_ok
    checks["auth"] = {
        "ok": bool(auth_ok),
        "me_status_code": status,
        "authenticated": me.get("authenticated") if isinstance(me, dict) else None,
        "has_users": me.get("has_users") if isinstance(me, dict) else None,
        "unauthenticated_status_code": unauth_status,
        "login_invalid_status_code": login_status,
    }
    if not auth_ok:
        raise RebuildError(
            "auth verification failed (me=%s sessions=%s login=%s)"
            % (status, unauth_status, login_status)
        )
    return checks


def _write_report_file(path, report):
    report_path = Path(path).expanduser()
    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
        os.chmod(report_path, 0o600)
    except OSError as exc:
        raise RebuildError("cannot write report file: %s" % exc) from None


def main(argv=None):
    args = _parse_args(argv)
    started = time.perf_counter()
    timings = {}
    json_stdout = args.format == "json"

    def emit(message):
        stream = sys.stderr if json_stdout else sys.stdout
        print(message, file=stream, flush=True)

    def timed(name, func):
        stage_started = time.perf_counter()
        try:
            result = func()
        except Exception:
            elapsed = time.perf_counter() - stage_started
            timings[name + "_sec"] = round(elapsed, 6)
            emit("stage %s: failed (%.3fs)" % (name, elapsed))
            raise
        elapsed = time.perf_counter() - stage_started
        timings[name + "_sec"] = round(elapsed, 6)
        emit("stage %s: ok (%.3fs)" % (name, elapsed))
        return result

    report = {
        "status": "failed",
        "backup_timestamp": None,
        "files": [],
        "encrypted": False,
        "interpreter": {
            "mode": "reused",
            "path": sys.executable,
            "note": "reuses the current interpreter/venv; no network or pip "
            "install is performed during the drill",
        },
        "server": {
            "mode": "uvicorn",
            "host": "127.0.0.1",
            "note": "uvicorn on a random loopback port is used so the real "
            "FastAPI lifespan/startup path is exercised",
        },
        "env_file_note": "synthetic placeholders only; not production secrets",
        "checks": {},
        "timings": {},
    }
    target_path = None
    auto_target = False
    process = None
    exit_code = 1

    try:
        data_real = _resolve_path(args.data_dir)
        if args.report:
            report_real = _resolve_path(args.report)
            if _paths_overlap(report_real, data_real):
                raise RebuildError(
                    "refusing report path overlapping data directory"
                )
        backup_input = Path(args.backup_dir).expanduser()
        # Validate the target against the raw backup path first so a target
        # inside the production data directory is refused before any backup
        # lookup or filesystem mutation.
        if args.target_dir is not None:
            target_path = _validate_target_path(
                args.target_dir,
                args.data_dir,
                backup_input,
                args.code_dir,
                args.force,
            )
        backup_dir = restore_drill._resolve_backup_dir(args.backup_dir)
        report["backup_timestamp"] = backup_dir.name
        if args.target_dir is None:
            raw_target = Path(tempfile.mkdtemp(prefix="odai-rebuild-drill-"))
            target_path = raw_target
            auto_target = not args.keep
            _validate_target_path(
                raw_target,
                args.data_dir,
                backup_dir,
                args.code_dir,
                args.force,
            )
        else:
            target_path = _validate_target_path(
                target_path,
                args.data_dir,
                backup_dir,
                args.code_dir,
                args.force,
            )
        target_path = timed(
            "prepare",
            lambda: _materialize_target(target_path, args.force),
        )
        report["target_dir"] = str(target_path)

        code_copy, copied_code = timed(
            "code_copy", lambda: _copy_code(args.code_dir, target_path)
        )
        report["code_files"] = copied_code

        data_dir, copied_db, table_counts, encryption_name = timed(
            "restore", lambda: _restore_data(backup_dir, target_path)
        )
        report["files"] = copied_db
        report["tables"] = table_counts
        report["encrypted"] = bool(encryption_name)
        report["encryption"] = encryption_name
        report["data_dir"] = str(data_dir)

        port = _pick_free_port()
        credential_key = _fake_credential_key()
        home_dir = target_path / "home"
        tmp_dir = target_path / "tmp"
        logs_dir = target_path / "logs"
        for directory in (home_dir, tmp_dir, logs_dir):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass

        env_file = target_path / "drill.env"
        timed(
            "env",
            lambda: _write_env_file(
                env_file, data_dir, port, credential_key
            ),
        )
        report["env_file"] = str(env_file)
        server_env = _server_env(
            code_copy, data_dir, home_dir, tmp_dir, port, credential_key
        )
        log_path = logs_dir / "uvicorn.log"
        report["server"]["port"] = port
        report["server"]["log_file"] = str(log_path)

        def startup():
            nonlocal process
            process = _start_uvicorn(code_copy, server_env, log_path)
            _wait_ready(process, port, args.startup_timeout)
            return process

        timed("startup", startup)
        base_url = "http://127.0.0.1:%d" % port
        checks = timed("verify", lambda: _verify_service(base_url))
        report["checks"] = checks
        report["status"] = "ok"
        exit_code = 0
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = str(exc) or type(exc).__name__
        print("error: %s" % report["error"], file=sys.stderr, flush=True)
        exit_code = 1
    finally:
        _stop_process(process)
        elapsed = time.perf_counter() - started
        timings["total_sec"] = round(
            max(elapsed, sum(timings.values())), 6
        )
        report["timings"] = timings
        if args.report:
            try:
                _write_report_file(args.report, report)
            except Exception as exc:
                print(
                    "error: cannot write report: %s" % exc,
                    file=sys.stderr,
                    flush=True,
                )
                if exit_code == 0:
                    exit_code = 1
        if json_stdout:
            print(
                json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True),
                flush=True,
            )
        else:
            if exit_code == 0:
                report_checks = report.get("checks")
                healthz_check = (
                    report_checks.get("healthz", {})
                    if isinstance(report_checks, dict)
                    else {}
                )
                venv_warning = (
                    healthz_check.get("venv_warning")
                    if isinstance(healthz_check, dict)
                    else None
                )
                warning_suffix = ""
                if isinstance(venv_warning, dict):
                    mismatch_count = venv_warning.get("mismatch_count")
                    emit(
                        "warning: healthz degraded only by venv/lock mismatch "
                        "(mismatch_count=%s)" % mismatch_count
                    )
                    warning_suffix = " venv_warning=mismatch_count=%s" % mismatch_count
                emit(
                    "summary: status=ok backup=%s files=%s restore=%.3fs "
                    "startup=%.3fs verify=%.3fs total=%.3fs%s"
                    % (
                        report["backup_timestamp"],
                        ",".join(report["files"]),
                        timings.get("restore_sec", 0.0),
                        timings.get("startup_sec", 0.0),
                        timings.get("verify_sec", 0.0),
                        timings.get("total_sec", 0.0),
                        warning_suffix,
                    )
                )
            else:
                emit(
                    "summary: status=failed backup=%s elapsed=%.3fs"
                    % (
                        report.get("backup_timestamp") or args.backup_dir,
                        timings.get("total_sec", 0.0),
                    )
                )
        if auto_target and target_path is not None:
            shutil.rmtree(target_path, ignore_errors=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
