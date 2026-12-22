"""Tests for buildgen.web_tag: the `# @web <Field> key=value ...` / `# @web-group key=value ...`
comment-tag parsers (SPECIFICATION.md Part L.5's build-tooling quality bar - the same bar
test_buildgen_requires_tag.py already covers for `@requires`, mirrored here for the newer family)."""

# SPECIFICATION.md Part L.5 names this file's own matrix dimensions, from field name and
# key=value shape through location, multiplicity, the web-group family's extra keys, near-miss
# handling, and the real-driver pass over every tagged src/ file.

from pathlib import Path

import pytest

from buildgen.errors import BuildError
from buildgen.web_tag import WebFieldTag, WebGroupTag, check_ignored_when_set, parse_web_group_tags, parse_web_tags, resolution_decimals


@pytest.fixture
def src_dir(repo_root: Path) -> Path:
    return repo_root / "src"


def _parse(tmp_path: Path, source: str) -> "tuple[WebFieldTag, ...]":
    path = tmp_path / "asy_x_driver.py"
    path.write_text(source, encoding="utf-8")
    return parse_web_tags(path, "fixture", "x")


def _parse_group(tmp_path: Path, source: str) -> "tuple[WebGroupTag, ...]":
    path = tmp_path / "asy_x_driver.py"
    path.write_text(source, encoding="utf-8")
    return parse_web_group_tags(path, "fixture", "x")


def _parse_expecting(tmp_path: Path, source: str, match: str, rule: str) -> None:
    with pytest.raises(BuildError, match=match) as raised:
        _parse(tmp_path, source)
    assert raised.value.rule == rule


def _parse_group_expecting(tmp_path: Path, source: str, match: str, rule: str) -> None:
    with pytest.raises(BuildError, match=match) as raised:
        _parse_group(tmp_path, source)
    assert raised.value.rule == rule


def test_junk_glued_to_the_field_name_is_unparseable(tmp_path: Path) -> None:
    _parse_expecting(tmp_path, '# @web X;section=sensors submitGroup=self label="L"\n', "unparseable content starting at ';section", "web.malformed-pairs")


@pytest.mark.parametrize("kind", ["string", "toggle"])
def test_a_path_on_a_kind_sorting_after_readonly_fails_too(tmp_path: Path, kind: str) -> None:
    _parse_expecting(tmp_path, f'# @web X section=sensors submitGroup=self kind={kind} label="L" path="RGB.R"\n', "has path= but is not kind=readonly", "web.key-needs-readonly")


# ---------------------------------------------------------------------------
# D1 x D2: field name shapes, key=value shapes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["AmbPres", "r", "pin0", "_reserved", "ResetVOC"])
def test_parse_web_tags_field_name_shapes(tmp_path: Path, field: str) -> None:
    (tag,) = _parse(tmp_path, f'# @web {field} section=sensors submitGroup=self label="Label"\n')
    assert tag.field_name == field


def test_parse_web_tags_quoted_and_bareword_values(tmp_path: Path) -> None:
    (tag,) = _parse(tmp_path, '# @web X section=sensors submitGroup=self label="A Label" unit=ppm description="Some text."\n')
    assert (tag.section, tag.submit_group, tag.label, tag.unit, tag.description) == ("sensors", "self", "A Label", "ppm", "Some text.")


def test_parse_web_tags_bareword_kind_and_flags(tmp_path: Path) -> None:
    (tag,) = _parse(tmp_path, '# @web X section=sensors submitGroup=self label="L" kind=toggle mask=true dispatch=true onLabel="On" offLabel="Off"\n')
    assert (tag.kind, tag.mask, tag.dispatch, tag.on_label, tag.off_label) == ("toggle", True, True, "On", "Off")


@pytest.mark.parametrize("raw", ["true", "false", "42"])
def test_parse_web_tags_retired_default_value_rejected(tmp_path: Path, raw: str) -> None:
    # Retired: a toggle whose state the GET cannot report shows unset rather than a stand-in value.
    _parse_expecting(tmp_path, f'# @web X section=sensors submitGroup=self label="L" defaultValue={raw}\n', r"unknown key\(s\) \['defaultValue'\]", "web.unknown-key")


def test_parse_web_tags_hidden_alone_keeps_a_schema_field_off_the_page(tmp_path: Path) -> None:
    (tag,) = _parse(tmp_path, '# @web PauseTime hidden="validation record only"\n')
    assert (tag.field_name, tag.hidden) == ("PauseTime", "validation record only")
    assert (tag.section, tag.submit_group, tag.label) == ("", "", "")


@pytest.mark.parametrize(
    ("source", "match", "rule"),
    [
        ('# @web X hidden="why" label="L"\n', "hidden= stands alone", "web.hidden-not-alone"),
        ('# @web X section=sensors submitGroup=self label="L" hidden="why"\n', "hidden= stands alone", "web.hidden-not-alone"),
        ('# @web X hidden="why" special:0="Off"\n', "hidden= stands alone", "web.hidden-not-alone"),
        ('# @web X hidden=""\n', "gives no reason", "web.hidden-no-reason"),
        ('# @web X hidden="why"\n# @web X section=sensors submitGroup=self label="L"\n', "both hidden and on the page", "web.hidden-and-tagged"),
    ],
)
def test_parse_web_tags_hidden_rejected_beside_any_other_key_or_tag(tmp_path: Path, source: str, match: str, rule: str) -> None:
    _parse_expecting(tmp_path, source, match, rule)


def test_parse_web_tags_repeated_special_entries(tmp_path: Path) -> None:
    (tag,) = _parse(tmp_path, '# @web X section=sensors submitGroup=self label="L" special:1="One" special:2="Two"\n')
    assert dict(tag.special) == {"1": "One", "2": "Two"}


def test_parse_web_tags_unknown_key_rejected(tmp_path: Path) -> None:
    _parse_expecting(tmp_path, '# @web X section=sensors submitGroup=self label="L" bogus=1\n', "unknown key", "web.unknown-key")


