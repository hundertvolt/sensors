#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Summarises one scripts/_mutation_run.sh session from its session.sqlite and mutants.jsonl: outcomes, kills by
position in the order, machine time, every survivor and untested line, and a replay of the recorded results under the
owner's order and the runtime-over-kill-rate order. A file never run for a mutant counts as passing it in the replay."""

# Usage: _mutation_report.py SESSION_DIR [--map build/mutation/map.json]; prints plain lines, exit 0, or 2 on a bad session.

import argparse
import collections
import json
import sqlite3
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent))
from scripts._mutation_test import ordered

REPO_ROOT = Path(__file__).resolve().parent.parent


def _outcomes(session: Path) -> collections.Counter[str]:
    # One count per Cosmic Ray result kind; a runner error (exit 3) is read from its output, never as a kill.
    counts: collections.Counter[str] = collections.Counter()
    db = sqlite3.connect(session)
    query = "SELECT r.worker_outcome, r.test_outcome, r.output FROM work_items w LEFT JOIN work_results r ON r.job_id = w.job_id"
    for worker, test, output in db.execute(query):
        if worker is None:
            counts["pending"] += 1
        elif str(worker).lower() == "skipped":
            counts["skipped (allowlist)" if str(output).startswith("Allowlisted") else "skipped (operator or changed-lines filter)"] += 1
        elif "RUNNER-ERROR" in str(output):
            counts["runner error"] += 1
        elif "UNTESTED" in str(output):
            counts["untested"] += 1
        else:
            counts[str(test or worker).lower()] += 1
    db.close()
    return counts


def replay(records: list[dict[str, object]], jobs: dict[str, dict[str, object]], mode: str) -> tuple[float, collections.Counter[int]]:
    # Seconds the order would spend and the killer's position per mutant, its kill state learned as the runner learns it.
    state: dict[str, dict[str, object]] = {"runs": {}, "kills": {}, "last_killer": {}}
    total, positions = 0.0, collections.Counter[int]()
    for record in records:
        outcome = {str(r[0]): (str(r[1]), float(r[2])) for r in record.get("results", [])}  # type: ignore[attr-defined]
        order = ordered(list(record["order"]), jobs, state, f"{record['module']}::{record['function']}", mode)  # type: ignore[call-overload]
        for position, tag in enumerate(order, start=1):
            verdict, seconds = outcome.get(tag, ("pass", float(str(jobs[tag]["seconds"]))))
            total += seconds
            state["runs"][tag] = int(str(state["runs"].get(tag, 0))) + 1
            if verdict in {"fail", "timeout"}:
                positions[position] += 1
                state["kills"][tag] = int(str(state["kills"].get(tag, 0))) + 1
                state["last_killer"][f"{record['module']}::{record['function']}"] = tag
                break
    return total, positions


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session_dir", type=Path)
    parser.add_argument("--map", type=Path, default=REPO_ROOT / "build" / "mutation" / "map.json")
    args = parser.parse_args()
    log, db = args.session_dir / "mutants.jsonl", args.session_dir / "session.sqlite"
    if not db.is_file():
        print(f"error: {args.session_dir} holds no session.sqlite", file=sys.stderr)
        return 2
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()] if log.is_file() else []  # none ran: every mutant filtered
    records.sort(key=lambda r: float(r["at"]))
    jobs = json.loads(args.map.read_text(encoding="utf-8"))["jobs"]
    print("outcomes: " + ", ".join(f"{k} {v}" for k, v in sorted(_outcomes(db).items())))
    seconds = sum(float(r[2]) for record in records for r in record.get("results", []))
    print(f"test-file time: {seconds / 3600:.2f} h over {len(records)} mutant(s) run")
    positions = collections.Counter(int(r["position"]) for r in records if r.get("verdict") == "killed")
    flaky = collections.Counter(str(f[0]) for r in records for f in r.get("flaky", []))
    print("flaky (failed, then passed its rerun): " + (", ".join(f"{t} {n}" for t, n in flaky.most_common()) or "none"))
    print("kills by position: " + ", ".join(f"{p}: {n}" for p, n in sorted(positions.items())))
    for record in records:
        if record.get("verdict") in {"survived", "untested"}:
            print(f"{record['verdict'].upper()} {record['module']}:{record['line']} {record['function']} ({record['candidates']} file(s)): {record['mutated']}")
    replayable = [r for r in records if r.get("order") and r.get("killer") != "<build>"]
    for mode in ("owner", "ratio"):
        total, by_position = replay(replayable, jobs, mode)
        first = by_position.get(1, 0)
        print(f"replay {mode}: {total / 3600:.2f} h, killed at position 1: {first} of {sum(by_position.values())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
