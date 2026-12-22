"""FRAM_SPI against the fake MB85RS64V: identifying it and the 256 KB chip, write protection and WREN latching, a chip that
is absent, verified writes and the session lock."""

import asyncio

from _async_harness import run
from _error_codes import code
from _fram_chip_fake import FakeMB85RS2MTA, FakeMB85RS64V
from _src_const import src_const

import asy_spi_driver
from asy_fram_driver import FRAM_SPI
from asy_print_log import PrintLogHistory
from asy_spi_driver import SPI

# Swaps the stateful MB85RS64V chip fake in for the whole process (one test file per scripts/test.sh
# invocation, SPECIFICATION.md Part E.3): asy_spi_driver.SPI.init() resolves `_SPI` as a module global at
# call time, so reassigning it before any bus is constructed needs no per-test patch/restore.
asy_spi_driver._SPI = FakeMB85RS64V  # type: ignore[misc]


def _count(fram: FRAM_SPI, entry: int) -> int:
    return list(fram.pr.history).count(entry)


def _make_bus(part: "type[FakeMB85RS64V]" = FakeMB85RS64V) -> SPI:
    asy_spi_driver._SPI = part  # type: ignore[misc]  # this bus's chip; the file's default put back below
    try:
        return SPI(0, sck_pin=2, mosi_pin=3, miso_pin=4)
    finally:
        asy_spi_driver._SPI = FakeMB85RS64V  # type: ignore[misc]


def _make_fram(
    max_size: int = 0x2000, *, wp: bool = False, wp_pin: int | None = None,
) -> tuple[FRAM_SPI, FakeMB85RS64V]:
    # The 256 KB size runs over the 256 KB part, every other size over the 8 KB one.
    bus = _make_bus(FakeMB85RS2MTA if max_size == FakeMB85RS2MTA.SIZE else FakeMB85RS64V)
    fram = FRAM_SPI(bus, 1, logger=PrintLogHistory(name="TESTFRAM"), wp=wp, wp_pin=wp_pin, max_size=max_size)
    chip = fram._spidev.spi._spi
    assert isinstance(chip, FakeMB85RS64V)
    chip.wp_pin = fram._wp_pin  # lets the fake model the datasheet's WP-pin status-register lock
    return fram, chip


# ---------------------------------------------------------------------------
# setup() - device identification, the fixed RDID byte-order + and/or bug
# ---------------------------------------------------------------------------


def test_get_size_returns_the_configured_max_size() -> None:
    fram, _chip = _make_fram(max_size=0x1234)
    assert fram.get_size() == 0x1234


def test_setup_succeeds_with_correct_device_id() -> None:
    fram, _chip = _make_fram()
    run(_setup_fram(fram))
    assert fram.initialized is True


def test_setup_raises_on_wrong_manufacturer_id() -> None:
    fram, chip = _make_fram()
    chip.rdid_response = bytes([0x05, 0x7F, 0x03, 0x02])
    try:
        run(_setup_fram(fram))
        message = ""
    except OSError as e:
        message = str(e)
    assert message == "FRAM SPI device not found"
    assert fram.initialized is False


def test_setup_raises_on_wrong_continuation_code() -> None:
    fram, chip = _make_fram()
    chip.rdid_response = bytes([0x04, 0x00, 0x03, 0x02])
    try:
        run(_setup_fram(fram))
        raised = False
    except OSError:
        raised = True
    assert raised


def test_setup_raises_on_wrong_product_id_with_correct_manufacturer_id() -> None:
    # Regression test for a real bug found during this promotion: the legacy check was `manf_wrong AND
    # prod_wrong`, so a correct manufacturer byte alone made the whole check pass regardless of the byte-
    # order-swapped product ID - silently accepting a different Fujitsu part or a corrupted ID pair.
    fram, chip = _make_fram()
    chip.rdid_response = bytes([0x04, 0x7F, 0x99, 0x99])
    try:
        run(_setup_fram(fram))
        raised = False
    except OSError:
        raised = True
    assert raised


def test_setup_product_id_byte_order_is_1st_byte_high_2nd_byte_low() -> None:
    # Pins down the exact fix: datasheet order is Product ID 1st byte (0x03, more significant),
    # then 2nd byte (0x02) - swapping them (the original bug) must fail this check.
    fram, chip = _make_fram()
    chip.rdid_response = bytes([0x04, 0x7F, 0x02, 0x03])  # swapped vs. the real 0x03, 0x02
    try:
        run(_setup_fram(fram))
        raised = False
    except OSError:
        raised = True
    assert raised


def test_setup_succeeds_with_the_256kb_chips_real_device_id() -> None:
    # Real hardware finding: MB85RS2MTA reports product ID bytes 0x48, 0x03 (datasheets/fram/
    # MB85RS2MTA-DS501-00032-3v0-E.pdf p.10) - only passes once the expected product ID is looked
    # up per max_size (_KNOWN_PRODUCT_IDS), not hardcoded to the smaller chip.
    fram, chip = _make_fram(max_size=0x40000)
    chip.rdid_response = bytes([0x04, 0x7F, 0x48, 0x03])
    run(_setup_fram(fram))
    assert fram.initialized is True


def test_setup_raises_when_configured_size_does_not_match_the_reported_chip() -> None:
    # The real chip present (8KB MB85RS64V's ID) doesn't match the size the driver was configured
    # for (256KB) - must raise rather than silently accept a smaller chip than the caller expects.
    fram, chip = _make_fram(max_size=0x40000)
    chip.rdid_response = bytes([0x04, 0x7F, 0x03, 0x02])  # the 8KB chip's real ID, not the 256KB one
    try:
        run(_setup_fram(fram))
        raised = False
    except OSError:
        raised = True
    assert raised
    assert fram.initialized is False


def test_setup_raises_when_small_chip_configured_but_256kb_chips_id_reported() -> None:
    # Mismatch in the opposite direction from test_setup_raises_when_configured_size_does_not_match_
    # the_reported_chip: configured for the 8KB chip, but the 256KB chip's real ID is what's present.
    fram, chip = _make_fram(max_size=0x2000)
    chip.rdid_response = bytes([0x04, 0x7F, 0x48, 0x03])  # the 256KB chip's real ID, not the 8KB one
    try:
        run(_setup_fram(fram))
        raised = False
    except OSError:
        raised = True
    assert raised
    assert fram.initialized is False