@pytest.mark.parametrize(
    "source",
    [
        '# @web X submitGroup=self label="L"\n',  # section missing
        '# @web X section=sensors label="L"\n',  # submitGroup missing
        "# @web X section=sensors submitGroup=self\n",  # label missing
    ],
)
def test_parse_web_tags_missing_required_key_rejected(tmp_path: Path, source: str) -> None:
    _parse_expecting(tmp_path, source, "missing required key", "web.missing-key")


def test_parse_web_tags_invalid_kind_rejected(tmp_path: Path) -> None:
    _parse_expecting(tmp_path, '# @web X section=sensors submitGroup=self label="L" kind=bogus\n', "unknown kind", "web.kind-unknown")


def test_parse_web_tags_invalid_bool_rejected(tmp_path: Path) -> None:
    _parse_expecting(tmp_path, '# @web X section=sensors submitGroup=self label="L" mask=yes\n', "must be true or false", "web.not-a-bool")


# ---------------------------------------------------------------------------
# path/decimals: the new Section 4 tag capability (SPECIFICATION.md Part H.5.1) - same accept/
# reject bar every other tag key gets (SPECIFICATION.md Part L.5's "every tag family gets the same bar").
# ---------------------------------------------------------------------------


def test_parse_web_tags_path_is_dot_split_into_a_tuple(tmp_path: Path) -> None:
    (tag,) = _parse(tmp_path, '# @web X section=measurements submitGroup=self kind=readonly label="L" path="RGB.R"\n')
    assert tag.path == ("RGB", "R")


def test_parse_web_tags_single_segment_path_is_a_one_tuple(tmp_path: Path) -> None:
    (tag,) = _parse(tmp_path, '# @web X section=measurements submitGroup=self kind=readonly label="L" path="Lux"\n')
    assert tag.path == ("Lux",)


def test_parse_web_tags_decimals_is_coerced_to_int(tmp_path: Path) -> None:
    (tag,) = _parse(tmp_path, '# @web X section=measurements submitGroup=self kind=readonly label="L" decimals=4\n')
    assert tag.decimals == 4


def test_parse_web_tags_path_with_empty_segment_rejected(tmp_path: Path) -> None:
    _parse_expecting(tmp_path, '# @web X section=measurements submitGroup=self kind=readonly label="L" path="RGB."\n', "malformed path", "web.path-malformed")


def test_parse_web_tags_path_on_a_non_readonly_field_rejected(tmp_path: Path) -> None:
    # A PUT body is always flat, so a path on a writable field would render one value and submit
    # a different one - js/definitions.js's own validateFieldHints() enforces the identical rule.
    _parse_expecting(tmp_path, '# @web X section=sensors submitGroup=self kind=number label="L" path="RGB.R"\n', "not kind=readonly", "web.key-needs-readonly")


def test_parse_web_tags_non_integer_decimals_rejected(tmp_path: Path) -> None:
    _parse_expecting(tmp_path, '# @web X section=measurements submitGroup=self kind=readonly label="L" decimals=abc\n', "non-integer decimals", "web.decimals-range")


def test_parse_web_tags_decimals_out_of_range_rejected(tmp_path: Path) -> None:
    _parse_expecting(tmp_path, '# @web X section=measurements submitGroup=self kind=readonly label="L" decimals=101\n', "outside 0..100", "web.decimals-range")


def test_parse_web_tags_decimals_and_resolution_at_the_hundred_decimal_edge_pass(tmp_path: Path) -> None:
    (shown,) = _parse(tmp_path, '# @web X section=measurements submitGroup=self kind=readonly label="L" decimals=100\n')
    (stepped,) = _parse(tmp_path, '# @web X section=sensors submitGroup=self label="L" resolution=1e-100\n')
    assert (shown.decimals, stepped.resolution) == (100, 1e-100)


def test_a_bool_key_reads_false_as_false(tmp_path: Path) -> None:
    (group,) = _parse_group(tmp_path, '# @web-group section=sensors submitGroup=self label="G" submit=false\n')
    (tag,) = _parse(tmp_path, '# @web X section=sensors submitGroup=self label="L" dispatch=false\n')
    assert (group.submit, tag.dispatch) == (False, False)


def test_parse_web_tags_negative_decimals_rejected(tmp_path: Path) -> None:
    _parse_expecting(tmp_path, '# @web X section=measurements submitGroup=self kind=readonly label="L" decimals=-1\n', "outside 0..100", "web.decimals-range")


# ---------------------------------------------------------------------------
# The value keys: alwaysExecuted, format, special:null, codes, bytes, shape - each taken with the
# value and kind it allows, refused otherwise (SPECIFICATION.md Part H.5.1).
# ---------------------------------------------------------------------------


def test_parse_web_tags_always_executed_is_a_flag(tmp_path: Path) -> None:
    (tag,) = _parse(tmp_path, '# @web X section=sensors submitGroup=self label="L" alwaysExecuted=true\n')
    assert tag.always_executed is True
    (plain,) = _parse(tmp_path, '# @web X section=sensors submitGroup=self label="L"\n')
    assert plain.always_executed is False


def test_parse_web_tags_non_bool_always_executed_rejected(tmp_path: Path) -> None:
    _parse_expecting(tmp_path, '# @web X section=sensors submitGroup=self label="L" alwaysExecuted=yes\n', "must be true or false", "web.not-a-bool")


def test_parse_web_tags_always_executed_with_dispatch_rejected(tmp_path: Path) -> None:
    # A dispatch field persists nothing; an always-executed one writes the chip's own store each time.
    _parse_expecting(tmp_path, '# @web X section=sensors submitGroup=self label="L" alwaysExecuted=true dispatch=true\n', "exclude each other", "web.always-executed-and-dispatch")


@pytest.mark.parametrize("value", ["epoch", "gmtimestruct", "lasttaskend"])
def test_parse_web_tags_format_on_a_readonly_field(tmp_path: Path, value: str) -> None:
    (tag,) = _parse(tmp_path, f'# @web X section=measurements submitGroup=self kind=readonly label="L" format={value}\n')
    assert tag.format == value


