"""BMP3XX driver and reader against the fake I2C bus: identification and calibration, the measurement cycle and its
conversion wait, oversampling and filter settings, the config setters and their recovery, and the logged error ladder."""

import asyncio
import errno as errno_mod
import struct

from _async_harness import cancel, run
from _error_codes import code
from _fake_time import UTCValid
from _fake_timer_arm import RaiseOnArm
from _fast_sleep import FastAsyncSleep
from _fram_builders import make_fram_manager
from _recording_print import record_prints
from _schema_cases import declared_fields, domain_cases
from _src_schema import src_schema
from _tmp_scratch import TmpScratch
from _write_counters import WriteCountingOpen
from machine import I2C as FakeI2C
from machine import Timer as FakeTimer

import asy_bmp3xx_driver
import asy_config_manager
from asy_bmp3xx_driver import BMP3XX, BMP3XX_I2C, BMP3XX_Reader
from asy_config_manager import schema_names
from asy_i2c_driver import I2C
from asy_print_log import LogConfig, PrintLogHistoryStore

try:
    from typing import TYPE_CHECKING
except ImportError:  # typing isn't available on the real MicroPython test interpreter
    TYPE_CHECKING = False

if TYPE_CHECKING:
    from typing_extensions import Self

    from asy_bmp3xx_driver import BMPResults  # (pressure, temperature, timestamp), the driver's own alias
    from asy_config_manager import ConfigSchema, WriteValidity
    from asy_i2c_driver import I2CDevice
    from asy_print_log import ErrorLog

# BMP388/390 register map and encodings copied from BST-BMP388-DS001 (sections 3.4 and 4.3) and BST-BMP390-DS002:
# an independent oracle, not the driver's const() values; the project's own values below are read from its source.
_BMP388_CHIP_ID = 0x50  # BMP388 datasheet Table 24; BMP384 reports the same (DS003 Table 24)
_BMP390_CHIP_ID = 0x60  # BMP390 datasheet Table 25
_REGISTER_CHIPID = 0x00  # DS001 §4.3.1
_REGISTER_ERR = 0x02  # DS001 §4.3.2
_REGISTER_STATUS = 0x03  # DS001 §4.3.3
_REGISTER_PRESSUREDATA = 0x04  # DS001 §4.3.4
_REGISTER_CONTROL = 0x1B  # DS001 §4.3.16, PWR_CTRL
_REGISTER_OSR = 0x1C  # DS001 §4.3.17
_REGISTER_CONFIG = 0x1F  # DS001 §4.3.20
_REGISTER_CAL_DATA = 0x31  # DS001 §4.3.21, Table 23 NVM_PAR_T1
_REGISTER_CMD = 0x7E  # DS001 §4.3.22
_OSR_SETTINGS = (1, 2, 4, 8, 16, 32)  # DS001 §3.4.1-3.4.2, Tables 6-7: encodings 000-101
_IIR_SETTINGS = (0, 1, 3, 7, 15, 31, 63, 127)  # DS001 §4.3.20, Table 44: iir_filter 000-111
_BOSCH_RESET_SETTLE_MS = 2  # Bosch's reference bmp3_soft_reset(); DS001 4.3.22 gives no settle for 0xB6
# DS001/DS002/DS003 Table 22: (osrs_p, osrs_t, typical ms, maximum ms) per named setting.
_TABLE_22 = ((1, 1, 4.82, 5.70), (2, 1, 6.84, 7.96), (4, 1, 10.88, 12.48), (8, 1, 18.69, 21.53), (16, 2, 37.14, 41.89), (32, 2, 69.46, 78.09))


_EVENT_WAIT_S = 1


_ADDR = 0x77

# A fixed, reproducible calibration/ADC dataset for the _read() correctness tests: raw NVM bytes
# within each field's real byte width (format "<HHbhhbbHHbbhbb"), plus a matching expected
# (pressure_hpa, temperature) pair computed independently via the Bosch formula (sec 9.1-9.3).
_CAL_RAW = bytes(
    struct.pack(
        "<HHbhhbbHHbbhbb",
        28617,  # T1
        26074,  # T2
        -10,  # T3
        -3944,  # P1
        -10416,  # P2
        26,  # P3
        0,  # P4
        30462,  # P5
        120,  # P6
        4,  # P7
        0,  # P8
        4285,  # P9
        22,  # P10
        -60,  # P11
    ),
)
_ADC_P = 8300000
_ADC_T = 8500000
_EXPECTED_TEMPERATURE = 28.460795242070162
_EXPECTED_PRESSURE_HPA = 713.765147356092


class _SleepRecorder:
    # Records every asyncio.sleep()/sleep_ms() as (form, value) and still sleeps it for real; both names are
    # process-wide, so they are restored however the block exits.
    def __enter__(self) -> "Self":
        self.calls: list[tuple[str, float]] = []
        self._real = (asyncio.sleep, asyncio.sleep_ms)
        real_sleep, real_sleep_ms = self._real

        async def _recorded(seconds: float) -> None:
            self.calls.append(("sleep", seconds))
            await real_sleep(seconds)

        async def _recorded_ms(ms: int) -> None:
            self.calls.append(("sleep_ms", ms))
            await real_sleep_ms(ms)

        asyncio.sleep = _recorded  # type: ignore[assignment]  # a recorder patched in, restored on exit
        asyncio.sleep_ms = _recorded_ms  # type: ignore[assignment]  # likewise, for the millisecond form
        return self

    def __exit__(self, *exc_info: object) -> None:
        asyncio.sleep, asyncio.sleep_ms = self._real


class _BadBurstRead:
    # The STATUS-and-data burst answers None (no bus); every other register read still goes to the fake bus, so
    # _read() gets past its trigger and conversion wait to the burst's guard.
    def __init__(self, bmp: BMP3XX_I2C) -> None:
        self._device = bmp._i2c_bmp3xx.i2c_device

    def __enter__(self) -> "Self":
        self._real = self._device.get_register_bytes

        async def _patched(reg_addr: int, length: int, addrsize: "int | None" = None) -> "bytes | None":
            if reg_addr == _REGISTER_STATUS:
                return None
            return await self._real(reg_addr, length, addrsize)

        self._device.get_register_bytes = _patched  # type: ignore[method-assign]  # deliberate monkeypatch, not a real caller mismatch
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._device.get_register_bytes = self._real  # type: ignore[method-assign]


def _accepts_and_refuses_the_next_id(chip_id: int) -> None:
    # setup() reads CHIP_ID once and keeps the seeded calibration (T1 * 2**8, P5 * 2**3, DS001 §9.1); the ID one
    # above, which no BMP3xx reports, is refused.
    i2c, bmp = ready_bmp()
    seed_chip_id(i2c, chip_id)
    seed_calibration(i2c)
    run(bmp.setup())
    assert _register_reads(i2c, _REGISTER_CHIPID) == 1
    assert bmp._temp_calib[0] == 28617 * 256
    assert bmp._pressure_calib[4] == 30462 * 8
    i2c, bmp = ready_bmp()
    seed_chip_id(i2c, chip_id + 1)
    seed_calibration(i2c)
    try:
        run(bmp.setup())
        message = ""
    except RuntimeError as e:
        message = str(e)
    assert message == "failed to find BMP3XX, chip ID " + hex(chip_id + 1)


def _adc_to_data6(adc_p: int, adc_t: int) -> bytes:
    # PRESSUREDATA burst layout: P_XLSB, P_LSB, P_MSB, T_XLSB, T_LSB, T_MSB (datasheet sec 4.3.4/4.3.5).
    def triplet(v: int) -> bytes:
        return bytes([v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF])

    return triplet(adc_p) + triplet(adc_t)


def _count(reader: BMP3XX_Reader, kind: str, name: str) -> int:
    log = run(reader.get_error_counter())["BMP3XX"]
    return sum(1 for i in range(len(log["ErrNum"])) if log["ErrType"][i] == kind and log["ErrNum"][i] == code(kind, name))


def _count_forced_mode_triggers(i2c: I2C) -> int:
    return sum(
        1
        for entry in fake(i2c).log
        if entry[0] == "writeto" and entry[1] == _ADDR and entry[2] == bytes([_REGISTER_CONTROL, 0x13])
    )


def _cycle(reader: BMP3XX_Reader) -> bool:
    return run(reader._error_check(run(reader._read_bmp())))


def _healthy_reader(name: str, **stored: "int | float") -> "tuple[I2C, BMP3XX_Reader]":
    # A reader past _init_bmp() on a healthy chip, its stored config written first.
    i2c, reader = _make_clean_reader(name)
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    if stored:
        ok, results = run(reader.cfgmgr.write_config(dict(stored)))
        assert ok is True and all(r == "Valid" for r in results.values()), results
    assert run(reader._init_bmp()) is True
    return i2c, reader


def _make_bmp(address: int = _ADDR) -> "tuple[I2C, BMP3XX_I2C]":
    i2c = _make_i2c()
    fake(i2c).register_device(address)
    return i2c, BMP3XX_I2C(i2c, address=address)


def _make_clean_reader(name: str, max_module_error: int = 5) -> "tuple[I2C, BMP3XX_Reader]":
    # Unlike _make_reader() above, the bus starts untouched (no nak_addresses/busy) - individual
    # tests seed exactly the registers they need for setup()/reads to succeed.
    i2c = _make_i2c()
    reader = BMP3XX_Reader(i2c, address=_ADDR, max_module_error=max_module_error, cfg_path=_tmp_cfg_path(name))
    run(reader.setup())
    return i2c, reader


def _make_i2c() -> I2C:
    # A fresh static bus 0, as a power-cycled controller, its construction entry dropped so the log holds only the
    # test's own traffic.
    FakeI2C.reset_id(0)
    i2c = I2C(0, scl_pin=1, sda_pin=0, frequency=100000)
    fake(i2c).log.clear()
    fake(i2c).register_device(_ADDR)  # register-addressed (datasheet sec 5), as the driver reads it
    return i2c


def _make_reader(name: str) -> BMP3XX_Reader:
    i2c = _make_i2c()
    fake(i2c).nak_addresses.add(_ADDR)  # every bus op on this address fails
    reader = BMP3XX_Reader(i2c, address=_ADDR, cfg_path=_tmp_cfg_path(name))
    run(reader.setup())
    return reader


def _midpoint(kind: str, lo: "int | float", hi: "int | float") -> "int | float":
    mid = (lo + hi) / 2
    return int(mid) if kind == "int" else float(mid)


async def _put(reader: BMP3XX_Reader, data: "dict[str, int | float | str | bool | None]") -> "WriteValidity":
    # One PUT and the flush it released, in one coroutine: deferred work never outlives a run() call.
    results = await reader._set_dict_cfg(data, reader.get_cfg_schema())
    await reader.cfgmgr.flush_pending()
    return results


def _read_pointers(i2c: I2C) -> "list[int]":
    return [entry[2][0] for entry in fake(i2c).log if entry[0] == "writeto" and entry[3] is False]


# tests/machine.py's fake I2C models exactly the transaction shapes bst-bmp388-ds001.pdf sec 5
# documents as supported: single-byte read/write, and a multi-byte read from one auto-incremented
# register address (the 8-byte ERR_REG-to-data and 21-byte CAL_DATA bursts).

# A read returning one blob keyed by the burst's starting register is faithful, since this
# driver only ever requests a burst starting at the documented base register. The datasheet's other
# shape, a multi-byte write of address/data pairs, is never used here, so it is not modeled.
def _register_reads(i2c: I2C, register: int) -> int:
    # Register reads at `register`: each is a no-stop pointer write, then the read (SPECIFICATION.md F.5.1).
    return sum(1 for entry in fake(i2c).log if entry[0] == "writeto" and entry[3] is False and entry[2] == bytes([register]))


async def _settle(n: int = 5) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


def _tmp_cfg_path(name: str) -> str:
    return _scratch.dir(name)


def _used(reader: BMP3XX_Reader) -> "list[int]":
    log = run(reader.get_error_counter())["BMP3XX"]
    return [log["ErrNum"][i] for i in range(len(log["ErrNum"])) if log["ErrType"][i] != "N"]


def _writes_to(i2c: I2C, register: int) -> "list[int]":
    # Log positions of the register writes (one writeto with a stop: register byte, then the payload).
    return [i for i, entry in enumerate(fake(i2c).log) if entry[0] == "writeto" and entry[3] is True and entry[2][:1] == bytes([register])]


def fake(i2c: I2C) -> FakeI2C:
    return i2c._i2c  # type: ignore[return-value]


def ready_bmp(address: int = _ADDR) -> "tuple[I2C, BMP3XX_I2C]":
    # A BMP3XX_I2C pre-seeded so reset()/_read() succeed immediately without any poll retries:
    # STATUS reports both cmd_rdy and data-ready, ERR_REG is clear.
    i2c, bmp = _make_bmp(address)
    seed_status(i2c, 0x10 | 0x60, address)  # cmd_rdy | drdy_press | drdy_temp
    seed_err(i2c, 0x00, address)
    return i2c, bmp


def seed_calibration(i2c: I2C, raw: bytes = _CAL_RAW, address: int = _ADDR) -> None:
    fake(i2c).registers[(address, _REGISTER_CAL_DATA)] = bytearray(raw)


def seed_chip_id(i2c: I2C, chip_id: int, address: int = _ADDR) -> None:
    fake(i2c).registers[(address, _REGISTER_CHIPID)] = bytearray([chip_id])


def seed_data(i2c: I2C, six_bytes: bytes, address: int = _ADDR) -> None:
    fake(i2c).registers[(address, _REGISTER_PRESSUREDATA)] = bytearray(six_bytes)


def seed_err(i2c: I2C, value: int, address: int = _ADDR) -> None:
    fake(i2c).registers[(address, _REGISTER_ERR)] = bytearray([value])


def seed_status(i2c: I2C, value: int, address: int = _ADDR) -> None:
    fake(i2c).registers[(address, _REGISTER_STATUS)] = bytearray([value])


# ---------------------------------------------------------------------------
# setup() / chip ID recognition
# ---------------------------------------------------------------------------


def test_setup_accepts_bmp388_chip_id() -> None:
    _accepts_and_refuses_the_next_id(_BMP388_CHIP_ID)


def test_setup_accepts_bmp390_chip_id() -> None:
    _accepts_and_refuses_the_next_id(_BMP390_CHIP_ID)


def test_setup_accepts_bmp384_since_it_shares_bmp388s_chip_id() -> None:
    # Confirmed directly against datasheets/bmp3xx/bst-bmp384-ds003.pdf's own CHIP_ID register
    # table: BMP384 reports 0x50, the same as BMP388 - not a separate ID the driver needs to know.
    _accepts_and_refuses_the_next_id(0x50)