def test_setup_raises_when_256kb_configured_size_reports_the_wrong_manufacturer_id() -> None:
    # Mirrors test_setup_raises_on_wrong_manufacturer_id, but for the size-keyed 256KB path -
    # confirms the manufacturer check still runs (and still gates the result) once the expected
    # product ID comes from a dict lookup instead of a single hardcoded module constant.
    fram, chip = _make_fram(max_size=0x40000)
    chip.rdid_response = bytes([0x05, 0x7F, 0x48, 0x03])
    try:
        run(_setup_fram(fram))
        raised = False
    except OSError:
        raised = True
    assert raised
    assert fram.initialized is False


def test_setup_raises_when_256kb_configured_size_reports_the_wrong_continuation_code() -> None:
    fram, chip = _make_fram(max_size=0x40000)
    chip.rdid_response = bytes([0x04, 0x00, 0x48, 0x03])
    try:
        run(_setup_fram(fram))
        raised = False
    except OSError:
        raised = True
    assert raised
    assert fram.initialized is False


def test_setup_raises_when_256kb_configured_size_reports_a_garbage_product_id() -> None:
    fram, chip = _make_fram(max_size=0x40000)
    chip.rdid_response = bytes([0x04, 0x7F, 0x99, 0x99])
    try:
        run(_setup_fram(fram))
        raised = False
    except OSError:
        raised = True
    assert raised
    assert fram.initialized is False


def test_setup_256kb_product_id_byte_order_is_1st_byte_high_2nd_byte_low() -> None:
    # Mirrors test_setup_product_id_byte_order_is_1st_byte_high_2nd_byte_low for the 256KB chip's
    # own real bytes (0x48, 0x03) - the byte-order fix must hold for both entries in
    # _KNOWN_PRODUCT_IDS, not just the one it was originally found against.
    fram, chip = _make_fram(max_size=0x40000)
    chip.rdid_response = bytes([0x04, 0x7F, 0x03, 0x48])  # swapped vs. the real 0x48, 0x03
    try:
        run(_setup_fram(fram))
        raised = False
    except OSError:
        raised = True
    assert raised
    assert fram.initialized is False


def test_setup_raises_for_a_max_size_with_no_known_product_id() -> None:
    # A max_size that isn't one of this codebase's two known real chips (_KNOWN_PRODUCT_IDS) must
    # raise clearly rather than silently skip the device-ID check.
    fram, chip = _make_fram(max_size=0x8000)
    chip.rdid_response = bytes([0x04, 0x7F, 0x03, 0x02])  # a real chip's ID - still must not matter
    try:
        run(_setup_fram(fram))
        raised = False
    except ValueError:
        raised = True
    assert raised
    assert fram.initialized is False


def test_setup_raises_for_max_sizes_one_off_from_each_known_size() -> None:
    # Near-miss boundary values, not just wildly-off ones (0x8000 above): one byte below/above each
    # of the two known chip sizes must still be treated as unrecognized, not fuzzily matched.
    for max_size in (0x1FFF, 0x2001, 0x3FFFF, 0x40001):
        fram, chip = _make_fram(max_size=max_size)
        chip.rdid_response = bytes([0x04, 0x7F, 0x03, 0x02])
        try:
            run(_setup_fram(fram))
            raised = False
        except ValueError:
            raised = True
        assert raised
        assert fram.initialized is False


def test_a_write_and_read_near_the_top_of_the_256kb_part_round_trip_with_a_3_byte_address() -> None:
    # Above 64 KB the address is 3 bytes (MB85RS2MTA DS501-00032 p.9): each command opens with a 4-byte header.
    fram, chip = _make_fram(max_size=0x40000)
    run(_setup_fram(fram))
    clocked: list[bytes] = []
    real_write = chip.write

    def recording_write(buf: object) -> None:
        clocked.append(bytes(buf))  # type: ignore[call-overload]  # every buffer the driver writes is bytes-like
        real_write(buf)

    chip.write = recording_write  # type: ignore[method-assign]

    async def scenario() -> "tuple[bool, bool, bytearray]":
        out = bytearray(4)
        fram.begin()  # one operation, so the recording write is the one its commands call
        wrote = fram.set_values(b"top!", 0x3FFF0)
        read = fram.get_values(out, 0x3FFF0)
        return wrote, read, out

    assert run(scenario()) == (True, True, bytearray(b"top!"))
    assert bytes(chip.memory[0x3FFF0:0x3FFF4]) == b"top!"
    assert bytes([0x02, 0x03, 0xFF, 0xF0]) in clocked  # WRITE, then address 0x03FFF0
    assert bytes([0x03, 0x03, 0xFF, 0xF0]) in clocked  # READ, then address 0x03FFF0


def test_a_chip_that_never_identifies_is_asked_id_attempts_times_before_setup_raises() -> None:
    fram, chip = _make_fram()
    chip.rdid_response = bytes([0xFF, 0xFF, 0xFF, 0xFF])
    try:
        run(_setup_fram(fram))
        message = ""
    except OSError as e:
        message = str(e)
    assert message == "FRAM SPI device not found"
    assert chip.rdid_count == src_const("src/asy_fram_driver.py", "_ID_ATTEMPTS")  # each attempt its own CS cycle
    assert fram.initialized is False


def test_setup_succeeds_when_the_chip_answers_garbage_once_then_its_id() -> None:
    fram, chip = _make_fram()
    chip.rdid_once = bytes([0xFF, 0xFF, 0xFF, 0xFF])
    run(_setup_fram(fram))
    assert fram.initialized is True
    assert chip.rdid_count == 2
    assert _count(fram, 0x80 + code("W", "FRAM_ID_RETRIED")) == 1
    assert fram.pr._err_count == 1


def test_a_first_time_identification_logs_nothing() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    assert chip.rdid_count == 1
    assert fram.pr._err_count == 0


def test_a_fully_set_or_clear_status_register_is_not_reported_as_partial() -> None:
    for status in (0x8C, 0x00):
        fram, chip = _make_fram()
        chip.status = status
        run(_setup_fram(fram))
        assert fram.pr._err_count == 0, hex(status)


def test_verify_present_is_true_while_either_part_still_identifies() -> None:
    for max_size, rdid in ((0x2000, FakeMB85RS64V.RDID), (0x40000, bytes([0x04, 0x7F, 0x48, 0x03]))):
        fram, chip = _make_fram(max_size=max_size)
        chip.rdid_response = rdid
        run(_setup_fram(fram))
        assert fram.verify_present() is True, hex(max_size)
        assert fram.initialized is True
        assert fram.pr._err_count == 0


def test_verify_present_false_leaves_the_driver_refusing_until_setup_succeeds_again() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.rdid_response = bytes([0xFF, 0xFF, 0xFF, 0xFF])  # the chip gone or its bus disturbed
    assert fram.verify_present() is False
    assert fram.initialized is False
    assert fram.get_values(bytearray(1), 0) is False
    chip.rdid_response = FakeMB85RS64V.RDID
    run(_setup_fram(fram))
    assert fram.verify_present() is True


