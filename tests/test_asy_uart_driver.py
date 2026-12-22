"""The UART driver: non-blocking reads through the ring, the framing codecs and CRC, the cancel handshake, discard counts
and write pacing."""

import asyncio
import gc
import select
import time

from _async_harness import run
from _cancel_sweep import assert_unlocked, cancel_at_each_await
from _error_codes import code
from _recording_print import record_prints
from _src_const import src_int
from _twin_random import FixedRandom
from _uart_comm_harness import Pair, PollRoundClock, accept_set, echo_get
from machine import UART as FakeUART
from machine import Timer, mem32
from rp2 import DMA

import asy_base_classes
import asy_uart_driver
from asy_base_classes import COUNTER_CAP
from asy_framing_codecs import COBS_DELIMITER, FramingBase, FramingCOBS, FramingPass
from asy_print_log import PrintLog, PrintLogHistory
from asy_uart_driver import UART
from crc_checks import CRC16, CRCBase, CRCPass

try:
    from typing import TYPE_CHECKING
except ImportError:  # typing has no runtime presence on MicroPython, on-device or in the Unix-port test build
    TYPE_CHECKING = False

if TYPE_CHECKING:
    from array import array
    from collections.abc import Awaitable, Callable
    from typing import SupportsIndex, overload

    from _async_harness import CoroutineOf
    from machine import Mem32Entry, UARTEntry, _CallLog
    from typing_extensions import TypedDict, Unpack

    from asy_uart_driver import PieceBuffer

    class _UartBaseKw(TypedDict, total=False):
        # UART()'s keywords a test may name, framing aside: cobs_uart() names its own.
        baudrate: int
        bits: int
        parity: int | None
        stop: int
        rxbuf: int
        txbuf: int
        timeout: int
        timeout_char: int
        invert: int
        rx_ring: int
        poll_wait_ms: int
        poll_idle_ms: int
        crc: CRCBase | None

    class _UartKw(_UartBaseKw, total=False):
        framing: FramingBase | None

    class _ReadKw(TypedDict, total=False):
        start_timeout_ms: int
        timeout_ms: int

    class _DmaConfigKw(TypedDict, total=False):
        # rp2.DMA.config()'s keywords, forwarded only when given.
        read: int | bytearray | memoryview | array[int] | None
        write: int | bytearray | memoryview | array[int] | None
        count: int | None
        ctrl: int | None
        trigger: bool

_DATA_TIMEOUT_MS = 200
_NO_DATA_TIMEOUT_MS = 20
_TASK_INSIDE_MS = 5
_NO_DELIMITER_TIMEOUT_MS = 100
_LOCKED_WORK_MS = 30
_READY_TIMEOUT_MS = 100
_DEADLOCK_WAIT_S = 0.2
_FAST_POLL_WAIT_MS = 1
_IDLE_POLL_MS = 40
_RINGLESS_POLL_MS = 1  # both rates of the ring-less UART: its two waits have deadlines, so only poll_wait_ms is slept
_SILENT_LINE_TIMEOUT_MS = 30
_FEED_DELAY_MS = 3

# asy_uart_driver.py's private const()s, read from its source (tests/_src_const.py).
_UART0_RSR: int = src_int("src/asy_uart_driver.py", "_UART0_RSR")
_UART0_IMSC: int = src_int("src/asy_uart_driver.py", "_UART0_IMSC")
_UART0_DMACR: int = src_int("src/asy_uart_driver.py", "_UART0_DMACR")
_IMSC_RX: int = src_int("src/asy_uart_driver.py", "_IMSC_RX")
_DMACR_RXDMAE: int = src_int("src/asy_uart_driver.py", "_DMACR_RXDMAE")
_UART_MIN_RXBUF: int = src_int("src/asy_uart_driver.py", "_UART_MIN_RXBUF")
_RX_RELOAD: int = src_int("src/asy_uart_driver.py", "_RX_RELOAD")
# UARTRSR's error flags (RP2040 datasheet 4.2.8, Table 427).
_RSR_FE = 0x01
_RSR_PE = 0x02
_RSR_BE = 0x04
_RSR_OE = 0x08


def _make_uart(**kwargs: "Unpack[_UartKw]") -> UART:
    # One fast rate unless a test names its own, so every interleaving keeps the equal-rate timing it was
    # written against; the ring is armed as the link's setup() arms it.
    kwargs.setdefault("poll_wait_ms", 1)
    kwargs.setdefault("poll_idle_ms", 1)
    DMA.reset_registry()  # each armed ring holds two of the twelve channels: a later one in one test frees them
    uart = UART(0, tx_pin=0, rx_pin=1, **kwargs)
    unpaced(uart)
    # Bounded stand-in, never a real select.poll(): the fake's readiness must be scripted, not polled in real time (CLAUDE.md "Known hang cause").
    # Only the transmit side polls - the receive side reads the ring's fill level - so this is always-ready for POLLOUT.
    uart.poller = _StepPoller([select.POLLOUT])  # type: ignore[assignment]
    assert uart.setup_rx_ring() is True
    return uart


def fake(uart: UART) -> FakeUART:
    return uart._uart  # type: ignore[return-value]


def unpaced(uart: UART) -> None:
    # Fed bytes land at once instead of at the line rate on the fake clock; a re-init builds a new fake.
    fake(uart).rx_rate = float("inf")


async def feed_after(uart: UART, data: bytes, delay_ms: int = _FEED_DELAY_MS) -> None:
    # Bytes "arriving" while a read is already waiting on the ring.
    await asyncio.sleep_ms(delay_ms)
    fake(uart).feed_rx(data)


async def feed_when_drained(uart: UART, data: bytes) -> None:
    # The rest of a message once the reader has taken everything before it: ordered by the reader's own
    # rounds, never by a sleep a host stall could stretch past the read's timeout.
    while uart._rx_level():
        await asyncio.sleep_ms(0)
    fake(uart).feed_rx(data)


async def latched(uart: UART) -> None:
    # Yields until a cancel_read_timeout() started as a task has latched its request.
    while not uart._cancel:
        await asyncio.sleep_ms(0)


def plant_rx_errors(uart: UART, bits: int) -> None:
    # The fake UART's UARTRSR error flags, as the peripheral sets them on a bad byte; a break also
    # receives one 0x00 character (Table 426).
    fake(uart).plant_rx_error(bits)


def skip_ahead(uart: UART, n: int) -> None:
    # As if n bytes had arrived and been read: the data channel's count and write position advance
    # together with the driver's consumer position, so a test reaches the count's reload or the ring's end.
    channel = uart._rx_dma
    assert channel is not None
    channel._count -= n
    channel._offset += n
    uart._rx_pos = (uart._rx_pos + n) & (_RX_RELOAD - 1)


class _StepPoller:
    # Bounded stand-in, never a real select.poll(): the fake's readiness must be scripted, not polled in real time (CLAUDE.md "Known hang cause").
    # Each ipoll() consumes the next `steps` entry - a mask, or a callable returning one - then repeats it.
    def __init__(self, steps: "list[int | Callable[[], int]]") -> None:
        self._steps = list(steps)

    def ipoll(self, _timeout_ms: int) -> "list[tuple[None, int]]":  # asy_uart_driver.py calls ipoll(0) positionally
        step = self._steps.pop(0) if len(self._steps) > 1 else self._steps[-1]
        event = step() if callable(step) else step
        return [(None, event)] if event else []

    def unregister(self, obj: "object") -> None:  # lets a step trigger deinit() without crashing on this stand-in
        pass


# ---------------------------------------------------------------------------
# __init__ / init() - valid parameter configurations
# ---------------------------------------------------------------------------
# Real mp_machine_uart_init_helper()/make_new() constants (see tests/machine.py's own docstring
# for the source citations - not guessed).


def test_valid_default_construction_succeeds() -> None:
    uart = _make_uart()
    assert fake(uart).id == 0
    assert fake(uart).baudrate == 9600


def test_valid_construction_on_both_real_uart_ports() -> None:
    for port_id, tx_pin, rx_pin in ((0, 0, 1), (1, 8, 9)):  # RP2040 has exactly two UART peripherals, each on its own pins
        uart = UART(port_id, tx_pin=tx_pin, rx_pin=rx_pin)
        assert fake(uart).id == port_id


def test_valid_buffer_size_boundaries() -> None:
    uart = _make_uart(rxbuf=32, txbuf=32766)  # MIN_BUFFER_SIZE / MAX_BUFFER_SIZE, both inclusive
    assert uart.rxbuf == 32
    assert fake(uart).txbuf == 32766


def test_valid_invert_mask_every_combination() -> None:
    for invert in (0, 1, 2, 3):  # every real UART_INVERT_TX | UART_INVERT_RX combination
        uart = _make_uart(invert=invert)
        assert fake(uart).invert == invert


def test_valid_bits_parity_stop_pass_through_unvalidated() -> None:
    # Real mp_machine_uart_init_helper() has no raising validation at all for bits/parity/stop -
    # confirmed directly against the source (see tests/machine.py's docstring); documents that
    # asy_uart_driver.py doesn't add its own validation on top either.
    uart = _make_uart(bits=9, parity=1, stop=2)
    assert fake(uart).bits == 9
    assert fake(uart).parity == 1
    assert fake(uart).stop == 2


def test_non_positive_baudrate_does_not_raise() -> None:
    # Real hardware silently ignores a non-positive baudrate, keeping the previous or default value, rather
    # than raising - confirmed directly, not guessed (tests/machine.py's docstring). The raise/no-raise
    # contract is what this checks; it makes no claim the fake models the silent-ignore behavior itself.
    uart = _make_uart(baudrate=0)
    assert fake(uart).id == 0  # construction completed, nothing raised


def test_valid_crc_configurations() -> None:
    default = _make_uart()
    assert isinstance(default.crc, CRCPass)
    explicit_pass = CRCPass()
    with_pass = _make_uart(crc=explicit_pass)
    assert with_pass.crc is explicit_pass
    explicit_crc16 = CRC16()
    with_crc16 = _make_uart(crc=explicit_crc16)
    assert with_crc16.crc is explicit_crc16


# ---------------------------------------------------------------------------
# __init__ / init() - single invalid parameter
# ---------------------------------------------------------------------------


def test_invalid_port_id_raises_value_error() -> None:
    for port_id in (-1, 2, 99):
        try:
            UART(port_id, tx_pin=0, rx_pin=1)
            raised = False
        except ValueError:
            raised = True
        assert raised


def test_invalid_tx_pin_raises_value_error() -> None:
    # GPIO29 exists but carries UART0's RX, never its TX: rp2 takes TX on pins 4k (machine_uart.c:71-80, 314-317).
    try:
        UART(0, tx_pin=29, rx_pin=1)
        message = ""
    except ValueError as e:
        message = str(e)
    assert message == "bad TX pin"


def test_a_pin_of_the_other_uart_raises_value_error() -> None:
    # Pins come in UART0 and UART1 banks of eight (machine_uart.c:71-80, 320-323): GPIO1 is UART0's RX, not UART1's.
    for port_id, tx_pin, rx_pin, expected in ((1, 8, 1, "bad RX pin"), (1, 0, 9, "bad TX pin"), (0, 4, 5, "bad TX pin")):
        try:
            UART(port_id, tx_pin=tx_pin, rx_pin=rx_pin)
            message = ""
        except ValueError as e:
            message = str(e)
        assert message == expected, (port_id, tx_pin, rx_pin, message)


def test_invalid_rx_pin_raises_value_error() -> None:
    try:
        UART(0, tx_pin=0, rx_pin=-1)
        raised = False
    except ValueError:
        raised = True
    assert raised


def test_a_pin_name_naming_no_pin_raises_value_error() -> None:
    # rp2's Pin() looks a string up as a board or CPU pin name and refuses one naming none (machine_pin.c:170-183).
    try:
        UART(0, tx_pin="0", rx_pin=1)  # type: ignore[arg-type]
        message = ""
    except ValueError as e:
        message = str(e)
    assert message == 'unknown named pin "0"'


def test_the_peripheral_receive_buffer_stays_at_its_minimum() -> None:
    # The ring replaces machine.UART's own receive buffer, so the configured rxbuf is the protocol's
    # sizing figure alone and never reaches the peripheral - not even one the peripheral would refuse.
    for rxbuf in (32, 1024, 40000):
        uart = _make_uart(rxbuf=rxbuf)
        assert uart.rxbuf == rxbuf
        assert fake(uart).rxbuf == _UART_MIN_RXBUF


def test_txbuf_too_large_raises_value_error() -> None:
    try:
        _make_uart(txbuf=40000)
        raised = False
    except ValueError:
        raised = True
    assert raised


def test_bad_invert_mask_raises_value_error() -> None:
    for invert in (4, -1, 255):  # outside UART_INVERT_MASK's real 0-3 range
        try:
            _make_uart(invert=invert)
            raised = False
        except ValueError:
            raised = True
        assert raised


# ---------------------------------------------------------------------------
# __init__ / init() - multiple simultaneously-invalid parameters: which
# exception surfaces first, matching real evaluation/check order
# ---------------------------------------------------------------------------


def test_bad_tx_pin_wins_over_bad_port_id() -> None:
    # asy_uart_driver.py's init() constructs Pin(tx_pin) as a call argument to _UART(...), so a bad tx_pin
    # always raises before _UART()'s own body, and therefore its port_id check, ever runs - a consequence of
    # how this driver is structured, not an assumption about the C constructor's internal check order.
    try:
        UART(99, tx_pin=30, rx_pin=1)  # Pin(30) refuses: no number reaches past GPIO29 (machine_pin.c:184-191)
        message = ""
    except ValueError as e:
        message = str(e)
    assert message == "invalid pin"


def test_bad_port_id_wins_over_bad_invert_and_txbuf() -> None:
    # Once inside _UART()'s own body (both pins valid), id is checked before invert/txbuf -
    # matches mp_machine_uart_make_new() fully checking uart_id before init_helper() ever runs.
    try:
        UART(99, tx_pin=0, rx_pin=1, txbuf=99999, invert=255)
        message = ""
    except ValueError as e:
        message = str(e)
    assert "UART(99)" in message


def test_bad_invert_wins_over_bad_txbuf() -> None:
    # invert is checked before txbuf in mp_machine_uart_init_helper()'s own body.
    try:
        _make_uart(invert=255, txbuf=99999)
        message = ""
    except ValueError as e:
        message = str(e)
    assert "inversion" in message.lower()


def test_multiple_invalid_pins_still_raises_cleanly() -> None:
    try:
        UART(0, tx_pin=29, rx_pin=-1)
        raised = False
    except ValueError:
        raised = True
    assert raised


def test_failed_reinit_leaves_the_bus_deinitialized_not_reverted() -> None:
    # init() always deinit()s the previous bus first, so a failing re-init cannot roll back to the previous
    # working bus - the instance is left deinitialized until a caller re-inits with valid parameters. The
    # same shape as asy_i2c_driver.py's and asy_spi_driver.py's init(), not unique to UART.
    uart = _make_uart()
    try:
        uart.init(99, tx_pin=0, rx_pin=1)  # bad port_id
        raised = False
    except ValueError:
        raised = True
    assert raised
    assert uart._uart is None
    assert uart.poller is None


# ---------------------------------------------------------------------------
# init / deinit - real hardware deinit(), not just dropping the reference
# ---------------------------------------------------------------------------


def test_deinit_calls_real_hardware_deinit_and_clears_poller() -> None:
    uart = _make_uart()
    fk = fake(uart)
    ok = uart.deinit()
    assert fk.deinit_called is True
    assert uart._uart is None
    assert uart.poller is None
    assert ok is True


class _RaisingPoller:
    # Every call the driver makes on its poller raises err: a poll round or a teardown failing underneath it.
    def __init__(self, err: Exception) -> None:
        self._err = err

    def ipoll(self, _timeout_ms: int) -> "list[tuple[None, int]]":  # ready() calls ipoll(0) positionally
        raise self._err

    def unregister(self, _obj: "object") -> None:  # asy_uart_driver.py calls unregister() positionally
        raise self._err


def test_deinit_swallows_poller_unregister_failure() -> None:
    uart = _make_uart()
    uart.poller = _RaisingPoller(OSError("simulated poller unregister failure"))  # type: ignore[assignment]
    with record_prints() as rec:
        ok = uart.deinit()  # must not raise despite the poller's own unregister() failing
    assert uart._uart is None
    assert uart.poller is None
    # Step 6 (silent-failure-masking finding): a failed unregister() must be reported via the
    # return value, not just silently swallowed - see asy_udp_socket.py's disconnect() for the
    # identical pattern applied to its own logger-less class.
    assert ok is False
    assert rec.lines == []  # an OSError is the caller's to log, with its own teardown line


def test_a_caught_allocation_failure_in_a_poll_or_teardown_prints_its_own_text() -> None:
    # A caught MemoryError's text goes out once through the logger its user hands it, so the memory gates read it, and
    # the sentinel stays the same; with no logger, or an OSError in the same poll round, nothing prints.
    err = MemoryError("injected for the poller")  # worded clear of the memory gates' markers
    uart = _logged(_make_uart())
    uart.poller = _RaisingPoller(err)  # type: ignore[assignment]
    with record_prints() as rec:
        polled = run(uart.ready(select.POLLOUT, timeout_ms=_READY_TIMEOUT_MS))
        ok = uart.deinit()
    assert (polled, ok) == (False, False)
    assert rec.lines == [("UART", "readiness poll failed:", err), ("UART", "poller unregister failed:", err)]
    quiet = _logged(_make_uart())
    quiet.poller = _RaisingPoller(OSError(5))  # type: ignore[assignment]
    unlogged = _make_uart()
    unlogged.poller = _RaisingPoller(err)  # type: ignore[assignment]
    with record_prints() as rec:
        assert run(quiet.ready(select.POLLOUT, timeout_ms=_READY_TIMEOUT_MS)) is False
        assert run(unlogged.ready(select.POLLOUT, timeout_ms=_READY_TIMEOUT_MS)) is False
    assert rec.lines == []


def test_double_deinit_is_idempotent() -> None:
    uart = _make_uart()
    fk = fake(uart)
    uart.deinit()
    uart.deinit()  # must not touch the (already gone) bus a second time
    assert fk.deinit_count == 1


def test_reinit_deinits_the_previous_bus_first() -> None:
    uart = _make_uart()
    first = fake(uart)
    uart.init(0, tx_pin=0, rx_pin=1)
    assert first.deinit_called is True
    assert fake(uart) is not first