def test_setup_soft_resets_the_chip_once_after_its_id_check() -> None:
    # The chip's own reset inside setup(): one 0xB6 to CMD (DS001 §4.3.22) after the CHIP_ID read, so each task
    # restart that re-runs setup() resets the chip once and an unknown chip is never reset.
    i2c, bmp = ready_bmp()
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    run(bmp.setup())
    log = fake(i2c).log
    resets = _writes_to(i2c, _REGISTER_CMD)
    id_read = [i for i, entry in enumerate(log) if entry[0] == "writeto" and entry[3] is False and entry[2] == bytes([_REGISTER_CHIPID])]
    assert [log[i] for i in resets] == [("writeto", _ADDR, bytes([_REGISTER_CMD, 0xB6]), True)], f"setup() sent CMD writes {[log[i] for i in resets]}"
    assert id_read and id_read[0] < resets[0], "setup() reset the chip before identifying it"


def test_setup_rejects_unknown_chip_id() -> None:
    i2c, bmp = ready_bmp()
    seed_chip_id(i2c, 0x99)
    seed_calibration(i2c)
    try:
        run(bmp.setup())
        message = ""
    except RuntimeError as e:
        message = str(e)
    assert message == "failed to find BMP3XX, chip ID 0x99"


def test_setup_reads_and_scales_calibration_coefficients() -> None:
    i2c, bmp = ready_bmp()
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    run(bmp.setup())
    # T1/P5 use the documented 2**-8 / 2**-3 (i.e. *256 / *8) scale factors - the two exponents in
    # the table easiest to get backwards (division instead of multiplication).
    assert bmp._temp_calib[0] == 28617 * 256
    assert bmp._pressure_calib[4] == 30462 * 8


def test_setup_rejects_all_zero_calibration_data() -> None:
    # Real factory-trimmed data is never all one repeated byte - a stuck bus (SDA/SCL disconnected)
    # or a corrupted read commonly reads back as all-0x00 or all-0xFF instead, per Bosch's own
    # self-test app note's "trimming data verification" concept.
    i2c, bmp = ready_bmp()
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c, raw=bytes(21))
    try:
        run(bmp.setup())
        raised = False
    except RuntimeError:
        raised = True
    assert raised


def test_setup_rejects_all_ff_calibration_data() -> None:
    i2c, bmp = ready_bmp()
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c, raw=bytes([0xFF] * 21))
    try:
        run(bmp.setup())
        raised = False
    except RuntimeError:
        raised = True
    assert raised


def test_read_coefficients_accepts_plausible_non_uniform_data() -> None:
    # Regression guard: the all-zero/all-ff check must not false-positive on real-looking data.
    i2c, bmp = _make_bmp()
    seed_calibration(i2c)
    run(bmp._read_coefficients())  # must not raise
    assert bmp._temp_calib[0] == 28617 * 256


# ---------------------------------------------------------------------------
# reset() - cmd_rdy wait, softreset write, ERR_REG cmd_err verification
# ---------------------------------------------------------------------------


def test_read_coefficients_accepts_a_varied_block_that_starts_with_0x00_or_0xff() -> None:
    # Only a block of one repeated 0x00 or 0xFF is implausible; a real trim block may start with either byte.
    for first in (0x00, 0xFF):
        i2c, bmp = _make_bmp()
        seed_calibration(i2c, raw=bytes([first]) + _CAL_RAW[1:])
        run(bmp._read_coefficients())  # must not raise
        assert bmp._pressure_calib[4] == 30462 * 8


def test_reset_writes_softreset_at_once_reading_no_status() -> None:
    # No cmd_rdy wait before 0xB6 (legacy wrote it unchecked; DS001 bounds none): a STATUS that never reports cmd_rdy
    # is not read at all, and the reset still writes, settles and checks ERR_REG.
    i2c, bmp = _make_bmp()
    seed_status(i2c, 0x00)
    seed_err(i2c, 0x00)
    fake(i2c).log.clear()
    run(bmp.reset())
    assert fake(i2c).registers[(_ADDR, _REGISTER_CMD)] == bytearray([0xB6])
    assert _register_reads(i2c, _REGISTER_STATUS) == 0


def test_reset_raises_runtime_error_when_cmd_err_set() -> None:
    i2c, bmp = ready_bmp()
    seed_err(i2c, 0x02)  # cmd_err bit set
    try:
        run(bmp.reset())
        raised = False
    except RuntimeError:
        raised = True
    assert raised
    # the write itself still happened - cmd_err is only checked *after* issuing the command
    assert fake(i2c).registers[(_ADDR, _REGISTER_CMD)] == bytearray([0xB6])


def test_reset_succeeds_when_err_reg_clear() -> None:
    i2c, bmp = ready_bmp()
    run(bmp.reset())  # must not raise
    # 0xB6 to CMD (0x7E) is the soft reset (BMP388 datasheet section 4.3.22, Table 45)
    assert ("writeto", _ADDR, bytes([_REGISTER_CMD, 0xB6]), True) in fake(i2c).log


def test_reset_fails_only_on_cmd_err_not_on_the_other_err_reg_bits() -> None:
    # DS001 4.3.2: ERR_REG bit 1 is cmd_err; bit 2 (conf_err) says nothing about the reset command.
    i2c, bmp = ready_bmp()
    seed_err(i2c, 0x04)
    run(bmp.reset())  # must not raise


def test_reset_settles_the_reference_settle() -> None:
    # The one settle after 0xB6 is Bosch's reference 2 ms, in whole milliseconds.
    _, bmp = ready_bmp()
    with _SleepRecorder() as recorder:
        run(bmp.reset())
    assert recorder.calls == [("sleep_ms", _BOSCH_RESET_SETTLE_MS)], recorder.calls


# ---------------------------------------------------------------------------
# _read() / get_pressure() / get_temperature() - forced-mode trigger, status poll,
# compensation math, and the new operating-range sanity check
# ---------------------------------------------------------------------------


def test_read_computes_expected_pressure_and_temperature() -> None:
    i2c, bmp = ready_bmp()
    seed_calibration(i2c)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    run(bmp._read_coefficients())
    pressure, temperature = run(bmp._read())
    assert abs(temperature - _EXPECTED_TEMPERATURE) < 1e-6
    assert abs(pressure / 100 - _EXPECTED_PRESSURE_HPA) < 1e-6


def test_get_pressure_returns_hpa_and_get_temperature_returns_deg_c() -> None:
    i2c, bmp = ready_bmp()
    seed_calibration(i2c)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    run(bmp._read_coefficients())
    assert abs(run(bmp.get_pressure()) - _EXPECTED_PRESSURE_HPA) < 1e-6
    assert abs(run(bmp.get_temperature()) - _EXPECTED_TEMPERATURE) < 1e-6


def test_get_pressure_and_temperature_returns_hpa_and_deg_c_from_one_measurement() -> None:
    i2c, bmp = ready_bmp()
    seed_calibration(i2c)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    run(bmp._read_coefficients())
    pressure, temperature = run(bmp.get_pressure_and_temperature())
    assert abs(pressure - _EXPECTED_PRESSURE_HPA) < 1e-6
    assert abs(temperature - _EXPECTED_TEMPERATURE) < 1e-6


def test_get_pressure_and_temperature_triggers_exactly_one_measurement_cycle() -> None:
    # Regression test for a real bug present since the deployed driver: get_pressure() and
    # get_temperature() each call _read(), so calling them back to back triggered two physical
    # conversions, reporting the two values from instants up to a whole cycle (~129ms) apart.
    i2c, bmp = ready_bmp()
    seed_calibration(i2c)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    run(bmp._read_coefficients())
    run(bmp.get_pressure_and_temperature())
    assert _count_forced_mode_triggers(i2c) == 1


def test_get_pressure_and_get_temperature_called_separately_do_trigger_two_measurements() -> None:
    # Documents the standalone get_pressure()/get_temperature() behavior as intentional (each is
    # still a valid independent single-value query) - contrasted with the combined getter above,
    # which is what _read_bmp() now uses instead of this two-call pattern.
    i2c, bmp = ready_bmp()
    seed_calibration(i2c)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    run(bmp._read_coefficients())
    run(bmp.get_pressure())
    run(bmp.get_temperature())
    assert _count_forced_mode_triggers(i2c) == 2


def test_read_triggers_forced_mode() -> None:
    i2c, bmp = ready_bmp()
    seed_calibration(i2c)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    run(bmp._read_coefficients())
    run(bmp._read())
    assert fake(i2c).registers[(_ADDR, _REGISTER_CONTROL)] == bytearray([0x13])


def _seed_osr(i2c: I2C, osr_p: int, osr_t: int) -> None:
    fake(i2c).registers[(_ADDR, _REGISTER_OSR)] = bytearray([_OSR_SETTINGS.index(osr_t) << 3 | _OSR_SETTINGS.index(osr_p)])


def _expected_wait_ms(osr_p: int, osr_t: int) -> int:
    # DS001 3.9.2's typical conversion time in us, times 6/5, in whole ms rounded up, plus the tick a sleep may wake early.
    return ((234 + 392 + 163 + 2020 * (osr_p + osr_t)) * 6 // 5 + 999) // 1000 + 1


def test_the_conversion_wait_covers_table_22s_maximum_at_every_named_setting() -> None:
    for osr_p, osr_t, typ_ms, max_ms in _TABLE_22:
        wait_ms = asy_bmp3xx_driver._conversion_wait_ms(osr_p, osr_t)
        assert wait_ms == _expected_wait_ms(osr_p, osr_t), (osr_p, osr_t, wait_ms)
        assert wait_ms - 1 >= max_ms > typ_ms, (osr_p, osr_t, wait_ms, max_ms)  # one tick early still past the maximum


def test_read_waits_its_conversion_time_once_then_reads_status_and_data_in_one_burst() -> None:
    # Every oversampling pair: one sleep of the computed time, one STATUS read (the burst's first byte), no poll.
    for osr_p in _OSR_SETTINGS:
        for osr_t in _OSR_SETTINGS:
            i2c, bmp = ready_bmp()
            seed_calibration(i2c)
            seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
            run(bmp._read_coefficients())
            _seed_osr(i2c, osr_p, osr_t)
            fake(i2c).log.clear()
            with _SleepRecorder() as recorder:
                _pressure, temperature = run(bmp._read())
            assert abs(temperature - _EXPECTED_TEMPERATURE) < 1e-6
            assert recorder.calls == [("sleep_ms", _expected_wait_ms(osr_p, osr_t))], (osr_p, osr_t, recorder.calls)
            assert _register_reads(i2c, _REGISTER_STATUS) == 1, (osr_p, osr_t)
            assert _register_reads(i2c, _REGISTER_PRESSUREDATA) == 0, (osr_p, osr_t)  # the data rides on STATUS's burst


def test_read_decodes_only_osr_bits_5_to_0_for_its_conversion_wait() -> None:
    # DS001 Table 41 defines OSR bits 5..0 alone; bits 7..6 set beside osr_t x2 neither refuse the read nor move the wait.
    i2c, bmp = ready_bmp()
    seed_calibration(i2c)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    run(bmp._read_coefficients())
    fake(i2c).registers[(_ADDR, _REGISTER_OSR)] = bytearray([0xC0 | 1 << 3])
    with _SleepRecorder() as recorder:
        _pressure, temperature = run(bmp._read())
    assert abs(temperature - _EXPECTED_TEMPERATURE) < 1e-6
    assert recorder.calls == [("sleep_ms", _expected_wait_ms(1, 2))], recorder.calls


def test_read_raises_oserror_on_status_timeout() -> None:
    i2c, bmp = _make_bmp()
    seed_status(i2c, 0x00)  # never becomes ready
    seed_calibration(i2c)
    run(bmp._read_coefficients())
    try:
        run(bmp._read())
        raised = False
    except OSError:
        raised = True
    assert raised


def test_read_raises_oserror_when_bus_deinitialized_mid_poll() -> None:
    i2c, bmp = _make_bmp()
    seed_status(i2c, 0x00)  # not ready
    seed_calibration(i2c)
    run(bmp._read_coefficients())
    i2c.deinit()
    try:
        run(bmp._read())
        raised = False
    except OSError:
        raised = True
    assert raised


def test_read_raises_after_one_wait_and_one_status_read_when_the_conversion_never_reports_ready() -> None:
    i2c, bmp = ready_bmp()
    seed_status(i2c, 0x00)  # never ready
    seed_calibration(i2c)
    run(bmp._read_coefficients())
    _seed_osr(i2c, 32, 32)
    fake(i2c).log.clear()
    with _SleepRecorder() as recorder:
        try:
            run(bmp._read())
            raised = False
        except OSError:
            raised = True
    assert raised
    assert _register_reads(i2c, _REGISTER_STATUS) == 1
    assert recorder.calls == [("sleep_ms", _expected_wait_ms(32, 32))], recorder.calls


def test_read_raises_oserror_when_the_data_burst_read_fails() -> None:
    # The burst helper answers exactly the length asked or None (no bus); the None must be one clear
    # OSError, not a TypeError from data[2] << 16.
    i2c, bmp = ready_bmp()
    seed_calibration(i2c)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    run(bmp._read_coefficients())
    with _BadBurstRead(bmp):
        try:
            run(bmp._read())
            message = ""
        except OSError as e:
            message = str(e)
    assert message == "unexpected data burst read result"


def test_read_bmp_logs_and_degrades_when_the_data_burst_read_fails() -> None:
    # Caller side of the guard above: _read_bmp()'s blanket try/except turns that OSError into the
    # same logged READ entry as any other failed read and returns an all-None result, which
    # _store_bmp() discards - degrading like a NAKed bus instead of crashing _read_loop()'s task.
    i2c, reader = _make_clean_reader("bad_burst_reader")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    assert run(reader._init_bmp())

    async def scenario() -> "tuple[BMPResults, ErrorLog]":
        results = await reader._read_bmp()
        await reader._store_bmp(results)
        return results, await reader.get_error_counter()

    with _BadBurstRead(reader._bmp):
        results, counters = run(scenario())

    assert results == (None, None, None)  # TS too: no clock sync in this test, utc_now() is None
    assert counters["BMP3XX"]["ErrNum"][-1] == code("E", "READ")  # "Read failed:"
    assert counters["BMP3XX"]["ErrType"][-1] == "E"
    assert run(reader.get_data()) == BMP3XX(None, None, None, None)  # nothing corrupted got stored


def test_read_rejects_pressure_above_datasheet_operating_range() -> None:
    i2c, bmp = ready_bmp()
    seed_calibration(i2c)
    # A huge adc_p pushes the computed pressure far above the 1250 hPa datasheet ceiling.
    seed_data(i2c, _adc_to_data6(0xFFFFFF, _ADC_T))
    run(bmp._read_coefficients())
    try:
        run(bmp._read())
        raised = False
    except ValueError:
        raised = True
    assert raised


def test_read_rejects_temperature_below_datasheet_operating_range() -> None:
    i2c, bmp = ready_bmp()
    seed_calibration(i2c)
    # adc_t == 0 drives the linear temperature term deeply negative, past the -40 degC floor.
    seed_data(i2c, _adc_to_data6(_ADC_P, 0))
    run(bmp._read_coefficients())
    try:
        run(bmp._read())
        raised = False
    except ValueError:
        raised = True
    assert raised


# ---------------------------------------------------------------------------
# get_pressure_altitude() - hardware API with no product caller (NOAA pressure altitude over the ISA 1013.25 hPa
# sea level).
# ---------------------------------------------------------------------------


def test_get_pressure_altitude_computes_a_plausible_value_at_default_sea_level_pressure() -> None:
    i2c, bmp = ready_bmp()
    seed_calibration(i2c)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    run(bmp._read_coefficients())
    altitude = run(bmp.get_pressure_altitude())
    # _EXPECTED_PRESSURE_HPA (~713.77 hPa) is well below the default 1013.25 hPa sea-level
    # reference, so the computed altitude must be a large positive number (the station reads as
    # "above" the reference), not zero/negative/NaN.
    assert altitude > 1000.0


def test_get_pressure_altitude_is_the_noaa_formula_over_1013_25_hpa() -> None:
    # 44307.7 * (1 - (713.765147356092 / 1013.25) ** 0.190284), worked in CPython from the NOAA sheet's formula.
    i2c, bmp = ready_bmp()
    seed_calibration(i2c)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    run(bmp._read_coefficients())
    assert abs(run(bmp.get_pressure_altitude()) - 2857.6221516976384) < 1e-6


def test_get_pressure_altitude_is_negative_above_1013_25_hpa() -> None:
    # adc_p 6444121 gives 1099.9999519 hPa; 44307.7 * (1 - (p / 1013.25) ** 0.190284), worked in CPython.
    i2c, bmp = ready_bmp()
    seed_calibration(i2c)
    seed_data(i2c, _adc_to_data6(6444121, _ADC_T))
    run(bmp._read_coefficients())
    assert abs(run(bmp.get_pressure_altitude()) - -698.0277518586494) < 1e-3


def test_read_applies_p4_and_p8_as_the_datasheet_scales_them() -> None:
    # _CAL_RAW with NVM_PAR_P4 = 100 and NVM_PAR_P8 = 50 (DS001 9.1: / 2**37, / 2**15), its 9.3 formula worked in CPython.
    i2c, bmp = ready_bmp()
    seed_calibration(i2c, raw=struct.pack("<HHbhhbbHHbbhbb", 28617, 26074, -10, -3944, -10416, 26, 100, 30462, 120, 4, 50, 4285, 22, -60))
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    run(bmp._read_coefficients())
    pressure, temperature = run(bmp._read())
    assert abs(temperature - _EXPECTED_TEMPERATURE) < 1e-6
    assert abs(pressure / 100 - 715.5091440048395) < 1e-6


def test_read_checks_the_operating_range_in_hpa_at_both_edges() -> None:
    # adc_p 10274910 gives 301.0000354 hPa, 5717129 gives 1251.0001098 hPa (DS001 9.3, worked in CPython): in, then out.
    for adc_p, inside in ((10274910, True), (5717129, False)):
        i2c, bmp = ready_bmp()
        seed_calibration(i2c)
        seed_data(i2c, _adc_to_data6(adc_p, _ADC_T))
        run(bmp._read_coefficients())
        try:
            run(bmp._read())
            accepted = True
        except ValueError:
            accepted = False
        assert accepted is inside, adc_p


def test_read_checks_the_temperature_floor_on_both_sides() -> None:
    # adc_t 5662190 gives -40.4999826 degC, 5703173 gives -39.4999947 degC at ~995 hPa (DS001 9.2, worked in CPython).
    for adc_t, inside in ((5703173, True), (5662190, False)):
        i2c, bmp = ready_bmp()
        seed_calibration(i2c)
        seed_data(i2c, _adc_to_data6(8300000, adc_t))
        run(bmp._read_coefficients())
        try:
            run(bmp._read())
            accepted = True
        except ValueError:
            accepted = False
        assert accepted is inside, adc_t


def test_read_accepts_1245_hpa_and_rejects_85_5_degc() -> None:
    # adc_p 5746028 gives 1244.9999869 hPa; adc_t 10865217 gives 85.5000238 degC at 485.9 hPa (DS001 9.2-9.3, CPython).
    for adc_p, adc_t, inside in ((5746028, _ADC_T, True), (8300000, 10865217, False)):
        i2c, bmp = ready_bmp()
        seed_calibration(i2c)
        seed_data(i2c, _adc_to_data6(adc_p, adc_t))
        run(bmp._read_coefficients())
        try:
            run(bmp._read())
            accepted = True
        except ValueError:
            accepted = False
        assert accepted is inside, (adc_p, adc_t)


def test_read_rejects_a_fraction_of_a_hpa_past_1250() -> None:
    # adc_p 5719538 gives 1250.4999505 hPa (DS001 9.3, worked in CPython): past Table 2's maximum, not rounded into it.
    i2c, bmp = ready_bmp()
    seed_calibration(i2c)
    seed_data(i2c, _adc_to_data6(5719538, _ADC_T))
    run(bmp._read_coefficients())
    try:
        run(bmp._read())
        accepted = True
    except ValueError:
        accepted = False
    assert accepted is False


def test_read_names_the_status_byte_it_read_when_no_data_is_ready() -> None:
    i2c, bmp = ready_bmp()
    seed_status(i2c, 0x00)
    seed_calibration(i2c)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))  # the burst's next byte (P_XLSB) is 0xe0, not the status
    run(bmp._read_coefficients())
    try:
        run(bmp._read())
        message = ""
    except OSError as e:
        message = str(e)
    assert message.startswith("STATUS 0x00:"), message


