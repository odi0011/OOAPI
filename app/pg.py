"""PostgreSQL transport for the panel. No SQLite fallback after cutover."""
from __future__ import annotations

import atexit
import logging
import os
import re
import sqlite3
import threading
import time
import zlib
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from . import sqlite_utils

log = logging.getLogger("signin_panel.pg")
_pools = {}
_lock = threading.Lock()
# Explicitly preserve the existing lock ordering for multi-step money, auth
# and scheduler transactions. Ordinary queries don't acquire this lock.
WRITE_LOCK = 752036210
# Canonical namespace order for scoped PostgreSQL advisory xact locks.
# Callers always acquire keys in strictly ascending (ns_id, key_i32) order
# so concurrent transactions across users/keys/accounts run in parallel
# without risk of deadlocks.
LOCK_NAMESPACES = {
    "rpm": 752036220,
    "health": 752036221,
    "ratelimit": 752036222,
    "user": 752036230,
    "host": 752036232,
    "group": 752036233,
    "redeem": 752036234,
    "hosting_mature": 752036235,
}


def _scope_key_i32(key) -> int:
    if isinstance(key, int) and not isinstance(key, bool):
        val = key & 0xFFFFFFFF
    else:
        val = zlib.crc32(str(key).encode("utf-8")) & 0xFFFFFFFF
    return val - 0x100000000 if val >= 0x80000000 else val


def lock_scope(conn, *scopes: tuple[str, int | str]) -> None:
    """Acquire fine-grained xact advisory locks on PostgreSQL, or BEGIN IMMEDIATE on SQLite."""
    if not getattr(conn, "postgres", False):
        conn.execute("BEGIN IMMEDIATE")
        return
    pairs = sorted({(LOCK_NAMESPACES[ns], _scope_key_i32(key)) for ns, key in scopes})
    if not pairs:
        conn.execute("BEGIN IMMEDIATE")
        return
    for ns_id, key_id in pairs:
        conn.execute("SELECT pg_advisory_xact_lock(?, ?)", (ns_id, key_id))
_IDS = frozenset("users settings_history accounts runs chats account_groups gateway_keys gateway_usage_logs hosting_ledger audit_logs redeem_codes email_codes notices redeem_logs user_oauth_identities hosting_transitions".split())


def config_dir() -> Path:
    from . import db
    data_dir = Path(db.DATA_DIR)
    db_path = Path(db.DB_PATH)
    if data_dir != getattr(db, "_DEFAULT_DATA_DIR", data_dir):
        return data_dir
    if db_path != getattr(db, "_DEFAULT_DB_PATH", db_path):
        return db_path.parent
    return data_dir


def configured():
    root = config_dir()
    return (root / "postgres.dsn").exists() or (root / "postgres.required").exists()


def _pool():
    path = config_dir() / "postgres.dsn"
    key = (os.getpid(), path)
    with _lock:
        if key not in _pools:
            if not path.is_file():
                raise RuntimeError("PostgreSQL is required but the connection file is missing")
            dsn = path.read_text().strip()
            if not dsn:
                raise RuntimeError("Empty PostgreSQL configuration")
            from psycopg_pool import ConnectionPool
            _pools[key] = ConnectionPool(
                dsn, min_size=1, max_size=int(os.getenv("ODAI_PG_POOL_SIZE", "28")),
                max_waiting=128, timeout=10, open=True,
                kwargs={"autocommit": False, "prepare_threshold": 5,
                        "row_factory": _row_factory},
                check=ConnectionPool.check_connection,
            )
        return _pools[key]


@atexit.register
def close_pools():
    with _lock:
        for pool in _pools.values():
            pool.close()
        _pools.clear()


class Row(tuple):
    def keys(self):
        return self.names

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                key = self.columns[key]
            except KeyError:
                raise IndexError("No item with that key") from None
        return tuple.__getitem__(self, key)


def _row_factory(cur):
    if not cur.description:
        return tuple
    names = tuple(d.name for d in cur.description)
    columns = {name: i for i, name in reversed(list(enumerate(names)))}
    numeric = [i for i, d in enumerate(cur.description) if d.type_code == 1700]

    def make(values):
        if numeric:
            values = list(values)
            for i in numeric:
                v = values[i]
                if isinstance(v, Decimal):
                    values[i] = int(v) if v == v.to_integral_value() else float(v)
        row = Row(values)
        row.names, row.columns = names, columns
        return row
    return make


_META = """(SELECT relname AS name, CASE relkind WHEN 'i' THEN 'index' ELSE 'table' END AS type
            FROM pg_class WHERE relnamespace=current_schema()::regnamespace AND relkind IN ('r','i')) AS catalog"""
# Only positional binds outside quoted literals and comments are replaced.
_BIND = re.compile(r"""'(?:(?:'')|[^'])*'|"(?:(?:"")|[^"])*"|--[^\n]*|/\*.*?\*/|\?""", re.S)


