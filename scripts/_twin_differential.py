#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# ///
"""Compares two trees' scenario records (scripts/_digital_twin_scenarios.py --record): a value that differs between
two runs of the baseline tree is noise and masked; any other difference in the head's record is reported. Exit 0 when
none remains (SPECIFICATION.md E.12)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

    from scripts._twin_process import JSONValue

_EXIT_DIFF = 1
_SHOWN = 40


def flatten(value: JSONValue, prefix: str = "") -> Iterator[tuple[str, str]]:
    # (path, leaf as JSON) for every leaf; an empty dict or list is a leaf of its own, so its appearance shows.
    if isinstance(value, dict) and value:
        for key in sorted(value):
            yield from flatten(value[key], f"{prefix}/{key}")
    elif isinstance(value, list) and value:
        for index, item in enumerate(value):
            yield from flatten(item, f"{prefix}[{index}]")
    else:
        yield prefix, json.dumps(value, sort_keys=True)


def load(record: Path) -> dict[str, str]:
    # One run's record as path -> leaf: each scenario's lines in order, numbered per scenario.
    leaves: dict[str, str] = {}
    for path in sorted(record.glob("*.jsonl")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines()):
            leaves.update(flatten(json.loads(line), f"{path.stem}#{number}"))
    return leaves


def differences(base: dict[str, str], again: dict[str, str], head: dict[str, str]) -> list[str]:
    # The head's departures from the baseline at every path the baseline's two runs agree on.
    noise = {path for path in base.keys() | again.keys() if base.get(path) != again.get(path)}
    paths = sorted((base.keys() | head.keys()) - noise)
    return [f"{path}: {base.get(path, '<absent>')} -> {head.get(path, '<absent>')}" for path in paths if base.get(path) != head.get(path)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path, help="the baseline tree's first --record directory")
    parser.add_argument("again", type=Path, help="the baseline tree's second --record directory, the noise reference")
    parser.add_argument("head", type=Path, help="the head tree's --record directory")
    args = parser.parse_args(argv)
    base, again, head = load(args.base), load(args.again), load(args.head)
    found = differences(base, again, head)
    noise = sum(1 for path in base.keys() | again.keys() if base.get(path) != again.get(path))
    for line in found[:_SHOWN]:
        print(line)
    if len(found) > _SHOWN:
        print(f"... {len(found) - _SHOWN} more")
    verdict = "FAIL" if found else "PASS"
    print(f"{verdict} scripts/_twin_differential.py | paths: compared {len(head)}, masked as noise {noise}, differing {len(found)} | exit {_EXIT_DIFF if found else 0}")
    return _EXIT_DIFF if found else 0


if __name__ == "__main__":
    sys.exit(main())