# ---------------------------------------------------------------------------
# Oversampling / filter coefficient get/set - value validation, round trips,
# and the shared-OSR-register read-modify-write race fix
# ---------------------------------------------------------------------------


def test_pressure_oversampling_round_trip_every_valid_setting() -> None:
    _i2c, bmp = ready_bmp()
    for value in _OSR_SETTINGS:
        run(bmp.set_pressure_oversampling(value))
        assert run(bmp.get_pressure_oversampling()) == value


def test_pressure_oversampling_rejects_invalid_values() -> None:
    i2c, bmp = ready_bmp()
    for bad in (0, 3, 5, 33, -1):
        try:
            run(bmp.set_pressure_oversampling(bad))
            raised = False
        except ValueError:
            raised = True
        assert raised
    assert (_ADDR, _REGISTER_OSR) not in fake(i2c).registers  # never touched the bus


def test_temperature_oversampling_round_trip_every_valid_setting() -> None:
    _i2c, bmp = ready_bmp()
    for value in _OSR_SETTINGS:
        run(bmp.set_temperature_oversampling(value))
        assert run(bmp.get_temperature_oversampling()) == value


def test_temperature_oversampling_rejects_invalid_values() -> None:
    _i2c, bmp = ready_bmp()
    try:
        run(bmp.set_temperature_oversampling(7))
        raised = False
    except ValueError:
        raised = True
    assert raised


def test_pressure_and_temperature_oversampling_share_osr_register_without_clobbering() -> None:
    # Regression test for the read-modify-write race this promotion fixed: the old hand-rolled
    # "read whole OSR byte, mask, write it back" pair released the device-session lock between the
    # two, so one setter could be silently overwritten. get_bits()/set_bits() never yield between.
    _i2c, bmp = ready_bmp()
    run(bmp.set_pressure_oversampling(8))
    run(bmp.set_temperature_oversampling(4))
    assert run(bmp.get_pressure_oversampling()) == 8
    assert run(bmp.get_temperature_oversampling()) == 4

    run(bmp.set_temperature_oversampling(16))
    run(bmp.set_pressure_oversampling(2))
    assert run(bmp.get_pressure_oversampling()) == 2
    assert run(bmp.get_temperature_oversampling()) == 16


def test_an_odd_temperature_osr_encoding_survives_a_pressure_setting_and_reads_back() -> None:
    # x2 is osr_t encoding 001, bit 3 alone: the 3-bit osr_p field (DS001 4.3.17, bits 0-2) must neither clear nor read it.
    _i2c, bmp = ready_bmp()
    run(bmp.set_temperature_oversampling(2))
    run(bmp.set_pressure_oversampling(4))
    assert run(bmp.get_temperature_oversampling()) == 2
    assert run(bmp.get_pressure_oversampling()) == 4
    assert run(bmp.get_config_snapshot()) == (4, 2, 0)


def test_set_pressure_oversampling_holds_device_session_lock_for_the_whole_operation() -> None:
    # Structural counterpart to the race-fix test above: while another operation holds the shared
    # per-sensor session lock, set_pressure_oversampling() must block entirely (not partially
    # apply) until that lock is released - it cannot observe or act on a half-finished state.
    _i2c, bmp = ready_bmp()

    async def scenario() -> None:
        async with bmp._i2c_bmp3xx:
            task = asyncio.create_task(bmp.set_pressure_oversampling(8))
            await asyncio.sleep(0)
            assert not task.done()
        await task
        assert task.done()

    run(scenario())
    assert run(bmp.get_pressure_oversampling()) == 8


def test_filter_coefficient_round_trip_every_valid_setting() -> None:
    _i2c, bmp = ready_bmp()
    for value in _IIR_SETTINGS:
        run(bmp.set_filter_coefficient(value))
        assert run(bmp.get_filter_coefficient()) == value


def test_filter_coefficient_rejects_invalid_values() -> None:
    # 2 is a real coefficient under the old (wrong) power-of-two tuple this codebase used to have,
    # but not under the corrected 2^index-1 encoding (0,1,3,7,15,31,63,127) - a regression check
    # that the fix actually took effect, not just a generic bad-value check.
    i2c, bmp = ready_bmp()
    try:
        run(bmp.set_filter_coefficient(2))
        raised = False
    except ValueError:
        raised = True
    assert raised
    assert (_ADDR, _REGISTER_CONFIG) not in fake(i2c).registers  # never touched the bus


# ---------------------------------------------------------------------------
# Low-level register helpers and real bus-fault propagation
# ---------------------------------------------------------------------------


def test_read_byte_returns_int() -> None:
    i2c, bmp = _make_bmp()
    seed_chip_id(i2c, 0x42)
    assert run(bmp._read_byte(_REGISTER_CHIPID)) == 0x42


def test_read_register_returns_bytes_of_requested_length() -> None:
    i2c, bmp = _make_bmp()
    seed_calibration(i2c)
    result = run(bmp._read_register(_REGISTER_CAL_DATA, 21))
    assert isinstance(result, bytes)
    assert result == _CAL_RAW


def test_read_byte_propagates_real_bus_fault() -> None:
    i2c, bmp = _make_bmp()
    fake(i2c).nak_addresses.add(_ADDR)
    try:
        run(bmp._read_byte(_REGISTER_CHIPID))
        raised = False
    except OSError as e:
        raised = e.errno == errno_mod.EIO
    assert raised


# ---------------------------------------------------------------------------
# Module-level I2C fault-propagation matrix: both real bus-fault flavors (tests/machine.py models
# RP2040's only two error codes, EIO for NAK and ETIMEDOUT for a bus-busy/clock-stretch timeout),
# plus the reserved-OSR IndexError regression and the pre-handled deinitialized-bus sentinel.
# ---------------------------------------------------------------------------


def test_reset_propagates_bus_busy_fault() -> None:
    i2c, bmp = ready_bmp()
    fake(i2c).busy = True
    try:
        run(bmp.reset())
        raised = False
    except OSError as e:
        raised = e.errno == errno_mod.ETIMEDOUT
    assert raised


def test_read_coefficients_propagates_bus_busy_fault() -> None:
    i2c, bmp = _make_bmp()
    fake(i2c).busy = True
    try:
        run(bmp._read_coefficients())
        raised = False
    except OSError as e:
        raised = e.errno == errno_mod.ETIMEDOUT
    assert raised


def test_get_filter_coefficient_propagates_bus_busy_fault() -> None:
    i2c, bmp = ready_bmp()
    fake(i2c).busy = True
    try:
        run(bmp.get_filter_coefficient())
        raised = False
    except OSError as e:
        raised = e.errno == errno_mod.ETIMEDOUT
    assert raised


def test_read_refuses_a_reserved_encoding_in_either_osr_field_with_oserror() -> None:
    # DS001 4.3.17: osr_p (bits 0-2) and osr_t (bits 3-5) document encodings 0-5 only; 6 and 7 are reserved.
    for osr in (0x06, 0x30, 0x38):
        i2c, bmp = ready_bmp()
        seed_calibration(i2c)
        seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
        run(bmp._read_coefficients())
        fake(i2c).registers[(_ADDR, _REGISTER_OSR)] = bytearray([osr])
        try:
            run(bmp._read())
            raised = False
        except OSError as e:
            raised = "OSR register read back" in str(e)
        except IndexError:
            raised = False
        assert raised, hex(osr)


def test_read_and_snapshot_refuse_each_reserved_encoding_in_each_field() -> None:
    # DS001 4.3.17: encodings 6 and 7 of osr_p (bits 2..0) and osr_t (bits 5..3) are reserved.
    for osr in (0x06, 0x07, 0x30, 0x38):
        i2c, bmp = ready_bmp()
        seed_calibration(i2c)
        seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
        run(bmp._read_coefficients())
        fake(i2c).registers[(_ADDR, _REGISTER_OSR)] = bytearray([osr])
        for call in (bmp._read, bmp.get_config_snapshot):
            try:
                run(call())
                message = ""
            except OSError as e:
                message = str(e)
            except IndexError:
                message = "IndexError"
            assert "OSR register read back" in message or "reserved encoding" in message, (hex(osr), message)


def test_set_filter_coefficient_writes_only_config_bits_3_to_1() -> None:
    # DS001 Table 44: iir_filter is CONFIG bits 3..1; the bits above it read back as they were (coef_3 is encoding 010).
    i2c, bmp = ready_bmp()
    fake(i2c).registers[(_ADDR, _REGISTER_CONFIG)] = bytearray([0xF0])
    run(bmp.set_filter_coefficient(3))
    assert fake(i2c).registers[(_ADDR, _REGISTER_CONFIG)][0] == 0xF0 | 0b010 << 1


def test_get_filter_coefficient_decodes_only_config_bits_3_to_1() -> None:
    # DS001 Table 44 defines CONFIG bits 3..1 as iir_filter; bits 7..4 set beside coef_0 do not change it.
    i2c, bmp = ready_bmp()
    fake(i2c).registers[(_ADDR, _REGISTER_CONFIG)] = bytearray([0xF0])
    assert run(bmp.get_filter_coefficient()) == 0


def test_get_config_snapshot_refuses_a_reserved_temperature_osr_encoding() -> None:
    i2c, bmp = ready_bmp()
    fake(i2c).registers[(_ADDR, _REGISTER_OSR)] = bytearray([0x38])  # osr_t = 7, reserved (DS001 4.3.17)
    try:
        run(bmp.get_config_snapshot())
        raised = False
    except OSError as e:
        raised = "reserved encoding" in str(e)
    except IndexError:
        raised = False
    assert raised


