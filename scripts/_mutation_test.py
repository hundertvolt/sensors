#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Cosmic Ray's test command (scripts/_mutation_run.sh): finds the active mutant in `git diff -U0`, runs the test files
whose recorded coverage holds its line in the learned order, stops at the first failure, and keeps the kill counts.
Exit 0 survived (or untested), 1 killed, 3 a runner error, which the report counts as neither."""

# Every input comes from the launcher's environment: MUTATION_HOME (the map and state, in the main tree's build/mutation/),
# MUTATION_MICROPYTHON (the Unix port), TEST_TWIN_HOST (this worker's loopback address). The cwd is the worker's tree.

import ast
import contextlib
import fcntl
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

MUTATED_SCOPES = ("src", "buildgen")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@", re.MULTILINE)
_EXIT_SURVIVED, _EXIT_KILLED, _EXIT_ERROR = 0, 1, 3
# @tunable mutation.timeout_factor = 3
TIMEOUT_FACTOR = 3
# @tunable mutation.timeout_floor_s = 10
TIMEOUT_FLOOR_S = 10
# @tunable mutation.kill_after_s = 10
_KILL_AFTER_S = 10
_GIT = shutil.which("git") or "git"
_TAIL_LINES = 25


class RunnerError(RuntimeError):
    """The runner itself could not decide; never a verdict on the mutant."""


def _command(job: dict[str, object], micropython: str, micropypath: str) -> tuple[list[str], dict[str, str]]:
    env = dict(os.environ)
    env.pop("TEST_DEVICE", None)
    if job["kind"] == "pytest":
        return [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", str(job["file"])], env
    env.update({"MICROPYPATH": micropypath, "MICROTEST_FAIL_FAST": "1", "TZ": "UTC"})
    if job.get("device"):
        env["TEST_DEVICE"] = str(job["device"])
    return [micropython, "-X", "heapsize=16M", str(job["file"])], env


def _finish(home: Path, record: dict[str, object], code: int, killer: str = "", ran: list[str] | None = None) -> int:
    # Kill counts, the function's last killer and one log line per mutant, all under the state lock.
    with locked_state(home) as state:
        for tag in ran or []:
            state["runs"][tag] = int(str(state["runs"].get(tag, 0))) + 1
        if killer:
            state["kills"][killer] = int(str(state["kills"].get(killer, 0))) + 1
            state["last_killer"][f"{record['module']}::{record['function']}"] = killer
        with Path(os.environ.get("MUTATION_LOG") or home / "mutants.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps({**record, "worker": str(Path.cwd()), "at": time.time()}) + "\n")
    return code


def _refresh_generated(cwd: Path) -> str:
    # The worker's build/generated_src/ and build/portable_src/ follow the mutated file; a mutant the build refuses fails here.
    result = subprocess.run([sys.executable, "scripts/_generate_sensortask_modules.py", "--if-stale"], cwd=cwd, capture_output=True, text=True, check=False)
    return "pass" if result.returncode == 0 else "fail"


def active_mutant(cwd: Path) -> tuple[str, int, str]:
    # (module path, original line, the mutated line's text) from the one changed file in the mutated scopes.
    diff = subprocess.run([_GIT, "diff", "-U0", "--no-color", "--", *MUTATED_SCOPES], cwd=cwd, capture_output=True, text=True, check=True).stdout
    files = re.findall(r"^\+\+\+ b/(.+)$", diff, re.MULTILINE)
    hunks = _HUNK.findall(diff)
    if len(files) != 1 or not hunks:
        message = f"expected one mutated file with a hunk, found files {files} and {len(hunks)} hunk(s)"
        raise RunnerError(message)
    added = [line[1:].strip() for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")]
    removed = [line[1:] for line in diff.splitlines() if line.startswith("-") and not line.startswith("---")]
    # The rewrite can take a blank line along (a removed decorator): the first non-blank removed line is the mutant's.
    skip = next((i for i, text in enumerate(removed) if text.strip()), 0)
    return files[0], int(hunks[0][0]) + skip, " / ".join(added)


def function_at(source: str, line: int) -> str:
    # The innermost def or class around `line`, dotted ("Class.method"); "<module>" outside any.
    best: list[str] = []

    def visit(node: ast.AST, stack: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            inner = stack
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                end = child.end_lineno or child.lineno
                first = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                if first <= line <= end:
                    inner = [*stack, child.name]
                    if len(inner) > len(best):
                        best[:] = inner
                else:
                    continue
            visit(child, inner)

    visit(ast.parse(source), [])
    return ".".join(best) or "<module>"


@contextlib.contextmanager
def locked_state(home: Path) -> Iterator[dict[str, dict[str, object]]]:
    # The one shared state file, read and written under an exclusive lock: every worker updates it.
    with (home / "state.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = home / "state.json"
        state = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        for key in ("runs", "kills", "last_killer"):
            state.setdefault(key, {})
        yield state
        tmp = path.with_name("state.json.tmp")
        tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(path)


def main() -> int:
    cwd, home = Path.cwd(), Path(os.environ["MUTATION_HOME"])
    try:
        module, line, mutated = active_mutant(cwd)
        original = subprocess.run([_GIT, "show", f":{module}"], cwd=cwd, capture_output=True, text=True, check=True).stdout
        function = function_at(original, line)
    except (RunnerError, subprocess.CalledProcessError, SyntaxError, OSError) as e:
        print(f"RUNNER-ERROR {e}")
        return _EXIT_ERROR
    mapping = json.loads((home / "map.json").read_text(encoding="utf-8"))
    jobs: dict[str, dict[str, object]] = mapping["jobs"]
    covered = mapping["lines"].get(module, {})
    # A line with no trace of its own (a MicroPython const(), an annotation, a def's later lines) acts only through
    # import and compilation: every file using the module is its candidate.
    usable = list(covered.get(str(line), []) or sorted({t for tags in covered.values() for t in tags}))
    candidates = [tag for tag in usable if tag in jobs and not jobs[tag].get("broken")]
    key = f"{module}::{function}"
    record: dict[str, object] = {"module": module, "line": line, "function": function, "mutated": mutated, "candidates": len(candidates), "untraced": str(line) not in covered}
    if not candidates:
        record["verdict"] = "untested"
        print(f"UNTESTED {module}:{line} {function}")
        return _finish(home, record, _EXIT_SURVIVED)
    with locked_state(home) as state:
        order = ordered(candidates, jobs, state, key)
    record["order"] = order
    if _refresh_generated(cwd) == "fail":
        record.update(verdict="killed", killer="<build>", position=0, results=[])
        print(f"KILLED-BY <build> {module}:{line} {function}")
        return _finish(home, record, _EXIT_KILLED)
    # MUTATION_RECORD_ALL=1 runs every candidate past the first failure, the kill matrix an order replay reads.
    record_all, results, first = os.environ.get("MUTATION_RECORD_ALL") == "1", [], 0
    flaky: list[list[str]] = []
    for position, tag in enumerate(order, start=1):
        outcome, seconds, tail = run_job(jobs[tag], cwd, os.environ["MUTATION_MICROPYTHON"], mapping["micropypath"])
        if outcome != "pass" and not first:
            # A kill counts only when the file fails again: one that passes its rerun was red without the mutant.
            again, rerun_s, _ = run_job(jobs[tag], cwd, os.environ["MUTATION_MICROPYTHON"], mapping["micropypath"])
            seconds += rerun_s
            if again == "pass":
                outcome = "flaky"
                flaky.append([tag, tail])
                record["flaky"] = flaky
            else:
                record["kill_output"] = tail
        results.append([tag, outcome, round(seconds, 3)])
        first = first or (position if outcome in {"fail", "timeout"} else 0)
        if first and not record_all:
            break
    if first:
        killer = order[first - 1]
        record.update(verdict="killed", killer=killer, position=first, results=results)
        print(f"KILLED-BY {killer} ({results[first - 1][1]}) at {first}/{len(order)} {module}:{line} {function}")
        return _finish(home, record, _EXIT_KILLED, killer=killer, ran=order[:first])
    record.update(verdict="survived", results=results)
    print(f"SURVIVED {len(order)} file(s) {module}:{line} {function}: {mutated}")
    return _finish(home, record, _EXIT_SURVIVED, ran=order)


def ordered(candidates: list[str], jobs: dict[str, dict[str, object]], state: dict[str, dict[str, object]], function_key: str, mode: str = "owner") -> list[str]:
    # The owner's order: log-scale runtime quartiles, fastest first, the highest kill rate first within each, and the
    # function's last killer before all. "ratio" orders by runtime over kill rate instead (the replay's comparison).
    seconds = {tag: max(float(str(jobs[tag]["seconds"])), 0.01) for tag in jobs}
    low, high = math.log(min(seconds.values())), math.log(max(seconds.values()))
    runs, kills = state.get("runs", {}), state.get("kills", {})

    def rate(tag: str) -> float:
        done = int(str(runs.get(tag, 0)))
        return int(str(kills.get(tag, 0))) / done if done else 0.0

    def quartile(tag: str) -> int:
        return 0 if high <= low else min(3, int(4 * (math.log(seconds[tag]) - low) / (high - low)))

    result = sorted(candidates, key=lambda tag: (seconds[tag] / max(rate(tag), 1e-3), tag)) if mode == "ratio" else sorted(candidates, key=lambda tag: (quartile(tag), -rate(tag), seconds[tag], tag))
    last = state.get("last_killer", {}).get(function_key)
    if isinstance(last, str) and last in result:
        result.remove(last)
        result.insert(0, last)
    return result


def run_job(job: dict[str, object], cwd: Path, micropython: str, micropypath: str) -> tuple[str, float, str]:
    # ("pass" | "fail" | "timeout", seconds, the output's last lines): SIGINT at the timeout, as scripts/test.sh sends
    # it, SIGKILL after that. The output goes to a file, never a pipe a chatty test could fill.
    argv, env = _command(job, micropython, micropypath)
    timeout = max(TIMEOUT_FLOOR_S, TIMEOUT_FACTOR * float(str(job["seconds"])) + TIMEOUT_FLOOR_S)
    start = time.monotonic()
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            outcome = "pass" if proc.wait(timeout=timeout) == 0 else "fail"
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGINT)
            try:
                proc.wait(timeout=_KILL_AFTER_S)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            outcome = "timeout"
        out.seek(0)
        tail = "\n".join(out.read().decode("utf-8", "replace").splitlines()[-_TAIL_LINES:])
    return outcome, time.monotonic() - start, tail


if __name__ == "__main__":
    raise SystemExit(main())
