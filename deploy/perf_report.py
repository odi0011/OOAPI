#!/usr/bin/env python3
"""Report local frontend performance metrics for the built static bundle.

Prints:
* first-screen JS/CSS referenced by ``static/app/index.html`` (files, raw
  bytes, and a gzip -9 size estimate);
* total size/count under ``static/app/assets`` (all emitted assets);
* total size/count under ``static/icons`` (plus avatars/vendor for context);
* largest first-screen and icon files.

Only the Python standard library is used so it runs on release hosts without
extra tooling.  The script is read-only and repeatable: it does not write any
files into the repository.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from pathlib import Path

from check_bundle_budget import parse_first_screen_js_refs, resolve_asset_path

TAG_RE = re.compile(r"<(script|link)\b([^>]*)>", re.IGNORECASE)
ATTR_RE = re.compile(
    r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))"""
)


def _attrs(raw):
    attrs = {}
    for match in ATTR_RE.finditer(raw):
        name = match.group(1).lower()
        value = next((group for group in match.groups()[1:] if group is not None), "")
        attrs[name] = value
    return attrs


def _strip_ref(ref):
    return ref.split("#", 1)[0].split("?", 1)[0]


def parse_first_screen_css_refs(html):
    """Return sorted unique static / index-referenced stylesheet URLs."""
    refs = set()
    for tag_match in TAG_RE.finditer(html):
        if tag_match.group(1).lower() != "link":
            continue
        attrs = _attrs(tag_match.group(2))
        rel = set(attrs.get("rel", "").lower().split())
        if "stylesheet" not in rel:
            continue
        ref = _strip_ref((attrs.get("href") or "").strip())
        if ref and ref.split("/")[-1].lower().endswith(".css"):
            refs.add(ref)
    return sorted(refs)


def _entry(root, ref):
    target = resolve_asset_path(root, ref)
    if not target.is_file():
        raise FileNotFoundError(str(target))
    data = target.read_bytes()
    return {
        "ref": ref,
        "path": target.relative_to(root).as_posix(),
        "bytes": len(data),
        "gzip_bytes": len(gzip.compress(data, compresslevel=9, mtime=0)),
    }


def _dir_stats(directory):
    directory = Path(directory)
    if not directory.is_dir():
        return {"files": 0, "bytes": 0, "largest": []}
    rows = []
    for path in directory.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        rows.append((path.relative_to(directory).as_posix(), path.stat().st_size))
    rows.sort(key=lambda item: (-item[1], item[0]))
    return {
        "files": len(rows),
        "bytes": sum(size for _, size in rows),
        "largest": rows[:5],
    }


def collect_report(root="."):
    root = Path(root)
    index_path = root / "static" / "app" / "index.html"
    html = index_path.read_text(encoding="utf-8")
    js = [_entry(root, ref) for ref in parse_first_screen_js_refs(html)]
    css = [_entry(root, ref) for ref in parse_first_screen_css_refs(html)]
    assets = _dir_stats(root / "static" / "app" / "assets")
    icons = _dir_stats(root / "static" / "icons")
    avatars = _dir_stats(root / "static" / "avatars")
    vendor = _dir_stats(root / "static" / "vendor")
    app_dir = _dir_stats(root / "static" / "app")
    return {
        "root": str(root),
        "index_html": index_path.relative_to(root).as_posix(),
        "first_screen": {
            "js": js,
            "css": css,
            "js_files": len(js),
            "css_files": len(css),
            "js_bytes": sum(item["bytes"] for item in js),
            "css_bytes": sum(item["bytes"] for item in css),
            "js_gzip_bytes": sum(item["gzip_bytes"] for item in js),
            "css_gzip_bytes": sum(item["gzip_bytes"] for item in css),
        },
        "assets": assets,
        "icons": icons,
        "avatars": avatars,
        "vendor": vendor,
        "app": app_dir,
    }


def _print_section(title, rows):
    total_bytes = sum(item["bytes"] for item in rows)
    total_gzip = sum(item["gzip_bytes"] for item in rows)
    print(f"  {title}: {len(rows)} files, {total_bytes} bytes, gzip~{total_gzip} bytes")
    for item in rows:
        print(
            f"    {item['bytes']:>9}  gzip~{item['gzip_bytes']:>7}  {item['path']}"
        )


def print_report(report):
    fs = report["first_screen"]
    print(f"frontend perf report: {report['root']}")
    print(f"index: {report['index_html']}")
    _print_section("first-screen JS", fs["js"])
    _print_section("first-screen CSS", fs["css"])
    print(
        "  first-screen total: %d files (JS %d, CSS %d), %d bytes, gzip~%d bytes"
        % (
            fs["js_files"] + fs["css_files"],
            fs["js_files"],
            fs["css_files"],
            fs["js_bytes"] + fs["css_bytes"],
            fs["js_gzip_bytes"] + fs["css_gzip_bytes"],
        )
    )
    for label, key in (
        ("static/app/assets", "assets"),
        ("static/icons", "icons"),
        ("static/avatars", "avatars"),
        ("static/vendor", "vendor"),
        ("static/app (all)", "app"),
    ):
        stats = report[key]
        print(f"  {label}: {stats['files']} files, {stats['bytes']} bytes")
        for relpath, size in stats["largest"]:
            print(f"    {size:>9}  {relpath}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Report local frontend performance metrics")
    parser.add_argument("root", nargs="?", default=".", help="release/project root (default: .)")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of text")
    args = parser.parse_args(argv)
    try:
        report = collect_report(args.root)
    except (OSError, ValueError) as exc:
        print(f"perf report failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_report(report)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