def test_get_pressure_oversampling_raises_oserror_on_reserved_osr_encoding() -> None:
    # Datasheet (bst-bmp388-ds001.pdf sec 4.3.17): osr_p only documents 3-bit encodings 0-5;
    # 6/7 are reserved, and a bus disturbance flipping a bit can land exactly there. This used to
    # raise a bare IndexError from _OSR_SETTINGS[osr] instead of a clearly-messaged OSError.
    i2c, bmp = ready_bmp()
    fake(i2c).registers[(_ADDR, _REGISTER_OSR)] = bytearray([0b110])  # osr_p=6, reserved
    try:
        run(bmp.get_pressure_oversampling())
        raised = False
    except OSError as e:
        raised = "reserved encoding" in str(e)
    assert raised


def test_get_temperature_oversampling_raises_oserror_on_reserved_osr_encoding() -> None:
    i2c, bmp = ready_bmp()
    fake(i2c).registers[(_ADDR, _REGISTER_OSR)] = bytearray([0b111 << 3])  # osr_t=7, reserved
    try:
        run(bmp.get_temperature_oversampling())
        raised = False
    except OSError as e:
        raised = "reserved encoding" in str(e)
    assert raised


def test_bus_deinit_write_no_ops_silently_but_read_raises_oserror() -> None:
    # A real read/write asymmetry in asy_i2c_driver.py's documented contract: get_bits() returns
    # None on a deinitialized bus - a checkable sentinel _get_osr_setting() turns into an OSError -
    # but set_bits() returns None unconditionally, so a write-shaped call can silently no-op.
    i2c, bmp = ready_bmp()
    i2c.deinit()
    run(bmp.set_pressure_oversampling(8))  # must not raise, despite doing nothing
    try:
        run(bmp.get_pressure_oversampling())
        raised = False
    except OSError:
        raised = True
    assert raised


# ---------------------------------------------------------------------------
# BMP3XX_Reader - low-level forwards log failures instead of swallowing them
# ---------------------------------------------------------------------------

# Per-test config-file isolation via tests/_tmp_scratch.py - see that module's docstring and
# tests/test_tmp_scratch.py for the mechanism. cfg_path only needs to be a directory ConfigManager
# can append "config_BMP3XX.cfg" onto, which a fresh labeled TmpScratch directory is.
_scratch = TmpScratch("bmp3xx")


def test_reader_set_trigger_s_logs_and_does_not_raise_on_bad_value() -> None:
    # Regression test for an exception-safety audit finding: set_trigger_s() used
    # to call int(value) unguarded, unlike every other low-level forward in this class, so a bad
    # value would raise straight out of it instead of being logged like its siblings.
    reader = _make_reader("bad_trigger")  # bus is irrelevant - set_trigger_s never touches it

    async def scenario() -> "ErrorLog":
        await reader.set_trigger_s("not-a-number")  # type: ignore[arg-type]
        return await reader.get_error_counter()

    counters = run(scenario())
    assert counters["BMP3XX"]["ErrCount"] == 1
    assert counters["BMP3XX"]["ErrNum"][-1] == code("E", "BAD_ARG")


def test_reader_set_trigger_s_accepts_whole_seconds_and_refuses_a_fraction() -> None:
    reader = _make_reader("good_trigger")
    assert run(reader.set_trigger_s(30)) is True
    assert reader._trigger_period == 30
    assert run(reader.set_trigger_s(45.7)) is False  # the legacy driver truncated it; the REST path never passed one
    assert reader._trigger_period == 30
    assert run(reader.get_error_counter())["BMP3XX"]["ErrNum"][-1] == code("E", "BAD_ARG")
    assert run(reader.set_trigger_s(45.0)) is True  # an integral float is a whole number of seconds
    assert reader._trigger_period == 45


def test_reader_set_trigger_s_refuses_a_bool() -> None:
    reader = _make_reader("bool_trigger")
    run(reader.set_trigger_s(30))
    before = run(reader.get_error_counter())["BMP3XX"]["ErrCount"]
    assert run(reader.set_trigger_s(True)) is False
    assert reader._trigger_period == 30
    counters = run(reader.get_error_counter())["BMP3XX"]
    assert counters["ErrCount"] == before + 1
    assert counters["ErrNum"][-1] == code("E", "BAD_ARG")


def test_reader_set_trigger_s_accepts_boundary_values() -> None:
    reader = _make_reader("boundary_trigger")
    run(reader.set_trigger_s(1))
    assert reader._trigger_period == 1
    run(reader.set_trigger_s(3600))
    assert reader._trigger_period == 3600


def test_reader_set_trigger_s_rejects_out_of_range_values() -> None:
    # Bound 1-3600 s, the deployed validation of this field (the legacy firmware's sensortask module,
    # legacy/firmware/modules/); a refused value is logged, never raised.
    reader = _make_reader("out_of_range_trigger")
    run(reader.set_trigger_s(30))  # establish a known-good baseline value first
    for bad in (0, -1, 3601, 100000):

        async def scenario(value: int = bad) -> "ErrorLog":
            await reader.set_trigger_s(value)
            return await reader.get_error_counter()

        counters = run(scenario())
        assert reader._trigger_period == 30  # rejected - kept the prior value
        assert counters["BMP3XX"]["ErrNum"][-1] == code("E", "BAD_ARG")


def test_reader_set_trigger_s_rejects_inf_and_nan() -> None:
    # The shared checked_int() refuses NaN and +-inf like any out-of-range value.
    reader = _make_reader("inf_nan_trigger")
    run(reader.set_trigger_s(30))  # establish a known-good baseline value first
    for bad in (float("inf"), float("-inf"), float("nan")):

        async def scenario(value: float = bad) -> "ErrorLog":
            await reader.set_trigger_s(value)
            return await reader.get_error_counter()

        counters = run(scenario())
        assert reader._trigger_period == 30  # rejected - kept the prior value
        assert counters["BMP3XX"]["ErrNum"][-1] == code("E", "BAD_ARG")


def test_init_bmp_soft_degrades_on_out_of_range_stored_sample_interval() -> None:
    # _init_bmp() routes BMPSampleInterv through set_trigger_s() (which never raises) rather
    # than writing _trigger_period directly, unlike the hardware-facing values after it: a stale
    # stored interval should log and keep going, not fail init and force a task restart.
    i2c, reader = _make_clean_reader("bad_stored_trigger")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    ok, results = run(reader.cfgmgr.write_config({"SampleInterval": 7200}))
    assert ok is True
    assert results["SampleInterval"] == "Invalid"  # rejected by the schema too (max is 3600)
    # write_config() only accepts the update when the value clears the schema check, so a stale
    # out-of-range value has to be seeded directly into the underlying cache to simulate a config
    # file written before this bound existed - not reachable via write_config() alone anymore.
    reader.cfgmgr._cache["SampleInterval"] = 7200

    assert run(reader._init_bmp()) is True  # doesn't fail the whole init over this
    assert run(reader.get_pressure_oversampling()) == 1  # other config values still applied

    async def error_counter() -> "ErrorLog":
        return await reader.get_error_counter()

    counters = run(error_counter())["BMP3XX"]
    assert counters["ErrNum"][-1] == code("E", "BAD_ARG")


def test_reader_get_pressure_oversampling_logs_and_returns_none_on_bus_failure() -> None:
    reader = _make_reader("get_pov")

    async def scenario() -> "tuple[int | None, ErrorLog]":
        value = await reader.get_pressure_oversampling()
        counters = await reader.get_error_counter()
        return value, counters

    value, counters = run(scenario())
    assert value is None
    assert counters["BMP3XX"]["ErrCount"] == 1 and [kind for kind in counters["BMP3XX"]["ErrType"] if kind != "N"] == ["E"], counters  # one failed read, one entry


def test_reader_set_pressure_oversampling_logs_and_returns_false_on_bus_failure() -> None:
    reader = _make_reader("set_pov")

    async def scenario() -> "tuple[bool, ErrorLog]":
        ok = await reader.set_pressure_oversampling(8)
        counters = await reader.get_error_counter()
        return ok, counters

    ok, counters = run(scenario())
    assert ok is False
    assert counters["BMP3XX"]["ErrCount"] == 1 and [kind for kind in counters["BMP3XX"]["ErrType"] if kind != "N"] == ["E"], counters  # one failed write, one entry


# ---------------------------------------------------------------------------
# Configuration schema read from the driver's source (tests/_src_const.py), exercised through the real ConfigManager
# attached to a BMP3XX_Reader - every field's valid range, then invalid-field recombinations.
# ---------------------------------------------------------------------------

_VAL_SAMPLE_INTERVAL: "ConfigSchema" = src_schema("src/asy_bmp3xx_driver.py", "_VAL_SAMPLE_INTERVAL")
_VAL_PRES_OVERS: "ConfigSchema" = src_schema("src/asy_bmp3xx_driver.py", "_VAL_PRES_OVERS")
_VAL_TEMP_OVERS: "ConfigSchema" = src_schema("src/asy_bmp3xx_driver.py", "_VAL_TEMP_OVERS")
_VAL_FILT_COEFF: "ConfigSchema" = src_schema("src/asy_bmp3xx_driver.py", "_VAL_FILT_COEFF")
_VAL_PRES_OFFSET: "ConfigSchema" = src_schema("src/asy_bmp3xx_driver.py", "_VAL_PRES_OFFSET")
_VAL_TEMP_OFFSET: "ConfigSchema" = src_schema("src/asy_bmp3xx_driver.py", "_VAL_TEMP_OFFSET")
_VAL_SEA_LEVEL_OFFSET: "ConfigSchema" = src_schema("src/asy_bmp3xx_driver.py", "_VAL_SEA_LEVEL_OFFSET")
_VAL_MEAN_ATM_TEMP: "ConfigSchema" = src_schema("src/asy_bmp3xx_driver.py", "_VAL_MEAN_ATM_TEMP")
_FULL_SCHEMA = _VAL_SAMPLE_INTERVAL + _VAL_PRES_OVERS + _VAL_TEMP_OVERS + _VAL_FILT_COEFF + _VAL_PRES_OFFSET + _VAL_TEMP_OFFSET + _VAL_SEA_LEVEL_OFFSET + _VAL_MEAN_ATM_TEMP

# Both read off the schema rows (name, type, def, min, max, special): name -> (type, min, max) for a continuous field,
# name -> its allowed set for a discrete one (PresOvers/TempOvers/FiltCoeff), where "one below min" means nothing.
_FIELD_BOUNDS: "dict[str, tuple[str, int | float, int | float]]" = {
    name: (kind, lo, hi) for name, kind, _default, lo, hi, special in _FULL_SCHEMA if special is None and lo is not None and hi is not None
}
_DISCRETE_FIELDS: "dict[str, tuple[int | float | str, ...]]" = {
    name: special for name, _kind, _default, _lo, _hi, special in _FULL_SCHEMA if isinstance(special, tuple)
}

_ALL_FIELD_NAMES = list(_FIELD_BOUNDS) + list(_DISCRETE_FIELDS)


def test_config_write_accepts_every_field_at_its_valid_boundaries_and_midpoint() -> None:
    _i2c, reader = _make_clean_reader("cfg_valid")
    for name, (kind, lo, hi) in _FIELD_BOUNDS.items():
        for value in (lo, hi, _midpoint(kind, lo, hi)):
            ok, results = run(reader.cfgmgr.write_config({name: value}))
            assert ok is True
            assert results[name] in ("Valid", "Unchanged")
            stored = run(reader.cfgmgr.get_dict([name]))
            assert stored is not None
            assert stored[name] == value


def test_config_write_rejects_single_out_of_range_field() -> None:
    _i2c, reader = _make_clean_reader("cfg_single_invalid")
    for name, (kind, lo, hi) in _FIELD_BOUNDS.items():
        step = 1 if kind == "int" else 0.1
        below = lo - step
        above = hi + step
        before_dict = run(reader.cfgmgr.get_dict([name]))
        assert before_dict is not None
        before = before_dict[name]
        for bad in (below, above):
            ok, results = run(reader.cfgmgr.write_config({name: bad}))
            assert ok is True  # the write call itself still succeeds; only the field is rejected
            assert results[name] == "Invalid"
        after_dict = run(reader.cfgmgr.get_dict([name]))
        assert after_dict is not None
        assert after_dict[name] == before  # rejected values never reach storage


def test_config_write_wrong_type_rejected_for_int_field_but_coerced_for_float_field() -> None:
    # An int-typed field still strictly rejects a non-numeric string (str is never coerced); a
    # float-typed field now accepts and coerces an in-range int (Part A.8). Every field in
    # _FIELD_BOUNDS has 1 within its own [lo, hi], so this tests acceptance, not a range rejection.
    _i2c, reader = _make_clean_reader("cfg_wrong_type")
    for name, (kind, _lo, _hi) in _FIELD_BOUNDS.items():
        if kind == "int":
            ok, results = run(reader.cfgmgr.write_config({name: "nope"}))
            assert ok is True
            assert results[name] == "Invalid"
            continue
        ok, results = run(reader.cfgmgr.write_config({name: 1}))
        assert ok is True
        assert results[name] == "Valid"
        stored = run(reader.cfgmgr.get_dict([name]))
        assert stored is not None
        assert stored[name] == 1.0
        assert type(stored[name]) is float


def test_a_put_takes_each_declared_field_inside_its_domain_and_refuses_it_outside() -> None:
    # Every declared field's edges through the PUT path (tests/_schema_cases.py): "Invalid" and nothing stored outside
    # the declared domain, "Valid" or "Unchanged" inside it.
    i2c, reader = _make_clean_reader("put_domain")
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    fields = declared_fields("src/asy_bmp3xx_driver.py")
    assert sorted(schema_names(reader.get_cfg_schema())) == sorted(field[0] for field in fields)
    wrong: list[str] = []  # every case that answered against its declared domain, so one failure names them all
    for field in fields:
        name = field[0]
        for label, value, inside in domain_cases(field):
            before = run(reader.cfgmgr.get_dict([name]))
            word = run(_put(reader, {name: value}))[name]
            if word not in (("Valid", "Unchanged") if inside else ("Invalid",)):
                wrong.append(f"{name}: {label} -> {word}")
            elif not inside and run(reader.cfgmgr.get_dict([name])) != before:
                wrong.append(f"{name}: {label} -> stored")
    assert wrong == [], wrong


def test_config_write_rejects_a_bool_for_an_int_field_on_both_runtimes() -> None:
    # asy_config_manager.py's type_or_range_error() uses `type(x) is not int`, strict on both runtimes: bool
    # subclasses int on CPython, while MicroPython's bool has no base type at all (py/objbool.c), so even
    # isinstance() would reject it there.
    _i2c, reader = _make_clean_reader("cfg_bool_reject")
    ok, results = run(reader.cfgmgr.write_config({"SampleInterval": True}))
    assert ok is True
    assert results["SampleInterval"] == "Invalid"


