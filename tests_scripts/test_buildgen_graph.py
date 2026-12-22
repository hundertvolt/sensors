"""Tests for buildgen.graph: topological construction ordering by _WIRING dependency
(SPECIFICATION.md Part C.14.2's "ordering hazard #1") and cycle rejection."""

from pathlib import Path

import pytest
from _devices import DEVICE_NAMES, device_toml, devices_with
from _toml_fixtures import base_doc, instance_of, table_at, write_doc

from buildgen.errors import BuildError
from buildgen.generate import generate_device
from buildgen.graph import build_construction_order
from buildgen.validate import build_model
from buildgen.wiring import WiringField


@pytest.fixture
def src_dir(repo_root: Path) -> Path:
    return repo_root / "src"


@pytest.fixture
def ext_dir(repo_root: Path) -> Path:
    return repo_root / "ext"


# The drivers the reference constraints below order; every device declaring all of them is checked.
_ORDERED_DRIVERS = ("scd30", "sgp40", "fram", "neopixel", "notification")
_ORDERED_DEVICES = [d for d in DEVICE_NAMES if all(d in devices_with(driver) for driver in _ORDERED_DRIVERS)]


_BASE_ORDER = [("fram", ""), ("neopixel", ""), "conn", "ntp", "sysfunct", ("scd30", ""), ("sgp40", ""), ("notification", "")]


def test_the_base_fixture_s_order_puts_infra_after_its_fram_and_led_then_the_rest_in_toml_order(tmp_path: Path, src_dir: Path) -> None:
    assert build_construction_order(build_model(write_doc(tmp_path, "fixture", base_doc()), src_dir)) == _BASE_ORDER


def test_a_warn_wiring_off_the_notification_makes_no_edge(tmp_path: Path, src_dir: Path) -> None:
    # codegen reads the notification's warn_* fields alone, so one on another instance must not reorder the build.
    doc = base_doc()
    instance_of(doc, "neopixel")["wiring"] = {"warn_co2": {"source": "scd30", "field": "CO2"}}
    assert build_construction_order(build_model(write_doc(tmp_path, "fixture", doc), src_dir)) == _BASE_ORDER


def test_the_ordering_constraints_reach_a_real_device() -> None:
    assert _ORDERED_DEVICES, f"no device declares every one of {_ORDERED_DRIVERS}, so the constraints test nothing"


@pytest.mark.parametrize("device", _ORDERED_DEVICES)
def test_construction_order_matches_reference_ordering_constraints(src_dir: Path, ext_dir: Path, device: str) -> None:
    result = generate_device(device_toml(device), src_dir, ext_dir)
    order = [n if isinstance(n, str) else f"{n[0]}_{n[1]}" if n[1] else n[0] for n in result.model.construction_order]
    # The hand-verified construction order (Part A.7): fram before conn/ntp/sysfunct, which all
    # inherit the device-level fram_target implicitly; conn before ntp before sysfunct; scd30
    # before sgp40 for its compensation sources; and notification last, once every source exists.
    assert order.index("conn") < order.index("ntp") < order.index("sysfunct")
    assert order.index("fram") < order.index("conn")
    assert order.index("fram") < order.index("ntp")
    assert order.index("fram") < order.index("sysfunct")
    assert order.index("scd30") < order.index("sgp40")
    assert order.index("neopixel") < order.index("notification")
    assert order.index("scd30") < order.index("notification")
    assert order.index("sgp40") < order.index("notification")


def test_novel_combo_sgp40_after_both_its_independently_named_sources(repo_root: Path, src_dir: Path, ext_dir: Path) -> None:
    # SPECIFICATION.md Part L.6.3: temperature_source=scd30_secondary and humidity_source=scd30_primary
    # independent wiring edges - sgp40 must be constructed after *both*, not just one.
    fixture = repo_root / "tests_scripts" / "buildgen_fixtures" / "novel_combo.toml"
    result = generate_device(fixture, src_dir, ext_dir)
    order = result.model.construction_order
    assert order.index(("scd30", "secondary")) < order.index(("sgp40", ""))
    assert order.index(("scd30", "primary")) < order.index(("sgp40", ""))


