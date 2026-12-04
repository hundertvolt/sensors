"""Tests for buildgen.defaults: AST-discovering a driver's `_Default<Field>` classes
(SPECIFICATION.md Part L.6.2) - the wiring-defaults mechanism's own schema-by-construction.
Covers the three real default providers already in src/ plus every malformed shape."""

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from buildgen.defaults import DefaultParam, default_class_defines_attr, default_class_name, default_init_params, find_default_class
from buildgen.errors import BuildError


@pytest.fixture
def src_dir(repo_root: Path) -> Path:
    return repo_root / "src"


@pytest.mark.parametrize(
    ("toml_field", "expected_class"),
    [
        ("temperature_source", "_DefaultTemperatureSource"),
        ("humidity_source", "_DefaultHumiditySource"),
        ("signal_sink", "_DefaultSignalSink"),
    ],
)
def test_default_class_name(toml_field: str, expected_class: str) -> None:
    assert default_class_name(toml_field) == expected_class


def test_find_default_class_sgp40_temperature_source(src_dir: Path) -> None:
    class_node = find_default_class(src_dir / "asy_sgp40_driver.py", "fixture", "sgp40", "temperature_source")
    assert class_node is not None
    assert class_node.name == "_DefaultTemperatureSource"
    params = default_init_params(class_node)
    assert any(p.name == "temperature" and p.has_default for p in params)


def test_find_default_class_sgp40_humidity_source(src_dir: Path) -> None:
    class_node = find_default_class(src_dir / "asy_sgp40_driver.py", "fixture", "sgp40", "humidity_source")
    assert class_node is not None
    assert class_node.name == "_DefaultHumiditySource"
    params = default_init_params(class_node)
    assert any(p.name == "relative_humidity" and p.has_default for p in params)


def test_find_default_class_notification_signal_sink(src_dir: Path) -> None:
    class_node = find_default_class(src_dir / "asy_notification_service.py", "fixture", "notification", "signal_sink")
    assert class_node is not None
    assert class_node.name == "_DefaultSignalSink"
    assert default_class_defines_attr(class_node, "request_signal")
    assert not default_class_defines_attr(class_node, "not_a_real_method")


def test_find_default_class_not_declared_returns_none(src_dir: Path) -> None:
    # asy_scd30_driver.py has no _Default<Field> class for fram_target - it is not a defaultable
    # field; only the two required=True wiring fields need this mechanism.
    assert find_default_class(src_dir / "asy_scd30_driver.py", "fixture", "scd30", "fram_target") is None


def test_default_init_params_required_and_optional(tmp_path: Path) -> None:
    path = tmp_path / "asy_fake_driver.py"
    path.write_text("class _DefaultFoo:\n    def __init__(self, required_one, optional_one=5):\n        pass\n", encoding="utf-8")
    class_node = find_default_class(path, "fixture", "fake", "foo")
    assert class_node is not None
    params = default_init_params(class_node)
    assert params[0].name == "required_one" and not params[0].has_default
    assert params[1].name == "optional_one" and params[1].has_default


def test_default_init_params_keyword_only_parameters_join_the_schema(tmp_path: Path) -> None:
    path = tmp_path / "asy_fake_driver.py"
    path.write_text("class _DefaultFoo:\n    def __init__(self, *, need, opt=1):\n        pass\n", encoding="utf-8")
    class_node = find_default_class(path, "fixture", "fake", "foo")
    assert class_node is not None
    assert default_init_params(class_node) == (DefaultParam("need", has_default=False), DefaultParam("opt", has_default=True))


def test_default_init_params_no_init_means_zero_params(tmp_path: Path) -> None:
    # A class with no explicit __init__ (e.g. _DefaultSignalSink) genuinely takes zero constructor
    # arguments - real, legal shape for {default = true} with no other keys at all.
    path = tmp_path / "asy_fake_driver.py"
    path.write_text("class _DefaultFoo:\n    pass\n", encoding="utf-8")
    class_node = find_default_class(path, "fixture", "fake", "foo")
    assert class_node is not None
    assert default_init_params(class_node) == ()


def test_find_default_class_syntax_error(tmp_path: Path) -> None:
    path = tmp_path / "asy_broken_driver.py"
    path.write_text("def f(:\n", encoding="utf-8")
    with pytest.raises(BuildError, match="syntax error") as raised:
        find_default_class(path, "fixture", "broken", "foo")
    assert raised.value.rule == "source.syntax-error"


def test_find_default_class_unreadable_file(tmp_path: Path) -> None:
    with pytest.raises(BuildError, match="cannot read") as raised:
        find_default_class(tmp_path / "asy_absent_driver.py", "fixture", "absent", "foo")
    assert raised.value.rule == "src.unreadable"


def test_find_default_class_reads_the_same_under_any_locale(repo_root: Path) -> None:
    # asy_sgp40_driver.py holds non-ASCII text; read under an ASCII locale with UTF-8 mode off, it must still parse.
    probe = (
        "import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; from buildgen.defaults import find_default_class; "
        "node = find_default_class(Path(sys.argv[1]) / 'src' / 'asy_sgp40_driver.py', 'fixture', 'sgp40', 'temperature_source'); print(node.name)"
    )
    env = {"PATH": os.environ.get("PATH", ""), "LC_ALL": "C", "LANG": "C"}
    done = subprocess.run([sys.executable, "-I", "-X", "utf8=0", "-c", probe, str(repo_root)], env=env, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "_DefaultTemperatureSource"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("class C:\n    def __init__(self, a, b, c=1): ...\n", (("a", False), ("b", False), ("c", True))),
        ("class C:\n    def __init__(self, a, b=1, c=2): ...\n", (("a", False), ("b", True), ("c", True))),
        ("class C:\n    def value(self): ...\n\n    def __init__(self, a=1): ...\n", (("a", True),)),
        ("class C:\n    def __call__(self, z): ...\n\n    def __init__(self, a=1): ...\n", (("a", True),)),
    ],
)
def test_default_init_params_reads_init_s_own_defaults(source: str, expected: "tuple[tuple[str, bool], ...]") -> None:
    (class_node,) = [n for n in ast.parse(source).body if isinstance(n, ast.ClassDef)]
    assert tuple((p.name, p.has_default) for p in default_init_params(class_node)) == expected