def test_config_write_rejects_multiple_invalid_fields_while_keeping_valid_ones() -> None:
    _i2c, reader = _make_clean_reader("cfg_multi_invalid")
    before = run(reader.cfgmgr.get_dict(_ALL_FIELD_NAMES))
    assert before is not None
    mixed: dict[str, int | float | str | bool | None] = {
        "SampleInterval": 300,  # valid
        "PresOvers": 999,  # invalid: way above max
        "TempOvers": 8,  # valid
        "FiltCoeff": -5,  # invalid: below min
        "PresOffset": 50.0,  # valid
        "TempOffset": "hot",  # invalid: wrong type
        "SeaLevelOffset": 250.0,  # valid
        "MeanAtmTemp": 18.0,  # valid
    }
    ok, results = run(reader.cfgmgr.write_config(mixed))
    assert ok is True
    for name in ("PresOvers", "FiltCoeff", "TempOffset"):
        assert results[name] == "Invalid"
    for name in ("SampleInterval", "TempOvers", "PresOffset", "SeaLevelOffset", "MeanAtmTemp"):
        assert results[name] == "Valid"
    after = run(reader.cfgmgr.get_dict(_ALL_FIELD_NAMES))
    assert after is not None
    assert after["PresOvers"] == before["PresOvers"]
    assert after["FiltCoeff"] == before["FiltCoeff"]
    assert after["TempOffset"] == before["TempOffset"]
    assert after["SampleInterval"] == 300
    assert after["TempOvers"] == 8
    assert after["PresOffset"] == 50.0
    assert after["SeaLevelOffset"] == 250.0
    assert after["MeanAtmTemp"] == 18.0


def test_init_bmp_fails_and_logs_when_stored_oversampling_is_outside_hardware_domain() -> None:
    # asy_config_manager.py's discrete-allowed-value-set validator now rejects 20 for PresOvers at
    # write_config() time (see the discrete-OSR-domain test below), where the schema range used to
    # be a plain continuous 1-32, wider than the sensor's real domain.

    # So this pokes the cache directly, simulating a stale config file written before that fix, to
    # confirm _init_bmp() still degrades cleanly for a hardware-invalid value that slipped past
    # validation some other way - the same technique as the stale-sample-interval test above.
    i2c, reader = _make_clean_reader("init_bad_osr_value")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    ok, results = run(reader.cfgmgr.write_config({"PresOvers": 20}))
    assert ok is True
    assert results["PresOvers"] == "Invalid"  # now correctly rejected at the schema layer
    reader.cfgmgr._cache["PresOvers"] = 20  # simulate a stale value from before this fix existed
    before = run(reader.get_error_counter())["BMP3XX"]["ErrCount"]
    assert run(reader._init_bmp()) is False
    log = run(reader.get_error_counter())["BMP3XX"]
    # The chip write failed: its CHIP_SET entry, and no bus rung before the task ends (C.7).
    assert log["ErrCount"] == before + 1
    assert [log["ErrNum"][-1], log["ErrType"][-1]] == [code("E", "CHIP_SET"), "E"]


def test_mean_atm_temp_below_minus_40_is_refused_and_minus_40_yields_a_sea_level_pressure() -> None:
    # The barometric helper's domain ends at -40 degC: a stored -45 would blank SLPres every cycle.
    i2c, reader = _make_clean_reader("mean_atm_temp_floor")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    assert run(reader.cfgmgr.write_config({"MeanAtmTemp": -45.0}))[1] == {"MeanAtmTemp": "Invalid"}
    assert run(reader.cfgmgr.write_config({"MeanAtmTemp": -40.0, "SeaLevelOffset": 100.0}))[1] == {"MeanAtmTemp": "Valid", "SeaLevelOffset": "Valid"}
    assert run(reader._init_bmp()) is True
    run(reader._store_bmp(run(reader._read_bmp())))
    slp = run(reader.get_data()).SLPres
    assert isinstance(slp, float)
    assert slp > _EXPECTED_PRESSURE_HPA  # reduced to sea level from 100 m above it


def test_reader_addresses_0x77_when_the_toml_names_none() -> None:
    # DS001 5.2: SDO tied to VDDIO selects 0x77; buildgen passes `address` only when a device's TOML names one.
    i2c = _make_i2c()
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    reader = BMP3XX_Reader(i2c, cfg_path=_tmp_cfg_path("default_address"))
    assert run(reader._bmp._read_byte(_REGISTER_CHIPID)) == _BMP388_CHIP_ID


def test_mean_atm_temp_defaults_to_the_standard_atmospheres_15_degc() -> None:
    _i2c, reader = _make_clean_reader("mean_atm_temp_default")
    assert run(reader.get_dict_cfg())["BMP3XX"]["MeanAtmTemp"] == 15.0


def test_each_offsets_lower_bound_is_legacys_and_mean_atm_temps_is_minus_40() -> None:
    # Legacy sensortask's PUT floors (PresOffset -500, TempOffset -10, SeaLevelOffset -1000); MeanAtmTemp's is -40 degC.
    _i2c, reader = _make_clean_reader("float_lower_bounds")
    for name, lo in (("PresOffset", -500.0), ("TempOffset", -10.0), ("SeaLevelOffset", -1000.0), ("MeanAtmTemp", -40.0)):
        assert run(reader.cfgmgr.write_config({name: lo}))[1] == {name: "Valid"}, name
        assert run(reader.cfgmgr.write_config({name: lo - 0.5}))[1] == {name: "Invalid"}, name


def test_the_three_offsets_default_to_zero() -> None:
    _i2c, reader = _make_clean_reader("offset_defaults")
    cfg = run(reader.get_dict_cfg())["BMP3XX"]
    assert (cfg["PresOffset"], cfg["TempOffset"], cfg["SeaLevelOffset"]) == (0.0, 0.0, 0.0), cfg


def test_store_bmp_reduces_to_sea_level_from_300_to_1250_hpa_inclusive() -> None:
    # The barometric helper's domain (DS001 Table 2's range): both edges inside, half a hPa past either outside.
    _i2c, reader = _make_clean_reader("slp_domain_edges")
    for pressure, inside in ((300.0, True), (1250.0, True), (299.5, False), (1250.5, False)):
        run(reader._store_bmp((pressure, 20.0, None)))
        slp = run(reader.get_data()).SLPres
        assert (slp == pressure) if inside else (slp is None), (pressure, slp)


def test_a_compensated_pressure_above_1250_hpa_warns_like_one_below_300() -> None:
    _i2c, reader = _make_clean_reader("slp_domain_warns_high")
    run(reader._store_bmp((1250.5, 20.0, None)))
    assert _count(reader, "W", "DERIVED_DOMAIN") == 1


def test_each_float_fields_upper_bound_is_legacys() -> None:
    # Legacy sensortask's PUT bounds (PresOffset 500, TempOffset 10, SeaLevelOffset 5000, MeanAtmTemp 50), as literals.
    _i2c, reader = _make_clean_reader("float_upper_bounds")
    for name, hi in (("PresOffset", 500.0), ("TempOffset", 10.0), ("SeaLevelOffset", 5000.0), ("MeanAtmTemp", 50.0)):
        assert run(reader.cfgmgr.write_config({name: hi}))[1] == {name: "Valid"}, name
        assert run(reader.cfgmgr.write_config({name: hi + 0.5}))[1] == {name: "Invalid"}, name


# ---------------------------------------------------------------------------
# Discrete allowed-value-set fields (PresOvers/TempOvers/FiltCoeff) - asy_config_manager.py's
# discrete-set validator, exercised end-to-end through the real ConfigManager. Closes the
# schema/hardware discrepancy the test above used to document.
# ---------------------------------------------------------------------------


def test_config_write_accepts_every_legal_discrete_value() -> None:
    _i2c, reader = _make_clean_reader("discrete_valid")
    for name, legal_values in _DISCRETE_FIELDS.items():
        for value in legal_values:
            ok, results = run(reader.cfgmgr.write_config({name: value}))
            assert ok is True
            assert results[name] in ("Valid", "Unchanged")
            stored = run(reader.cfgmgr.get_dict([name]))
            assert stored is not None
            assert stored[name] == value


def test_write_config_rejects_a_value_outside_the_discrete_osr_domain() -> None:
    # 20 is an "in type, in old-range" int that was never a real legal OSR value (only
    # 1/2/4/8/16/32 are) - exactly the gap this validator closes.
    _i2c, reader = _make_clean_reader("discrete_invalid_osr")
    for name in ("PresOvers", "TempOvers"):
        before = run(reader.cfgmgr.get_dict([name]))
        assert before is not None
        ok, results = run(reader.cfgmgr.write_config({name: 20}))
        assert ok is True
        assert results[name] == "Invalid"
        after = run(reader.cfgmgr.get_dict([name]))
        assert after == before  # untouched


def test_write_config_rejects_a_value_outside_the_discrete_iir_domain() -> None:
    # 100 is in the old [0, 127] range but not one of the real encoded IIR coefficients.
    _i2c, reader = _make_clean_reader("discrete_invalid_iir")
    before = run(reader.cfgmgr.get_dict(["FiltCoeff"]))
    ok, results = run(reader.cfgmgr.write_config({"FiltCoeff": 100}))
    assert ok is True
    assert results["FiltCoeff"] == "Invalid"
    assert run(reader.cfgmgr.get_dict(["FiltCoeff"])) == before


def test_write_config_rejects_wrong_type_for_a_discrete_field() -> None:
    _i2c, reader = _make_clean_reader("discrete_wrong_type")
    ok, results = run(reader.cfgmgr.write_config({"PresOvers": "8"}))
    assert ok is True
    assert results["PresOvers"] == "Invalid"


# ---------------------------------------------------------------------------
# get_dict_cfg(): live sensor readback overlay vs. pure config-file fields
# ---------------------------------------------------------------------------


def test_get_dict_cfg_overlays_live_sensor_readback_on_oversampling_and_filter_fields() -> None:
    i2c, reader = _make_clean_reader("dict_cfg_live")
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    run(reader._bmp.set_pressure_oversampling(8))
    run(reader._bmp.set_temperature_oversampling(4))
    run(reader._bmp.set_filter_coefficient(15))
    cfg = run(reader.get_dict_cfg())["BMP3XX"]
    assert cfg["PresOvers"] == 8  # live sensor value, not the config file's stored default (1)
    assert cfg["TempOvers"] == 4
    assert cfg["FiltCoeff"] == 15
    assert cfg["SampleInterval"] == 2  # pure config-file field, no live equivalent to read back


def test_get_dict_cfg_of_an_unreachable_sensor_is_the_unavailable_marker() -> None:
    # The marker in place of the whole map: no null a reader would take for an unset value, and no
    # config-file field beside it. The failed read keeps its one CHIP_GET entry, nothing more.
    i2c, reader = _make_clean_reader("dict_cfg_unreachable")
    fake(i2c).nak_addresses.add(_ADDR)
    assert run(reader.get_dict_cfg()) == {"BMP3XX": {"error": "unavailable"}}
    assert _count(reader, "E", "CHIP_GET") == 1
    assert _count(reader, "E", "CFG_CALLBACK_RAISED") == 0
    assert run(reader._read_sensor_dict()) is None  # the driver's half: None, not a map of nulls


def test_get_config_snapshot_holds_the_device_lock_once_for_the_whole_batch_not_per_field() -> None:
    # Regression test for BACKLOG.md's torn-read entry: get_dict_cfg()'s 3 config fields used to be
    # 3 independently-locked reads, so a concurrent setter could land between any two and produce a
    # dict mixing pre- and post-write values.

    i2c, reader = _make_clean_reader("config_snapshot_lock")
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    bmp = reader._bmp
    session = bmp._i2c_bmp3xx
    device = session.i2c_device
    lock = session.session_lock
    acquirers: list[object] = []
    real_acquire = lock.acquire

    async def counting_acquire() -> None:
        acquirers.append(asyncio.current_task())
        await real_acquire()

    lock.acquire = counting_acquire  # type: ignore[assignment]
    gate = asyncio.Event()
    real_get_bits = device.get_bits
    get_bits_calls = 0

    async def gated_get_bits(num_bits: int, reg_addr: int, start_bit: int, reg_width: int = 1, *, lsb_first: bool = True, addrsize: int | None = None) -> int | None:
        nonlocal get_bits_calls
        get_bits_calls += 1
        if get_bits_calls == 1:  # fake I2C calls never suspend, so the gate is the only place this can wait
            await gate.wait()
        return await real_get_bits(num_bits, reg_addr, start_bit, reg_width, lsb_first=lsb_first, addrsize=addrsize)

    device.get_bits = gated_get_bits  # type: ignore[method-assign]
    fake(i2c).log.clear()

    async def scenario() -> "tuple[tuple[int, int, int], int]":
        # The gate holds the snapshot inside its session while a setter waits for the same lock.
        snapshot_task = asyncio.create_task(bmp.get_config_snapshot())
        write_task = asyncio.create_task(bmp.set_pressure_oversampling(8))
        try:
            await asyncio.sleep(0)
            assert get_bits_calls == 1, "the snapshot never reached its first field read"
            assert not write_task.done(), "the setter wrote while the snapshot was parked between its field reads"
        finally:
            gate.set()
        snapshot = await snapshot_task
        await write_task
        return snapshot, acquirers.count(snapshot_task)

    snapshot, snapshot_acquires = run(scenario())
    assert snapshot == (1, 1, 0)  # x1, x1 and 0: the decode of the fake's untouched (zero) OSR and CONFIG bits
    pointers = _read_pointers(i2c)
    # The snapshot's three reads, then the setter's read-modify-write: its OSR write is the last transaction.
    assert pointers == [_REGISTER_OSR, _REGISTER_OSR, _REGISTER_CONFIG, _REGISTER_OSR], f"a write landed inside the snapshot: {pointers}"
    assert _writes_to(i2c, _REGISTER_OSR) == [len(fake(i2c).log) - 1]
    assert snapshot_acquires == 1  # one session hold for the batch, not one per field
    assert run(bmp.get_pressure_oversampling()) == 8


# ---------------------------------------------------------------------------
# Integration: BMP3XX_Reader driven with real asy_print_log.py/asy_base_classes.py/asy_i2c_driver.py
# collaborators (only the raw bus transaction layer is faked) - successful interaction, every error
# type those collaborators produce, and how a hardware fault propagates up to counters and state.
# ---------------------------------------------------------------------------


def test_init_bmp_succeeds_against_healthy_bus_and_applies_stored_config() -> None:
    i2c, reader = _make_clean_reader("init_ok")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    assert run(reader._init_bmp()) is True
    # config-file defaults (PresOvers=1, TempOvers=1, FiltCoeff=0) were pushed to the sensor
    assert run(reader._bmp.get_pressure_oversampling()) == 1
    assert run(reader._bmp.get_temperature_oversampling()) == 1
    assert run(reader._bmp.get_filter_coefficient()) == 0


