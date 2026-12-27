#!/usr/bin/env python3
"""Check built frontend bundle sizes against release budgets.

Only the standard library is used so the release gate can import it directly.

Budgets are based on the optimized 2026-12-27 build, with about 10% headroom:
* First-screen JS (scripts + modulepreload JS in static/app/index.html):
  287,076 (index) + 142,401 (react-vendor) = 429,477 bytes; +10% = 472,424.7,
  rounded up to 472,425 bytes.
* Single chunk (largest emitted JS/CSS chunk): index entry = 287,076 bytes;
  +10% = 315,783.6, rounded up to 315,784 bytes.  The previous 425 KB
  antd-controls chunk was eliminated by letting Rollup split along the actual
  dynamic-import graph instead of grouping antd components manually.  The
  single-chunk check only covers files listed in ``build-manifest.json`` so
  stale chunks carried over by ``release.sh`` do not cause false failures.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

MAX_FIRST_SCREEN_JS_BYTES = 472_425
MAX_SINGLE_CHUNK_BYTES = 315_784

ASSET_PREFIX = "/static/app/assets/"
TAG_RE = re.compile(r"<(script|link)\b([^>]*)>", re.IGNORECASE)
ATTR_RE = re.compile(
    r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))"""
)
CHUNK_SUFFIXES = {".js", ".mjs", ".css"}


def _parse_attrs(raw):
    attrs = {}
    for match in ATTR_RE.finditer(raw):
        name = match.group(1).lower()
        value = next(
            (group for group in match.groups()[1:] if group is not None),
            "",
        )
        attrs[name] = value
    return attrs


def _strip_ref(ref):
    return ref.split("#", 1)[0].split("?", 1)[0]


def _is_js_ref(ref):
    path = _strip_ref(ref).split("/")[-1].lower()
    return path.endswith(".js") or path.endswith(".mjs")


def parse_first_screen_js_refs(html):
    """Return sorted unique static / index-referenced script/modulepreload JS URLs."""
    refs = set()
    for tag_match in TAG_RE.finditer(html):
        tag = tag_match.group(1).lower()
        attrs = _parse_attrs(tag_match.group(2))
        ref = None
        if tag == "script":
            ref = attrs.get("src")
        elif tag == "link":
            rel = set(attrs.get("rel", "").lower().split())
            if "modulepreload" in rel:
                ref = attrs.get("href")
        if not ref:
            continue
        ref = _strip_ref(ref.strip())
        if ref and _is_js_ref(ref):
            refs.add(ref)
    return sorted(refs)


def resolve_asset_path(root, ref):
    """Map a /static/app/assets/... reference to a path inside the release root."""
    if not ref.startswith(ASSET_PREFIX):
        raise ValueError("asset reference is outside %s: %s" % (ASSET_PREFIX, ref))
    relative = ref[len(ASSET_PREFIX):]
    parts = Path(relative).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError("invalid asset reference: %s" % ref)
    return Path(root) / "static" / "app" / "assets" / Path(*parts)


def collect_chunk_files(root):
    """Return [(relative_path, size)] for emitted JS/CSS chunks under assets/."""
    root = Path(root)
    assets_dir = root / "static" / "app" / "assets"
    if not assets_dir.is_dir():
        return None
    chunks = []
    for path in assets_dir.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        if path.suffix.lower() not in CHUNK_SUFFIXES:
            continue
        chunks.append((path.relative_to(root).as_posix(), path.stat().st_size))
    return sorted(chunks, key=lambda item: (-item[1], item[0]))