@pytest.mark.parametrize(
    ("source", "match", "rule"),
    [
        ('# @web X section=measurements submitGroup=self kind=readonly label="L" format=iso\n', "expected one of", "web.value-not-in-set"),
        ('# @web X section=sensors submitGroup=self kind=number label="L" format=epoch\n', "not kind=readonly", "web.key-needs-readonly"),
        ('# @web X section=sensors submitGroup=self label="L" format=epoch\n', "not kind=readonly", "web.key-needs-readonly"),
    ],
)
def test_parse_web_tags_format_rejected_off_its_value_set_or_kind(tmp_path: Path, source: str, match: str, rule: str) -> None:
    _parse_expecting(tmp_path, source, match, rule)


def test_parse_web_tags_special_null_is_kept_as_a_special(tmp_path: Path) -> None:
    # The value-free special ("nothing yet"): the generator emits it as a JSON null.
    (tag,) = _parse(tmp_path, '# @web X section=status submitGroup=maintenance kind=readonly label="L" special:null="None since boot" special:0="No timestamp"\n')
    assert dict(tag.special) == {"null": "None since boot", "0": "No timestamp"}


def test_parse_web_tags_codes_names_a_table_on_a_readonly_field(tmp_path: Path) -> None:
    (tag,) = _parse(tmp_path, '# @web X section=status submitGroup=system kind=readonly label="L" codes=ResetReason\n')
    assert tag.codes == "ResetReason"


def test_parse_web_tags_codes_on_a_writable_field_rejected(tmp_path: Path) -> None:
    _parse_expecting(tmp_path, '# @web X section=sensors submitGroup=self kind=number label="L" codes=ResetReason\n', "not kind=readonly", "web.key-needs-readonly")


def test_parse_web_tags_bytes_is_a_flag(tmp_path: Path) -> None:
    (tag,) = _parse(tmp_path, '# @web X section=networking submitGroup=identity label="L" bytes=true\n')
    assert tag.byte_length is True


@pytest.mark.parametrize(
    ("source", "match", "rule"),
    [
        ('# @web X section=networking submitGroup=identity label="L" bytes=yes\n', "must be true or false", "web.not-a-bool"),
        ('# @web X section=sensors submitGroup=self kind=number label="L" bytes=true\n', "not a string field", "web.key-needs-string"),
    ],
)
def test_parse_web_tags_bytes_rejected_off_a_bool_or_a_string(tmp_path: Path, source: str, match: str, rule: str) -> None:
    _parse_expecting(tmp_path, source, match, rule)


@pytest.mark.parametrize("value", ["hostLabel", "countryCode", "hostName", "ipv4List"])
def test_parse_web_tags_shape_on_a_string_field(tmp_path: Path, value: str) -> None:
    (tag,) = _parse(tmp_path, f'# @web X section=networking submitGroup=identity label="L" shape={value}\n')
    assert tag.shape == value


@pytest.mark.parametrize(("raw", "value"), [('""', '""'), ('"two words"', '"two words"')])
def test_parse_web_tags_a_quoted_special_is_kept_with_its_quotes(tmp_path: Path, raw: str, value: str) -> None:
    # A string field's special is a quoted string, the empty one included; the generator unquotes it.
    (tag,) = _parse(tmp_path, f'# @web X section=networking submitGroup=identity label="L" special:{raw}="Open network"\n')
    assert tag.special == ((value, "Open network"),)


@pytest.mark.parametrize(
    ("source", "match", "rule"),
    [
        ('# @web X section=networking submitGroup=identity label="L" shape=email\n', "expected one of", "web.value-not-in-set"),
        ('# @web X section=sensors submitGroup=self kind=number label="L" shape=hostLabel\n', "not a string field", "web.key-needs-string"),
    ],
)
def test_parse_web_tags_shape_rejected_off_its_value_set_or_a_string(tmp_path: Path, source: str, match: str, rule: str) -> None:
    _parse_expecting(tmp_path, source, match, rule)


# ---------------------------------------------------------------------------
# The page keys: clearable (a string's Clear button), ignoredWhenSet (a sibling that overrides the
# field), resolution (the step the device rounds a number to) - each on the kind and value it allows.
# ---------------------------------------------------------------------------


def test_parse_web_tags_clearable_is_a_flag(tmp_path: Path) -> None:
    (tag,) = _parse(tmp_path, '# @web X section=networking submitGroup=dns label="L" clearable=true\n')
    assert tag.clearable is True
    (plain,) = _parse(tmp_path, '# @web X section=networking submitGroup=dns label="L"\n')
    assert plain.clearable is False


@pytest.mark.parametrize(
    ("source", "match", "rule"),
    [
        ('# @web X section=networking submitGroup=dns label="L" clearable=yes\n', "must be true or false", "web.not-a-bool"),
        ('# @web X section=sensors submitGroup=self kind=number label="L" clearable=true\n', "not a string field", "web.key-needs-string"),
        ('# @web X section=sensors submitGroup=self kind=toggle label="L" clearable=true\n', "not a string field", "web.key-needs-string"),
    ],
)
def test_parse_web_tags_clearable_rejected_off_a_bool_or_a_string(tmp_path: Path, source: str, match: str, rule: str) -> None:
    _parse_expecting(tmp_path, source, match, rule)


def test_ignored_when_set_names_no_field_of_a_later_sorting_group(tmp_path: Path) -> None:
    source = '# @web A section=sensors submitGroup=zeta label="A"\n# @web B section=sensors submitGroup=self label="B" ignoredWhenSet=A\n'
    with pytest.raises(BuildError) as raised:
        _parse_with_siblings(tmp_path, source)
    assert raised.value.rule == "web.ignored-when-set-unknown"


def _parse_with_siblings(tmp_path: Path, source: str) -> "tuple[WebFieldTag, ...]":
    tags = _parse(tmp_path, source)
    check_ignored_when_set(tags, tmp_path / "asy_x_driver.py", "fixture", "x")
    return tags