def test_multi_instance_fixture_respects_cross_driver_dependency(repo_root: Path, src_dir: Path, ext_dir: Path) -> None:
    # The enumeration's richest corner: sgp40_b's temperature_source is bmp3xx, not scd30 -
    # construction order must respect *that* real dependency, not just "some scd30 before sgp40".
    fixture = repo_root / "tests_scripts" / "buildgen_fixtures" / "multi_instance.toml"
    result = generate_device(fixture, src_dir, ext_dir)
    order = result.model.construction_order
    assert order.index(("scd30", "b")) < order.index(("sgp40", "a"))
    assert order.index(("bmp3xx", "only")) < order.index(("sgp40", "b"))


def test_cycle_detection_raises(tmp_path: Path, src_dir: Path) -> None:
    # No real driver's _WIRING requires SGP40_Reader as a producer, so a genuine cycle is not
    # expressible with the actual driver set - this drives build_construction_order() against a
    # synthetic model whose two instances depend on each other instead.
    doc = base_doc()
    model = build_model(write_doc(tmp_path, "fixture", doc), src_dir)
    a = model.instances[("scd30", "")]  # sgp40 already depends on scd30 (temperature_source/humidity_source, base_doc's own wiring)
    a.wiring_schema = (WiringField("fake_dep", "SGP40_Reader", "fake_dep", True, "kwarg"),)
    a.wiring["fake_dep"] = "sgp40"
    # notification waits on both, so it is left unordered with them.
    with pytest.raises(BuildError, match=r"wiring dependency cycle detected among: \['notification', 'scd30', 'sgp40'\]") as raised:
        build_construction_order(model)
    assert raised.value.rule == "wiring.cycle"


@pytest.mark.parametrize(
    ("driver", "toml_field"),
    [
        pytest.param("scd30", "stray", id="a-sub-table-no-tag-declares"),
        pytest.param("scd30", "warn_co2", id="a-warn-key-off-the-notification"),
    ],
)
def test_a_source_edge_comes_only_from_value_wiring_and_notification_signals(tmp_path: Path, src_dir: Path, driver: str, toml_field: str) -> None:
    # sgp40 already depends on scd30; an edge from any other {source} sub-table would close a cycle.
    model = build_model(write_doc(tmp_path, "fixture", base_doc()), src_dir)
    model.instances[(driver, "")].wiring[toml_field] = {"source": "sgp40", "field": "VOC"}
    order = build_construction_order(model)
    assert order.index((driver, "")) < order.index(("sgp40", ""))


def test_led_target_builds_the_neopixel_before_conn(tmp_path: Path, src_dir: Path) -> None:
    # The device's status LED is passed to conn at construction, so its NeoPixel comes first; the
    # NeoPixel depends only on the FRAM chip, so the order is fram -> neopixel -> conn.
    order = build_construction_order(build_model(write_doc(tmp_path, "fixture", base_doc()), src_dir))
    assert order.index(("fram", "")) < order.index(("neopixel", "")) < order.index("conn")


def test_without_led_target_conn_does_not_wait_for_the_neopixel(tmp_path: Path, src_dir: Path) -> None:
    doc = base_doc()
    del table_at(doc, "device", "wiring")["led_target"]
    order = build_construction_order(build_model(write_doc(tmp_path, "fixture", doc), src_dir))
    assert order.index("conn") < order.index(("neopixel", ""))


def test_ntp_precedes_every_sgp40_and_notification(tmp_path: Path, src_dir: Path) -> None:
    # Both are built with a reference into ntp (the backup's sync check, the local-time callback);
    # with led_target pulling scd30 ahead of conn, only an explicit edge keeps ntp ahead of them.
    order = build_construction_order(build_model(write_doc(tmp_path, "fixture", base_doc()), src_dir))
    assert order.index("ntp") < order.index(("sgp40", ""))
    assert order.index("ntp") < order.index(("notification", ""))
