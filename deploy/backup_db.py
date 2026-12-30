#!/usr/bin/env python3
"""Back up ODAI databases and prune old backups.

Optional Fernet encryption is enabled with ODAI_BACKUP_ENCRYPTION_KEY_FILE;
optional offsite copy is enabled with ODAI_BACKUP_OFFSITE_DIR.  Key material is
never written to manifests, logs or markers.
"""

import argparse
import base64
import contextlib
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import tempfile
from pathlib import Path

DATABASES = ("panel.db", "community.sqlite")
TIMESTAMP_RE = re.compile(r"^\d{8}-\d{6}$")
TIMESTAMP_FORMAT = "%Y%m%d-%H%M%S"
DEFAULT_DATA_DIR = "/opt/signin-panel/data"
DEFAULT_DEST = "/root/odai-backups/auto"
MARKER_NAME = ".last-backup.json"
MARKER_ENV_NAMES = ("ODAI_BACKUP_MARKER", "ODAI_BACKUP_MARKER_PATH")
ENCRYPTION_KEY_ENV = "ODAI_BACKUP_ENCRYPTION_KEY_FILE"
OFFSITE_ENV_NAMES = (
    "ODAI_BACKUP_OFFSITE_DIR",
    "ODAI_BACKUP_OFFSITE_TARGET",
)


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Back up ODAI databases")
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("SIGNIN_PANEL_DATA_DIR") or DEFAULT_DATA_DIR,
        help="ODAI data directory "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--dest",
        default=DEFAULT_DEST,
        help="backup destination directory (default: %(default)s)",
    )
    parser.add_argument(
        "--keep-days",
        type=int,
        default=14,
        help="delete backups older than this many days (default: %(default)s)",
    )
    parser.add_argument(
        "--keep-min",
        type=int,
        default=7,
        help="always keep at least this many newest backups (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    if args.keep_days < 0:
        parser.error("--keep-days must be at least 0")
    if args.keep_min < 1:
        parser.error("--keep-min must be at least 1")
    return args


def _integrity_check(path):
    with contextlib.closing(sqlite3.connect(str(path), timeout=60.0)) as conn:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    if rows != [("ok",)]:
        details = "; ".join(str(row[0]) for row in rows[:5] if row)
        raise RuntimeError(
            "integrity_check failed for %s: %s"
            % (path.name, details or "no result")
        )


def _postgres_source(data_dir):
    # The system timer can run under distro Python. Parse libpq syntax in
    # the project interpreter. Never interpolate a DSN into argv or output.
    interpreter = Path("/opt/signin-panel/.venv/bin/python")
    parser = """
from psycopg.conninfo import conninfo_to_dict
import json, sys
cfg = conninfo_to_dict(sys.stdin.read().strip())
if any(cfg.get(k) for k in ('service', 'options', 'hostaddr')) or cfg.get('port','5432')!='5432':
    raise ValueError()
print(json.dumps([cfg['host'],cfg['dbname']]))
"""
    container = os.getenv("ODAI_PG_CONTAINER", "odai-pg")
    try:
        with (data_dir / "postgres.dsn").open("rb") as src:
            host, database = json.loads(subprocess.check_output(
                [str(interpreter) if interpreter.is_file() else sys.executable, "-I", "-B", "-c", parser],
                stdin=src, stderr=subprocess.DEVNULL, timeout=12))
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", database) or (
                os.getenv("ODAI_PG_DATABASE", database) != database):
            raise ValueError()
        mounted = subprocess.check_output([
            "docker","inspect","-f",
            '{{range .Mounts}}{{if eq .Destination "/run/pg-odai"}}{{.Source}}{{end}}{{end}}',
            container], timeout=12, text=True).strip()
        if not host.startswith("/") or not mounted or not Path(host).samefile(mounted):
            raise ValueError()
    except (OSError, KeyError, ValueError, subprocess.SubprocessError):
        raise ValueError("PostgreSQL backup source does not match the configured database") from None
    return container, database


def _backup_postgres(target, data_dir):
    container, database = _postgres_source(data_dir)
    for _ in range(15):
        if subprocess.run(["docker", "exec", container, "pg_isready", "-q", "-h", "/run/pg-odai",
                           "-U", "postgres", "-d", database], timeout=8, stdin=subprocess.DEVNULL).returncode == 0:
            break
        time.sleep(1)
    else:
        raise RuntimeError("PostgreSQL not ready for backup")
    cmd = ['docker', 'exec', container, 'sh', '-ec',
           'export PGPASSWORD="$(cat /run/odai-password)"\n'
           'exec pg_dump -h /run/pg-odai -U postgres -Fc --schema=public --no-owner --no-acl -d "$1"',
           'backup', database]
    with target.open("xb") as dst:
        os.fchmod(dst.fileno(), 0o600)
        subprocess.run(cmd, check=True, timeout=900, stdin=subprocess.DEVNULL, stdout=dst)
        dst.flush()
        os.fsync(dst.fileno())
    with target.open("rb") as src:
        subprocess.run(['docker', 'exec', '-i', container, 'pg_restore', '--list'],
                       check=True, timeout=180, stdin=src, stdout=subprocess.DEVNULL)


