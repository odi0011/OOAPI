#!/usr/bin/env python3
"""Run an isolated restore drill against an odai SQLite backup.

Backup files are verified and copied to an isolated work directory; production
data is never modified.  Only the standard library is used for unencrypted
backups; encrypted backups lazily import cryptography and decrypt with the key
in ODAI_BACKUP_ENCRYPTION_KEY_FILE.  Output contains file names, hashes, row
counts and timings only, never row contents or secrets.
"""

from __future__ import annotations

import argparse
import base64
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
import tempfile
import time
from pathlib import Path

DATABASES = ("panel.db", "community.sqlite", "panel.dump")
REQUIRED_TABLES = {
    "panel.db": ("users", "accounts", "sessions", "settings"),
    "community.sqlite": ("kv",),
}
TIMESTAMP_RE = re.compile(r"^\d{8}-\d{6}$")
TIMESTAMP_FORMAT = "%Y%m%d-%H%M%S"
DEFAULT_BACKUP_DIR = "/root/odai-backups/auto"
DEFAULT_DATA_DIR = "/opt/signin-panel/data"
ENCRYPTION_KEY_ENV = "ODAI_BACKUP_ENCRYPTION_KEY_FILE"
SUPPORTED_ENCRYPTION = ("fernet",)


class DrillError(Exception):
    """Expected drill failure with a concise, non-sensitive message."""


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Verify an ODAI database backup in an isolated directory"
    )
    parser.add_argument(
        "--backup-dir",
        default=DEFAULT_BACKUP_DIR,
        help="backup directory, or base directory containing timestamped "
        "backups to choose from (default: %(default)s)",
    )
    parser.add_argument(
        "--work-dir",
        default=None,
        help="isolated restore directory (default: temporary directory)",
    )
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("SIGNIN_PANEL_DATA_DIR") or DEFAULT_DATA_DIR,
        help="production data directory that work-dir must not overlap "
        "(default: $SIGNIN_PANEL_DATA_DIR or %(default)s)",
    )
    return parser.parse_args(argv)


def _parse_backup_time(name):
    if not TIMESTAMP_RE.fullmatch(name):
        return None
    try:
        return datetime.datetime.strptime(name, TIMESTAMP_FORMAT)
    except ValueError:
        return None


def _resolve_path(path):
    return Path(os.path.realpath(os.path.abspath(os.path.expanduser(str(path)))))


def _is_within(path, parent):
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _looks_like_backup_dir(path):
    if _parse_backup_time(path.name) is not None:
        return True
    if (path / "manifest.json").exists():
        return True
    return any((path / name).exists() for name in DATABASES)


def _resolve_backup_dir(raw):
    path = Path(raw).expanduser()
    if not path.is_dir():
        raise DrillError("backup directory does not exist: %s" % path)
    if _looks_like_backup_dir(path):
        return path.resolve()

    candidates = []
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                parsed = _parse_backup_time(entry.name)
                if parsed is None or entry.is_symlink():
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                candidates.append((parsed, entry.name, Path(entry.path)))
    except OSError as exc:
        raise DrillError("cannot list backup directory: %s" % exc) from None
    if not candidates:
        raise DrillError("no valid timestamped backup directory in %s" % path)
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2].resolve()


def _prepare_work_dir(work_dir, backup_dir, data_dir, explicit):
    work_real = _resolve_path(work_dir)
    backup_real = _resolve_path(backup_dir)
    data_real = _resolve_path(data_dir)
    if _is_within(work_real, data_real) or _is_within(data_real, work_real):
        raise DrillError(
            "refusing work directory overlapping data directory: %s" % work_dir
        )
    if (
        work_real == backup_real
        or _is_within(work_real, backup_real)
        or _is_within(backup_real, work_real)
    ):
        raise DrillError(
            "refusing work directory overlapping backup directory: %s"
            % work_dir
        )
    if explicit:
        path = Path(work_dir).expanduser()
        if path.exists() and not path.is_dir():
            raise DrillError("work directory is not a directory: %s" % work_dir)
        try:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(path, 0o700)
        except OSError as exc:
            raise DrillError("cannot create work directory: %s" % exc) from None
        return path
    try:
        os.chmod(work_dir, 0o700)
    except OSError:
        pass
    return Path(work_dir)


