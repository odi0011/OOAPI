#!/usr/bin/env python3
"""Local key/secret rotation helper.

Subcommands:
  credential  Re-encrypt panel DB secrets under the current ODAI_CREDENTIAL_KEY
              using ODAI_CREDENTIAL_KEY_PREVIOUS (or *_OPENAI_*) for old rows.
  sessions    Revoke all panel login sessions (tokens are random server-side
              values; revoking them is the session rotation operation).
  backup      Re-encrypt an existing timestamped Fernet backup directory from
              an old key file to a new key file with a fresh manifest.
  gateway-vault
              Rotate the internal .gateway-vault key and re-encrypt sealed
              gateway keys/test traces, retaining .gateway-vault.previous.

Every subcommand refuses to print key material or row contents. Credential and
sessions default to dry-run and require --apply for mutations; backup writes a
new destination directory and requires --apply too.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))


def _error(message: str) -> int:
    print("error: %s" % message, file=sys.stderr)
    return 1


def _db_paths(data_dir: str):
    from app import db

    root = Path(data_dir).expanduser()
    if root.is_symlink() or not root.is_dir():
        raise ValueError("data directory does not exist or is not a real directory")
    root = root.resolve()
    db_path = root / "panel.db"
    if (root / "postgres.required").exists() or (root / "postgres.dsn").exists():
        db.DATA_DIR, db.DB_PATH = root, db_path
        return db
    try:
        info = db_path.lstat()
    except OSError:
        raise ValueError("panel.db is missing") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError("panel.db must be a regular file")
    db.DATA_DIR = root
    db.DB_PATH = db_path
    return db


def _credential(args) -> int:
    try:
        db = _db_paths(args.data_dir)
    except ValueError as exc:
        return _error(str(exc))
    if not db.credential_encryption_enabled():
        return _error("ODAI_CREDENTIAL_KEY is missing or invalid")
    try:
        with db.db() as conn:
            stats = db.rotate_credential_secrets(conn)
            if not args.apply:
                conn.rollback()
    except Exception as exc:
        return _error("credential rotation failed: %s" % type(exc).__name__)
    mode = "applied" if args.apply else "dry-run"
    summary = " ".join("%s=%d" % (key, value) for key, value in stats.items())
    print("credential rotation %s: %s" % (mode, summary), flush=True)
    if stats["failed"]:
        print(
            "warning: %d encrypted row(s) could not be decrypted; verify the "
            "previous key environment variables" % stats["failed"],
            file=sys.stderr,
        )
        return 1
    return 0


def _sessions(args) -> int:
    try:
        db = _db_paths(args.data_dir)
    except ValueError as exc:
        return _error(str(exc))
    try:
        with db.db() as conn:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'"
            ).fetchone()
            if not table:
                print("session rotation %s: revoked=0" % ("applied" if args.apply else "dry-run"))
                return 0
            if not args.apply:
                count = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] or 0)
                print("session rotation dry-run: would_revoke=%d" % count)
                return 0
            cur = conn.execute("DELETE FROM sessions")
            revoked = int(cur.rowcount or 0)
    except Exception as exc:
        return _error("session rotation failed: %s" % type(exc).__name__)
    print("session rotation applied: revoked=%d" % revoked)
    return 0


def _load_key_file(raw_path: str, label: str):
    path = Path(raw_path).expanduser()
    try:
        info = path.lstat()
    except OSError:
        raise ValueError("%s key file is missing or unreadable" % label) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError("%s key file must be a regular file" % label)
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        print(
            "warning: %s key file permissions are too open (%03o); expected 600 or 400"
            % (label, mode),
            file=sys.stderr,
        )
    if info.st_size > 1024 * 1024:
        raise ValueError("%s key file is too large" % label)
    try:
        data = path.read_bytes()
    except OSError:
        raise ValueError("cannot read %s key file" % label) from None
    key = data.strip()
    if not key:
        raise ValueError("%s key file is empty" % label)
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        raise ValueError("cryptography is required for backup encryption") from None
    try:
        return Fernet(key)
    except (ValueError, TypeError):
        try:
            return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key).digest()))
        except Exception:
            raise ValueError("invalid %s encryption key" % label) from None


def _backup(args) -> int:
    import backup_db
    import restore_drill

    source = Path(args.source).expanduser()
    dest = Path(args.dest).expanduser()
    try:
        if source.is_symlink() or not source.is_dir():
            raise ValueError("source backup directory does not exist or is not a real directory")
        source_real = source.resolve()
        dest_real = Path(os.path.realpath(os.path.abspath(str(dest))))
        if dest_real == source_real:
            raise ValueError("destination equals source backup directory")
        try:
            source_real.relative_to(dest_real)
        except ValueError:
            pass
        else:
            raise ValueError("source backup directory is inside destination")
        try:
            dest_real.relative_to(source_real)
        except ValueError:
            pass
        else:
            raise ValueError("destination must not be inside source backup directory")
        if dest.exists() or dest.is_symlink():
            raise ValueError("destination already exists")
        entries, encryption_name = restore_drill._load_manifest_payload(source)
        if encryption_name != "fernet":
            raise ValueError("source backup is not Fernet encrypted")
        restore_drill._verify_manifest_files(source, entries)
        old_cipher = _load_key_file(args.old_key_file, "old")
        new_cipher = _load_key_file(args.new_key_file, "new")
        manifest_path = source / "manifest.json"
        if manifest_path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError("manifest.json is too large")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("manifest.json must be a JSON object")
        new_files = []
        if not args.apply:
            for entry in entries:
                token = (source / entry["name"]).read_bytes()
                try:
                    old_cipher.decrypt(token)
                except Exception:
                    raise ValueError(
                        "failed to decrypt %s with old key" % entry["name"]
                    ) from None
            print(
                "backup re-encryption dry-run: files=%s"
                % ",".join(entry["name"] for entry in entries),
                flush=True,
            )
            return 0
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp_dir = Path(
            tempfile.mkdtemp(prefix=".%s.rotating-" % dest.name, dir=str(dest.parent))
        )
        try:
            os.chmod(temp_dir, 0o700)
            for entry in entries:
                name = entry["name"]
                token = (source / name).read_bytes()
                try:
                    plaintext = old_cipher.decrypt(token)
                except Exception:
                    raise ValueError(
                        "failed to decrypt %s with old key" % name
                    ) from None
                try:
                    new_token = new_cipher.encrypt(plaintext)
                finally:
                    del plaintext
                target = temp_dir / name
                flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                if hasattr(os, "O_NOFOLLOW"):
                    flags |= os.O_NOFOLLOW
                fd = os.open(str(target), flags, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(new_token)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(target, 0o600)
                digest, size = backup_db._sha256_and_size(target)
                new_files.append(
                    {"name": name, "size": size, "sha256": digest}
                )
            new_manifest = dict(manifest)
            new_manifest["files"] = new_files
            new_manifest["encrypted"] = True
            new_manifest["encryption"] = "fernet"
            target_manifest = temp_dir / "manifest.json"
            with open(target_manifest, "w", encoding="utf-8") as handle:
                json.dump(new_manifest, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(target_manifest, 0o600)
            os.rename(temp_dir, dest)
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
    except Exception as exc:
        return _error(str(exc) or type(exc).__name__)
    print(
        "backup re-encryption ok: files=%s"
        % ",".join(entry["name"] for entry in entries),
        flush=True,
    )
    return 0


def _gateway_vault(args) -> int:
    try:
        db = _db_paths(args.data_dir)
    except ValueError as exc:
        return _error(str(exc))
    from app import gateway_db

    primary, previous = gateway_db._gateway_vault_paths()
    try:
        info = primary.lstat()
    except OSError:
        return _error(".gateway-vault is missing; nothing to rotate")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return _error(".gateway-vault must be a regular file")
    try:
        old_key = primary.read_bytes()
        old_vault = gateway_db.Fernet(old_key)
    except Exception:
        return _error("existing .gateway-vault is not a valid Fernet key")

    sealed_rows = []
    trace_rows = []
    try:
        with db.db() as conn:
            tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "gateway_keys" in tables:
                cols = {
                    str(row[1])
                    for row in conn.execute("PRAGMA table_info(gateway_keys)")
                }
                if {"id", "sealed_key"} <= cols:
                    sealed_rows = [
                        (int(row[0]), bytes(row[1]))
                        for row in conn.execute(
                            "SELECT id, sealed_key FROM gateway_keys WHERE sealed_key IS NOT NULL"
                        )
                    ]
            if "test_traces" in tables:
                trace_rows = [
                    (int(row[0]), bytes(row[1]))
                    for row in conn.execute(
                        "SELECT log_id, payload FROM test_traces WHERE payload IS NOT NULL"
                    )
                ]
    except Exception as exc:
        return _error("cannot read gateway encrypted rows: %s" % type(exc).__name__)

    new_key = gateway_db.Fernet.generate_key()
    new_vault = gateway_db.Fernet(new_key)
    sealed_updates = []
    trace_updates = []
    try:
        for key_id, token in sealed_rows:
            sealed_updates.append((key_id, new_vault.encrypt(old_vault.decrypt(token))))
        for log_id, token in trace_rows:
            trace_updates.append((log_id, new_vault.encrypt(old_vault.decrypt(token))))
    except Exception:
        return _error("failed to decrypt existing gateway rows with current vault key")

    if not args.apply:
        print(
            "gateway vault rotation dry-run: sealed=%d traces=%d"
            % (len(sealed_updates), len(trace_updates)),
            flush=True,
        )
        return 0

    temp_path = None
    try:
        fd, temp_name = tempfile.mkstemp(
            dir=str(db.DATA_DIR), prefix=".gateway-vault.new-"
        )
        temp_path = Path(temp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(new_key)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(primary, previous)
        try:
            os.replace(temp_path, primary)
        except Exception:
            try:
                os.replace(previous, primary)
            except OSError:
                pass
            raise
        temp_path = None
        with db.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for key_id, token in sealed_updates:
                conn.execute(
                    "UPDATE gateway_keys SET sealed_key=? WHERE id=?",
                    (token, key_id),
                )
            for log_id, token in trace_updates:
                conn.execute(
                    "UPDATE test_traces SET payload=? WHERE log_id=?",
                    (token, log_id),
                )
    except Exception as exc:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return _error("gateway vault rotation failed: %s" % type(exc).__name__)
    print(
        "gateway vault rotation applied: sealed=%d traces=%d"
        % (len(sealed_updates), len(trace_updates)),
        flush=True,
    )
    return 0

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Rotate local ODAI secrets safely")
    sub = parser.add_subparsers(dest="command", required=True)

    credential = sub.add_parser("credential", help="re-encrypt panel DB vault secrets")
    credential.add_argument("--data-dir", required=True)
    credential.add_argument("--apply", action="store_true")
    credential.set_defaults(func=_credential)

    sessions = sub.add_parser("sessions", help="revoke all panel login sessions")
    sessions.add_argument("--data-dir", required=True)
    sessions.add_argument("--apply", action="store_true")
    sessions.set_defaults(func=_sessions)

    backup = sub.add_parser("backup", help="re-encrypt an existing Fernet backup")
    backup.add_argument("--source", required=True)
    backup.add_argument("--dest", required=True)
    backup.add_argument("--old-key-file", required=True)
    backup.add_argument("--new-key-file", required=True)
    backup.add_argument("--apply", action="store_true")
    backup.set_defaults(func=_backup)

    gateway = sub.add_parser(
        "gateway-vault",
        help="rotate the internal .gateway-vault key and re-encrypt sealed keys/traces",
    )
    gateway.add_argument("--data-dir", required=True)
    gateway.add_argument("--apply", action="store_true")
    gateway.set_defaults(func=_gateway_vault)
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