def test_parse_web_tags_ignored_when_set_names_a_sibling(tmp_path: Path) -> None:
    tags = _parse_with_siblings(tmp_path, '# @web A section=sensors submitGroup=self label="A"\n# @web B section=sensors submitGroup=self label="B" ignoredWhenSet=A\n')
    assert [t.ignored_when_set for t in tags] == [None, "A"]


@pytest.mark.parametrize(
    "source",
    [
        '# @web A section=sensors submitGroup=self label="A"\n# @web B section=sensors submitGroup=self label="B" ignoredWhenSet=Nope\n',
        '# @web A section=sensors submitGroup=other label="A"\n# @web B section=sensors submitGroup=self label="B" ignoredWhenSet=A\n',
        '# @web A section=measurements submitGroup=self kind=readonly label="A"\n# @web B section=sensors submitGroup=self label="B" ignoredWhenSet=A\n',
        '# @web B section=sensors submitGroup=self label="B" ignoredWhenSet=B\n',
        '# @web A hidden="why"\n# @web B section=sensors submitGroup=self label="B" ignoredWhenSet=A\n',
    ],
    ids=["no-such-field", "another-group", "another-section", "itself", "a-hidden-field"],
)
def test_parse_web_tags_ignored_when_set_naming_no_sibling_rejected(tmp_path: Path, source: str) -> None:
    with pytest.raises(BuildError, match="names no other field of its group") as raised:
        _parse_with_siblings(tmp_path, source)
    assert raised.value.rule == "web.ignored-when-set-unknown"


@pytest.mark.parametrize(("raw", "value"), [("0.01", 0.01), ("1", 1.0), ("0.5", 0.5), ("1e-3", 0.001)])
def test_parse_web_tags_resolution_is_a_positive_number(tmp_path: Path, raw: str, value: float) -> None:
    (tag,) = _parse(tmp_path, f'# @web X section=sensors submitGroup=self label="L" resolution={raw}\n')
    assert tag.resolution == value


@pytest.mark.parametrize(
    ("raw", "match", "rule"),
    [
        ("abc", "is not a number", "tag.not-a-number"),
        ("nan", "is not a finite number", "tag.non-finite-number"),
        ("inf", "is not a finite number", "tag.non-finite-number"),
        ("0", "expected a positive number", "web.value-not-in-set"),
        ("-0.01", "expected a positive number", "web.value-not-in-set"),
        ("1e-101", "needs 101 decimals", "web.decimals-range"),
    ],
)
def test_parse_web_tags_resolution_rejected_off_a_positive_finite_number(tmp_path: Path, raw: str, match: str, rule: str) -> None:
    _parse_expecting(tmp_path, f'# @web X section=sensors submitGroup=self label="L" resolution={raw}\n', match, rule)


@pytest.mark.parametrize("kind", ["string", "readonly", "toggle", "enum"])
def test_parse_web_tags_resolution_off_a_number_field_rejected(tmp_path: Path, kind: str) -> None:
    _parse_expecting(tmp_path, f'# @web X section=sensors submitGroup=self kind={kind} label="L" resolution=0.01\n', "not a number field", "web.key-needs-number")


@pytest.mark.parametrize(("value", "decimals"), [(0.01, 2), (0.1, 1), (1.0, 0), (0.5, 1), (0.25, 2), (10.0, 0), (0.001, 3), (2.5, 1)])
def test_a_resolutions_decimals_are_the_digits_its_step_needs(value: float, decimals: int) -> None:
    assert resolution_decimals(value) == decimals


# ---------------------------------------------------------------------------
# D2/D3 dropped-piece grammar failures: a malformed key=value payload must fail loud via
# _WebGrammarError -> "malformed @web tag", the same "dropped piece" direction
# test_buildgen_requires_tag.py already walks for @requires (trailing junk, a dropped value).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        '# @web X section=sensors submitGroup=self label="L" trailingjunk\n',  # no "=" at all
        "# @web X section=sensors submitGroup=self label=\n",  # value dropped entirely
        '# @web X section=sensors submitGroup=self label="L" label="L2"\n',  # duplicate plain key
        '# @web X section=sensors submitGroup=self label="L" special:1="A" special:1="B"\n',  # duplicate special key
        '# @web X section=sensors submitGroup=self label="L" special:""="A" special:""="B"\n',  # duplicate quoted special
        '# @web X section=sensors submitGroup=self label="L" special:"open="A"\n',  # unterminated quoted special
    ],
)
def test_parse_web_tags_rejects_malformed_payload_shapes(tmp_path: Path, source: str) -> None:
    _parse_expecting(tmp_path, source, "malformed @web tag", "web.malformed-pairs")


# ---------------------------------------------------------------------------
# D3 format/spacing variants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        '# @web X section=sensors submitGroup=self label="L"\n',  # canonical
        '#@web X section=sensors submitGroup=self label="L"\n',  # no space after hash
        '#   @web   X   section=sensors   submitGroup=self   label="L"\n',  # wide gaps
        '## @web X section=sensors submitGroup=self label="L"\n',  # section-style double hash
        '# @web X section=sensors submitGroup=self label="L"   \n',  # trailing whitespace
        '#\t@web X section=sensors submitGroup=self label="L"\n',  # tab instead of space
    ],
)
def test_parse_web_tags_format_variants(tmp_path: Path, source: str) -> None:
    (tag,) = _parse(tmp_path, source)
    assert (tag.field_name, tag.section, tag.submit_group, tag.label) == ("X", "sensors", "self", "L")


# ---------------------------------------------------------------------------
# D4 placement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        '# @web X section=sensors submitGroup=self label="L"\nx = 1\n',
        '"""Driver docstring."""\n\n# @web X section=sensors submitGroup=self label="L"\nx = 1\n',
        'import time\n\n# @web X section=sensors submitGroup=self label="L"\nimport struct\n',
        '_VAL_X = ()  # @web X section=sensors submitGroup=self label="L"\n',
        '_VAL_X = ()\n# @web X section=sensors submitGroup=self label="L"\n_VAL_Y = ()\n',
        '# @web X section=sensors submitGroup=self label="L"',  # last line, no trailing newline
    ],
)
def test_parse_web_tags_valid_locations(tmp_path: Path, source: str) -> None:
    (tag,) = _parse(tmp_path, source)
    assert tag.field_name == "X"