def _load_manifest_payload(backup_dir):
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise DrillError("missing manifest.json in backup directory")
    try:
        if manifest_path.stat().st_size > 4 * 1024 * 1024:
            raise DrillError("manifest.json is too large")
        with open(manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except DrillError:
        raise
    except (OSError, ValueError, UnicodeError) as exc:
        raise DrillError("cannot read manifest.json: %s" % exc) from None
    if not isinstance(manifest, dict):
        raise DrillError("manifest.json must be a JSON object")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise DrillError("manifest.json has no files list")

    entries = []
    seen = set()
    for item in files:
        if not isinstance(item, dict):
            raise DrillError("invalid file entry in manifest.json")
        name = item.get("name")
        if not isinstance(name, str) or name not in DATABASES:
            raise DrillError("unexpected file in manifest.json: %r" % (name,))
        if name in seen:
            raise DrillError("duplicate file in manifest.json: %s" % name)
        seen.add(name)
        size = item.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise DrillError("invalid size for %s in manifest.json" % name)
        sha256 = item.get("sha256")
        if not isinstance(sha256, str) or not re.fullmatch(
            r"[0-9a-fA-F]{64}", sha256
        ):
            raise DrillError("invalid sha256 for %s in manifest.json" % name)
        entries.append(
            {"name": name, "size": size, "sha256": sha256.lower()}
        )

    encryption = manifest.get("encryption")
    encrypted_flag = manifest.get("encrypted")
    if encrypted_flag is not None and not isinstance(encrypted_flag, bool):
        raise DrillError("invalid encrypted flag in manifest.json")
    encryption_name = None
    if encryption is not None:
        if isinstance(encryption, dict):
            algorithm = encryption.get("algorithm")
        else:
            algorithm = encryption
        if not isinstance(algorithm, str) or not algorithm.strip():
            raise DrillError("invalid encryption metadata in manifest.json")
        normalized = algorithm.strip().lower()
        if normalized == "fernet-v1":
            normalized = "fernet"
        if normalized not in SUPPORTED_ENCRYPTION:
            raise DrillError("unsupported backup encryption: %s" % algorithm)
        encryption_name = normalized
    if encrypted_flag is True and encryption_name is None:
        encryption_name = "fernet"
    if encrypted_flag is False and encryption_name is not None:
        raise DrillError("conflicting encryption metadata in manifest.json")
    return entries, encryption_name


def _load_manifest(backup_dir):
    entries, _encryption = _load_manifest_payload(backup_dir)
    return entries


def _load_encryption_cipher():
    """Load ODAI_BACKUP_ENCRYPTION_KEY_FILE lazily; never prints key material."""
    raw_path = (os.environ.get(ENCRYPTION_KEY_ENV) or "").strip()
    if not raw_path:
        raise DrillError(
            "backup is encrypted but %s is not set" % ENCRYPTION_KEY_ENV
        )
    path = Path(raw_path).expanduser()
    try:
        info = path.lstat()
    except OSError:
        raise DrillError(
            "encryption key file is missing or unreadable"
        ) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise DrillError("encryption key file must be a regular file")
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        print(
            "warning: encryption key file permissions are too open (%03o); "
            "expected 600 or 400" % mode,
            file=sys.stderr,
            flush=True,
        )
    try:
        if info.st_size > 1024 * 1024:
            raise DrillError("encryption key file is too large")
        data = path.read_bytes()
    except DrillError:
        raise
    except OSError as exc:
        raise DrillError(
            "cannot read encryption key file: %s" % exc
        ) from None
    key = data.strip()
    if not key:
        raise DrillError("encryption key file is empty")
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        raise DrillError(
            "cryptography is required to decrypt backups"
        ) from None
    try:
        cipher = Fernet(key)
    except (ValueError, TypeError):
        try:
            cipher = Fernet(
                base64.urlsafe_b64encode(hashlib.sha256(key).digest())
            )
        except Exception:
            raise DrillError("invalid encryption key") from None
    return cipher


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


def _verify_manifest_files(backup_dir, entries):
    for entry in entries:
        name = entry["name"]
        path = backup_dir / name
        try:
            info = path.lstat()
        except OSError:
            raise DrillError("missing backup file: %s" % name) from None
        if not stat.S_ISREG(info.st_mode):
            raise DrillError("backup file is not a regular file: %s" % name)
        digest, size = _sha256_and_size(path)
        problems = []
        if size != entry["size"]:
            problems.append(
                "size expected=%d actual=%d" % (entry["size"], size)
            )
        if digest.lower() != entry["sha256"]:
            problems.append(
                "sha256 expected=%s actual=%s" % (entry["sha256"], digest)
            )
        if problems:
            raise DrillError(
                "manifest mismatch for %s: %s" % (name, ", ".join(problems))
            )


def _copy_to_work_dir(backup_dir, work_dir, entries, cipher=None):
    copied = []
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    for entry in entries:
        name = entry["name"]
        source = backup_dir / name
        target = work_dir / name
        if cipher is not None:
            try:
                token = source.read_bytes()
            except OSError as exc:
                raise DrillError(
                    "cannot read encrypted backup %s: %s" % (name, exc)
                ) from None
            try:
                plaintext = cipher.decrypt(token)
            except Exception:
                raise DrillError(
                    "failed to decrypt %s (wrong key or corrupted backup)"
                    % name
                ) from None
            try:
                fd = os.open(str(target), flags, 0o600)
                with os.fdopen(fd, "wb") as dst:
                    dst.write(plaintext)
                    dst.flush()
                    os.fsync(dst.fileno())
                os.chmod(target, 0o600)
            except OSError as exc:
                try:
                    os.unlink(str(target))
                except OSError:
                    pass
                raise DrillError(
                    "cannot write decrypted %s to work directory: %s"
                    % (name, exc)
                ) from None
            copied.append(name)
            continue
        try:
            with open(source, "rb") as src:
                fd = os.open(str(target), flags, 0o600)
                with os.fdopen(fd, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                    dst.flush()
                    os.fsync(dst.fileno())
            os.chmod(target, 0o600)
        except OSError as exc:
            raise DrillError("cannot copy %s to work directory: %s" % (name, exc)) from None
        copied.append(name)
    return copied


def _readonly_connect(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute("SELECT 1").fetchone()
        if row is None or row[0] != 1:
            raise DrillError("read-only check failed for %s" % Path(path).name)
    except Exception:
        conn.close()
        raise
    return conn


def _restore_postgres(path):
    """Restore into a disposable, networkless server with no host mounts."""
    tables = ("users", "accounts", "sessions", "settings", "gateway_usage_logs",
              "gateway_keys", "hosting_ledger", "kv", "odai_schema", "runs", "hosting",
              "hosting_accounts", "hosting_requests", "hosting_daily_usage", "hosting_budget_holds",
              "gateway_charge_holds", "odai_log_index", "settlement_audit", "room_heal_audit",
              "oauth_states", "user_oauth_identities", "dot_connectors", "dot_subscriptions",
              "dot_tasks", "dot_outbox")
    container = None
    try:
        container = subprocess.check_output([
            "docker", "run", "--rm", "-d", "--network=none", "--pull=never",
            "--tmpfs", "/var/lib/postgresql:rw,size=1g", "--memory=1536m",
            "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "postgres:18-alpine",
            "-c", "listen_addresses=127.0.0.1",
        ], timeout=60, text=True).strip()
        if not re.fullmatch("[0-9a-f]{64}", container):
            container = None
            raise DrillError("Invalid restore container")
        cmd = ["docker", "exec", "-i", container]
        for _ in range(60):
            # TCP becomes ready only after the temporary init server stops.
            if subprocess.run(cmd + ["pg_isready", "-q", "-h", "127.0.0.1", "-U", "postgres"],
                              stdin=subprocess.DEVNULL, timeout=8).returncode == 0:
                break
            time.sleep(1)
        else:
            raise DrillError("Isolated PostgreSQL server failed to start")
        with path.open("rb") as src:
            subprocess.run(cmd + ["pg_restore", "--clean", "--if-exists", "--exit-on-error", "--no-owner", "--no-acl",
                                  "-U", "postgres", "-d", "postgres"],
                           stdin=src, check=True, timeout=900, stderr=subprocess.DEVNULL)
        def scalar(sql):
            return subprocess.check_output(cmd + ["psql", "-XAt", "-v", "ON_ERROR_STOP=1",
                "-U", "postgres", "-c", sql], timeout=60, text=True, stdin=subprocess.DEVNULL).strip()

        if scalar("SELECT version FROM odai_schema") != "1":
            raise DrillError("Unsupported PostgreSQL schema version")
        triggers = {"platform_claim", "host_user_disabled", "host_user_deleted", "host_first_admin",
                    "notice_audit_change", "odai_log_changed"}
        # Backups taken before the additive wallet migration are still valid.
        if scalar("SELECT to_regclass('wallet_journal') IS NOT NULL") == "t":
            tables += ("wallet_journal",)
            triggers.add("odai_wallet_change")
            if scalar("""SELECT count(*) FROM users u LEFT JOIN LATERAL
                         (SELECT after_units FROM wallet_journal WHERE user_id=u.id
                          ORDER BY id DESC LIMIT 1) j ON true
                         WHERE j.after_units IS DISTINCT FROM round(u.balance_od::text::numeric*100000000)""") != "0":
                raise DrillError("Restored wallet balances do not match their journal")
        found = scalar("""SELECT tgname FROM pg_trigger t JOIN pg_class p ON p.oid=t.tgrelid
                        WHERE p.relnamespace=current_schema()::regnamespace
                        AND NOT t.tgisinternal AND t.tgenabled IN ('O','A')""").splitlines()
        if not triggers.issubset(found):
            raise DrillError("Missing PostgreSQL triggers")
        query = "SELECT " + ",".join("(SELECT count(*) FROM " + t + ")" for t in tables)
        row = subprocess.check_output(cmd + ["psql", "-XAt", "-U", "postgres", "-c", query],
                                      timeout=60, text=True, stdin=subprocess.DEVNULL)
        counts = dict(zip(tables, map(int, row.strip().split("|")), strict=True))
        if counts["gateway_usage_logs"] != counts["odai_log_index"]:
            raise DrillError("Log index coverage mismatch")
        if counts["odai_schema"] != 1:
            raise DrillError("Invalid schema version table")
        return counts
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise DrillError("Isolated PostgreSQL restore failed: " + type(exc).__name__) from None
    finally:
        if container:
            subprocess.run(["docker", "rm", "-f", container], stdout=subprocess.DEVNULL,
                           stdin=subprocess.DEVNULL, timeout=60, check=True)


def _check_integrity(path):
    name = Path(path).name
    try:
        conn = _readonly_connect(path)
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
        finally:
            conn.close()
    except DrillError:
        raise
    except sqlite3.Error as exc:
        raise DrillError("cannot open %s read-only: %s" % (name, exc)) from None
    if rows != [("ok",)]:
        details = "; ".join(str(row[0]) for row in rows[:5] if row)
        raise DrillError(
            "integrity_check failed for %s: %s"
            % (name, details or "no result")
        )


def _check_tables(path, db_name):
    required = REQUIRED_TABLES.get(db_name)
    if not required:
        return {}
    try:
        conn = _readonly_connect(path)
        try:
            present = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            missing = [name for name in required if name not in present]
            if missing:
                raise DrillError(
                    "missing key tables in %s: %s"
                    % (db_name, ",".join(missing))
                )
            counts = {}
            for name in required:
                row = conn.execute(
                    'SELECT COUNT(*) FROM "%s"' % name
                ).fetchone()
                counts[name] = int(row[0])
        finally:
            conn.close()
    except DrillError:
        raise
    except sqlite3.Error as exc:
        raise DrillError("cannot read %s: %s" % (db_name, exc)) from None
    return counts


def _run_step(name, func, timings):
    started = time.perf_counter()
    try:
        result = func()
    except Exception as exc:
        elapsed = time.perf_counter() - started
        timings.append((name, elapsed, False))
        print(
            "step %s: failed (%.3fs)" % (name, elapsed),
            flush=True,
        )
        if isinstance(exc, DrillError):
            raise
        raise DrillError(str(exc)) from exc
    elapsed = time.perf_counter() - started
    timings.append((name, elapsed, True))
    print("step %s: ok (%.3fs)" % (name, elapsed), flush=True)
    return result


def main(argv=None):
    args = _parse_args(argv)
    started = time.perf_counter()
    timings = []
    selected_backup = None
    temp_work_dir = None
    try:
        backup_dir = _run_step(
            "resolve-backup",
            lambda: _resolve_backup_dir(args.backup_dir),
            timings,
        )
        selected_backup = backup_dir

        explicit_work = args.work_dir is not None
        if explicit_work:
            work_dir = Path(args.work_dir).expanduser()
        else:
            work_dir = Path(tempfile.mkdtemp(prefix="odai-restore-drill-"))
            temp_work_dir = work_dir

        work_dir = _run_step(
            "prepare-work",
            lambda: _prepare_work_dir(
                work_dir, backup_dir, args.data_dir, explicit_work
            ),
            timings,
        )

        entries, encryption_name = _run_step(
            "manifest",
            lambda: _load_manifest_payload(backup_dir),
            timings,
        )
        _run_step(
            "checksum",
            lambda: _verify_manifest_files(backup_dir, entries),
            timings,
        )
        cipher = None
        if encryption_name is not None:
            cipher = _run_step(
                "encryption-key",
                _load_encryption_cipher,
                timings,
            )
        copied = _run_step(
            "copy",
            lambda: _copy_to_work_dir(backup_dir, work_dir, entries, cipher),
            timings,
        )

        pg_counts = {}
        def integrity_step():
            for name in copied:
                if name == "panel.dump":
                    pg_counts[name] = _restore_postgres(work_dir / name)
                else:
                    _check_integrity(work_dir / name)
            return copied

        _run_step("integrity", integrity_step, timings)

        all_counts = {}

        def tables_step():
            for name in copied:
                counts = pg_counts.get(name) or _check_tables(work_dir / name, name)
                all_counts[name] = counts
                summary = " ".join(
                    "%s=%d" % (key, value)
                    for key, value in counts.items()
                )
                print("tables %s: %s" % (name, summary), flush=True)
            return all_counts

        _run_step("tables", tables_step, timings)

        row_summary = ";".join(
            "%s(%s)"
            % (
                name,
                ",".join(
                    "%s=%d" % (key, value)
                    for key, value in all_counts[name].items()
                ),
            )
            for name in copied
        )
        elapsed = time.perf_counter() - started
        print(
            "summary: status=ok backup=%s files=%s rows=%s elapsed=%.3fs"
            % (backup_dir, ",".join(copied), row_summary, elapsed),
            flush=True,
        )
        return 0
    except Exception as exc:
        elapsed = time.perf_counter() - started
        print("error: %s" % exc, file=sys.stderr, flush=True)
        print(
            "summary: status=failed backup=%s steps_ok=%d elapsed=%.3fs"
            % (
                selected_backup or args.backup_dir,
                sum(1 for _name, _elapsed, ok in timings if ok),
                elapsed,
            ),
            flush=True,
        )
        return 1
    finally:
        if temp_work_dir is not None:
            shutil.rmtree(temp_work_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
