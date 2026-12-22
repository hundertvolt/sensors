"""Tests for buildgen.limits: the `# @limits <field> <min>..<max>` / `# @limits <field> in {a, b}`
comment tag - a TOML field's own unconditional domain. Walks the same accept/reject dimensions as
test_buildgen_wiring.py; see that file's own dimension index."""

import ast
from pathlib import Path

import pytest

from buildgen.errors import BuildError
from buildgen.limits import LimitField, parse_limits


@pytest.fixture
def src_dir(repo_root: Path) -> Path:
    return repo_root / "src"


def _parse(tmp_path: Path, source: str) -> "tuple[LimitField, ...]":
    path = tmp_path / "asy_x_driver.py"
    path.write_text(source, encoding="utf-8")
    return parse_limits(path, "fixture", "x")


def _parse_expecting(tmp_path: Path, source: str, match: str, rule: "str | None" = None) -> None:
    with pytest.raises(BuildError, match=match) as raised:
        _parse(tmp_path, source)
    if rule is not None:
        assert raised.value.rule == rule


# --- accept side: the full range x number-shape cross product -----------------------------------


@pytest.mark.parametrize(
    ("payload", "low", "high"),
    [
        ("1..3600", 1, 3600),
        ("0..0", 0, 0),  # min == max is an exact-value requirement
        ("-40..85", -40, 85),
        ("1..*", 1, None),  # unbounded above
        ("*..100", None, 100),  # unbounded below
        ("0.5..99.5", 0.5, 99.5),
        ("-0.25..0", -0.25, 0),
        ("1..2e3", 1, 2000.0),
        ("0x10..0xff", 16, 255),
        ("1_000..2_000", 1000, 2000),
    ],
)
def test_parse_limits_accepts_every_range_shape(tmp_path: Path, payload: str, low: object, high: object) -> None:
    (field,) = _parse(tmp_path, f"# @limits trigger_s {payload}\n")
    assert (field.toml_field, field.choices, field.min, field.max) == ("trigger_s", None, low, high)


@pytest.mark.parametrize("field", ["trigger_s", "x", "_leading_underscore", "with9digits", "max_size"])
def test_parse_limits_accepts_every_name_shape(tmp_path: Path, field: str) -> None:
    assert _parse(tmp_path, f"# @limits {field} 1..3600\n") == (LimitField(field, None, 1, 3600),)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ("in {0x76, 0x77}", {0x76, 0x77}),
        ("in {0x76,0x77}", {0x76, 0x77}),  # no space after the comma
        ("in {1}", {1}),  # a single legal value
        ("in { 1 , 2 , 3 }", {1, 2, 3}),  # generous inner spacing
        ("in {1, 1, 2}", {1, 2}),  # a repeated value collapses rather than erroring
        ("in {-5, 0, 5}", {-5, 0, 5}),
    ],
)
def test_parse_limits_accepts_every_choice_set_shape(tmp_path: Path, payload: str, expected: "set[int]") -> None:
    (field,) = _parse(tmp_path, f"# @limits address {payload}\n")
    assert (field.toml_field, field.choices, field.min, field.max) == ("address", frozenset(expected), None, None)


@pytest.mark.parametrize(
    "source",
    [
        "#@limits trigger_s 1..3600\n",
        "## @limits trigger_s 1..3600\n",
        "#   @limits   trigger_s   1..3600\n",
        "#\t@limits\ttrigger_s\t1..3600\n",
        "X = 1  # @limits trigger_s 1..3600\n",
        "_SCHEMA = (\n    # @limits trigger_s 1..3600\n)\n",
    ],
)
def test_parse_limits_accepts_every_legal_spacing_and_placement(tmp_path: Path, source: str) -> None:
    (field,) = _parse(tmp_path, source)
    assert (field.min, field.max) == (1, 3600)


# --- multiplicity -------------------------------------------------------------------------------


def test_parse_limits_no_tags_is_not_an_error(tmp_path: Path) -> None:
    assert _parse(tmp_path, "X = 1\n") == ()


def test_parse_limits_several_tags_keep_source_order(tmp_path: Path) -> None:
    fields = _parse(tmp_path, "# @limits address in {1, 2}\n# @limits trigger_s 1..3600\n")
    assert [f.toml_field for f in fields] == ["address", "trigger_s"]


def test_parse_limits_duplicate_field_rejected(tmp_path: Path) -> None:
    # One domain per field: two tags would silently let the second win.
    _parse_expecting(tmp_path, "# @limits trigger_s 1..10\n# @limits trigger_s 1..3600\n", "two @limits tags for 'trigger_s'", "tag.duplicate-field")