def _backup_database(source, target):
    with contextlib.closing(
        sqlite3.connect(str(source), timeout=60.0)
    ) as source_conn:
        with contextlib.closing(
            sqlite3.connect(str(target), timeout=60.0)
        ) as target_conn:
            source_conn.backup(target_conn, pages=256, sleep=0.05)
    os.chmod(target, 0o600)
    _integrity_check(target)


def _load_encryption_cipher():
    """Load ODAI_BACKUP_ENCRYPTION_KEY_FILE; returns None when unconfigured."""
    raw_path = (os.environ.get(ENCRYPTION_KEY_ENV) or "").strip()
    if not raw_path:
        return None
    path = Path(raw_path).expanduser()
    try:
        info = path.lstat()
    except OSError:
        raise RuntimeError("encryption key file is missing or unreadable") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise RuntimeError("encryption key file must be a regular file")
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        print(
            "warning: encryption key file permissions are too open (%03o); "
            "expected 600 or 400" % mode,
            file=sys.stderr,
        )
    if info.st_size > 1024 * 1024:
        raise RuntimeError("encryption key file is too large")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise RuntimeError("cannot read encryption key file: %s" % exc) from None
    key = data.strip()
    if not key:
        raise RuntimeError("encryption key file is empty")
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        raise RuntimeError("cryptography is required for backup encryption") from None
    try:
        return Fernet(key)
    except (ValueError, TypeError):
        try:
            return Fernet(
                base64.urlsafe_b64encode(hashlib.sha256(key).digest())
            )
        except Exception:
            raise RuntimeError("invalid encryption key") from None


def _encrypt_file_in_place(path, cipher):
    try:
        plaintext = path.read_bytes()
    except OSError as exc:
        raise RuntimeError("cannot read backup file for encryption: %s" % exc) from None
    token = cipher.encrypt(plaintext)
    temp_path = path.parent / ("." + path.name + ".enc.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(temp_path), flags, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(token)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)


def _offsite_setting():
    for name in OFFSITE_ENV_NAMES:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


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


def _validate_offsite_root(offsite_root, dest, data_dir):
    offsite_real = _resolve_path(offsite_root)
    dest_real = _resolve_path(dest)
    data_real = _resolve_path(data_dir)
    if _paths_overlap(offsite_real, dest_real):
        raise RuntimeError(
            "offsite destination overlaps primary backup directory"
        )
    if _paths_overlap(offsite_real, data_real):
        raise RuntimeError("offsite destination overlaps data directory")


def _copy_offsite(backup_dir, offsite_root, stamp, manifest_files):
    offsite = Path(os.path.abspath(os.path.expanduser(str(offsite_root))))
    try:
        offsite.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(
            "cannot create offsite destination: %s"
            % (getattr(exc, "strerror", None) or type(exc).__name__)
        ) from None
    if not offsite.is_dir():
        raise RuntimeError("offsite destination is not a directory")
    target_dir = offsite / stamp
    if target_dir.exists():
        raise RuntimeError("offsite backup already exists: %s" % stamp)
    try:
        temp_dir = Path(
            tempfile.mkdtemp(prefix=".tmp-%s-" % stamp, dir=str(offsite))
        )
    except OSError as exc:
        raise RuntimeError(
            "cannot create offsite temporary directory: %s"
            % (getattr(exc, "strerror", None) or type(exc).__name__)
        ) from None
    try:
        os.chmod(temp_dir, 0o700)
        for entry in manifest_files:
            name = entry["name"]
            source = backup_dir / name
            target = temp_dir / name
            try:
                with open(source, "rb") as src:
                    with open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst, 1024 * 1024)
                        dst.flush()
                        os.fsync(dst.fileno())
                os.chmod(target, 0o600)
            except OSError as exc:
                raise RuntimeError(
                    "offsite copy failed for %s: %s"
                    % (
                        name,
                        getattr(exc, "strerror", None)
                        or type(exc).__name__,
                    )
                ) from None
            digest, size = _sha256_and_size(target)
            if size != entry["size"] or digest.lower() != entry["sha256"].lower():
                raise RuntimeError(
                    "offsite sha256 verification failed for %s" % name
                )
        source_manifest = backup_dir / "manifest.json"
        target_manifest = temp_dir / "manifest.json"
        try:
            shutil.copyfile(source_manifest, target_manifest)
            os.chmod(target_manifest, 0o600)
        except OSError as exc:
            raise RuntimeError(
                "offsite copy failed for manifest.json: %s"
                % (getattr(exc, "strerror", None) or type(exc).__name__)
            ) from None
        if _sha256_and_size(target_manifest) != _sha256_and_size(source_manifest):
            raise RuntimeError(
                "offsite sha256 verification failed for manifest.json"
            )
        os.replace(temp_dir, target_dir)
        return target_dir
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def _previous_offsite_success(data_dir):
    marker_path = _marker_path(data_dir)
    try:
        if marker_path.stat().st_size > 1024 * 1024:
            return None
        with open(marker_path, "r", encoding="utf-8") as handle:
            marker = json.load(handle)
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(marker, dict):
        return None
    offsite = marker.get("offsite")
    if not isinstance(offsite, dict):
        return None
    value = offsite.get("last_success_at")
    if isinstance(value, str) and value.strip():
        return value
    return None