@lru_cache(maxsize=2048)
def compile_sql(statement):
    query = statement.strip().rstrip(";")
    if query.upper() == "BEGIN IMMEDIATE":
        return f"SELECT pg_advisory_xact_lock({WRITE_LOCK})", False
    info = re.fullmatch(r"PRAGMA\s+table_info\((\w+)\)", query, re.I)
    if info:
        return ("SELECT attnum-1 AS cid,attname AS name FROM pg_attribute "
                f"WHERE attrelid=to_regclass('{info[1]}') AND attnum>0 AND NOT attisdropped ORDER BY attnum", False)
    query = query.replace("sqlite_master", _META)
    query = re.sub(r"\s+LIKE\s+(?=\?)", " ILIKE ", query, flags=re.I)
    if re.match(r"INSERT\s+OR\s+IGNORE\s+INTO\b", query, re.I):
        query = re.sub(r"^INSERT\s+OR\s+IGNORE", "INSERT", query, flags=re.I) + " ON CONFLICT DO NOTHING"
    # Two SQLite scalar maxima, as distinct from the aggregate MAX.
    query = re.sub(r"\bmax\((?=0\s*,|model_variant_backoff\.until_ts,)", "greatest(", query, flags=re.I)
    if "odai_log_index" in query and ("AS archive_json" in query or "idx.log_id=l.id" in query):
        # The indexed facets are jsonb. Use constant paths so each field
        # doesn't need another SQL function call / string_to_array per log.
        source = "idx.fields" if "idx.log_id=l.id" in query else "l.archive_json"
        query = re.sub(r"json_extract\(l\.archive_json,\s*'\$\.([\w.]+)'\)",
                       lambda m: "(" + source + " #>> '{" + m[1].replace(".", ",") + "}')", query)
    if "json_extract" in query:
        query = re.sub(r"json_extract\(([\w.]+),\s*'\$\.meter\.known'\)", r"meter_known(\1)", query)
        query = re.sub(r"json_extract\(([\w.]+),\s*'\$\.(factor|meter\.credits)'\)", r"json_number(\1,'$.\2')", query)
    if query.startswith("CREATE TEMP TABLE IF NOT EXISTS host_page"):
        query += " ON COMMIT DROP"
    insert = re.match(r"INSERT\s+INTO\s+(\w+)", query, re.I)
    auto = bool(insert and insert[1] in _IDS and not re.search(r"\bRETURNING\b", query, re.I))
    if auto:
        query += " RETURNING id"
    query = _BIND.sub(lambda m: "%s" if m[0] == "?" else m[0], query.replace("%", "%%"))
    return query, auto


def _params(params):
    return tuple(int(x) if isinstance(x, bool) else x for x in params)


class Cursor:
    def __init__(self, conn):
        self.connection = conn
        self.raw = conn.raw.cursor()
        self.lastrowid = None
        self.row_factory = conn.row_factory

    @property
    def rowcount(self):
        return self.raw.rowcount

    @property
    def description(self):
        return self.raw.description

    def _run(self, statement, args, many):
        import psycopg
        sql, auto = compile_sql(statement)
        started = time.perf_counter()
        raw = self.connection.raw
        try:
            # Callers can recover from duplicate keys within a larger transaction.
            # A postgres error without a savepoint would poison the transaction.
            guarded = sql.upper().startswith(("INSERT ", "UPDATE ")) and "ON CONFLICT" not in sql.upper()
            if guarded:
                raw.execute("SAVEPOINT odai_stmt")
            try:
                if many:
                    self.raw.executemany(sql, map(_params, args))
                else:
                    self.raw.execute(sql, _params(args))
                    if auto:
                        result = self.raw.fetchone()
                        self.lastrowid = result[0] if result else None
            except psycopg.IntegrityError as e:
                if guarded:
                    raw.execute("ROLLBACK TO SAVEPOINT odai_stmt")
                    raw.execute("RELEASE SAVEPOINT odai_stmt")
                raise sqlite3.IntegrityError(e.diag.constraint_name or e.sqlstate) from None
            if guarded:
                raw.execute("RELEASE SAVEPOINT odai_stmt")
            return self
        except psycopg.Error as e:
            log.error("postgres query failed sqlstate=%s sql=%s", e.sqlstate, sqlite_utils.normalize_sql(statement))
            raise sqlite3.OperationalError(f"PostgreSQL {e.sqlstate or 'connection error'}") from None
        finally:
            threshold = self.connection.threshold
            if threshold > 0:
                sqlite_utils._record_query(self.connection, statement, (time.perf_counter()-started)*1000, threshold)

    def execute(self, sql, params=()):
        return self._run(sql, params, False)

    def executemany(self, sql, args):
        return self._run(sql, args, True)

    def fetchone(self):
        return self.raw.fetchone()

    def fetchall(self):
        return self.raw.fetchall()

    def fetchmany(self, size=1):
        return self.raw.fetchmany(size)

    def __iter__(self):
        return iter(self.raw)

    def close(self):
        self.raw.close()


class Connection:
    postgres = True
    row_factory = sqlite3.Row

    def __init__(self, *, readonly=False, timeout=10):
        self.pool = _pool()
        self.threshold = sqlite_utils.slow_query_threshold_ms()
        self.raw = self.pool.getconn(timeout=timeout)
        try:
            if readonly:
                self.raw.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                self.raw.execute(f"SET LOCAL statement_timeout = {max(10, int(timeout*1000))}")
        except BaseException:
            self.close()
            raise

    def cursor(self):
        return Cursor(self)

    def execute(self, sql, params=()):
        return self.cursor().execute(sql, params)

    def executemany(self, sql, args):
        return self.cursor().executemany(sql, args)

    def commit(self):
        from psycopg.pq import TransactionStatus
        if self.raw.info.transaction_status == TransactionStatus.INERROR:
            raise sqlite3.OperationalError("PostgreSQL transaction aborted")
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        if self.raw is not None:
            raw, self.raw = self.raw, None
            try:
                if not raw.closed:
                    raw.rollback()
            finally:
                self.pool.putconn(raw)
