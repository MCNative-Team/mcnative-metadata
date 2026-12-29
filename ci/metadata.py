"""Merging, diffing and conditioning of GraalVM reachability-metadata.json documents."""

import copy
import json
from pathlib import Path

FLAGS_IGNORED = {"type", "condition", "fields", "methods"}


def canon(value) -> str:
    return json.dumps(value, sort_keys=True)


def sections(doc):
    """Yields (path, entries) for every entry list, e.g. ("reflection",) or ("foreign", "downcalls")."""
    for name, value in doc.items():
        if isinstance(value, list) and name != "comment":
            yield (name,), value
        elif isinstance(value, dict):
            for sub, entries in value.items():
                yield (name, sub), entries


def identity(path, entry) -> str:
    """What an entry is about, without its condition."""
    if path == ("reflection",):
        return canon([path, entry["type"]])
    return canon([path, {k: v for k, v in entry.items() if k not in ("condition", "reason")}])


def index(*docs) -> dict:
    """identity -> merged entry, over all documents and ignoring conditions."""
    merged = {}
    for doc in docs:
        for path, entries in sections(doc):
            for entry in entries:
                key = identity(path, entry)
                if key in merged:
                    absorb(merged[key], entry)
                else:
                    merged[key] = copy.deepcopy(entry)
    return merged


def absorb(target, entry) -> None:
    """Adds the members and flags of entry to target."""
    for key, value in entry.items():
        if key in ("fields", "methods"):
            known = target.setdefault(key, [])
            seen = {canon(m) for m in known}
            known.extend(copy.deepcopy(m) for m in value if canon(m) not in seen)
        elif key not in ("type", "condition"):
            target.setdefault(key, value)
            if value is True:
                target[key] = True


def subtract(doc, *bases) -> dict:
    """The part of doc that none of the bases contain."""
    known = index(*bases)
    out = {}
    for path, entries in sections(doc):
        for entry in entries:
            base = known.get(identity(path, entry))
            rest = copy.deepcopy(entry)
            if base is not None:
                if path != ("reflection",):
                    continue
                for key in ("fields", "methods"):
                    have = {canon(m) for m in base.get(key, [])}
                    rest[key] = [m for m in rest.get(key, []) if canon(m) not in have]
                    if not rest[key]:
                        del rest[key]
                for key in [k for k in rest if k not in FLAGS_IGNORED and rest[k] == base.get(k)]:
                    del rest[key]
                if not set(rest) - {"type", "condition"}:
                    continue
            append(out, path, rest)
    return out


def append(doc, path, entry) -> None:
    node = doc
    for part in path[:-1]:
        node = node.setdefault(part, {})
    node.setdefault(path[-1], []).append(entry)


def clean(doc) -> dict:
    """Drops what the agent records but a native image cannot use.

    - Classes defined at run time, such as "Foo$invoke/0x000000002e012000". Their names contain an address that
      differs in every run, so they never match anything and would pile up.
    - Class files read as resources. Fabric loads every class that way, and the image builds exclude them.
    """
    out = {}
    for path, entries in sections(doc):
        for entry in entries:
            if "/0x" not in canon(entry.get("type", "")) and not str(entry.get("glob", "")).endswith(".class"):
                append(out, path, entry)
    return out


def unconditional(doc) -> dict:
    out = {}
    for path, entries in sections(doc):
        for entry in entries:
            if "condition" not in entry:
                append(out, path, entry)
    return out


def applying(doc, conditions) -> dict:
    out = {}
    for path, entries in sections(doc):
        for entry in entries:
            if entry.get("condition", {}).get("typeReached") in conditions:
                append(out, path, entry)
    return out


def with_condition(doc, type_reached) -> dict:
    out = {}
    for path, entries in sections(doc):
        for entry in entries:
            rest = {k: v for k, v in copy.deepcopy(entry).items() if k != "condition"}
            append(out, path, {"condition": {"typeReached": type_reached}, **rest})
    return out


def merge_into(target, addition) -> int:
    """Adds addition to target in place. Nothing in target is removed or reordered, which keeps hand-recorded
    entries and makes the diffs reviewable. Returns the number of entries added or extended."""
    known = {}
    for path, entries in sections(target):
        for entry in entries:
            known[(identity(path, entry), canon(entry.get("condition")))] = entry
    changed = 0
    for path, entries in sections(addition):
        for entry in sorted(entries, key=canon):
            key = (identity(path, entry), canon(entry.get("condition")))
            if key in known:
                before = canon(known[key])
                absorb(known[key], entry)
                changed += canon(known[key]) != before
            else:
                known[key] = copy.deepcopy(entry)
                append(target, path, known[key])
                changed += 1
    return changed


def count(doc) -> int:
    return sum(len(entries) for _, entries in sections(doc))


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def save(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)
