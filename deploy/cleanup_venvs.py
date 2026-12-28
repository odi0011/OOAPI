#!/usr/bin/env python3
"""Prune old versioned virtualenv directories under a base directory.

The script is dry-run by default and only lists what would be kept, protected
or removed.  Deletion requires ``--apply``.  The current ``.venv`` symlink
target, the newest ``--keep`` old venvs (default 2, minimum 1) and any venv
referenced by a running process are protected.  Only real directories directly
under ``--base`` whose names match ``.venv-*`` are candidates; symlinks, files
and the ``.venv`` symlink itself are never removed.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
import sys

DEFAULT_BASE = "/opt/signin-panel"
CURRENT_LINK = ".venv"
VENV_NAME_RE = re.compile(r"^\.venv-[A-Za-z0-9][A-Za-z0-9._-]*$")
MAX_PROC_FILE_BYTES = 1024 * 1024


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Clean up old versioned virtualenv directories (dry-run by default)"
    )
    parser.add_argument(
        "--base",
        default=DEFAULT_BASE,
        help="directory containing .venv and .venv-* directories (default: %(default)s)",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=2,
        help="number of newest old venvs to keep besides the current .venv target "
        "(default: %(default)s, minimum 1)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="actually delete candidates (default is dry-run)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="explicitly request dry-run (also the default)",
    )
    parser.add_argument(
        "--proc-root",
        default="/proc",
        help="procfs root used to detect venv references (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    if args.keep < 1:
        parser.error("--keep must be at least 1 (the most recent old venv is always kept)")
    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run cannot be combined")
    return args


def _current_venv(base):
    """Return (realpath_or_None, state) for the stable .venv symlink."""
    link = os.path.join(base, CURRENT_LINK)
    if not os.path.lexists(link):
        return None, "missing"
    if not os.path.islink(link):
        if os.path.isdir(link):
            return os.path.realpath(link), "not-symlink"
        return None, "not-symlink"
    resolved = os.path.realpath(link)
    if not os.path.isdir(resolved):
        return None, "broken"
    return resolved, "ok"


def _validate_removal_target(path, base_real):
    name = os.path.basename(path)
    if not VENV_NAME_RE.fullmatch(name) or ".." in name:
        raise ValueError("refusing to remove non-venv name: %s" % path)
    if os.path.islink(path):
        raise ValueError("refusing to remove symlink: %s" % path)
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise ValueError("cannot inspect %s: %s" % (path, exc)) from exc
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError("refusing to remove non-directory: %s" % path)
    real = os.path.realpath(path)
    if real == base_real:
        raise ValueError("refusing to remove base directory: %s" % path)
    try:
        inside = os.path.commonpath([base_real, real]) == base_real
    except ValueError:
        inside = False
    if not inside or os.path.dirname(real) != base_real:
        raise ValueError("refusing to remove path outside base: %s" % path)


def _references_path(text, forms):
    if not text:
        return False
    for form in forms:
        if not form:
            continue
        start = 0
        while True:
            index = text.find(form, start)
            if index < 0:
                break
            before = text[index - 1] if index > 0 else ""
            after_index = index + len(form)
            after = text[after_index] if after_index < len(text) else ""
            if (not before or before in "=:;," or before.isspace()) and (
                not after or after == "/" or after.isspace()
            ):
                return True
            start = index + 1
    return False


def _read_limited(path):
    try:
        with open(path, "rb") as handle:
            return handle.read(MAX_PROC_FILE_BYTES)
    except OSError:
        return b""


def find_process_references(proc_root, candidates):
    """Return {candidate_real: sorted_pids} for processes referencing a venv.

    ``candidates`` maps real venv path -> set of lexical forms used to match
    cmdline/environ/exe/cwd values.  Unreadable or vanishing /proc entries are
    ignored.
    """
    references = {real: set() for real in candidates}
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return {real: [] for real in candidates}

    for entry in entries:
        if not entry.isdigit():
            continue
        proc_dir = os.path.join(proc_root, entry)
        sources = []
        try:
            sources.append(os.readlink(os.path.join(proc_dir, "exe")))
        except OSError:
            pass
        try:
            sources.append(os.readlink(os.path.join(proc_dir, "cwd")))
        except OSError:
            pass
        cmdline = _read_limited(os.path.join(proc_dir, "cmdline"))
        if cmdline:
            sources.extend(
                part.decode("utf-8", "replace")
                for part in cmdline.split(b"\0")
                if part
            )
        environ = _read_limited(os.path.join(proc_dir, "environ"))
        if environ:
            for item in environ.split(b"\0"):
                if not item:
                    continue
                text = item.decode("utf-8", "replace")
                sources.append(text)
                if "=" in text:
                    sources.append(text.split("=", 1)[1])
        maps = _read_limited(os.path.join(proc_dir, "maps"))
        if maps:
            sources.append(maps.decode("utf-8", "replace"))
        for real, forms in candidates.items():
            if any(_references_path(source, forms) for source in sources):
                references[real].add(entry)
    return {real: sorted(pids) for real, pids in references.items()}


def _candidate_forms(path, real):
    forms = {real, os.path.abspath(path)}
    return {form.rstrip("/") for form in forms if form}


def _scan_candidates(base):
    candidates = []
    with os.scandir(base) as entries:
        for entry in entries:
            if not VENV_NAME_RE.fullmatch(entry.name) or ".." in entry.name:
                continue
            if entry.is_symlink():
                print(
                    "warning: skipping symlink candidate %s" % entry.path,
                    file=sys.stderr,
                )
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISDIR(st.st_mode):
                continue
            candidates.append((st.st_mtime, entry.name, entry.path))
    candidates.sort(key=lambda item: (-item[0], item[1]))
    return candidates


def main(argv=None):
    args = _parse_args(argv)
    base = os.path.abspath(args.base)
    if not os.path.isdir(base):
        print("error: base directory does not exist: %s" % base, file=sys.stderr)
        return 1
    base_real = os.path.realpath(base)
    current_real, current_state = _current_venv(base)
    if current_state != "ok":
        message = (
            "current %s link state is %s (expected symlink to an existing venv)"
            % (os.path.join(base, CURRENT_LINK), current_state)
        )
        if args.apply:
            print(
                "error: refusing to delete anything without a valid .venv symlink: %s"
                % message,
                file=sys.stderr,
            )
            return 1
        print("Warning: %s" % message, file=sys.stderr)

    candidates = _scan_candidates(base)
    candidate_forms = {}
    candidate_by_real = {}
    for _mtime, _name, path in candidates:
        real = os.path.realpath(path)
        candidate_forms[real] = _candidate_forms(path, real)
        candidate_by_real[real] = path

    process_refs = find_process_references(args.proc_root, candidate_forms)

    kept = 0
    protected = 0
    would_remove = 0
    removed = 0
    had_error = False

    remaining = []
    for _mtime, _name, path in candidates:
        real = os.path.realpath(path)
        if current_real is not None and real == current_real:
            kept += 1
            print("kept %s (current .venv target)" % path)
        else:
            remaining.append((_mtime, _name, path))

    for index, (_mtime, _name, path) in enumerate(remaining):
        real = os.path.realpath(path)
        pids = process_refs.get(real) or []
        if index < args.keep:
            kept += 1
            print("kept %s (keep %d)" % (path, args.keep))
            continue
        if pids:
            protected += 1
            print("protected %s (referenced by pid %s)" % (path, ",".join(pids)))
            continue
        if not args.apply:
            would_remove += 1
            print("would-remove %s" % path)
            continue
        try:
            _validate_removal_target(path, base_real)
            if current_real is not None and os.path.realpath(path) == current_real:
                raise ValueError("refusing to remove current .venv target: %s" % path)
            # Re-check process references immediately before deletion.
            refs = find_process_references(args.proc_root, {real: candidate_forms[real]})
            pids_now = refs.get(real) or []
            if pids_now:
                raise ValueError(
                    "refusing to remove %s: referenced by pid %s"
                    % (path, ",".join(pids_now))
                )
            shutil.rmtree(path)
        except Exception as exc:  # keep cleaning remaining candidates
            print("warning: failed to remove %s: %s" % (path, exc), file=sys.stderr)
            had_error = True
            continue
        removed += 1
        print("removed %s" % path)

    mode = "apply" if args.apply else "dry-run"
    print(
        "summary: mode=%s kept=%d protected=%d would_remove=%d removed=%d"
        % (mode, kept, protected, would_remove, removed)
    )
    return 1 if had_error else 0


if __name__ == "__main__":
    sys.exit(main())