def test_the_three_reader_level_setting_getters_all_report_the_live_sensor() -> None:
    # One of the three (pressure) was reached by the FRAM-backed bus-failure test; its two
    # siblings were never called at this layer at all, so neither their pass-through nor the
    # errno each logs was pinned. They are one contract - the maintenance-status trio.
    i2c, reader = _make_clean_reader("getter_trio")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    assert run(reader._init_bmp()) is True
    run(reader._bmp.set_pressure_oversampling(8))
    run(reader._bmp.set_temperature_oversampling(4))
    run(reader._bmp.set_filter_coefficient(3))
    assert run(reader.get_pressure_oversampling()) == 8
    assert run(reader.get_temperature_oversampling()) == 4
    assert run(reader.get_filter_coefficient()) == 3


def test_each_reader_level_setting_getter_degrades_with_a_chip_get_entry_on_a_dead_bus() -> None:
    # The three getters share the catalog's CHIP_GET class (numbers name the failure class, not the call site).
    i2c, reader = _make_clean_reader("getter_trio_dead")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    assert run(reader._init_bmp()) is True

    async def scenario() -> "tuple[ErrorLog, ErrorLog]":
        before = await reader.get_error_counter()
        fake(i2c).nak_addresses.add(_ADDR)  # every later transfer raises, as a pulled wire does
        assert await reader.get_pressure_oversampling() is None
        assert await reader.get_temperature_oversampling() is None
        assert await reader.get_filter_coefficient() is None
        return before, await reader.get_error_counter()

    before, after = run(scenario())
    assert after["BMP3XX"]["ErrCount"] == before["BMP3XX"]["ErrCount"] + 3  # one count per call
    assert after["BMP3XX"]["ErrNum"][-1] == code("E", "CHIP_GET")


def test_init_bmp_fails_and_logs_when_setup_raises() -> None:
    i2c, reader = _make_clean_reader("init_bad_chip")
    seed_chip_id(i2c, 0x99)  # unrecognized chip ID -> bmp.setup() raises RuntimeError
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)

    async def scenario() -> "tuple[bool, ErrorLog]":
        ok = await reader._init_bmp()
        counters = await reader.get_error_counter()
        return ok, counters

    ok, counters = run(scenario())
    assert ok is False
    log = counters["BMP3XX"]
    # "Error in initial setup", and no bus rung (C.7): the restart retries the setup.
    assert log["ErrCount"] == 1
    assert [log["ErrNum"][-1], log["ErrType"][-1]] == [code("E", "INIT"), "E"]


def test_init_bmp_fails_and_logs_when_config_data_unreadable() -> None:
    i2c, reader = _make_clean_reader("init_bad_cfg")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    reader.cfgmgr.valid = False  # simulate an unreadable/corrupted per-sensor config file

    async def scenario() -> "tuple[bool, ErrorLog]":
        ok = await reader._init_bmp()
        counters = await reader.get_error_counter()
        return ok, counters

    ok, counters = run(scenario())
    assert ok is False
    assert counters["BMP3XX"]["ErrNum"][-1] == code("E", "CFG_READ")  # "Error reading config data!"
    # Each layer keeps its own entry: the reader's fallback here, the store's refusal there.
    assert run(reader.cfgmgr.pr.get_log())[reader.cfgmgr.name]["ErrNum"][-1] == code("E", "CFG_NOT_VALID")


def test_read_bmp_captures_the_default_compensation_values_when_config_unreadable() -> None:
    # _read_bmp() captures the compensation values before the conversion; an unreadable config logs CFG_READ and
    # captures the documented [0.0, 0.0, 0.0, 15.0] fallback, so a real new conversion is stored uncompensated.
    i2c, reader = _make_clean_reader("store_fallback_cfg")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    ok, results_valid = run(
        reader.cfgmgr.write_config(
            {"PresOffset": 10.0, "TempOffset": 2.0, "SeaLevelOffset": 100.0, "MeanAtmTemp": 25.0},
        ),
    )
    assert ok is True
    assert all(status == "Valid" for status in results_valid.values())
    assert run(reader._init_bmp()) is True
    results = run(reader._read_bmp())
    assert results[0] is not None
    assert results[1] is not None

    # Baseline first, with the config readable: the stored offsets really are applied, so the
    # fallback assertions below can't pass just because every offset happened to be 0.0 anyway.
    run(reader._store_bmp(results))
    compensated = run(reader.get_data())
    assert abs(compensated.Pres - (results[0] - 10.0)) < 1e-9
    assert abs(compensated.Temp - (results[1] - 2.0)) < 1e-9

    reader.cfgmgr.valid = False  # simulate an unreadable/corrupted per-sensor config file

    async def scenario() -> "tuple[BMPResults, ErrorLog]":
        results = await reader._read_bmp()  # the capture falls back here, before the conversion
        await reader._store_bmp(results)
        return results, await reader.get_error_counter()

    results, counters = run(scenario())
    log = counters["BMP3XX"]
    assert log["ErrNum"][-1] == code("E", "CFG_READ")  # "Error reading config data!"
    assert log["ErrType"][-1] == "E"
    assert run(reader.cfgmgr.pr.get_log())[reader.cfgmgr.name]["ErrNum"][-1] == code("E", "CFG_NOT_VALID")

    fallback = run(reader.get_data())
    assert fallback.Pres == results[0]  # PresOffset fell back to 0.0, not the stored 10.0
    assert fallback.Temp == results[1]  # TempOffset fell back to 0.0, not the stored 2.0
    # SeaLevelOffset fell back to 0.0 too, and pressure_at_height()'s height offset is then exactly zero,
    # so the sea-level-reduced pressure equals the local one (e^0 == 1) - which also means the
    # MeanAtmTemp fallback (15.0) has no observable effect at this height offset, by construction.
    assert fallback.SLPres == results[0]
    assert fallback.SLPres != compensated.SLPres  # the stored 100.0 offset really did change it
    assert results[2] == fallback.TS  # timestamp is passed through untouched either way


def test_an_unreadable_compensation_config_logs_one_entry_and_one_line_per_failed_read() -> None:
    # A stored float of the wrong type passes init (the int batch reads) and fails every cycle's capture. The read
    # still runs each cycle, on the fallback, and each failed capture persists and prints CFG_READ.
    _i2c, reader = _healthy_reader("cfg_read_each")
    reader.pr.level = 1  # the error level: the reader's console lines print

    def cycles(n: int) -> "tuple[int, int]":
        with record_prints(reader.pr) as recorder:
            for _ in range(n):
                assert run(reader._read_bmp())[0] is not None  # measured on the fallback compensation
        entries = run(reader.get_error_counter())["BMP3XX"]["ErrCount"]
        assert isinstance(entries, int)
        return entries, sum(1 for line in recorder.lines if "Error reading config data!" in line)

    base, _ = cycles(0)
    reader.cfgmgr._cache["PresOffset"] = "damaged"
    assert cycles(3) == (base + 3, 3)
    assert _used(reader)[-1] == code("E", "CFG_READ")
    reader.cfgmgr._cache["PresOffset"] = 0.0
    assert cycles(1) == (base + 3, 0)  # a good capture logs nothing


def test_reader_read_error_check_threshold_and_self_heal() -> None:
    # asy_base_classes.py's real _error_check(): a bus disturbance appearing after a clean init must
    # accumulate consecutive failures past max_module_error before giving up, and a later success
    # must unwind that streak - the self-healing _read_loop() relies on for a transient disconnect.
    i2c, reader = _make_clean_reader("threshold", max_module_error=2)
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))

    async def scenario() -> "list[bool]":
        assert await reader._init_bmp()
        fake(i2c).nak_addresses.add(_ADDR)
        outcomes = []
        for _ in range(3):  # max_module_error=2 -> the 3rd consecutive failure crosses the threshold
            results = await reader._read_bmp()
            outcomes.append(await reader._error_check(results))
        fake(i2c).nak_addresses.discard(_ADDR)
        recovered = await reader._read_bmp()
        outcomes.append(await reader._error_check(recovered))
        return outcomes

    with UTCValid():  # a good read's TS is a number, so only the faulted cycles count
        assert run(scenario()) == [True, True, False, True]
    # The 2nd failure runs the participant rung, whose soft reset fails on the NAKing bus (its one CHIP_SET entry).
    assert _used(reader)[-8:] == [
        code("E", "READ"), code("E", "STREAK"), code("E", "READ"), code("E", "STREAK"),
        code("E", "CHIP_SET"), code("E", "READ"), code("E", "STREAK"), code("E", "GIVE_UP"),
    ]


def test_reader_error_counter_reflects_read_failures_via_print_log() -> None:
    i2c, reader = _make_clean_reader("err_counter_shape")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)

    async def scenario() -> "ErrorLog":
        assert await reader._init_bmp()
        fake(i2c).nak_addresses.add(_ADDR)
        await reader._read_bmp()  # READ, "Read failed:"
        return await reader.get_error_counter()

    counters = run(scenario())["BMP3XX"]
    assert counters["ErrCount"] == 1
    assert counters["ErrNum"][-1] == code("E", "READ")
    assert counters["ErrType"][-1] == "E"


def test_reader_read_bmp_triggers_exactly_one_measurement_cycle() -> None:
    # Reader-level counterpart of the single-measurement-cycle test above: confirms _read_bmp()
    # itself, not just the low-level method it calls, triggers one physical conversion per read
    # cycle rather than the two the old get_pressure()+get_temperature() pattern produced.
    i2c, reader = _make_clean_reader("single_measurement")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    assert run(reader._init_bmp())
    fake(i2c).log.clear()  # only count triggers from the read itself, not setup()'s own traffic

    results = run(reader._read_bmp())

    assert results[0] is not None
    assert results[1] is not None
    assert _count_forced_mode_triggers(i2c) == 1


def test_two_failed_reads_reset_the_chip_and_reapply_the_stored_config() -> None:
    i2c, reader = _healthy_reader("rung_reapply", PresOvers=8, TempOvers=4, FiltCoeff=3)
    fake(i2c).inject_fault("readfrom_into", OSError, errno_mod.EIO, "no ACK", times=2, match=_REGISTER_STATUS)  # the bursts
    fake(i2c).log.clear()
    assert _cycle(reader) is True
    assert _writes_to(i2c, _REGISTER_CMD) == []  # the 1st failure: the retry is the next cycle
    assert _cycle(reader) is True
    cmd = _writes_to(i2c, _REGISTER_CMD)
    assert len(cmd) == 1 and fake(i2c).log[cmd[0]] == ("writeto", _ADDR, bytes([_REGISTER_CMD, 0xB6]), True)
    osr, config = _writes_to(i2c, _REGISTER_OSR), _writes_to(i2c, _REGISTER_CONFIG)
    assert len(osr) == 2 and len(config) == 1 and cmd[0] < min(osr) and cmd[0] < config[0]
    assert run(reader._bmp.get_config_snapshot()) == (8, 4, 3)  # the stored values, back in the chip
    assert _count(reader, "W", "DEVICE_RECOVERY") == 1
    assert _count(reader, "E", "CHIP_SET") == 0


def test_a_rejected_reset_logs_one_chip_set_error_and_writes_no_config() -> None:
    i2c, reader = _healthy_reader("rung_rejected", PresOvers=8)
    fake(i2c).inject_fault("readfrom_into", OSError, errno_mod.EIO, "no ACK", times=2, match=_REGISTER_STATUS)
    assert _cycle(reader) is True
    seed_err(i2c, 0x02)  # ERR_REG cmd_err: the chip refuses the soft reset (not fatal_err, bit 0)
    fake(i2c).log.clear()
    assert _cycle(reader) is True
    assert len(_writes_to(i2c, _REGISTER_CMD)) == 1
    assert _writes_to(i2c, _REGISTER_OSR) == [] and _writes_to(i2c, _REGISTER_CONFIG) == []
    assert _count(reader, "E", "CHIP_SET") == 1
    assert _count(reader, "W", "DEVICE_RECOVERY") == 0


def test_a_config_read_failure_at_setup_runs_no_bus_rung() -> None:
    i2c, reader = _make_clean_reader("rung_cfg_read")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    reader.cfgmgr.valid = False
    fake(i2c).log.clear()
    assert run(reader._init_bmp()) is False
    assert not any(entry[0] == "init" for entry in fake(i2c).log)  # the controller was never re-initialised
    assert _count(reader, "W", "BUS_RECOVERY") == 0
    assert _used(reader)[-1] == code("E", "CFG_READ")


def test_a_put_racing_the_recovery_ends_with_the_puts_value_in_the_chip() -> None:
    # The rung holds the setter lock across the reset and the re-apply: a PUT landing in between waits, then
    # writes its own value, so the re-apply of the stored one cannot overwrite it.
    _i2c, reader = _healthy_reader("rung_put_race")
    real_reset = reader._bmp.reset
    puts: list[asyncio.Task[WriteValidity]] = []
    waited = []

    async def reset_then_put() -> None:
        await real_reset()
        puts.append(asyncio.create_task(_put(reader, {"PresOvers": 8})))
        await _settle(5)
        waited.append(not puts[0].done())

    reader._bmp.reset = reset_then_put  # type: ignore[method-assign]  # the real reset, then the racing PUT

    async def scenario() -> "tuple[bool, WriteValidity]":
        ok = await reader._recover_device()
        return ok, await puts[0]

    ok, results = run(scenario())
    assert ok is True
    assert waited == [True]  # the PUT waited out the recovery
    assert results == {"PresOvers": "Valid"}
    assert run(reader._bmp.get_pressure_oversampling()) == 8
    assert run(reader.cfgmgr.get_dict(["PresOvers"])) == {"PresOvers": 8}


def test_a_pres_offset_put_during_a_conversion_does_not_change_the_stored_sample() -> None:
    _i2c, reader = _healthy_reader("capture_rule")
    real = reader._bmp.get_pressure_and_temperature

    async def put_mid_conversion() -> "tuple[float, float]":
        assert await _put(reader, {"PresOffset": 10.0}) == {"PresOffset": "Valid"}
        return await real()

    reader._bmp.get_pressure_and_temperature = put_mid_conversion  # type: ignore[method-assign]  # a PUT, then the real conversion
    results = run(reader._read_bmp())
    run(reader._store_bmp(results))
    assert run(reader.get_data()).Pres == results[0]  # the 0.0 captured before the conversion
    reader._bmp.get_pressure_and_temperature = real  # type: ignore[method-assign]
    results = run(reader._read_bmp())
    run(reader._store_bmp(results))
    assert results[0] is not None
    assert abs(run(reader.get_data()).Pres - (results[0] - 10.0)) < 1e-9  # the next cycle captures the PUT's value


def test_a_pres_offset_that_leaves_the_formula_domain_publishes_no_sea_level_pressure_and_warns() -> None:
    # 713.77 hPa planted, PresOffset 450: Pres 263.77 is outside pressure_at_height()'s 300-1250 hPa.
    _i2c, reader = _healthy_reader("derived_domain", PresOffset=450.0)
    for cycle in (1, 2):
        run(reader._store_bmp(run(reader._read_bmp())))
        data = run(reader.get_data())
        assert abs(data.Pres - (_EXPECTED_PRESSURE_HPA - 450.0)) < 1e-6
        assert data.SLPres is None
        log = run(reader.get_error_counter())["BMP3XX"]
        assert _count(reader, "W", "DERIVED_DOMAIN") == 1  # a steady misconfiguration keeps one slot
        assert log["ErrCount"] == cycle
    _i2c, reader = _healthy_reader("derived_domain_ok", PresOffset=10.0)
    run(reader._store_bmp(run(reader._read_bmp())))
    assert run(reader.get_data()).SLPres is not None
    assert run(reader.get_error_counter())["BMP3XX"]["ErrCount"] == 0