@pytest.mark.parametrize(
    "source",
    [
        'class Foo:\n    def __init__(self):\n        # @web X section=sensors submitGroup=self label="L"\n        pass\n',
        'class Foo:\n    # @web X section=sensors submitGroup=self label="L"\n    X = 1\n',
    ],
)
def test_parse_web_tags_rejects_locations_inside_a_body(tmp_path: Path, source: str) -> None:
    _parse_expecting(tmp_path, source, "module level", "tag.not-module-level")


# ---------------------------------------------------------------------------
# D5 multiplicity
# ---------------------------------------------------------------------------


def test_parse_web_tags_none_declared(tmp_path: Path) -> None:
    assert _parse(tmp_path, "class Plain_Reader:\n    pass\n") == ()


def test_parse_web_tags_several_distinct_fields_in_source_order(tmp_path: Path) -> None:
    tags = _parse(
        tmp_path,
        '# @web A section=sensors submitGroup=self label="A"\n# @web B section=sensors submitGroup=self label="B"\n',
    )
    assert [t.field_name for t in tags] == ["A", "B"]


def test_parse_web_tags_duplicate_field_in_same_section_group_rejected(tmp_path: Path) -> None:
    _parse_expecting(
        tmp_path,
        '# @web A section=sensors submitGroup=self label="A"\n# @web A section=sensors submitGroup=self label="A again"\n',
        "duplicate",
        "tag.duplicate-field",
    )


def test_parse_web_tags_same_field_name_different_group_is_not_a_duplicate(tmp_path: Path) -> None:
    tags = _parse(
        tmp_path,
        '# @web A section=measurements submitGroup=self label="A"\n# @web A section=sensors submitGroup=self label="A"\n',
    )
    assert len(tags) == 2


def test_parse_web_tags_a_valid_tag_does_not_excuse_a_near_miss_beside_it(tmp_path: Path) -> None:
    # Mirrors test_parse_requires_tags_a_valid_tag_does_not_excuse_a_near_miss_beside_it: the
    # exact-match bookkeeping parse_web_tags() hands the near-miss detector is per comment
    # position, not "this file already had a valid tag" - a half-migrated driver still fails.
    _parse_expecting(
        tmp_path,
        '# @web A section=sensors submitGroup=self label="A"\n# @wb B section=sensors submitGroup=self label="B"\n',
        "misspelled @web tag",
        "tag.misspelled",
    )


# ---------------------------------------------------------------------------
# D6 @web-group
# ---------------------------------------------------------------------------


def test_parse_web_group_tags_basic(tmp_path: Path) -> None:
    (tag,) = _parse_group(tmp_path, '# @web-group section=sensors submitGroup=self label="Card" submit=true submitLabel="Save"\n')
    assert (tag.section, tag.submit_group, tag.label, tag.submit, tag.submit_label) == ("sensors", "self", "Card", True, "Save")


def test_parse_web_group_tags_submit_defaults_false(tmp_path: Path) -> None:
    (tag,) = _parse_group(tmp_path, '# @web-group section=measurements submitGroup=self label="Card"\n')
    assert tag.submit is False
    assert tag.submit_label is None


@pytest.mark.parametrize(
    "source",
    [
        '# @web-group submitGroup=self label="L"\n',
        '# @web-group section=sensors label="L"\n',
        "# @web-group section=sensors submitGroup=self\n",
    ],
)
def test_parse_web_group_tags_missing_required_key_rejected(tmp_path: Path, source: str) -> None:
    _parse_group_expecting(tmp_path, source, "missing required key", "web.missing-key")


def test_parse_web_group_tags_duplicate_section_group_rejected(tmp_path: Path) -> None:
    _parse_group_expecting(
        tmp_path,
        '# @web-group section=sensors submitGroup=self label="A"\n# @web-group section=sensors submitGroup=self label="B"\n',
        "duplicate",
        "web.duplicate-group",
    )


def test_parse_web_group_tags_different_submit_group_same_section_is_not_a_duplicate(tmp_path: Path) -> None:
    tags = _parse_group(
        tmp_path,
        '# @web-group section=networking submitGroup=identity label="Identity"\n# @web-group section=networking submitGroup=wifiLed label="LED"\n',
    )
    assert len(tags) == 2


def test_parse_web_group_tags_invalid_submit_bool_rejected(tmp_path: Path) -> None:
    _parse_group_expecting(tmp_path, '# @web-group section=sensors submitGroup=self label="L" submit=yes\n', "must be true or false", "web.not-a-bool")


@pytest.mark.parametrize(
    "source",
    [
        '# @web-group section=sensors submitGroup=self label="L" trailingjunk\n',  # no "=" at all
        "# @web-group section=sensors submitGroup=self label=\n",  # value dropped entirely
        '# @web-group section=sensors submitGroup=self label="L" label="L2"\n',  # duplicate key
    ],
)
def test_parse_web_group_tags_rejects_malformed_payload_shapes(tmp_path: Path, source: str) -> None:
    _parse_group_expecting(tmp_path, source, "malformed @web-group tag", "web.malformed-pairs")


@pytest.mark.parametrize(
    "source",
    [
        'class Foo:\n    def __init__(self):\n        # @web-group section=sensors submitGroup=self label="L"\n        pass\n',
        'class Foo:\n    # @web-group section=sensors submitGroup=self label="L"\n    X = 1\n',
    ],
)
def test_parse_web_group_tags_rejects_locations_inside_a_body(tmp_path: Path, source: str) -> None:
    # The @web-group sibling of test_parse_web_tags_rejects_locations_inside_a_body above - same
    # D4 location dimension, same "module level" rejection, but for parse_web_group_tags()'s own
    # separate inside_block check, which had no test of its own.
    _parse_group_expecting(tmp_path, source, "module level", "tag.not-module-level")