def test_a_reinit_whose_teardown_fails_says_so_once_and_still_reinits() -> None:
    # init() is deinit()'s caller here, so it logs the False once with its own line, and the re-init goes on;
    # a MemoryError keeps its own text line before it, and a clean teardown prints nothing.
    err = MemoryError("injected for the poller")  # worded clear of the memory gates' markers
    clean = _make_uart()
    with record_prints() as rec:
        clean.init(0, tx_pin=0, rx_pin=1)
    assert rec.lines == []
    for fault, before in ((OSError(5), []), (err, [("UART", "poller unregister failed:", err)])):
        uart = _logged(_make_uart())
        first = fake(uart)
        uart.poller = _RaisingPoller(fault)  # type: ignore[assignment]
        with record_prints() as rec:
            uart.init(0, tx_pin=0, rx_pin=1)
        assert rec.lines == before + [("UART", "re-init teardown failed")], rec.lines
        assert first.deinit_called is True
        assert fake(uart) is not first
        assert uart.poller is not None


def test_a_reinit_over_a_closed_dma_channel_says_so_before_it_raises() -> None:
    # A closed channel is the teardown failure rp2 itself raises ("channel closed", rp2_dma.c): the line comes first,
    # then the re-init raises from re-arming that channel, as it did before the line existed.
    uart = _logged(_make_uart())
    data = uart._rx_dma
    assert data is not None
    data.close()
    raised = False
    with record_prints() as rec:
        try:
            uart.init(0, tx_pin=0, rx_pin=1)
        except ValueError:
            raised = True
    assert raised
    assert rec.lines == [("UART", "re-init teardown failed")], rec.lines


def test_operations_outside_async_with_return_none_or_false() -> None:
    uart = _make_uart()  # initialized, but never entered via `async with`

    async def scenario() -> None:
        assert await uart.read() is None
        assert await uart.readinto(bytearray(4)) is None
        assert await uart.readline() is None
        assert await uart.write(bytearray(b"x")) is False

    run(scenario())


def test_operations_after_deinit_return_none_or_false() -> None:
    uart = _make_uart()
    uart.deinit()

    async def scenario() -> None:
        assert await uart.read() is None
        assert await uart.read_until_complete(4) is None
        assert await uart.readinto(bytearray(4)) is None
        assert await uart.readinto_until_complete(bytearray(4), 4) is None
        assert await uart.readline() is None
        assert await uart.readline_until_complete(64, 16, PrintLogHistory()) is None
        assert await uart.write(bytearray(b"x")) is False
        assert await uart.writefrom(bytearray(b"x"), 1) is False
        assert await uart.ready(select.POLLIN) is False

    run(scenario())


# ---------------------------------------------------------------------------
# async context manager - lock acquire/release
# ---------------------------------------------------------------------------


def test_async_with_acquires_and_releases_lock() -> None:
    uart = _make_uart()
    assert uart.session_lock.locked() is False

    async def scenario() -> None:
        async with uart:
            assert uart.session_lock.locked() is True
        assert uart.session_lock.locked() is False

    run(scenario())


# ---------------------------------------------------------------------------
# ready / cancel_read_timeout
# ---------------------------------------------------------------------------


def test_ready_returns_true_once_data_is_available() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"x")
    assert run(uart.ready(select.POLLIN, timeout_ms=_DATA_TIMEOUT_MS)) is True


def test_ready_times_out_when_nothing_arrives() -> None:
    uart = _make_uart()  # an empty ring
    assert run(uart.ready(select.POLLIN, timeout_ms=_NO_DATA_TIMEOUT_MS)) is False


def test_ready_survives_a_concurrent_deinit_mid_loop() -> None:
    # Regression test: ready() used to check self._uart/self.poller for None only at entry, then loop
    # indefinitely - a concurrent deinit() mid-loop nulled self.poller and crashed the next iteration.
    # Fixed to re-check every iteration, matching asy_udp_socket.py's ready().
    uart = _make_uart()

    async def scenario() -> bool:
        async with uart:
            waiter = asyncio.create_task(uart.ready(select.POLLIN, timeout_ms=_DATA_TIMEOUT_MS))
            await asyncio.sleep_ms(_TASK_INSIDE_MS)
            uart.deinit()
            return await waiter

    assert run(scenario()) is False  # must not raise


def test_cancel_read_timeout_returns_false_if_not_locked() -> None:
    uart = _make_uart()
    assert run(uart.cancel_read_timeout()) is False


def test_cancel_read_timeout_unblocks_a_pending_wait() -> None:
    uart = _make_uart()  # nothing arrives on its own

    async def waiter() -> bytes | None:
        async with uart:
            return await uart.read(timeout_ms=-1)  # waits forever unless cancelled

    async def scenario() -> tuple[bytes | None, bool]:
        task = asyncio.create_task(waiter())
        await asyncio.sleep_ms(_TASK_INSIDE_MS)  # let waiter enter ready()'s poll loop, holding the lock
        cancelled = await uart.cancel_read_timeout()
        result = await task
        return result, cancelled

    result, cancelled = run(scenario())
    assert result is None
    assert cancelled is True


def test_rxbuf_and_baudrate_are_readable_back() -> None:
    # A protocol layer above has to size frames against the real receive buffer and baud rate,
    # and machine.UART exposes neither - so this driver remembers what it was constructed with.
    uart = _make_uart(rxbuf=512, baudrate=115200)
    assert uart.rxbuf == 512
    assert uart.baudrate == 115200
    uart.init(0, 0, 1, rxbuf=1024, baudrate=9600)
    assert uart.rxbuf == 1024
    assert uart.baudrate == 9600


def test_no_uart_built_here_polls_through_a_real_select_poll() -> None:
    # CLAUDE.md's standing rule, asserted rather than left to review: a real select.poll() behind
    # uart.poller is the known CI-only hang, since _write_all()'s ready(POLLOUT) wait then blocks
    # forever on a runner. The receive side never polls at all: it reads the ring, never the FIFO API.
    real_poll_type = type(select.poll()).__name__
    plain = _make_uart()
    assert type(plain.poller).__name__ != real_poll_type
    assert fake(plain).rx_api_calls == 0
    delimited = cobs_uart()
    assert type(delimited.poller).__name__ != real_poll_type
    assert fake(delimited).rx_api_calls == 0


# ---------------------------------------------------------------------------
# B3 - optional-buffer gaps and caller-buffer validation
# ---------------------------------------------------------------------------


def test_a_complete_write_reslices_nothing() -> None:
    # The re-slice happens only after a short write has actually occurred, so the normal
    # path costs no memoryview allocation. Asserted on what the fake actually received.
    uart = _make_uart()
    payload = bytearray(b"0123456789")
    assert run(locked_write(uart, payload)) is True
    writes = [entry[1] for entry in fake(uart).log if entry[0] == "write"]
    assert writes == [b"0123456789"]  # exactly one round, so no slice was ever needed


def test_a_short_write_still_completes_across_rounds() -> None:
    uart = _make_uart()
    fake(uart).write_limit = 4
    payload = bytearray(b"0123456789")
    assert run(locked_write(uart, payload)) is True
    writes = [entry[1] for entry in fake(uart).log if entry[0] == "write"]
    assert b"".join(writes) == b"0123456789"
    assert len(writes) == 3  # 4 + 4 + 2, the re-slicing path this time


def test_writefrom_rejects_a_size_longer_than_the_buffer() -> None:
    # Silent truncation, or an out-of-range write, would both be worse than the sentinel.
    uart = _make_uart()
    assert run(locked_writefrom(uart, bytearray(4), 8)) is False
    assert run(locked_writefrom(uart, bytearray(4), -1)) is False


def test_writefrom_rejects_a_buffer_with_no_room_for_the_crc() -> None:
    uart = _make_uart(crc=CRC16())
    assert run(locked_writefrom(uart, bytearray(4), 4)) is False  # 4 payload + 2 CRC > 4
    assert run(locked_writefrom(uart, bytearray(6), 4)) is True


def test_into_methods_move_the_same_bytes_as_their_allocating_siblings() -> None:
    # The zero-allocation path exists for the whole related set, not half of it.
    allocating = _make_uart()
    into = _make_uart()
    payload = bytearray(b"\x01\x02\x03\x04")
    assert run(locked_write(allocating, bytearray(payload))) is True
    assert run(locked_writefrom(into, bytearray(payload), len(payload))) is True
    assert written(allocating) == written(into)

    reader_alloc = _make_uart()
    fake(reader_alloc).feed_rx(bytes(payload))
    got = run(locked_read_until_complete(reader_alloc, 4, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS))
    reader_into = _make_uart()  # read in turn: each build frees every channel (_make_uart())
    fake(reader_into).feed_rx(bytes(payload))
    buf = bytearray(4)
    size = run(locked_readinto_until_complete(reader_into, buf, 4, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS))
    assert got is not None
    assert size == 4
    assert bytes(got) == bytes(buf)


# ---------------------------------------------------------------------------
# B2 - the pluggable framing codec
# ---------------------------------------------------------------------------


def _logged(uart: UART) -> UART:
    # The bus given a level-1 logger named as before, as UARTComm hands it its own: a caught MemoryError's line prints.
    uart.logger = PrintLog(1, name="UART")
    return uart


def cobs_uart(max_frame: int = 64, **kwargs: "Unpack[_UartBaseKw]") -> UART:
    return _make_uart(framing=FramingCOBS(max_frame), **kwargs)


async def locked_write(uart: UART, msg: bytearray) -> bool:
    async with uart:
        return await uart.write(msg)


async def locked_writefrom(uart: UART, buf: bytearray, size: int) -> bool:
    async with uart:
        return await uart.writefrom(buf, size)


async def locked_readinto_until_complete(uart: UART, buf: bytearray, nbytes: int, **kwargs: "Unpack[_ReadKw]") -> int | None:
    async with uart:
        return await uart.readinto_until_complete(buf, nbytes, **kwargs)


async def locked_read_until_complete(uart: UART, nbytes: int, **kwargs: "Unpack[_ReadKw]") -> bytearray | None:
    async with uart:
        return await uart.read_until_complete(nbytes, **kwargs)


async def read_line(uart: UART, max_bytes: int = 64, chunk_bytes: int = 16, log: "PrintLogHistory | None" = None) -> "PieceBuffer | None":
    return await uart.readline_until_complete(
        max_bytes, chunk_bytes, PrintLogHistory() if log is None else log, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS,
    )


def line_bytes(line: "PieceBuffer | None") -> bytes | None:
    # A returned line's bytes through its copy-out; the piece buffer has no buffer protocol.
    if line is None:
        return None
    out = bytearray(len(line))
    assert line.copy_into(out)
    return bytes(out)


def written(uart: UART) -> bytes:
    return b"".join(entry[1] for entry in fake(uart).log if entry[0] == "write")


def test_pass_through_codec_emits_exactly_what_it_always_did() -> None:
    # The regression that proves the default changed nothing: identical bytes, with and without
    # the codec named explicitly.
    default_uart = _make_uart()
    explicit = _make_uart(framing=FramingPass())
    assert run(locked_write(default_uart, bytearray(b"\x01\x00\x02"))) is True
    assert run(locked_write(explicit, bytearray(b"\x01\x00\x02"))) is True
    assert written(default_uart) == b"\x01\x00\x02"
    assert written(explicit) == written(default_uart)


def test_cobs_write_emits_a_delimited_frame_with_no_inner_zero() -> None:
    uart = cobs_uart()
    assert run(locked_write(uart, bytearray(b"\x01\x00\x02"))) is True
    out = written(uart)
    assert out[-1] == COBS_DELIMITER
    assert COBS_DELIMITER not in out[:-1]


def test_writefrom_is_framed_exactly_like_write() -> None:
    # A half-codec'd API, where write() frames and writefrom() does not, is the defect.
    via_write = cobs_uart()
    via_writefrom = cobs_uart()
    payload = bytearray(b"\x01\x00\x02\x03")
    assert run(locked_write(via_write, bytearray(payload))) is True
    buf = bytearray(payload) + bytearray(8)
    assert run(locked_writefrom(via_writefrom, buf, len(payload))) is True
    assert written(via_write) == written(via_writefrom)


def test_cobs_round_trips_through_the_driver() -> None:
    sender = cobs_uart()
    payload = bytearray(b"\x05\x00\x00\x07")
    assert run(locked_write(sender, bytearray(payload))) is True
    receiver = cobs_uart()
    fake(receiver).feed_rx(written(sender))
    buf = bytearray(64)
    size = run(locked_readinto_until_complete(receiver, buf, len(payload), start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS))
    assert size == len(payload)
    assert bytes(buf[:size]) == bytes(payload)


def test_cobs_round_trips_through_the_allocating_read() -> None:
    # The codec again, on the read half: read_until_complete() and readinto_until_complete() move
    # together or not at all.
    sender = cobs_uart()
    payload = bytearray(b"\x09\x00\x0a")
    assert run(locked_write(sender, bytearray(payload))) is True
    receiver = cobs_uart()
    fake(receiver).feed_rx(written(sender))
    got = run(locked_read_until_complete(receiver, len(payload), start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS))
    assert got is not None
    assert bytes(got) == bytes(payload)


def test_cobs_round_trips_with_a_crc_underneath_it() -> None:
    # The ordering claim itself: build -> CRC -> encode on write, the exact reverse on read.
    sender = _make_uart(crc=CRC16(), framing=FramingCOBS(64))
    payload = bytearray(b"\x01\x02\x00\x03")
    assert run(locked_write(sender, bytearray(payload))) is True
    receiver = _make_uart(crc=CRC16(), framing=FramingCOBS(64))
    fake(receiver).feed_rx(written(sender))
    buf = bytearray(64)
    size = run(locked_readinto_until_complete(receiver, buf, len(payload), start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS))
    assert size == len(payload)
    assert bytes(buf[:size]) == bytes(payload)


def test_a_peer_that_never_sends_a_delimiter_fails_the_read_rather_than_blocking() -> None:
    # A delimited read is length-unknown, so only the codec's own worst-case bound stops a
    # silent peer from owning the read loop forever.
    uart = cobs_uart(max_frame=16)
    fake(uart).feed_rx(b"\x01" * 200)  # plenty of bytes, not one delimiter
    buf = bytearray(64)
    assert run(locked_readinto_until_complete(uart, buf, 8, start_timeout_ms=_NO_DELIMITER_TIMEOUT_MS, timeout_ms=_NO_DELIMITER_TIMEOUT_MS)) is None


def test_the_fragment_after_a_resync_is_discarded_never_decoded() -> None:
    # A delimiter means "end of something"; only the *next* one bounds a whole frame.
    sender = cobs_uart()
    assert run(locked_write(sender, bytearray(b"\x41\x42\x43"))) is True
    whole_frame = written(sender)
    # A resync lands somewhere inside a frame, so the stream starts with that frame's tail,
    # then its delimiter, then the next whole frame.
    tail = b"\x77\x88" + bytes([COBS_DELIMITER])

    receiver = cobs_uart()
    fake(receiver).feed_rx(tail + whole_frame)
    receiver.resync_framing()
    buf = bytearray(64)
    size = run(locked_readinto_until_complete(receiver, buf, 3, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS))
    assert size == 3
    assert bytes(buf[:size]) == b"\x41\x42\x43"

    # Without the resync the same stream decodes the fragment instead - which is exactly the
    # garbage resync_framing() exists to keep out, so the flag has to be what makes the difference.
    naive = cobs_uart()
    fake(naive).feed_rx(tail + whole_frame)
    assert run(locked_readinto_until_complete(naive, bytearray(64), 3, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)) is None


def test_empty_frames_are_skipped_at_the_codec_layer() -> None:
    # Two consecutive delimiters must never surface as a zero-length frame to index into.
    sender = cobs_uart()
    assert run(locked_write(sender, bytearray(b"\x31\x32"))) is True
    receiver = cobs_uart()
    fake(receiver).feed_rx(bytes([COBS_DELIMITER, COBS_DELIMITER]) + written(sender))
    buf = bytearray(64)
    size = run(locked_readinto_until_complete(receiver, buf, 2, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS))
    assert size == 2
    assert bytes(buf[:size]) == b"\x31\x32"


def test_a_corrupt_code_byte_is_a_decode_failure_not_an_overrun() -> None:
    # Through the driver: the sentinel, never a walk off the end of the buffer.
    uart = cobs_uart()
    fake(uart).feed_rx(b"\x40\x01\x02" + bytes([COBS_DELIMITER]))  # code 0x40 runs past the frame
    buf = bytearray(64)
    assert run(locked_readinto_until_complete(uart, buf, 3, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)) is None


def test_a_caller_buffer_too_small_for_the_encoded_frame_is_refused() -> None:
    # Silent truncation or a per-frame allocation are both worse than the sentinel.
    uart = cobs_uart()
    assert run(locked_readinto_until_complete(uart, bytearray(4), 8, start_timeout_ms=50, timeout_ms=50)) is None


def test_a_delimited_frame_that_decodes_to_nothing_is_a_failed_read() -> None:
    # An encoded empty frame is no payload the caller asked for: the read fails, never reports 0 bytes.
    uart = cobs_uart()
    fake(uart).feed_rx(b"\x01" + bytes([COBS_DELIMITER]))
    assert run(locked_readinto_until_complete(uart, bytearray(64), 3, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)) is None


def test_a_codec_whose_allocation_failed_degrades_every_framed_call() -> None:
    # A driver that looks constructed but cannot frame must say so on every framed path.
    uart = _make_uart(framing=FramingCOBS(-1))
    assert uart.framing.ready() is False
    assert run(locked_write(uart, bytearray(b"abc"))) is False
    assert run(locked_writefrom(uart, bytearray(b"abcd"), 4)) is False


def test_resync_framing_is_inert_for_the_pass_through_codec() -> None:
    uart = _make_uart()
    uart.resync_framing()
    assert uart._skip_to_delimiter is False


# ---------------------------------------------------------------------------
# B1 - the cancel handshake: latched, bounded, broadcast
# ---------------------------------------------------------------------------