def _sanitize_error(exc):
    return (str(exc) or type(exc).__name__)[:300]


def _sha256_and_size(path):
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _parse_backup_time(name):
    if not TIMESTAMP_RE.fullmatch(name):
        return None
    try:
        return datetime.datetime.strptime(name, TIMESTAMP_FORMAT)
    except ValueError:
        return None


def _validate_removal_target(path, dest_real):
    if path.is_symlink():
        raise RuntimeError("refusing to remove symlink: %s" % path)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError("refusing to remove non-directory: %s" % path)
    real = os.path.realpath(path)
    if real == dest_real:
        raise RuntimeError("refusing to remove destination directory: %s" % path)
    if os.path.dirname(real) != dest_real:
        raise RuntimeError("refusing to remove path outside destination: %s" % path)


def _prune_backups(dest, keep_days, keep_min, now):
    dest_real = os.path.realpath(dest)
    cutoff = now - datetime.timedelta(days=keep_days)
    candidates = []
    with os.scandir(dest) as entries:
        for entry in entries:
            path = Path(entry.path)
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            parsed = _parse_backup_time(entry.name)
            if parsed is None:
                continue
            candidates.append((parsed, entry.name, path))

    # Newest first; the timestamp name is unique by the second.
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)

    removed = 0
    had_error = False
    for index, (parsed, _name, path) in enumerate(candidates):
        if index < keep_min or parsed >= cutoff:
            continue
        try:
            _validate_removal_target(path, dest_real)
            shutil.rmtree(path)
        except Exception as exc:
            print(
                "warning: failed to remove %s: %s" % (path, exc),
                file=sys.stderr,
            )
            had_error = True
            continue
        removed += 1
    return removed, had_error


def _write_manifest(backup_dir, stamp, created_at, files, extra=None):
    manifest = {
        "timestamp": stamp,
        "created_at": created_at,
        "files": files,
    }
    if extra:
        manifest.update(extra)
    manifest_path = backup_dir / "manifest.json"
    temp_path = backup_dir / ".manifest.json.tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    os.chmod(temp_path, 0o600)
    os.replace(temp_path, manifest_path)


def _marker_path(data_dir):
    for name in MARKER_ENV_NAMES:
        value = (os.environ.get(name) or "").strip()
        if value:
            return Path(value)
    return Path(data_dir) / MARKER_NAME