def test_verify_present_before_setup_returns_false_and_logs_not_init() -> None:
    fram, chip = _make_fram()
    assert fram.verify_present() is False
    assert list(fram.pr.history)[-1] == code("E", "NOT_INIT")
    assert chip.rdid_count == 0


# ---------------------------------------------------------------------------
# get_values / set_values - guards (initialized, lock, range) and real data
# ---------------------------------------------------------------------------


def test_get_values_before_setup_returns_false() -> None:
    fram, _chip = _make_fram()

    async def scenario() -> bool:
        return fram.get_values(bytearray(4), 0)

    assert run(scenario()) is False


def test_get_values_out_of_range_returns_false() -> None:
    fram, _chip = _make_fram(max_size=0x2000)
    run(_setup_fram(fram))

    async def scenario() -> tuple[bool, bool]:
        neg = fram.get_values(bytearray(4), -1)
        over = fram.get_values(bytearray(4), 0x2000 - 2)
        return neg, over

    neg, over = run(scenario())
    assert neg is False
    assert over is False


def test_set_values_before_setup_returns_false() -> None:
    fram, _chip = _make_fram()

    async def scenario() -> bool:
        return fram.set_values(b"x", 0)

    assert run(scenario()) is False


def test_set_values_out_of_range_returns_false() -> None:
    fram, _chip = _make_fram(max_size=0x2000)
    run(_setup_fram(fram))

    async def scenario() -> tuple[bool, bool]:
        neg = fram.set_values(b"x", -1)
        over = fram.set_values(bytearray(4), 0x2000 - 2)
        return neg, over

    neg, over = run(scenario())
    assert neg is False
    assert over is False


def test_set_values_then_get_values_round_trip() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))

    async def scenario() -> bytearray:
        ok = fram.set_values(b"hello!!!", 0x10)
        assert ok is True
        buf = bytearray(8)
        ok = fram.get_values(buf, 0x10)
        assert ok is True
        return buf

    result = run(scenario())
    assert result == bytearray(b"hello!!!")
    assert bytes(chip.memory[0x10:0x18]) == b"hello!!!"


# ---------------------------------------------------------------------------
# _write() - write-enable-latch verification (the new bus-disturbance detection)
# ---------------------------------------------------------------------------


def test_write_aborts_and_does_not_touch_memory_when_wren_is_disturbed() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.drop_wren = True  # simulated bus disturbance: WREN opcode never actually latches

    async def scenario() -> bool:
        return fram.set_values(b"bad!", 0x00)

    ok = run(scenario())
    assert ok is False
    assert bytes(chip.memory[0x00:0x04]) == b"\x00\x00\x00\x00"  # untouched


def test_write_succeeds_normally_when_wrdi_is_not_disturbed() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))

    async def scenario() -> bool:
        return fram.set_values(b"ok!!", 0x00)

    assert run(scenario()) is True
    assert chip.wel is False  # WRDI cleared it as expected


def test_write_retries_wrdi_once_and_recovers_when_first_wrdi_is_disturbed() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    # WRITE's own datasheet-confirmed WEL auto-clear is disturbed too, so the first (disturbed)
    # WRDI genuinely has something to fail to clear, and the retry genuinely has something to fix.
    chip.disturb_write_autoclear = True
    chip.drop_next_wrdi = 1  # first WRDI attempt is disturbed, the retry is not

    async def scenario() -> bool:
        return fram.set_values(b"ok!!", 0x00)

    ok = run(scenario())
    assert ok is True  # the payload write itself still succeeded
    assert bytes(chip.memory[0x00:0x04]) == b"ok!!"
    assert chip.wel is False  # retry recovered the latch


def test_write_reports_data_written_even_if_wrdi_stays_stuck_after_retry() -> None:
    # Leaving WEL asserted is a housekeeping problem, not a "did the payload write happen"
    # problem - a stuck-set WEL after both attempts is only ever warned about, not treated as a
    # failed write (see asy_fram_driver.py's _write()).
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.disturb_write_autoclear = True  # so WEL genuinely has something to still be stuck at
    chip.drop_next_wrdi = 2  # both the original WRDI and the one retry are disturbed

    async def scenario() -> bool:
        return fram.set_values(b"ok!!", 0x00)

    ok = run(scenario())
    assert ok is True
    assert bytes(chip.memory[0x00:0x04]) == b"ok!!"
    assert chip.wel is True  # left stuck, but reported (not silently dropped)


async def _setup_fram(fram: FRAM_SPI) -> None:
    await fram.setup()


def test_a_write_lands_when_only_the_first_wren_is_dropped() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.drop_next_wren = 1
    chip.opcodes = []
    events = record_events(fram)
    assert run(_write_one(fram)) is True
    assert bytes(chip.memory[0x20:0x22]) == b"ok"
    assert chip.opcodes == [0x06, 0x05, 0x06, 0x05, 0x02, 0x04, 0x05]  # WREN, RDSR, WREN, RDSR, WRITE, WRDI, RDSR
    assert events == [("FRAM write enable latch set on the second WREN",)]
    assert fram.pr._err_count == 0  # a recovered transient spends no slot


def test_a_write_is_refused_when_both_wrens_are_dropped() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.drop_next_wren = 2
    assert run(_write_one(fram)) is False
    assert chip.drop_next_wren == 0  # the one retry was made
    assert bytes(chip.memory[0x20:0x22]) == b"\x00\x00"
    assert _count(fram, 0x80 + code("W", "FRAM_WEL_NOT_SET")) == 1


def test_set_write_protected_retries_a_dropped_wren_once() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.drop_next_wren = 1
    assert fram.set_write_protected(value=True) is True
    assert chip.status & 0x8C == 0x8C
    assert fram.pr._err_count == 0


def test_a_real_stuck_latch_on_a_live_chip_still_warns_and_succeeds() -> None:
    # A live chip's stuck latch, twice in a row: each write is stored with one warning.
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.disturb_write_autoclear = True
    for _write in range(2):
        chip.drop_next_wrdi = 2
        assert run(_write_one(fram)) is True
        assert bytes(chip.memory[0x20:0x22]) == b"ok"
        assert list(fram.pr.history)[-1] == 0x80 + code("W", "FRAM_WEL_STUCK")
    assert fram.initialized is True


# ---------------------------------------------------------------------------
# write protection - keep, RDSR-verified, returns bool
# ---------------------------------------------------------------------------


