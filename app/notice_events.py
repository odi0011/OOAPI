"""Small transactional helpers for writing rows into the notices table.

The notification subsystem is deliberately dependency-light so hosting,
ledger, auth and scheduler code can emit notifications inside their own
database transaction without importing the HTTP router.  Every helper checks
the table shape first: older databases and minimal test databases that have
not run ``notices.init()`` simply skip the notification instead of breaking
the business transaction.
"""
from __future__ import annotations

import logging
import sqlite3
import time

log = logging.getLogger("signin_panel.notices")


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def emit(
    conn: sqlite3.Connection,
    recipient: object,
    kind: str,
    title: str,
    body: str,
    *,
    created: object = None,
    dedup_key: str | None = None,
    allow_global: bool = False,
) -> bool:
    """Insert one notification row on ``conn``; return whether a row was added.

    ``dedup_key`` is checked against still-active notices when the column
    exists, so repeated event handling can be made idempotent.  Failures are
    swallowed and logged at debug level so a notification problem never
    aborts the underlying review, ledger or status transaction.
    """
    if not table_exists(conn, "notices"):
        return False
    cols = table_columns(conn, "notices")
    if not {"recipient", "kind", "title", "body"} <= cols:
        return False

    if recipient is None:
        if not allow_global:
            return False
        recipient_id = None
    else:
        if isinstance(recipient, bool):
            return False
        try:
            recipient_id = int(recipient)
        except (TypeError, ValueError):
            return False
        if table_exists(conn, "users"):
            try:
                if conn.execute(
                    "SELECT 1 FROM users WHERE id=?", (recipient_id,)
                ).fetchone() is None:
                    return False
            except sqlite3.Error:
                pass

    try:
        timestamp = int(time.time()) if created is None else int(created)
    except (TypeError, ValueError, OverflowError):
        timestamp = int(time.time())

    if dedup_key and "dedup_key" in cols:
        active = ["dedup_key=?"]
        args: list[object] = [str(dedup_key)]
        if "deleted_at" in cols:
            active.append("deleted_at IS NULL")
        if "expires_at" in cols:
            active.append("(expires_at IS NULL OR expires_at>?)")
            args.append(timestamp)
        try:
            if conn.execute(
                "SELECT 1 FROM notices WHERE " + " AND ".join(active) + " LIMIT 1",
                args,
            ).fetchone() is not None:
                return False
        except sqlite3.Error:
            pass

    fields = ["recipient", "kind", "title", "body"]
    values: list[object] = [recipient_id, str(kind), str(title), str(body)]
    if "created" in cols:
        fields.append("created")
        values.append(timestamp)
    if dedup_key and "dedup_key" in cols:
        fields.append("dedup_key")
        values.append(str(dedup_key))
    placeholders = ",".join("?" for _ in fields)
    try:
        conn.execute(
            f"INSERT INTO notices({','.join(fields)}) VALUES({placeholders})",
            values,
        )
        return True
    except sqlite3.IntegrityError:
        return False
    except sqlite3.Error as exc:
        log.debug("notice emit skipped: %s", exc)
        return False


def admin_recipients(conn: sqlite3.Connection) -> list[int]:
    if not table_exists(conn, "users"):
        return []
    try:
        rows = conn.execute(
            "SELECT id FROM users WHERE role='superadmin' AND enabled=1 ORDER BY id"
        ).fetchall()
    except sqlite3.Error:
        try:
            rows = conn.execute(
                "SELECT id FROM users WHERE role='superadmin' ORDER BY id"
            ).fetchall()
        except sqlite3.Error:
            return []
    result: list[int] = []
    for row in rows:
        try:
            if row and row[0] is not None:
                result.append(int(row[0]))
        except (TypeError, ValueError):
            continue
    return result


def emit_admins(
    conn: sqlite3.Connection,
    kind: str,
    title: str,
    body: str,
    *,
    created: object = None,
    dedup_prefix: str | None = None,
) -> int:
    inserted = 0
    for recipient in admin_recipients(conn):
        key = f"{dedup_prefix}:{recipient}" if dedup_prefix else None
        if emit(
            conn,
            recipient,
            kind,
            title,
            body,
            created=created,
            dedup_key=key,
        ):
            inserted += 1
    return inserted