# ---------------------------------------------------------------------------
# D7 near-miss / "present or close to present" enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "match", "rule"),
    [
        ('# web X section=sensors submitGroup=self label="L"\n', "leading '@' missing", "tag.missing-sigil"),
        ('# @wb X section=sensors submitGroup=self label="L"\n', "misspelled @web tag", "tag.misspelled"),
        ('# @web section=sensors submitGroup=self label="L"\n', "malformed @web tag", "web.malformed-pairs"),  # field name dropped
        ('# @web X section=sensors submitGroup=self labell="L"\n', "unknown key", "web.unknown-key"),  # typo'd key name
    ],
)
def test_parse_web_tags_rejects_near_misses(tmp_path: Path, source: str, match: str, rule: str) -> None:
    _parse_expecting(tmp_path, source, match, rule)


@pytest.mark.parametrize(
    "source",
    [
        "# web mentions the website but isn't a tag\n",
        '"""Docstring mentioning # @web X section=sensors submitGroup=self label="L" as an example."""\nx = 1\n',
        'X = "# @web X section=sensors submitGroup=self label=\\"L\\""\n',
    ],
)
def test_parse_web_tags_leaves_non_tags_alone(tmp_path: Path, source: str) -> None:
    assert _parse(tmp_path, source) == ()


def test_parse_web_tags_a_real_web_group_tag_is_not_a_near_miss_of_web(tmp_path: Path) -> None:
    # Cross-family safety: a well-formed @web-group line must never be flagged while scanning for
    # @web tags (and vice versa, covered by the symmetric group-side test below).
    assert _parse(tmp_path, '# @web-group section=sensors submitGroup=self label="Card"\n') == ()


def test_parse_web_group_tags_a_real_web_tag_is_not_a_near_miss_of_web_group(tmp_path: Path) -> None:
    assert _parse_group(tmp_path, '# @web X section=sensors submitGroup=self label="L"\n') == ()


@pytest.mark.parametrize(
    ("source", "match", "rule"),
    [
        ('# web-group section=sensors submitGroup=self label="L"\n', "leading '@' missing", "tag.missing-sigil"),
        ('# @wbe-group section=sensors submitGroup=self label="L"\n', "misspelled @web-group tag", "tag.misspelled"),
    ],
)
def test_parse_web_group_tags_rejects_near_misses(tmp_path: Path, source: str, match: str, rule: str) -> None:
    _parse_group_expecting(tmp_path, source, match, rule)


def test_parse_web_tags_edit_distance_just_outside_tolerance_stays_silent(tmp_path: Path) -> None:
    # "web" is <=4 letters, so _max_typo_distance() tolerates one typo, and "wax" is distance 2 -
    # payload-shaped but too far to be a typo of this family's name, so it must be left alone
    # entirely, like the "@requi" distance-3 case in the requires-tag file.
    assert _parse(tmp_path, '# @wax X section=sensors submitGroup=self label="L"\n') == ()


def test_parse_web_group_tags_edit_distance_just_outside_tolerance_stays_silent(tmp_path: Path) -> None:
    # "web-group" is >4 letters, so tolerance is 2. "xyz-group" is edit distance 3 from "web-group"
    # (three substitutions in the "web"/"xyz" part) - just outside it, so it must stay silent too.
    assert _parse_group(tmp_path, '# @xyz-group section=sensors submitGroup=self label="L"\n') == ()


# ---------------------------------------------------------------------------
# D8 real drivers - a spot check that every tagged src/ file parses as expected
# ---------------------------------------------------------------------------


def test_parse_web_tags_real_scd30_measurement_fields(src_dir: Path) -> None:
    tags = parse_web_tags(src_dir / "asy_scd30_driver.py", "fixture", "scd30")
    measurement_fields = {t.field_name for t in tags if t.section == "measurements"}
    assert measurement_fields == {"CO2", "Temp", "Hum", "WetBulb", "DewPoint", "FRCState", "FRCWait", "TS"}
    config_fields = {t.field_name for t in tags if t.section == "sensors"}
    assert config_fields == {"TempOffset", "MeasInterval", "AmbPres", "Altitude", "ForceCalRef", "SelfCal", "ContMeas", "FRCNoise", "FRCRate", "FRCWindow"}


def test_parse_web_tags_real_scd30_frc_readiness_fields(src_dir: Path) -> None:
    tags = {t.field_name: t for t in parse_web_tags(src_dir / "asy_scd30_driver.py", "fixture", "scd30")}
    assert (tags["FRCState"].kind, tags["FRCState"].codes) == ("readonly", "FRCState")
    assert (tags["FRCWait"].kind, tags["FRCWait"].unit, tags["FRCWait"].decimals) == ("readonly", "s", 0)


def test_parse_web_tags_real_scd30_ambpres_special(src_dir: Path) -> None:
    tags = parse_web_tags(src_dir / "asy_scd30_driver.py", "fixture", "scd30")
    amb_pres = next(t for t in tags if t.field_name == "AmbPres")
    assert dict(amb_pres.special) == {"0": "Compensation off / use Altitude"}


def test_parse_web_tags_real_scd30_contmeas_is_freestanding(src_dir: Path) -> None:
    # No schema and no state the GET reports: an always-executed toggle the page shows unset until set.
    tags = parse_web_tags(src_dir / "asy_scd30_driver.py", "fixture", "scd30")
    cont_meas = next(t for t in tags if t.field_name == "ContMeas")
    assert (cont_meas.kind, cont_meas.always_executed, cont_meas.dispatch) == ("toggle", True, False)