def test_setup_resyncs_wp_from_nonvolatile_hardware_state_over_a_stale_constructor_guess() -> None:
    # Regression for a real bug: WPEN/BP0/BP1 are nonvolatile FRAM cells, unlike WEL which resets at power-
    # on, so real hardware can already be write-protected from a previous session. setup() must trust the
    # real status register over the constructor's wp= guess in both directions.
    fram, chip = _make_fram(wp=False)
    chip.status = 0x8C  # hardware was actually left protected by an earlier session

    async def get() -> bool:
        return fram.get_write_protected()

    run(_setup_fram(fram))
    assert run(get()) is True

    fram2, chip2 = _make_fram(wp=True)
    chip2.status = 0x00  # hardware was actually left unprotected

    async def get2() -> bool:
        return fram2.get_write_protected()

    run(_setup_fram(fram2))
    assert run(get2()) is False


def test_write_protected_verified_round_trip() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))

    async def scenario() -> tuple[bool, bool, bool, bool]:
        set_true = fram.set_write_protected(value=True)
        get_true = fram.get_write_protected()
        set_false = fram.set_write_protected(value=False)
        get_false = fram.get_write_protected()
        return set_true, get_true, set_false, get_false

    set_true, get_true, set_false, get_false = run(scenario())
    assert (set_true, get_true, set_false, get_false) == (True, True, True, False)
    assert chip.status == 0x00  # WPEN/BP0/BP1 cleared, and WRSR's own WEL side effect cleared too


def test_write_protected_readback_mismatch_returns_false_and_does_not_update_cached_state() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.drop_wrsr = True  # simulated bus disturbance: WRSR's status byte never actually lands

    async def scenario() -> bool:
        return fram.set_write_protected(value=True)

    ok = run(scenario())
    assert ok is False
    assert (chip.status & 0x8C) == 0x00  # hardware never actually got protected

    async def get() -> bool:
        return fram.get_write_protected()

    assert run(get()) is False  # cached _wp correctly still reflects the failed attempt, not True


def test_set_write_protected_fails_cleanly_when_wren_is_disturbed() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.drop_wren = True  # simulated bus disturbance: WREN opcode never actually latches

    async def scenario() -> bool:
        return fram.set_write_protected(value=True)

    ok = run(scenario())
    assert ok is False
    assert (chip.status & 0x8C) == 0x00  # WRSR never even attempted - hardware untouched

    async def get() -> bool:
        return fram.get_write_protected()

    assert run(get()) is False  # cached _wp correctly still reflects the failed attempt


def test_write_protected_blocks_subsequent_writes() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))

    async def scenario() -> bool:
        assert fram.set_write_protected(value=True) is True
        return fram.set_values(b"nope", 0x00)

    ok = run(scenario())
    assert ok is False
    assert bytes(chip.memory[0x00:0x04]) == b"\x00\x00\x00\x00"


def test_get_write_protected_before_setup_returns_false() -> None:
    fram, _chip = _make_fram()

    async def scenario() -> bool:
        return fram.get_write_protected()

    assert run(scenario()) is False


def test_set_write_protected_before_setup_returns_false() -> None:
    fram, _chip = _make_fram()

    async def scenario() -> bool:
        return fram.set_write_protected(value=True)

    assert run(scenario()) is False


def test_wp_pin_drives_real_pin_and_get_reads_pin_not_cache() -> None:
    fram, chip = _make_fram(wp_pin=7)
    run(_setup_fram(fram))

    async def scenario() -> tuple[int | None, bool]:
        ok = fram.set_write_protected(value=True)
        assert fram._wp_pin is not None
        return fram._wp_pin.value(), ok

    pin_value, ok = run(scenario())
    assert ok is True
    assert pin_value == 0  # WP is active-low: protect=True drives the pin LOW to lock the status register
    assert chip.status & 0x8C == 0x8C  # hardware register still verified/updated too


def test_wp_pin_get_write_protected_reads_active_low_pin_correctly() -> None:
    fram, _chip = _make_fram(wp_pin=7)
    run(_setup_fram(fram))

    async def scenario() -> tuple[bool, bool]:
        fram.set_write_protected(value=True)
        protected = fram.get_write_protected()
        fram.set_write_protected(value=False)
        unprotected = fram.get_write_protected()
        return protected, unprotected

    protected, unprotected = run(scenario())
    assert protected is True
    assert unprotected is False


def test_wp_pin_protection_can_be_toggled_off_again_after_being_enabled() -> None:
    # Regression for a real bug: per the datasheet's write-protect table, WEL=1/WPEN=1/WP=0 makes the status
    # register itself unwritable, so a wp_pin left low from an earlier protect=True call silently blocked
    # every later WRSR, including the one meant to turn protection off - a permanent lock-in.
    #
    # Multiple round trips here, not just one, prove it is not a one-shot fluke.
    fram, chip = _make_fram(wp_pin=7)
    run(_setup_fram(fram))

    async def toggle(*, value: bool) -> bool:
        return fram.set_write_protected(value=value)

    for value in (True, False, True, False):
        assert run(toggle(value=value)) is True
        assert fram._wp_pin is not None
        assert fram._wp_pin.value() == (0 if value else 1)  # WP active-low
        assert (chip.status & 0x8C) == (0x8C if value else 0x00)


def test_wp_pin_restored_to_prior_asserted_level_when_wrsr_readback_fails() -> None:
    # Regression: set_write_protected() deasserts WP before attempting WRSR, so the register's own WP-pin
    # lock does not block that very WRSR, and must restore the pin on failure rather than leave it
    # deasserted - which would silently unlock a status register that is actually still protected.
    fram, chip = _make_fram(wp_pin=7)
    run(_setup_fram(fram))

    async def protect() -> bool:
        return fram.set_write_protected(value=True)

    assert run(protect()) is True
    assert fram._wp_pin is not None
    assert fram._wp_pin.value() == 0  # WP asserted (active-low) - protection genuinely in effect
    chip.drop_wrsr = True  # simulated bus disturbance: WRSR's status byte never actually lands

    async def unprotect() -> bool:
        return fram.set_write_protected(value=False)

    ok = run(unprotect())
    assert ok is False
    assert fram._wp_pin.value() == 0  # restored to asserted - matches hardware still being protected
    assert (chip.status & 0x8C) == 0x8C  # hardware genuinely still protected


async def _write_one(fram: FRAM_SPI, data: bytes = b"ok", addr: int = 0x20) -> bool:
    return fram.set_values(data, addr)


