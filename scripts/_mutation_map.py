#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Builds build/mutation/map.json for scripts/_mutation_test.py: each unit job's wall time and covered src/ lines
(tests/_coverage_runner.py under build-settrace), and each tests_scripts/ file's time and covered buildgen/ lines
(coverage.py, a context per test). Run after scripts/test.sh, whose generated inputs it uses."""

# Usage: _mutation_map.py [--jobs N] [--skip-unit] [--skip-pytest]; holds port 53 as scripts/test.sh does, each running
# unit job on a loopback address of its own (TEST_TWIN_HOST), so it never runs beside another suite.

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from coverage.numbits import numbits_to_nums

sys.path.append(str(Path(__file__).resolve().parent.parent))
from scripts._port_lock import PortHeldError, port_lock

REPO_ROOT = Path(__file__).resolve().parent.parent
HOME = REPO_ROOT / "build" / "mutation"
# @tunable mutation.map_timeout_s = 600
MAP_TIMEOUT_S = 600
_BASH = shutil.which("bash") or "/bin/bash"


def _run_unit(file: str, device: str, binary: str, host: str, out: Path | None) -> tuple[float, int]:
    env = {k: v for k, v in os.environ.items() if k not in {"TEST_DEVICE", "TEST_TWIN_HOST"}}
    env.update({"MICROPYPATH": _shell("source scripts/_unix_port.sh && micropypath unit"), "TEST_TWIN_HOST": host, "TZ": "UTC"})
    if device:
        env["TEST_DEVICE"] = device
    runner = ["tests/_coverage_runner.py", file, str(out)] if out else [file]
    start = time.monotonic()
    try:
        code = subprocess.run([binary, "-X", "heapsize=16M", *runner], cwd=REPO_ROOT, env=env, capture_output=True, check=False, timeout=MAP_TIMEOUT_S).returncode
    except subprocess.TimeoutExpired:
        code = 124
    return time.monotonic() - start, code


def _shell(command: str) -> str:
    return subprocess.run([_BASH, "-c", command], cwd=REPO_ROOT, capture_output=True, text=True, check=True).stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--skip-unit", action="store_true")
    parser.add_argument("--skip-pytest", action="store_true")
    args = parser.parse_args()
    HOME.mkdir(parents=True, exist_ok=True)
    path = HOME / "map.json"
    mapping = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"jobs": {}, "lines": {}}
    mapping["micropypath"] = _shell("source scripts/_unix_port.sh && micropypath unit")
    failed: list[str] = []
    try:
        with port_lock(53, "scripts/_mutation_map.py"):
            parts = ([] if args.skip_unit else [map_unit(args.jobs)]) + ([] if args.skip_pytest else [map_pytest()])
    except PortHeldError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    for jobs, lines, bad in parts:
        kind = next(iter(jobs.values()))["kind"] if jobs else ""
        mapping["jobs"] = {t: j for t, j in mapping["jobs"].items() if j["kind"] != kind} | jobs
        prefix = "src/" if kind == "unit" else "buildgen/"
        mapping["lines"] = {m: v for m, v in mapping["lines"].items() if not m.startswith(prefix)} | lines
        failed += bad
    path.write_text(json.dumps(mapping, indent=1, sort_keys=True), encoding="utf-8")
    print(f"map: {len(mapping['jobs'])} jobs, {sum(len(v) for v in mapping['lines'].values())} covered lines in {len(mapping['lines'])} modules -> {path}")
    for item in failed:
        print(f"FAILED while mapping: {item}")
    return 1 if failed else 0


def map_pytest() -> tuple[dict[str, dict[str, object]], dict[str, dict[str, list[str]]], list[str]]:
    # One coverage.py run of the whole tier with a context per test function; the durations give each file's time.
    work = Path(tempfile.mkdtemp(prefix="mutation_map_py_"))
    rc = work / "coveragerc"
    rc.write_text("[run]\nsource = buildgen\ndynamic_context = test_function\nrelative_files = true\n", encoding="utf-8")
    data, durations = work / ".coverage", work / "durations.txt"
    argv = [sys.executable, "-m", "coverage", "run", f"--rcfile={rc}", f"--data-file={data}", "-m", "pytest", "tests_scripts", "-q", "-p", "no:cacheprovider", "--durations=0", "--durations-min=0"]
    env = {**os.environ, "PYTHONPATH": "scripts"}
    with durations.open("w", encoding="utf-8") as out:
        code = subprocess.run(argv, cwd=REPO_ROOT, env=env, stdout=out, stderr=subprocess.STDOUT, check=False).returncode
    per_file: dict[str, float] = defaultdict(float)
    for match in re.finditer(r"^([\d.]+)s (?:setup|call|teardown)\s+(tests_scripts/[^:\s]+\.py)", durations.read_text(encoding="utf-8"), re.MULTILINE):
        per_file[match.group(2)] += float(match.group(1))
    # A file failing with no mutant (this host's own reds) would kill every mutant: kept, but never a candidate.
    broken = set(re.findall(r"^(?:FAILED|ERROR) (tests_scripts/[^:\s]+\.py)", durations.read_text(encoding="utf-8"), re.MULTILINE))
    jobs = {f: {"kind": "pytest", "file": f, "device": "", "seconds": round(s + 1.0, 3), "broken": f in broken} for f, s in per_file.items()}
    lines: defaultdict[str, defaultdict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    db = sqlite3.connect(data)
    query = "SELECT file.path, context.context, line_bits.numbits FROM line_bits JOIN file ON file.id = line_bits.file_id JOIN context ON context.id = line_bits.context_id"
    imported: defaultdict[str, set[int]] = defaultdict(set)
    for path, context, numbits in db.execute(query):
        test_file = "tests_scripts/" + context.split(".")[0] + ".py" if context else ""
        if str(path).startswith("buildgen/") and not context:
            imported[path].update(numbits_to_nums(numbits))
        elif test_file in jobs and str(path).startswith("buildgen/"):
            for number in numbits_to_nums(numbits):
                if test_file not in lines[path][str(number)]:
                    lines[path][str(number)].append(test_file)
    db.close()
    # A line run only at import (a def, a module constant) has no test context: every file using the module ran it.
    for path, numbers in imported.items():
        users = sorted({tag for tags in lines[path].values() for tag in tags})
        for number in numbers:
            lines[path][str(number)] = sorted({*lines[path][str(number)], *users})
    shutil.rmtree(work)
    return jobs, {m: dict(v) for m, v in lines.items()}, ([] if code == 0 else [f"tests_scripts/ (exit {code})"])


def map_unit(workers: int) -> tuple[dict[str, dict[str, object]], dict[str, dict[str, list[str]]], list[str]]:
    standard = _shell("source scripts/_unix_port.sh && unix_port_check standard && unix_port_bin standard")
    settrace = _shell("source scripts/_unix_port.sh && unix_port_check settrace && unix_port_bin settrace")
    jobs: dict[str, dict[str, object]] = {}
    lines: defaultdict[str, defaultdict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    failed: list[str] = []
    raw = Path(tempfile.mkdtemp(prefix="mutation_map_"))
    pending = unit_jobs()
    hosts = [f"127.0.0.{101 + i}" for i in range(workers)]

    def one(index: int) -> None:
        host = hosts[index % workers]
        for file, device in pending[index::workers]:
            tag = tag_of(file, device)
            seconds, code = _run_unit(file, device, standard, host, None)
            dump = raw / (re.sub(r"[^A-Za-z0-9_.-]", "_", tag) + ".json")
            _, traced = _run_unit(file, device, settrace, host, dump)
            jobs[tag] = {"kind": "unit", "file": file, "device": device, "seconds": round(seconds, 3)}
            jobs[tag]["broken"] = bool(code)
            if code or traced:
                failed.append(f"{tag} (plain {code}, traced {traced})")
            hits = json.loads(dump.read_text(encoding="utf-8")) if dump.is_file() else {}
            for module, numbers in hits.items():
                if module.startswith("src/"):
                    for number in numbers:
                        lines[module][str(number)].append(tag)

    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(one, range(workers)))
    shutil.rmtree(raw)
    return jobs, {m: dict(v) for m, v in lines.items()}, failed


def tag_of(file: str, device: str) -> str:
    return f"{file}[{device}]" if device else file


def unit_jobs() -> list[tuple[str, str]]:
    # (file, device) per job as scripts/test.sh dispatches them: a PER_DEVICE file once per distinct device.
    devices = _shell("source scripts/_devices.sh && distinct_devices").split()
    jobs: list[tuple[str, str]] = []
    for path in sorted((REPO_ROOT / "tests").glob("test_*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        per_device = "PER_DEVICE = True" in path.read_text(encoding="utf-8").splitlines()
        jobs.extend((rel, device) for device in devices) if per_device else jobs.append((rel, ""))
    return jobs


if __name__ == "__main__":
    raise SystemExit(main())
