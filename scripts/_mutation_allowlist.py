#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Cosmic Ray filter: marks every pending mutant that scripts/mutation_allowlist.toml lists as a proven equivalent
skipped, right after `cosmic-ray init`. An entry matches by module, function, operator, original and mutated line, and
optionally `before`, the text left of the mutated token (fnmatch patterns, never a line number); each has its reason."""

# Usage: _mutation_allowlist.py SESSION.sqlite [--allowlist FILE]; prints how many it skipped and which entry matched
# nothing (a stale entry, after the code moved on).

import argparse
import fnmatch
import sys
from pathlib import Path

import tomllib
from cosmic_ray.mutating import mutate_code  # type: ignore[import-untyped]  # cosmic-ray ships no py.typed
from cosmic_ray.plugins import get_operator  # type: ignore[import-untyped]  # cosmic-ray ships no py.typed
from cosmic_ray.work_db import WorkDB, use_db  # type: ignore[import-untyped]  # cosmic-ray ships no py.typed
from cosmic_ray.work_item import WorkerOutcome, WorkResult  # type: ignore[import-untyped]  # cosmic-ray ships no py.typed

sys.path.append(str(Path(__file__).resolve().parent.parent))
from scripts._mutation_test import function_at

REPO_ROOT = Path(__file__).resolve().parent.parent
FIELDS = ("module", "function", "operator", "original", "mutated")
OPTIONAL = ("before",)


def apply(db: WorkDB, entries: list[dict[str, str]]) -> tuple[int, list[dict[str, str]]]:
    hits = [0] * len(entries)
    skipped = 0
    for item in list(db.pending_work_items):
        for mutation in item.mutations:
            fields = describe(Path(mutation.module_path), mutation.operator_name, dict(mutation.operator_args), mutation.occurrence, mutation.start_pos, mutation.definition_name)
            found = next((i for i, entry in enumerate(entries) if matches(entry, fields)), None)
            if found is not None:
                hits[found] += 1
                skipped += 1
                db.set_result(item.job_id, WorkResult(output=f"Allowlisted equivalent: {entries[found]['reason']}", worker_outcome=WorkerOutcome.SKIPPED))
                break
    return skipped, [entry for entry, hit in zip(entries, hits, strict=True) if not hit]


def describe(module: Path, operator: str, args: dict[str, object], occurrence: int, start: tuple[int, int], function: str | None) -> dict[str, str]:
    # The mutant's matching fields: the original line, the same line of the mutated module and the text left of the
    # mutated token, all stripped.
    line, column = start
    source = module.read_text(encoding="utf-8")
    mutated = mutate_code(source, get_operator(operator)(**args), occurrence) or source
    before, after = source.splitlines(), mutated.splitlines()
    del function  # Cosmic Ray's own name drops the class: the runner's dotted name is the one recorded everywhere
    return {"module": module.as_posix(), "function": function_at(source, line), "operator": operator, "original": before[line - 1].strip(), "before": before[line - 1][:column].strip(), "mutated": after[line - 1].strip() if line <= len(after) else ""}


def load(path: Path) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = tomllib.loads(path.read_text(encoding="utf-8")).get("equivalent", [])
    for entry in entries:
        missing = [name for name in (*FIELDS, "reason") if not str(entry.get(name, "")).strip()]
        if missing:
            message = f"{path}: an entry lacks {', '.join(missing)}: {entry}"
            raise ValueError(message)
    return entries


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session")
    parser.add_argument("--allowlist", type=Path, default=REPO_ROOT / "scripts" / "mutation_allowlist.toml")
    args = parser.parse_args()
    entries = load(args.allowlist)
    with use_db(args.session) as db:
        skipped, unused = apply(db, entries)
        modules = {Path(m.module_path).as_posix() for item in db.work_items for m in item.mutations}
    print(f"allowlist: {skipped} mutant(s) skipped by {len(entries) - len(unused)} of {len(entries)} entries")
    for entry in unused:
        if not any(fnmatch.fnmatchcase(module, entry["module"]) for module in modules):
            continue  # an entry for another module: nothing here could match it
        print(f"allowlist: no mutant matched {entry['module']} {entry['function']} {entry['operator']}: {entry['original']} -> {entry['mutated']}")
    return 0


def matches(entry: dict[str, str], fields: dict[str, str]) -> bool:
    # `*` and `?` are the wildcards; `[` is literal, mutated code being full of subscripts.
    return all(fnmatch.fnmatchcase(fields[name], entry[name].replace("[", "[[]")) for name in (*FIELDS, *OPTIONAL) if name in entry)


if __name__ == "__main__":
    raise SystemExit(main())