def test_cancel_during_a_completing_read_still_terminates() -> None:
    # The cancel arrives while the lock is held but no ready() is in flight (here, in work after the
    # read), and the read completes normally: nothing acknowledged it once, a wedge in the
    # anti-wedge. Ordered by events, never sleeps, so host load cannot reorder the two tasks.
    uart = _make_uart()
    fake(uart).feed_rx(b"abcd")
    inside = asyncio.Event()
    release = asyncio.Event()

    async def reader() -> bytes | None:
        async with uart:
            data = await uart.read(4)
            inside.set()
            await release.wait()  # stands in for any await after the read, the lock still held
            return data

    async def scenario() -> tuple[bytes | None, bool]:
        task = asyncio.create_task(reader())
        await inside.wait()  # the read has completed; the lock is still held
        canceller = asyncio.create_task(uart.cancel_read_timeout())
        await latched(uart)
        release.set()
        cancelled = await canceller
        return await task, cancelled

    result, cancelled = run(scenario())
    assert result == b"abcd"  # the read was already done, so it is not disturbed
    assert cancelled is True  # and the canceller still returns instead of hanging


def test_cancel_between_two_reads_is_not_lost() -> None:
    # ready() used to begin with `self._cancel = False`, erasing a request that arrived
    # between two reads - the canceller then blocked on an acknowledgement that never came.
    uart = _make_uart()
    fake(uart).feed_rx(b"xy")

    async def reader() -> "list[object]":
        async with uart:
            first = await uart.read(2)
            await asyncio.sleep_ms(_LOCKED_WORK_MS)  # cancel lands in here, with no ready() in flight
            second = await uart.read(2, timeout_ms=-1)
            return [first, second]

    async def scenario() -> "tuple[list[object], bool]":
        task = asyncio.create_task(reader())
        await asyncio.sleep_ms(_TASK_INSIDE_MS)
        cancelled = await uart.cancel_read_timeout()
        return await task, cancelled

    results, cancelled = run(scenario())
    assert cancelled is True
    assert results[0] == b"xy"
    assert results[1] is None  # the latched cancel aborts the *next* read rather than vanishing


def test_two_concurrent_cancellers_both_return() -> None:
    # The acknowledgement is broadcast - one canceller consuming it must not strand another. The holder waits inside the
    # lock until both requests have latched: a host stall between the two calls never lets it acknowledge the first alone.
    uart = _make_uart()
    latched = asyncio.Event()

    async def waiter() -> bytes | None:
        async with uart:
            await latched.wait()
            return await uart.read(timeout_ms=-1)

    async def scenario() -> "tuple[bool, bool]":
        task = asyncio.create_task(waiter())
        await asyncio.sleep_ms(_TASK_INSIDE_MS)
        before = uart._cancel_req
        first = asyncio.create_task(uart.cancel_read_timeout())
        second = asyncio.create_task(uart.cancel_read_timeout())
        while uart._cancel_req != before + 2:  # bounded by run()'s limit
            await asyncio.sleep_ms(0)
        latched.set()
        results = (await first, await second)
        await task
        return results

    first_result, second_result = run(scenario())
    assert first_result is True
    assert second_result is True


def test_no_read_happens_after_the_cancel_is_acknowledged() -> None:
    # Acknowledgement means "the read path has left the loop", not "it is about to": bytes arriving
    # after it stay in the ring, unread.
    uart = _make_uart()

    async def waiter() -> bytes | None:
        async with uart:
            return await uart.read(timeout_ms=-1)

    async def scenario() -> "bytes | None":
        task = asyncio.create_task(waiter())
        await asyncio.sleep_ms(_TASK_INSIDE_MS)
        await uart.cancel_read_timeout()
        fake(uart).feed_rx(b"late")
        return await task

    assert run(scenario()) is None
    assert uart._rx_level() == 4  # nothing was consumed after the acknowledgement


def test_cancelling_a_session_at_each_await_releases_the_lock() -> None:
    # A locked read and a write cancelled after 0, 1, 2, ... turns on a fresh port, every sleep a bare yield: the lock
    # is free, no cancel counted, and the unwinding reads and writes nothing (mark: the state at the cancel). A count
    # that cancelled with the lock held proves the sweep reached the session.
    frame = bytearray(b"swept frame")
    current: list[UART] = []
    mark = [(0, 0)]
    inside = [False]
    held = [0]

    def seen(uart: UART) -> "tuple[int, int]":
        return uart._rx_pos, len(fake(uart).log)

    async def build() -> UART:
        uart = _make_uart(crc=CRC16())
        framed = uart.crc.add(frame)
        assert framed is not None
        fake(uart).feed_rx(bytes(framed))
        fake(uart).tx_pending_rounds = 2  # the write waits out two rounds of a busy TX ring
        current[:] = [uart]
        mark[0], inside[0] = seen(uart), False
        return uart

    async def turn() -> None:
        await asyncio.sleep(0)
        mark[0], inside[0] = seen(current[0]), current[0].session_lock.locked()

    def invariants(uart: UART) -> None:
        held[0] += inside[0]
        assert_unlocked(session_lock=uart.session_lock)
        assert seen(uart) == mark[0], f"read or written while unwinding: {mark[0]} -> {seen(uart)}"

    async def read_path(uart: UART) -> None:
        async with uart:
            assert await uart.read_until_complete(len(frame)) == frame

    async def write_path(uart: UART) -> None:
        async with uart:
            assert await uart.write(bytearray(frame)) is True

    with PollRoundClock() as clock:
        clock.pace(real=False)
        for name, path in (("read_until_complete", read_path), ("write", write_path)):
            held[0] = 0
            turns = cancel_at_each_await(build, path, invariants, turn=turn)
            assert held[0] > 0, f"{name}: no cancel in its {turns} turns landed with the session lock held"


def test_leaving_the_locked_region_acknowledges_a_latched_cancel() -> None:
    # The other half of J.5's handshake: the request is acknowledged on every exit from the locked
    # region, not only inside ready()'s loop. Ordered by events.
    uart = _make_uart()
    inside = asyncio.Event()
    release = asyncio.Event()

    async def holder() -> None:
        async with uart:
            inside.set()
            await release.wait()

    async def scenario() -> bool:
        task = asyncio.create_task(holder())
        await inside.wait()
        canceller = asyncio.create_task(uart.cancel_read_timeout())
        await latched(uart)
        release.set()
        result = await canceller  # ends: acknowledged by the __aexit__
        await task
        return result

    assert run(scenario()) is True


def test_a_new_ready_call_does_not_clear_an_unrelated_cancel() -> None:
    # At the unit level: entering ready() must not consume a request it did not serve.
    uart = _make_uart()
    fake(uart).feed_rx(b"x")  # readiness is there, so only the cancel can make ready() report False
    uart._cancel = True
    assert run(one_shot_ready(uart)) is False  # the latched cancel wins over readiness
    assert uart._cancel is False  # and is consumed exactly once


async def one_shot_ready(uart: UART) -> bool:
    async with uart:
        return await uart.ready(select.POLLIN, timeout_ms=_READY_TIMEOUT_MS)


# ---------------------------------------------------------------------------
# read / readinto / readline - single-round
# ---------------------------------------------------------------------------


def test_read_returns_bytes_once_ready() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"hello")

    async def scenario() -> bytes | None:
        async with uart:
            return await uart.read()

    assert run(scenario()) == b"hello"


def test_read_returns_none_on_timeout() -> None:
    uart = _make_uart()  # nothing arrives

    async def scenario() -> bytes | None:
        async with uart:
            return await uart.read(timeout_ms=_NO_DATA_TIMEOUT_MS)

    assert run(scenario()) is None


def test_read_with_explicit_nbytes_reads_exactly_that_many_bytes() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"hello world")

    async def scenario() -> bytes | None:
        async with uart:
            return await uart.read(5)

    assert run(scenario()) == b"hello"


def test_readinto_fills_buffer_and_returns_count() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"hi")
    buf = bytearray(4)

    async def scenario() -> int | None:
        async with uart:
            return await uart.readinto(buf)

    assert run(scenario()) == 2
    assert bytes(buf[:2]) == b"hi"


def test_readinto_with_explicit_nbytes_reads_exactly_that_many_bytes() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"hello world")
    buf = bytearray(11)

    async def scenario() -> int | None:
        async with uart:
            return await uart.readinto(buf, 5)

    assert run(scenario()) == 5
    assert bytes(buf[:5]) == b"hello"


def test_readline_returns_bytes_once_ready() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"line\n")

    async def scenario() -> bytes | None:
        async with uart:
            return await uart.readline()

    assert run(scenario()) == b"line\n"


# ---------------------------------------------------------------------------
# read_until_complete / readinto_until_complete - multi-round assembly, CRC
# ---------------------------------------------------------------------------


def test_read_until_complete_zero_nbytes_returns_empty_immediately() -> None:
    uart = _make_uart()

    async def scenario() -> bytearray | None:
        async with uart:
            return await uart.read_until_complete(0)

    assert run(scenario()) == bytearray()


def test_read_until_complete_assembles_across_multiple_rounds() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"ab")  # round 1 sees only this; the rest arrives while the read waits

    async def scenario() -> bytearray | None:
        async with uart:
            feeder = asyncio.create_task(feed_when_drained(uart, b"cde"))
            got = await uart.read_until_complete(5, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)
            await feeder
            return got

    assert run(scenario()) == bytearray(b"abcde")


def test_read_until_complete_default_crc_is_pass_through() -> None:
    uart = _make_uart()
    assert isinstance(uart.crc, CRCPass)
    fake(uart).feed_rx(b"raw")

    async def scenario() -> bytearray | None:
        async with uart:
            return await uart.read_until_complete(3)

    assert run(scenario()) == bytearray(b"raw")


def test_read_until_complete_strips_and_verifies_real_crc() -> None:
    uart = _make_uart(crc=CRC16())
    framed = CRC16().add(bytearray(b"hello"))
    assert framed is not None
    fake(uart).feed_rx(bytes(framed))

    async def scenario() -> bytearray | None:
        async with uart:
            return await uart.read_until_complete(5)

    assert run(scenario()) == bytearray(b"hello")


def test_read_until_complete_bad_crc_returns_none() -> None:
    uart = _make_uart(crc=CRC16())
    framed = CRC16().add(bytearray(b"hello"))
    assert framed is not None
    framed[-1] ^= 0xFF  # corrupt the trailing CRC byte
    fake(uart).feed_rx(bytes(framed))

    async def scenario() -> bytearray | None:
        async with uart:
            return await uart.read_until_complete(5)

    assert run(scenario()) is None


def test_readinto_until_complete_nbytes_too_large_for_buffer_returns_none() -> None:
    uart = _make_uart()
    buf = bytearray(2)

    async def scenario() -> int | None:
        async with uart:
            return await uart.readinto_until_complete(buf, 5)

    assert run(scenario()) is None


def test_readinto_until_complete_fills_buffer_and_strips_crc() -> None:
    uart = _make_uart(crc=CRC16())
    framed = CRC16().add(bytearray(b"world"))
    assert framed is not None
    fake(uart).feed_rx(bytes(framed))
    buf = bytearray(16)

    async def scenario() -> int | None:
        async with uart:
            return await uart.readinto_until_complete(buf, 5)

    size = run(scenario())
    assert size == 5
    assert bytes(buf[:5]) == b"world"


# ---------------------------------------------------------------------------
# readline_until_complete
# ---------------------------------------------------------------------------


def test_readline_until_complete_assembles_multi_part_line() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"partial-")  # round 1 sees only this - no \n yet

    async def scenario() -> "PieceBuffer | None":
        async with uart:
            feeder = asyncio.create_task(feed_when_drained(uart, b"line\n"))
            got = await read_line(uart)
            await feeder
            return got

    assert line_bytes(run(scenario())) == b"partial-line\n"


def test_a_line_split_across_the_ring_end_reads_whole() -> None:
    # Read from the ring by index, never through the FIFO API: a line wrapping past the last ring byte
    # comes back whole and in order.
    uart = _make_uart(rx_ring=16)
    skip_ahead(uart, 12)
    fake(uart).feed_rx(b"wrapped\n")

    async def scenario() -> "PieceBuffer | None":
        async with uart:
            return await read_line(uart)

    assert line_bytes(run(scenario())) == b"wrapped\n"
    assert fake(uart).rx_api_calls == 0


_REAL_PIECE_BUFFER = asy_uart_driver.PieceBuffer


class _UnbuildablePieceBuffer(_REAL_PIECE_BUFFER):
    # Rebound as the module's PieceBuffer: built as on a heap with no room left for one piece.
    def __init__(self, size: int, piece_bytes: int) -> None:
        raise MemoryError("simulated allocation failure")


def test_a_refused_line_piece_answers_none_prints_its_text_and_consumes_nothing() -> None:
    # The line's pieces are built before its first byte is read: a heap too short for them answers None with the caught
    # text through its user's logger, as readline()'s own buffer does, and the line stays in the ring for the next read.
    uart = _logged(_make_uart())
    fake(uart).feed_rx(b"line\n")

    async def scenario() -> "tuple[PieceBuffer | None, int, PieceBuffer | None]":
        async with uart:
            asy_uart_driver.PieceBuffer = _UnbuildablePieceBuffer  # type: ignore[misc]
            try:
                refused = await read_line(uart)
            finally:
                asy_uart_driver.PieceBuffer = _REAL_PIECE_BUFFER  # type: ignore[misc]
            return refused, uart.discarded_bytes, await read_line(uart)

    with record_prints() as rec:
        refused, discarded, line = run(scenario())
    assert refused is None
    assert discarded == 0
    assert line_bytes(line) == b"line\n"
    assert [entry[:2] for entry in rec.lines] == [("UART", "line pieces allocation failed:")], rec.lines
    assert str(rec.lines[0][2]) == "simulated allocation failure"


def test_a_line_over_the_cap_is_discarded_and_logged_once() -> None:
    # Read to its end round by round, its pieces dropped, counted and logged once; the next line is intact.
    uart = _make_uart()
    log = PrintLogHistory(name="T")
    fake(uart).feed_rx(b"x" * 40 + b"\nnext\n")

    async def scenario() -> "tuple[PieceBuffer | None, PieceBuffer | None]":
        async with uart:
            first = await read_line(uart, max_bytes=16, chunk_bytes=8, log=log)
            second = await read_line(uart, max_bytes=16, chunk_bytes=8, log=log)
            return first, second

    first, second = run(scenario())
    assert first is None
    assert line_bytes(second) == b"next\n"
    assert uart.discarded_bytes == 41, uart.discarded_bytes
    entry = run(log.get_log())["T"]
    assert entry["ErrCount"] == 1, entry
    assert entry["ErrNum"][-1] == code("E", "UART_TRANSFER_CAP") and entry["ErrType"][-1] == "E", entry


def test_a_line_at_the_cap_is_returned() -> None:
    uart = _make_uart()
    sent = bytes(range(0x20, 0x2F)) + b"\n"  # 16 bytes, LF included
    fake(uart).feed_rx(sent)

    async def scenario() -> "PieceBuffer | None":
        async with uart:
            return await read_line(uart, max_bytes=16, chunk_bytes=8)

    assert line_bytes(run(scenario())) == sent
    assert uart.discarded_bytes == 0


class _AllocRecorder:
    # Shadows the module-global `bytearray` of the driver and of asy_base_classes (SPECIFICATION.md Part E.4's
    # reassign-a-module-name mocking) and records every size asked for, so the bound is shown structurally.
    def __init__(self) -> None:
        self.sizes: list[int] = []

    def __call__(self, *args: int) -> bytearray:
        if args and type(args[0]) is int:
            self.sizes.append(args[0])
        return bytearray(*args)

    def __enter__(self) -> "_AllocRecorder":
        asy_uart_driver.bytearray = self  # type: ignore[attr-defined]
        asy_base_classes.bytearray = self  # type: ignore[attr-defined]
        return self

    def __exit__(self, *exc: object) -> None:
        asy_uart_driver.bytearray = bytearray  # type: ignore[attr-defined]
        asy_base_classes.bytearray = bytearray  # type: ignore[attr-defined]


def test_no_readline_allocation_exceeds_chunk_bytes() -> None:
    # A cap-sized line read in fifty rounds: no growth by concatenation, no block above one piece.
    uart = _make_uart(rxbuf=4)  # each round reads at most rxbuf bytes: fifty rounds, nothing timed
    sent = bytes(0x41 + i % 26 for i in range(199)) + b"\n"
    fake(uart).feed_rx(sent)

    async def scenario() -> "PieceBuffer | None":
        async with uart:
            return await read_line(uart, max_bytes=len(sent), chunk_bytes=32)

    with _AllocRecorder() as recorder:
        got = run(scenario())
    assert got is not None
    assert recorder.sizes and max(recorder.sizes) <= 32, recorder.sizes
    assert max(len(piece) for piece in got.pieces()) <= 32
    assert line_bytes(got) == sent


# ---------------------------------------------------------------------------
# write / writefrom
# ---------------------------------------------------------------------------


def test_write_empty_message_succeeds_without_touching_the_bus() -> None:
    # _write_all()'s `while sent < total` never executes when total == 0 - mirrors
    # test_read_until_complete_zero_nbytes_returns_empty_immediately on the read side; there's
    # nothing to send, so it must not block waiting on ready(POLLOUT) for a write that never happens.
    uart = _make_uart()

    async def scenario() -> bool:
        async with uart:
            return await uart.write(bytearray())

    assert run(scenario()) is True
    assert fake(uart).log == []


def test_write_default_crc_is_pass_through() -> None:
    uart = _make_uart()

    async def scenario() -> bool:
        async with uart:
            return await uart.write(bytearray(b"raw"))

    assert run(scenario()) is True
    assert fake(uart).log[-1] == ("write", b"raw")


def test_write_frames_with_configured_crc() -> None:
    uart = _make_uart(crc=CRC16())

    async def scenario() -> bool:
        async with uart:
            return await uart.write(bytearray(b"hello"))

    assert run(scenario()) is True
    entry = fake(uart).log[-1]
    assert entry[0] == "write"
    framed = entry[1]
    assert framed[:5] == b"hello"
    assert len(framed) == 5 + CRC16().length()
    assert CRC16().check(bytearray(framed)) == bytearray(b"hello")


