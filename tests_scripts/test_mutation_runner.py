"""scripts/_mutation_test.py's pure parts and scripts/_mutation_allowlist.py's matching: the innermost function around a
line, the owner's test order (log-scale runtime quartiles, kill rate within each, the function's last killer first),
and an allowlist entry matched by its fields, never by a line number."""

from pathlib import Path
from types import ModuleType

import pytest
from _script_loader import load_script_module

REPO_ROOT = Path(__file__).resolve().parent.parent

_SOURCE = """\
X = 1


class Store:
    @property
    def value(self):
        def inner():
            return 2
        return inner()


async def fetch():
    return 3
"""


@pytest.fixture(scope="module")
def runner() -> ModuleType:
    return load_script_module(REPO_ROOT / "scripts" / "_mutation_test.py", "_mutation_test")


@pytest.fixture(scope="module")
def allowlist() -> ModuleType:
    return load_script_module(REPO_ROOT / "scripts" / "_mutation_allowlist.py", "_mutation_allowlist")


@pytest.mark.parametrize(("line", "expected"), [(1, "<module>"), (5, "Store.value"), (8, "Store.value.inner"), (9, "Store.value"), (13, "fetch")])
def test_function_at_names_the_innermost_definition(runner: ModuleType, line: int, expected: str) -> None:
    assert runner.function_at(_SOURCE, line) == expected


def _jobs(**seconds: float) -> dict[str, dict[str, object]]:
    return {tag: {"kind": "unit", "file": tag, "device": "", "seconds": value} for tag, value in seconds.items()}


def test_order_is_quartile_first_then_kill_rate(runner: ModuleType) -> None:
    # Log scale over 0.1-100 s: a and b share the fastest quartile, so b's higher kill rate goes first; c, d are slower.
    jobs = _jobs(a=0.1, b=0.2, c=10.0, d=100.0)
    state = {"runs": {"a": 10, "b": 10, "c": 10, "d": 10}, "kills": {"a": 1, "b": 5, "c": 9, "d": 9}, "last_killer": {}}
    assert runner.ordered(["d", "c", "b", "a"], jobs, state, "m::f") == ["b", "a", "c", "d"]


def test_the_functions_last_killer_goes_first(runner: ModuleType) -> None:
    jobs = _jobs(a=0.1, b=0.2, c=10.0)
    state = {"runs": {}, "kills": {}, "last_killer": {"m::f": "c", "m::g": "a"}}
    assert runner.ordered(["a", "b", "c"], jobs, state, "m::f") == ["c", "a", "b"]


def test_ratio_order_divides_runtime_by_kill_rate(runner: ModuleType) -> None:
    jobs = _jobs(a=1.0, b=4.0)
    state = {"runs": {"a": 10, "b": 10}, "kills": {"a": 1, "b": 8}, "last_killer": {}}
    assert runner.ordered(["a", "b"], jobs, state, "m::f", mode="ratio") == ["b", "a"]


def test_an_allowlist_entry_matches_by_fields(allowlist: ModuleType) -> None:
    entry = {"module": "src/x.py", "function": "Store.*", "operator": "core/NumberReplacer", "original": "TIMEOUT_MS = 1000", "mutated": "TIMEOUT_MS = 100?", "reason": "r"}
    fields = {"module": "src/x.py", "function": "Store.wait", "operator": "core/NumberReplacer", "original": "TIMEOUT_MS = 1000", "mutated": "TIMEOUT_MS = 1001"}
    assert allowlist.matches(entry, fields)
    assert not allowlist.matches(entry, {**fields, "mutated": "TIMEOUT_MS = 999"})


def test_an_allowlist_bracket_is_literal(allowlist: ModuleType) -> None:
    entry = {"module": "m", "function": "f", "operator": "o", "original": "x = a[0]", "mutated": "x = a[ -1]", "reason": "r"}
    assert allowlist.matches(entry, {"module": "m", "function": "f", "operator": "o", "original": "x = a[0]", "mutated": "x = a[ -1]"})
    assert not allowlist.matches(entry, {"module": "m", "function": "f", "operator": "o", "original": "x = a[0]", "mutated": "x = a -"})


def test_an_allowlist_entry_without_a_reason_is_refused(allowlist: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "allow.toml"
    path.write_text('[[equivalent]]\nmodule = "a"\nfunction = "b"\noperator = "c"\noriginal = "d"\nmutated = "e"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="reason"):
        allowlist.load(path)


def test_an_allowlist_before_pattern_pins_the_operand(allowlist: ModuleType, tmp_path: Path) -> None:
    # Two == on one line: only the one with type() on its left is the type-identity class.
    module = tmp_path / "m.py"
    module.write_text("ok = type(a) == int and b == c\n", encoding="utf-8")
    entry = {"module": "*", "function": "*", "operator": "core/ReplaceComparisonOperator_Eq_Is", "original": "*", "mutated": "*", "before": "*type(*)", "reason": "r"}
    first = allowlist.describe(module, "core/ReplaceComparisonOperator_Eq_Is", {}, 0, (1, 13), None)
    second = allowlist.describe(module, "core/ReplaceComparisonOperator_Eq_Is", {}, 1, (1, 26), None)
    assert (first["before"], second["before"]) == ("ok = type(a)", "ok = type(a) == int and b")
    assert allowlist.matches(entry, first)
    assert not allowlist.matches(entry, second)