# --- reject side: wording -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "match"),
    [
        ("# @limts trigger_s 1..3600\n", "misspelled @limits tag"),  # deletion
        ("# @limiits trigger_s 1..3600\n", "misspelled @limits tag"),  # insertion
        ("# @limats trigger_s 1..3600\n", "misspelled @limits tag"),  # substitution
        ("# @limtis trigger_s 1..3600\n", "misspelled @limits tag"),  # transposition
        ("# @LIMITS trigger_s 1..3600\n", "malformed @limits tag"),  # mis-cased
        ("# limits trigger_s 1..3600\n", "leading '@' missing"),  # sigil dropped
    ],
)
def test_parse_limits_rejects_each_wording_mistake(tmp_path: Path, source: str, match: str) -> None:
    _parse_expecting(tmp_path, source, match)


def test_parse_limits_leaves_a_word_outside_the_typo_boundary_alone(tmp_path: Path) -> None:
    # "limitless" is three edits from "limits" - past tolerance, so prose, not an attempt.
    assert _parse(tmp_path, "# @limitless trigger_s 1..3600\n") == ()


# --- reject side: format, each element wrong then dropped ---------------------------------------


@pytest.mark.parametrize(
    ("source", "match", "rule"),
    [
        ("# @limits trigger_s\n", "malformed @limits tag", "tag.malformed"),  # the whole domain dropped
        ("# @limits trigger_s 1..\n", "missing one of its bounds", "limits.missing-bound"),  # max dropped
        ("# @limits trigger_s ..3600\n", "missing one of its bounds", "limits.missing-bound"),  # min dropped
        ("# @limits trigger_s 1.3600\n", "malformed @limits tag", "tag.malformed"),  # the ".." itself dropped
        ("# @limits trigger_s *..*\n", "checks nothing", "limits.checks-nothing"),  # both bounds unbounded
        ("# @limits trigger_s 3600..1\n", "inverted", "limits.inverted-range"),  # bounds swapped
        ("# @limits trigger_s x..3600\n", "min 'x' is not a number", "tag.not-a-number"),
        ("# @limits trigger_s 1..x\n", "max 'x' is not a number", "tag.not-a-number"),
        ("# @limits address in {}\n", "empty choice set", "limits.empty-choice-set"),  # the values dropped
        ("# @limits address in {0x76\n", "is neither a range", "limits.payload-shape"),  # the closing brace dropped
        ("# @limits address in 0x76, 0x77}\n", "is neither a range", "limits.payload-shape"),  # the opening brace dropped
        ("# @limits address in {1.5}\n", "must be an int, not a float", "limits.choice-not-int"),
        ("# @limits address in {x}\n", "choice 'x' is not a number", "tag.not-a-number"),
    ],
)
def test_parse_limits_rejects_each_payload_mistake(tmp_path: Path, source: str, match: str, rule: str) -> None:
    _parse_expecting(tmp_path, source, match, rule)


@pytest.mark.parametrize(
    ("source", "match", "rule"),
    [
        ("# @limits trigger_s 1..2..3\n", "is neither a range", "limits.payload-shape"),
        ("# @limits trigger_s (1)..5\n", "min '\\(1\\)' is not a number", "tag.not-a-number"),
        ("# @limits trigger_s 1..(5)\n", "max '\\(5\\)' is not a number", "tag.not-a-number"),
    ],
)
def test_parse_limits_rejects_three_bounds_and_a_bound_sorting_before_the_star(tmp_path: Path, source: str, match: str, rule: str) -> None:
    _parse_expecting(tmp_path, source, match, rule)


@pytest.mark.parametrize("payload", ["nan..1", "1..inf", "-inf..0", "0..infinity", "in {nan}"])
def test_parse_limits_rejects_a_non_finite_number(tmp_path: Path, payload: str) -> None:
    # float() reads all of these, and every range comparison with one is silently false or true.
    with pytest.raises(BuildError, match="is not a finite number") as raised:
        _parse(tmp_path, f"# @limits trigger_s {payload}\n")
    assert (raised.value.rule, raised.value.fix) == ("tag.non-finite-number", "write a finite number")


def test_parse_limits_rejects_a_dropped_field_name(tmp_path: Path) -> None:
    # Only the domain left: it parses as field="1", payload="" - no domain at all.
    _parse_expecting(tmp_path, "# @limits 1..3600\n", "malformed @limits tag")


def test_parse_limits_bare_tag_name_with_no_payload_at_all_is_prose(tmp_path: Path) -> None:
    # Consistent with @requires/@wiring: the tag name alone carries nothing to tell an abandoned
    # tag from prose naming the mechanism.
    assert _parse(tmp_path, "# @limits\n") == ()


# --- reject side: location ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "class Foo:\n    # @limits trigger_s 1..3600\n    X = 1\n",
        "def f():\n    # @limits trigger_s 1..3600\n    pass\n",
    ],
)
def test_parse_limits_rejects_locations_inside_a_body(tmp_path: Path, source: str) -> None:
    _parse_expecting(tmp_path, source, "module level", "tag.not-module-level")