def collect_manifest_chunk_files(root):
    """Return [(relative_path, size)] for chunks listed in build-manifest.json.

    Returns None when the manifest is missing, cannot be parsed, or contains
    invalid asset entries so callers can fall back to scanning all of assets/.
    """
    root = Path(root)
    manifest_path = root / "static" / "app" / "build-manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict):
        return None
    assets = manifest.get("assets")
    if not isinstance(assets, list):
        return None
    chunks = []
    for entry in assets:
        if not isinstance(entry, str) or not entry or entry.startswith("/"):
            return None
        parts = Path(entry).parts
        if (
            not parts
            or parts[0] != "assets"
            or any(part in ("", ".", "..") for part in parts)
        ):
            return None
        path = root / "static" / "app" / Path(*parts)
        if path.is_symlink() or not path.is_file():
            return None
        if path.suffix.lower() not in CHUNK_SUFFIXES:
            continue
        chunks.append((path.relative_to(root).as_posix(), path.stat().st_size))
    return sorted(chunks, key=lambda item: (-item[1], item[0]))


def _print_listing(title, rows, limit, stream):
    print("  %s (limit %d bytes):" % (title, limit), file=stream)
    for relpath, size in rows:
        print("    %9d  %s" % (size, relpath), file=stream)


def check_bundle_budget(root, out=None, err=None):
    """Validate first-screen JS and single-chunk budgets; return True on pass."""
    out = out or sys.stdout
    err = err or sys.stderr
    root = Path(root)
    index_path = root / "static" / "app" / "index.html"
    try:
        html = index_path.read_text(encoding="utf-8")
    except OSError as exc:
        print("bundle budget failed: cannot read %s: %s" % (index_path, exc), file=err, flush=True)
        return False

    first_screen = []
    missing = []
    for ref in parse_first_screen_js_refs(html):
        try:
            target = resolve_asset_path(root, ref)
        except ValueError as exc:
            missing.append("%s (%s)" % (ref, exc))
            continue
        if not target.is_file():
            missing.append(ref)
            continue
        first_screen.append((target.relative_to(root).as_posix(), target.stat().st_size))

    assets_dir = root / "static" / "app" / "assets"
    if not assets_dir.is_dir():
        chunks = None
    else:
        chunks = collect_manifest_chunk_files(root)
        if chunks is None:
            chunks = collect_chunk_files(root)
    if chunks is None:
        missing.append(str(assets_dir))

    if missing:
        print(
            "bundle budget failed: missing or invalid first-screen assets: %s"
            % ", ".join(missing),
            file=err,
            flush=True,
        )
        return False

    first_screen_total = sum(size for _, size in first_screen)
    largest = chunks[0] if chunks else ("", 0)
    failures = []
    if first_screen_total > MAX_FIRST_SCREEN_JS_BYTES:
        failures.append(
            "first-screen JS total %d exceeds budget %d"
            % (first_screen_total, MAX_FIRST_SCREEN_JS_BYTES)
        )
    over_chunks = [
        (relpath, size) for relpath, size in chunks if size > MAX_SINGLE_CHUNK_BYTES
    ]
    for relpath, size in over_chunks:
        failures.append(
            "chunk %s is %d bytes, exceeds budget %d"
            % (relpath, size, MAX_SINGLE_CHUNK_BYTES)
        )

    if failures:
        print("bundle budget failed:", file=err, flush=True)
        for failure in failures:
            print("  %s" % failure, file=err, flush=True)
        _print_listing(
            "first-screen JS files (total %d)" % first_screen_total,
            first_screen,
            MAX_FIRST_SCREEN_JS_BYTES,
            err,
        )
        _print_listing("chunk files", chunks, MAX_SINGLE_CHUNK_BYTES, err)
        return False

    print(
        "bundle budget ok: first-screen JS %d/%d bytes (%d files), "
        "largest chunk %s %d/%d bytes"
        % (
            first_screen_total,
            MAX_FIRST_SCREEN_JS_BYTES,
            len(first_screen),
            largest[0],
            largest[1],
            MAX_SINGLE_CHUNK_BYTES,
        ),
        file=out,
        flush=True,
    )
    return True


def main(argv=None):
    root = Path(argv[0]) if argv else Path(".")
    return 0 if check_bundle_budget(root) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