def test_write_can_be_cancelled_while_waiting_for_tx_ready() -> None:
    # _write_all()'s own `if not await self.ready(select.POLLOUT, ...): return False` - a write with no
    # timeout_ms waits forever, so cancellation is the only way it ever returns False, same mechanism
    # as test_cancel_read_timeout_unblocks_a_pending_wait's read-side version.
    uart = _make_uart()
    uart.poller = _StepPoller([0])  # type: ignore[assignment]  # POLLOUT never arrives on its own

    async def writer() -> bool:
        async with uart:
            return await uart.write(bytearray(b"x"))

    async def scenario() -> tuple[bool, bool]:
        task = asyncio.create_task(writer())
        await asyncio.sleep_ms(_TASK_INSIDE_MS)  # let writer enter ready()'s poll loop, holding the lock
        cancelled = await uart.cancel_read_timeout()
        result = await task
        return result, cancelled

    result, cancelled = run(scenario())
    assert result is False
    assert cancelled is True


def test_write_waits_until_tx_becomes_writable() -> None:
    uart = _make_uart()
    calls = {"n": 0}

    def not_ready_once_then_ready() -> int:
        calls["n"] += 1
        return select.POLLOUT if calls["n"] >= 2 else 0

    uart.poller = _StepPoller([not_ready_once_then_ready])  # type: ignore[assignment]

    async def scenario() -> bool:
        async with uart:
            return await uart.write(bytearray(b"x"))

    assert run(scenario()) is True
    assert calls["n"] >= 2  # genuinely waited through at least one not-ready round, not a lucky first check


def test_writefrom_frames_with_crc_in_place() -> None:
    uart = _make_uart(crc=CRC16())
    buf = bytearray(b"hello" + b"\x00" * 10)  # extra room for the trailing CRC

    async def scenario() -> bool:
        async with uart:
            return await uart.writefrom(buf, 5)

    assert run(scenario()) is True
    entry = fake(uart).log[-1]
    assert entry[0] == "write"
    written = entry[1]
    assert written[:5] == b"hello"
    assert len(written) == 5 + CRC16().length()


def test_writefrom_buffer_too_small_for_crc_returns_false() -> None:
    uart = _make_uart(crc=CRC16())
    buf = bytearray(b"hello")  # no room for the trailing CRC

    async def scenario() -> bool:
        async with uart:
            return await uart.writefrom(buf, 5)

    assert run(scenario()) is False
    assert fake(uart).log == []  # rejected before ever touching the bus


def test_write_retries_after_a_short_write_until_everything_is_sent() -> None:
    # Regression test: write()'s return value used to be discarded, silently dropping the tail of a
    # message larger than the TX ring's free room - real, since rp2's own write() can return a short
    # count. write_limit=3 makes a 7-byte message need three rounds (3+3+1).
    uart = _make_uart()
    fake(uart).write_limit = 3

    async def scenario() -> bool:
        async with uart:
            return await uart.write(bytearray(b"1234567"))

    assert run(scenario()) is True
    writes = [entry[1] for entry in fake(uart).log if entry[0] == "write"]
    assert len(writes) > 1  # genuinely needed more than one round, not a lucky single call
    assert b"".join(writes) == b"1234567"  # nothing dropped, nothing duplicated


def test_write_returns_false_when_uart_write_returns_none() -> None:
    # write_limit=0 models a total send failure - uart.write() hit its own internal timeout before
    # accepting anything at all, matching real MP_EAGAIN -> None (see module docstring).
    uart = _make_uart()
    fake(uart).write_limit = 0

    async def scenario() -> bool:
        async with uart:
            return await uart.write(bytearray(b"x"))

    assert run(scenario()) is False
    assert fake(uart).log == []  # nothing was ever actually recorded as sent


def test_writefrom_retries_after_a_short_write_until_everything_is_sent() -> None:
    uart = _make_uart(crc=CRC16())
    fake(uart).write_limit = 4
    buf = bytearray(b"hello" + b"\x00" * 10)

    async def scenario() -> bool:
        async with uart:
            return await uart.writefrom(buf, 5)

    assert run(scenario()) is True
    writes = [entry[1] for entry in fake(uart).log if entry[0] == "write"]
    assert len(writes) > 1
    framed = b"".join(writes)
    assert framed[:5] == b"hello"
    assert len(framed) == 5 + CRC16().length()


# ---------------------------------------------------------------------------
# asy_base_classes.Lockable integration - real inheritance (UART(Lockable)), not
# mocked - mirrors test_asy_i2c_driver.py's own Lockable integration coverage
# ---------------------------------------------------------------------------


def test_exception_inside_session_still_releases_the_lock() -> None:
    uart = _make_uart()

    def boom() -> None:  # raised from a helper, so the raise isn't lexically inside the try below
        raise RuntimeError("boom")

    async def scenario() -> None:
        try:
            async with uart:
                boom()
        except RuntimeError:
            pass
        assert not uart.session_lock.locked()
        async with uart:  # must still be acquirable - not left stuck locked
            pass

    run(scenario())


def test_context_manager_does_not_suppress_exceptions() -> None:
    uart = _make_uart()

    async def scenario() -> None:
        async with uart:
            raise ValueError("boom")

    try:
        run(scenario())
        raised = False
    except ValueError:
        raised = True
    assert raised


def test_aexit_tolerates_a_lock_already_released_inside_the_block() -> None:
    uart = _make_uart()

    async def scenario() -> None:
        async with uart:
            uart.session_lock.release()  # released early by hand
        # __aexit__'s own release() must swallow the resulting RuntimeError, not propagate it

    run(scenario())  # must not raise
    assert not uart.session_lock.locked()


def test_two_tasks_sharing_one_uart_never_run_concurrently() -> None:
    uart = _make_uart()
    concurrent = 0
    max_concurrent = 0

    async def worker() -> None:
        nonlocal concurrent, max_concurrent
        async with uart:
            concurrent += 1
            max_concurrent = max(max_concurrent, concurrent)
            await asyncio.sleep(0)  # yield - if the lock didn't serialize, the other task runs here
            concurrent -= 1

    async def scenario() -> None:
        await asyncio.gather(worker(), worker())

    run(scenario())
    assert max_concurrent == 1


def test_aenter_returns_the_uart_itself() -> None:
    uart = _make_uart()

    async def scenario() -> None:
        async with uart as entered:
            assert entered is uart

    run(scenario())


def test_reentrant_acquisition_deadlocks_and_cleans_up() -> None:
    # Not reentrant by design (a plain asyncio.Lock, same as I2CDevice/SPIDevice's shared bus
    # lock) - bounded by wait_for so the test itself can't hang.
    uart = _make_uart()

    async def reentrant() -> None:
        async with uart, uart:
            pass

    async def scenario() -> bool:
        try:
            await asyncio.wait_for(reentrant(), _DEADLOCK_WAIT_S)
        except asyncio.TimeoutError:
            return True
        else:
            return False

    assert run(scenario())
    assert not uart.session_lock.locked()


# ---------------------------------------------------------------------------
# crc_checks.py integration - real CRCBase subclasses (not mocked), plus
# MemoryError fault injection at the guarded call sites (module docstring's
# "MemoryError guarding" section)
# ---------------------------------------------------------------------------


class _MemoryErrorCRC:
    # Wraps a real CRCBase so length(), which read_until_complete() needs, keeps working while
    # add()/check() raise MemoryError instead of doing real work - the UDP socket suite's own technique,
    # proving asy_uart_driver.py's try/except around these two calls actually catches it.
    def __init__(self, real: "CRCBase", err: MemoryError) -> None:
        self._real = real
        self._err = err

    def add(self, _bytearr: bytearray, _init: "int | None" = None) -> bytearray | None:  # both called positionally
        raise self._err

    def check(self, _bytearr: bytearray, _init: "int | None" = None) -> bytearray | None:
        raise self._err

    def length(self) -> int:
        return self._real.length()


def test_write_returns_false_on_crc_add_memoryerror() -> None:
    uart = _logged(_make_uart(crc=CRC16()))
    err = MemoryError("injected for the CRC frame")  # worded clear of the memory gates' markers
    uart.crc = _MemoryErrorCRC(CRC16(), err)  # type: ignore[assignment]

    async def scenario() -> bool:
        async with uart:
            return await uart.write(bytearray(b"x"))

    with record_prints() as rec:
        assert run(scenario()) is False
    assert fake(uart).log == []  # rejected before ever touching the bus
    assert rec.lines == [("UART", "CRC frame allocation failed:", err)]  # its own text, once, through its user's logger


class _NoneCRC:
    # A real CRCBase's add() only ever returns None via its own _validate_init() rejecting an explicit init
    # argument, which write() never passes, so this path is unreachable through any real CRC object. A
    # minimal fake matching just the add()/length() surface write() calls, like _MemoryErrorCRC above.
    def add(self, _bytearr: bytearray, _init: "int | None" = None) -> bytearray | None:  # called positionally
        return None

    def length(self) -> int:
        return 0


def test_write_returns_false_when_crc_add_returns_none() -> None:
    uart = _make_uart()
    uart.crc = _NoneCRC()  # type: ignore[assignment]

    async def scenario() -> bool:
        async with uart:
            return await uart.write(bytearray(b"x"))

    assert run(scenario()) is False
    assert fake(uart).log == []  # rejected before ever touching the bus


def test_read_until_complete_returns_none_on_crc_check_memoryerror() -> None:
    uart = _logged(_make_uart(crc=CRC16()))
    framed = CRC16().add(bytearray(b"hello"))
    assert framed is not None
    fake(uart).feed_rx(bytes(framed))
    err = MemoryError("injected for the CRC check")  # worded clear of the memory gates' markers
    uart.crc = _MemoryErrorCRC(CRC16(), err)  # type: ignore[assignment]

    async def scenario() -> bytearray | None:
        async with uart:
            return await uart.read_until_complete(5)

    with record_prints() as rec:
        assert run(scenario()) is None
    assert rec.lines == [("UART", "CRC check allocation failed:", err)]


class _FailingAlloc:
    # Shadows the driver's module-global `bytearray` (SPECIFICATION.md Part E.4's reassign-a-module-name mocking):
    # every call raises err while the block runs.
    def __init__(self, err: Exception) -> None:
        self._err = err

    def __call__(self, *_args: object) -> bytearray:
        raise self._err

    def __enter__(self) -> "_FailingAlloc":
        asy_uart_driver.bytearray = self  # type: ignore[attr-defined]
        return self

    def __exit__(self, *exc: object) -> None:
        asy_uart_driver.bytearray = bytearray  # type: ignore[attr-defined]


def test_an_allocating_read_whose_buffer_fails_prints_its_own_text() -> None:
    # read(), readline() and read_until_complete() allocate what they return: a heap that cannot serve it returns the
    # sentinel before any byte is copied, and prints the error's own text once through its user's logger.
    err = MemoryError("injected for the read buffer")  # worded clear of the memory gates' markers
    uart = _logged(_make_uart())
    fake(uart).feed_rx(b"ab\n")

    async def scenario() -> list[object]:
        async with uart:
            got: list[object] = [await uart.read(timeout_ms=_DATA_TIMEOUT_MS), await uart.readline(timeout_ms=_DATA_TIMEOUT_MS)]
            got.append(await uart.read_until_complete(2, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS))
            return got

    with _FailingAlloc(err), record_prints() as rec:
        got = run(scenario())
    assert got == [None, None, None]
    whats = ["read buffer allocation failed:", "line buffer allocation failed:", "frame buffer allocation failed:"]
    assert rec.lines == [("UART", what, err) for what in whats]
    assert uart._rx_level() == 3, uart._rx_level()


class _UnsliceableFrame(bytearray):
    # A frame buffer whose slice raises err; indexing, slice assignment and its buffer stay a bytearray's own.
    err: Exception = MemoryError()

    if TYPE_CHECKING:

        @overload
        def __getitem__(self, i: "SupportsIndex") -> int: ...
        @overload
        def __getitem__(self, i: "slice[object, object, object]") -> bytearray: ...

    def __getitem__(self, i: "SupportsIndex | slice[object, object, object]") -> "int | bytearray":
        if isinstance(i, slice):
            raise self.err
        return memoryview(self)[i]  # MicroPython's super() reaches no native __getitem__


class _UnsliceableFrames:
    # Shadows the driver's module-global `bytearray` so the frame buffers it allocates are _UnsliceableFrame.
    def __init__(self, err: Exception) -> None:
        _UnsliceableFrame.err = err

    def __enter__(self) -> "_UnsliceableFrames":
        asy_uart_driver.bytearray = _UnsliceableFrame  # type: ignore[attr-defined]
        return self

    def __exit__(self, *exc: object) -> None:
        asy_uart_driver.bytearray = bytearray  # type: ignore[attr-defined]


def test_a_delimited_read_whose_copy_fails_drops_the_frame_counted() -> None:
    # The delimited read copies its frame out once, after the frame left the ring: a heap that cannot serve the
    # copy returns the sentinel, prints the error's own text once and counts the frame; the next frame reads whole.
    err = MemoryError("injected for the frame copy")  # worded clear of the memory gates' markers
    sender = cobs_uart()
    assert run(locked_write(sender, bytearray(b"hello"))) is True
    frame = written(sender)
    uart = _logged(cobs_uart())
    fake(uart).feed_rx(frame + frame)
    timeouts = {"start_timeout_ms": _DATA_TIMEOUT_MS, "timeout_ms": _DATA_TIMEOUT_MS}
    with _UnsliceableFrames(err), record_prints() as rec:
        got = run(locked_read_until_complete(uart, 5, **timeouts))
    assert got is None
    assert rec.lines == [("UART", "frame copy allocation failed:", err)]
    assert uart.discarded_bytes == len(frame), (uart.discarded_bytes, len(frame))
    assert run(locked_read_until_complete(uart, 5, **timeouts)) == bytearray(b"hello")
    assert uart.discarded_bytes == len(frame)


# ---------------------------------------------------------------------------
# Every read copies from the ring by index, clamped to its fill level
# ---------------------------------------------------------------------------
# machine.UART.read() waits out timeout_char per requested byte without yielding (SPECIFICATION.md Part
# F.5.8), so the driver never calls the FIFO API at all: every read copies what the ring already holds.


def test_a_multi_round_read_copies_only_what_has_arrived() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"ab")  # only two of the five bytes have "arrived" when the read starts
    buf = bytearray(5)

    async def scenario() -> int | None:
        async with uart:
            feeder = asyncio.create_task(feed_after(uart, b"cde"))
            got = await uart.readinto_until_complete(buf, 5, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)
            await feeder
            return got

    assert run(scenario()) == 5
    assert bytes(buf) == b"abcde"
    assert fake(uart).rx_api_calls == 0


def test_single_shot_reads_clamp_to_what_is_buffered_and_report_nothing_as_none() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"xyz")

    async def read_scenario() -> bytes | None:
        async with uart:
            return await uart.read(64)  # asks far past what has arrived

    assert run(read_scenario()) == b"xyz"
    uart2 = _make_uart()

    async def empty_scenario() -> int | None:
        async with uart2:
            return await uart2.readinto(bytearray(8), 8, timeout_ms=_NO_DATA_TIMEOUT_MS)

    assert run(empty_scenario()) is None  # nothing buffered: the documented None


def test_a_negative_count_reads_nothing_and_consumes_nothing() -> None:
    # A negative count used to reach machine.UART.read(-1) - a read-all that waits out the UART's timeout
    # (py/stream.c) - and readinto(); clamped at zero, the read reports nothing and the bytes stay put.
    uart = _make_uart()
    fake(uart).feed_rx(b"abc")

    async def scenario() -> "tuple[bytes | None, int | None]":
        async with uart:
            return await uart.read(-1), await uart.readinto(bytearray(8), -5)

    assert run(scenario()) == (None, None)
    assert uart._rx_level() == 3


def test_read_until_complete_refuses_a_negative_size() -> None:
    # The read side's twin of writefrom()'s negative-size refusal.
    uart = _make_uart()
    fake(uart).feed_rx(b"abc")
    assert run(locked_read_until_complete(uart, -1)) is None
    assert uart._rx_level() == 3


def test_readinto_until_complete_refuses_a_negative_size() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"abc")
    assert run(locked_readinto_until_complete(uart, bytearray(8), -1)) is None
    assert uart._rx_level() == 3


def test_a_delimited_read_refuses_a_negative_size() -> None:
    uart = cobs_uart()
    fake(uart).feed_rx(b"\x02\x41\x00")  # one whole encoded frame, waiting unread
    assert run(locked_read_until_complete(uart, -1)) is None
    assert run(locked_readinto_until_complete(uart, bytearray(64), -1)) is None
    assert uart._rx_level() == 3


# ---------------------------------------------------------------------------
# ready() is this driver's one yield point, and it has two poll rates
# ---------------------------------------------------------------------------
# Every read loop reaches the peripheral through ready(), so "ready() always yields" bounds how long
# any of them holds the loop. The clamp alone made the stall worse, ipoll() reporting the mask with
# no await of its own (SPECIFICATION.md Part F.5.8).


def test_ready_yields_even_when_the_mask_is_already_satisfied() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"x")  # the fill level reports the mask on the very first round
    ran: list[int] = []

    async def competitor() -> None:
        ran.append(1)

    async def scenario() -> bool:
        async with uart:
            other = asyncio.create_task(competitor())  # runnable, but only if ready() yields
            got = await uart.ready(select.POLLIN, timeout_ms=_READY_TIMEOUT_MS)
            assert ran, "ready() returned True without yielding: a read loop through it cannot be preempted"
            await other
            return got

    assert run(scenario()) is True


def test_a_deadlineless_wait_polls_at_the_idle_rate_and_a_bounded_one_does_not() -> None:
    # A wait with no deadline is an idle listener waiting for traffic that may never come; one with
    # a deadline is inside a transaction. A byte present from the second round is noticed one poll later
    # (F.5.9), judged on the poll-round clock: only the driver's own sleeps move it, never host load.
    async def wait_on(uart: UART, timeout_ms: int) -> int:
        levels = [0, 1]
        uart._rx_level = lambda: levels.pop(0) if len(levels) > 1 else levels[0]  # type: ignore[method-assign]
        async with uart:
            clock = asy_uart_driver.time
            t0 = clock.ticks_ms()
            assert await uart.ready(select.POLLIN, timeout_ms=timeout_ms) is True
            return clock.ticks_diff(clock.ticks_ms(), t0)

    with PollRoundClock():
        idle = _make_uart(poll_wait_ms=_FAST_POLL_WAIT_MS, poll_idle_ms=_IDLE_POLL_MS)
        assert run(wait_on(idle, -1)) >= _IDLE_POLL_MS
        bounded = _make_uart(poll_wait_ms=_FAST_POLL_WAIT_MS, poll_idle_ms=_IDLE_POLL_MS)
        assert run(wait_on(bounded, 1000)) < _IDLE_POLL_MS


