#!/usr/bin/env python3
"""Find duplicate definition IDs in CDDA 0.H and 0.I-1. Report only by default.

Windows: py check_cdda_duplicates.py "C:\\path\\to\\mod"
Add --apply to select identical copies automatically and review differences.
Use --show-json to include entries in a report-only scan.
Use --kind to limit what is checked (repeat the option for multiple kinds).
Review shows the number of entries left; final counts exclude one keeper per ID.
Folders named mainline_mods are always excluded.
Default output: a timestamped .log in the current working directory.
Exit codes: 0 = clean, 1 = scan errors, 2 = duplicate IDs left for review.
This is a local JSON scan, not the game's full copy-from/dependency resolver.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import ExitStack
from datetime import datetime
from hashlib import sha256
from itertools import groupby
import json
import difflib
import math
import os
from pathlib import Path
import re
import stat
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


DECODER = json.JSONDecoder(object_pairs_hook=unique_keys,
                           parse_constant=invalid_number, parse_float=finite_float)


EXCLUDED_FOLDER = "mainline_mods"


def excluded_path(path):
    return any(part.casefold() == EXCLUDED_FOLDER for part in path.parts)


def directory_link(path):
    if path.is_symlink():
        return True
    if os.name == "nt":
        # Junctions can redirect a directory walk even when followlinks=False.
        tag = getattr(path.lstat(), "st_reparse_tag", 0)
        return tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    return False


def find_files(targets, report):
    """Map eligible JSON files to fallback scopes without entering exclusions."""
    files = {}
    excluded = set()

    def skip(path):
        if path not in excluded:
            excluded.add(path)
            report(f"[EXCLUDED] {path} (mainline_mods is not scanned)")

    def raise_walk_error(error):
        raise error

    def walk_json(target):
        for root, dirs, names in os.walk(target, topdown=True, onerror=raise_walk_error,
                                        followlinks=False):
            root = Path(root)
            allowed = []
            for name in sorted(dirs):
                subdir = root / name
                if name.casefold() == EXCLUDED_FOLDER:
                    skip(subdir)
                elif not directory_link(subdir):
                    allowed.append(name)
            dirs[:] = allowed
            for name in sorted(names):
                path = root / name
                if path.suffix.lower() == ".json" and not path.is_symlink() and path.is_file():
                    yield path, target

    for raw in targets:
        if excluded_path(raw.absolute()):
            skip(raw.absolute())
            continue
        target = raw.resolve()
        if excluded_path(target):
            skip(target)
            continue
        if raw.is_symlink():
            raise ValueError(f"not a regular JSON file or directory: {raw}")
        if target.is_dir():
            candidates = walk_json(target)
        elif target.is_file() and target.suffix.lower() == ".json":
            candidates = ((target, target.parent),)
        else:
            raise ValueError(f"not a regular JSON file or directory: {raw}")
        for path, fallback in candidates:
            current = files.get(path)
            if current is None or len(fallback.parts) < len(current.parts):
                files[path] = fallback
    if not files and not excluded:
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


# 0.H registers separate item loaders; 0.I-1 also supports unified ITEM.
ITEM_TYPES = frozenset({
    "ITEM", "AMMO", "GUN", "ARMOR", "PET_ARMOR", "TOOL", "TOOLMOD",
    "TOOL_ARMOR", "BOOK", "COMESTIBLE", "ENGINE", "WHEEL", "GUNMOD",
    "MAGAZINE", "BATTERY", "GENERIC", "BIONIC_ITEM",
})
EXPLICIT_ID_TYPES = {
    "furniture": "furniture",
    "terrain": "terrain",
    "vehicle": "vehicle",
    "vehicle_part": "vehicle_part",
    "item_group": "item_group",
    "requirement": "requirement",
    "effect_type": "effect_type",
    "mutation": "mutation",
    "material": "material",
    "SPECIES": "species",
}
KINDS = ("recipe", "item", "monster", *EXPLICIT_ID_TYPES.values())


def definition_kind(obj):
    typ = obj.get("type")
    if not isinstance(typ, str) or isinstance(obj.get("abstract"), str):
        return None
    if typ == "recipe":
        return "recipe"
    if typ == "MONSTER":
        return "monster"
    if typ in ITEM_TYPES:
        return "item"
    return EXPLICIT_ID_TYPES.get(typ)


def definition_ids(obj, kind):
    """Return IDs with a reason not to remove a candidate when applicable."""
    parent = obj.get("copy-from")
    if kind == "recipe":
        identity = recipe_id(obj)
        if identity is None:
            return []
        inherited = isinstance(parent, str) and "variant" not in obj
        return [(identity, "variant may be inherited" if inherited else None)]

    raw_id = obj.get("id")
    if isinstance(raw_id, str) and raw_id:
        protect = "same-ID copy-from override" if raw_id == parent else None
        if protect is None and kind == "item_group" and any(
            key in obj for key in ("copy-from", "extend", "delete")
        ):
            protect = "item group inheritance or patch"
        return [(raw_id, protect)]
    if isinstance(raw_id, list) and raw_id and all(isinstance(i, str) and i for i in raw_id):
        return [(identity, "definition has an ID list") for identity in dict.fromkeys(raw_id)]
    return []


def scan(targets, report, apply=False, show_json=False, kinds=KINDS):
    try:
        files = find_files(targets, report)
    except (OSError, ValueError) as exc:
        report(f"[ERROR] {exc}", error=True)
        return 1

    if not files:
        report("0 JSON files scanned outside mainline_mods. No JSON changed.")
        return 0

    groups = defaultdict(list)
    mod_cache = {}
    fingerprints = {}
    errors = unresolved = 0
    seen = dict.fromkeys(kinds, 0)
    for path, fallback in sorted(files.items()):
        try:
            raw = path.read_bytes()
            data = DECODER.decode(raw.decode("utf-8-sig").lstrip(" \t\r\n"))
            if apply or show_json:
                fingerprints[path] = sha256(raw).digest()
            entries = data if isinstance(data, list) else [data]
            if not all(isinstance(obj, dict) for obj in entries):
                raise ValueError("expected a JSON object or a list of objects")
            scope = mod_root(path, fallback, mod_cache)
        except (OSError, ValueError, RecursionError) as exc:
            report(f"[ERROR] {path}: {exc}", error=True)
            errors += 1
            continue
        for index, obj in enumerate(entries):
            kind = definition_kind(obj)
            if kind not in seen:
                continue
            seen[kind] += 1
            ids = definition_ids(obj, kind)
            if not ids:
                unresolved += 1
                report(f"[SKIPPED] {path} (entry {index}): no usable local {kind} ID")
            for identity, protection in ids:
                groups[(scope, kind, identity)].append((path, index, protection))

    duplicates = possible = 0
    collisions = []
    for (scope, kind, identity), matches in sorted(groups.items()):
        if len(matches) < 2:
            continue
        label_id = f"{kind} ID {identity!r}"
        collisions.append((label_id, matches))
        if any(protection for _, _, protection in matches):
            label = "POSSIBLE DUPLICATE"
            possible += 1
        else:
            label = "DUPLICATE"
            duplicates += 1
        report(f"[{label}] {label_id} in {scope}")
        for path, index, maybe in matches:
            detail = f" ({maybe}; not removed by this tool)" if maybe else ""
            report(f"  {path} (entry {index}){detail}")
        if show_json and not apply:
            try:
                previews = entries_for_group(matches, fingerprints)
            except (OSError, ValueError) as exc:
                report(f"[ERROR] Could not preview {label_id}: {exc}", error=True)
                errors += 1
            else:
                baseline = None
                for number, (path, index, _) in enumerate(matches, start=1):
                    entry = previews[path, index]
                    display_entry(number, path, index, entry, report)
                    comparable = comparison_text(entry)
                    if baseline is None:
                        baseline = comparable
                    elif comparable == baseline:
                        report(f"Option {number} is identical to option 1.")
                    else:
                        review_diff(baseline, comparable, number, report)

    totals = ", ".join(f"{count} {kind}" for kind, count in seen.items() if count) or "no supported entries"
    report(f"{len(files)} JSON file(s) scanned; {totals}; "
           f"{duplicates} duplicate ID group(s); {possible} possible group(s); "
           f"{unresolved} skipped definition(s); {errors} scan error(s).")
    if errors:
        if apply:
            report("Scan errors must be fixed first. No JSON changed.")
        return 1
    if apply and collisions:
        return apply_collisions(collisions, fingerprints, report)
    report_entries_left(collisions, report)
    return 2 if collisions else 0


JSON_WHITESPACE = re.compile(r"[ \t\r\n]*")


def array_entry_spans(text, start, count):
    spans = []
    cursor = start + 1
    for _ in range(count):
        left = JSON_WHITESPACE.match(text, cursor).end()
        _, right = DECODER.raw_decode(text, left)
        spans.append((left, right))
        cursor = JSON_WHITESPACE.match(text, right).end() + 1
    return spans


def entries_for_group(matches, fingerprints):
    """Read exact source text, including formatting and repeated comment keys."""
    positions = defaultdict(list)
    for path, index, _ in matches:
        positions[path].append(index)
    entries = {}
    for path, indices in positions.items():
        text = unchanged_bytes(path, fingerprints[path]).decode("utf-8-sig")
        start = JSON_WHITESPACE.match(text).end()
        document, end = DECODER.raw_decode(text, start)
        spans = (array_entry_spans(text, start, len(document))
                 if isinstance(document, list) else [(start, end)])
        for index in indices:
            left, right = spans[index]
            entries[path, index] = text[left:right]
    return entries


def display_entry(number, path, index, entry, report):
    entry = entry.replace("\r\n", "\n").replace("\r", "\n")
    report(f"\n{number}. {path} (entry {index})\n{entry}\n")


def prune_entries(raw, indices):
    """Remove only selected top-level entries, preserving other text verbatim."""
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    text = raw.decode("utf-8-sig")
    document = DECODER.decode(text.lstrip(" \t\r\n"))
    start = JSON_WHITESPACE.match(text).end()
    if isinstance(document, dict):
        if indices != {0}:
            raise ValueError("invalid entry selection")
        _, stop = DECODER.raw_decode(text, start)
        output = text[:start] + "[]" + text[stop:]
        expected = []
    else:
        spans = array_entry_spans(text, start, len(document))

        changes = []
        for _, run in groupby(enumerate(sorted(indices)), lambda pair: pair[1] - pair[0]):
            batch = [index for _, index in run]
            first, last = batch[0], batch[-1]
            if last + 1 < len(spans):
                changes.append((spans[first][0], spans[last + 1][0]))
            elif first:
                changes.append((spans[first - 1][1], spans[last][1]))
            else:
                changes.append((spans[first][0], spans[last][1]))
        output = text
        for left, right in reversed(changes):
            output = output[:left] + output[right:]
        expected = [obj for index, obj in enumerate(document) if index not in indices]

    if DECODER.decode(output.lstrip(" \t\r\n")) != expected:
        raise ValueError("unexpected change to a retained entry")
    return bom + output.encode("utf-8")


class ComparisonObject(tuple):
    pass


class ComparisonNumber(str):
    pass


COMPARISON_DECODER = json.JSONDecoder(
    # Preserve repeated CDDA comment keys, including their relative order.
    object_pairs_hook=lambda pairs: ComparisonObject(sorted(pairs, key=lambda pair: pair[0])),
    parse_int=ComparisonNumber, parse_float=ComparisonNumber,
    parse_constant=invalid_number,
)


def comparison_text(entry):
    """Normalize object key order and whitespace, not values or array order."""
    def render(value, depth):
        indent = "  " * depth
        nested = indent + "  "
        if isinstance(value, ComparisonObject):
            if not value:
                return "{}"
            parts = [json.dumps(key, ensure_ascii=False) + ": " + render(item, depth + 1)
                     for key, item in value]
            return "{\n" + nested + (",\n" + nested).join(parts) + "\n" + indent + "}"
        if isinstance(value, list):
            if not value:
                return "[]"
            parts = [render(item, depth + 1) for item in value]
            return "[\n" + nested + (",\n" + nested).join(parts) + "\n" + indent + "]"
        if isinstance(value, ComparisonNumber):
            return str(value)
        return json.dumps(value, ensure_ascii=False)
    return render(COMPARISON_DECODER.decode(entry), 0)


def review_diff(left, right, number, report):
    report(f"Changes from option 1 to option {number} (- only in 1, + only in {number}):")
    for line in difflib.unified_diff(left.split("\n"), right.split("\n"),
                                    fromfile="option 1", tofile=f"option {number}",
                                    n=2, lineterm=""):
        color = ("cyan" if line.startswith(("---", "+++", "@@"))
                 else "red" if line.startswith("-")
                 else "green" if line.startswith("+") else None)
        report(line, color=color)


def console_colors(mode, stream):
    if mode == "never":
        return False
    if mode == "auto" and (not stream.isatty() or "NO_COLOR" in os.environ):
        return False
    if os.name != "nt" or not stream.isatty():
        return True
    # Modern Windows CMD/PowerShell need the console VT flag for ANSI colors.
    try:
        import ctypes
        from ctypes import wintypes
        import msvcrt

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        get_mode = kernel.GetConsoleMode
        get_mode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        get_mode.restype = wintypes.BOOL
        set_mode = kernel.SetConsoleMode
        set_mode.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        set_mode.restype = wintypes.BOOL
        handle = msvcrt.get_osfhandle(stream.fileno())
        current = wintypes.DWORD()
        if get_mode(handle, ctypes.byref(current)):
            return bool(set_mode(handle, current.value | 0x0004)) or mode == "always"
    except (OSError, ValueError):
        # If console setup fails, use colour only when forced.
        return mode == "always"
    return mode == "always"


def report_entries_left(collisions, report, removed=0):
    confirmed = possible = 0
    for _, matches in collisions:
        certain = 0 if any(note for _, _, note in matches) else len(matches) - 1
        confirmed += certain
        possible += len(matches) - 1 - certain
    report(f"Duplicate entries left: {confirmed - removed} confirmed, {possible} possible "
           "(not counting one keeper per ID).")


def removal_plan(collisions, fingerprints, report):
    removals = defaultdict(set)
    selected = set()
    remaining = 0
    reviews = []
    for identity, matches in collisions:
        if any(maybe for _, _, maybe in matches):
            report(f"[SKIPPED] {identity}: includes a protected entry; review manually.")
            remaining += 1
            continue
        previews = entries_for_group(matches, fingerprints)
        copies = {}
        originals = []
        for path, index, inherited in matches:
            comparable = comparison_text(previews[path, index])
            if comparable in copies:
                keep_path, keep_index = copies[comparable]
                removals[path].add(index)
                selected.update((path, keep_path))
                report(f"[AUTO] Identical {identity}: plan to remove {path} (entry {index}); "
                       f"matching copy: {keep_path} (entry {keep_index}).")
            else:
                copies[comparable] = (path, index)
                originals.append((path, index, inherited))
        if len(originals) > 1:
            reviews.append((identity, originals))

    pending = sum(len(originals) for _, originals in reviews)
    if not pending:
        report("Entries left to review: 0.")
    for group_number, (identity, originals) in enumerate(reviews, start=1):
        previews = entries_for_group(originals, fingerprints)
        options = [(path, index, maybe, comparison_text(previews[path, index]))
                   for path, index, maybe in originals]
        report(f"Choose which definition of {identity} to keep:")
        baseline = options[0][3]
        for number, (path, index, _, comparable) in enumerate(options, start=1):
            display_entry(number, path, index, previews[path, index], report)
            if number > 1:
                review_diff(baseline, comparable, number, report)
        report(f"Entries left to review: {pending} (including this group). "
               f"Group {group_number}/{len(reviews)}.")
        while True:
            answer = input("Number to keep, V <number> to view, Enter to skip, Q to cancel: ").strip().lower()
            if answer == "q":
                return None, None, remaining
            if answer in ("", "s", "skip"):
                report(f"[SKIPPED] {identity}: leaving the differing definitions in place.")
                remaining += 1
                break
            view = answer.startswith("v ")
            choice = answer[2:].strip() if view else answer
            if not choice.isascii() or not choice.isdigit() or len(choice) > len(str(len(originals))):
                report("Enter a listed number, V <number>, Enter, or Q.")
                continue
            number = int(choice)
            if not 1 <= number <= len(originals):
                report("Enter a listed number.")
                continue
            keep_path, keep_index, _, comparable = options[number - 1]
            if view:
                display_entry(number, keep_path, keep_index,
                              previews[keep_path, keep_index], report)
                if number > 1:
                    review_diff(baseline, comparable, number, report)
                continue
            report(f"[KEEP] {keep_path} (entry {keep_index})")
            for position, (path, index, _, _) in enumerate(options, start=1):
                selected.add(path)
                if position != number:
                    removals[path].add(index)
                    report(f"[PLAN REMOVE] {path} (entry {index})")
            break
        pending -= len(originals)
    if reviews:
        report("Entries left to review: 0 in this run. Skipped groups are still in the files.")
    return removals, selected, remaining


def unchanged_bytes(path, fingerprint):
    if excluded_path(path) or excluded_path(path.resolve()):
        raise ValueError(f"refusing to read excluded mainline_mods path: {path}")
    if path.is_symlink():
        raise ValueError(f"refusing symbolic link: {path}")
    raw = path.read_bytes()
    if sha256(raw).digest() != fingerprint:
        raise ValueError(f"file changed since the scan: {path}")
    return raw


def write_removals(removals, selected, fingerprints, report):
    with ExitStack() as cleanup:
        staged = {}
        for path, indices in sorted(removals.items()):
            original = unchanged_bytes(path, fingerprints[path])
            backup = path.with_name(path.name + ".duplicates.bak")
            if backup.exists() or backup.is_symlink():
                raise ValueError(f"backup already exists: {backup}")
            replacement = prune_entries(original, indices)
            tmp = tempfile.NamedTemporaryFile(mode="wb", prefix=".cdda-dedupe-",
                                              suffix=".tmp", dir=path.parent, delete=False)
            with tmp:
                staged_path = Path(tmp.name)
                cleanup.callback(staged_path.unlink, missing_ok=True)
                tmp.write(replacement)
            staged_path.chmod(stat.S_IMODE(path.stat().st_mode))
            staged[path] = (staged_path, backup)

        # Confirm the kept definitions still exist before making any backups or edits.
        for path in sorted(selected):
            unchanged_bytes(path, fingerprints[path])

        # Write every backup before changing any JSON. Never replace an older backup.
        for path, (_, backup) in staged.items():
            original = unchanged_bytes(path, fingerprints[path])
            with backup.open("xb") as stream:
                stream.write(original)
            report(f"[BACKUP] {backup}")

        for path, (staged_path, _) in staged.items():
            unchanged_bytes(path, fingerprints[path])
            os.replace(staged_path, path)
            report(f"[REMOVED] {len(removals[path])} recipe definition(s) from {path}")


def apply_collisions(collisions, fingerprints, report):
    try:
        removals, selected, remaining = removal_plan(collisions, fingerprints, report)
        if removals is None:
            report("Cancelled. No JSON changed.")
            report_entries_left(collisions, report)
            return 2
        if not removals:
            report("No deletions selected. No JSON changed.")
            report_entries_left(collisions, report)
            return 2 if remaining else 0
        count = sum(map(len, removals.values()))
        prompt = f"Remove {count} definition(s) from {len(removals)} file(s)? [y/n] "
        while True:
            answer = input(prompt)
            if answer in ("y", "n"):
                break
            report("Type y to proceed or n to cancel.")
        if answer == "n":
            report("Cancelled. No JSON changed.")
            report_entries_left(collisions, report)
            return 2
    except (EOFError, KeyboardInterrupt):
        report("Cancelled. No JSON changed.")
        report_entries_left(collisions, report)
        return 2
    except (OSError, ValueError) as exc:
        report(f"[ERROR] {exc}. No JSON changed.", error=True)
        return 1

    try:
        write_removals(removals, selected, fingerprints, report)
    except (OSError, ValueError, KeyboardInterrupt) as exc:
        report(f"[ERROR] Removal could not finish: {exc}. See [REMOVED] and [BACKUP] above. "
               "Run a fresh scan to count what is left.", error=True)
        return 1
    report(f"Removed {count} duplicate definition(s). {remaining} group(s) left for review.")
    report_entries_left(collisions, report, removed=count)
    return 2 if remaining else 0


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
    parser.add_argument("--kind", choices=KINDS, action="append",
                        help="check only this kind; repeat for more than one (default: all)")
    parser.add_argument("--apply", action="store_true", help="select identical copies automatically, review differences and back up before editing")
    parser.add_argument("--show-json", action="store_true", help="show full entries in a report-only scan; automatic with --apply")
    parser.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                        help="color diff in the console (default: auto)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--log", type=Path, metavar="FILE.log", help="use this new log file")
    group.add_argument("--no-log", action="store_true", help="show results without creating a log")
    args = parser.parse_args(argv)

    kinds = tuple(k for k in KINDS if not args.kind or k in args.kind)
    use_color = console_colors(args.color, sys.stdout)
    ansi = {"red": "31", "green": "32", "cyan": "36"}

    def console(message, error=False, color=None):
        stream = sys.stderr if error else sys.stdout
        if use_color and color:
            message = f"\x1b[{ansi[color]}m{message}\x1b[0m"
        # Log keeps the original characters even in older Windows consoles.
        try:
            print(message, file=stream)
        except UnicodeEncodeError:
            encoding = stream.encoding or "ascii"
            print(message.encode(encoding, errors="backslashreplace").decode(encoding), file=stream)

    if args.no_log:
        return scan(args.paths, console, args.apply, args.show_json, kinds)
    try:
        log = open_log(args.log)
    except (OSError, ValueError) as exc:
        console(f"[ERROR] Could not create run log: {exc}", error=True)
        return 1

    with log:
        print(f"Log: {log.name}")
        print(f"CDDA 0.H / 0.I-1 duplicate definition ID scan | {datetime.now().astimezone().isoformat(timespec='seconds')}", file=log)
        for path in args.paths:
            print(f"Target: {path}", file=log)

        def report(message, error=False, color=None):
            print(message, file=log)
            console(message, error=error, color=color)

        code = scan(args.paths, report, args.apply, args.show_json, kinds)
        print(f"Exit code: {code}", file=log)
        return code


if __name__ == "__main__":
    raise SystemExit(main())