def _write_last_backup(data_dir, stamp, created_at, files, extra=None):
    """Best-effort freshness marker; no backup paths or secrets are stored."""
    marker = {
        "timestamp": stamp,
        "created_at": created_at,
        "files": files,
    }
    if extra:
        marker.update(extra)
    marker_path = _marker_path(data_dir)
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = marker_path.parent / (marker_path.name + ".tmp")
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(
                marker, handle, ensure_ascii=False, indent=2, sort_keys=True
            )
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            data_stat = os.stat(data_dir)
            if os.geteuid() == 0:
                os.chown(temp_path, data_stat.st_uid, data_stat.st_gid)
        except OSError:
            pass
        # The service runs as an unprivileged user that must read this marker.
        os.chmod(temp_path, 0o644)
        os.replace(temp_path, marker_path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def main(argv=None):
    args = _parse_args(argv)
    data_dir = Path(args.data_dir)
    dest = Path(args.dest)

    if not data_dir.is_dir():
        print(
            "error: data directory does not exist: %s" % data_dir,
            file=sys.stderr,
        )
        return 1

    postgres = any((data_dir / name).exists() for name in ("postgres.required", "postgres.dsn"))
    sources = ["panel.dump"] if postgres else []
    for name in (() if postgres else DATABASES):
        source = data_dir / name
        try:
            info = source.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            print(
                "error: cannot inspect database %s: %s" % (source, exc),
                file=sys.stderr,
            )
            return 1
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            print("error: not a regular file: %s" % source, file=sys.stderr)
            return 1
        sources.append(name)
    if not sources:
        print(
            "error: no databases found in %s" % data_dir,
            file=sys.stderr,
        )
        return 1

    try:
        cipher = _load_encryption_cipher()
    except Exception as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1

    try:
        dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        print(
            "error: cannot create destination %s: %s" % (dest, exc),
            file=sys.stderr,
        )
        return 1

    now = datetime.datetime.now()
    stamp = now.strftime(TIMESTAMP_FORMAT)
    backup_dir = dest / stamp
    try:
        os.mkdir(backup_dir, 0o700)
    except FileExistsError:
        print(
            "error: backup directory already exists: %s" % backup_dir,
            file=sys.stderr,
        )
        return 1
    except OSError as exc:
        print(
            "error: cannot create backup directory %s: %s" % (backup_dir, exc),
            file=sys.stderr,
        )
        return 1

    try:
        os.chmod(backup_dir, 0o700)
        manifest_files = []
        total_size = 0
        for name in sources:
            source = data_dir / name
            target = backup_dir / name
            if postgres:
                _backup_postgres(target, data_dir)
            else:
                _backup_database(source, target)
            if cipher is not None:
                _encrypt_file_in_place(target, cipher)
            digest, size = _sha256_and_size(target)
            manifest_files.append(
                {"name": name, "size": size, "sha256": digest}
            )
            total_size += size
        created_at = now.astimezone().isoformat()
        manifest_extra = None
        if cipher is not None:
            manifest_extra = {"encrypted": True, "encryption": "fernet"}
        _write_manifest(
            backup_dir,
            stamp,
            created_at,
            manifest_files,
            extra=manifest_extra,
        )
    except Exception as exc:
        shutil.rmtree(backup_dir, ignore_errors=True)
        print("error: backup failed: %s" % exc, file=sys.stderr)
        return 1

    offsite_setting = _offsite_setting()
    offsite_status = None
    if offsite_setting:
        previous_success = _previous_offsite_success(data_dir)
        attempt_at = datetime.datetime.now().astimezone().isoformat()
        try:
            _validate_offsite_root(offsite_setting, dest, data_dir)
            _copy_offsite(
                backup_dir, offsite_setting, stamp, manifest_files
            )
        except Exception as exc:
            error = _sanitize_error(exc)
            for marker_path in (
                str(Path(offsite_setting).expanduser()),
                str(_resolve_path(offsite_setting)),
            ):
                if marker_path and marker_path != ".":
                    error = error.replace(marker_path, "<offsite>")
            print(
                "warning: offsite copy failed: %s" % error,
                file=sys.stderr,
            )
            offsite_status = {
                "configured": True,
                "ok": False,
                "last_attempt_at": attempt_at,
                "last_success_at": previous_success,
                "last_error": error,
            }
        else:
            offsite_status = {
                "configured": True,
                "ok": True,
                "last_attempt_at": attempt_at,
                "last_success_at": attempt_at,
                "last_error": None,
            }

    marker_extra = {}
    if cipher is not None:
        marker_extra.update({"encrypted": True, "encryption": "fernet"})
    if offsite_status is not None:
        marker_extra["offsite"] = offsite_status
    try:
        _write_last_backup(
            data_dir,
            stamp,
            created_at,
            manifest_files,
            extra=marker_extra or None,
        )
    except Exception as exc:
        print(
            "warning: failed to write backup freshness marker: %s" % exc,
            file=sys.stderr,
        )

    removed, cleanup_error = _prune_backups(
        dest, args.keep_days, args.keep_min, now
    )
    extras = []
    if cipher is not None:
        extras.append("encrypted=fernet")
    if offsite_status is not None:
        extras.append(
            "offsite=%s" % ("ok" if offsite_status["ok"] else "failed")
        )
    print(
        "backup ok: %s files=%s bytes=%d removed=%d%s"
        % (
            backup_dir,
            ",".join(sources),
            total_size,
            removed,
            (" " + " ".join(extras)) if extras else "",
        )
    )
    return 1 if cleanup_error else 0


if __name__ == "__main__":
    sys.exit(main())