# --- false positives ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "# limits are checked elsewhere in this file\n",
        "# @limits are described in the matrix doc, section 5.2\n",
        'X = "# @limits trigger_s 1..3600"\n',
        '"""Doc.\n# @limits trigger_s 1..3600\n"""\nX = 1\n',
    ],
)
def test_parse_limits_leaves_non_tags_alone(tmp_path: Path, source: str) -> None:
    assert _parse(tmp_path, source) == ()


# --- the real declarations in src/ --------------------------------------------------------------


def test_parse_limits_real_bmp3xx_driver(src_dir: Path) -> None:
    assert parse_limits(src_dir / "asy_bmp3xx_driver.py", "fixture", "bmp3xx") == (
        LimitField("address", frozenset({0x76, 0x77}), None, None),
        LimitField("trigger_s", None, 1, 3600),
    )


def test_parse_limits_real_isl29125_driver(src_dir: Path) -> None:
    # No "address" limit, unlike bmp3xx - 0x44 is hard-wired with no address-select pin at all, so
    # this driver has no TOML-configurable address field for a @limits tag to describe.
    assert parse_limits(src_dir / "asy_isl29125_driver.py", "fixture", "isl29125") == (LimitField("trigger_s", None, 1, 3600),)


def test_parse_limits_real_scd30_driver(src_dir: Path) -> None:
    # 1 s up to the chip's longest measurement interval (Interface Description 1.4.3): the stuck-pin fallback's bounds.
    assert parse_limits(src_dir / "asy_scd30_driver.py", "fixture", "scd30") == (LimitField("trigger_s", None, 1, 1800),)


def _init_defaults(path: Path) -> "dict[str, list[ast.expr]]":
    # Each parameter's default expressions over every __init__ a module defines, by parameter name.
    defaults: dict[str, list[ast.expr]] = {}
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.FunctionDef) and node.name == "__init__":
            positional = node.args.posonlyargs + node.args.args
            pairs = list(zip(positional[len(positional) - len(node.args.defaults) :], node.args.defaults, strict=True))
            pairs += [(arg, default) for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True) if default is not None]
            for arg, default in pairs:
                defaults.setdefault(arg.arg, []).append(default)
    return defaults


def test_every_limited_field_defaults_inside_its_own_domain(src_dir: Path) -> None:
    # TOML has no null: a device leaving a limited field out renders no keyword, so the constructor default stands in.
    checked = []
    for path in sorted(src_dir.glob("*.py")):
        for limit in parse_limits(path, "fixture", "x"):
            defaults = _init_defaults(path).get(limit.toml_field, [])
            assert defaults, f"{path.name}: no __init__ defaults the limited field {limit.toml_field}"
            for expr in defaults:
                value = ast.literal_eval(expr)
                in_range = (limit.min is None or value >= limit.min) and (limit.max is None or value <= limit.max)
                assert value in limit.choices if limit.choices is not None else in_range, f"{path.name}: {limit.toml_field} defaults to {value!r}, outside its @limits domain"
                checked.append((path.name, limit.toml_field))
    assert {name for name, _field in checked} == {"asy_bmp3xx_driver.py", "asy_fram_manager.py", "asy_isl29125_driver.py", "asy_scd30_driver.py"}


def _known_fram_sizes(driver: Path) -> "frozenset[int]":
    # _KNOWN_PRODUCT_IDS' keys, read without importing the MicroPython-only driver.
    for node in ast.walk(ast.parse(driver.read_text(encoding="utf-8"))):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "_KNOWN_PRODUCT_IDS":
            assert isinstance(node.value, ast.Dict)
            return frozenset(ast.literal_eval(key) for key in node.value.keys if key is not None)
    raise AssertionError(f"{driver.name} declares no _KNOWN_PRODUCT_IDS")


def test_fram_max_size_limits_match_the_known_product_ids(src_dir: Path) -> None:
    # The build-time set and the boot-time RDID table are two copies of one fact; a size in one only builds-then-fails.
    (limit,) = parse_limits(src_dir / "asy_fram_manager.py", "fixture", "fram")
    assert limit.toml_field == "max_size"
    assert limit.choices == _known_fram_sizes(src_dir / "asy_fram_driver.py")


def test_no_other_src_module_declares_an_unnoticed_limits_tag(src_dir: Path) -> None:
    tagged = {p.name for p in sorted(src_dir.glob("*.py")) if parse_limits(p, "fixture", "x")}
    assert tagged == {"asy_bmp3xx_driver.py", "asy_fram_manager.py", "asy_isl29125_driver.py", "asy_scd30_driver.py"}