def test_a_stuck_latch_with_a_mismatched_readback_persists_only_the_fault() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.drop_wrsr = True  # the readback keeps the old WP bits
    chip.disturb_wrsr_autoclear = True
    chip.drop_next_wrdi = 2  # and the latch stays set through both WRDIs
    assert fram.set_write_protected(value=True) is False
    assert _count(fram, code("E", "FRAM_WP_MISMATCH")) == 1
    assert _count(fram, 0x80 + code("W", "FRAM_WEL_STUCK")) == 0
    assert fram.pr._err_count == 1


# ---------------------------------------------------------------------------
# _setup_addr_buffer - pure function, both address-width branches
# ---------------------------------------------------------------------------


def test_setup_addr_buffer_two_byte_address() -> None:
    fram, _chip = _make_fram(max_size=0x2000)
    buf = fram._setup_addr_buffer(0x1234, 0x03)
    assert buf == bytearray([0x03, 0x12, 0x34])


def test_setup_addr_buffer_three_byte_address_for_larger_chips() -> None:
    fram, _chip = _make_fram(max_size=0x20000)
    buf = fram._setup_addr_buffer(0x012345, 0x03)
    assert buf == bytearray([0x03, 0x01, 0x23, 0x45])


# ---------------------------------------------------------------------------
# set_write_protected() - shares _write()'s WEL-stuck-after-retry housekeeping
# ---------------------------------------------------------------------------


def test_write_protected_still_reports_success_even_if_wel_stays_stuck_after_retry() -> None:
    # Mirrors test_write_reports_data_written_even_if_wrdi_stays_stuck_after_retry: a stuck WEL
    # is a housekeeping problem, not a "did the protection change happen" problem.
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.disturb_wrsr_autoclear = True
    chip.drop_next_wrdi = 2  # both the original WRDI and the one retry are disturbed

    async def scenario() -> bool:
        return fram.set_write_protected(value=True)

    ok = run(scenario())
    assert ok is True
    assert chip.status & 0x8C == 0x8C  # protection itself was still applied and verified
    assert chip.wel is True  # left stuck, but reported (not silently dropped)


# ---------------------------------------------------------------------------
# Configuration matrix - constructor parameters, valid combos and edge/invalid values
# ---------------------------------------------------------------------------


def test_wp_and_wp_pin_combinations_all_construct_and_setup_cleanly() -> None:
    # All 4 combinations of the two independent wp/wp_pin parameters - each on its own is covered elsewhere;
    # this locks in that every pairing constructs and sets up without error, with the pin in the datasheet-
    # correct state.
    #
    # setup() re-syncs _wp from the real nonvolatile status register rather than trusting the constructor,
    # so `wp` here is what the simulated hardware is seeded to hold, not a constructor passthrough.
    for wp in (False, True):
        for wp_pin in (None, 7):
            fram, chip = _make_fram(wp=wp, wp_pin=wp_pin)
            chip.status = 0x8C if wp else 0x00
            run(_setup_fram(fram))
            assert fram.initialized is True
            if wp_pin is None:
                assert fram._wp_pin is None
            else:
                assert fram._wp_pin is not None
                assert fram._wp_pin.value() == (0 if wp else 1)  # WP active-low


def test_max_size_boundary_values_select_the_correct_address_width() -> None:
    # Exact boundary at the 2-byte/3-byte address-header transition (0xFFFF/0x10000), plus the
    # smallest and a much larger value - not just "some value on each side" as the earlier tests
    # already covered with 0x2000/0x20000.
    for max_size, expect_4_byte_header in ((0x1, False), (0xFFFF, False), (0x10000, True), (0x1000000, True)):
        fram, _chip = _make_fram(max_size=max_size)
        buf = fram._setup_addr_buffer(0, 0x03)
        assert len(buf) == (4 if expect_4_byte_header else 3)


def test_max_size_zero_or_negative_raises_at_setup_as_an_unrecognized_size() -> None:
    # Not a validated constructor parameter (int, enforced by the type system alone) - but setup()'s
    # device-ID check is keyed by max_size (see _KNOWN_PRODUCT_IDS), so a nonsensical value now fails
    # loudly here instead of silently completing setup() and only rejecting every access afterward.
    for max_size in (0, -1, -100):
        fram, _chip = _make_fram(max_size=max_size)
        try:
            run(_setup_fram(fram))
            raised = False
        except ValueError:
            raised = True
        assert raised
        assert fram.initialized is False


def test_unrecognized_max_size_raises_at_setup_regardless_of_wp_settings() -> None:
    # Several edge values together, not one at a time: an unrecognized max_size alongside a real wp/wp_pin
    # configuration. _check_device_id(), now keyed by max_size, runs before any status-register handling in
    # setup(), so it must raise the same way whatever wp/wp_pin are - no interaction between them.
    fram, chip = _make_fram(max_size=-1, wp=True, wp_pin=7)
    chip.status = 0x8C
    try:
        run(_setup_fram(fram))
        raised = False
    except ValueError:
        raised = True
    assert raised
    assert fram.initialized is False


# ---------------------------------------------------------------------------
# Construction errors raise at boot (asy_spi_driver.py's contract); a bus that goes down later is
# reported by status, never raised.
# ---------------------------------------------------------------------------


def test_construction_with_an_out_of_range_wp_pin_raises_uncaught_at_boot() -> None:
    # __init__ constructs a real Pin object for wp_pin - a one-time at-boot misconfiguration is allowed to
    # raise loudly rather than silently produce a permanently nonfunctional driver, the carve-out
    # asy_spi_driver.py already established. 99 is outside the real RP2040's GPIO0-28 range.
    bus = _make_bus()
    try:
        FRAM_SPI(bus, 1, logger=PrintLogHistory(), wp_pin=99)
        raised = False
    except ValueError:
        raised = True
    assert raised


def test_construction_with_an_out_of_range_spi_cs_raises_uncaught_at_boot() -> None:
    # Same carve-out, for the required spi_cs parameter instead of the optional wp_pin.
    bus = _make_bus()
    try:
        FRAM_SPI(bus, 99, logger=PrintLogHistory())
        raised = False
    except ValueError:
        raised = True
    assert raised


def test_bus_deinit_mid_operation_raises_uncaught_runtimeerror() -> None:
    # A bus deinitialized under a set-up FRAM_SPI: the next operation's begin() raises configure()'s RuntimeError, uncaught
    # here (asy_spi_driver.py's contract: the caller's responsibility). No runtime path calls deinit() (C.3).
    fram, _chip = _make_fram()
    run(_setup_fram(fram))
    fram._spidev.spi.deinit()

    async def scenario() -> bool:
        fram.begin()
        return fram.get_values(bytearray(1), 0)

    try:
        run(scenario())
        raised = ""
    except RuntimeError as e:
        raised = str(e)
    assert raised == "SPI bus not initialized - call init() first"