def test_uncounted_reads_are_clamped_to_what_is_buffered_too() -> None:
    # read()/readinto() with no count copy what the ring holds, never the whole buffer's worth.
    uart = _make_uart()
    fake(uart).feed_rx(b"hi")

    async def read_scenario() -> bytes | None:
        async with uart:
            return await uart.read()

    assert run(read_scenario()) == b"hi"
    uart2 = _make_uart()
    fake(uart2).feed_rx(b"hi")

    async def readinto_scenario() -> int | None:
        async with uart2:
            return await uart2.readinto(bytearray(64))

    assert run(readinto_scenario()) == 2


def test_readline_reads_the_ring_never_the_fifo_api() -> None:
    # Read from the ring by index, never through the FIFO API: an empty ring is no line, and a line is
    # cut at its LF with the rest left for the next read.
    uart = _make_uart()

    async def scenario() -> "tuple[bytes | None, bytes | None, bytes | None]":
        async with uart:
            empty = await uart.readline(timeout_ms=_NO_DATA_TIMEOUT_MS)
            fake(uart).feed_rx(b"one\ntwo")
            return empty, await uart.readline(), await uart.readline()

    assert run(scenario()) == (None, b"one\n", b"two")
    assert fake(uart).rx_api_calls == 0


def test_a_delimited_frame_read_across_rounds_reads_the_ring_only() -> None:
    # _read_delimited() takes one byte at a time (a wider read would swallow the next frame's head),
    # each copied from the ring; a frame arriving in two parts is assembled across rounds.
    sender = cobs_uart()
    payload = bytearray(b"\x09\x00\x0a")
    assert run(locked_write(sender, bytearray(payload))) is True
    frame = written(sender)
    receiver = cobs_uart()
    fake(receiver).feed_rx(frame[:2])

    async def scenario() -> "bytearray | None":
        async with receiver:
            feeder = asyncio.create_task(feed_after(receiver, frame[2:]))
            got = await receiver.read_until_complete(len(payload), start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)
            await feeder
            return got

    got = run(scenario())
    assert got is not None and bytes(got) == bytes(payload), got
    assert fake(receiver).rx_api_calls == 0


# ---------------------------------------------------------------------------
# The never-raises contract's own edges: a raising any(), a read that comes
# back empty after reporting ready, and the delimited path's own failures
# ---------------------------------------------------------------------------


class _NamelessDelimiter(FramingBase):
    # Reports itself delimited but names no delimiter byte - inconsistent by construction, which is
    # precisely what the read path's own guard is for: there is nothing to frame on.
    def is_delimited(self) -> bool:
        return True


class _LappingChannel:
    # Stands in for the data channel at the post-copy check: its count reports the producer a whole
    # ring ahead, as when the DMA overtakes a copy in progress.
    def __init__(self, real: DMA, ring: int) -> None:
        self._real = real
        self._ring = ring

    @property
    def count(self) -> int:
        count: int = self._real.count
        return count - self._ring - 1


def test_bytes_lapped_during_the_copy_fail_the_read() -> None:
    # A copy is checked again after it: bytes the DMA overwrote while they were being copied are no data,
    # so the copy fails, the overrun is counted and nothing is consumed as if read.
    uart = _make_uart(rx_ring=16)
    fake(uart).feed_rx(b"abcd")
    assert uart._rx_level() == 4
    real = uart._rx_dma
    assert real is not None
    uart._rx_dma = _LappingChannel(real, 16)  # type: ignore[assignment]
    before = uart.rx_overruns
    assert uart._rx_copy(bytearray(4), 0, 4) == -1
    assert uart.rx_overruns == before + 1


def test_an_allocating_read_started_before_its_bytes_arrive_returns_them_all() -> None:
    # A multi-round read: the frame is fed only after the read has started, so it waits across ready()'s rounds
    # and returns every byte.
    uart = _make_uart(poll_wait_ms=_FAST_POLL_WAIT_MS)

    async def scenario() -> "bytearray | None":
        async with uart:
            feeder = asyncio.create_task(feed_after(uart, b"abcd"))
            got = await uart.read_until_complete(4, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)
            await feeder
            return got

    got = run(scenario())
    assert got is not None and bytes(got) == b"abcd", got


def test_a_delimited_read_with_nothing_on_the_line_times_out_on_both_paths() -> None:
    # The delimited path's own deadline. With no byte to inspect the loop never reaches the
    # delimiter check at all, so ending the wait is ready()'s job - and the allocating read then
    # has to turn _read_delimited()'s sentinel into its own rather than returning a partial frame.
    uart = cobs_uart()
    assert run(locked_readinto_until_complete(uart, bytearray(64), 8, start_timeout_ms=_SILENT_LINE_TIMEOUT_MS, timeout_ms=_SILENT_LINE_TIMEOUT_MS)) is None
    assert run(locked_read_until_complete(uart, 8, start_timeout_ms=_SILENT_LINE_TIMEOUT_MS, timeout_ms=_SILENT_LINE_TIMEOUT_MS)) is None


def test_a_delimited_codec_that_names_no_delimiter_fails_the_read() -> None:
    # A codec cannot be framed on nothing, so the read path checks rather than trusting that
    # is_delimited() and delimiter() agree - the same shape as every other sentinel here.
    uart = _make_uart(framing=_NamelessDelimiter(64, run_length=254, trailer=1))
    fake(uart).feed_rx(b"\x01\x02\x03")
    assert run(locked_readinto_until_complete(uart, bytearray(64), 2, start_timeout_ms=30, timeout_ms=30)) is None
    assert run(locked_read_until_complete(uart, 2, start_timeout_ms=30, timeout_ms=30)) is None
    # Refused before the first byte, not after reading a whole worst-case frame looking for a
    # delimiter that does not exist - which is the difference the guard actually makes.
    assert uart._rx_level() == 3, uart._rx_level()


def test_a_delimited_read_whose_worst_case_buffer_will_not_fit_fails_cleanly() -> None:
    # read_until_complete() sizes its own buffer from the codec's worst case, so a length
    # the heap cannot serve has to come back as the sentinel - not as a MemoryError out of a driver
    # contracted never to raise, and not as a read against a buffer that was never allocated.
    with record_prints() as rec:  # the codec's genuine allocation failure, asserted below and never printed
        uart = _logged(_make_uart(framing=FramingCOBS(1 << 30, PrintLog(1, name="UART"))))
    assert [(line[:2], type(line[2])) for line in rec.lines] == [(("UART", "FramingCOBS: scratch allocation failed:"), MemoryError)]
    with record_prints() as rec:  # the frame buffer's genuine one, likewise
        assert run(locked_read_until_complete(uart, 1 << 30, start_timeout_ms=10, timeout_ms=10)) is None
    assert [(line[:2], type(line[2])) for line in rec.lines] == [(("UART", "frame buffer allocation failed:"), MemoryError)]


def test_a_delimited_frame_longer_than_the_yield_interval_still_yields() -> None:
    # _read_delimited() consumes one buffered byte per round without ever reaching ready()'s own
    # yield, so a frame longer than the yield interval would hold the loop for its whole wire time.
    # Measured against a competing task rather than asserted: the count is what proves the yield.
    sender = cobs_uart()
    assert run(locked_write(sender, bytearray(b"\x41" * 40))) is True  # well past the 16-byte interval
    receiver = cobs_uart()
    fake(receiver).feed_rx(written(sender))
    turns = [0]

    async def competitor() -> None:
        while True:
            turns[0] += 1
            await asyncio.sleep_ms(0)

    async def scenario() -> "bytearray | None":
        other = asyncio.create_task(competitor())
        try:
            return await locked_read_until_complete(receiver, 40, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)
        finally:
            other.cancel()
            try:
                await other  # awaited out, so no task is left parked in the shared queue
            except asyncio.CancelledError:  # expected; anything else is a real failure
                pass

    got = run(scenario())
    assert got is not None and bytes(got) == b"\x41" * 40, got
    assert turns[0] >= 2, turns[0]  # 40 bytes / 16 per yield, so the loop gave up the CPU twice


def test_a_crc_framed_write_of_nothing_is_refused_rather_than_sent_as_a_bare_crc() -> None:
    # add_into() refuses a zero-length payload, and writefrom() has to pass that refusal on: a
    # frame of pure CRC is not a short write to retry, it is a frame the peer would have to parse.
    uart = _make_uart(crc=CRC16())
    assert run(locked_writefrom(uart, bytearray(8), 0)) is False
    assert written(uart) == b""


def test_a_readline_that_never_becomes_ready_returns_the_sentinel() -> None:
    # readline() has no count to clamp, so its only bound is ready()'s deadline - a line that never
    # starts must end the call rather than leave a caller parked on a silent peer.
    uart = _make_uart()

    async def scenario() -> "bytes | None":
        async with uart:
            return await uart.readline(timeout_ms=_SILENT_LINE_TIMEOUT_MS)

    assert run(scenario()) is None


# ---------------------------------------------------------------------------
# Default poll rates, and writes only into an empty TX ring
# ---------------------------------------------------------------------------


def test_the_default_rates_are_two_and_fifty_ms() -> None:
    uart = UART(0, tx_pin=0, rx_pin=1)  # built directly: _make_uart() pins this file's own 1/1 rates
    assert uart.poll_wait_ms == 2
    assert uart.poll_idle_ms == 50


def test_a_long_message_goes_out_in_txbuf_sized_writes() -> None:
    # POLLOUT means one free TX ring byte, and a longer write waits per byte inside machine.UART.write()
    # (F.5.8): no single write asks for more than an empty ring holds.
    uart = _make_uart(txbuf=32)
    payload = bytearray(range(96))
    assert run(locked_write(uart, payload)) is True
    writes = [entry[1] for entry in fake(uart).log if entry[0] == "write"]
    assert [len(w) for w in writes] == [32, 32, 32], [len(w) for w in writes]
    assert b"".join(writes) == bytes(payload)


def test_no_write_happens_while_the_ring_is_draining() -> None:
    # txdone() false means the previous write is still on its way out: no write that round, and the
    # loop yields while it waits.
    uart = _make_uart(txbuf=32)
    fk = fake(uart)
    fk.tx_pending_rounds = 3
    writes_seen: list[int] = []
    real_txdone = fk.txdone

    def spy() -> bool:
        writes_seen.append(len([entry for entry in fk.log if entry[0] == "write"]))
        return real_txdone()

    fk.txdone = spy  # type: ignore[method-assign]
    turns = [0]

    async def counter() -> None:
        while True:
            turns[0] += 1
            await asyncio.sleep_ms(0)

    async def scenario() -> bool:
        other = asyncio.create_task(counter())
        try:
            return await locked_write(uart, bytearray(b"abc"))
        finally:
            other.cancel()
            try:
                await other  # awaited out, so no task is left parked in the shared queue
            except asyncio.CancelledError:  # expected; anything else is a real failure
                pass

    assert run(scenario()) is True
    assert writes_seen[:4] == [0, 0, 0, 0], writes_seen  # three draining rounds, then the one that writes
    assert [entry[0] for entry in fk.log].count("write") == 1
    assert turns[0] >= 3, turns[0]


def test_cancel_or_deinit_during_the_drain_wait_returns_false() -> None:
    for action in ("cancel", "deinit"):
        uart = _make_uart()
        fk = fake(uart)
        fk.tx_pending_rounds = 1 << 20  # the line never goes idle on its own

        async def writer(u: UART = uart) -> bool:
            async with u:
                return await u.write(bytearray(b"x"))

        async def scenario(u: UART = uart, act: str = action) -> bool:
            task = asyncio.create_task(writer())
            await asyncio.sleep_ms(_TASK_INSIDE_MS)
            if act == "cancel":
                await u.cancel_read_timeout()
            else:
                u.deinit()
            return await task

        assert run(scenario()) is False, action
        assert not [entry for entry in fk.log if entry[0] == "write"], action


# ---------------------------------------------------------------------------
# Delimited reads yield on every consumed byte; ready() re-checks after its yield
# ---------------------------------------------------------------------------


def test_a_run_of_delimiters_lets_another_task_run() -> None:
    # The skip branches consume a buffered byte per round too, so they count toward the yield.
    sender = cobs_uart()
    assert run(locked_write(sender, bytearray(b"\x41\x42"))) is True
    receiver = cobs_uart()
    fake(receiver).feed_rx(bytes([COBS_DELIMITER]) * 64 + written(sender))
    turns = [0]

    async def counter() -> None:
        while True:
            turns[0] += 1
            await asyncio.sleep_ms(0)

    async def scenario() -> "bytearray | None":
        other = asyncio.create_task(counter())
        try:
            return await locked_read_until_complete(receiver, 2, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)
        finally:
            other.cancel()
            try:
                await other
            except asyncio.CancelledError:
                pass

    got = run(scenario())
    assert got is not None and bytes(got) == b"\x41\x42", got
    assert turns[0] >= 4, turns[0]  # 64 delimiters, a yield every 16


def test_an_idle_wait_beyond_the_ticks_range_returns_false() -> None:
    # asyncio.sleep_ms() raises OverflowError for a delta of half the ticks period or more; ready()
    # degrades that to False. 2**61 is the 64-bit Unix port's half-period.
    try:
        time.ticks_add(time.ticks_ms(), 2**61)
        raised = False
    except OverflowError:
        raised = True
    assert raised, "this interpreter's ticks period is not 2**62: the wait below would not reach the degrade path"
    uart = _make_uart(poll_idle_ms=2**61)  # an empty ring, so the first round sleeps the idle rate

    async def scenario() -> bool:
        async with uart:
            return await uart.ready(select.POLLIN, timeout_ms=-1)

    assert run(scenario()) is False


# ---------------------------------------------------------------------------
# The DMA receive ring
# ---------------------------------------------------------------------------


class _ChannelProbe:
    # Wraps the data channel: records whether WRITE_ADDR was ever read (RP2040-E12: it reads wrong
    # during ring transfers) and the receive mask at the moment the channel is configured.
    def __init__(self, real: DMA) -> None:
        self._real = real
        self.write_reads = 0
        self.imsc_at_config: list[int] = []
        self.channel = real.channel

    def active(self, value: "bool | None" = None) -> bool:
        result: bool = self._real.active(value)
        return result

    def config(self, **kwargs: "Unpack[_DmaConfigKw]") -> None:
        self.imsc_at_config.append(mem32[_UART0_IMSC])
        self._real.config(**kwargs)

    @property
    def count(self) -> int:
        count: int = self._real.count
        return count

    @property
    def ctrl(self) -> int:
        ctrl: int = self._real.ctrl
        return ctrl

    @ctrl.setter
    def ctrl(self, value: int) -> None:
        self._real.ctrl = value

    def pack_ctrl(self, **kwargs: int) -> int:
        ctrl: int = self._real.pack_ctrl(**kwargs)
        return ctrl

    @property
    def write(self) -> int:
        self.write_reads += 1
        address: int = self._real.write
        return address


def test_every_init_clears_the_rx_interrupt_mask_and_enables_rx_dma() -> None:
    # machine.UART enables its RX and RX-timeout interrupts at every construction, and their handler
    # drains the FIFO the ring reads: after setup and after each re-init the mask is clear, RX DMA on.
    uart = _make_uart()
    for _ in range(3):
        assert mem32[_UART0_IMSC] & _IMSC_RX == 0, hex(mem32[_UART0_IMSC])
        assert mem32[_UART0_DMACR] & _DMACR_RXDMAE, hex(mem32[_UART0_DMACR])
        uart.init(0, 0, 1)
        unpaced(uart)


def test_a_re_init_masks_first_and_fails_the_next_read() -> None:
    # The mask is cleared before the ring is re-armed, and the restarted stream's first read fails as an
    # overrun: a byte the interrupt handler took before the mask is never stitched into a frame.
    uart = _make_uart()
    assert uart._rx_dma is not None
    probe = _ChannelProbe(uart._rx_dma)
    uart._rx_dma = probe  # type: ignore[assignment]
    uart.init(0, 0, 1)
    unpaced(uart)
    assert probe.imsc_at_config, "the re-init did not re-arm the ring"
    assert all(imsc & _IMSC_RX == 0 for imsc in probe.imsc_at_config), probe.imsc_at_config
    fake(uart).feed_rx(b"abcd")
    assert run(locked_readinto_until_complete(uart, bytearray(4), 4, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)) is None
    fake(uart).feed_rx(b"wxyz")
    buf = bytearray(4)
    assert run(locked_readinto_until_complete(uart, buf, 4, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)) == 4
    assert bytes(buf) == b"wxyz"


def test_the_receive_path_never_touches_the_fifo_api() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"line\nabcdefgh")

    async def scenario() -> "tuple[bytes | None, bytes | None, int | None, bool]":
        async with uart:
            line = await uart.readline()
            four = await uart.read(4)
            rest = await uart.readinto_until_complete(bytearray(4), 4)
            idle = await uart.ready(select.POLLIN, timeout_ms=_NO_DATA_TIMEOUT_MS)
            return line, four, rest, idle

    assert run(scenario()) == (b"line\n", b"abcd", 4, False)
    assert fake(uart).rx_api_calls == 0
    assert fake(uart).rxbuf == _UART_MIN_RXBUF


def test_progress_is_read_from_the_transfer_count_only() -> None:
    uart = _make_uart()
    assert uart._rx_dma is not None
    probe = _ChannelProbe(uart._rx_dma)
    uart._rx_dma = probe  # type: ignore[assignment]
    fake(uart).feed_rx(b"abcd")
    buf = bytearray(4)
    assert run(locked_readinto_until_complete(uart, buf, 4)) == 4
    assert bytes(buf) == b"abcd"
    assert probe.write_reads == 0


def test_the_count_reload_keeps_reception_going() -> None:
    # The data channel's count runs out every 2**29 bytes; the chained channel reloads it, no byte lost,
    # and the reload value keeps DMA.count a small int.
    uart = _make_uart(rx_ring=16)
    skip_ahead(uart, _RX_RELOAD - 3)  # three transfers left before the reload
    fake(uart).feed_rx(b"0123456789")
    buf = bytearray(10)
    assert run(locked_readinto_until_complete(uart, buf, 10, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)) == 10
    assert bytes(buf) == b"0123456789"
    channel = uart._rx_dma
    assert channel is not None
    assert channel.count == _RX_RELOAD - 7
    assert channel.count <= (1 << 30) - 1