def test_a_reading_outside_the_operating_range_logs_a_failed_read() -> None:
    i2c, reader = _healthy_reader("read_range")
    seed_data(i2c, _adc_to_data6(0xFFFFFF, _ADC_T))  # far above 1250 hPa
    results = run(reader._read_bmp())
    assert results[0] is None and results[1] is None
    assert _used(reader) == [code("E", "READ")]  # "Read failed:", as any other failed read
    assert run(reader._error_check(results)) is True
    assert reader._err_cnt_internal == 1  # it still counts as a failed read


def test_the_log_config_sets_both_loggers_length_and_level() -> None:
    reader = BMP3XX_Reader(_make_i2c(), address=_ADDR, cfg_path=_tmp_cfg_path("log_config"), log=LogConfig(None, 3, 2))
    for pr in (reader.pr, reader.cfgmgr.pr):
        assert len(pr.history) == 3
        assert pr.level == 2


def test_reader_uses_fram_backed_print_log_when_fram_provided() -> None:
    # asy_print_log.py's PrintLogHistoryStore path (FRAM-backed, survives a reboot) is never exercised
    # by the default in-memory tests above - this drives it through a real FRAMManager against
    # tests/_fram_chip_fake.py's simulated chip, the pattern tests/test_asy_print_log.py uses.
    manager, chip = make_fram_manager()
    run(manager.setup())

    i2c = _make_i2c()
    fake(i2c).nak_addresses.add(_ADDR)
    cfg_path = _tmp_cfg_path("fram_backed")
    reader = BMP3XX_Reader(i2c, address=_ADDR, cfg_path=cfg_path, log=LogConfig(manager, 10, None))
    assert isinstance(reader.pr, PrintLogHistoryStore)
    assert isinstance(reader.cfgmgr.pr, PrintLogHistoryStore)  # CFGMGR_BMP3XX shares the log config

    async def scenario() -> "ErrorLog":
        await reader.setup()  # the boot batch's setup(): the FRAM-backed logger first
        await reader.get_pressure_oversampling()  # bus failure -> logs via self.pr (FRAM-backed)
        return await reader.get_error_counter()

    counters = run(scenario())
    assert counters["BMP3XX"]["ErrCount"] == 1

    # Simulate a reboot: a fresh SPI bus/manager/reader wired to the SAME underlying chip memory
    # (a real reboot re-constructs everything downstream of the physical chip), replaying the same
    # get_chunk() sequence - genuinely round-trips the real dual-copy+CRC on-chip format.
    manager2, _ = make_fram_manager(chip=chip)
    run(manager2.setup())
    rebooted_reader = BMP3XX_Reader(i2c, address=_ADDR, cfg_path=cfg_path, log=LogConfig(manager2, 10, None))

    async def reboot_scenario() -> "ErrorLog":
        await rebooted_reader.setup()  # loads persisted history from FRAM
        return await rebooted_reader.get_error_counter()

    rebooted_counters = run(reboot_scenario())
    assert rebooted_counters["BMP3XX"]["ErrCount"] == 1


# ---------------------------------------------------------------------------
# get_filter_coefficient()/_read_register() - deinitialized-bus fault path (asy_i2c_driver.py's
# "self._i2c is None" sentinel turned into a raised OSError), the read-side counterpart of
# test_bus_deinit_write_no_ops_silently_but_read_raises_oserror above.
# ---------------------------------------------------------------------------


def test_get_filter_coefficient_raises_oserror_on_deinitialized_bus() -> None:
    i2c, bmp = ready_bmp()
    i2c.deinit()
    try:
        run(bmp.get_filter_coefficient())
        raised = False
    except OSError as e:
        raised = "failed to read filter coefficient" in str(e)
    assert raised


def test_get_config_snapshot_raises_oserror_on_deinitialized_bus() -> None:
    # The batch getter's own None guard, which the single-field ones above have tests for and it
    # did not. Same layer contract: BMP3XX_I2C is allowed to raise, and a mid-batch fault must
    # fail the whole snapshot rather than return two good fields and a wrong third.
    i2c, bmp = ready_bmp()
    i2c.deinit()
    try:
        run(bmp.get_config_snapshot())
        raised = False
    except OSError as e:
        raised = "failed to read oversampling/filter bit-fields" in str(e)
    assert raised


def _none_at(device: "I2CDevice", failing: int) -> None:
    # Makes the device's get_bits() answer None on its call number `failing` (0-based), as a failed bus read does.
    real_get_bits = device.get_bits
    calls = [0]

    async def get_bits(num_bits: int, reg_addr: int, start_bit: int, reg_width: int = 1, *, lsb_first: bool = True, addrsize: int | None = None) -> int | None:
        calls[0] += 1
        if calls[0] - 1 == failing:
            return None
        return await real_get_bits(num_bits, reg_addr, start_bit, reg_width, lsb_first=lsb_first, addrsize=addrsize)

    device.get_bits = get_bits  # type: ignore[method-assign]


def test_get_config_snapshot_decodes_only_the_documented_field_bits() -> None:
    # DS001 Table 41 defines OSR bits 5..0 and Table 44 CONFIG bits 3..1; the bits above them are set here.
    i2c, bmp = ready_bmp()
    fake(i2c).registers[(_ADDR, _REGISTER_OSR)] = bytearray([0xC0 | 1 << 3])  # osr_t x2, osr_p x1
    fake(i2c).registers[(_ADDR, _REGISTER_CONFIG)] = bytearray([0xF0])  # iir_filter coef_0
    assert run(bmp.get_config_snapshot()) == (1, 2, 0)


def test_get_config_snapshot_fails_whole_when_any_single_field_reads_none() -> None:
    for failing in range(3):
        _i2c, bmp = ready_bmp()
        _none_at(bmp._i2c_bmp3xx.i2c_device, failing)
        try:
            run(bmp.get_config_snapshot())
            message = ""
        except OSError as e:
            message = str(e)
        assert message == "failed to read oversampling/filter bit-fields", (failing, message)


def test_get_config_snapshot_refuses_a_reserved_osr_encoding_instead_of_indexing_past_the_table() -> None:
    # _OSR_SETTINGS has six entries for a three-bit field, so encodings 6 and 7 are reserved by
    # the datasheet and readable off a real chip. Unguarded, they would IndexError out of a
    # method whose callers only expect OSError.
    i2c, bmp = ready_bmp()
    fake(i2c).registers[(_ADDR, _REGISTER_OSR)] = bytearray([0x07])  # osr_p = 7, reserved
    try:
        run(bmp.get_config_snapshot())
        raised = False
    except OSError as e:
        raised = "reserved encoding" in str(e)
    except IndexError:
        raised = False
    assert raised, "a reserved OSR encoding must surface as OSError, not IndexError or a wrong setting"


def test_read_byte_raises_oserror_on_deinitialized_bus() -> None:
    i2c, bmp = _make_bmp()
    i2c.deinit()
    try:
        run(bmp._read_byte(_REGISTER_CHIPID))
        raised = False
    except OSError as e:
        raised = "failed to read" in str(e)
    assert raised


# ---------------------------------------------------------------------------
# Reader.get_data() / get_dict_data() (SPECIFICATION.md Part C.4.2) - never exercised by any test
# above, unlike asy_scd30_driver.py's/asy_sgp40_driver.py's own test files.
# ---------------------------------------------------------------------------


def test_get_data_returns_all_none_before_any_successful_read() -> None:
    reader = _make_reader("get_data_initial")
    assert run(reader.get_data()) == BMP3XX(None, None, None, None)


def test_get_data_and_get_dict_data_reflect_a_stored_reading() -> None:
    i2c, reader = _make_clean_reader("get_data_stored")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    assert run(reader._init_bmp())
    with UTCValid():
        results = run(reader._read_bmp())
    run(reader._store_bmp(results))

    data = run(reader.get_data())
    assert data.Pres is not None
    assert data.Temp is not None
    assert data.SLPres is not None
    assert data.TS is not None

    as_dict = run(reader.get_dict_data())["BMP3XX"]
    assert as_dict["Pres"] == data.Pres
    assert as_dict["Temp"] == data.Temp
    assert as_dict["SLPres"] == data.SLPres
    assert as_dict["TS"] == data.TS


# ---------------------------------------------------------------------------
# Task/timer starters (SPECIFICATION.md Part C.9) - get_task_starters()/get_timer_starters()'s
# shape was never checked, and none of the starter methods they return were ever actually called,
# unlike asy_sgp40_driver.py's own test_start_asy_read_returns_a_real_task.
# ---------------------------------------------------------------------------


def test_get_task_starters_returns_read_and_trigger_starters() -> None:
    reader = _make_reader("task_starters")
    assert reader.get_task_starters() == [reader.start_asy_read, reader.start_asy_trigger]


def test_get_cfg_schema_matches_the_full_schema() -> None:
    reader = _make_reader("schema")
    assert reader.get_cfg_schema() == _FULL_SCHEMA  # the module's schema, read from its source


def test_push_callbacks_registered_for_every_live_field_only() -> None:
    reader = _make_reader("push_callbacks")
    assert set(reader._push_callbacks) == {"SampleInterval", "PresOvers", "TempOvers", "FiltCoeff"}
    # PresOffset/TempOffset/SeaLevelOffset/MeanAtmTemp are persist-only compensation-math inputs.


def test_set_dict_cfg_pressure_oversampling_end_to_end_persists_and_pushes() -> None:
    i2c, reader = _make_clean_reader("set_dict_cfg_pov")
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    results = run(reader._set_dict_cfg({"PresOvers": 8}, reader.get_cfg_schema()))
    assert results == {"PresOvers": "Valid"}
    assert run(reader.cfgmgr.get_dict(["PresOvers"])) == {"PresOvers": 8}  # persisted
    assert run(reader._bmp.get_pressure_oversampling()) == 8  # pushed live to the sensor


def test_set_dict_cfg_pressure_oversampling_bus_failure_reports_field_as_failed() -> None:
    # Persisted successfully (a config write has no hardware dependency) but the live push fails,
    # so per-field status reflects the push outcome; asy_base_classes.py's failed-push recovery chain
    # then corrects the persisted value back.

    # BMP3xx does register a _get_callbacks entry for this field, but a blanket address NAK fails
    # the getter's own read too, so this falls through to the pre-write snapshot rung - established
    # as 4 first, distinct from both the requested 8 and the schema default (1).
    i2c, reader = _make_clean_reader("set_dict_cfg_pov_busfail")
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    run(reader._set_dict_cfg({"PresOvers": 4}, reader.get_cfg_schema()))

    fake(i2c).nak_addresses.add(_ADDR)
    results = run(reader._set_dict_cfg({"PresOvers": 8}, reader.get_cfg_schema()))
    assert results == {"PresOvers": "Failed"}
    assert run(reader.cfgmgr.get_dict(["PresOvers"])) == {"PresOvers": 4}  # corrected, not left at 8


def test_set_dict_cfg_pressure_oversampling_write_fails_but_getter_recovers_real_sensor_value() -> None:
    # A narrower fault than the blanket NAK above: only the write half of set_bits() fails,
    # leaving reads - and the registered getter - functional. Desyncs the sensor's real register
    # state from the persisted value, so a pass can only come from the getter rung winning.
    i2c, reader = _make_clean_reader("set_dict_cfg_pov_getter_recovers")
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    run(reader._bmp.set_pressure_oversampling(2))
    assert run(reader.cfgmgr.get_dict(["PresOvers"])) == {"PresOvers": 1}  # untouched schema default

    # set_bits()'s write half only: a match on the register would also hit its read half's pointer write,
    # which carries the same register byte, so the one OSR writeto with a stop is failed directly.
    bus = fake(i2c)
    real_writeto = bus.writeto
    pending = [True]

    def fail_the_osr_write(address: int, buf: object, stop: bool = True) -> int:
        if pending[0] and stop and bytes(buf)[:1] == bytes([_REGISTER_OSR]):  # type: ignore[call-overload]
            pending[0] = False
            raise OSError(errno_mod.EIO, "no ACK on write")
        return real_writeto(address, buf, stop)

    bus.writeto = fail_the_osr_write  # type: ignore[method-assign]
    results = run(reader._set_dict_cfg({"PresOvers": 8}, reader.get_cfg_schema()))
    assert pending == [False]  # the write half did fail
    assert results == {"PresOvers": "Failed"}
    # Recovered via the live getter (2, the sensor's real state) - neither the requested-but-failed
    # 8 nor cfgmgr's own pre-write snapshot (1).
    assert run(reader.cfgmgr.get_dict(["PresOvers"])) == {"PresOvers": 2}
    assert run(reader._bmp.get_pressure_oversampling()) == 2  # sensor register itself untouched


def test_set_dict_cfg_multi_field_discrete_and_continuous_together() -> None:
    i2c, reader = _make_clean_reader("set_dict_cfg_multi")
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    results = run(
        reader._set_dict_cfg(
            {"PresOvers": 20, "FiltCoeff": 15, "PresOffset": 12.5}, reader.get_cfg_schema(),
        ),
    )
    assert results == {"PresOvers": "Invalid", "FiltCoeff": "Valid", "PresOffset": "Valid"}
    assert run(reader._bmp.get_filter_coefficient()) == 15
    assert run(reader.cfgmgr.get_dict(["PresOffset"])) == {"PresOffset": 12.5}


def test_set_dict_cfg_multiple_simultaneously_invalid_discrete_fields_neither_pushed() -> None:
    # Both PresOvers and FiltCoeff invalid at once, not just one amid otherwise-valid fields as
    # the multi-field test above already covers. Confirms independence holds and neither push fires
    # when two discrete-set fields are both out of range, while a third valid field still persists.
    i2c, reader = _make_clean_reader("set_dict_cfg_multi_invalid")
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    results = run(reader._set_dict_cfg({"PresOvers": 20, "FiltCoeff": 99, "TempOvers": 4}, reader.get_cfg_schema()))
    assert results == {"PresOvers": "Invalid", "FiltCoeff": "Invalid", "TempOvers": "Valid"}
    assert run(reader.cfgmgr.get_dict(["PresOvers", "FiltCoeff"])) == {
        "PresOvers": 1,
        "FiltCoeff": 0,
    }  # both untouched, still their schema defaults
    assert run(reader._bmp.get_temperature_oversampling()) == 4  # the one valid field still pushed