def test_setup_raises_when_the_bus_is_down() -> None:
    fram, chip = _make_fram()
    fram._spidev.spi.deinit()
    try:
        run(_setup_fram(fram))
        message = ""
    except RuntimeError as e:
        message = str(e)
    assert message == "SPI bus not initialized - call init() first"
    assert fram.initialized is False
    assert not [entry for entry in chip.log if entry[0] != "deinit"]  # no RDID was clocked


# ---------------------------------------------------------------------------
# Detection boundary - what this layer cannot catch, by design (not a bug)
# ---------------------------------------------------------------------------


def test_corrupted_write_payload_bytes_are_undetectable_at_this_layer_by_design() -> None:
    # This layer verifies opcodes, latches and device identity, never the payload bytes - raw SPI has no
    # data-integrity check, which is why asy_fram_manager.py's CRC and dual copies exist one layer up.
    # Proven, not asserted: a payload byte landing wrong on the wire still reports a successful write.
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.corrupt_next_write_data = b"XXXX"  # what actually lands, regardless of what's sent

    async def scenario() -> bool:
        return fram.set_values(b"good", 0x00)

    ok = run(scenario())
    assert ok is True  # the driver reports success - it has no way to know otherwise
    assert bytes(chip.memory[0x00:0x04]) == b"XXXX"  # but the real stored bytes are wrong


# ---------------------------------------------------------------------------
# Integration - real asy_print_log.PrintLogHistory, real asy_base_classes.Lockable concurrency/cancellation
# ---------------------------------------------------------------------------


def test_works_correctly_with_the_real_printloghistory_logger_used_in_production() -> None:
    # FRAMManager passes its own real PrintLogHistory as logger in production, shared with every chunk it
    # owns - this confirms doing so does not interfere with FRAM_SPI's behavior. The `logger` parameter is
    # typed PrintLogHistory rather than the narrower PrintLog precisely because it calls err_s()/wrn_s().
    bus = _make_bus()
    logger = PrintLogHistory(history_length=5)
    fram = FRAM_SPI(bus, 1, logger=logger, max_size=0x2000)

    async def scenario() -> bool:
        await fram.setup()
        if not fram.set_values(b"hi", 0):
            return False
        buf = bytearray(2)
        if not fram.get_values(buf, 0):
            return False
        return bytes(buf) == b"hi"

    assert run(scenario()) is True


# ---------------------------------------------------------------------------
# Persisted logging - err_s()/wrn_s() for the genuinely actionable hardware-fault paths (not initialized,
# invalid address range, WEL did not set or clear, write-protect readback mismatch); the routine
# caller-contract signals stay on the plain, non-persisted err()/wrn().
# ---------------------------------------------------------------------------


def test_get_write_protected_before_setup_logs_a_persisted_error() -> None:
    fram, _chip = _make_fram()

    async def scenario() -> bool:
        return fram.get_write_protected()

    assert run(scenario()) is False
    assert fram.pr._err_count == 1
    assert list(fram.pr.history)[-1] == code("E", "NOT_INIT")


def test_get_values_before_setup_logs_a_persisted_error() -> None:
    fram, _chip = _make_fram()

    async def scenario() -> bool:
        return fram.get_values(bytearray(4), 0)

    assert run(scenario()) is False
    assert fram.pr._err_count == 1
    assert code("E", "NOT_INIT") in fram.pr.history


def test_get_values_out_of_range_logs_a_persisted_error() -> None:
    fram, _chip = _make_fram()
    run(_setup_fram(fram))

    async def scenario() -> None:
        fram.get_values(bytearray(4), -1)

    run(scenario())
    assert fram.pr._err_count == 1
    assert code("E", "BAD_ARG") in fram.pr.history


def test_set_values_before_setup_logs_a_persisted_error() -> None:
    fram, _chip = _make_fram()

    async def scenario() -> bool:
        return fram.set_values(b"x", 0)

    assert run(scenario()) is False
    assert fram.pr._err_count == 1
    assert code("E", "NOT_INIT") in fram.pr.history


def test_set_values_out_of_range_logs_a_persisted_error() -> None:
    fram, _chip = _make_fram()
    run(_setup_fram(fram))

    async def scenario() -> None:
        fram.set_values(b"x", -1)

    run(scenario())
    assert fram.pr._err_count == 1
    assert code("E", "BAD_ARG") in fram.pr.history


def test_set_write_protected_before_setup_logs_a_persisted_error() -> None:
    fram, _chip = _make_fram()

    async def scenario() -> bool:
        return fram.set_write_protected(value=True)

    assert run(scenario()) is False
    assert fram.pr._err_count == 1
    assert code("E", "NOT_INIT") in fram.pr.history


def test_write_protected_readback_mismatch_logs_a_persisted_error() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.drop_wrsr = True  # simulated bus disturbance: WRSR's status byte never actually lands

    async def scenario() -> bool:
        return fram.set_write_protected(value=True)

    assert run(scenario()) is False
    assert (fram.pr._err_count, _count(fram, code("E", "FRAM_WP_MISMATCH"))) == (1, 1)


def test_write_wel_did_not_set_logs_a_persisted_warning() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.drop_wren = True  # simulated bus disturbance: WREN opcode never actually latches

    async def scenario() -> bool:
        return fram.set_values(b"bad!", 0x00)

    assert run(scenario()) is False
    assert (fram.pr._err_count, _count(fram, 0x80 + code("W", "FRAM_WEL_NOT_SET"))) == (1, 1)  # wrn_s()'s history entries are offset by _NO_WRN (0x80)


def test_set_write_protected_wel_did_not_set_logs_a_persisted_warning() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.drop_wren = True  # simulated bus disturbance: WREN opcode never actually latches

    async def scenario() -> bool:
        return fram.set_write_protected(value=True)

    assert run(scenario()) is False
    assert (fram.pr._err_count, _count(fram, 0x80 + code("W", "FRAM_WEL_NOT_SET"))) == (1, 1)  # wrn_s()'s history entries are offset by _NO_WRN (0x80)


def test_wrdi_stuck_after_retry_logs_a_persisted_warning() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.disturb_write_autoclear = True
    chip.drop_next_wrdi = 2  # both the original WRDI and the one retry are disturbed

    async def scenario() -> bool:
        return fram.set_values(b"ok!!", 0x00)

    ok = run(scenario())
    assert ok is True  # the payload write itself still succeeded, only WEL housekeeping is stuck
    assert (fram.pr._err_count, _count(fram, 0x80 + code("W", "FRAM_WEL_STUCK"))) == (1, 1)  # wrn_s()'s history entries are offset by _NO_WRN (0x80)


