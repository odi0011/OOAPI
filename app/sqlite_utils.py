"""Shared SQLite connection helper with optional low-overhead slow-query logging.

The threshold is read from ``ODAI_SLOW_QUERY_MS`` (default 200ms). Values
``<= 0`` disable timing entirely and return a stock ``sqlite3.Connection`` so
there is no wrapper overhead on normal connections.

Slow log lines only contain the elapsed time, the normalized SQL skeleton and
the nearest ``app.*`` caller module. Bound parameters are never inspected or
logged, and SQL literals are replaced before the statement is formatted.
"""

from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
import sys
import time
from typing import Any

DEFAULT_SLOW_QUERY_MS = 200.0
SLOW_QUERY_ENV = "ODAI_SLOW_QUERY_MS"
MAX_SQL_SUMMARY_CHARS = 400

log = logging.getLogger("signin_panel.db.slow")


def slow_query_threshold_ms() -> float:
    """Return the effective slow-query threshold in milliseconds (0 = off)."""
    raw = os.environ.get(SLOW_QUERY_ENV)
    if raw is None or not str(raw).strip():
        return DEFAULT_SLOW_QUERY_MS
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_SLOW_QUERY_MS
    if not math.isfinite(value):
        return DEFAULT_SLOW_QUERY_MS
    if value <= 0:
        return 0.0
    return value


def normalize_sql(sql: Any) -> str:
    """Return a parameter/literal-free SQL summary safe for operational logs."""
    if isinstance(sql, (bytes, bytearray)):
        text = bytes(sql).decode("utf-8", "replace")
    elif isinstance(sql, str):
        text = sql
    else:
        text = str(sql)
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        # SQL comments may contain sensitive values copied from data.
        if ch == "-" and i + 1 < n and text[i + 1] == "-":
            i += 2
            while i < n and text[i] not in "\r\n":
                i += 1
            out.append(" ")
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            out.append(" ")
            continue
        # Single-quoted string literal (including doubled-quote escapes) and X'..' blobs.
        if ch == "'" or (
            ch in "xX" and i + 1 < n and text[i + 1] == "'"
        ):
            if ch in "xX":
                i += 1
            i += 1
            while i < n:
                if text[i] == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append("?")
            continue
        # Double-quoted values are treated as literals (SQLite permits them as strings).
        if ch == '"':
            i += 1
            while i < n:
                if text[i] == '"':
                    if i + 1 < n and text[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append("?")
            continue
        # Positional or named bind markers become plain placeholders.
        if ch == "?":
            i += 1
            while i < n and text[i].isdigit():
                i += 1
            out.append("?")
            continue
        if ch in ":@$" and i + 1 < n and (text[i + 1].isalpha() or text[i + 1] == "_"):
            i += 1
            while i < n and (text[i].isalnum() or text[i] in "_$"):
                i += 1
            out.append("?")
            continue
        # Numeric literals (integer, decimal, exponent, hex), but not digits inside identifiers.
        prev = out[-1][-1] if out and out[-1] else ""
        if ch.isdigit() and not (prev.isalnum() or prev in "_$."):
            if text[i:i + 2].lower() == "0x":
                i += 2
                while i < n and text[i] in "0123456789abcdefABCDEF":
                    i += 1
            else:
                while i < n and text[i].isdigit():
                    i += 1
                if i + 1 < n and text[i] == "." and text[i + 1].isdigit():
                    i += 1
                    while i < n and text[i].isdigit():
                        i += 1
                if i < n and text[i] in "eE":
                    j = i + 1
                    if j < n and text[j] in "+-":
                        j += 1
                    if j < n and text[j].isdigit():
                        i = j
                        while i < n and text[i].isdigit():
                            i += 1
            out.append("?")
            continue
        out.append(ch)
        i += 1
    summary = re.sub(r"\s+", " ", "".join(out)).strip()
    if len(summary) > MAX_SQL_SUMMARY_CHARS:
        summary = summary[: MAX_SQL_SUMMARY_CHARS - 3] + "..."
    return summary


def _caller_app_module() -> str:
    """Nearest caller module under ``app`` (the top of the app call stack)."""
    frame = sys._getframe(2)
    while frame is not None:
        module = str(frame.f_globals.get("__name__") or "")
        if module and module != __name__ and (
            module == "app" or module.startswith("app.")
        ):
            return module
        frame = frame.f_back
    return "unknown"


def _record_query(conn: sqlite3.Connection, sql: Any, elapsed_ms: float, threshold: float) -> None:
    if elapsed_ms < threshold:
        return
    try:
        summary = normalize_sql(sql)
        module = _caller_app_module()
        log.warning(
            "slow_query %.3fms threshold=%gms module=%s sql=%s",
            elapsed_ms,
            threshold,
            module,
            summary,
        )
    except Exception:
        # Observability must never break database semantics.
        pass


class _TimedCursor(sqlite3.Cursor):
    def __init__(self, connection):
        super().__init__(connection)
        # sqlite3.Cursor subclasses otherwise default to tuple rows and ignore
        # the connection's row_factory set by existing callers.
        self.row_factory = connection.row_factory

    def _run(self, method, *args, **kwargs):
        conn = self.connection
        threshold = float(getattr(conn, "_odai_slow_query_ms", 0.0) or 0.0)
        if threshold <= 0:
            return method(*args, **kwargs)
        start = time.perf_counter()
        try:
            return method(*args, **kwargs)
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            sql = args[0] if args else kwargs.get("sql", "")
            _record_query(conn, sql, elapsed_ms, threshold)

    def execute(self, *args, **kwargs):
        return self._run(lambda *a, **kw: sqlite3.Cursor.execute(self, *a, **kw), *args, **kwargs)

    def executemany(self, *args, **kwargs):
        return self._run(lambda *a, **kw: sqlite3.Cursor.executemany(self, *a, **kw), *args, **kwargs)

    def executescript(self, *args, **kwargs):
        return self._run(lambda *a, **kw: sqlite3.Cursor.executescript(self, *a, **kw), *args, **kwargs)


class _TimedConnection(sqlite3.Connection):
    def cursor(self, factory=None):
        if factory is None:
            return _TimedCursor(self)
        return super().cursor(factory)

    def execute(self, *args, **kwargs):
        return _TimedCursor(self).execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        return _TimedCursor(self).executemany(*args, **kwargs)

    def executescript(self, *args, **kwargs):
        return _TimedCursor(self).executescript(*args, **kwargs)


def connect(database: Any, *args: Any, slow_query: bool = True, **kwargs: Any) -> sqlite3.Connection:
    """``sqlite3.connect`` with optional per-connection slow-query timing."""
    if not slow_query:
        return sqlite3.connect(database, *args, **kwargs)
    threshold = slow_query_threshold_ms()
    if threshold <= 0 or "factory" in kwargs:
        return sqlite3.connect(database, *args, **kwargs)
    conn = sqlite3.connect(database, *args, factory=_TimedConnection, **kwargs)
    conn._odai_slow_query_ms = threshold
    return conn