def test_set_dict_cfg_temperature_oversampling_end_to_end_persists_and_pushes() -> None:
    i2c, reader = _make_clean_reader("set_dict_cfg_tov")
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    results = run(reader._set_dict_cfg({"TempOvers": 4}, reader.get_cfg_schema()))
    assert results == {"TempOvers": "Valid"}
    assert run(reader.cfgmgr.get_dict(["TempOvers"])) == {"TempOvers": 4}
    assert run(reader._bmp.get_temperature_oversampling()) == 4


def test_set_dict_cfg_sample_interv_end_to_end_persists_and_pushes() -> None:
    # SampleInterval's "push" is a pure in-memory software knob (_trigger_period), not I2C - no bus
    # seeding needed.
    reader = _make_reader("set_dict_cfg_si")
    results = run(reader._set_dict_cfg({"SampleInterval": 45}, reader.get_cfg_schema()))
    assert results == {"SampleInterval": "Valid"}
    assert run(reader.cfgmgr.get_dict(["SampleInterval"])) == {"SampleInterval": 45}
    assert reader._trigger_period == 45


def test_set_dict_cfg_coerces_int_field_before_pushing_not_just_persisting() -> None:
    # The push loop must dispatch the coerced (int) shape that was persisted, not the caller's raw
    # float: coercion accepts an integral float for an int-typed field (Part A.8), but every BMP3xx
    # push wrapper checks `type(value) is not int` and would report "Failed", reverting the write.
    i2c, reader = _make_clean_reader("set_dict_cfg_coerce_push")
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    results = run(reader._set_dict_cfg({"TempOvers": 4.0}, reader.get_cfg_schema()))
    assert results == {"TempOvers": "Valid"}
    assert run(reader.cfgmgr.get_dict(["TempOvers"])) == {"TempOvers": 4}
    assert run(reader._bmp.get_temperature_oversampling()) == 4


def test_set_dict_cfg_coerces_pure_software_int_field_before_pushing() -> None:
    # Same regression as above, for the pure-software (non-I2C) SampleInterval push path.
    reader = _make_reader("set_dict_cfg_coerce_push_sw")
    results = run(reader._set_dict_cfg({"SampleInterval": 45.0}, reader.get_cfg_schema()))
    assert results == {"SampleInterval": "Valid"}
    assert run(reader.cfgmgr.get_dict(["SampleInterval"])) == {"SampleInterval": 45}
    assert reader._trigger_period == 45


def test_push_wrapper_functions_reject_a_non_int_value_defensively() -> None:
    # _set_dict_cfg only ever invokes these with an already schema-validated int (see each
    # wrapper's own comment) - calling them directly with the wrong type exercises the defensive
    # branch a real caller can't actually reach.
    reader = _make_reader("push_wrapper_reject")
    for wrapper_name in ("_push_trigger_s", "_push_pressure_oversampling", "_push_temperature_oversampling", "_push_filter_coefficient"):
        wrapper = getattr(reader, wrapper_name)
        assert run(wrapper("not an int")) is False
        assert run(wrapper(1.5)) is False
        assert run(wrapper(True)) is False  # bool is not int for this purpose, matching asy_config_manager.py


def test_trigger_starters_hold_the_trigger_timer_and_timer_starters_nothing() -> None:
    reader = _make_reader("timer_starters")
    assert reader.get_trigger_starters() == [reader.start_timer]
    assert reader.get_timer_starters() == []


def test_start_asy_read_returns_a_real_task() -> None:
    reader = _make_reader("start_read")

    async def scenario() -> bool:
        task = reader.start_asy_read()
        await asyncio.sleep(0)
        is_task = isinstance(task, asyncio.Task)
        await cancel(task)
        return is_task

    assert run(scenario()) is True


def test_start_asy_trigger_returns_a_real_task() -> None:
    reader = _make_reader("start_trigger")

    async def scenario() -> bool:
        task = reader.start_asy_trigger()
        await asyncio.sleep(0)
        is_task = isinstance(task, asyncio.Task)
        await cancel(task)
        return is_task

    assert run(scenario()) is True


def test_start_timer_arms_a_real_periodic_timer_that_drives_base_trigger_event() -> None:
    reader = _make_reader("start_timer")
    reader.start_timer()
    assert reader._trigger_timer.mode == FakeTimer.PERIODIC
    assert reader._trigger_timer.period == 1000

    reader._trigger_timer.trigger()

    async def scenario() -> bool:
        fired = True
        try:
            await asyncio.wait_for(reader._base_trigger_event.wait(), _EVENT_WAIT_S)
        except asyncio.TimeoutError:
            fired = False
        return fired

    assert run(scenario()) is True


def test_start_timer_degrades_gracefully_when_the_trigger_timer_cannot_be_armed() -> None:
    # Real rp2 Timer.init() raises OSError(ENOMEM) when the alarm pool is exhausted; start_timer() runs
    # inside SystemService.start_timers()' trigger sequencing and must not raise into it.
    reader = _make_reader("start_timer_oserror")
    with RaiseOnArm():
        reader.start_timer()  # must not raise despite the timer failing to arm
    assert reader._trigger_timer.period == -1  # never actually armed
    assert reader._trigger_timer.callback is None  # nothing wired to _base_trigger_event either
    assert run(reader.get_error_counter())["BMP3XX"]["ErrCount"] == 0  # a console line, never a persisted entry


def test_start_timer_degrades_gracefully_on_a_memory_error_while_arming() -> None:
    # MemoryError is not an OSError subclass (SPECIFICATION.md Part F), so start_timer()'s
    # `except (OSError, MemoryError)` needs that second arm spelled out - without it a heap-
    # exhausted arming attempt propagates straight out of this synchronous starter.
    reader = _make_reader("start_timer_memoryerror")
    with RaiseOnArm(MemoryError):
        reader.start_timer()  # must not raise despite the timer failing to arm
    assert reader._trigger_timer.period == -1  # never actually armed
    assert reader._trigger_timer.callback is None


def test_stop_timer_deinits_the_trigger_timer() -> None:
    reader = _make_reader("stop_timer")
    reader.start_timer()
    reader.stop_timer()
    assert reader._trigger_timer.deinit_called is True


# ---------------------------------------------------------------------------
# _trigger_loop() - the shared 1 Hz base tick divided down by the sample interval (SPECIFICATION.md C.9).
# ---------------------------------------------------------------------------


def test_trigger_loop_sets_the_read_event_once_the_configured_period_elapses() -> None:
    reader = _make_reader("base_trigger")
    run(reader.set_trigger_s(3))

    async def scenario() -> "tuple[int, int, bool]":
        task = asyncio.create_task(reader._trigger_loop())
        await _settle(3)  # let _trigger_loop() reach its first wait()
        reader._base_trigger_event.set()
        await _settle(3)
        counter_after_1 = reader._trigger_counter
        reader._base_trigger_event.set()
        await _settle(3)
        counter_after_2 = reader._trigger_counter
        reader._base_trigger_event.set()
        await _settle(3)
        fired = True
        try:
            await asyncio.wait_for(reader._read_event.wait(), _EVENT_WAIT_S)
        except asyncio.TimeoutError:
            fired = False
        await cancel(task)
        return counter_after_1, counter_after_2, fired

    counter_after_1, counter_after_2, fired = run(scenario())
    assert counter_after_1 == 1
    assert counter_after_2 == 2
    assert fired is True
    assert reader._trigger_counter == 0  # reset back to 0 once the period fires


# ---------------------------------------------------------------------------
# Reader-level set_temperature_oversampling()/set_filter_coefficient() - only their protocol-layer
# counterparts and set_pressure_oversampling()'s own Reader wrapper were exercised above; these two
# forwards share the same success/log-and-return-False shape (SPECIFICATION.md Part C.7).
# ---------------------------------------------------------------------------


def test_reader_set_temperature_oversampling_applies_the_value_and_returns_true() -> None:
    _i2c, reader = _make_clean_reader("set_tov_ok")
    assert run(reader.set_temperature_oversampling(8)) is True
    assert run(reader._bmp.get_temperature_oversampling()) == 8


def test_reader_set_temperature_oversampling_logs_and_returns_false_on_bus_failure() -> None:
    reader = _make_reader("set_tov_fail")

    async def scenario() -> "tuple[bool, ErrorLog]":
        ok = await reader.set_temperature_oversampling(4)
        counters = await reader.get_error_counter()
        return ok, counters

    ok, counters = run(scenario())
    assert ok is False
    assert counters["BMP3XX"]["ErrNum"][-1] == code("E", "CHIP_SET")


def test_reader_set_filter_coefficient_applies_the_value_and_returns_true() -> None:
    _i2c, reader = _make_clean_reader("set_fc_ok")
    assert run(reader.set_filter_coefficient(15)) is True
    assert run(reader._bmp.get_filter_coefficient()) == 15


def test_reader_set_filter_coefficient_logs_and_returns_false_on_bus_failure() -> None:
    reader = _make_reader("set_fc_fail")

    async def scenario() -> "tuple[bool, ErrorLog]":
        ok = await reader.set_filter_coefficient(31)
        counters = await reader.get_error_counter()
        return ok, counters

    ok, counters = run(scenario())
    assert ok is False
    assert counters["BMP3XX"]["ErrNum"][-1] == code("E", "CHIP_SET")


# ---------------------------------------------------------------------------
# _read_loop() - end-to-end wiring, driven via real trigger events and cancellation (matches
# asy_scd30_driver.py's/asy_sgp40_driver.py's own _read_loop() test convention).
# ---------------------------------------------------------------------------


def test_read_loop_stores_a_result_after_one_trigger() -> None:
    i2c, reader = _make_clean_reader("read_loop_happy")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))

    async def scenario() -> BMP3XX:
        task = asyncio.create_task(reader._read_loop())
        await _settle(10)  # let _init_bmp()'s reset settle (_RESET_SETTLE_MS, real but small) pass
        reader._read_event.set()
        await _settle(10)
        await cancel(task)
        return await reader.get_data()

    with FastAsyncSleep(), UTCValid():
        data = run(scenario())
    assert data.Pres is not None
    assert data.Temp is not None
    assert data.TS is not None


def test_read_loop_gives_up_and_ends_after_max_errors() -> None:
    i2c, reader = _make_clean_reader("read_loop_giveup", max_module_error=2)
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))

    async def scenario() -> bool:
        task = asyncio.create_task(reader._read_loop())
        await _settle(10)
        fake(i2c).nak_addresses.add(_ADDR)  # every read from here on fails
        for _ in range(4):  # max_module_error=2 -> the 3rd consecutive failure crosses the threshold
            reader._read_event.set()
            await _settle(10)
            if task.done():
                await task  # ends without a value (-> None): the supervisor only tests done()
                return True
        return False

    with FastAsyncSleep():
        assert run(scenario()) is True, "_read_loop never gave up"
    assert _used(reader)[-1] == code("E", "GIVE_UP")


def test_a_read_before_the_first_sync_publishes_with_ts_none_and_steps_no_streak() -> None:
    # utc_now() is None until the NTP client sets the clock: the sample is published with TS None,
    # and the read loop's condition counts only a cycle whose measured values are gone.
    i2c, reader = _make_clean_reader("read_loop_presync", max_module_error=1)
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))

    async def scenario() -> "tuple[BMP3XX, bool]":
        task = asyncio.create_task(reader._read_loop())
        await _settle(10)
        for _ in range(3):  # three good cycles: past max_module_error had TS counted as a failure
            reader._read_event.set()
            await _settle(10)
        running = not task.done()
        await cancel(task)
        return await reader.get_data(), running

    with FastAsyncSleep():
        data, running = run(scenario())
    assert running is True
    assert data.Pres is not None
    assert data.TS is None
    assert reader._err_cnt_internal == 0


def test_a_failed_read_keeps_the_last_good_sample_and_its_timestamp() -> None:
    i2c, reader = _make_clean_reader("last_good_sample")
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))
    assert run(reader._init_bmp())
    with UTCValid():
        run(reader._store_bmp(run(reader._read_bmp())))
        good = run(reader.get_data())
        fake(i2c).nak_addresses.add(_ADDR)
        failed = run(reader._read_bmp())
        run(reader._store_bmp(failed))
    assert good.TS is not None
    assert failed[0] is None and failed[1] is None
    assert run(reader.get_data()) == good  # the last good sample, its TS unchanged


# ---------------------------------------------------------------------------
# Bus-hazard coverage moved from tests/test_bus_hazard_multi_device.py (SPECIFICATION.md Part
# C.8): genuinely BMP3xx-specific (only this driver's own API, no other sensor involved), not a
# generic cross-sensor shape.
# ---------------------------------------------------------------------------


def test_never_touches_any_address_but_its_own() -> None:
    i2c, bmp = ready_bmp()
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_data(i2c, _adc_to_data6(_ADC_P, _ADC_T))

    async def exercise() -> None:
        for call in (
            bmp.setup,
            bmp.reset,
            bmp.get_pressure,
            bmp.get_temperature,
            bmp.get_pressure_and_temperature,
            bmp.get_pressure_altitude,
            bmp.get_pressure_oversampling,
            bmp.get_temperature_oversampling,
            bmp.get_filter_coefficient,
            bmp.get_config_snapshot,
            lambda: bmp.set_pressure_oversampling(2),
            lambda: bmp.set_temperature_oversampling(2),
            lambda: bmp.set_filter_coefficient(3),
        ):
            try:
                await call()
            except OSError:  # the bus layer's own refusal: only the addresses touched matter, not success
                pass

    with FastAsyncSleep():
        run(exercise())

    touched = {entry[1] for entry in fake(i2c).log if entry[0] in ("writeto", "readfrom_into", "readfrom_mem", "writeto_mem")}
    assert touched == {_ADDR}, f"BMP3XX_I2C touched unexpected address(es): {touched - {_ADDR}}"


def test_init_bmp_runs_on_the_defaults_when_its_config_file_cannot_be_written() -> None:
    # Regression (SPECIFICATION.md C.7.3): a failed config write used to leave cfgmgr invalid, so
    # _init_bmp() logged its config-read error and ended the task on every restart - a reboot loop that rewrote the
    # file each boot. Now it initialises on the validated defaults and the write is not retried.
    i2c = _make_i2c()
    reader = BMP3XX_Reader(i2c, address=_ADDR, cfg_path=_tmp_cfg_path("unwritable") + "missing_dir/")
    run(reader.setup())
    seed_chip_id(i2c, _BMP388_CHIP_ID)
    seed_calibration(i2c)
    seed_status(i2c, 0x10 | 0x60)
    seed_err(i2c, 0x00)
    with WriteCountingOpen(asy_config_manager) as counter:
        assert run(reader._init_bmp()) is True
        for _ in range(20):
            assert run(reader._init_bmp()) is True  # every would-be restart succeeds as well
    assert counter.writes == 0
    assert run(reader._bmp.get_pressure_oversampling()) == 1  # the schema default reached the chip
    assert run(reader.get_error_counter())["BMP3XX"]["ErrCount"] == 0
    assert run(reader.cfgmgr.pr.get_log())[reader.cfgmgr.name]["ErrNum"][-1] == code("E", "CFG_FILE_WRITE")


if __name__ == "__main__":
    import microtest

    microtest.run(globals())