def test_a_write_against_the_protected_chip_is_persisted() -> None:
    # "Currently write protected": a benign, expected refusal, as the manager's "communication paused", persisted.
    fram, _chip = _make_fram()
    run(_setup_fram(fram))
    assert fram.set_write_protected(value=True) is True
    assert fram.set_values(b"x", 0) is False
    assert fram.pr._err_count == 1
    log = run(fram.pr.get_log())[fram.pr.name]
    assert (log["ErrNum"][-1], log["ErrType"][-1]) == (code("W", "FRAM_WRITE_PROTECTED"), "W")


# ---------------------------------------------------------------------------
# Bus-hazard coverage moved from tests/test_bus_hazard_multi_device.py (SPECIFICATION.md Part
# C.8): FRAM is SPI, no address/bus-sharing concept, so same-device concurrency is its whole slice: a read and a write
# from two tasks, each command whole between their scheduler turns, with a real data-integrity check.
# ---------------------------------------------------------------------------

_HAZARD_READ_REGION = (0x0000, 16)  # (start_address, length) - never touched by the writer below
_HAZARD_WRITE_REGION = (0x1000, 16)  # disjoint from the read region, well within the 0x2000 chip's range
_HAZARD_SEED_PATTERN = bytes(range(16))  # 0x00..0x0F - fixed, known, easy to spot corruption in
_HAZARD_WRITE_PATTERN = bytes(range(0xF0, 0x100))  # 0xF0..0xFF - deliberately distinct from the seed


def test_same_device_concurrent_read_and_write_never_corrupt_each_other() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.memory[_HAZARD_READ_REGION[0] : _HAZARD_READ_REGION[0] + _HAZARD_READ_REGION[1]] = _HAZARD_SEED_PATTERN

    read_iterations = 20
    reads_completed = 0
    write_completed = False
    read_mismatches: list[str] = []
    first_read_done = asyncio.Event()

    async def reader() -> None:
        nonlocal reads_completed
        buf = bytearray(_HAZARD_READ_REGION[1])
        for i in range(read_iterations):
            ok = fram.get_values(buf, addr_start=_HAZARD_READ_REGION[0])
            if not ok or bytes(buf) != _HAZARD_SEED_PATTERN:
                read_mismatches.append(f"iter {i}: ok={ok} got={bytes(buf).hex()} expected={_HAZARD_SEED_PATTERN.hex()}")
            reads_completed += 1
            first_read_done.set()
            await asyncio.sleep(0)  # the writer's turn comes between two whole reads

    async def writer() -> None:
        nonlocal write_completed
        await first_read_done.wait()
        ok = fram.set_values(_HAZARD_WRITE_PATTERN, addr_start=_HAZARD_WRITE_REGION[0])
        assert ok, "FRAM write failed outright under concurrent read load"
        write_completed = True

    async def scenario() -> None:
        await asyncio.gather(reader(), writer())

    run(scenario())

    assert reads_completed == read_iterations
    assert write_completed
    assert not read_mismatches, f"{len(read_mismatches)} corrupted/torn read(s) under concurrent write: {read_mismatches[:5]}"
    written_back = bytes(chip.memory[_HAZARD_WRITE_REGION[0] : _HAZARD_WRITE_REGION[0] + _HAZARD_WRITE_REGION[1]])
    assert written_back == _HAZARD_WRITE_PATTERN, f"write region shows {written_back.hex()}, expected {_HAZARD_WRITE_PATTERN.hex()} - torn/corrupted write"


def record_events(fram: FRAM_SPI) -> "list[tuple[object, ...]]":
    recorded: list[tuple[object, ...]] = []
    original = fram.pr.evt

    def capture(*args: object, sep: str = " ", end: str = "\n") -> None:
        recorded.append(args)
        original(*args, sep=sep, end=end)

    fram.pr.evt = capture  # type: ignore[method-assign]
    return recorded


# The three write-path warnings: same number, same message, logged once, from the same public
# entry point - whichever layer actually decides them.


def record_warnings(fram: FRAM_SPI) -> "list[tuple[tuple[object, ...], int]]":
    recorded: list[tuple[tuple[object, ...], int]] = []
    original = fram.pr.wrn_s

    def capture(*args: object, wrnno: int = 0, sep: str = " ", end: str = "\n") -> None:
        recorded.append((args, wrnno))
        original(*args, wrnno=wrnno, sep=sep, end=end)

    fram.pr.wrn_s = capture  # type: ignore[method-assign]
    return recorded


def test_write_protected_warning_keeps_its_number_and_message() -> None:
    fram, _chip = _make_fram()
    run(_setup_fram(fram))
    assert fram.set_write_protected(value=True) is True
    recorded = record_warnings(fram)

    async def scenario() -> bool:
        return fram.set_values(b"x", 0)

    assert run(scenario()) is False
    assert recorded == [(("FRAM currently write protected.",), code("W", "FRAM_WRITE_PROTECTED"))]


def test_write_enable_latch_warning_keeps_its_number_and_message() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.drop_wren = True  # simulated bus disturbance: WREN opcode never actually latches
    recorded = record_warnings(fram)

    async def scenario() -> bool:
        return fram.set_values(b"bad!", 0x00)

    assert run(scenario()) is False
    assert recorded == [(("FRAM write enable latch did not set, aborting write.",), code("W", "FRAM_WEL_NOT_SET"))]


def test_wrdi_stuck_warning_keeps_its_number_and_message() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.disturb_write_autoclear = True
    chip.drop_next_wrdi = 2  # both the original WRDI and the one retry are disturbed
    recorded = record_warnings(fram)

    async def scenario() -> bool:
        return fram.set_values(b"ok!!", 0x00)

    assert run(scenario()) is True  # the payload landed; only the WEL housekeeping is stuck
    assert recorded == [(("FRAM write enable latch did not clear after WRDI retry.",), code("W", "FRAM_WEL_STUCK"))]


# ---------------------------------------------------------------------------
# The two-lock entry/exit itself. __aenter__ takes the driver's own lock and THEN the bus lock, so
# each half has a failure mode of its own that no operation-level test reaches.
# ---------------------------------------------------------------------------


def test_get_and_set_values_are_plain_calls_with_no_session_to_take() -> None:
    # The command functions run whole on the caller's step: no lock, session or yield around them (SPECIFICATION.md C.8).
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    assert fram.set_values(b"\x11\x22", 0x10) is True
    buf = bytearray(2)
    assert fram.get_values(buf, 0x10) is True
    assert buf == bytearray(b"\x11\x22") == chip.memory[0x10:0x12]
    assert not hasattr(fram, "__aenter__")



