"""Compute the canonical fingerprint of the committed frontend sources.

The algorithm is mirrored in ``frontend/build-manifest.mjs`` so the Vite build
can write ``static/app/build-manifest.json`` without requiring Python on the
build machine.  Keep both implementations byte-for-byte compatible:

* Include every regular file under ``frontend/src`` (recursively) plus
  ``package.json``, ``package-lock.json``, ``vite.config.js`` and
  ``index.html``.
* Use POSIX relative paths (``/`` separators) relative to the frontend root.
* Sort paths by their UTF-8 byte sequence.
* For each file in order feed the hasher:
      relpath_utf8 + b"\\0" + str(len(content)).encode("ascii") + b"\\0" + content
* Return the lowercase hex SHA-256 digest.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

ROOT_FILES = ("package.json", "package-lock.json", "vite.config.js", "index.html")


class FrontendFingerprintError(ValueError):
    """Raised when the frontend source tree is incomplete or unreadable."""


def _posix_relpath(path, root):
    return path.relative_to(root).as_posix()


def collect_fingerprint_files(frontend_dir):
    """Return sorted POSIX relative paths that participate in the fingerprint."""
    root = Path(frontend_dir)
    if not root.is_dir():
        raise FrontendFingerprintError("frontend directory not found: %s" % root)

    paths = []
    for name in ROOT_FILES:
        candidate = root / name
        if not candidate.is_file() or candidate.is_symlink():
            raise FrontendFingerprintError("missing frontend file: %s" % (root / name))
        paths.append(name)

    src = root / "src"
    if not src.is_dir() or src.is_symlink():
        raise FrontendFingerprintError("missing frontend source directory: %s" % src)

    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        dirnames.sort()
        current = Path(dirpath)
        for filename in filenames:
            candidate = current / filename
            if candidate.is_symlink() or not candidate.is_file():
                continue
            paths.append(_posix_relpath(candidate, root))

    return sorted(paths, key=lambda value: value.encode("utf-8"))


def compute_fingerprint(frontend_dir):
    """Compute the SHA-256 fingerprint of a frontend source tree."""
    root = Path(frontend_dir)
    digest = hashlib.sha256()
    for relpath in collect_fingerprint_files(root):
        try:
            content = (root / relpath).read_bytes()
        except OSError as exc:
            raise FrontendFingerprintError(
                "cannot read frontend file %s: %s" % (root / relpath, exc)
            ) from exc
        digest.update(relpath.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(content)).encode("ascii"))
        digest.update(b"\0")
        digest.update(content)
    return digest.hexdigest()