def test_parse_web_tags_real_scd30_page_keys(src_dir: Path) -> None:
    # The chip's 0.01 degC offset tick; Altitude ignored while a pressure is set (Interface Description 1.4.7, 1.4.8).
    tags = {t.field_name: t for t in parse_web_tags(src_dir / "asy_scd30_driver.py", "fixture", "scd30")}
    assert {name: t.resolution for name, t in tags.items() if t.resolution is not None} == {"TempOffset": 0.01}
    assert {name: t.ignored_when_set for name, t in tags.items() if t.ignored_when_set is not None} == {"Altitude": "AmbPres"}
    assert not [name for name, t in tags.items() if t.clearable]


def test_parse_web_tags_real_measurement_decimals(src_dir: Path) -> None:
    # The page's decimals per value, from each chip's datasheet; a value with none takes the site default.
    expected = {
        "asy_scd30_driver.py": {"CO2": 0, "Temp": 1, "Hum": 1, "WetBulb": 1, "DewPoint": 1, "FRCState": None, "FRCWait": 0, "TS": None},
        "asy_bmp3xx_driver.py": {"Pres": None, "Temp": None, "SLPres": None, "TS": None},
        "asy_sgp40_driver.py": {"VOC": None, "Raw": None, "VOCState": None, "TS": None},
    }
    for driver, decimals in expected.items():
        tags = parse_web_tags(src_dir / driver, "fixture", "x")
        assert {t.field_name: t.decimals for t in tags if t.section == "measurements"} == decimals, driver


def test_parse_web_tags_real_bmp3xx_enum_specials(src_dir: Path) -> None:
    tags = parse_web_tags(src_dir / "asy_bmp3xx_driver.py", "fixture", "bmp3xx")
    filt_coeff = next(t for t in tags if t.field_name == "FiltCoeff")
    assert dict(filt_coeff.special) == {"0": "Off", "1": "1", "3": "3", "7": "7", "15": "15", "31": "31", "63": "63", "127": "127"}


def test_parse_web_tags_real_bmp3xx_field_names(src_dir: Path) -> None:
    tags = parse_web_tags(src_dir / "asy_bmp3xx_driver.py", "fixture", "bmp3xx")
    assert {t.field_name for t in tags if t.section == "sensors"} == {
        "SampleInterval", "PresOvers", "TempOvers", "FiltCoeff", "PresOffset", "TempOffset", "SeaLevelOffset", "MeanAtmTemp",
    }
    assert {t.field_name for t in tags if t.section == "measurements"} == {"Pres", "Temp", "SLPres", "TS"}


def test_parse_web_tags_real_isl29125_field_names(src_dir: Path) -> None:
    tags = parse_web_tags(src_dir / "asy_isl29125_driver.py", "fixture", "isl29125")
    assert {t.field_name for t in tags if t.section == "sensors"} == {
        "SampleInterval", "Resolution", "RangeAuto", "Range", "AutoRangeThresh", "AutoRangeDwell",
        "IRCompOffset", "IRCompAdjust", "FiltCoeff", "GainRatio", "Calibrate",
    }
    assert {t.field_name for t in tags if t.section == "measurements"} == {
        "Lux", "R", "G", "B", "H", "S", "Bri", "CCT", "RangeAct", "Overrange", "GainMeas", "CalLight", "TS",
    }


def test_parse_web_tags_real_isl29125_enum_specials(src_dir: Path) -> None:
    tags = parse_web_tags(src_dir / "asy_isl29125_driver.py", "fixture", "isl29125")
    resolution = next(t for t in tags if t.field_name == "Resolution")
    assert dict(resolution.special) == {"12": "12 bit (fast)", "16": "16 bit (flicker-rejecting)"}
    range_field = next(t for t in tags if t.field_name == "Range")
    assert dict(range_field.special) == {"375": "375 lx", "10000": "10000 lx"}
    calibrate = next(t for t in tags if t.field_name == "Calibrate")
    assert (calibrate.dispatch, calibrate.on_label, calibrate.off_label) == (True, "On", "Off")


def test_parse_web_tags_real_isl29125_nested_measurement_fields_carry_path_and_decimals(src_dir: Path) -> None:
    # R/G/B/H/S/Bri are the first (and, at the time of writing, only) fields in src/ whose
    # measurement body is nested (get_dict_data()'s own hand-written {"RGB": {...}, "HSB": {...}}
    # override) - this is the real driver this new tag capability was built for.
    tags = parse_web_tags(src_dir / "asy_isl29125_driver.py", "fixture", "isl29125")
    red = next(t for t in tags if t.field_name == "R")
    assert red.path == ("RGB", "R")
    assert red.decimals == 4
    hue = next(t for t in tags if t.field_name == "H")
    assert hue.path == ("HSB", "H")
    lux = next(t for t in tags if t.field_name == "Lux")
    assert lux.path is None  # flat field, no nesting
    assert lux.decimals == 2
    gain_ratio = next(t for t in tags if t.field_name == "GainRatio")
    assert gain_ratio.path is None  # a sensors (config) field can carry decimals with no path at all
    assert gain_ratio.decimals == 3


def test_parse_web_tags_real_sgp40_field_names_and_specials(src_dir: Path) -> None:
    # SPECIFICATION.md H.5.1: a tag's own special: entries survive parsing independently of the schema.
    # These three fields also declare 0 in the schema's special slot (an in-range value with a meaning),
    # and each parsed tag must still carry its own wording for it.
    tags = parse_web_tags(src_dir / "asy_sgp40_driver.py", "fixture", "sgp40")
    assert {t.field_name for t in tags if t.section == "sensors"} == {"BackupPeriod", "BackupMaxAge", "WaitTimeNTP", "ResetVOC"}
    assert {t.field_name for t in tags if t.section == "measurements"} == {"VOC", "Raw", "VOCState", "TS"}
    by_name = {t.field_name: t for t in tags}
    assert dict(by_name["BackupPeriod"].special) == {"0": "Backups off"}
    assert dict(by_name["BackupMaxAge"].special) == {"0": "Use all found backups"}
    assert dict(by_name["WaitTimeNTP"].special) == {"0": "Never wait for NTP sync"}
    assert by_name["ResetVOC"].dispatch is True