# ---------------------------------------------------------------------------
# The latch checks read WEL by its own bit, the bus speed, the range ends and the console lines
# ---------------------------------------------------------------------------


def test_the_fram_bus_runs_at_8_mhz() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    assert chip.baudrate == 8_000_000


def test_a_continuation_code_above_fujitsus_does_not_identify() -> None:
    for cont in (0x80, 0xFF):
        fram, chip = _make_fram()
        chip.rdid_response = bytes([0x04, cont, 0x03, 0x02])
        try:
            run(_setup_fram(fram))
            raised = False
        except OSError:
            raised = True
        assert raised, hex(cont)


def test_a_transfer_ending_on_the_last_byte_is_in_range() -> None:
    fram, chip = _make_fram(max_size=0x2000)
    run(_setup_fram(fram))
    assert fram.set_values(b"\x5a\xa5", 0x2000 - 2) is True
    buf = bytearray(2)
    assert fram.get_values(buf, 0x2000 - 2) is True
    assert buf == bytearray(b"\x5a\xa5") == chip.memory[0x1FFE:0x2000]


def test_a_clean_write_and_a_clean_protect_log_only_their_result() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    events = record_events(fram)
    assert run(_write_one(fram)) is True
    assert events == []
    chip.opcodes = []
    assert fram.set_write_protected(value=True) is True
    assert chip.opcodes == [0x06, 0x05, 0x01, 0x05, 0x04, 0x05]  # WREN, RDSR, WRSR, RDSR, WRDI, RDSR
    assert events == [("FRAM Write Protection set to", True)]


def test_a_stuck_latch_after_a_write_warns_without_a_retry_event() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.disturb_write_autoclear = True
    chip.drop_next_wrdi = 2
    events = record_events(fram)
    warnings = record_warnings(fram)
    assert run(_write_one(fram)) is True
    assert events == []
    assert warnings == [(("FRAM write enable latch did not clear after WRDI retry.",), code("W", "FRAM_WEL_STUCK"))]


def test_a_stuck_latch_after_a_protect_warns_once_and_applies_it() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.disturb_wrsr_autoclear = True
    chip.drop_next_wrdi = 2
    events = record_events(fram)
    warnings = record_warnings(fram)
    assert fram.set_write_protected(value=True) is True
    assert warnings == [(("FRAM write enable latch did not clear after WRDI retry.",), code("W", "FRAM_WEL_STUCK"))]
    assert events == [("FRAM Write Protection set to", True)]


def test_a_protect_readback_mismatch_logs_no_retry_event() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.drop_wrsr = True
    events = record_events(fram)
    assert fram.set_write_protected(value=True) is False
    assert events == []
    assert _count(fram, code("E", "FRAM_WP_MISMATCH")) == 1


def test_a_protect_on_the_second_wren_logs_the_retry_event() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.drop_next_wren = 1
    events = record_events(fram)
    assert fram.set_write_protected(value=True) is True
    assert events == [("FRAM write enable latch set on the second WREN",), ("FRAM Write Protection set to", True)]


def test_the_latch_is_read_by_its_own_bit_while_the_protection_bits_are_set() -> None:
    # Status 0x8C (WPEN, BP1, BP0) with WEL clear: a check on the whole byte would read a latch that is not there.
    fram, chip = _make_fram()
    chip.status = 0x8C
    run(_setup_fram(fram))
    chip.drop_next_wren = 1
    events = record_events(fram)
    assert fram.set_write_protected(value=False) is True
    assert chip.status == 0x00
    assert events == [("FRAM write enable latch set on the second WREN",), ("FRAM Write Protection set to", False)]
    chip.status = 0x8C
    fram._wp = True
    chip.drop_next_wren = 2
    warnings = record_warnings(fram)
    assert fram.set_write_protected(value=False) is False
    assert warnings == [(("FRAM write enable latch did not set, write protection not changed.",), code("W", "FRAM_WEL_NOT_SET"))]
    assert _count(fram, code("E", "FRAM_WP_MISMATCH")) == 0
    chip.drop_next_wren = 0
    chip.status = 0x00
    fram._wp = False
    chip.disturb_wrsr_autoclear = True
    chip.drop_next_wrdi = 1  # the latch clears on the retry, with the protection bits now set
    warnings.clear()
    assert fram.set_write_protected(value=True) is True
    assert chip.status == 0x8C
    assert warnings == []


def test_a_held_bus_refuses_protect_and_re_probe_without_touching_the_chip() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    lock = fram._spidev.session_lock

    async def scenario() -> tuple[bool, bool]:
        await lock.acquire()
        try:
            return fram.set_write_protected(value=True), fram.verify_present()
        finally:
            lock.release()

    chip.opcodes = []
    assert run(scenario()) == (False, False)
    assert chip.opcodes == []
    assert chip.status == 0x00
    assert fram.initialized is True
    assert list(fram.pr.history)[-1] == code("E", "UNEXPECTED")
    assert fram.pr._err_count == 2  # a repeated code is counted but spends no new history slot


def test_a_manufacturer_id_below_fujitsus_does_not_identify() -> None:
    for manf in (0x00, 0x03):
        fram, chip = _make_fram()
        chip.rdid_response = bytes([manf, 0x7F, 0x03, 0x02])
        try:
            run(_setup_fram(fram))
            raised = False
        except OSError:
            raised = True
        assert raised, hex(manf)


def test_a_refused_write_enable_sends_no_write_and_no_wrsr() -> None:
    fram, chip = _make_fram(wp_pin=7)
    run(_setup_fram(fram))
    chip.drop_wren = True
    chip.opcodes = []
    assert run(_write_one(fram)) is False
    assert fram.set_write_protected(value=True) is False
    assert chip.opcodes == [0x06, 0x05, 0x06, 0x05] * 2  # WREN, RDSR, twice per call, nothing after
    assert chip.write_transactions == 0
    assert fram._wp_pin is not None
    assert fram._wp_pin.value() == 1  # WP never deasserted for a WRSR that was not sent


def test_get_values_without_an_address_reads_from_address_0() -> None:
    fram, chip = _make_fram()
    run(_setup_fram(fram))
    chip.memory[0:2] = b"\x12\x34"
    buf = bytearray(2)
    assert fram.get_values(buf) is True
    assert buf == bytearray(b"\x12\x34")

if __name__ == "__main__":
    import microtest

    microtest.run(globals())
