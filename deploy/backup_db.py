#!/usr/bin/env python3
"""Back up odai SQLite databases and prune old backups."""

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
from pathlib import Path

DATABASES = ("panel.db", "community.sqlite")
TIMESTAMP_RE = re.compile(r"^\d{8}-\d{6}$")
TIMESTAMP_FORMAT = "%Y%m%d-%H%M%S"
DEFAULT_DATA_DIR = "/opt/signin-panel/data"
DEFAULT_DEST = "/root/odai-backups/auto"
MARKER_NAME = ".last-backup.json"
MARKER_ENV_NAMES = ("ODAI_BACKUP_MARKER", "ODAI_BACKUP_MARKER_PATH")


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Back up odai SQLite databases")
    parser.add_argument(
        "--data-dir",
        default=DEFAULT_DATA_DIR,
        help="data directory containing panel.db and community.sqlite "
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


def _write_manifest(backup_dir, stamp, created_at, files):
    manifest = {
        "timestamp": stamp,
        "created_at": created_at,
        "files": files,
    }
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


def _write_last_backup(data_dir, stamp, created_at, files):
    """Best-effort freshness marker; no backup paths or secrets are stored."""
    marker = {
        "timestamp": stamp,
        "created_at": created_at,
        "files": files,
    }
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

    sources = [name for name in DATABASES if (data_dir / name).exists()]
    if not sources:
        print(
            "error: no databases found in %s" % data_dir,
            file=sys.stderr,
        )
        return 1
    for name in sources:
        source = data_dir / name
        if not source.is_file():
            print("error: not a regular file: %s" % source, file=sys.stderr)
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
            _backup_database(source, target)
            digest, size = _sha256_and_size(target)
            manifest_files.append(
                {"name": name, "size": size, "sha256": digest}
            )
            total_size += size
        created_at = now.isoformat(timespec="seconds")
        _write_manifest(
            backup_dir,
            stamp,
            created_at,
            manifest_files,
        )
    except Exception as exc:
        shutil.rmtree(backup_dir, ignore_errors=True)
        print("error: backup failed: %s" % exc, file=sys.stderr)
        return 1

    try:
        _write_last_backup(data_dir, stamp, created_at, manifest_files)
    except Exception as exc:
        print(
            "warning: failed to write backup freshness marker: %s" % exc,
            file=sys.stderr,
        )

    removed, cleanup_error = _prune_backups(
        dest, args.keep_days, args.keep_min, now
    )
    print(
        "backup ok: %s files=%s bytes=%d removed=%d"
        % (backup_dir, ",".join(sources), total_size, removed)
    )
    return 1 if cleanup_error else 0


if __name__ == "__main__":
    sys.exit(main())
