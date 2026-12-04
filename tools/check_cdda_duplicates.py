#!/usr/bin/env python3
"""Report duplicate recipe IDs in CDDA 0.H and 0.I-1 without editing JSON.

Windows: py check_cdda_duplicates.py "C:\\path\\to\\mod"
Default output: a timestamped .log in the current working directory.
Exit codes: 0 = clean, 1 = scan errors, 2 = duplicate IDs found.
This is a local JSON scan, not the game's full copy-from/dependency resolver.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
import json
import math
from pathlib import Path
import sys
import tempfile


def unique_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj and not key.startswith("//"):
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def invalid_number(literal):
    raise ValueError(f"non-finite JSON number {literal}")


def finite_float(literal):
    value = float(literal)
    return value if math.isfinite(value) else invalid_number(literal)


def find_files(targets):
    """Map each JSON file to a fallback scope for folders without modinfo."""
    files = {}
    for raw in targets:
        if raw.is_symlink():
            raise ValueError(f"not a regular JSON file or directory: {raw}")
        target = raw.resolve()
        if target.is_dir():
            candidates = ((path, target) for path in target.rglob("*")
                          if not path.is_symlink() and path.suffix.lower() == ".json"
                          and path.is_file())
        elif target.is_file() and target.suffix.lower() == ".json":
            candidates = ((target, target.parent),)
        else:
            raise ValueError(f"not a regular JSON file or directory: {raw}")
        for path, fallback in candidates:
            current = files.get(path)
            if current is None or len(fallback.parts) < len(current.parts):
                files[path] = fallback
    if not files:
        raise ValueError("no JSON files found")
    return files


def mod_root(path, fallback, cache):
    visited = []
    for parent in path.parents:
        if parent in cache:
            root = cache[parent]
            break
        visited.append(parent)
        if (parent / "modinfo.json").is_file():
            root = parent
            break
    else:
        root = None
    cache.update((parent, root) for parent in visited)
    return root or fallback


def recipe_id(obj):
    # Both stable releases append the variant, then the explicit id_suffix.
    result = obj.get("result")
    eocs = obj.get("result_eocs")
    if not isinstance(result, str) or not result:
        result = obj.get("id") if isinstance(eocs, list) and eocs else None
    variant = obj.get("variant", "")
    if not isinstance(result, str) or not result or not isinstance(variant, str):
        return None
    identity = f"{result}_{variant}" if variant else result
    suffix = obj.get("id_suffix")
    return f"{identity}_{suffix}" if isinstance(suffix, str) else identity


def scan(targets, report):
    try:
        files = find_files(targets)
    except (OSError, ValueError) as exc:
        report(f"[ERROR] {exc}", error=True)
        return 1

    groups = defaultdict(list)
    mod_cache = {}
    errors = recipes = unresolved = 0
    for path, fallback in sorted(files.items()):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_keys,
                              parse_constant=invalid_number, parse_float=finite_float)
            entries = data if isinstance(data, list) else [data]
            if not all(isinstance(obj, dict) for obj in entries):
                raise ValueError("expected a JSON object or a list of objects")
            scope = mod_root(path, fallback, mod_cache)
        except (OSError, ValueError, RecursionError) as exc:
            report(f"[ERROR] {path}: {exc}", error=True)
            errors += 1
            continue
        for index, obj in enumerate(entries):
            if obj.get("type") != "recipe" or isinstance(obj.get("abstract"), str):
                continue
            recipes += 1
            identity = recipe_id(obj)
            if identity is None:
                unresolved += 1
                report(f"[SKIPPED] {path} (entry {index}): no usable local recipe ID")
                continue
            # An omitted variant may be inherited. Report such matches as possible.
            inherited_variant = isinstance(obj.get("copy-from"), str) and "variant" not in obj
            groups[(scope, identity)].append((path, index, inherited_variant))

    duplicates = possible = 0
    for (scope, identity), matches in sorted(groups.items()):
        if len(matches) < 2:
            continue
        if sum(not maybe for _, _, maybe in matches) >= 2:
            label = "DUPLICATE"
            duplicates += 1
        else:
            label = "POSSIBLE DUPLICATE"
            possible += 1
        report(f"[{label}] recipe ID {identity!r} in {scope}")
        for path, index, maybe in matches:
            detail = " (variant may be inherited)" if maybe else ""
            report(f"  {path} (entry {index}){detail}")

    report(f"{len(files)} JSON file(s) scanned; {recipes} recipe(s); "
           f"{duplicates} duplicate ID group(s); {possible} possible group(s); "
           f"{unresolved} skipped recipe(s); {errors} scan error(s).")
    return 1 if errors else 2 if duplicates or possible else 0


def open_log(path):
    if path is not None:
        path = path.absolute()
        if path.suffix.lower() != ".log":
            raise ValueError("--log needs a new .log filename")
        return path.open("x", encoding="utf-8", errors="backslashreplace", buffering=1)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", errors="backslashreplace", buffering=1,
        prefix=f"cdda-duplicates-{stamp}-", suffix=".log", dir=Path.cwd(), delete=False,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", type=Path, nargs="+", help="JSON files or folders to scan recursively")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--log", type=Path, metavar="FILE.log", help="use this new log file")
    group.add_argument("--no-log", action="store_true", help="show results without creating a log")
    args = parser.parse_args(argv)

    def console(message, error=False):
        print(message, file=sys.stderr if error else sys.stdout)

    if args.no_log:
        return scan(args.paths, console)
    try:
        log = open_log(args.log)
    except (OSError, ValueError) as exc:
        console(f"[ERROR] Could not create run log: {exc}", error=True)
        return 1

    with log:
        print(f"Log: {log.name}")
        print(f"CDDA 0.H / 0.I-1 recipe ID scan | {datetime.now().astimezone().isoformat(timespec='seconds')}", file=log)
        for path in args.paths:
            print(f"Target: {path}", file=log)

        def report(message, error=False):
            print(message, file=log)
            console(message, error=error)

        code = scan(args.paths, report)
        print(f"Exit code: {code}", file=log)
        return code


if __name__ == "__main__":
    raise SystemExit(main())