def test_the_fill_level_is_the_modular_difference_of_totals() -> None:
    uart = _make_uart(rx_ring=16)
    skip_ahead(uart, _RX_RELOAD - 2)  # the totals cross the count's wrap below
    assert uart._rx_level() == 0
    fake(uart).feed_rx(b"abcde")
    assert uart._rx_level() == 5
    buf = bytearray(2)
    assert run(locked_readinto_until_complete(uart, buf, 2)) == 2
    assert uart._rx_level() == 3
    assert bytes(buf) == b"ab"


def test_a_frame_split_across_the_ring_end_reads_whole() -> None:
    payload = bytearray(b"\x10\x00\x20\x30\x40")
    for crc in (None, CRC16):
        for delimited in (False, True):
            sender = _make_uart(crc=crc() if crc else None, framing=FramingCOBS(64) if delimited else FramingPass())
            assert run(locked_write(sender, bytearray(payload))) is True
            receiver = _make_uart(rx_ring=64, crc=crc() if crc else None, framing=FramingCOBS(64) if delimited else FramingPass())
            skip_ahead(receiver, 61)  # the frame starts three bytes before the ring's end
            fake(receiver).feed_rx(written(sender))
            buf = bytearray(64)
            size = run(locked_readinto_until_complete(receiver, buf, len(payload), start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS))
            assert size == len(payload), (crc, delimited)
            assert bytes(buf[:size]) == bytes(payload), (crc, delimited)


def test_a_lap_is_an_overrun_never_data() -> None:
    # More unread bytes than the ring holds: the read fails, the overrun is counted, every unread byte
    # is dropped, and the next bytes read whole.
    uart = _make_uart(rx_ring=16)
    fake(uart).feed_rx(bytes(range(20)))
    assert run(locked_readinto_until_complete(uart, bytearray(4), 4, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)) is None
    assert uart.rx_overruns == 1
    assert uart._rx_level() == 0
    fake(uart).feed_rx(b"wxyz")
    buf = bytearray(4)
    assert run(locked_readinto_until_complete(uart, buf, 4, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)) == 4
    assert bytes(buf) == b"wxyz"


def test_a_ring_size_the_dma_cannot_wrap_is_refused() -> None:
    for size in (0, 1, 3, 100, 65536):
        uart = UART(0, tx_pin=0, rx_pin=1, rx_ring=size)
        assert uart.setup_rx_ring() is False, size
        assert uart._ring is None and uart._rx_dma is None, size


def test_a_misaligned_ring_or_no_free_channel_is_refused_with_nothing_armed() -> None:
    real_addressof = asy_uart_driver.addressof
    asy_uart_driver.addressof = lambda obj: real_addressof(obj) + 1  # the window lands one byte off
    DMA.reset_registry()
    try:
        uart = UART(0, tx_pin=0, rx_pin=1)
        assert uart.setup_rx_ring() is False
        assert uart._ring is None and uart._rx_dma is None and uart._rx_reload is None
    finally:
        asy_uart_driver.addressof = real_addressof
    real_dma = asy_uart_driver.DMA

    def busy() -> DMA:
        raise OSError(16)  # EBUSY: rp2.DMA() with every channel claimed

    asy_uart_driver.DMA = busy  # type: ignore[assignment, misc]
    try:
        uart = UART(0, tx_pin=0, rx_pin=1)
        assert uart.setup_rx_ring() is False
        assert uart._ring is None and uart._rx_dma is None
    finally:
        asy_uart_driver.DMA = real_dma  # type: ignore[misc]


def test_a_refused_ring_names_its_cause() -> None:
    # setup_rx_ring() stays a bool; its cause is kept for the link's setup() to report, one word per cause.
    DMA.reset_registry()
    uart = UART(0, tx_pin=0, rx_pin=1, rx_ring=3)
    assert uart.rx_ring_refusal == ""
    assert uart.setup_rx_ring() is False
    assert uart.rx_ring_refusal == "ring size"
    uart = UART(0, tx_pin=0, rx_pin=1)
    uart.deinit()
    assert uart.setup_rx_ring() is False
    assert uart.rx_ring_refusal == "no bus"
    uart = _logged(UART(0, tx_pin=0, rx_pin=1))
    err = MemoryError("injected for the ring")  # worded clear of the memory gates' markers
    with _FailingAlloc(err), record_prints() as rec:
        assert uart.setup_rx_ring() is False
    assert uart.rx_ring_refusal == "allocation"
    assert rec.lines == [("UART", "receive ring allocation failed:", err)]  # the word above, and the text it stands for
    real_dma = asy_uart_driver.DMA

    def busy() -> DMA:
        raise OSError(16)  # EBUSY: rp2.DMA() with every channel claimed

    asy_uart_driver.DMA = busy  # type: ignore[assignment, misc]
    try:
        with record_prints() as rec:
            assert uart.setup_rx_ring() is False
    finally:
        asy_uart_driver.DMA = real_dma  # type: ignore[misc]
    assert uart.rx_ring_refusal == "DMA channel"
    assert rec.lines == []  # an OSError keeps its one word: the link's setup() logs it
    assert uart.setup_rx_ring() is True
    assert uart.rx_ring_refusal == ""


def test_the_ring_size_is_public_and_set_by_init() -> None:
    # The link sizes its floor against it, so it is read outside the class.
    assert UART(0, tx_pin=0, rx_pin=1).rx_ring == 512
    uart = UART(0, tx_pin=0, rx_pin=1, rx_ring=64)
    assert uart.rx_ring == 64
    uart.init(0, 0, 1, rx_ring=128)  # before setup_rx_ring() the size may still change
    assert uart.rx_ring == 128


def test_the_ring_is_allocated_once_in_setup() -> None:
    uart = _make_uart()
    ring = uart._ring
    assert uart.setup_rx_ring() is True  # a second setup reallocates nothing
    uart.init(0, 0, 1)  # nor does a re-init
    assert uart._ring is ring
    try:
        uart.init(0, 0, 1, rx_ring=1024)
        raised = False
    except ValueError:
        raised = True
    assert raised, "a re-init silently ignored a different ring size"
    assert uart._ring is ring


def test_a_read_retains_nothing() -> None:
    # 2,000 frame reads copied by index into one buffer grow the heap no more than 1,000 do: each run's
    # asyncio.run() leaves the same fixed residue, which the difference cancels, so any per-read retention shows.
    uart = _make_uart()
    buf = bytearray(8)

    async def reads(n: int) -> int:
        done = 0
        async with uart:
            for _ in range(n):
                fake(uart).feed_rx(b"01234567")
                done += 1 if await uart.readinto_until_complete(buf, 8) == 8 else 0
        return done

    def grown(n: int) -> int:
        gc.collect()
        before = gc.mem_alloc()
        assert run(reads(n)) == n
        gc.collect()
        return gc.mem_alloc() - before

    assert run(reads(10)) == 10  # warm-up: every path taken before the heap is sampled
    # The fake's capped logs (mem32's above all) grow until they wrap once, by a count per read that varies with
    # poll rounds: reading on until each has wrapped, or a batch leaves it untouched, keeps that out of the samples.
    logs: tuple[_CallLog[UARTEntry] | _CallLog[Mem32Entry], ...] = (fake(uart).log, mem32.log)
    for _ in range(128):  # 8,192 reads: a 4,096-entry log wraps within them at one entry per read
        before = [(len(log), log.dropped) for log in logs]
        assert run(reads(64)) == 64
        if all(log.dropped >= log.maxlen or (len(log), log.dropped) == b for log, b in zip(logs, before)):
            break
    else:
        raise AssertionError("a fake log still grew after 8,192 reads")
    short = grown(1000)
    long = grown(2000)
    assert long <= short, (long, short)


def _frame(i: int) -> bytes:
    return bytes((i + k) & 0xFF for k in range(53))  # the dev link's 53-byte frame, distinct per index


def test_thousands_of_back_to_back_frames_at_line_rate_lose_nothing() -> None:
    # 5,000 frames arriving at 115200 baud's 11.52 B/ms on the fake clock, the consumer reading one frame
    # per frame of wire time, so the 512-byte ring sits at its fill boundary: nothing lost, no overrun.
    uart = _make_uart(baudrate=115200)
    fake(uart).rx_rate = 0.0  # the line rate
    buf = bytearray(53)

    async def scenario() -> int:
        intact = 0
        async with uart:
            for i in range(8):  # 424 bytes: eight frames' head start, so one arriving frame fills it to 477 of 512
                fake(uart).feed_rx(_frame(i))
            Timer.clock_ms += 37  # their wire time
            for i in range(5000):
                fake(uart).feed_rx(_frame(i + 8))
                Timer.clock_ms += 5  # one frame's wire time, rounded up: 57.6 bytes of credit
                if await uart.readinto_until_complete(buf, 53) != 53 or bytes(buf) != _frame(i):
                    return intact
                intact += 1
        return intact

    assert run(scenario()) == 5000
    assert uart.rx_overruns == 0


def test_random_consumer_stalls_within_and_beyond_the_bound() -> None:
    # Seeded consumer stalls of 0-90 ms against a sender at the line rate; the 512-byte ring holds 44 ms of
    # it. A stall within that loses nothing, one past it is exactly one detected overrun, and the next frame
    # reads whole either way.
    uart = _make_uart(baudrate=115200)
    fake(uart).rx_rate = 0.0  # the line rate
    buf = bytearray(53)
    stalls, seed = [], 12345
    for _ in range(200):
        seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF  # an LCG with a fixed seed scripts the stalls
        stalls.append(seed % 91)
    rng = FixedRandom(randint_values=stalls)

    async def scenario() -> "tuple[int, int]":
        within = beyond = 0
        async with uart:
            for i in range(200):
                stall_ms = rng.randint(0, 90)
                frames = stall_ms * 1152 // (53 * 100)  # whole frames whose wire time fits the stall
                for k in range(frames):
                    fake(uart).feed_rx(_frame(i * 16 + k))
                Timer.clock_ms += stall_ms
                before = uart.rx_overruns
                if frames * 53 <= 512:
                    for k in range(frames):
                        assert await uart.readinto_until_complete(buf, 53) == 53 and bytes(buf) == _frame(i * 16 + k), (i, k)
                    within += 1
                else:
                    assert await uart.readinto_until_complete(buf, 53, timeout_ms=_NO_DATA_TIMEOUT_MS) is None, i
                    assert uart.rx_overruns == before + 1, i
                    beyond += 1
                fake(uart).feed_rx(_frame(i))
                Timer.clock_ms += 5
                assert await uart.readinto_until_complete(buf, 53) == 53 and bytes(buf) == _frame(i), i
        return within, beyond

    within, beyond = run(scenario())
    assert within > 0 and beyond > 0, (within, beyond)
    assert uart._rx_level() == 0


def test_a_uart_receive_error_fails_the_frame_and_the_next_reads_whole() -> None:
    payload = bytearray(b"\x01\x02\x03\x04")
    for bits in (_RSR_OE, _RSR_FE, _RSR_BE):
        for crc in (None, CRC16):
            sender = _make_uart(crc=crc() if crc else None)
            assert run(locked_write(sender, bytearray(payload))) is True
            frame = written(sender)
            uart = _make_uart(crc=crc() if crc else None)
            fake(uart).feed_rx(frame[:2])
            plant_rx_errors(uart, bits)
            fake(uart).feed_rx(frame[2:])
            buf = bytearray(16)
            assert run(locked_readinto_until_complete(uart, buf, 4, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)) is None, (bits, crc)
            assert uart.rx_overruns == 1, (bits, crc)
            assert uart._rx_level() == 0, (bits, crc)
            assert mem32[_UART0_RSR] & (_RSR_OE | _RSR_FE | _RSR_BE) == 0, (bits, crc)  # cleared through UARTECR
            fake(uart).feed_rx(frame)
            assert run(locked_readinto_until_complete(uart, buf, 4, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)) == 4, (bits, crc)
            assert bytes(buf[:4]) == bytes(payload), (bits, crc)


def test_a_parity_error_alone_is_outside_the_mask() -> None:
    uart = _make_uart()  # no link configures parity, so PE carries nothing
    fake(uart).feed_rx(b"ab")
    plant_rx_errors(uart, _RSR_PE)
    fake(uart).feed_rx(b"cd")
    buf = bytearray(4)
    assert run(locked_readinto_until_complete(uart, buf, 4)) == 4
    assert bytes(buf) == b"abcd"
    assert uart.rx_overruns == 0


def test_an_error_flag_left_before_the_ring_existed_is_not_reported() -> None:
    DMA.reset_registry()
    uart = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=1, poll_idle_ms=1)
    uart.poller = _StepPoller([select.POLLOUT])  # type: ignore[assignment]
    unpaced(uart)
    plant_rx_errors(uart, _RSR_OE)  # the FIFO overflowed before the link existed
    assert uart.setup_rx_ring() is True
    assert mem32[_UART0_RSR] & _RSR_OE == 0
    fake(uart).feed_rx(b"abcd")
    buf = bytearray(4)
    assert run(locked_readinto_until_complete(uart, buf, 4)) == 4
    assert uart.rx_overruns == 0


def test_a_receive_overrun_fails_the_initiators_transaction_and_the_next_succeeds() -> None:
    # Through the protocol: the responder never ACKs a frame that crossed an overrun, so the initiator's
    # transaction fails as for a missing ACK, and after the resync the next one completes.
    for fault in ("oe", "fe", "be", "lap"):
        for crc in (None, CRC16):
            pair = Pair(get_callback=echo_get(b"v"), set_callback=accept_set(), crc_a=crc() if crc else None, crc_b=crc() if crc else None)
            assert run(pair.setup()) is True
            if fault == "lap":
                pair.fake_b.feed_rx(bytes(600))  # more than the responder's 512-byte ring holds
            else:
                bits = {"oe": _RSR_OE, "fe": _RSR_FE, "be": _RSR_BE}[fault]
                plant_rx_errors(pair.driver_b, bits)
            with PollRoundClock():  # the reply timeouts move with the modules' own sleeps, never host load
                first = run(pair.with_listener(pair.initiator.uart_set(1, b"abc"), listener_may_stall=True))
                second = run(pair.with_listener(pair.initiator.uart_set(1, b"abc")))
            assert first is False, (fault, crc)
            assert second is True, (fault, crc)
            assert pair.driver_b.rx_overruns == 1, (fault, crc)


# ---------------------------------------------------------------------------
# Bytes a failed read consumed and dropped, counted for the link's mismatch diagnostic
# ---------------------------------------------------------------------------


def _discarded_by(uart: UART, fed: bytes, read: "Callable[[UART], CoroutineOf[object]]") -> int:
    # The rise of discarded_bytes across one read of a pre-queued stream; the read's result must be None.
    before = uart.discarded_bytes
    if fed:
        fake(uart).feed_rx(fed)
    assert run(read(uart)) is None
    return (uart.discarded_bytes - before) & COUNTER_CAP


def _counted_reads(nbytes: int) -> "list[Callable[[UART], CoroutineOf[bytearray | int | None]]]":
    # The counted branch's two forms, each timing out at once on a partial frame.
    async def allocating(uart: UART) -> "bytearray | None":
        return await locked_read_until_complete(uart, nbytes, start_timeout_ms=_NO_DATA_TIMEOUT_MS, timeout_ms=_NO_DATA_TIMEOUT_MS)

    async def into(uart: UART) -> "int | None":
        return await locked_readinto_until_complete(uart, bytearray(64), nbytes, start_timeout_ms=_NO_DATA_TIMEOUT_MS, timeout_ms=_NO_DATA_TIMEOUT_MS)

    return [allocating, into]


def test_a_mid_frame_timeout_counts_the_partial_frame() -> None:
    for read in _counted_reads(8):
        assert _discarded_by(_make_uart(), b"abcde", read) == 5


def test_a_start_timeout_counts_nothing() -> None:
    for read in _counted_reads(8):
        assert _discarded_by(_make_uart(), b"", read) == 0
    assert _discarded_by(cobs_uart(), b"", _counted_reads(8)[1]) == 0


def test_a_crc_failure_counts_the_whole_frame() -> None:
    framed = CRC16().add(bytearray(b"hello"))
    assert framed is not None
    framed[-1] ^= 0xFF
    for read in _counted_reads(5):
        assert _discarded_by(_make_uart(crc=CRC16()), bytes(framed), read) == 7
    sender = _make_uart(crc=CRC16(), framing=FramingCOBS(64))
    assert run(locked_write(sender, bytearray(b"hello"))) is True
    bad = bytearray(written(sender))
    bad[-2] ^= 0x01 if bad[-2] != 0x01 else 0x03  # a CRC byte changed, never into the delimiter
    for read in _counted_reads(5):
        assert _discarded_by(_make_uart(crc=CRC16(), framing=FramingCOBS(64)), bytes(bad), read) == len(bad)


def test_a_cobs_decode_failure_counts_the_consumed_bytes() -> None:
    stream = b"\x40\x01\x02" + bytes([COBS_DELIMITER])  # code 0x40 runs past the frame
    for read in _counted_reads(3):
        assert _discarded_by(cobs_uart(), stream, read) == 4
    for read in _counted_reads(8):  # no delimiter within a whole worst-case frame
        assert _discarded_by(cobs_uart(max_frame=16), b"\x01" * 40, read) == cobs_uart(max_frame=16).framing.max_encoded(8)


def test_a_good_frame_counts_nothing() -> None:
    for read in (locked_read_until_complete, locked_readinto_until_complete):
        uart = _make_uart(crc=CRC16())
        framed = CRC16().add(bytearray(b"hello"))
        assert framed is not None
        fake(uart).feed_rx(bytes(framed))
        if read is locked_read_until_complete:
            assert run(locked_read_until_complete(uart, 5)) == bytearray(b"hello")
        else:
            assert run(locked_readinto_until_complete(uart, bytearray(8), 5)) == 5
        assert uart.discarded_bytes == 0


def test_the_discard_count_wraps_without_passing_the_cap() -> None:
    for read in _counted_reads(8):
        uart = _make_uart()
        uart.discarded_bytes = COUNTER_CAP - 2
        _discarded_by(uart, b"abcde", read)
        assert uart.discarded_bytes == 2, uart.discarded_bytes