def test_parse_web_tags_real_scd30_always_executed_fields(src_dir: Path) -> None:
    tags = parse_web_tags(src_dir / "asy_scd30_driver.py", "fixture", "scd30")
    assert {t.field_name for t in tags if t.always_executed} == {"AmbPres", "ForceCalRef", "ContMeas"}


def test_parse_web_tags_real_timestamps_are_epochs(src_dir: Path) -> None:
    for driver in ("asy_scd30_driver.py", "asy_sgp40_driver.py", "asy_bmp3xx_driver.py", "asy_isl29125_driver.py"):
        ts = next(t for t in parse_web_tags(src_dir / driver, "fixture", "x") if t.field_name == "TS")
        assert (ts.format, ts.unit) == ("epoch", None), driver


def test_parse_web_tags_real_sgp40_backup_timestamps_on_the_status_page(src_dir: Path) -> None:
    tags = parse_web_tags(src_dir / "asy_sgp40_driver.py", "fixture", "sgp40")
    status = {t.field_name: t for t in tags if t.section == "status"}
    assert set(status) == {"BackupTS", "RestoreTS"}
    for tag in status.values():
        assert (tag.submit_group, tag.kind, tag.format) == ("maintenance", "readonly", "epoch")
        assert dict(tag.special) == {"null": "None since boot", "0": "No timestamp"}


def test_parse_web_tags_real_wifi_byte_bounds_and_shapes(src_dir: Path) -> None:
    tags = {t.field_name: t for t in parse_web_tags(src_dir / "asy_wifi_service.py", "fixture", "wifi")}
    assert {name for name, t in tags.items() if t.byte_length} == {"SSID", "PW", "Country", "Hostname", "HotspotPW"}
    assert {name: t.shape for name, t in tags.items() if t.shape is not None} == {"Hostname": "hostLabel", "Country": "countryCode"}


def test_parse_web_tags_real_wifi_field_names(src_dir: Path) -> None:
    tags = parse_web_tags(src_dir / "asy_wifi_service.py", "fixture", "wifi")
    assert {t.field_name for t in tags if t.submit_group == "identity"} == {"SSID", "PW", "Country", "Hostname", "HotspotPW"}
    assert {t.field_name for t in tags if t.submit_group == "wifiLed"} == {"LEDWifiOn"}
    assert {t.field_name for t in tags if t.mask} == {"PW", "HotspotPW"}
    assert next(t for t in tags if t.field_name == "PW").special == (('""', "Open network"),)


def test_parse_web_tags_real_ntp_field_names(src_dir: Path) -> None:
    tags = parse_web_tags(src_dir / "asy_ntp_client.py", "fixture", "ntp")
    assert {t.field_name for t in tags if t.submit_group == "ntp"} == {"NTPHost", "NTPOffset", "NTPInterval"}
    assert {t.field_name for t in tags if t.submit_group == "dns"} == {"DNSFallback"}
    assert {t.field_name: t.shape for t in tags if t.shape is not None} == {"NTPHost": "hostName", "DNSFallback": "ipv4List"}
    assert {t.field_name for t in tags if t.clearable} == {"DNSFallback"}  # the one value the page may send empty
    assert {t.section for t in tags if t.submit_group in ("ntp", "dns")} == {"networking"}
    # GMTOffset/DSTOffset are real asy_ntp_client.py fields that render on the System page instead
    # (a deliberate cross-file section/group assignment, not a mistake to "fix").
    assert {t.field_name for t in tags if t.section == "system"} == {"GMTOffset", "DSTOffset"}


def test_parse_web_tags_real_system_field_names(src_dir: Path) -> None:
    tags = parse_web_tags(src_dir / "asy_system_service.py", "fixture", "system")
    assert {t.field_name for t in tags} == {"DebugLevel"}


def test_parse_web_tags_real_notification_field_names(src_dir: Path) -> None:
    tags = parse_web_tags(src_dir / "asy_notification_service.py", "fixture", "notification")
    assert {t.field_name for t in tags} == {"AutoOn", "OnH", "OnM", "OffH", "OffM", "FlashBri", "FlashInterval", "FlashDur"}


def test_parse_web_group_tags_inventory_of_every_src_file(src_dir: Path) -> None:
    # The full (section, submitGroup) set per file, so a group dropped or added anywhere is seen.
    found = {}
    for path in sorted(src_dir.glob("*.py")):
        groups = sorted((t.section, t.submit_group) for t in parse_web_group_tags(path, "<test>", "x"))
        if groups:
            found[path.name] = groups
    sensor_cards = [("measurements", "self"), ("sensors", "self")]
    assert found == {
        "asy_bmp3xx_driver.py": sensor_cards,
        "asy_isl29125_driver.py": sensor_cards,
        "asy_notification_service.py": [("notification", "autoConfig")],
        "asy_ntp_client.py": [("networking", "dns"), ("networking", "ntp")],
        "asy_scd30_driver.py": sensor_cards,
        "asy_sgp40_driver.py": sensor_cards,
        "asy_system_service.py": [("system", "settings")],
        "asy_wifi_service.py": [("networking", "identity"), ("networking", "wifiLed")],
    }


def test_no_other_src_driver_declares_an_unnoticed_web_tag(src_dir: Path) -> None:
    # Page tags and hidden ones apart: a hidden tag puts nothing on a page, so only a page tag needs a file the build reads.
    tags = {p.name: parse_web_tags(p, "fixture", "x") for p in sorted(src_dir.glob("*.py"))}
    assert {name for name, found in tags.items() if any(t.hidden is None for t in found)} == {
        "asy_scd30_driver.py", "asy_sgp40_driver.py", "asy_bmp3xx_driver.py", "asy_isl29125_driver.py",
        "asy_wifi_service.py", "asy_ntp_client.py", "asy_system_service.py", "asy_notification_service.py",
    }
    assert {name for name, found in tags.items() if any(t.hidden is not None for t in found)} == {"asy_sgp40_driver.py", "asy_webserver_service.py"}
