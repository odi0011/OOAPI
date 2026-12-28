"""Coarse, cached venv/lock consistency check for ``/healthz``.

The health endpoint only reports aggregate status for the running interpreter:
``ok``, ``package_count``, ``mismatch_count`` and ``python_version``.  It never
returns the lock path, package names, versions or filesystem paths.  A missing
or unreadable lock file is reported as unknown (``ok: None``) so local/test
environments without a release lock are not falsely degraded.
"""

from __future__ import annotations

import importlib.metadata
import os
import platform
import re
import threading
import time
from pathlib import Path

DEFAULT_LOCK_PATH = Path(__file__).resolve().parent.parent / "requirements.lock"
CACHE_TTL_SEC = 30.0
MAX_LOCK_BYTES = 1024 * 1024

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+!-]*$")
LOCK_LINE_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"(?:\[[A-Za-z0-9._,\s-]+\])?"
    r"\s*==\s*(?P<version>[A-Za-z0-9][A-Za-z0-9._+!-]*)$"
)

_cache_lock = threading.Lock()
# path string -> (mtime_ns, size, inode, parsed mapping or None)
_lock_cache: dict[str, tuple[int, int, int, dict[str, str] | None]] = {}
# (path, mtime_ns, size, inode) -> (expires_at monotonic, result dict)
_result_cache: dict[tuple[str, int, int, int], tuple[float, dict[str, object]]] = {}


class LockParseError(ValueError):
    """Raised when a lock file is malformed or empty."""


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def parse_lock_text(text: str) -> dict[str, str]:
    """Parse ``name==version`` lock lines into a normalized mapping."""
    locked: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = LOCK_LINE_RE.fullmatch(line)
        if not match:
            raise LockParseError(
                "line %d is not a 'name==exact-version' entry" % lineno
            )
        name = normalize_name(match.group("name"))
        version = match.group("version")
        if not NAME_RE.fullmatch(match.group("name")) or not VERSION_RE.fullmatch(version):
            raise LockParseError("line %d has an invalid package or version" % lineno)
        if name in locked and locked[name] != version:
            raise LockParseError("line %d conflicts with an earlier version" % lineno)
        locked[name] = version
    if not locked:
        raise LockParseError("lock file contains no packages")
    return locked


def clear_cache() -> None:
    """Reset caches (used by tests and after an explicit refresh)."""
    with _cache_lock:
        _lock_cache.clear()
        _result_cache.clear()


def _read_lock_file(path: Path) -> dict[str, str]:
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read(MAX_LOCK_BYTES + 1)
    if len(text) > MAX_LOCK_BYTES:
        raise LockParseError("lock file is too large")
    return parse_lock_text(text)


def _lock_snapshot(
    path: Path,
) -> tuple[tuple[str, int, int, int] | None, dict[str, str] | None]:
    key_path = str(path)
    try:
        st = os.stat(path)
    except OSError:
        return None, None
    cache_key = (key_path, st.st_mtime_ns, st.st_size, st.st_ino)
    with _cache_lock:
        cached = _lock_cache.get(key_path)
        if cached is not None and cached[:3] == (
            st.st_mtime_ns,
            st.st_size,
            st.st_ino,
        ):
            return cache_key, cached[3]
    parsed: dict[str, str] | None
    try:
        if st.st_size > MAX_LOCK_BYTES:
            parsed = None
        else:
            parsed = _read_lock_file(path)
    except (OSError, UnicodeError, LockParseError):
        parsed = None
    with _cache_lock:
        _lock_cache[key_path] = (st.st_mtime_ns, st.st_size, st.st_ino, parsed)
    return cache_key, parsed


def _installed_versions(distributions=None) -> dict[str, str]:
    if distributions is None:
        distributions = importlib.metadata.distributions()
    installed: dict[str, str] = {}
    for dist in distributions:
        try:
            name = dist.metadata["Name"]
        except (KeyError, TypeError):
            continue
        if not name:
            continue
        installed[normalize_name(name)] = str(dist.version)
    return installed


def _unknown_status(python_version: str) -> dict[str, object]:
    return {
        "ok": None,
        "package_count": None,
        "mismatch_count": None,
        "python_version": python_version,
    }


def _compare_status(
    required: dict[str, str],
    python_version: str,
    distributions=None,
) -> dict[str, object]:
    installed = _installed_versions(distributions)
    mismatches = 0
    for name, expected in required.items():
        actual = installed.get(name)
        if actual is None or actual != expected:
            mismatches += 1
    return {
        "ok": mismatches == 0,
        "package_count": len(required),
        "mismatch_count": mismatches,
        "python_version": python_version,
    }


def health_status(lock_path=None, distributions=None, now=None) -> dict[str, object]:
    """Return the coarse venv health status for the running interpreter."""
    python_version = platform.python_version()
    path = Path(lock_path) if lock_path is not None else Path(DEFAULT_LOCK_PATH)
    try:
        cache_key, required = _lock_snapshot(path)
    except Exception:
        return _unknown_status(python_version)
    if required is None or cache_key is None:
        return _unknown_status(python_version)

    if distributions is None:
        current = time.monotonic() if now is None else float(now)
        with _cache_lock:
            cached = _result_cache.get(cache_key)
            if cached is not None and cached[0] > current:
                return dict(cached[1])
    try:
        result = _compare_status(required, python_version, distributions)
    except Exception:
        return _unknown_status(python_version)
    if distributions is None:
        with _cache_lock:
            _result_cache[cache_key] = (current + CACHE_TTL_SEC, dict(result))
    return result