def test_an_exact_size_codec_delivers_a_full_frame() -> None:
    # A delimited codec sized to the raw frame (payload plus CRC) carries a full-length, zero-free frame.
    payload = bytearray((i % 255) + 1 for i in range(48))
    sender = _make_uart(crc=CRC16(), framing=FramingCOBS(50))
    assert run(locked_write(sender, bytearray(payload))) is True
    receiver = _make_uart(crc=CRC16(), framing=FramingCOBS(50))
    fake(receiver).feed_rx(written(sender))
    buf = bytearray(receiver.framing.max_encoded(50))
    assert run(locked_readinto_until_complete(receiver, buf, 48, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)) == 48
    assert bytes(buf[:48]) == bytes(payload)


# ---------------------------------------------------------------------------
# Cancel sequences at the counter cap
# ---------------------------------------------------------------------------


def _holder(uart: UART, release: "asyncio.Event", *, reads: bool) -> "CoroutineOf[None]":
    # A lock holder that either waits in ready() (it acknowledges) or never touches the bus (wedged),
    # until the test releases it: no wall-clock race between the holder and the canceller.
    async def hold() -> None:
        async with uart:
            if reads:
                await uart.ready(select.POLLIN)
            await release.wait()

    return hold()


def test_a_cancel_at_the_counter_cap_wraps_and_is_acknowledged() -> None:
    uart = _make_uart()
    uart._cancel_req = COUNTER_CAP
    uart._cancel_ack = COUNTER_CAP
    release = asyncio.Event()

    async def scenario() -> "tuple[bool, int]":
        task = asyncio.create_task(_holder(uart, release, reads=True))
        await asyncio.sleep_ms(_TASK_INSIDE_MS)
        result = await uart.cancel_read_timeout()
        acked = uart._cancel_ack  # at the return: the wrapped request (0) waited for its own acknowledgement
        release.set()
        await task
        return result, acked

    assert run(scenario()) == (True, 0)
    assert (uart._cancel_req, uart._cancel_ack) == (0, 0), (uart._cancel_req, uart._cancel_ack)


# ---------------------------------------------------------------------------
# Each read path's receive-failure branches: an overrun mid-read, a lap during the copy, a closed channel, no ring
# ---------------------------------------------------------------------------

_YIELD_WAIT_MS = 7  # a poll_wait_ms no other sleep here takes: a deadline-less ready() waits at poll_idle_ms, yields at 0


async def _overrun_when_drained(uart: UART) -> None:
    # UARTRSR's overrun flag, as the peripheral sets it, once the reader has taken every byte fed so far.
    while uart._rx_level():
        await asyncio.sleep_ms(0)
    plant_rx_errors(uart, _RSR_OE)


def _lap_on_copy(uart: UART, call: int) -> None:
    # The DMA overtakes the read position just before the `call`-th copy: the real channel moves a ring plus one on,
    # so the copy's own post-check sees the lap; nothing substitutes its answer.
    real = uart._rx_copy
    channel, ring = uart._rx_dma, uart._ring
    assert channel is not None and ring is not None
    calls = [0]

    def copy(dest: "bytearray | memoryview | None", start: int, n: int) -> int:
        calls[0] += 1
        if calls[0] == call:
            channel._count -= len(ring) + 1
            channel._offset += len(ring) + 1
        return real(dest, start, n)

    uart._rx_copy = copy  # type: ignore[method-assign]


async def _failed_read(uart: UART, kind: str) -> object:
    # One read of the given path, its timeouts bounded; "line" is readline_until_complete() in 2-byte pieces.
    kw: _ReadKw = {"start_timeout_ms": _DATA_TIMEOUT_MS, "timeout_ms": _DATA_TIMEOUT_MS}
    if kind == "read":
        return await uart.read(4, timeout_ms=_DATA_TIMEOUT_MS)
    if kind == "readline":
        return await uart.readline(timeout_ms=_DATA_TIMEOUT_MS)
    if kind == "readinto_until_complete":
        return await uart.readinto_until_complete(bytearray(4), 4, **kw)
    if kind == "line":
        return line_bytes(await read_line(uart, chunk_bytes=2))
    return await uart.read_until_complete(4, **kw)  # "read_until_complete", or "delimited" on a COBS UART


async def _failed_then_next(uart: UART, kind: str, feed_later: bytes | None = None) -> "tuple[object, bytes | None]":
    # The failing read, then four fresh bytes read raw: a phantom or a lost byte shows in them.
    async with uart:
        feeder = None if feed_later is None else asyncio.create_task(feed_when_drained(uart, feed_later))
        got = await _failed_read(uart, kind)
        if feeder is not None and not feeder.done():
            feeder.cancel()
        fake(uart).feed_rx(b"wxyz")
        return got, await uart.read(4, timeout_ms=_DATA_TIMEOUT_MS)


def test_a_receive_overrun_mid_read_fails_each_multi_round_read_and_counts_what_it_had_taken() -> None:
    # Bytes taken, then UARTRSR's overrun flag: the read fails at its overrun branch, what it had consumed is counted
    # discarded, the overrun once, and the bytes fed after it read whole.
    for kind, fed in (("read_until_complete", b"ab"), ("line", b"ab"), ("delimited", b"\x05ab")):
        uart = cobs_uart() if kind == "delimited" else _make_uart()
        fake(uart).feed_rx(fed)
        before, overruns = uart.discarded_bytes, uart.rx_overruns

        async def scenario(uart: UART = uart, kind: str = kind) -> "tuple[object, bytes | None]":
            async with uart:
                overrun = asyncio.create_task(_overrun_when_drained(uart))
                got = await _failed_read(uart, kind)
                assert overrun.done(), kind
                fake(uart).feed_rx(b"wxyz")
                return got, await uart.read(4, timeout_ms=_DATA_TIMEOUT_MS)

        assert run(scenario()) == (None, b"wxyz"), kind
        assert uart.discarded_bytes == before + len(fed), (kind, uart.discarded_bytes)
        assert uart.rx_overruns == overruns + 1, kind


def test_a_receive_overrun_seen_by_readline_fails_it_and_the_next_read_is_whole() -> None:
    # Without its overrun branch the line buffer is sized from the -1, an allocation that fails and is caught, and the
    # read still answers None: the console stays silent only on the branch itself.
    uart = _make_uart()
    fake(uart).feed_rx(b"ab\n")
    plant_rx_errors(uart, _RSR_OE)
    with record_prints() as rec:
        assert run(_failed_then_next(uart, "readline")) == (None, b"wxyz")
    assert rec.lines == []
    assert uart.rx_overruns == 1


def test_a_lap_during_the_copy_fails_every_read_path_and_no_phantom_byte_reaches_the_next_read() -> None:
    # The lap lands on the given copy; what the read had consumed before it is counted discarded.
    cases = (
        ("read", b"abcd", None, 1, 0),
        ("readline", b"ab\n", None, 1, 0),
        ("read_until_complete", b"ab", b"cd", 2, 2),
        ("readinto_until_complete", b"ab", b"cd", 2, 2),
        ("line", b"abcd\n", None, 2, 2),  # the second 2-byte piece of one round laps: the first piece is counted
        ("delimited", b"\x05ab", None, 3, 2),  # one byte per copy: the third laps, two consumed
    )
    for kind, fed, later, call, discarded in cases:
        uart = cobs_uart() if kind == "delimited" else _make_uart()
        fake(uart).feed_rx(fed)
        _lap_on_copy(uart, call)
        before, overruns = uart.discarded_bytes, uart.rx_overruns
        assert run(_failed_then_next(uart, kind, later)) == (None, b"wxyz"), kind
        assert uart.discarded_bytes == before + discarded, (kind, uart.discarded_bytes)
        assert uart.rx_overruns == overruns + 1, kind


def test_a_uart_with_no_receive_ring_is_never_ready_and_reads_nothing() -> None:
    DMA.reset_registry()
    uart = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=_RINGLESS_POLL_MS, poll_idle_ms=_RINGLESS_POLL_MS)
    unpaced(uart)
    uart.poller = _StepPoller([select.POLLOUT])  # type: ignore[assignment]
    fake(uart).feed_rx(b"abcd")

    async def scenario() -> "tuple[bool, bytes | None]":
        async with uart:
            return await uart.ready(select.POLLIN, timeout_ms=_NO_DATA_TIMEOUT_MS), await uart.read(4, timeout_ms=_NO_DATA_TIMEOUT_MS)

    assert run(scenario()) == (False, None)


def test_a_line_the_peer_stops_mid_way_times_out_and_counts_its_partial_discarded() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"par")

    async def scenario() -> "PieceBuffer | None":
        async with uart:
            return await uart.readline_until_complete(64, 16, PrintLogHistory(), start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_SILENT_LINE_TIMEOUT_MS)

    assert run(scenario()) is None
    assert uart.discarded_bytes == 3


def test_ready_with_nothing_to_clamp_to_yields_at_poll_wait_ms_and_the_read_completes() -> None:
    # The case the never-block proof excludes, forced: ready() sees one byte and the clamp none. Each multi-round read
    # sleeps poll_wait_ms rather than going straight back to ready(), then reads the frame whole.
    for kind in ("read_until_complete", "readinto_until_complete", "line"):
        uart = _make_uart(poll_wait_ms=_YIELD_WAIT_MS)
        fake(uart).feed_rx(b"abc\n")
        real, script = uart._rx_level, [1, 0]

        def level(real: "Callable[[], int]" = real, script: "list[int]" = script) -> int:
            return script.pop(0) if script else real()

        uart._rx_level = level  # type: ignore[method-assign]
        sleeps: list[int] = []
        real_sleep_ms = asyncio.sleep_ms

        async def recorded(ms: int, sleeps: "list[int]" = sleeps, real_sleep_ms: "Callable[[int], Awaitable[None]]" = real_sleep_ms) -> None:
            sleeps.append(ms)
            await real_sleep_ms(ms)

        async def scenario(uart: UART = uart, kind: str = kind) -> "bytes | None":
            async with uart:
                if kind == "line":
                    log = PrintLogHistory()
                    return line_bytes(await uart.readline_until_complete(64, 16, log, start_timeout_ms=-1, timeout_ms=-1))
                if kind == "readinto_until_complete":
                    buf = bytearray(4)
                    return bytes(buf) if await uart.readinto_until_complete(buf, 4, start_timeout_ms=-1, timeout_ms=-1) == 4 else None
                got = await uart.read_until_complete(4, start_timeout_ms=-1, timeout_ms=-1)
                return None if got is None else bytes(got)

        asyncio.sleep_ms = recorded  # type: ignore[assignment]  # process-wide, restored below
        try:
            assert run(scenario()) == b"abc\n", kind
        finally:
            asyncio.sleep_ms = real_sleep_ms
        assert _YIELD_WAIT_MS in sleeps, (kind, sleeps)


# ---------------------------------------------------------------------------
# Exact values and bounds the behaviour tests above leave open
# ---------------------------------------------------------------------------


def test_a_piece_buffer_read_past_its_end_copies_nothing() -> None:
    line = asy_uart_driver.PieceBuffer(3, 4)
    dest = bytearray(b"zz")
    assert line.read_at(2, dest) is False  # bytes 2 and 3 of a 3-byte buffer
    assert bytes(dest) == b"zz"


def test_the_ring_channels_address_the_data_channel_by_its_own_number() -> None:
    # A data channel above 0: the reload writes its CH<n>_AL1_TRANS_COUNT_TRIG, 0x50000000 + 0x40 * n + 0x1C (RP2040
    # datasheet 2.5.7), it reads the one data register without incrementing, and a stop chains it to itself and idles it.
    DMA.reset_registry()
    spare = DMA()  # takes channel 0
    uart = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=1, poll_idle_ms=1)
    assert uart.setup_rx_ring() is True
    data, reload = uart._rx_dma, uart._rx_reload
    assert data is not None and reload is not None and data.channel != 0
    assert reload.write == 0x50000000 + 0x40 * data.channel + 0x1C, hex(reload.write)
    fields = DMA.unpack_ctrl(data.ctrl)
    assert (fields["inc_read"], fields["inc_write"]) == (0, 1), fields
    assert uart.deinit() is True
    assert DMA.unpack_ctrl(data.ctrl)["chain_to"] == data.channel
    assert (data.active(), reload.active()) == (False, False)
    spare.close()


def test_the_discard_count_adds_exactly_below_the_wrap() -> None:
    uart = _make_uart()
    uart.discarded_bytes = 2000
    uart._count_discarded(20)
    assert uart.discarded_bytes == 2020


def test_a_delimited_read_yields_once_per_interval_not_per_byte() -> None:
    # The other bound of the yield interval: a 40-byte frame read from a full ring yields at 16 and 32 bytes only.
    sender = cobs_uart()
    assert run(locked_write(sender, bytearray(b"\x41" * 40))) is True
    receiver = cobs_uart()
    fake(receiver).feed_rx(written(sender))
    turns = [0]

    async def competitor() -> None:
        while True:
            turns[0] += 1
            await asyncio.sleep_ms(0)

    async def scenario() -> "bytearray | None":
        other = asyncio.create_task(competitor())
        try:
            return await locked_read_until_complete(receiver, 40, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)
        finally:
            other.cancel()
            try:
                await other
            except asyncio.CancelledError:  # expected; anything else is a real failure
                pass

    got = run(scenario())
    assert got is not None and bytes(got) == b"\x41" * 40, got
    assert turns[0] <= 3, turns[0]


def test_a_line_resumed_mid_piece_continues_into_the_next_piece() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"ab")  # round 1 ends two bytes into the first 4-byte piece

    async def scenario() -> "PieceBuffer | None":
        async with uart:
            feeder = asyncio.create_task(feed_when_drained(uart, b"cdefg\n"))
            got = await read_line(uart, max_bytes=16, chunk_bytes=4)
            await feeder
            return got

    assert line_bytes(run(scenario())) == b"abcdefg\n"


def test_the_overrun_count_wraps_to_zero_at_the_cap() -> None:
    uart = _make_uart(rx_ring=16)
    uart.rx_overruns = COUNTER_CAP
    fake(uart).feed_rx(bytes(range(20)))  # a lap of a 16-byte ring
    assert run(locked_readinto_until_complete(uart, bytearray(4), 4, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)) is None
    assert uart.rx_overruns == 0


def test_a_re_init_whose_teardown_succeeds_logs_nothing() -> None:
    uart = _logged(_make_uart())
    with record_prints() as rec:
        uart.init(0, 0, 1)
    assert rec.lines == []


def test_a_frame_read_in_two_rounds_leaves_the_next_frames_bytes_in_the_ring() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"abc")

    async def scenario() -> "bytearray | None":
        async with uart:
            feeder = asyncio.create_task(feed_when_drained(uart, b"defgh" + b"NEXT"))
            got = await uart.read_until_complete(8, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)
            await feeder
            return got

    got = run(scenario())
    assert got is not None and bytes(got) == b"abcdefgh", got
    assert uart._rx_level() == 4


def test_read_until_complete_refuses_a_negative_size_before_any_allocation() -> None:
    # Refused by the guard, not by a bytearray(-1) whose MemoryError the allocation's catch would print.
    uart = _logged(_make_uart())
    with record_prints() as rec:
        assert run(locked_read_until_complete(uart, -1)) is None
    assert rec.lines == []


def test_a_zero_byte_line_cap_is_refused_and_consumes_nothing() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"abc\n")

    async def scenario() -> "PieceBuffer | None":
        async with uart:
            return await read_line(uart, max_bytes=0, chunk_bytes=4)

    assert run(scenario()) is None
    assert (uart._rx_level(), uart.discarded_bytes) == (4, 0)


def test_a_ring_size_is_accepted_at_both_bounds_and_refused_by_name_between_powers() -> None:
    for size in (1, 10):
        uart = UART(0, tx_pin=0, rx_pin=1, rx_ring=size)
        assert uart.setup_rx_ring() is False, size
        assert uart.rx_ring_refusal == "ring size", (size, uart.rx_ring_refusal)
    for size in (2, 32768):
        DMA.reset_registry()
        uart = UART(0, tx_pin=0, rx_pin=1, rx_ring=size)
        assert uart.setup_rx_ring() is True, (size, uart.rx_ring_refusal)


def test_a_dropped_line_logs_its_whole_length_after_full_ring_rounds() -> None:
    # Three full rings read in rounds of 32766 (the largest rxbuf), then the LF: the logged length is exact, 98305,
    # far below the saturation at the cap.
    uart = _make_uart(rx_ring=32768, rxbuf=32766)
    log = PrintLogHistory(level=1, name="T")
    run(log.setup())

    def fill() -> None:  # the fake's wire holds 4096 bytes in flight: a full ring arrives in eight parts
        for _ in range(8):
            fake(uart).feed_rx(b"x" * 4096)
            uart._rx_level()

    fill()

    async def rest() -> None:
        for _ in range(2):
            while uart._rx_level():
                await asyncio.sleep_ms(0)
            fill()
        await feed_when_drained(uart, b"\n")

    async def scenario() -> "PieceBuffer | None":
        async with uart:
            feeder = asyncio.create_task(rest())
            got = await read_line(uart, max_bytes=16, chunk_bytes=8, log=log)
            await feeder
            return got

    with record_prints() as rec:
        assert run(scenario()) is None
    assert rec.lines == [("T", "UART line over the cap, discarded:", 98305)], rec.lines



class _TimeoutRecordingPoller(_StepPoller):
    # Records every ipoll() timeout: a non-zero one would wait synchronously inside the asyncio loop.
    def __init__(self, steps: "list[int | Callable[[], int]]") -> None:
        super().__init__(steps)
        self.timeouts: list[int] = []

    def ipoll(self, _timeout_ms: int) -> "list[tuple[None, int]]":
        self.timeouts.append(_timeout_ms)
        return super().ipoll(_timeout_ms)


def test_a_transmit_readiness_poll_never_waits_inside_the_loop() -> None:
    uart = _make_uart()
    poller = _TimeoutRecordingPoller([0, 0, select.POLLOUT])  # not writable for two rounds
    uart.poller = poller  # type: ignore[assignment]

    async def scenario() -> bool:
        async with uart:
            return await uart.ready(select.POLLOUT, timeout_ms=_READY_TIMEOUT_MS)

    assert run(scenario()) is True
    assert poller.timeouts == [0, 0, 0], poller.timeouts


def test_a_lap_past_half_the_reload_count_drops_to_the_live_position() -> None:
    # Past 2**28 transfers the count is below half its reload: the drop's catch-up is still reload minus count.
    uart = _make_uart(rx_ring=16)
    skip_ahead(uart, _RX_RELOAD // 2 + 8)
    fake(uart).feed_rx(bytes(range(20)))  # a lap of the 16-byte ring
    assert run(locked_readinto_until_complete(uart, bytearray(4), 4, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)) is None
    fake(uart).feed_rx(b"wxyz")
    buf = bytearray(4)
    assert run(locked_readinto_until_complete(uart, buf, 4, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)) == 4
    assert bytes(buf) == b"wxyz"

def test_a_single_dropped_byte_is_counted() -> None:
    uart = _make_uart()
    uart._count_discarded(1)
    assert uart.discarded_bytes == 1


def test_a_trim_into_the_third_piece_shortens_that_piece_alone() -> None:
    line = asy_uart_driver.PieceBuffer(12, 4)
    assert line.trim(9) is True
    assert [len(piece) for piece in line.pieces()] == [4, 4, 1]


def test_a_zero_timeout_readiness_wait_has_no_deadline() -> None:
    uart = _make_uart()

    async def late_byte() -> None:
        await asyncio.sleep_ms(20)
        fake(uart).feed_rx(b"x")

    async def scenario() -> bool:
        async with uart:
            feeder = asyncio.create_task(late_byte())
            got = await uart.ready(select.POLLIN, timeout_ms=0)
            await feeder
            return got

    assert run(scenario()) is True


def test_a_line_piece_size_is_refused_at_zero_and_accepted_at_one() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"ab\n")

    async def scenario(chunk_bytes: int) -> "PieceBuffer | None":
        async with uart:
            return await read_line(uart, max_bytes=8, chunk_bytes=chunk_bytes)

    assert run(scenario(0)) is None
    assert uart._rx_level() == 3
    assert line_bytes(run(scenario(1))) == b"ab\n"


def test_a_line_crossing_the_cap_on_its_second_round_is_dropped_whole() -> None:
    # 4 bytes, then 5 with the LF: 9 bytes over a 6-byte cap, all of them counted and logged.
    uart = _make_uart()
    log = PrintLogHistory(level=1, name="T")
    run(log.setup())
    fake(uart).feed_rx(b"abcd")

    async def scenario() -> "PieceBuffer | None":
        async with uart:
            feeder = asyncio.create_task(feed_when_drained(uart, b"efgh\n"))
            got = await read_line(uart, max_bytes=6, chunk_bytes=4, log=log)
            await feeder
            return got

    with record_prints() as rec:
        assert run(scenario()) is None
    assert uart.discarded_bytes == 9
    assert rec.lines == [("T", "UART line over the cap, discarded:", 9)]


def test_a_piece_buffer_read_from_mid_piece_into_the_next_fills_dest_exactly() -> None:
    line = asy_uart_driver.PieceBuffer(8, 4)
    assert line.write_at(0, b"abcdefgh") is True
    dest = bytearray(3)
    assert line.read_at(2, dest) is True
    assert dest == bytearray(b"cde")


def test_a_piece_buffer_write_past_its_end_writes_nothing() -> None:
    line = asy_uart_driver.PieceBuffer(3, 4)
    assert line.write_at(2, b"zz") is False  # bytes 2 and 3 of a 3-byte buffer


def test_the_discard_count_reaches_the_cap_exactly_without_wrapping() -> None:
    uart = _make_uart()
    uart.discarded_bytes = COUNTER_CAP - 20
    uart._count_discarded(20)
    assert uart.discarded_bytes == COUNTER_CAP


def test_readinto_after_an_overrun_answers_none_and_the_next_read_is_whole() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"ab")
    plant_rx_errors(uart, _RSR_OE)

    async def scenario() -> "tuple[int | None, bytes | None]":
        async with uart:
            got = await uart.readinto(bytearray(4), 4, timeout_ms=_DATA_TIMEOUT_MS)
            fake(uart).feed_rx(b"wxyz")
            return got, await uart.read(4, timeout_ms=_DATA_TIMEOUT_MS)

    assert run(scenario()) == (None, b"wxyz")


def test_readinto_answers_none_for_a_lap_during_its_copy() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"abcd")
    _lap_on_copy(uart, 1)

    async def scenario() -> "int | None":
        async with uart:
            return await uart.readinto(bytearray(4), 4, timeout_ms=_DATA_TIMEOUT_MS)

    assert run(scenario()) is None


def test_readinto_until_complete_outside_async_with_consumes_nothing() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"abcd")
    got = run(uart.readinto_until_complete(bytearray(4), 4, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS))
    assert got is None
    assert uart._rx_level() == 4


def test_a_ring_stop_changes_only_the_data_channels_chain_field() -> None:
    uart = _make_uart()
    data = uart._rx_dma
    assert data is not None
    before = DMA.unpack_ctrl(data.ctrl)
    assert uart.deinit() is True
    after = DMA.unpack_ctrl(data.ctrl)
    for name in ("high_pri", "size", "inc_read", "inc_write", "ring_size", "ring_sel", "treq_sel", "irq_quiet", "bswap", "sniff_en"):
        assert after[name] == before[name], (name, before[name], after[name])
    assert after["chain_to"] == data.channel


def test_a_ring_stop_starts_no_transfer() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"abc")
    data = uart._rx_dma
    assert data is not None
    count = data.count
    assert uart.deinit() is True
    assert data.count == count


def test_a_line_holding_control_bytes_is_cut_only_at_its_lf() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"a\t\x00b\nc")

    async def scenario() -> bytes | None:
        async with uart:
            return await uart.readline(timeout_ms=_DATA_TIMEOUT_MS)

    assert run(scenario()) == b"a\t\x00b\n"


def test_a_zero_timeout_readiness_wait_polls_at_the_idle_rate() -> None:
    uart = _make_uart(poll_wait_ms=_FAST_POLL_WAIT_MS, poll_idle_ms=_IDLE_POLL_MS)
    levels = [0, 1]
    uart._rx_level = lambda: levels.pop(0) if len(levels) > 1 else levels[0]  # type: ignore[method-assign]

    async def scenario() -> int:
        async with uart:
            clock = asy_uart_driver.time
            t0 = clock.ticks_ms()
            assert await uart.ready(select.POLLIN, timeout_ms=0) is True
            return clock.ticks_diff(clock.ticks_ms(), t0)

    with PollRoundClock():
        assert run(scenario()) >= _IDLE_POLL_MS


def test_a_receive_error_makes_a_bounded_wait_ready_at_once() -> None:
    uart = _make_uart(poll_wait_ms=_IDLE_POLL_MS)
    plant_rx_errors(uart, _RSR_OE)

    async def scenario() -> int:
        async with uart:
            clock = asy_uart_driver.time
            t0 = clock.ticks_ms()
            assert await uart.ready(select.POLLIN, timeout_ms=1000) is True
            return clock.ticks_diff(clock.ticks_ms(), t0)

    with PollRoundClock():
        assert run(scenario()) < _IDLE_POLL_MS


def test_a_lap_on_a_lines_third_piece_counts_the_two_pieces_before_it() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"abcd\n")
    _lap_on_copy(uart, 3)
    before = uart.discarded_bytes
    assert run(_failed_then_next(uart, "line")) == (None, b"wxyz")
    assert uart.discarded_bytes == before + 4


def test_a_piece_buffer_read_ending_inside_a_later_piece_fills_dest_exactly() -> None:
    line = asy_uart_driver.PieceBuffer(9, 3)
    assert line.write_at(0, b"abcdefghi") is True
    dest = bytearray(8)
    assert line.read_at(0, dest) is True
    assert dest == bytearray(b"abcdefgh")


def test_a_line_resumed_mid_piece_lands_at_its_offset_in_that_piece() -> None:
    # 3-byte pieces: the second round starts at byte 4, one byte into the second piece.
    uart = _make_uart()
    fake(uart).feed_rx(b"abcd")

    async def scenario() -> "PieceBuffer | None":
        async with uart:
            feeder = asyncio.create_task(feed_when_drained(uart, b"ef\n"))
            got = await read_line(uart, max_bytes=16, chunk_bytes=3)
            await feeder
            return got

    assert line_bytes(run(scenario())) == b"abcdef\n"


def test_a_line_whose_lf_is_the_rings_last_byte_ends_there() -> None:
    uart = _make_uart(rx_ring=16)
    skip_ahead(uart, 13)
    fake(uart).feed_rx(b"ab\nc")  # ring bytes 13, 14, 15 and 0

    async def scenario() -> "bytes | None":
        async with uart:
            return await uart.readline(timeout_ms=_DATA_TIMEOUT_MS)

    assert run(scenario()) == b"ab\n"


def test_an_error_one_byte_before_the_count_reload_leaves_nothing_unread() -> None:
    # The consumer catches up to TRANS_COUNT 1: the overrun is reported once and the ring then reads empty.
    uart = _make_uart()
    skip_ahead(uart, _RX_RELOAD - 1)
    plant_rx_errors(uart, _RSR_OE)
    assert uart._buffered(4) == -1
    assert (uart._rx_level(), uart.rx_overruns) == (0, 1)


def test_a_reinit_refuses_a_smaller_ring_once_one_is_allocated() -> None:
    uart = _make_uart(rx_ring=16)
    try:
        uart.init(0, 0, 1, rx_ring=8)
    except ValueError:
        return
    raise AssertionError("a smaller rx_ring was accepted")


def test_a_negative_size_read_into_a_buffer_with_a_crc_consumes_nothing() -> None:
    uart = _make_uart(crc=CRC16())
    fake(uart).feed_rx(b"ab")

    async def scenario() -> "int | None":
        async with uart:
            return await uart.readinto_until_complete(bytearray(8), -1, start_timeout_ms=_NO_DATA_TIMEOUT_MS, timeout_ms=_NO_DATA_TIMEOUT_MS)

    assert run(scenario()) is None
    assert (uart._rx_level(), uart.discarded_bytes) == (2, 0)


def test_a_read_failed_by_an_overrun_logs_nothing() -> None:
    uart = _logged(_make_uart())
    fake(uart).feed_rx(b"ab")
    plant_rx_errors(uart, _RSR_OE)

    async def scenario() -> "bytes | None":
        async with uart:
            return await uart.read(4, timeout_ms=_DATA_TIMEOUT_MS)

    with record_prints() as rec:
        assert run(scenario()) is None
    assert (rec.lines, uart.rx_overruns) == ([], 1)


def test_a_second_deinit_reports_success() -> None:
    uart = _make_uart()
    assert uart.deinit() is True
    assert uart.deinit() is True


def test_the_default_frame_has_eight_data_bits() -> None:
    assert fake(_make_uart()).bits == 8


def test_a_readline_with_no_receive_buffer_returns_none_not_an_empty_line() -> None:
    uart = _make_uart(rxbuf=0)
    fake(uart).feed_rx(b"ab\n")

    async def scenario() -> "bytes | None":
        async with uart:
            return await uart.readline(timeout_ms=_DATA_TIMEOUT_MS)

    assert run(scenario()) is None
    assert uart._rx_level() == 3


def test_a_one_byte_line_cap_admits_a_bare_lf() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"\n")

    async def scenario() -> "PieceBuffer | None":
        async with uart:
            return await read_line(uart, max_bytes=1, chunk_bytes=1)

    assert line_bytes(run(scenario())) == b"\n"


def test_a_one_millisecond_readiness_wait_times_out() -> None:
    uart = _make_uart()

    async def scenario() -> bool:
        async with uart:
            return await asyncio.wait_for_ms(uart.ready(select.POLLIN, timeout_ms=1), _READY_TIMEOUT_MS)

    assert run(scenario()) is False


def test_the_ring_allocation_is_twice_the_ring_size() -> None:
    DMA.reset_registry()
    uart = UART(0, tx_pin=0, rx_pin=1, rx_ring=64)
    with _AllocRecorder() as rec:
        assert uart.setup_rx_ring() is True
    assert max(rec.sizes) == 128


def test_a_ring_setup_failing_at_its_second_channel_frees_the_first() -> None:
    DMA.reset_registry()
    uart = UART(0, tx_pin=0, rx_pin=1)
    real_dma = asy_uart_driver.DMA
    made: list[DMA] = []

    def second_busy() -> DMA:
        if made:
            raise OSError(16)  # EBUSY: no channel left for the reload
        made.append(real_dma())
        return made[0]

    asy_uart_driver.DMA = second_busy  # type: ignore[assignment, misc]
    try:
        assert uart.setup_rx_ring() is False
    finally:
        asy_uart_driver.DMA = real_dma  # type: ignore[misc]
    assert not DMA._registry


def test_a_line_read_from_an_odd_ring_position_ends_at_its_first_lf() -> None:
    uart = _make_uart(rx_ring=16)
    skip_ahead(uart, 1)
    fake(uart).feed_rx(b"a\nb\n")

    async def scenario() -> "bytes | None":
        async with uart:
            return await uart.readline(timeout_ms=_DATA_TIMEOUT_MS)

    assert run(scenario()) == b"a\n"


def test_a_piece_buffer_off_a_power_of_two_ends_in_a_short_piece() -> None:
    line = asy_uart_driver.PieceBuffer(8, 3)
    assert [len(piece) for piece in line.pieces()] == [3, 3, 2]


def test_a_lap_by_one_byte_across_the_count_reload_fails_the_copy() -> None:
    # Two bytes buffered just before the reload; the DMA then runs past the reload to one byte beyond a whole ring.
    uart = _make_uart(rx_ring=16)
    skip_ahead(uart, _RX_RELOAD - 3)
    fake(uart).feed_rx(b"ab")
    assert uart._rx_level() == 2
    channel = uart._rx_dma
    assert channel is not None
    channel._count = _RX_RELOAD - 14  # 3 + 14 bytes past the read position: one more than the ring holds
    assert uart._rx_copy(bytearray(2), 0, 2) == -1


def test_a_line_round_ending_in_a_control_byte_continues_to_its_lf() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"a\t")

    async def scenario() -> "PieceBuffer | None":
        async with uart:
            feeder = asyncio.create_task(feed_when_drained(uart, b"b\n"))
            got = await read_line(uart)
            await feeder
            return got

    assert line_bytes(run(scenario())) == b"a\tb\n"


def test_the_default_read_waits_have_no_deadline() -> None:
    uart = _make_uart()

    async def late(data: bytes) -> None:
        await asyncio.sleep_ms(20)
        fake(uart).feed_rx(data)

    async def scenario() -> "list[object]":
        got: list[object] = []
        async with uart:
            for call in (uart.read, uart.readline, lambda: uart.readinto_until_complete(bytearray(1), 1)):
                feeder = asyncio.create_task(late(b"x\n"))
                got.append(await asyncio.wait_for_ms(call(), _DATA_TIMEOUT_MS))
                await feeder
                uart._rx_drop(uart._rx_dma)  # type: ignore[arg-type]
        return got

    assert run(scenario()) == [b"x\n", b"x\n", 1]


def test_a_one_byte_read_into_a_buffer_returns_its_count() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"a")

    async def scenario() -> "int | None":
        async with uart:
            return await uart.readinto(bytearray(4), timeout_ms=_DATA_TIMEOUT_MS)

    assert run(scenario()) == 1


def test_a_one_millisecond_wait_polls_at_the_transaction_rate() -> None:
    uart = _make_uart(poll_wait_ms=_FAST_POLL_WAIT_MS, poll_idle_ms=_IDLE_POLL_MS)

    async def scenario() -> int:
        async with uart:
            clock = asy_uart_driver.time
            t0 = clock.ticks_ms()
            assert await uart.ready(select.POLLIN, timeout_ms=1) is False
            return clock.ticks_diff(clock.ticks_ms(), t0)

    with PollRoundClock():
        assert run(scenario()) < _IDLE_POLL_MS



def test_a_single_buffered_byte_is_read() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"x")

    async def scenario() -> "tuple[bytes | None, bytes | None]":
        async with uart:
            first = await uart.read(4, timeout_ms=_DATA_TIMEOUT_MS)
            fake(uart).feed_rx(b"y")
            return first, await uart.readline(timeout_ms=_DATA_TIMEOUT_MS)

    assert run(scenario()) == (b"x", b"y")


def test_a_readline_failed_by_an_overrun_logs_nothing() -> None:
    uart = _logged(_make_uart())
    fake(uart).feed_rx(b"ab\n")
    plant_rx_errors(uart, _RSR_OE)

    async def scenario() -> "bytes | None":
        async with uart:
            return await uart.readline(timeout_ms=_DATA_TIMEOUT_MS)

    with record_prints() as rec:
        assert run(scenario()) is None
    assert (rec.lines, uart.rx_overruns) == ([], 1)


def test_the_default_frame_has_one_stop_bit_and_no_inversion() -> None:
    port = fake(_make_uart())
    assert (port.stop, port.invert) == (1, 0)


def test_a_trim_inside_a_later_piece_of_an_odd_width_shortens_it() -> None:
    line = asy_uart_driver.PieceBuffer(6, 3)
    assert line.trim(5) is True
    assert [len(piece) for piece in line.pieces()] == [3, 2]


def test_the_ring_reloads_its_count_again_after_the_first_reload() -> None:
    # On silicon the reload channel's addresses carry on between triggers, so only a fixed source and target reload twice.
    uart = _make_uart(rx_ring=16)
    out = bytearray(2)
    for skip, data in ((_RX_RELOAD - 1, b"ab"), (_RX_RELOAD - 2, b"cd")):
        skip_ahead(uart, skip)
        fake(uart).feed_rx(data)
        assert uart._rx_level() == 2
        assert uart._rx_copy(out, 0, 2) == 2
        assert out == data



def test_a_frame_finished_in_a_later_round_leaves_the_next_bytes_buffered() -> None:
    uart = _make_uart()
    fake(uart).feed_rx(b"a")
    buf = bytearray(8)

    async def scenario() -> int | None:
        async with uart:
            feeder = asyncio.create_task(feed_when_drained(uart, b"bcXY"))
            got = await uart.readinto_until_complete(buf, 3, start_timeout_ms=_DATA_TIMEOUT_MS, timeout_ms=_DATA_TIMEOUT_MS)
            await feeder
            return got

    assert run(scenario()) == 3
    assert (bytes(buf[:3]), uart._rx_level()) == (b"abc", 2)


if __name__ == "__main__":
    import microtest

    microtest.run(globals())
