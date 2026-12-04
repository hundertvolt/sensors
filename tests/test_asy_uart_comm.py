"""Unit tests for src/asy_uart_comm.py (SPECIFICATION.md Part J): construction
and readiness, frame build/validate/ACK, the acknowledged exchange and its recovery, and the
transaction layer. The comm-hazard tier lives in test_uart_comm_hazard.py and test_uart_comm_cancel_sweep.py."""

import asyncio
import gc
import select
import struct
import time

from _async_harness import run
from _cancel_sweep import assert_unlocked, cancel_at_each_await
from _error_codes import code
from _fast_sleep import check_sleep_ms
from _fram_builders import make_fram_manager
from _recording_print import record_prints
from _src_const import src_int
from _stack_overflow import stack_overflow
from _ticks30 import TICKS_PERIOD, Ticks30Time
from _twin_readiness import wait_for_value
from _uart_comm_harness import (
    ERROR_LEVEL,
    PAYLOAD_SIZE,
    POLL_WAIT_MS,
    TIMEOUT_MS,
    Pair,
    PollRoundClock,
    accept_set,
    build_pair,
    copied_out,
    echo_get,
    fake_of,
    frames,
    transfer_limits,
)
from machine import LinkPoller, UARTLink
from rp2 import DMA

import asy_base_classes
import asy_print_log
import asy_uart_comm
from asy_base_classes import COUNTER_CAP, RegionBuffer
from asy_framing_codecs import FramingCOBS
from asy_print_log import LogConfig, PrintLogHistoryStore, fatal_reported, make_logger
from asy_uart_comm import (
    DEFAULT_LIMITS,
    ROLE_INITIATOR,
    ROLE_RESPONDER,
    ListenResult,
    ResponderCallbacks,
    TransferLimits,
    UARTComm,
    _next_uid,
)
from asy_uart_driver import UART, PieceBuffer
from crc_checks import CRC16

try:
    from typing import TYPE_CHECKING
except ImportError:  # typing has no runtime presence on MicroPython, on-device or in the Unix-port test build
    TYPE_CHECKING = False

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine
    from typing import TypeVar

    from _uart_comm_harness import CommCallback
    from machine import UART as FakeUART
    from typing_extensions import TypedDict, Unpack

    from asy_print_log import PrintLogHistory
    from asy_uart_comm import _PullCallback

    class _CommKw(TypedDict, total=False):
        # UARTComm's own keywords, which _make_comm() passes through.
        name: str
        log: LogConfig
        logger: PrintLogHistory | None

    T = TypeVar("T")
    U = TypeVar("U")

_SRC = "src/asy_uart_comm.py"

# The wire layout of SPECIFICATION.md Part J.3 - the protocol's own copy, pinned to the module by tests_scripts/test_const_mirrors.py.
_CMD_ACK = 0x01  # pins src/asy_uart_comm.py _CMD_ACK
_CMD_GET = 0x02  # pins src/asy_uart_comm.py _CMD_GET
_CMD_SET = 0x04  # pins src/asy_uart_comm.py CMD_SET
_UID = 0  # pins src/asy_uart_comm.py _MSG_UID
_CMD = 1  # pins src/asy_uart_comm.py _MSG_CMD
_SIZE = 2  # pins src/asy_uart_comm.py _MSG_SIZE
_CHUNKS = 3  # pins src/asy_uart_comm.py _MSG_CHUNKS
_CUR = 4  # pins src/asy_uart_comm.py _MSG_CUR_CHUNK
_PAYLOAD = 5  # pins src/asy_uart_comm.py _MSG_PAYLOAD
_FRAME = 5 + PAYLOAD_SIZE

_SHORT_REPLY_TIMEOUT_MS = 30
_LOOP_SURVIVAL_WAIT_MS = 20
_FLOOD_STEP_MS = 1
_LISTENER_PARK_MS = 10
_INSIDE_LOCK_LIMIT_MS = 1000  # the bound on the wait for a task to hold the bus
_ASYNC_CALLBACK_YIELD_MS = 1
_RECORDER_POLL_MS = 1  # the test's own real look at the sleep recorder's delays
_WRITE_GATE_HOLD_MS = 1500  # the write gate's longest hold-off under the bus lock: 1.5 x the 1,000 ms timeout
_REFUSALS = 50
_HAMMER_ROUNDS = 200
_FLUSH_RECOVERY_TRIES = 5


def logged(comm: UARTComm) -> "tuple[int, list[str]]":
    # (ErrCount, the ring's used slots): one entry per event, a repeat counts with no new slot. ErrNum holds errnos and
    # wrnnos in one number space, so ErrType tells them apart; "N" is an unused slot. Indexed: MicroPython's zip() has
    # no strict= for B905.
    entry = run(comm.get_error_counter())[comm.name]
    nums, kinds = entry["ErrNum"], entry["ErrType"]
    return int(entry["ErrCount"]), [f"{kinds[i]}{nums[i]}" for i in range(len(nums)) if kinds[i] != "N"]


def persisted(comm: UARTComm) -> "list[str]":
    return logged(comm)[1]


def _e(name: str) -> str:  # persisted()'s form of a catalog errno
    return f"E{code('E', name)}"


def _w(name: str) -> str:  # persisted()'s form of a catalog wrnno
    return f"W{code('W', name)}"


def _make_comm(
    *,
    payload_size: int = PAYLOAD_SIZE,
    timeout: int = TIMEOUT_MS,
    chunk_bytes: int = DEFAULT_LIMITS.chunk_bytes,
    max_transfer_bytes: int = DEFAULT_LIMITS.max_transfer_bytes,
    role: str = ROLE_INITIATOR,
    uart: "UART | None" = None,
    get_callback: "CommCallback | None" = None,
    set_callback: "CommCallback | None" = None,
    **kwargs: "Unpack[_CommKw]",
) -> UARTComm:
    # transfer_limits()'s fields, the role, the bus (None: the link's own driver) and the callbacks, then UARTComm's own.
    DMA.reset_registry()  # each link's ring holds two of the twelve channels: a later pair in one test frees them
    driver = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS)
    driver._uart.rx_rate = float("inf")  # type: ignore[union-attr]  # fed bytes land at once, not on the fake clock
    driver.poller = LinkPoller(driver._uart, mask=select.POLLOUT)  # type: ignore[arg-type, assignment]
    callbacks = None if get_callback is None and set_callback is None else ResponderCallbacks(get_callback, set_callback, None)
    limits = transfer_limits(payload_size, timeout, chunk_bytes, max_transfer_bytes)
    return UARTComm(driver if uart is None else uart, role, limits, callbacks, **kwargs)


# ---------------------------------------------------------------------------
# Module foundation
# ---------------------------------------------------------------------------
# C2 - constructor, parameter validation, readiness gate


def test_valid_construction_sets_the_gate_only_after_setup() -> None:
    comm = _make_comm()
    assert comm.initialized is False  # nothing is usable before setup()
    assert run(comm.setup()) is True
    assert comm.initialized is True


def test_payload_size_boundaries_are_accepted_and_refused() -> None:
    # SIZE/CHUNKS are single bytes and a zero-width payload cannot carry the command id.
    for good in (1, 255):
        roomy = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS, rxbuf=2048, rx_ring=2048)
        roomy.poller = LinkPoller(roomy._uart)  # type: ignore[arg-type, assignment]  # never a real select.poll()
        comm = _make_comm(payload_size=good, uart=roomy)
        assert comm._init_errno == 0, f"payload_size {good} should be legal"
    for bad in (0, 256, -1):
        comm = _make_comm(payload_size=bad)
        assert comm._init_errno != 0, f"payload_size {bad} should be refused"
        assert run(comm.setup()) is False


def test_payload_size_is_never_silently_clamped() -> None:
    # A clamp turns a loud configuration error into a link that desyncs intermittently in the
    # field - the one fault J.6 says the self-healing design cannot heal.
    comm = _make_comm(payload_size=500)
    assert comm._payload_size == 500  # kept as given, and refused; not quietly rewritten to 255
    assert comm.initialized is False


def test_non_positive_timeout_is_refused() -> None:
    for bad in (0, -1):
        assert _make_comm(timeout=bad)._init_errno != 0


def test_timeout_below_the_gc_pause_floor_is_refused() -> None:
    # Below this a routine collection pause reads as a link fault, and the link resyncs
    # continuously under memory pressure for no reason.
    driver = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=9, poll_idle_ms=9)  # floor 2 x 9 + 9 + 21 = 48
    driver.poller = LinkPoller(driver._uart)  # type: ignore[arg-type, assignment]
    assert UARTComm(driver, ROLE_INITIATOR, limits=transfer_limits(timeout=30))._init_errno == code("E", "UART_TIMEOUT_PARAM")
    assert UARTComm(driver, ROLE_INITIATOR, limits=transfer_limits(timeout=200))._init_errno == 0


def test_an_idle_poll_rate_the_reply_budget_cannot_cover_is_refused() -> None:
    # J.6 states that poll_idle_ms is the first-byte notice latency and "must stay well under the
    # peer's timeout", and nothing enforced it: an idle responder polling every 5s answers nothing
    # within a 1s budget, so a perfectly sound link fails every request and looks dead.
    def bus(idle_ms: int) -> UART:
        driver = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=2, poll_idle_ms=idle_ms, rxbuf=1024)
        driver.poller = LinkPoller(driver._uart)  # type: ignore[arg-type, assignment]
        return driver

    assert UARTComm(bus(5000), ROLE_INITIATOR, limits=transfer_limits(timeout=1000))._init_errno != 0
    assert UARTComm(bus(50), ROLE_INITIATOR, limits=transfer_limits(timeout=1000))._init_errno == 0


def test_invalid_role_is_refused_and_has_no_default() -> None:
    assert _make_comm(role="listener")._init_errno != 0
    assert _make_comm(role=ROLE_INITIATOR)._init_errno == 0
    assert _make_comm(role=ROLE_RESPONDER, get_callback=echo_get(b""), set_callback=accept_set())._init_errno == 0


def test_a_none_bus_is_recorded_distinctly_and_never_raises() -> None:
    # Otherwise every call returns a sentinel with no explanation of which thing was wrong.
    comm = UARTComm(None, ROLE_INITIATOR, transfer_limits())
    assert comm._init_errno != 0
    assert run(comm.setup()) is False
    assert run(comm.uart_set(1, b"x")) is False
    assert run(comm.uart_get(1)) is None
    run(comm.clear())  # must not raise even with no bus at all


def test_construction_performs_no_bus_call() -> None:
    # An allocate-only constructor, so construction can never hang outside any supervisor.
    driver = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS)
    driver.poller = LinkPoller(driver._uart)  # type: ignore[arg-type, assignment]
    before = len(driver._uart.log)  # type: ignore[union-attr]
    UARTComm(driver, ROLE_INITIATOR, limits=transfer_limits())
    assert len(driver._uart.log) == before  # type: ignore[union-attr]


def test_the_comm_hands_its_logger_to_its_bus_and_frame_buffers() -> None:
    # The bus and the TX/RX RegionBuffers have no logger of their own: a caught MemoryError's line goes out through the
    # comm's, which from level 1 prints the buffer's failure under the comm's name.
    driver = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS)
    comm = UARTComm(driver, ROLE_INITIATOR, limits=transfer_limits(), log=LogConfig(None, 10, 1))
    assert driver.logger is comm.pr
    err = MemoryError("injected for the frame buffer")  # worded clear of the memory gates' markers

    def failing(*_args: object) -> bytearray:
        raise err

    asy_base_classes.bytearray = failing  # type: ignore[attr-defined]
    try:
        with record_prints(comm.pr) as rec:
            comm._allocate()
    finally:
        del asy_base_classes.bytearray  # type: ignore[attr-defined]
    assert rec.lines[:2] == [(comm.pr.name, "RegionBuffer: buffer allocation failed:", err)] * 2, rec.lines


def test_maximum_payload_size_against_the_default_rxbuf_is_refused() -> None:
    # 5 + 255 = 260 bytes against the driver's own 256-byte default rxbuf, so the maximum
    # legal payload_size overruns it outright - a frame that never completes, indistinguishable
    # from a link fault unless it is caught at construction.
    driver = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS)  # rxbuf defaults to 256
    driver.poller = LinkPoller(driver._uart)  # type: ignore[arg-type, assignment]
    refused = UARTComm(driver, ROLE_INITIATOR, limits=transfer_limits(payload_size=255))
    assert refused._init_errno != 0
    roomy = UART(1, tx_pin=8, rx_pin=9, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS, rxbuf=1024, rx_ring=2048)  # the ring sized for a 260-byte frame at a 100 ms timeout
    roomy.poller = LinkPoller(roomy._uart)  # type: ignore[arg-type, assignment]
    assert UARTComm(roomy, ROLE_INITIATOR, limits=transfer_limits(payload_size=255))._init_errno == 0


def test_a_ring_too_small_for_one_poll_interval_is_refused() -> None:
    # A 9ms poll interval plus the module's 5ms of scheduling slack admits ~161 bytes at 115200 baud,
    # so a 64-byte ring loses the tail of anything sustained even though a frame fits.
    driver = UART(0, tx_pin=0, rx_pin=1, baudrate=115200, poll_wait_ms=9, poll_idle_ms=9, rx_ring=64)
    driver.poller = LinkPoller(driver._uart)  # type: ignore[arg-type, assignment]
    assert UARTComm(driver, ROLE_INITIATOR, limits=transfer_limits(timeout=TIMEOUT_MS))._init_errno == code("E", "UART_RXBUF")


def _ring_floor(payload_size: int, timeout: int, poll_ms: int) -> int:
    # The floor from its own inputs: one framed frame, one poll interval's bytes, and what the
    # stop-and-wait peer sends while one config flush holds the loop, rounded up to a power of two.
    wire = 5 + payload_size
    per_poll = (115200 // 10) * (poll_ms + 5) // 1000
    flush = wire * (1 + _const("_FLASH_HOLD_MAX_MS") // (4 * timeout))
    floor = max(wire, per_poll, flush)
    size = 1
    while size < floor:
        size *= 2
    return size


def test_the_ring_floor_covers_a_config_flush() -> None:
    # At a long timeout the peer re-initiates nothing inside the hold, at a short one it does; either way
    # the floor itself constructs and the next smaller power of two is refused with the rxbuf code.
    for timeout, rises in ((1000, False), (100, True)):
        floor = _ring_floor(48, timeout, 2)
        assert (floor > _ring_floor(48, 10**6, 2)) is rises, (timeout, floor)
        for ring, expected in ((floor, 0), (floor // 2, code("E", "UART_RXBUF"))):
            bus = UART(0, tx_pin=0, rx_pin=1, baudrate=115200, poll_wait_ms=2, poll_idle_ms=2, rx_ring=ring)
            bus.poller = LinkPoller(bus._uart)  # type: ignore[arg-type, assignment]  # never a real select.poll()
            comm = UARTComm(bus, ROLE_INITIATOR, limits=transfer_limits(payload_size=48, timeout=timeout))
            assert comm._init_errno == expected, (timeout, ring)
            assert comm._min_rx_ring() == floor


def test_a_codec_that_failed_its_allocation_refuses_construction() -> None:
    # Every codec has a ready() to report a failed scratch allocation, and nothing read it.
    # A dead codec constructed cleanly, passed setup() and then failed every single write with
    # _ERR_UART_WRITE_FAILED - the link looking broken instead of the configuration being refused.
    dead = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS, rxbuf=1024, framing=FramingCOBS(-1))
    dead.poller = LinkPoller(dead._uart)  # type: ignore[arg-type, assignment]
    assert dead.framing.ready() is False
    comm = UARTComm(dead, ROLE_INITIATOR, limits=transfer_limits())
    assert comm._init_errno == code("E", "ALLOC")
    assert run(comm.setup()) is False
    live = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS, rxbuf=1024, framing=FramingCOBS(128))
    live.poller = LinkPoller(live._uart)  # type: ignore[arg-type, assignment]
    assert UARTComm(live, ROLE_INITIATOR, limits=transfer_limits())._init_errno == 0


def _const(name: str, path: str = _SRC) -> int:
    return src_int(path, name)  # an int const() of the source (tests/_src_const.py)


class _SleepRecorder:
    # Stands in for asyncio inside asy_uart_comm only: every sleep_ms() the module asks for is recorded,
    # then slept for at most cap_ms by the stand-in it replaced; restore() puts that one back.
    def __init__(self, cap_ms: int) -> None:
        self.cap_ms = cap_ms
        self.delays: list[int] = []
        self.callers: list[object] = []  # the task asking for each delay
        self._inner = asy_uart_comm.asyncio
        asy_uart_comm.asyncio = self  # type: ignore[assignment]

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)

    def restore(self) -> None:
        asy_uart_comm.asyncio = self._inner

    def sleep_ms(self, ms: int) -> "Awaitable[None]":
        check_sleep_ms(ms)
        self.delays.append(ms)
        self.callers.append(asyncio.current_task())
        return self._inner.sleep_ms(min(ms, self.cap_ms))


def _on_poll_rounds(test: "Callable[[], None]") -> "Callable[[], None]":
    # Runs a live exchange's reply budgets on the UART modules' own poll rounds (SPECIFICATION.md J.7): a host
    # stall no longer expires a budget the exchange itself never used up.
    def on_the_clock() -> None:
        with PollRoundClock():
            test()

    return on_the_clock


def _poll_bus(poll_ms: int) -> UART:
    driver = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=poll_ms, poll_idle_ms=poll_ms, rxbuf=2048)
    driver.poller = LinkPoller(driver._uart)  # type: ignore[arg-type, assignment]  # never a real select.poll()
    return driver


def test_the_four_link_limits_arrive_as_one_transfer_limits() -> None:
    # The two wire parameters and the two receive limits travel as one object, unpacked onto the
    # attributes every reader of the frame size, the deadlines and the cap already uses.
    comm = UARTComm(_poll_bus(POLL_WAIT_MS), ROLE_INITIATOR, limits=TransferLimits(16, 300, 32, 64))
    assert (comm._payload_size, comm._timeout, comm._chunk_bytes, comm._max_transfer_bytes) == (16, 300, 32, 64)
    assert comm._init_errno == 0
    default = UARTComm(_poll_bus(POLL_WAIT_MS), ROLE_INITIATOR)
    assert (default._payload_size, default._timeout) == (48, 1000)  # agreed out of band with the peer (J.6)
    assert default._chunk_bytes == DEFAULT_LIMITS.chunk_bytes


def test_the_default_limits_are_the_source_defaults_and_refuse_no_train() -> None:
    # The default cap is the largest train the default frame can declare, so no train the link
    # carried before the cap existed is refused at the defaults.
    default = DEFAULT_LIMITS
    assert default == TransferLimits(
        _const("_DEFAULT_PAYLOAD_SIZE"),
        _const("_DEFAULT_TIMEOUT_MS"),
        _const("_DEFAULT_CHUNK_BYTES"),
        _const("_DEFAULT_MAX_TRANSFER_BYTES"),
    )
    assert default.max_transfer_bytes == (_const("_CHUNKS_MAX") - 1) * default.payload_size


def test_chunk_bytes_outside_its_range_is_refused() -> None:
    # chunk_bytes below one byte or a cap below one frame's payload cannot carry a train; the wire
    # parameters are checked first, so a refused payload_size still reports its own code.
    assert _make_comm(chunk_bytes=0)._init_errno == code("E", "BAD_ARG")
    assert _make_comm(max_transfer_bytes=PAYLOAD_SIZE - 1)._init_errno == code("E", "BAD_ARG")
    assert _make_comm(max_transfer_bytes=PAYLOAD_SIZE)._init_errno == 0
    assert _make_comm(chunk_bytes=1)._init_errno == 0
    assert _make_comm(payload_size=0, chunk_bytes=0)._init_errno == code("E", "UART_PAYLOAD_SIZE")


def test_a_poll_rate_outside_one_to_nine_ms_is_refused() -> None:
    # J.6: a transaction polls at single-digit milliseconds; a two-digit poll_wait_ms spends most of
    # the reply budget between looks at the line, and zero would spin the loop.
    for bad in (0, 10):
        comm = UARTComm(_poll_bus(bad), ROLE_INITIATOR, limits=transfer_limits(timeout=TIMEOUT_MS))
        assert comm._init_errno == code("E", "UART_POLL_RATE"), bad
    for good in (1, 9):
        assert UARTComm(_poll_bus(good), ROLE_INITIATOR, limits=transfer_limits(timeout=TIMEOUT_MS))._init_errno == 0, good
    # A negative timeout is refused as a timeout, whatever the poll rate beside it.
    assert UARTComm(_poll_bus(0), ROLE_INITIATOR, limits=transfer_limits(timeout=-1))._init_errno == code("E", "UART_TIMEOUT_PARAM")


def test_the_timeout_ceiling_keeps_every_deadline_a_valid_tick_delay() -> None:
    # The drain bound, 6 x timeout, is the longest deadline derived from timeout, and the backoff
    # cap 5 x timeout; both must stay below ticks_diff()'s 2**29 ms horizon (Part F.1).
    ceiling = 89_478_485
    comm = _make_comm(timeout=ceiling)
    assert comm._init_errno == 0
    assert comm._resync_window_ms() * 4 < 2**29
    assert comm._backoff_max_ms < 2**29
    assert _make_comm(timeout=ceiling + 1)._init_errno == code("E", "UART_TIMEOUT_PARAM")


def test_a_codec_below_one_frame_is_refused() -> None:
    # A delimited codec sized below one whole frame drops every frame it is handed, so the link
    # looks dead while the configuration is what is wrong.
    frame = 5 + PAYLOAD_SIZE + CRC16().length()
    for size, expected in ((frame - 1, code("E", "UART_CODEC_SIZE")), (frame, 0)):
        bus = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS, rxbuf=1024, crc=CRC16(), framing=FramingCOBS(size))
        bus.poller = LinkPoller(bus._uart)  # type: ignore[arg-type, assignment]  # never a real select.poll()
        assert UARTComm(bus, ROLE_INITIATOR, limits=transfer_limits())._init_errno == expected, size


@_on_poll_rounds
def test_a_pair_on_exact_sized_codecs_completes_a_get_and_a_set() -> None:
    # A guard: a codec sized at exactly one frame is the lowest size construction takes, and both directions
    # carry whole frames through it, with no CRC and with CRC16.
    for crc in (None, CRC16):
        frame = 5 + PAYLOAD_SIZE + (crc().length() if crc else 0)
        DMA.reset_registry()  # each link's ring holds two of the twelve channels
        buses = []
        for port, pins in ((0, (0, 1)), (1, (8, 9))):
            bus = UART(port, tx_pin=pins[0], rx_pin=pins[1], poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS, rxbuf=1024, crc=crc() if crc else None, framing=FramingCOBS(frame))
            fake_of(bus).rx_rate = float("inf")  # bytes land at once, not on the fake clock
            bus.poller = LinkPoller(fake_of(bus), mask=select.POLLOUT)  # type: ignore[assignment]  # never a real select.poll()
            buses.append(bus)
        UARTLink(fake_of(buses[0]), fake_of(buses[1]))
        initiator = UARTComm(buses[0], ROLE_INITIATOR, limits=transfer_limits(), name="UART_A")
        responder = UARTComm(buses[1], ROLE_RESPONDER, limits=transfer_limits(), callbacks=ResponderCallbacks(echo_get(b"answer"), accept_set(), None), name="UART_B")
        assert (initiator._init_errno, responder._init_errno) == (0, 0)

        async def scenario(initiator: UARTComm = initiator, responder: UARTComm = responder) -> "tuple[bytes | None, bool, ListenResult]":
            assert await initiator.setup() and await responder.setup()
            listener = asyncio.create_task(responder.uart_listen())
            answer = copied_out(await initiator.uart_get(1))
            await listener
            listener = asyncio.create_task(responder.uart_listen())
            sent = await initiator.uart_set(2, bytes(range(3 * PAYLOAD_SIZE)))
            return answer, sent, await listener

        answer, sent, result = run(scenario())
        assert answer == b"answer", crc
        assert sent is True, crc
        assert copied_out(result.payload) == bytes(range(3 * PAYLOAD_SIZE)), crc


def test_every_public_method_is_gated_before_setup() -> None:
    # Operating on unallocated state must return the method's own sentinel, never raise.
    comm = _make_comm()
    assert run(comm.uart_set(1, b"a")) is False
    assert run(comm.uart_set_into(1, bytearray(2), 2)) is False
    assert run(comm.uart_set_stream(1, 4, lambda chunk, buf: 0)) is False
    assert run(comm.uart_get(1)) is None
    assert run(comm.uart_get_into(1, bytearray(4))) is None
    assert run(comm.uart_get_stream(1, lambda chunk, buf: True)) is None
    assert run(comm.uart_listen()) == ListenResult(None, None, None)


# C3 - logger injection, name, errno catalog


def test_logger_injection_uses_both_routes() -> None:
    own = _make_comm(name="UART_X")
    assert own.name == "UART_X"
    assert own.pr.name == own.name  # registration keys on one and the history on the other
    shared = _make_comm(logger=own.pr)
    assert shared.pr is own.pr  # the FRAMManager-style reach-through


def test_a_fram_backed_log_reads_back_through_a_second_logger() -> None:
    manager, chip = make_fram_manager()
    run(manager.setup())
    assert manager.initialized is True
    comm = _make_comm(name="UART_X", log=LogConfig(manager, 10, None))
    assert isinstance(comm.pr, PrintLogHistoryStore)
    assert run(comm.setup()) is True
    assert run(comm.uart_set(1, b"x")) is False  # nothing is on the line: a silent peer
    assert persisted(comm)[-1] == _e("UART_NO_ACK"), persisted(comm)
    rebooted, _ = make_fram_manager(chip=chip)  # a fresh manager over the same memory: a simulated reboot
    run(rebooted.setup())
    assert rebooted.initialized is True
    second = make_logger(LogConfig(rebooted, 10, None), "UART_X")
    run(second.setup())
    entry = run(second.get_log())["UART_X"]
    assert entry["ErrNum"][-1] == code("E", "UART_NO_ACK")
    assert entry["ErrType"][-1] == "E"


def test_get_error_counter_returns_the_shared_envelope() -> None:
    comm = _make_comm(name="UART_X")
    log = run(comm.get_error_counter())
    assert "UART_X" in log
    entry = log["UART_X"]
    assert "ErrCount" in entry
    assert "ErrNum" in entry
    assert "ErrType" in entry


def test_reset_clears_the_history_and_the_streak_state() -> None:
    # A reset the caller expects to be total must not leave the escalate-once state behind.
    comm = _make_comm(name="UART_X")
    run(comm._err(code("E", "UART_FRAME_INVALID"), "synthetic"))
    comm._valid_frames = 5
    comm._blind_resyncs = 2
    assert run(comm.get_error_counter())["UART_X"]["ErrCount"] > 0
    assert run(comm.reset_error_counter()) is True
    assert run(comm.get_error_counter())["UART_X"]["ErrCount"] == 0
    assert comm._blind_resyncs == 0


_DIAG_RESYNC_STREAK: int = src_int("src/asy_uart_comm.py", "_DIAG_RESYNC_STREAK")


def _noisy_resyncs(pair: Pair) -> None:
    # Resyncs that each drain a few bytes no frame validates from: the diagnostic's own input.
    async def scenario() -> None:
        async with pair.driver_a as device:
            for _ in range(_DIAG_RESYNC_STREAK):
                pair.fake_a.feed_rx(b"xyz")
                await pair.initiator._resync(device)

    run(scenario())


def test_reset_errors_keeps_the_valid_frame_count() -> None:
    # The valid-frame count is link evidence, not error history: a reset on a link that has worked
    # must not re-arm the unintelligible-link diagnostic; a fresh link still raises it (control).
    worked = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    worked.initiator._note_valid_frame()
    worked.initiator._blind_resyncs = 1
    assert run(worked.initiator.reset_error_counter()) is True
    assert worked.initiator._valid_frames == 1
    assert worked.initiator._blind_resyncs == 0
    _noisy_resyncs(worked)
    assert logged(worked.initiator) == (0, []), logged(worked.initiator)

    fresh = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    _noisy_resyncs(fresh)
    assert logged(fresh.initiator) == (1, [_e("UART_LINK_UNINTELLIGIBLE")]), logged(fresh.initiator)


def test_a_repeated_identical_fault_spends_one_slot_and_counts_every_time() -> None:
    # A link failing once a second must not bury every other module's entries under one repeated
    # code: the central newest-entry rule (C.7.1) keeps one slot while ErrCount counts each fault.
    comm = _make_comm(name="UART_X")
    for _ in range(21):
        run(comm._err(code("E", "UART_FRAME_INVALID"), "again"))
    assert persisted(comm) == [_e("UART_FRAME_INVALID")], persisted(comm)
    assert run(comm.get_error_counter())["UART_X"]["ErrCount"] == 21
    comm._note_valid_frame()  # the link recovers: nothing is logged for it
    assert run(comm.get_error_counter())["UART_X"]["ErrCount"] == 21
    run(comm._err(code("E", "UART_NO_ACK"), "a different fault"))
    assert persisted(comm) == [_e("UART_FRAME_INVALID"), _e("UART_NO_ACK")], persisted(comm)


def test_a_single_transient_fault_leaves_one_entry_not_a_pair() -> None:
    # A lone transient followed by a recovery costs one slot, never a matched pair.
    comm = _make_comm(name="UART_X")
    run(comm._err(code("E", "UART_FRAME_INVALID"), "one-off"))
    comm._note_valid_frame()
    assert run(comm.get_error_counter())["UART_X"]["ErrCount"] == 1


def test_the_valid_frame_count_saturates() -> None:
    # Read only for its zero test (the blind-resync diagnostic), so it stops at the shared cap rather
    # than growing without bound; one more validated frame leaves it there.
    comm = _make_comm(name="UART_X")
    comm._valid_frames = COUNTER_CAP
    comm._note_valid_frame()
    assert comm._valid_frames == COUNTER_CAP


@_on_poll_rounds
def test_the_blind_resync_streak_saturates() -> None:
    # Only the threshold test reads the streak, so it stops there; a further blind resync still
    # persists the diagnostic.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    comm = pair.initiator
    comm._blind_resyncs = _DIAG_RESYNC_STREAK

    async def blind_resync() -> None:
        async with pair.driver_a as device:
            pair.fake_a.feed_rx(b"\x01\x02\x03")  # bytes on the line, and no frame ever valid
            await comm._resync(device)

    run(blind_resync())
    assert comm._blind_resyncs == _DIAG_RESYNC_STREAK
    assert logged(comm) == (1, [_e("UART_LINK_UNINTELLIGIBLE")]), logged(comm)


@_on_poll_rounds
def test_bytes_a_failed_frame_read_dropped_count_toward_the_link_diagnostic() -> None:
    # A peer that only speaks when spoken to leaves nothing for the drain: its mismatched frames die
    # inside the failing read. The driver counts what that read dropped, and the resync reads the rise.
    pair = Pair(get_callback=echo_get(b""), set_callback=accept_set())
    pair.driver_a.discarded_bytes = 40  # dropped before setup: not this link's evidence
    assert run(pair.initiator.setup()) is True

    async def resyncs(dropped: int) -> None:
        async with pair.driver_a as device:
            for _ in range(_DIAG_RESYNC_STREAK):
                pair.driver_a.discarded_bytes += dropped
                await pair.initiator._resync(device)

    run(resyncs(0))
    assert logged(pair.initiator) == (0, []), logged(pair.initiator)
    run(resyncs(_FRAME - 1))  # each a frame cut short and dropped inside the read
    assert logged(pair.initiator) == (1, [_e("UART_LINK_UNINTELLIGIBLE")]), logged(pair.initiator)


def test_the_discard_count_is_read_across_its_wrap() -> None:
    # discarded_bytes is a masked sequence, so the rise is the modular difference, never a negative.
    comm = _make_comm()
    comm._discarded_seen = COUNTER_CAP - 3
    comm._uart.discarded_bytes = 5  # type: ignore[union-attr]  # 9 bytes later, across the wrap
    assert comm._take_discarded() == 9
    assert comm._take_discarded() == 0


def test_a_delimited_frame_of_the_wrong_length_counts_as_discarded() -> None:
    # A delimited codec hands back a frame that decoded cleanly but is not one frame long; the read
    # fails, and its bytes count toward the mismatch diagnostic like any other dropped frame (J.6).
    bus = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS, rxbuf=1024, framing=FramingCOBS(64))
    bus.poller = LinkPoller(bus._uart)  # type: ignore[arg-type, assignment]  # never a real select.poll()
    fake_of(bus).rx_rate = float("inf")  # fed bytes land at once, not on the fake clock
    comm = UARTComm(bus, ROLE_INITIATOR, limits=transfer_limits())
    assert run(comm.setup()) is True

    async def scenario() -> "tuple[bool, int]":
        short = bytearray(b"\x01\x02\x03\x04\x05")
        encoded = await FramingCOBS(64).encode_into(short, len(short))
        assert encoded is not None
        async with bus as device:
            fake_of(bus).feed_rx(bytes(encoded))
            got = await comm._read_frame(device, TIMEOUT_MS)
        return got, comm._take_discarded()

    got, dropped = run(scenario())
    assert got is False
    assert dropped >= 5


def test_a_repeatedly_declined_command_does_not_refill_the_history() -> None:
    # A declined command persists W56 each time; identical codes share one slot under the central rule
    # (C.7.1), whatever the id.
    def decline(cmd_id: int) -> "tuple[bool, None]":
        return False, None

    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=decline, set_callback=accept_set()))
    for _ in range(5):
        assert run(pair.with_listener(pair.initiator.uart_get(0x42))) is None
    assert persisted(pair.responder) == [_w("UART_CMD_DECLINED")], persisted(pair.responder)
    assert run(pair.responder.get_error_counter())[pair.responder.name]["ErrCount"] == 5
    assert run(pair.with_listener(pair.initiator.uart_get(0x43))) is None
    assert persisted(pair.responder) == [_w("UART_CMD_DECLINED")], persisted(pair.responder)
    assert run(pair.responder.get_error_counter())[pair.responder.name]["ErrCount"] == 6


# C4 - frame buffers and scratch allocation


def test_tx_and_rx_buffers_are_separate() -> None:
    # One shared buffer means a received frame overwrites the frame being acknowledged.
    comm = _make_comm()
    tx = comm._tx.get_buf()
    rx = comm._rx.get_buf()
    assert tx is not None
    assert rx is not None
    assert tx is not rx
    tx[0] = 0x11
    rx[0] = 0x22
    assert tx[0] == 0x11


def test_a_failed_buffer_allocation_degrades_every_entry_point() -> None:
    # RegionBuffer returns None rather than raising, and every consumer's first act is to
    # check for it.
    comm = _make_comm()
    run(comm.setup())
    comm._tx._buf = None
    comm._rx._buf = None
    assert run(comm.uart_set(1, b"x")) is False
    assert run(comm.uart_get(1)) is None


def test_a_partially_failed_allocation_refuses_construction_outright() -> None:
    # _allocate() guards the three scratch buffers as one group, so a heap exhausted after the two
    # frame buffers returns zero-length ones. Checking only the TX frame let that object open the
    # gate: padding then shrank the TX buffer and the id write raised out of a never-raise module.
    real_allocate = UARTComm._allocate

    def starved(self: UARTComm) -> "tuple[RegionBuffer, RegionBuffer, bytearray, bytearray, bytearray]":
        tx, rx, _ack, _zero, _cmd = real_allocate(self)
        return tx, rx, bytearray(0), bytearray(0), bytearray(0)

    UARTComm._allocate = starved  # type: ignore[method-assign]
    try:
        comm = _make_comm()
    finally:
        UARTComm._allocate = real_allocate  # type: ignore[method-assign]
    assert comm._init_errno == code("E", "ALLOC")
    assert run(comm.setup()) is False, "the gate must stay shut, so nothing reaches the short buffers"
    assert run(comm.uart_set(1, b"x")) is False


def test_padding_is_zero_filled_from_the_preallocated_buffer() -> None:
    # Leaving the remainder unwritten transmits the previous frame's payload remnants - a
    # real data leak between unrelated messages.
    comm = _make_comm()
    assert comm._prepare_tx(1, _CMD_SET, 2, 2, b"\xaa" * PAYLOAD_SIZE, PAYLOAD_SIZE) is True
    assert comm._prepare_tx(2, _CMD_SET, 2, 2, b"\xbb", 1) is True
    buf = comm._tx.get_buf()
    assert buf is not None
    assert buf[_PAYLOAD] == 0xBB
    assert bytes(buf[_PAYLOAD + 1 : _PAYLOAD + PAYLOAD_SIZE]) == bytes(PAYLOAD_SIZE - 1)


def test_payload_size_is_immutable_after_construction() -> None:
    comm = _make_comm()
    assert not hasattr(comm, "set_payload_size")  # no setter exists


# C5/C6 - lifecycle, starters, listen loop


def test_starter_lists_match_the_role() -> None:
    # An initiator exposing a listen task would mean both ends initiate, and the protocol
    # has no arbitration for that.
    initiator = _make_comm(role=ROLE_INITIATOR)
    responder = _make_comm(role=ROLE_RESPONDER, get_callback=echo_get(b""), set_callback=accept_set())
    assert initiator.get_task_starters() == []
    assert responder.get_task_starters() == [responder.start_asy_listen]
    assert _make_comm(role="watcher").get_task_starters() == []  # a refused role is never a responder
    assert initiator.get_timer_starters() == []
    assert responder.get_timer_starters() == []  # no machine.Timer anywhere


def test_the_module_constructs_no_timer_at_all() -> None:
    # E3's whole point: a soft one-shot Timer callback can be silently dropped, and the flag it
    # would have set is then never set - the legacy module's permanent hang. Asserted against the
    # source because "there is no Timer" is a structural property, not an observable behaviour.
    with open(_SRC) as handle:
        code = [line.split("#")[0] for line in handle.read().split("\n")]
    assert not any("Timer(" in line or "machine" in line for line in code)


def test_setup_drains_a_partial_frame_left_over_from_before() -> None:
    # A peer mid-train, or one that outlived this side's reset, leaves bytes in the driver's
    # rxbuf. A boot-time drain is not a fault and must not be counted.
    pair = Pair(get_callback=echo_get(b"ok"), set_callback=accept_set())
    pair.fake_b.feed_rx(b"\x01\x02\x03")  # a partial frame, as if the peer was mid-transmission
    assert run(pair.responder.setup()) is True
    assert pair.fake_b.rx_queue == bytearray()
    # Not counted: an entry here would land in the FRAM history on every boot of a live link,
    # indistinguishable from a real fault - which is the one diagnostic a reboot does not erase.
    assert run(pair.responder.get_error_counter())["UART_B"]["ErrCount"] == 0


def test_a_ring_refused_at_setup_names_its_cause() -> None:
    # The driver says why it could not build the ring; setup() keeps the one code and puts the cause in
    # its message, so "no bus" and a refused DMA channel no longer read alike.
    comm = _make_comm()
    comm._uart.rx_ring = 100  # type: ignore[union-attr]  # not a power of two: the ring cannot wrap
    comm.pr.set_level(1)
    with record_prints() as recorder:
        assert run(comm.setup()) is False
    assert persisted(comm) == [_e("UART_NO_BUS")], persisted(comm)
    assert "ring size" in recorder.text(), recorder.text()


def test_a_responder_without_callbacks_is_refused_at_construction() -> None:
    # Every GET and SET would be unanswerable, discovered only when the peer first asks.
    assert _make_comm(role=ROLE_RESPONDER)._init_errno != 0
    assert _make_comm(role=ROLE_RESPONDER, get_callback=echo_get(b""))._init_errno != 0


def test_the_listen_loop_backs_off_on_a_dead_link_and_resets_after_success() -> None:
    # A zero-delay retry is asy_captive_dns.py's measured recovery storm; a backoff that
    # never resets leaves a recovered link throttled at the cap forever.
    comm = _make_comm(role=ROLE_RESPONDER, get_callback=echo_get(b""), set_callback=accept_set())
    assert comm._backoff_initial_ms == TIMEOUT_MS // 2
    assert comm._backoff_max_ms == TIMEOUT_MS * 5
    assert comm._backoff_max_ms > comm._backoff_initial_ms


def test_the_listen_loop_survives_a_raising_callback() -> None:
    # uart_listen() is contracted never to raise, but a contract is not an enforcement.
    def explode(cmd_id: int) -> "tuple[bool, bytes]":
        raise ValueError("callback blew up")

    pair = Pair(get_callback=explode, set_callback=accept_set())
    assert run(pair.setup()) is True

    async def scenario() -> bool:
        loop = asyncio.create_task(pair.responder._listen_loop())
        got = await pair.initiator.uart_get(7)
        await asyncio.sleep_ms(_LOOP_SURVIVAL_WAIT_MS)
        alive = not loop.done()
        loop.cancel()
        return alive and got is None

    assert run(scenario()) is True


# ---------------------------------------------------------------------------
# Frame layer
# ---------------------------------------------------------------------------


@_on_poll_rounds
def test_a_declined_get_does_not_back_off_the_next_answer() -> None:
    # After a validated command - answered, declined or aborted - the responder listens again at once,
    # so its backoff never outlasts the initiator's own recovery before it retries (J.5).
    def get_cb(cmd_id: int) -> "tuple[bool, bytes]":
        return cmd_id == 1, b"answer"

    pair = run(build_pair(get_callback=get_cb, set_callback=accept_set()))
    recorder = _SleepRecorder(_FLOOD_STEP_MS)
    initial = pair.responder._backoff_initial_ms
    listener: list[object] = []

    async def scenario() -> "tuple[list[PieceBuffer | None], PieceBuffer | None]":
        task = pair.responder.start_asy_listen()
        listener.append(task)
        try:
            declined: list[PieceBuffer | None] = []
            while len(declined) < 4:  # no await inside a comprehension on MicroPython
                declined.append(await pair.initiator.uart_get(9))
            return declined, await pair.initiator.uart_get(1)
        finally:
            task.cancel()

    try:
        declined, answer = run(scenario())
    finally:
        recorder.restore()
    assert declined == [None, None, None, None]
    assert copied_out(answer) == b"answer"
    # The listener's own sleeps: the initiator waits out each resync's hold-off in one sleep of its own.
    assert [d for n, d in enumerate(recorder.delays) if recorder.callers[n] is listener[0] and d >= initial] == [], recorder.delays


def _second_set_while_the_fram_bus_is_held(set_cb: "CommCallback") -> "tuple[bool, bool]":
    # Two SETs, ids 1 and 2, while another FRAM user holds the bus the responder's log writes need (an SGP40 backup held
    # it up to 5.8 s on the bench, 2026-11-07); the hold ends only once the second SET has its answer.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=set_cb))
    manager, _chip = make_fram_manager()
    run(manager.setup())
    pair.responder.pr = make_logger(LogConfig(manager, 10, None), pair.responder.name)
    run(pair.responder.pr.setup())

    async def scenario() -> "tuple[bool, bool]":
        held, released = asyncio.Event(), asyncio.Event()

        async def hold_the_bus() -> None:
            held.set()
            await released.wait()

        holder = asyncio.create_task(hold_the_bus())
        await held.wait()
        listener = pair.responder.start_asy_listen()
        try:
            return await pair.initiator.uart_set(1, b"x"), await pair.initiator.uart_set(2, b"y")
        finally:
            released.set()
            await holder
            listener.cancel()

    return run(scenario())


def test_a_declined_set_resyncs_without_waiting_on_its_fram_log_write() -> None:
    # The resync runs at once, so the initiator's next SET, one quiet window after its own recovery, is received, not drained.
    def set_cb(cmd_id: int) -> "tuple[bool, None]":
        return cmd_id == 2, None

    outcome = _second_set_while_the_fram_bus_is_held(set_cb)
    assert outcome == (False, True), outcome


def test_a_fault_resyncs_without_waiting_on_its_fram_log_write() -> None:
    # The same through _fault(): an unusable callback result is a CALLBACK fault.
    def set_cb(cmd_id: int) -> "tuple[bool, None] | None":
        return (True, None) if cmd_id == 2 else None

    outcome = _second_set_while_the_fram_bus_is_held(set_cb)
    assert outcome == (False, True), outcome


@_on_poll_rounds
def test_a_dead_link_still_doubles_its_backoff() -> None:
    # A listen that returns no command kind - noise that never validates - backs off, doubling to its cap.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    recorder = _SleepRecorder(_FLOOD_STEP_MS)
    responder = pair.responder

    async def scenario() -> None:
        task = responder.start_asy_listen()
        fed = 0
        try:
            while len(recorder.delays) < 5:
                parked = responder._busy and not responder._in_resync and not pair.fake_b.rx_queue
                if parked and fed == len(recorder.delays):
                    pair.fake_b.feed_rx(b"\xff" * _FRAME)  # one frame-sized burst of noise per listen round
                    fed += 1
                await asyncio.sleep_ms(_FLOOD_STEP_MS)
        finally:
            task.cancel()

    try:
        run(scenario())
    finally:
        recorder.restore()
    initial = responder._backoff_initial_ms
    assert recorder.delays == [initial, initial * 2, initial * 4, initial * 8, responder._backoff_max_ms], recorder.delays


def test_the_backoff_stays_a_valid_tick_delay_at_the_timeout_ceiling() -> None:
    # At the largest timeout construction accepts, the doubling backoff still never asks sleep_ms()
    # for a delay outside ticks_add()'s 2**29 ms range (Part F.1).
    comm = _make_comm(role=ROLE_RESPONDER, timeout=89_478_485, get_callback=echo_get(b""), set_callback=accept_set())
    assert run(comm.setup()) is True
    recorder = _SleepRecorder(0)

    async def no_command() -> ListenResult:
        return ListenResult(None, None, None)

    async def scenario() -> None:
        task = comm.start_asy_listen()
        while len(recorder.delays) < 8:
            await asyncio.sleep_ms(_RECORDER_POLL_MS)
        task.cancel()

    comm.uart_listen = no_command  # type: ignore[assignment, method-assign]
    try:
        run(scenario())
    finally:
        recorder.restore()
    expected = [min(comm._backoff_initial_ms * 2**i, comm._backoff_max_ms) for i in range(8)]
    assert recorder.delays[:8] == expected, recorder.delays
    assert expected[-1] == comm._backoff_max_ms
    assert all(d < 2**29 for d in recorder.delays)


def test_header_fields_land_at_their_documented_offsets() -> None:
    comm = _make_comm()
    assert comm._prepare_tx(0x2A, _CMD_SET, 3, 2, b"\x01\x02", 2) is True
    buf = comm._tx.get_buf()
    assert buf is not None
    assert buf[_UID] == 0x2A
    assert buf[_CMD] == _CMD_SET
    assert buf[_SIZE] == 2
    assert buf[_CHUNKS] == 3
    assert buf[_CUR] == 2
    assert bytes(buf[_PAYLOAD : _PAYLOAD + 2]) == b"\x01\x02"


def test_out_of_range_header_fields_are_rejected_not_truncated() -> None:
    # struct.pack() truncates silently on this platform, so an out-of-range CHUNKS would
    # become a plausible wrong value instead of an error.
    comm = _make_comm()
    assert comm._prepare_tx(0xFF, _CMD_SET, 2, 1, b"\x01", 1) is False  # UID 0xFF is never emitted
    assert comm._prepare_tx(1, 0x03, 2, 1, b"\x01", 1) is False  # not a real command
    assert comm._prepare_tx(1, _CMD_SET, 256, 1, b"\x01", 1) is False
    assert comm._prepare_tx(1, _CMD_SET, 2, 3, b"\x01", 1) is False  # cur_chunk beyond chunks


def test_a_payload_longer_than_the_region_is_rejected() -> None:
    comm = _make_comm()
    assert comm._prepare_tx(1, _CMD_SET, 2, 2, b"x" * (PAYLOAD_SIZE + 1), PAYLOAD_SIZE + 1) is False


def test_size_always_matches_the_bytes_actually_copied() -> None:
    # A SIZE passed independently of the copy lets the peer read padding as payload.
    comm = _make_comm()
    assert comm._prepare_tx(1, _CMD_SET, 2, 2, b"\x01\x02", 4) is False  # claims more than it has


def test_the_uid_cycle_covers_every_legal_value_and_never_0xff() -> None:
    # The 0xFE -> 0 wrap is a deliberate off-by-one barrier and keeps the UID space exactly
    # as large as the longest train, so no UID repeats inside one transfer.
    seen = []
    uid = 0
    for _ in range(255):
        seen.append(uid)
        uid = _next_uid(uid)
    assert uid == 0  # wrapped exactly once
    assert sorted(seen) == list(range(255))
    assert 0xFF not in seen


def test_the_next_uid_prediction_is_correct_at_the_wrap_boundary() -> None:
    # A bare +1 mispredicts precisely here, once every 255 frames.
    assert _next_uid(0xFD) == 0xFE
    assert _next_uid(0xFE) == 0


def build_frame(uid: int = 1, cmd: int = _CMD_SET, size: int = 1, chunks: int = 2, cur: int = 1, payload: bytes = b"\x07") -> bytearray:
    frame = bytearray(_FRAME)
    frame[_UID] = uid
    frame[_CMD] = cmd
    frame[_SIZE] = size
    frame[_CHUNKS] = chunks
    frame[_CUR] = cur
    frame[_PAYLOAD : _PAYLOAD + len(payload)] = payload
    return frame


def test_validation_accepts_every_legal_frame_shape() -> None:
    comm = _make_comm()
    assert comm._validate(build_frame(), _CMD_SET, 1, None, None) == 0
    assert comm._validate(build_frame(cmd=_CMD_GET, chunks=1), _CMD_GET, 1, None, None) == 0
    assert comm._validate(build_frame(cmd=_CMD_ACK, size=0, chunks=1, cur=1), _CMD_ACK, 1, 1, 1) == 0
    full = build_frame(size=PAYLOAD_SIZE, chunks=3, cur=2, uid=2)
    assert comm._validate(full, _CMD_SET, 2, 3, 2) == 0


def test_a_multi_bit_command_is_rejected_rather_than_falling_through() -> None:
    # Today's bitmask test lets 0x03 and 0x06 pass validation and then match no dispatch
    # branch, so a malformed frame is silently mishandled instead of rejected.
    comm = _make_comm()
    for bad in (0x03, 0x06, 0x00, 0x07):
        assert comm._validate(build_frame(cmd=bad), _CMD_SET, 1, None, None) != 0


def test_an_undefined_command_is_distinguished_from_a_valid_but_unexpected_one() -> None:
    # The exact-match membership test separates "not a command at all" from "a command, but not the
    # one due here" - only the second is the peer's contract violation, which gets its own
    # errno. A bitmask collapses the two, since 0x06 shares bits with both GET and SET.
    comm = _make_comm()
    undefined = comm._validate(build_frame(cmd=0x06), _CMD_ACK, 1, 1, 1)
    wrong_kind = comm._validate(build_frame(cmd=_CMD_SET), _CMD_ACK, 1, 1, 1)
    assert undefined != 0
    assert wrong_kind != 0
    assert undefined != wrong_kind, "an undefined command and a wrong-kind one must log differently"


def test_a_changed_chunks_total_is_rejected() -> None:
    # Otherwise a peer truncates a transfer mid-train by re-declaring the total, and the
    # receiver reports success on partial data.
    comm = _make_comm()
    assert comm._validate(build_frame(size=PAYLOAD_SIZE, chunks=2, cur=2, uid=2), _CMD_SET, 2, 3, 2) != 0


def test_a_stale_data_chunk_is_rejected_by_its_uid() -> None:
    # Invisible before - only ACKs were UID-checked.
    comm = _make_comm()
    assert comm._validate(build_frame(size=PAYLOAD_SIZE, chunks=3, cur=2, uid=9), _CMD_SET, 2, 3, 2) != 0


def test_a_first_chunk_with_the_wrong_size_is_rejected() -> None:
    # Else the command id is silently read from a padding byte, usually 0.
    comm = _make_comm()
    assert comm._validate(build_frame(size=0), _CMD_SET, 1, None, None) != 0
    assert comm._validate(build_frame(size=2), _CMD_SET, 1, None, None) != 0


def test_a_short_middle_chunk_is_rejected() -> None:
    # The payload is silently corrupted, and the length still adds up if a later chunk
    # compensates.
    comm = _make_comm()
    assert comm._validate(build_frame(size=PAYLOAD_SIZE - 1, chunks=4, cur=2, uid=2), _CMD_SET, 2, 4, 2) != 0


def test_an_empty_chunk_is_legal_only_as_a_two_chunk_trains_last() -> None:
    # An empty middle chunk must not be misread as a genuinely empty payload.
    comm = _make_comm()
    assert comm._validate(build_frame(size=0, chunks=2, cur=2, uid=2), _CMD_SET, 2, 2, 2) == 0
    assert comm._validate(build_frame(size=0, chunks=3, cur=3, uid=3), _CMD_SET, 3, 3, 3) != 0


def test_a_set_declaring_a_single_chunk_is_rejected() -> None:
    # No data chunk exists to acknowledge, and a conforming sender floors at 2.
    comm = _make_comm()
    assert comm._validate(build_frame(chunks=1, cur=1), _CMD_SET, 1, None, None) != 0


def test_a_zero_chunk_train_is_rejected() -> None:
    comm = _make_comm()
    assert comm._validate(build_frame(chunks=0, cur=1), _CMD_SET, 1, None, None) != 0


def test_a_get_declaring_any_chunk_count_but_one_is_refused() -> None:
    # J.4 defines a GET as a one-chunk train; a GET declaring more chunks was answered as though it
    # were one. Refused like any invalid frame, so no ACK is emitted for it.
    comm = _make_comm()
    assert comm._validate(build_frame(cmd=_CMD_GET, chunks=1), _CMD_GET, 1, None, None) == 0
    for chunks in (0, 2, 3, 255):
        assert comm._validate(build_frame(cmd=_CMD_GET, chunks=chunks), _CMD_GET, 1, None, None) == code("E", "UART_FRAME_INVALID"), chunks


def test_a_malformed_ack_is_rejected() -> None:
    # A malformed ACK accepted as valid confirmation is worse than no ACK at all.
    comm = _make_comm()
    assert comm._validate(build_frame(cmd=_CMD_ACK, size=1, chunks=1, cur=1), _CMD_ACK, 1, 1, 1) != 0
    assert comm._validate(build_frame(cmd=_CMD_ACK, size=0, chunks=2, cur=1), _CMD_ACK, 1, 1, 1) != 0
    assert comm._validate(build_frame(cmd=_CMD_ACK, size=0, chunks=1, cur=1, uid=9), _CMD_ACK, 1, 1, 1) != 0


def test_a_frame_of_the_wrong_kind_is_rejected_at_each_read_site() -> None:
    # A data frame where an ACK is due, or a GET arriving at an initiator, is the
    # peer's violation and must be visible as such.
    comm = _make_comm()
    assert comm._validate(build_frame(cmd=_CMD_SET), _CMD_ACK, 1, 1, 1) != 0
    assert comm._validate(build_frame(cmd=_CMD_GET, chunks=1), _CMD_ACK, 1, 1, 1) != 0
    assert comm._validate(build_frame(cmd=_CMD_ACK, size=0, chunks=1), _CMD_SET, 1, None, None) != 0


def test_validation_never_raises_on_a_short_or_missing_buffer() -> None:
    # An exception escaping a module contracted never to raise.
    comm = _make_comm()
    assert comm._validate(None, _CMD_SET, 1, None, None) != 0
    assert comm._validate(bytearray(2), _CMD_SET, 1, None, None) != 0
    assert comm._validate(bytearray(0), _CMD_SET, 1, None, None) != 0


def test_a_received_uid_of_0xff_is_rejected() -> None:
    # Out of contract - a conforming peer never sends it.
    comm = _make_comm()
    assert comm._validate(build_frame(uid=0xFF), _CMD_SET, 1, None, None) != 0


def test_the_ack_frame_is_byte_exact() -> None:
    # D5: the protocol's only positive signal, so its shape is asserted rather than assumed.
    pair = Pair(get_callback=echo_get(b""), set_callback=accept_set())
    assert run(pair.setup()) is True

    async def scenario() -> None:
        async with pair.driver_b as device:
            await pair.responder._send_ack(device, 0x42)

    run(scenario())
    pair.link.settle()
    ack = pair.wire_from_responder()
    assert len(ack) == _FRAME
    assert ack[_UID] == 0x42
    assert ack[_CMD] == _CMD_ACK
    assert ack[_SIZE] == 0
    assert ack[_CHUNKS] == 1
    assert ack[_CUR] == 1
    assert bytes(ack[_PAYLOAD:]) == bytes(PAYLOAD_SIZE)


def test_an_ack_is_sent_even_while_the_write_hold_off_is_active() -> None:
    # If the hold-off gated ACKs too, both sides would back off simultaneously and the
    # link would stall with neither at fault.
    pair = Pair(get_callback=echo_get(b""), set_callback=accept_set())
    assert run(pair.setup()) is True
    pair.responder._hold_off_writes()

    async def scenario() -> bool:
        async with pair.driver_b as device:
            return await pair.responder._send_ack(device, 0x07)

    assert run(scenario()) is True
    pair.link.settle()
    assert len(pair.wire_from_responder()) == _FRAME


# ---------------------------------------------------------------------------
# Exchange layer
# ---------------------------------------------------------------------------


@_on_poll_rounds
def test_a_clean_write_round_trip_is_acknowledged() -> None:
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_set(3, b"hi"))) is True


@_on_poll_rounds
def test_a_stall_the_test_declares_is_not_a_failure() -> None:
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_set(3, b"hi"), rounds=2, listener_may_stall=True)) is True


def test_a_missing_ack_bounds_the_wait_and_resyncs() -> None:
    # Without the bound the sender waits forever; with it, the failure is reported and both
    # sides quiesce so the next transfer starts on a clean frame boundary.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    pair.link.direction_from(pair.fake_b).silent = True  # the responder's ACKs never arrive
    assert run(pair.with_listener(pair.initiator.uart_set(3, b"hi"))) is False
    assert pair.initiator._holdoff_active is True  # the hold-off that follows a resync


@_on_poll_rounds
def test_a_write_that_never_reaches_the_peer_fails_the_same_way() -> None:
    # Indistinguishable from a lost ACK at this layer, and the distinction is not invented.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    pair.link.direction_from(pair.fake_a).silent = True
    assert run(pair.with_listener(pair.initiator.uart_set(3, b"hi"), listener_may_stall=True)) is False


def test_a_stale_ack_uid_is_rejected() -> None:
    # The UID space is exactly as large as the longest train, so no UID repeats inside one
    # transfer and a stale ACK can never be mistaken for the current one.
    comm = _make_comm()
    ack = build_frame(cmd=_CMD_ACK, size=0, chunks=1, cur=1, uid=5)
    assert comm._validate(ack, _CMD_ACK, 1, 1, 5) == 0
    assert comm._validate(ack, _CMD_ACK, 1, 1, 6) != 0


@_on_poll_rounds
def test_a_lost_final_ack_reports_failure_while_the_receiver_reports_success() -> None:
    # J.9: the two-generals case, folded into failure (owner, 2026-09-11, `b131169`). There is no
    # retransmission to hang a third state on and a caller could not act differently anyway.
    def remember(cmd_id: int) -> "tuple[bool, int | None]":
        return True, None

    pair = Pair(get_callback=echo_get(b""), set_callback=remember)
    assert run(pair.setup()) is True
    # b"abc" is a two-chunk train, so the responder emits exactly two ACKs: one for the command
    # header and the deferred final one. Cutting the direction after the first is deterministic -
    # a watcher task racing the wire log would not be.
    pair.link.direction_from(pair.fake_b).truncate_after = _FRAME

    async def scenario() -> "tuple[bool, ListenResult]":
        listener = asyncio.create_task(pair.responder.uart_listen())
        sent = await pair.initiator.uart_set(3, b"abc")
        return sent, await listener

    sent, result = run(scenario())
    assert sent is False  # the sender cannot know, so it reports failure
    assert result.cmd_id == 3  # the receiver genuinely has the data
    assert copied_out(result.payload) == b"abc"


def test_the_write_hold_off_uses_a_deadline_and_expires() -> None:
    # E3: a deadline cannot be dropped the way a soft one-shot Timer callback can.
    comm = _make_comm()
    run(comm.setup())
    # Sampled into locals and asserted together: asserting the same attribute's identity twice in
    # sequence narrows it to a literal and makes the rest of the test statically unreachable.
    before = comm._holdoff_active
    comm._hold_off_writes()
    during = comm._holdoff_active
    run(comm._await_write_gate())
    after = comm._holdoff_active
    assert (before, during, after) == (False, True, False)  # expired by time, not by a callback


def test_the_hold_off_window_derives_from_timeout() -> None:
    # Changelog A4: both constants are 1.5 x timeout and neither is hardcoded, because a peer
    # draining for less transmits into the other's drain window.
    assert _make_comm(timeout=100)._resync_window_ms() == 150
    assert _make_comm(timeout=400)._resync_window_ms() == 600


def _gate_sleeps(comm: UARTComm, clock: Ticks30Time, idle_ms: int) -> "tuple[list[int], bool]":
    # Arms the hold-off on the fake clock, lets idle_ms pass, then runs the gate: its sleeps (each advancing the clock) and
    # whether the hold-off is still active after it.
    slept: list[int] = []

    class _Asyncio:  # the gate's one asyncio name
        @staticmethod
        async def sleep_ms(ms: int) -> None:
            slept.append(ms)
            clock.advance(ms)
            await asyncio.sleep_ms(0)

    asy_uart_comm.time = clock  # type: ignore[assignment]
    asy_uart_comm.asyncio = _Asyncio()  # type: ignore[assignment]
    try:
        comm._hold_off_writes()
        clock.advance(idle_ms)
        run(comm._await_write_gate())
    finally:
        asy_uart_comm.time, asy_uart_comm.asyncio = time, asyncio
    return slept, comm._holdoff_active


def test_the_hold_off_deadline_survives_the_ticks_rollover() -> None:
    # Armed 5 ms before rp2's 2**30 ms wrap, the deadline lands past it and the gate waits the whole window: a raw
    # subtraction misreads exactly this, once per uptime period.
    comm = _make_comm()
    window = comm._resync_window_ms()
    clock = Ticks30Time(TICKS_PERIOD - 5)
    assert _gate_sleeps(comm, clock, 0) == ([window], False)
    assert clock.now > TICKS_PERIOD


def test_a_hold_off_aged_past_the_tick_horizon_expires() -> None:
    # Idle for more than 2**29 ms, the stored deadline reads as days ahead; one more than a window
    # away cannot be a deadline this side set, so it has expired.
    assert _gate_sleeps(_make_comm(), Ticks30Time(1000), 2**29 + 1000) == ([], False)


def test_the_aliased_band_holds_at_most_one_window() -> None:
    # A guard: in the last window of the 2**30 period the aged deadline reads as one inside the window,
    # so it holds, but never longer than the one window a normal hold-off costs.
    comm = _make_comm()
    window = comm._resync_window_ms()
    assert _gate_sleeps(comm, Ticks30Time(1000), TICKS_PERIOD + window // 2) == ([window - window // 2], False)


def test_an_unaged_hold_off_waits_its_deadline_once() -> None:
    # The gate sleeps until its deadline in one wait, never in steps that would wake it every few ms of the window.
    comm = _make_comm()
    assert _gate_sleeps(comm, Ticks30Time(1000), 0) == ([comm._resync_window_ms()], False)


@_on_poll_rounds
def test_listening_clears_the_hold_off() -> None:
    # If the peer is requesting something it is definitely up again - the one documented
    # reset besides the deadline itself.
    pair = run(build_pair(get_callback=echo_get(b"v"), set_callback=accept_set()))
    pair.responder._hold_off_writes()
    assert run(pair.with_listener(pair.initiator.uart_get(9))) is not None
    assert pair.responder._holdoff_active is False


@_on_poll_rounds
def test_a_frame_read_failing_on_a_receive_error_fails_under_its_own_code_alone() -> None:
    # The overrun fails the frame like any lost frame: one entry, the frame's own code; the driver counts the overrun.
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set()))
    pair.fake_a.plant_rx_error(0x08)  # UARTRSR OE: the ACK this side waits for is lost to an overrun
    assert run(pair.initiator.uart_set(1, b"x")) is False
    assert persisted(pair.initiator) == [_e("UART_NO_ACK")], persisted(pair.initiator)
    assert pair.driver_a.rx_overruns == 1


@_on_poll_rounds
def test_a_get_left_unanswered_keeps_its_silent_message() -> None:
    # The GET's ACK arrives and its answer never does: the reply wait names a silence, never a dropped frame (J.6).
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set(), debug=ERROR_LEVEL))
    pair.link.direction_from(pair.fake_b).truncate_after = _FRAME  # the GET's ACK only
    with record_prints() as recorder:
        assert run(pair.with_listener(pair.initiator.uart_get(1))) is None
    assert persisted(pair.initiator)[:1] == [_e("TIMEOUT")], persisted(pair.initiator)
    assert "UART_A UART error: no answer to GET 1" in recorder.text(), recorder.text()
    assert "answer read dropped" not in recorder.text(), recorder.text()


@_on_poll_rounds
def test_a_listen_cleared_before_any_frame_keeps_its_silent_message() -> None:
    # A cancelled listen read no frame reached: its history entry reads as a silence, never as a dropped frame (J.6).
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set(), debug=ERROR_LEVEL))

    async def scenario() -> None:
        listener = asyncio.create_task(pair.responder.uart_listen())
        await asyncio.sleep_ms(_LISTENER_PARK_MS)  # let it park in the unbounded read
        await pair.responder.clear()
        await listener

    with record_prints() as recorder:
        run(scenario())
    assert persisted(pair.responder)[:1] == [_e("TIMEOUT")], persisted(pair.responder)
    assert "UART_B UART error: listen read failed or was cancelled" in recorder.text(), recorder.text()
    assert "listen read dropped" not in recorder.text(), recorder.text()


def test_the_drain_ends_once_the_line_is_quiet() -> None:
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    pair.fake_a.feed_rx(b"garbage bytes")

    async def scenario() -> int:
        async with pair.driver_a as device:
            return await pair.initiator._drain(device)

    assert run(scenario()) == len(b"garbage bytes")


def test_the_drain_is_bounded_against_a_peer_that_never_stops() -> None:
    # The legacy module's unbounded `while True` never sees quiet against a stuck sender.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))

    async def flood() -> None:
        while True:
            pair.fake_a.feed_rx(b"\xff" * 32)
            await asyncio.sleep_ms(_FLOOD_STEP_MS)

    async def scenario() -> bool:
        flooder = asyncio.create_task(flood())
        try:
            async with pair.driver_a as device:
                await pair.initiator._drain(device)
        finally:
            flooder.cancel()
        return True

    assert run(scenario()) is True  # terminates at the bound instead of looping forever


def test_a_drain_that_hits_its_bound_persists_the_drain_warning() -> None:
    # W54 separates a babbling or misconfigured peer from ordinary line noise; a quiet resync only prints.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))

    async def flood() -> None:
        while True:
            pair.fake_a.feed_rx(b"\xff" * 32)
            await asyncio.sleep_ms(_FLOOD_STEP_MS)

    async def scenario() -> bool:
        flooder = asyncio.create_task(flood())
        try:
            async with pair.driver_a as device:
                await pair.initiator._resync(device)
        finally:
            flooder.cancel()
        return True

    assert run(scenario()) is True
    assert persisted(pair.initiator) == [_w("UART_DRAIN_BOUND")], persisted(pair.initiator)


def test_a_quiet_resync_persists_nothing() -> None:
    # The other side of the choice above: a routine resync is a console line only.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))

    async def scenario() -> None:
        async with pair.driver_a as device:
            await pair.initiator._resync(device)

    run(scenario())
    assert persisted(pair.initiator) == [], persisted(pair.initiator)
    assert pair.initiator._holdoff_active is True  # the resync itself still ran


def test_a_routine_resync_prints_the_bytes_it_drained() -> None:
    # A frame the drain swallowed shows on the console without a trace image.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set(), debug=ERROR_LEVEL))
    pair.fake_a.feed_rx(b"xyz")

    async def scenario() -> None:
        async with pair.driver_a as device:
            await pair.initiator._resync(device)

    with record_prints(pair.initiator.pr) as rec:
        run(scenario())
    assert rec.lines == [("UART_A", "Resyncing the link, drained", 3, "bytes")], rec.lines


def test_one_fault_on_a_quiet_line_adds_one_entry() -> None:
    # The fault persists its errno; the resync it performs prints only.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    pair.link.direction_from(pair.fake_b).silent = True
    assert run(pair.initiator.uart_set(1, b"x")) is False
    assert persisted(pair.initiator) == [_e("UART_NO_ACK")], persisted(pair.initiator)
    assert run(pair.initiator.get_error_counter())[pair.initiator.name]["ErrCount"] == 1
    assert pair.initiator._holdoff_active is True  # the resync ran


def test_one_fault_hitting_the_drain_bound_adds_the_errno_and_w54() -> None:
    # Two conditions, two entries: the fault's errno, then the drain bound its resync reached.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))

    async def flood() -> None:
        while True:
            pair.fake_a.feed_rx(b"\xff" * 32)
            await asyncio.sleep_ms(_FLOOD_STEP_MS)

    async def scenario() -> None:
        flooder = asyncio.create_task(flood())
        try:
            async with pair.driver_a as device:
                await pair.initiator._fault(device, code("E", "UART_NO_ACK"), "synthetic")
        finally:
            flooder.cancel()

    run(scenario())
    assert persisted(pair.initiator) == [_e("UART_NO_ACK"), _w("UART_DRAIN_BOUND")], persisted(pair.initiator)
    assert run(pair.initiator.get_error_counter())[pair.initiator.name]["ErrCount"] == 2


def test_a_boot_drain_that_hits_its_bound_persists_nothing() -> None:
    # setup()'s drain is deliberately not a fault and not counted, but it shares _drain() - and while
    # the bound logged itself, a babbling peer put an entry in FRAM on every single boot.
    comm = _make_comm()

    async def flood() -> None:
        while True:
            comm._uart._uart.feed_rx(b"\xff" * 32)  # type: ignore[union-attr]
            await asyncio.sleep_ms(_FLOOD_STEP_MS)

    async def scenario() -> bool:
        flooder = asyncio.create_task(flood())
        try:
            await comm.setup()
        finally:
            flooder.cancel()
        return True

    assert run(scenario()) is True
    assert comm._drain_bound_hit is True  # the bound really was reached, so the check is not vacuous
    assert persisted(comm) == [], persisted(comm)


def test_a_flood_that_laps_the_ring_drains_to_its_bound_not_as_quiet() -> None:
    # A peer sending faster than the drain reads laps the receive ring, and the read reports that overrun as a
    # failure: the drain must keep going (the line is anything but quiet) until its bound, then log W54.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set(), debug=ERROR_LEVEL))

    async def flood() -> None:
        while True:
            pair.fake_a.feed_rx(b"\xff" * 600)  # more than the 512-byte ring holds, every round
            await asyncio.sleep_ms(_FLOOD_STEP_MS)

    async def scenario() -> None:
        flooder = asyncio.create_task(flood())
        try:
            async with pair.driver_a as device:
                await pair.initiator._resync(device)
        finally:
            flooder.cancel()

    run(scenario())
    assert pair.driver_a.rx_overruns > 0  # the case under test really happened
    assert pair.initiator._drain_bound_hit is True
    assert persisted(pair.initiator) == [_w("UART_DRAIN_BOUND")], persisted(pair.initiator)


def test_the_drain_reads_into_the_scratch_buffer() -> None:
    # read() would allocate per round, on exactly the degraded link where the heap is most
    # fragmented. Asserted on the driver calls the drain makes.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    pair.fake_a.feed_rx(b"xyz")
    calls: list[str] = []
    driver = pair.driver_a
    real_read, real_readinto = driver.read, driver.readinto

    async def spy_read(nbytes: "int | None" = None, timeout_ms: int = -1) -> "bytes | None":
        calls.append("read")
        return await real_read(nbytes, timeout_ms)

    async def spy_readinto(buf: bytearray, nbytes: "int | None" = None, timeout_ms: int = -1) -> "int | None":
        calls.append("readinto")
        return await real_readinto(buf, nbytes, timeout_ms)

    driver.read = spy_read  # type: ignore[method-assign]
    driver.readinto = spy_readinto  # type: ignore[method-assign]

    async def scenario() -> int:
        async with driver as device:
            return await pair.initiator._drain(device)

    assert run(scenario()) == 3
    assert "read" not in calls
    assert "readinto" in calls


def test_a_resync_is_not_re_entrant() -> None:
    # A fault during a resync continues the drain, it never starts a second one.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    pair.initiator._in_resync = True

    async def scenario() -> None:
        async with pair.driver_a as device:
            await pair.initiator._resync(device)

    run(scenario())
    assert pair.initiator._holdoff_active is False  # the nested call did nothing at all


def test_every_public_entry_point_converges_on_its_own_sentinel() -> None:
    # A caller must never believe a failed transfer succeeded.
    pair = run(build_pair(get_callback=echo_get(b"v"), set_callback=accept_set()))
    pair.link.direction_from(pair.fake_b).silent = True  # nothing ever answers
    assert run(pair.initiator.uart_set(1, b"x")) is False
    assert run(pair.initiator.uart_get(1)) is None
    assert run(pair.initiator.uart_get_into(1, bytearray(16))) is None
    assert run(pair.initiator.uart_set_into(1, bytearray(4), 4)) is False


def test_clear_cancels_first_and_drains_exactly_once() -> None:
    # Taking the lock before attempting the cancel deadlocks against the very listener
    # this exists to free, and two drains double the recovery time for no benefit.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    drains = []
    original = pair.responder._drain

    async def counting_drain(device: UART, first_ms: int | None = None) -> int:
        drains.append(1)
        return await original(device, first_ms)

    pair.responder._drain = counting_drain  # type: ignore[method-assign]

    async def scenario() -> None:
        listener = asyncio.create_task(pair.responder.uart_listen())
        await asyncio.sleep_ms(_LISTENER_PARK_MS)  # let it park in the unbounded read, holding the bus lock
        await pair.responder.clear()
        listener.cancel()

    run(scenario())
    assert len(drains) == 1


def test_clear_with_nothing_in_flight_takes_the_lock_and_drains() -> None:
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    pair.fake_a.feed_rx(b"leftovers")
    run(pair.initiator.clear())
    assert pair.fake_a.rx_queue == bytearray()


def test_clear_waits_out_a_healthy_holder_and_reports_nothing() -> None:
    # A holder in the write gate's longest hold-off (1.5 x the 1,000 ms timeout, under the bus lock) acknowledges only
    # when it leaves the locked region: clear() waits for that, with no deadline, and persists nothing.
    pair = Pair()
    run(pair.setup())
    bus = pair.initiator._uart
    assert bus is not None

    async def hold() -> None:
        async with bus:
            await asyncio.sleep_ms(_WRITE_GATE_HOLD_MS)

    async def scenario() -> None:
        holder = asyncio.create_task(hold())
        await asyncio.sleep_ms(0)  # one turn: the holder takes the bus
        assert bus.session_lock.locked()
        await pair.initiator.clear()
        assert not bus.session_lock.locked()  # returned once the holder acknowledged on its way out
        await holder

    run(scenario())
    assert persisted(pair.initiator) == []


# ---------------------------------------------------------------------------
# Transaction layer
# ---------------------------------------------------------------------------


@_on_poll_rounds
def test_a_payload_less_command_still_produces_two_chunks() -> None:
    # F1: even a payload-less command has one data chunk to acknowledge, so it is confirmed end to
    # end rather than merely heard.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_set(5, None))) is True
    sent = frames(pair.wire_from_initiator(), _FRAME)
    assert len(sent) == 2
    assert sent[0][_CHUNKS] == 2
    assert sent[0][_SIZE] == 1
    assert sent[0][_PAYLOAD] == 5
    assert sent[1][_SIZE] == 0


@_on_poll_rounds
def test_the_wire_log_of_a_multi_chunk_set_is_byte_exact() -> None:
    payload = bytes(range(PAYLOAD_SIZE + 3))  # spans two data chunks
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_set(0x11, payload))) is True
    sent = frames(pair.wire_from_initiator(), _FRAME)
    assert len(sent) == 3
    assert [f[_CHUNKS] for f in sent] == [3, 3, 3]  # constant across the whole train
    assert [f[_CUR] for f in sent] == [1, 2, 3]
    assert [f[_SIZE] for f in sent] == [1, PAYLOAD_SIZE, 3]
    assert sent[1][_PAYLOAD : _PAYLOAD + PAYLOAD_SIZE] == payload[:PAYLOAD_SIZE]
    assert sent[2][_PAYLOAD : _PAYLOAD + 3] == payload[PAYLOAD_SIZE:]
    uids = [f[_UID] for f in sent]
    assert len(set(uids)) == 3  # a fresh UID per frame, none repeated within the train


def test_chunk_counts_at_the_payload_size_boundaries() -> None:
    comm = _make_comm()
    assert comm._chunk_count(0) == 2
    assert comm._chunk_count(PAYLOAD_SIZE - 1) == 2
    assert comm._chunk_count(PAYLOAD_SIZE) == 2
    assert comm._chunk_count(PAYLOAD_SIZE + 1) == 3
    assert comm._chunk_count(254 * PAYLOAD_SIZE) == 255  # the largest legal train
    assert comm._chunk_count(254 * PAYLOAD_SIZE + 1) is None  # rejected, never mis-declared


def test_an_oversize_payload_is_rejected_before_the_first_frame() -> None:
    # Never partially sent - a half-delivered train is worse than a refused one.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    too_big = bytes(254 * PAYLOAD_SIZE + 1)
    assert run(pair.initiator.uart_set(1, too_big)) is False
    assert pair.wire_from_initiator() == b""


def test_a_missing_ack_at_each_train_position_aborts_and_resyncs() -> None:
    # Nothing is re-sent - that is the design, not a gap. A PAYLOAD_SIZE + 1 payload is a
    # three-chunk train, so the responder emits three ACKs (header, middle chunk, deferred final);
    # each is dropped in turn by cutting its direction after exactly that many whole frames.
    for kept_acks in (0, 1, 2):
        pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
        pair.link.direction_from(pair.fake_b).truncate_after = kept_acks * _FRAME
        result = run(pair.with_listener(pair.initiator.uart_set(1, bytes(PAYLOAD_SIZE + 1))))
        assert result is False, f"a train losing the ACK after {kept_acks} should fail"
        assert pair.initiator._holdoff_active is True, "every abort quiesces the link"


@_on_poll_rounds
def test_a_multi_chunk_payload_arrives_byte_identical() -> None:
    got: list[bool] = []

    def remember(cmd_id: int) -> "tuple[bool, int | None]":
        return True, None

    payload = bytes((i * 7) & 0xFF for i in range(PAYLOAD_SIZE * 3 + 2))
    pair = Pair(get_callback=echo_get(b""), set_callback=remember)
    assert run(pair.setup()) is True

    async def scenario() -> ListenResult:
        listener = asyncio.create_task(pair.responder.uart_listen())
        sent = await pair.initiator.uart_set(0x21, payload)
        result = await listener
        got.append(sent)
        return result

    result = run(scenario())
    assert got == [True]
    assert result.cmd_id == 0x21
    assert copied_out(result.payload) == payload


@_on_poll_rounds
def test_all_three_expected_size_modes() -> None:
    # F2: don't care, exactly empty, exactly N - enforced incrementally and finally.
    for exp, payload, ok in ((None, b"abc", True), (0, b"", True), (3, b"abc", True), (4, b"abc", False), (0, b"abc", False)):
        pair = Pair(get_callback=echo_get(b""), set_callback=accept_set(exp))
        assert run(pair.setup()) is True

        async def scenario(data: bytes = payload, link: Pair = pair) -> bool:
            listener = asyncio.create_task(link.responder.uart_listen())
            sent = await link.initiator.uart_set(1, data)
            await listener
            return sent

        assert run(scenario()) is ok, f"exp_size={exp} payload={payload!r}"


@_on_poll_rounds
def test_an_empty_payload_is_a_distinct_outcome_from_failure() -> None:
    # J.9: None means failure and a zero-length result means genuinely empty; if the
    # two ever collapse, a caller cannot tell an empty answer from a dead link.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    answer = run(pair.with_listener(pair.initiator.uart_get(4)))
    assert answer is not None
    assert len(answer) == 0


def test_an_expected_size_the_train_could_never_deliver_is_rejected_early() -> None:
    # The transfer is doomed the moment CHUNKS is known, so it does not run to completion
    # first.
    comm = _make_comm()
    assert comm._dest_size(2, PAYLOAD_SIZE) == PAYLOAD_SIZE
    assert comm._dest_size(2, PAYLOAD_SIZE + 1) is None
    assert comm._dest_size(3, -1) == 2 * PAYLOAD_SIZE


@_on_poll_rounds
def test_a_get_round_trip_returns_the_answer() -> None:
    payload = bytes(range(PAYLOAD_SIZE + 2))
    pair = run(build_pair(get_callback=echo_get(payload), set_callback=accept_set()))
    answer = run(pair.with_listener(pair.initiator.uart_get(0x33)))
    assert answer is not None
    assert copied_out(answer) == payload


def test_the_get_answer_echoes_the_requested_command_id() -> None:
    # Otherwise the initiator accepts an answer to a question it never asked.
    pair = run(build_pair(get_callback=echo_get(b"v"), set_callback=accept_set()))
    run(pair.with_listener(pair.initiator.uart_get(0x44)))
    answer = frames(pair.wire_from_responder(), _FRAME)
    headers = [f for f in answer if f[_CMD] == _CMD_SET and f[_CUR] == 1]
    assert headers
    assert headers[0][_PAYLOAD] == 0x44


def test_a_rejected_get_callback_reports_a_distinct_outcome() -> None:
    # Withhold the answer, resync, and tell the responder's own caller which command was
    # refused - not silently nothing.
    def refuse(cmd_id: int) -> "tuple[bool, None]":
        return False, None

    pair = Pair(get_callback=refuse, set_callback=accept_set())
    assert run(pair.setup()) is True

    async def scenario() -> "tuple[PieceBuffer | None, ListenResult]":
        listener = asyncio.create_task(pair.responder.uart_listen())
        answer = await pair.initiator.uart_get(0x55)
        return answer, await listener

    answer, result = run(scenario())
    assert answer is None
    assert result.cmd_id is None
    assert result.cmd == _CMD_GET  # which kind was refused is still reported


def test_uart_listen_returns_the_namedtuple_on_every_path() -> None:
    # A bare None makes a caller's three-way unpack raise inside a module contracted never
    # to raise.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    refused = run(pair.initiator.uart_listen())  # wrong role
    assert isinstance(refused, tuple)
    assert len(refused) == 3
    assert refused.cmd_id is None


@_on_poll_rounds
def test_both_sync_and_async_callbacks_work() -> None:
    async def async_get(cmd_id: int) -> "tuple[bool, bytes]":
        await asyncio.sleep_ms(_ASYNC_CALLBACK_YIELD_MS)
        return True, b"async"

    pair = run(build_pair(get_callback=async_get, set_callback=accept_set()))
    answer = run(pair.with_listener(pair.initiator.uart_get(1)))
    assert answer is not None
    assert copied_out(answer) == b"async"


def test_a_callback_returning_the_wrong_shape_is_treated_like_a_raise() -> None:
    # A TypeError on unpacking is the same escape by another route.
    comm = _make_comm()
    assert comm._pair(None) is None
    assert comm._pair(42) is None
    assert comm._pair((True,)) is None
    assert comm._pair((True, b"x", 3)) is None
    assert comm._pair(("yes", b"x")) is None  # a truthy non-bool is not a validity flag
    assert comm._pair((True, b"x")) == (True, b"x")


def test_a_callback_returning_a_non_buffer_payload_is_rejected() -> None:
    # The callback-return guard again: the payload's type is part of the return shape, so a str here must not reach
    # the frame builder.
    def wrong_type(cmd_id: int) -> "tuple[bool, str]":
        return True, "not a buffer"

    pair = Pair(get_callback=wrong_type, set_callback=accept_set())
    assert run(pair.setup()) is True

    async def scenario() -> "PieceBuffer | None":
        listener = asyncio.create_task(pair.responder.uart_listen())
        answer = await pair.initiator.uart_get(1)
        await listener
        return answer

    assert run(scenario()) is None


def test_a_callback_asking_for_an_impossible_size_is_rejected() -> None:
    # Otherwise it propagates into the sizing and allocates nonsense.
    for bad in (-5, 255 * PAYLOAD_SIZE * 4):
        pair = Pair(get_callback=echo_get(b""), set_callback=accept_set(bad))
        assert run(pair.setup()) is True

        async def scenario(link: Pair = pair) -> bool:
            listener = asyncio.create_task(link.responder.uart_listen())
            sent = await link.initiator.uart_set(1, b"ab")
            await listener
            return sent

        assert run(scenario()) is False, f"exp_size {bad} should be refused"


def test_a_re_entrant_callback_is_refused_instead_of_deadlocking() -> None:
    # asyncio.Lock is not reentrant, so a callback that calls back in would await a lock its
    # own caller holds - the task deadlocks with the bus held and nothing times out, because
    # nothing is waiting on the wire. The bounded run() here is what proves it is not merely slow.
    pair = Pair(get_callback=echo_get(b""), set_callback=accept_set())
    assert run(pair.setup()) is True
    outcome: list[bool] = []

    async def reentrant(cmd_id: int) -> "tuple[bool, bytes]":
        outcome.append(await pair.responder.uart_set(9, b"nested"))
        return True, b"v"

    pair.responder._get_callback = reentrant

    async def scenario() -> "PieceBuffer | None":
        listener = asyncio.create_task(pair.responder.uart_listen())
        answer = await pair.initiator.uart_get(1)
        await listener
        return answer

    run(scenario())
    assert outcome == [False]  # refused with a sentinel, never awaited into a deadlock


def test_the_role_gate_refuses_the_wrong_direction() -> None:
    # The lock is released between listen calls, so an application could otherwise interleave
    # an initiation into a responder's loop and cause exactly the simultaneous initiation the
    # design has no arbitration for.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.responder.uart_set(1, b"x")) is False
    assert run(pair.responder.uart_get(1)) is None
    assert run(pair.initiator.uart_listen()).cmd_id is None


@_on_poll_rounds
def test_a_responder_still_answers_a_get_while_the_role_gate_is_active() -> None:
    # The answer runs through the internal unlocked SET path. If the gate blocked it too, a
    # responder could never answer anything and the protocol would simply stop working.
    pair = run(build_pair(get_callback=echo_get(b"answer"), set_callback=accept_set()))
    assert run(pair.responder.uart_set(1, b"x")) is False  # the gate is genuinely active
    answer = run(pair.with_listener(pair.initiator.uart_get(1)))
    assert answer is not None
    assert copied_out(answer) == b"answer"


def test_the_role_is_immutable_after_construction() -> None:
    comm = _make_comm()
    assert not hasattr(comm, "set_role")


@_on_poll_rounds
def test_both_halves_of_each_pair_move_identical_bytes() -> None:
    # A zero-copy path that exists for reads but not writes is worse than neither, because
    # it looks complete.
    payload = bytes(range(PAYLOAD_SIZE + 1))
    via_convenience = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(via_convenience.with_listener(via_convenience.initiator.uart_set(2, payload))) is True
    via_into = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(via_into.with_listener(via_into.initiator.uart_set_into(2, bytearray(payload), len(payload)))) is True
    assert via_convenience.wire_from_initiator() == via_into.wire_from_initiator()

    by_value = run(build_pair(get_callback=echo_get(payload), set_callback=accept_set()))
    answer = run(by_value.with_listener(by_value.initiator.uart_get(2)))
    by_buffer = run(build_pair(get_callback=echo_get(payload), set_callback=accept_set()))
    dest = bytearray(PAYLOAD_SIZE * 4)
    written = run(by_buffer.with_listener(by_buffer.initiator.uart_get_into(2, dest)))
    assert answer is not None
    assert written == len(payload)
    assert copied_out(answer) == bytes(dest[:written])


def test_an_into_destination_that_is_too_small_is_refused() -> None:
    # Checked before the first data ACK, so nothing is overrun and nothing is reported
    # as success.
    pair = run(build_pair(get_callback=echo_get(bytes(PAYLOAD_SIZE * 2)), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_get_into(1, bytearray(2)))) is None


def test_an_into_destination_of_none_returns_the_sentinel() -> None:
    # A failed RegionBuffer hands its owner None; an AttributeError here would be the
    # worst possible moment for one.
    comm = _make_comm()
    run(comm.setup())
    assert run(comm.uart_get_into(1, None)) is None


@_on_poll_rounds
def test_a_payload_can_be_streamed_from_a_pull_callback() -> None:
    # F7: what makes "large payloads over little buffers" true rather than half-true - the whole
    # payload never exists in RAM at either end.
    source = bytes((i * 3) & 0xFF for i in range(PAYLOAD_SIZE * 2 + 3))
    got: list[bool] = []

    def pull(chunk: int, buf: memoryview) -> int:
        start = (chunk - 2) * PAYLOAD_SIZE
        part = source[start : start + len(buf)]
        buf[: len(part)] = part
        return len(part)

    def remember(cmd_id: int) -> "tuple[bool, int | None]":
        return True, len(source)

    pair = Pair(get_callback=echo_get(b""), set_callback=remember)
    assert run(pair.setup()) is True

    async def scenario() -> ListenResult:
        listener = asyncio.create_task(pair.responder.uart_listen())
        got.append(await pair.initiator.uart_set_stream(0x60, len(source), pull))
        return await listener

    result = run(scenario())
    assert got == [True]
    assert copied_out(result.payload) == source


@_on_poll_rounds
def test_a_payload_can_be_streamed_into_a_push_callback() -> None:
    source = bytes(range(PAYLOAD_SIZE * 2))
    chunks_seen: list[bytes] = []

    def push(chunk: int, buf: memoryview) -> bool:
        chunks_seen.append(bytes(buf))
        return True

    pair = run(build_pair(get_callback=echo_get(source), set_callback=accept_set()))
    written = run(pair.with_listener(pair.initiator.uart_get_stream(1, push)))
    assert written == len(source)
    assert b"".join(chunks_seen) == source


def test_a_pull_callback_short_filling_a_non_final_chunk_aborts_locally() -> None:
    # The peer would reject it anyway, but the fault is this side's and must be
    # caught before anything is sent.
    def stingy(chunk: int, buf: memoryview) -> int:
        return 1  # always one byte, however much the chunk needs

    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_set_stream(1, PAYLOAD_SIZE * 2, stingy))) is False


def test_a_pull_callback_returning_a_wrong_shape_is_guarded() -> None:
    # The same escape as the other callback returns, so it gets the same guard.
    def wrong(chunk: int, buf: memoryview) -> str:
        return "lots"

    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_set_stream(1, 4, wrong))) is False


def test_a_push_callback_failing_mid_train_aborts() -> None:
    # Half the payload is stored otherwise, with the caller none the wiser.
    def refuse_second(chunk: int, buf: memoryview) -> bool:
        return chunk < 3

    pair = run(build_pair(get_callback=echo_get(bytes(PAYLOAD_SIZE * 3)), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_get_stream(1, refuse_second))) is None


def test_a_streamed_total_size_must_be_declared() -> None:
    # CHUNKS has to be in chunk 1, so an unknown length is out of scope by design.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.initiator.uart_set_stream(1, -1, lambda chunk, buf: 0)) is False


# ---- caller-supplied arguments (audit pass) ------------------------------------------------------
# Each case was confirmed against the real interpreter before its guard existed: it either raised
# out of a module contracted never to raise, or succeeded while sending something else entirely.


# ---- General-purpose initiator API: no product caller; kept as the standalone module's API (owner, 2026-09-29) ----


def test_every_initiator_entry_point_answers_not_initialised_before_setup() -> None:
    # The readiness gate comes before every argument check, so an unready instance says so whatever it
    # was handed (J.9's one order).
    comm = _make_comm(name="UART_X")
    assert run(comm.uart_get_into(1, None)) is None
    assert run(comm.uart_get_stream(1, None)) is None
    assert run(comm.uart_set_stream(1, 4, None)) is False
    assert run(comm.uart_get(256)) is None
    assert persisted(comm) == [_e("NOT_INIT")], persisted(comm)
    assert run(comm.get_error_counter())["UART_X"]["ErrCount"] == 4


def test_a_responder_refuses_the_role_before_any_argument() -> None:
    comm = _make_comm(name="UART_X", role=ROLE_RESPONDER, get_callback=echo_get(b""), set_callback=accept_set())
    assert run(comm.setup()) is True
    assert run(comm.uart_set(256, 5)) is False  # type: ignore[arg-type]
    assert run(comm.uart_set_into(256, "x", -1)) is False  # type: ignore[arg-type]
    assert run(comm.uart_set_stream(256, -1, None)) is False
    assert run(comm.uart_get(256, -5)) is None
    assert run(comm.uart_get_into(256, None, -1)) is None
    assert run(comm.uart_get_stream(256, None, -1)) is None
    assert persisted(comm) == [_e("UART_ROLE_REFUSED")], persisted(comm)
    assert run(comm.get_error_counter())["UART_X"]["ErrCount"] == 6


def test_the_command_id_is_checked_first_on_an_initiator() -> None:
    comm = _make_comm()
    assert run(comm.setup()) is True
    comm.pr.set_level(1)
    with record_prints() as recorder:
        assert run(comm.uart_set_stream(256, -1, None)) is False
        assert run(comm.uart_get_into(256, None)) is None
    assert persisted(comm) == [_e("BAD_ARG")], persisted(comm)
    assert [line for line in recorder.text().split("\n") if "UART error" in line] == ["UART UART error: command id 256 is not a byte value"] * 2, recorder.text()


@_on_poll_rounds
def test_an_empty_answer_into_a_buffer_is_zero_not_none() -> None:
    # J.9: zero bytes is an outcome distinct from failure, and the destination is left as it was.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    dest = bytearray(b"\xaa" * PAYLOAD_SIZE)  # room for the train's upper bound, checked before its first ACK
    assert run(pair.with_listener(pair.initiator.uart_get_into(1, dest))) == 0
    assert dest == bytearray(b"\xaa" * PAYLOAD_SIZE)
    assert run(pair.with_listener(pair.initiator.uart_get_stream(1, lambda chunk, buf: True))) == 0


@_on_poll_rounds
def test_an_answer_that_misses_its_expected_size_is_refused_before_its_final_ack() -> None:
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b"four"), set_callback=accept_set()))
    got = run(pair.with_listener(pair.initiator.uart_get_into(1, bytearray(8), exp_size=5), listener_may_stall=True))
    assert got is None
    acks = [f for f in frames(pair.wire_from_initiator(), _FRAME) if f[_CMD] == _CMD_ACK]
    assert len(acks) == 1, acks  # the answer header's ACK only: the last chunk is never acknowledged
    empty = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(empty.with_listener(empty.initiator.uart_get_into(1, bytearray(4), exp_size=0))) == 0


@_on_poll_rounds
def test_an_empty_set_is_delivered_as_a_distinct_outcome() -> None:
    for args in ((None,), (bytearray(4), 0)):
        pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))

        async def scenario(pair: Pair = pair, args: "tuple[None] | tuple[bytearray, int]" = args) -> "tuple[bool, ListenResult]":
            listener = asyncio.create_task(pair.responder.uart_listen())
            sent = await pair.initiator.uart_set_into(0x31, *args)
            return sent, await listener

        sent, result = run(scenario())
        assert sent is True, args
        assert result == ListenResult(0x31, _CMD_SET, None), result


@_on_poll_rounds
def test_a_zero_size_stream_sends_one_empty_data_chunk() -> None:
    regions: list[int] = []

    def pull(chunk: int, buf: memoryview) -> int:
        regions.append(len(buf))
        return 0

    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_set_stream(1, 0, pull))) is True
    sent = frames(pair.wire_from_initiator(), _FRAME)
    assert [(f[_CHUNKS], f[_CUR], f[_SIZE]) for f in sent] == [(2, 1, 1), (2, 2, 0)]
    assert regions == [0]


@_on_poll_rounds
def test_a_stream_of_the_largest_declarable_size_completes_and_one_more_byte_is_refused() -> None:
    total = 254 * PAYLOAD_SIZE
    source = bytes(i & 0xFF for i in range(total))

    def pull(chunk: int, buf: memoryview) -> int:
        start = (chunk - 2) * PAYLOAD_SIZE
        buf[0 : len(buf)] = source[start : start + len(buf)]
        return len(buf)

    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set(), debug=ERROR_LEVEL))
    sent, result = _stream_with_listener(pair, total, pull)
    assert sent is True
    assert copied_out(result.payload) == source
    assert len(frames(pair.wire_from_initiator(), _FRAME)) == 255
    refused = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set(), debug=ERROR_LEVEL))
    assert run(refused.initiator.uart_set_stream(1, total + 1, pull)) is False
    assert refused.wire_from_initiator() == b""


@_on_poll_rounds
def test_a_buffer_is_borrowed_only_for_the_call() -> None:
    # J.9: neither a destination nor a source is held past the call that was handed it.
    pair = run(build_pair(get_callback=echo_get(b"first"), set_callback=accept_set()))
    dest = bytearray(8)
    assert run(pair.with_listener(pair.initiator.uart_get_into(1, dest))) == 5
    kept = bytes(dest)
    pair.responder._get_callback = echo_get(b"second")
    assert run(pair.with_listener(pair.initiator.uart_get_into(1, bytearray(8)))) == 6
    assert bytes(dest) == kept
    src = bytearray(b"source")
    assert run(pair.with_listener(pair.initiator.uart_set_into(2, src, 6))) is True
    before = pair.wire_from_initiator()
    src[0:6] = b"XXXXXX"
    assert run(pair.with_listener(pair.initiator.uart_set(3, None))) is True
    assert pair.wire_from_initiator()[: len(before)] == before
    assert b"XXXXXX" not in pair.wire_from_initiator()


def _stream_with_listener(pair: Pair, total: int, pull: "_PullCallback | None") -> "tuple[bool, ListenResult]":
    async def scenario() -> "tuple[bool, ListenResult]":
        listener = asyncio.create_task(pair.responder.uart_listen())
        sent = await pair.initiator.uart_set_stream(0x32, total, pull)
        return sent, await listener

    return run(scenario())


@_on_poll_rounds
def test_an_out_of_range_command_id_is_refused_not_truncated() -> None:
    # bytearray assignment truncates silently on this platform, so 0x101 went out as 0x01 - a
    # different, valid command the peer executed while the call reported success. The header
    # fields were already guarded against exactly this (_prepare_tx); the command id was not.
    pair = run(build_pair(get_callback=echo_get(b"hi"), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_set(0x101, b"x"), listener_may_stall=True)) is False
    assert pair.wire_from_initiator() == b"", "a refused command id must not put a frame on the wire"
    assert run(pair.initiator.uart_set(-1, b"x")) is False
    assert run(pair.initiator.uart_get(0x100)) is None
    assert run(pair.initiator.uart_set_stream(256, 0, lambda chunk, buf: 0)) is False


def test_a_non_integer_command_id_returns_a_sentinel_instead_of_raising() -> None:
    pair = run(build_pair(get_callback=echo_get(b"hi"), set_callback=accept_set()))
    assert run(pair.initiator.uart_get("banner")) is None  # type: ignore[arg-type]
    assert run(pair.initiator.uart_set(None, b"x")) is False  # type: ignore[arg-type]


def test_a_non_integer_size_returns_a_sentinel_instead_of_raising() -> None:
    # Both of these reached a comparison against an int and raised TypeError straight through.
    pair = run(build_pair(get_callback=echo_get(b"hi"), set_callback=accept_set()))
    assert run(pair.initiator.uart_set_into(1, b"abc", "2")) is False  # type: ignore[arg-type]
    assert run(pair.initiator.uart_get(1, "5")) is None  # type: ignore[arg-type]


@_on_poll_rounds
def test_a_negative_expected_size_is_refused_not_read_as_dont_care() -> None:
    # -1 is the module's own internal "don't care" sentinel. A caller's negative exp_size used to
    # land on it, silently turning an exact-size GET into an unchecked one.
    pair = run(build_pair(get_callback=echo_get(b"hello"), set_callback=accept_set()))
    # Refused before anything is sent, so the responder's listen round never completes.
    assert run(pair.with_listener(pair.initiator.uart_get(1, -5), listener_may_stall=True)) is None
    # The contrast case: None really does mean don't care, and still works.
    assert copied_out(run(pair.with_listener(pair.initiator.uart_get(1)))) == b"hello"


def test_a_refused_argument_is_logged_with_its_own_errno() -> None:
    pair = run(build_pair(get_callback=echo_get(b"hi"), set_callback=accept_set()))
    assert run(pair.initiator.uart_set(0x101, b"x")) is False
    assert logged(pair.initiator) == (1, [_e("BAD_ARG")]), logged(pair.initiator)


# ---- caller-supplied arguments, second pass -------------------------------------------------------
# Same class as the section above, found by carrying its question into the two entry points it had
# not reached: the constructor, and the streaming forms' own callbacks.


def test_a_non_integer_payload_size_is_refused_instead_of_raising() -> None:
    # _validate_config() already caught the type - but _frame_size was derived from the raw value
    # first, so `5 + "48"` raised TypeError out of __init__ itself. The constructor is the one
    # entry point that cannot answer with a sentinel: there is no object yet to ask.
    for bad in ("48", None, 1.5):
        comm = _make_comm(payload_size=bad)  # type: ignore[arg-type]  # not an int, on purpose
        assert comm._init_errno != 0, bad
        assert comm._payload_size == bad, "the caller's own value stays on self, for the log to name"
        assert run(comm.setup()) is False


def test_a_non_integer_timeout_is_refused_instead_of_raising() -> None:
    # The backoff was computed before validation ran, so `"1000" // 2` raised first.
    for bad in ("1000", None):
        comm = _make_comm(timeout=bad)  # type: ignore[arg-type]  # not an int, on purpose
        assert comm._init_errno != 0, bad
        assert run(comm.setup()) is False


@_on_poll_rounds
def test_a_read_only_destination_is_refused_before_the_train_starts() -> None:
    # memoryview(b"...") is a memoryview like any other, so the type check passed and the first
    # slice assignment raised TypeError mid-train - after the peer had already been acknowledged.
    pair = run(build_pair(get_callback=echo_get(b"hello"), set_callback=accept_set()))
    assert run(pair.initiator.uart_get_into(1, memoryview(b"\x00" * 64))) is None
    assert pair.wire_from_initiator() == b""
    # The contrast case: a writable memoryview is still a perfectly good destination.
    dest = bytearray(64)
    assert run(pair.with_listener(pair.initiator.uart_get_into(1, memoryview(dest), 5))) == 5
    assert dest[0:5] == bytearray(b"hello")


def test_a_stream_without_its_pull_callback_sends_nothing() -> None:
    # _send_train's no-pull branch means "the payload argument carries the data", and this entry
    # point has no payload argument - so the train went out as total_size bytes of padding and
    # uart_set_stream() returned True.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.initiator.uart_set_stream(1, 12, None)) is False
    assert pair.wire_from_initiator() == b"", "nothing may reach the wire without a source for it"


def test_a_stream_without_its_push_callback_reports_failure_not_a_byte_count() -> None:
    # With neither a push callback nor a destination, _recv_train counts every chunk and drops it,
    # so the call reported the byte count of an answer nobody received.
    pair = run(build_pair(get_callback=echo_get(b"abcdefghij"), set_callback=accept_set()))
    assert run(pair.initiator.uart_get_stream(1, None)) is None
    assert pair.wire_from_initiator() == b""


# ---- fault history under the central newest-entry rule -------------------------------------------


def test_a_repeating_fault_spends_one_slot() -> None:
    # A permanently faulty link must not refill the bounded history: each fault persists its errno,
    # the resync it drags along only prints, and the central rule keeps the repeats in one slot.
    pair = run(build_pair(get_callback=echo_get(b"hi"), set_callback=accept_set()))
    pair.link.direction_from(pair.fake_b).silent = True  # the peer never answers
    for _ in range(5):
        run(pair.initiator.uart_set(1, b"x"))
    log = run(pair.initiator.get_error_counter())["UART_A"]
    # Index-based, not zip(strict=...): MicroPython's builtin zip() does not accept it, which is
    # the same reason test_bus_hazard_multi_device.py pairs its own lists this way.
    recorded = [(log["ErrType"][i], log["ErrNum"][i]) for i in range(len(log["ErrNum"])) if log["ErrType"][i] != "N"]
    assert recorded == [("E", code("E", "UART_NO_ACK"))], recorded
    assert log["ErrCount"] == 5


@_on_poll_rounds
def test_a_recovered_link_counts_every_later_fault() -> None:
    # Central rule (C.7.1): a recovery logs nothing, so the next identical fault still matches the newest
    # entry - counted every time, no new slot.
    pair = run(build_pair(get_callback=echo_get(b"hi"), set_callback=accept_set()))
    direction = pair.link.direction_from(pair.fake_b)
    direction.silent = True
    run(pair.initiator.uart_set(1, b"x"))
    run(pair.initiator.uart_set(1, b"x"))
    direction.silent = False
    run(pair.responder.clear())
    run(pair.initiator.clear())
    assert run(pair.with_listener(pair.initiator.uart_set(1, b"x"))) is True
    direction.silent = True
    run(pair.initiator.uart_set(1, b"x"))
    log = run(pair.initiator.get_error_counter())["UART_A"]
    # Index-based, not zip(strict=...): MicroPython's builtin zip() does not accept it, which is
    # the same reason test_bus_hazard_multi_device.py pairs its own lists this way.
    recorded = [(log["ErrType"][i], log["ErrNum"][i]) for i in range(len(log["ErrNum"])) if log["ErrType"][i] != "N"]
    assert recorded == [("E", code("E", "UART_NO_ACK"))], recorded
    assert log["ErrCount"] == 3


def test_a_rejected_command_is_distinguishable_from_a_link_fault() -> None:
    # A history entry must tell "the peer asked for something this side does not implement" from
    # "the link broke" - the exact diagnostic loss C.7.1 is about.
    def only_one(cmd_id: int) -> "tuple[bool, bytes | None]":
        return (cmd_id == 1), None

    pair = run(build_pair(get_callback=only_one, set_callback=accept_set()))
    run(pair.with_listener(pair.initiator.uart_get(2)))
    log = run(pair.responder.get_error_counter())["UART_B"]
    # Index-based, not zip(strict=...): MicroPython's builtin zip() does not accept it, which is
    # the same reason test_bus_hazard_multi_device.py pairs its own lists this way.
    recorded = [(log["ErrType"][i], log["ErrNum"][i]) for i in range(len(log["ErrNum"])) if log["ErrType"][i] != "N"]
    assert ("W", code("W", "UART_CMD_DECLINED")) in recorded, recorded  # its own code


# ---- the owned listen loop's delivery point (audit pass) -----------------------------------------


@_on_poll_rounds
def test_the_owned_listen_loop_delivers_a_received_payload() -> None:
    # Without this the loop consumed the ListenResult and dropped it: a responder wired the
    # documented way (get_task_starters()) could never see a SET's data at all.
    seen: list[tuple[int, int, bytes | None]] = []

    def record(cmd_id: int, cmd: int, payload: "PieceBuffer | None") -> None:
        seen.append((cmd_id, cmd, copied_out(payload)))

    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set(), message_callback=record))

    async def exchange() -> bool:
        task = pair.responder.start_asy_listen()
        try:
            return await pair.initiator.uart_set(7, b"payload")
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:  # expected; anything else is a real failure
                pass

    assert run(exchange()) is True
    assert seen == [(7, _CMD_SET, b"payload")], seen


@_on_poll_rounds
def test_a_raising_message_callback_does_not_kill_the_listen_loop() -> None:
    # The same reasoning applies to this callback: it is owner-supplied code running inside the
    # loop the supervisor would otherwise restart as a task death.
    def explode(cmd_id: int, cmd: int, payload: "PieceBuffer | None") -> None:
        raise ValueError("owner code")

    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set(), message_callback=explode))

    async def exchange() -> "tuple[bool, bool]":
        task = pair.responder.start_asy_listen()
        try:
            first = await pair.initiator.uart_set(7, b"one")
            second = await pair.initiator.uart_set(7, b"two")
            return first, second
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    assert run(exchange()) == (True, True), "the loop must survive its owner's raise"


def test_a_responder_without_a_message_callback_is_still_constructible() -> None:
    # Optional by design: a GET-only responder has nothing to deliver, so its absence is not the
    # unanswerable-request case construction refuses outright.
    pair = run(build_pair(get_callback=echo_get(b"hi"), set_callback=accept_set()))
    assert pair.responder._message_callback is None
    assert pair.responder.initialized is True


# ---------------------------------------------------------------------------
# Receive limits - pieces of at most chunk_bytes, and the transfer cap
# ---------------------------------------------------------------------------


def _largest_piece(pb: "PieceBuffer") -> int:
    largest = 0
    for piece in pb.pieces():
        largest = max(largest, len(piece))
    return largest


def _set_with_listener(pair: Pair, set_id: int, payload: bytes) -> "tuple[bool, ListenResult]":
    async def scenario() -> "tuple[bool, ListenResult]":
        listener = asyncio.create_task(pair.responder.uart_listen())
        sent = await pair.initiator.uart_set(set_id, payload)
        return sent, await listener

    return run(scenario())


@_on_poll_rounds
def test_a_dont_care_get_arrives_in_pieces_no_larger_than_chunk_bytes() -> None:
    payload = bytes(range(5 * PAYLOAD_SIZE + 3))
    pair = run(build_pair(limits=transfer_limits(chunk_bytes=5), get_callback=echo_get(payload), set_callback=accept_set()))
    answer = run(pair.with_listener(pair.initiator.uart_get(0x21)))
    assert isinstance(answer, PieceBuffer)
    assert len(answer) == len(payload)  # the bytes received, not the train's upper bound
    assert _largest_piece(answer) <= 5
    assert copied_out(answer) == payload


@_on_poll_rounds
def test_a_dont_care_set_is_assembled_in_pieces_no_larger_than_chunk_bytes() -> None:
    payload = bytes(range(3 * PAYLOAD_SIZE + 1))
    pair = run(build_pair(limits=transfer_limits(chunk_bytes=3), get_callback=echo_get(b""), set_callback=accept_set()))
    sent, result = _set_with_listener(pair, 0x22, payload)
    assert sent is True
    assert result.cmd_id == 0x22
    assert isinstance(result.payload, PieceBuffer)
    assert _largest_piece(result.payload) <= 3
    assert copied_out(result.payload) == payload


class _CountingPieceBuffer(PieceBuffer):
    # Rebound as the module's PieceBuffer: counts every receive destination the module builds.
    built = 0

    def __init__(self, size: int, piece_bytes: int) -> None:
        _CountingPieceBuffer.built += 1
        super().__init__(size, piece_bytes)


def _counting_pieces() -> None:
    _CountingPieceBuffer.built = 0
    asy_uart_comm.PieceBuffer = _CountingPieceBuffer  # type: ignore[misc]


def _real_pieces() -> None:
    asy_uart_comm.PieceBuffer = PieceBuffer  # type: ignore[misc]


class _UnbuildablePieceBuffer(PieceBuffer):
    # Rebound as the module's PieceBuffer: built as on a heap with no room left for one piece.
    def __init__(self, size: int, piece_bytes: int) -> None:
        raise MemoryError("simulated allocation failure")


def _scrub(pair: Pair) -> None:
    # The fakes' call and wire logs are scaffolding a test reads back, not something the protocol retains.
    for direction in (pair.link.a_to_b, pair.link.b_to_a):
        direction.wire_log.clear()
    pair.fake_a.log.clear()
    pair.fake_b.log.clear()


def _cap_pair(cap_side: str, answer: bytes = b"", *, debug: int | None = None) -> Pair:
    # The default cap on one end, a two-frame cap on the other: the refusing end is the receiver.
    pair = Pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(answer), set_callback=accept_set(), debug=debug)
    assert run(pair.setup()) is True
    (pair.responder if cap_side == "responder" else pair.initiator)._max_transfer_bytes = 2 * PAYLOAD_SIZE
    return pair


@_on_poll_rounds
def test_a_refused_piece_at_a_received_set_faults_as_alloc_and_the_responder_re_listens_at_once() -> None:
    # The pieces are built after the command frame's ACK: a heap too short for them is J.8's fault like any other, one
    # ALLOC entry printing the caught text and a resync that drains the stray data chunk, then an immediate re-listen
    # (A15). The peer sees one ACK, then none for its data chunk.
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set(), debug=ERROR_LEVEL))

    async def exchange() -> "tuple[bool, list[bytes], bool, bool]":
        task = pair.responder.start_asy_listen()
        try:
            asy_uart_comm.PieceBuffer = _UnbuildablePieceBuffer  # type: ignore[misc]
            try:
                refused = await pair.initiator.uart_set(0x22, b"payload")
            finally:
                _real_pieces()
            answered = frames(pair.wire_from_responder(), _FRAME)
            alive = not task.done()
            return refused, answered, alive, await pair.initiator.uart_set(0x22, b"payload")
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:  # expected; anything else is a real failure
                pass

    with record_prints() as rec:
        refused, answered, alive, recovered = run(exchange())
    assert refused is False
    assert [frame[1] for frame in answered] == [_CMD_ACK], answered
    assert alive is True
    assert recovered is True
    assert persisted(pair.responder) == [_e("ALLOC")], persisted(pair.responder)
    assert persisted(pair.initiator) == [_e("UART_NO_ACK")], persisted(pair.initiator)
    assert "bytes for the incoming train: simulated allocation failure" in rec.text(), rec.text()


@_on_poll_rounds
def test_a_refused_piece_at_a_dont_care_get_faults_as_alloc_and_uart_get_answers_none() -> None:
    # The answer's pieces are built after its header validated and before the header's ACK: J.8's fault like any other,
    # one ALLOC entry printing the caught text, a resync and the hold-off; uart_get() answers None and the bus is free.
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b"banner"), set_callback=accept_set(), debug=ERROR_LEVEL))

    async def exchange() -> "tuple[PieceBuffer | None, list[bytes], tuple[bool, bool], ListenResult, bytes | None]":
        listener = asyncio.create_task(pair.responder.uart_listen())
        asy_uart_comm.PieceBuffer = _UnbuildablePieceBuffer  # type: ignore[misc]
        try:
            answer = await pair.initiator.uart_get(0x21)
        finally:
            _real_pieces()
        sent = frames(pair.wire_from_initiator(), _FRAME)
        state = (pair.initiator._busy, pair.initiator._holdoff_active)
        listened = await listener
        again = await pair.with_listener(pair.initiator.uart_get(0x21))
        return answer, sent, state, listened, copied_out(again)

    with record_prints() as rec:
        answer, sent, state, listened, again = run(exchange())
    assert answer is None
    assert [frame[1] for frame in sent] == [_CMD_GET], sent
    assert state == (False, True)
    assert persisted(pair.initiator) == [_e("ALLOC")], persisted(pair.initiator)
    assert (listened.cmd_id, listened.cmd) == (None, _CMD_GET), listened
    assert persisted(pair.responder) == [_e("UART_NO_ACK")], persisted(pair.responder)
    assert again == b"banner"
    assert "bytes for the answer: simulated allocation failure" in rec.text(), rec.text()


@_on_poll_rounds
def test_a_get_answered_with_a_piece_buffer_is_sent_from_its_pieces() -> None:
    # A responder may answer with a PieceBuffer: each chunk is copied by index from the pieces, whose ends fall inside
    # chunks, into the TX region, so the answer arrives whole and the comm allocates no bytearray to send it (J.8).
    payload = bytes((i * 7) & 0xFF for i in range(1000))
    answer = PieceBuffer(len(payload), 256)
    assert answer.write_at(0, payload)
    pair = run(build_pair(get_callback=lambda _cmd_id: (True, answer), set_callback=accept_set()))
    sizes: list[int] = []

    def recording(*args: object) -> bytearray:
        made = bytearray(*args)
        sizes.append(len(made))
        return made

    asy_uart_comm.bytearray = recording  # type: ignore[attr-defined]
    try:
        received = run(pair.with_listener(pair.initiator.uart_get(0x21)))
    finally:
        del asy_uart_comm.bytearray  # type: ignore[attr-defined]
    assert copied_out(received) == payload
    assert sizes == [], sizes
    assert persisted(pair.responder) == [] and persisted(pair.initiator) == []


def test_the_default_chunk_bytes_is_the_reasoned_one() -> None:
    # The webserver's piece size (Part I.3): one bound for the largest single receive allocation device-wide.
    assert _const("_DEFAULT_CHUNK_BYTES") == _const("_DEFAULT_CHUNK_BYTES", "src/asy_webserver_service.py")
    assert DEFAULT_LIMITS.chunk_bytes == _const("_DEFAULT_CHUNK_BYTES")


@_on_poll_rounds
def test_a_caller_supplied_destination_is_still_filled_in_place() -> None:
    # The zero-copy path: a caller's buffer is written directly and no piece is built for it.
    payload = bytes(range(3 * PAYLOAD_SIZE))
    pair = run(build_pair(limits=transfer_limits(chunk_bytes=4), get_callback=echo_get(payload), set_callback=accept_set()))
    dest = bytearray(4 * PAYLOAD_SIZE)
    _counting_pieces()
    try:
        assert run(pair.with_listener(pair.initiator.uart_get_into(1, dest))) == len(payload)
    finally:
        _real_pieces()
    assert _CountingPieceBuffer.built == 0
    assert bytes(dest[: len(payload)]) == payload


@_on_poll_rounds
def test_a_declared_size_over_max_transfer_bytes_is_refused_before_any_allocation() -> None:
    # The declared size, (CHUNKS - 1) x payload_size, is known from the command frame alone, so the
    # train is refused before anything is allocated or acknowledged: the sender sees J's rejection.
    asked: list[int] = []

    def counting_set(cmd_id: int) -> "tuple[bool, None]":
        asked.append(cmd_id)
        return True, None

    pair = _cap_pair("responder")
    pair.responder._set_callback = counting_set
    _counting_pieces()
    try:
        sent, result = _set_with_listener(pair, 0x23, bytes(2 * PAYLOAD_SIZE + 1))
    finally:
        _real_pieces()
    assert sent is False
    assert (result.cmd_id, result.cmd) == (None, asy_uart_comm.CMD_SET)
    assert asked == []  # refused before the callback, which runs after the ACK
    assert _CountingPieceBuffer.built == 0
    assert pair.wire_from_responder() == b""  # the ACK withheld
    assert persisted(pair.responder) == [_e("UART_TRANSFER_CAP")], persisted(pair.responder)

    async def refusals(n: int) -> None:
        for _ in range(n):
            await pair.responder._accept_set(pair.driver_b, counting_set, 0x23, 0, 4)

    async def measured() -> "list[int]":
        # Sampled around each whole refusals() call, so its own frame and loop are born and freed inside the window
        # (sampled within it, they read as 64 B of retention); no ambient subtraction, a no-op control frees 64 B.
        await refusals(1)  # every path taken once before the heap is sampled
        nets = [0, 0, 0]
        for k in range(3):
            gc.collect()
            before = gc.mem_alloc()
            await refusals(_REFUSALS)
            gc.collect()
            nets[k] = gc.mem_alloc() - before
        return nets

    # The collector scans the C stack conservatively, so one window can keep or free a few stale blocks: a
    # per-refusal leak shows in all three windows (one block each is 800 B), so the least must be 0.
    nets = run(measured())
    assert min(nets) <= 0, f"{nets} bytes grown over {_REFUSALS} refusals, in each of three windows"


@_on_poll_rounds
def test_an_expected_size_over_the_cap_is_refused_before_any_allocation() -> None:
    pair = _cap_pair("initiator", bytes(2 * PAYLOAD_SIZE + 1))
    _counting_pieces()
    try:
        answer = run(pair.with_listener(pair.initiator.uart_get(0x25), listener_may_stall=True))
    finally:
        _real_pieces()
    assert answer is None
    assert _CountingPieceBuffer.built == 0
    assert len(frames(pair.wire_from_initiator(), _FRAME)) == 1  # the GET itself; its answer never acknowledged
    assert persisted(pair.initiator) == [_e("UART_TRANSFER_CAP")], persisted(pair.initiator)


@_on_poll_rounds
def test_a_train_at_the_cap_is_accepted() -> None:
    pair = _cap_pair("responder", debug=ERROR_LEVEL)
    sent, result = _set_with_listener(pair, 0x24, bytes(range(2 * PAYLOAD_SIZE)))
    assert sent is True
    assert copied_out(result.payload) == bytes(range(2 * PAYLOAD_SIZE))
    pair = _cap_pair("initiator", bytes(range(2 * PAYLOAD_SIZE)), debug=ERROR_LEVEL)
    assert copied_out(run(pair.with_listener(pair.initiator.uart_get(0x26)))) == bytes(range(2 * PAYLOAD_SIZE))


@_on_poll_rounds
def test_a_size_within_a_cap_above_the_largest_train_is_refused_as_too_many_chunks() -> None:
    # A cap above 254 payloads holds sizes no CHUNKS byte can declare: those stay the train's own refusal.
    cap = 300 * PAYLOAD_SIZE
    total = 254 * PAYLOAD_SIZE + 1
    pair = run(build_pair(limits=transfer_limits(max_transfer_bytes=cap), get_callback=echo_get(b""), set_callback=accept_set()))
    for name, work in (
        ("uart_set", pair.initiator.uart_set(1, bytes(total))),
        ("uart_set_into", pair.initiator.uart_set_into(1, bytearray(total), total)),
        ("uart_set_stream", pair.initiator.uart_set_stream(1, total, lambda chunk, buf: len(buf))),
    ):
        before = run(pair.initiator.get_error_counter())[pair.initiator.name]["ErrCount"]
        assert run(work) is False, name
        assert persisted(pair.initiator) == [_e("UART_PAYLOAD_TOO_LARGE")], f"{name}: {persisted(pair.initiator)}"
        assert run(pair.initiator.get_error_counter())[pair.initiator.name]["ErrCount"] == before + 1, name
        assert pair.wire_from_initiator() == b"", f"{name} sent bytes"


@_on_poll_rounds
def test_repeated_maximum_size_and_over_cap_trains_keep_the_heap_flat() -> None:
    # Alternating trains at the cap and over it, in each direction: every one at the cap intact, every
    # one over it refused, and the heap after the run no larger than after the first train of each kind.
    cap = 2 * PAYLOAD_SIZE
    at_cap = bytes(range(cap))
    limits = transfer_limits(timeout=_SHORT_REPLY_TIMEOUT_MS, chunk_bytes=PAYLOAD_SIZE, max_transfer_bytes=cap)
    pair = run(build_pair(limits=limits, get_callback=echo_get(at_cap), set_callback=accept_set(), debug=ERROR_LEVEL))
    intact = refused = 0

    async def one_round(i: int) -> None:
        nonlocal intact, refused
        listener = asyncio.create_task(pair.responder.uart_listen())
        over = i % 2 == 1
        if i % 4 < 2:  # towards the responder: the initiator's own cap raised, so the responder refuses
            pair.initiator._max_transfer_bytes = 3 * cap
            ok = await pair.initiator.uart_set(1, bytes(cap + 1) if over else at_cap)
        else:  # towards the initiator: an answer is never capped by its sender, so the initiator refuses
            pair.initiator._max_transfer_bytes = cap
            pair.responder._get_callback = echo_get(bytes(cap + 1) if over else at_cap)
            got = await pair.initiator.uart_get(2)
            ok = got is not None and copied_out(got) == at_cap
        if over:
            refused += 0 if ok else 1
        else:
            intact += 1 if ok else 0
        await listener
        _scrub(pair)

    async def rounds(start: int, stop: int) -> None:
        for i in range(start, stop):
            await one_round(i)

    # The first half takes every path and lets the one-time fills settle (160 B within the first 100 trains on the
    # settrace build, then flat to 1,200, measured); three windows of the second half are sampled, each its own run,
    # so the harness's record of a run's tasks is gone before the heap is read.
    run(rounds(0, _HAMMER_ROUNDS // 2))
    grew = [0, 0, 0]
    window = _HAMMER_ROUNDS // 8
    for k in range(3):
        gc.collect()
        first = gc.mem_alloc()
        run(rounds(_HAMMER_ROUNDS // 2 + k * window, _HAMMER_ROUNDS // 2 + (k + 1) * window))
        gc.collect()
        grew[k] = gc.mem_alloc() - first
    run(rounds(_HAMMER_ROUNDS // 2 + 3 * window, _HAMMER_ROUNDS))
    assert (intact, refused) == (_HAMMER_ROUNDS // 2, _HAMMER_ROUNDS // 2), (intact, refused)
    # The collector scans the C stack conservatively, so one window can keep a stale block: a per-train leak
    # shows in all three windows, so the least must be 0.
    assert min(grew) <= 0, f"the heap grew {grew} bytes over three windows of {_HAMMER_ROUNDS // 8} trains"


@_on_poll_rounds
def test_a_lapped_ring_is_a_receive_overrun_and_the_link_resyncs() -> None:
    # More arrives than the ring holds while the responder's consumer is held: the read reports the lap as
    # J.7's receive overrun, the listen fails under its own code alone, and no lapped byte reaches a callback.
    asked: list[int] = []

    def counting_set(cmd_id: int) -> "tuple[bool, None]":
        asked.append(cmd_id)
        return True, None

    pair = run(build_pair(get_callback=echo_get(b"ok"), set_callback=counting_set))

    async def scenario() -> ListenResult:
        pair.fake_b.feed_rx(b"\x04" * (pair.driver_b.rx_ring + _FRAME))
        return await pair.responder.uart_listen()

    assert run(scenario()) == ListenResult(None, None, None)
    assert pair.driver_b.rx_overruns > 0
    assert persisted(pair.responder) == [_e("TIMEOUT")], persisted(pair.responder)
    assert asked == []
    assert copied_out(run(pair.with_listener(pair.initiator.uart_get(1)))) == b"ok"


def test_a_ring_below_its_floor_is_refused() -> None:
    floor = _ring_floor(PAYLOAD_SIZE, TIMEOUT_MS, POLL_WAIT_MS)
    bus = UART(0, tx_pin=0, rx_pin=1, baudrate=115200, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS, rx_ring=floor // 2)
    bus.poller = LinkPoller(bus._uart)  # type: ignore[arg-type, assignment]  # never a real select.poll()
    assert UARTComm(bus, ROLE_INITIATOR, limits=transfer_limits())._init_errno == code("E", "UART_RXBUF")


@_on_poll_rounds
def test_a_ring_at_its_floor_holds_a_config_flush() -> None:
    # The responder reads nothing for one config flush while the initiator keeps initiating through its own
    # recovery: what arrives fits the ring at its floor, the outlasted transactions fail, the next completes.
    pair = Pair(get_callback=echo_get(b"ok"), set_callback=accept_set())
    pair.driver_b.rx_ring = pair.responder._min_rx_ring()
    assert run(pair.setup()) is True
    hold_ms = _const("_FLASH_HOLD_MAX_MS")

    async def scenario() -> "tuple[int, PieceBuffer | None]":
        clock = asy_uart_comm.time  # the poll-round clock: the hold is measured in the modules' own time
        start = clock.ticks_ms()
        failed = 0
        while clock.ticks_diff(clock.ticks_ms(), start) < hold_ms:
            failed += 1 if await pair.initiator.uart_get(1) is None else 0
        listener = asyncio.create_task(_listen_forever(pair))
        try:
            for _ in range(_FLUSH_RECOVERY_TRIES):
                got = await pair.initiator.uart_get(1)
                if got is not None:
                    return failed, got
            return failed, None
        finally:
            listener.cancel()

    failed, got = run(scenario())
    assert failed >= 1
    assert copied_out(got) == b"ok"
    assert pair.driver_b.rx_overruns == 0  # no lap


async def _listen_forever(pair: Pair) -> None:
    while True:  # an idle uart_listen() parks until a frame arrives, so the task is cancelled out
        await pair.responder.uart_listen()


# ---------------------------------------------------------------------------
# Coverage close-out - the sentinel paths a healthy exchange never reaches
# ---------------------------------------------------------------------------


def returns(value: object) -> "CommCallback":
    # A callback whose return shape is the thing under test, so it is supplied rather than computed.
    def callback(cmd_id: int) -> object:
        return value

    return callback


def test_a_bus_cleared_after_construction_is_refused_at_every_entry_point() -> None:
    # The handle is read fresh on every call, not captured at construction, so each entry point carries its
    # own None check and reaches its own sentinel, never an AttributeError out of a module contracted not to
    # raise. setup() re-checks too: a restart must refuse, not drain through a gone handle.
    def pull(chunk: int, buf: memoryview) -> int:
        return 0

    pair = run(build_pair(get_callback=echo_get(b"v"), set_callback=accept_set()))
    initiator, responder = pair.initiator, pair.responder
    initiator._uart = None
    responder._uart = None
    assert run(initiator.uart_set(1, b"x")) is False
    assert run(initiator.uart_set_into(1, bytearray(4), 4)) is False
    assert run(initiator.uart_set_stream(1, 4, pull)) is False
    assert run(initiator.uart_get(1)) is None
    assert run(initiator.uart_get_into(1, bytearray(4))) is None
    assert run(responder.uart_listen()).cmd_id is None
    assert run(initiator.setup()) is False
    # The two construction floors are read off the bus too, so they answer for a missing one.
    assert initiator._min_timeout() == 0
    assert initiator._min_rxbuf() == 0


def test_a_declared_size_larger_than_its_buffer_is_refused_before_the_train() -> None:
    # size is the caller's own declaration and the buffer is what actually backs it. A declaration
    # the buffer cannot honour would put padding on the wire that the peer counts as payload.
    comm = _make_comm()
    run(comm.setup())
    assert run(comm.uart_set_into(1, b"abc", 4)) is False
    assert run(comm.uart_set_into(1, None, 3)) is False  # nothing to take the bytes from at all
    assert persisted(comm) == [_e("UART_SIZE_MISMATCH")], persisted(comm)  # the repeat is counted, spending no slot


@_on_poll_rounds
def test_an_answer_the_train_could_never_carry_is_refused_at_its_header() -> None:
    # On the wire rather than in _dest_size() alone: CHUNKS arrives in the answer's first
    # frame, so an expected size the train cannot deliver is refused right there - before a single
    # data chunk is acknowledged, not after the whole transfer has run to completion.
    pair = run(build_pair(get_callback=echo_get(b"ab"), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_get(1, exp_size=PAYLOAD_SIZE + 1))) is None
    assert logged(pair.initiator) == (1, [_e("UART_SIZE_MISMATCH")]), logged(pair.initiator)
    # "Early" is the whole claim, and the wire is what proves it: the GET request went out and
    # nothing else did. Refused later, the initiator would have acknowledged the answer header
    # first and only then discovered the train it had just committed to could not satisfy it.
    assert len(frames(pair.wire_from_initiator(), _FRAME)) == 1, frames(pair.wire_from_initiator(), _FRAME)


@_on_poll_rounds
def test_an_answer_that_exactly_fills_its_train_arrives_intact() -> None:
    # A payload that exactly fills the chunks it needed fills its destination with no trimming left to do.
    payload = bytes(range(PAYLOAD_SIZE))  # exactly one data chunk, fully used
    pair = run(build_pair(get_callback=echo_get(payload), set_callback=accept_set()))
    answer = run(pair.with_listener(pair.initiator.uart_get(2)))
    assert copied_out(answer) == payload, answer


def test_a_set_callback_returning_an_unusable_result_is_treated_like_a_raise() -> None:
    # The callback-return guard on the SET half. The GET half already had this; a set_callback's return is unpacked the
    # same way, so a bare None or a wrong-shaped tuple must be refused rather than indexed into.
    for bad in (None, "yes", (True,), (1, None)):
        pair = Pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=returns(bad))
        assert run(pair.setup()) is True

        async def scenario(link: Pair = pair) -> "tuple[bool, ListenResult]":
            listener = asyncio.create_task(link.responder.uart_listen())
            sent = await link.initiator.uart_set(1, b"ab")
            return sent, await listener

        sent, result = run(scenario())
        assert sent is False, f"{bad!r} should not have been accepted"
        assert result.cmd_id is None


def test_a_declined_set_is_a_distinct_outcome_just_like_a_declined_get() -> None:
    # The SET half: the responder tells its own caller which kind of command it refused, and the
    # peer learns it by timing out - the same shape the GET half already had.
    pair = Pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=returns((False, None)))
    assert run(pair.setup()) is True

    async def scenario() -> "tuple[bool, ListenResult]":
        listener = asyncio.create_task(pair.responder.uart_listen())
        sent = await pair.initiator.uart_set(0x61, b"data")
        return sent, await listener

    sent, result = run(scenario())
    assert sent is False
    assert result.cmd_id is None
    assert result.cmd == _CMD_SET  # which kind was refused is still reported
    assert persisted(pair.responder) == [_w("UART_CMD_DECLINED")], persisted(pair.responder)


def test_a_set_callback_asking_for_more_than_this_train_carries_is_refused() -> None:
    # Legal in the abstract but impossible for the CHUNKS that just arrived - refused at the header
    # rather than after a train that could never have satisfied it. The neighbouring check catches
    # a size no train could ever carry; this one is the per-train bound.
    pair = Pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set(PAYLOAD_SIZE + 1))
    assert run(pair.setup()) is True

    async def scenario() -> bool:
        listener = asyncio.create_task(pair.responder.uart_listen())
        sent = await pair.initiator.uart_set(1, b"ab")  # one data chunk, so PAYLOAD_SIZE at most
        await listener
        return sent

    assert run(scenario()) is False
    # Refused at the header, so the train's own frames were never accepted: one validated frame -
    # the SET header itself. Refused only at the end, the responder would have taken the data
    # chunk in and then discovered it could not have satisfied the size it had already asked for.
    assert pair.responder._valid_frames == 1, pair.responder._valid_frames


def test_a_listener_whose_callbacks_were_cleared_refuses_instead_of_dispatching() -> None:
    # Construction refuses a responder with no callbacks, but they are plain attributes an
    # owner can reassign, so uart_listen() re-checks what it is about to dispatch to.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    pair.responder._get_callback = None
    assert run(pair.responder.uart_listen()).cmd_id is None
    assert persisted(pair.responder) == [_e("BAD_ARG")], persisted(pair.responder)


@_on_poll_rounds
def test_a_refused_train_logs_the_size_its_chunks_declare() -> None:
    # Three data chunks declare 3 x payload_size: the figure each refusal hands the error history, cap and
    # size-mismatch alike, on both ends; four CHUNKS keep every operator swap off the true figure.
    over = bytes(2 * PAYLOAD_SIZE + 1)
    pair = _cap_pair("initiator", over, debug=ERROR_LEVEL)
    with record_prints(pair.initiator.pr) as rec:
        assert run(pair.with_listener(pair.initiator.uart_get(0x25), listener_may_stall=True)) is None
    assert f"answer declares {3 * PAYLOAD_SIZE} bytes, the cap is {2 * PAYLOAD_SIZE}" in rec.text(), rec.text()
    pair = _cap_pair("responder", debug=ERROR_LEVEL)
    with record_prints(pair.responder.pr) as rec:
        assert _set_with_listener(pair, 0x23, over)[0] is False
    assert f"train declares {3 * PAYLOAD_SIZE} bytes, the cap is {2 * PAYLOAD_SIZE}" in rec.text(), rec.text()
    full = bytes(3 * PAYLOAD_SIZE)
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(full), set_callback=accept_set(), debug=ERROR_LEVEL))
    with record_prints(pair.initiator.pr) as rec:
        assert run(pair.with_listener(pair.initiator.uart_get(1, exp_size=len(full) + 1), listener_may_stall=True)) is None
    assert f"expected {len(full) + 1} bytes, the train can carry at most {len(full)}" in rec.text(), rec.text()
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set(len(full) + 1), debug=ERROR_LEVEL))
    with record_prints(pair.responder.pr) as rec:
        assert _set_with_listener(pair, 1, full)[0] is False
    assert f"expected {len(full) + 1} bytes, train can carry at most {len(full)}" in rec.text(), rec.text()


def test_a_set_callback_size_is_bounded_by_the_largest_train_exactly() -> None:
    # -1 is the don't-care size and (CHUNKS_MAX - 1) x payload_size the largest any train declares: one past either
    # end is the callback's fault, while the largest itself only fails this short train's own size check.
    largest = (_const("_CHUNKS_MAX") - 1) * PAYLOAD_SIZE
    for exp_size, sent, errnos in ((-1, True, []), (-2, False, [_e("CALLBACK")]), (largest, False, [_e("UART_SIZE_MISMATCH")]), (largest + 1, False, [_e("CALLBACK")])):
        pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set(exp_size)))
        assert _set_with_listener(pair, 1, b"ab")[0] is sent, exp_size
        assert persisted(pair.responder) == errnos, (exp_size, persisted(pair.responder))


def _floor_comm(payload_size: int, *, crc: "CRC16 | None" = None, baudrate: int = 115200, poll: int = 2, idle: int = 2, timeout: int = 1000, rxbuf: int = 4096) -> UARTComm:
    # One link on its own bus, every receive parameter explicit, for the construction floors (J.6).
    DMA.reset_registry()
    bus = UART(0, tx_pin=0, rx_pin=1, baudrate=baudrate, poll_wait_ms=poll, poll_idle_ms=idle, rxbuf=rxbuf, rx_ring=8192, crc=crc)
    bus.poller = LinkPoller(bus._uart)  # type: ignore[arg-type, assignment]  # never a real select.poll()
    return UARTComm(bus, ROLE_INITIATOR, limits=transfer_limits(payload_size=payload_size, timeout=timeout))


def test_the_receive_floors_hold_their_exact_values() -> None:
    # Each floor from J.6's own terms, on inputs where every term decides: one framed frame (5 + 58 + 2), one poll's bytes
    # (1071 B/s for 9 + 5 ms), the flush hold of 2129 ms over 4 x 100 ms at two frame sizes, and the reply budget.
    assert _floor_comm(58, crc=CRC16(), baudrate=9600)._min_rxbuf() == 65
    assert _floor_comm(1, baudrate=10719, poll=9)._min_rxbuf() == 14
    assert _floor_comm(1, baudrate=10000, poll=9)._min_rxbuf() == 14  # an exact multiple of 1000 bytes: no rounding at all
    assert _floor_comm(37, crc=CRC16(), timeout=100)._min_rx_ring() == 512  # 44 x 6 rounded up
    assert _floor_comm(14, crc=CRC16(), timeout=100)._min_rx_ring() == 128  # 21 x 6 rounded up
    assert _floor_comm(PAYLOAD_SIZE, poll=4, idle=10)._min_timeout() == 39  # 2 x 4 + 10 + the 21 ms GC pause
    for rxbuf, timeout, expected in ((80, 1000, 0), (79, 1000, code("E", "UART_RXBUF")), (80, 27, 0), (80, 26, code("E", "UART_TIMEOUT_PARAM"))):
        assert _floor_comm(PAYLOAD_SIZE, rxbuf=rxbuf, timeout=timeout)._init_errno == expected, (rxbuf, timeout)


def test_the_boot_drain_waits_two_polls_and_a_frame_for_its_first_probe() -> None:
    comm = _floor_comm(PAYLOAD_SIZE, poll=6, idle=6)
    seen: list[int | None] = []
    real = comm._drain

    async def drain(device: UART, first_ms: int | None = None) -> int:
        seen.append(first_ms)
        return await real(device, first_ms)

    comm._drain = drain  # type: ignore[method-assign]
    assert run(comm.setup()) is True
    assert seen == [2 * 6 + _const("_POLL_JITTER_MS")], seen


def test_the_frame_buffers_are_sized_exactly_and_keep_their_size() -> None:
    # A payload of 6 under CRC16 sets bits an OR or XOR of the sizes would merge; a frame built into the TX buffer
    # with a misaligned slice grows it instead of failing, so its length after a SET is the check.
    comm = _floor_comm(6, crc=CRC16())
    assert (len(comm._ack), len(comm._zero), len(comm._cmd_buf)) == (5 + 6 + 2, 6, 1)
    pair = Pair(payload_size=6, get_callback=echo_get(b""), set_callback=accept_set())
    assert run(pair.setup()) is True
    before = len(pair.initiator._tx.get_buf())  # type: ignore[arg-type]
    assert _set_with_listener(pair, 1, b"abc")[0] is True
    assert len(pair.initiator._tx.get_buf()) == before  # type: ignore[arg-type]


def test_frame_buffers_that_could_not_be_allocated_refuse_construction() -> None:
    # The TX and RX frames failing while the smaller scratch buffers succeed still refuses, on the frames alone.
    driver = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS, rxbuf=1024)
    driver.poller = LinkPoller(driver._uart)  # type: ignore[arg-type, assignment]  # never a real select.poll()

    def failing(*_args: object) -> bytearray:
        raise MemoryError("injected for the frame buffers")  # worded clear of the memory gates' markers

    asy_base_classes.bytearray = failing  # type: ignore[attr-defined]
    try:
        comm = UARTComm(driver, ROLE_INITIATOR, limits=transfer_limits())
    finally:
        del asy_base_classes.bytearray  # type: ignore[attr-defined]
    assert len(comm._cmd_buf) == 1  # the scratch group did allocate
    assert comm._init_errno == code("E", "ALLOC")


def test_a_hold_off_one_millisecond_short_of_its_end_still_waits_it_out() -> None:
    comm = _make_comm()
    assert _gate_sleeps(comm, Ticks30Time(1000), comm._resync_window_ms() - 1) == ([1], False)


def test_the_command_id_and_size_arguments_take_exactly_their_ranges() -> None:
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b"v"), set_callback=accept_set()))
    for cmd_id in (0, 0xFF):
        assert _set_with_listener(pair, cmd_id, b"x")[0] is True, cmd_id
    assert run(pair.initiator.uart_set(-1, b"x")) is False
    assert run(pair.with_listener(pair.initiator.uart_get(1, exp_size=-1), listener_may_stall=True)) is None
    assert persisted(pair.initiator) == [_e("BAD_ARG")], persisted(pair.initiator)


def test_an_initiator_asked_to_listen_is_refused_by_role() -> None:
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set()))
    pair.fake_a.feed_rx(b"x")  # a listen let through stops on this byte instead of waiting forever
    assert run(pair.initiator.uart_listen()).cmd_id is None
    assert persisted(pair.initiator) == [_e("UART_ROLE_REFUSED")], persisted(pair.initiator)


def test_a_valid_frame_restarts_the_blind_resync_streak_at_zero() -> None:
    comm = _make_comm()
    comm._blind_resyncs = 1
    comm._note_valid_frame()
    assert comm._blind_resyncs == 0


@_on_poll_rounds
def test_a_train_of_an_even_chunk_count_at_the_cap_is_accepted() -> None:
    pair = _cap_pair("responder")
    pair.responder._max_transfer_bytes = 3 * PAYLOAD_SIZE  # four CHUNKS, three of them data
    assert _set_with_listener(pair, 0x24, bytes(3 * PAYLOAD_SIZE))[0] is True


def test_a_pull_callback_returning_a_count_outside_its_chunk_is_refused() -> None:
    for count in (-1, 5):
        pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set()))
        sent = run(pair.with_listener(pair.initiator.uart_set_stream(1, 4, lambda chunk, buf, n=count: n), listener_may_stall=True))
        assert sent is False, count
        assert persisted(pair.initiator) == [_e("CALLBACK")], (count, persisted(pair.initiator))


@_on_poll_rounds
def test_an_answer_echoing_a_lower_id_is_refused() -> None:
    pair = Pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b"ab"), set_callback=accept_set())
    assert run(pair.setup()) is True
    real_send_train = pair.responder._send_train

    async def answers_an_earlier_question(
        device: UART, cmd_id: int, payload: "bytes | bytearray | memoryview | PieceBuffer | None", total: int, pull: "_PullCallback | None",
    ) -> bool:
        return await real_send_train(device, cmd_id - 1, payload, total, pull)

    pair.responder._send_train = answers_an_earlier_question  # type: ignore[method-assign]
    assert run(pair.with_listener(pair.initiator.uart_get(0x40))) is None
    assert persisted(pair.initiator) == [_e("UART_GET_ID_MISMATCH")], persisted(pair.initiator)


@_on_poll_rounds
def test_a_wrong_kind_of_frame_mid_train_is_reported_as_its_own_fault() -> None:
    # A GET frame where chunk 2 of an answer was due keeps the validator's code rather than a generic invalid frame.
    pair = Pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(bytes(2 * PAYLOAD_SIZE)), set_callback=accept_set())
    assert run(pair.setup()) is True
    real_write = pair.responder._write_frame_with_ack

    async def get_at_chunk_two(device: UART, cmd: int, chunks: int, cur_chunk: int, data: "bytes | bytearray | memoryview | None", size: int) -> bool:
        return await real_write(device, _CMD_GET if cur_chunk == 2 else cmd, chunks, cur_chunk, data, size)

    pair.responder._write_frame_with_ack = get_at_chunk_two  # type: ignore[method-assign]
    assert run(pair.with_listener(pair.initiator.uart_get(1), listener_may_stall=True)) is None
    assert persisted(pair.initiator) == [_e("UART_WRONG_KIND")], persisted(pair.initiator)


def test_a_wrong_kind_of_frame_as_the_first_answer_is_reported_as_its_own_fault() -> None:
    # The answer's header keeps the validator's code too, not the generic invalid-frame one.
    pair = Pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(bytes(2 * PAYLOAD_SIZE)), set_callback=accept_set())
    assert run(pair.setup()) is True
    real_write = pair.responder._write_frame_with_ack

    async def get_at_chunk_one(device: UART, cmd: int, chunks: int, cur_chunk: int, data: "bytes | bytearray | memoryview | None", size: int) -> bool:
        return await real_write(device, _CMD_GET if cur_chunk == 1 else cmd, chunks, cur_chunk, data, size)

    pair.responder._write_frame_with_ack = get_at_chunk_one  # type: ignore[method-assign]
    assert run(pair.with_listener(pair.initiator.uart_get(1), listener_may_stall=True)) is None
    assert persisted(pair.initiator) == [_e("UART_WRONG_KIND")], persisted(pair.initiator)


def test_a_data_chunk_claiming_an_earlier_index_is_refused() -> None:
    # A frame numbered 1 where chunk 2 was due is out of order even though a first chunk of that shape is well formed.
    pair = Pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set())
    assert run(pair.setup()) is True
    real_write = pair.initiator._write_frame_with_ack

    async def first_again(device: UART, cmd: int, chunks: int, cur_chunk: int, data: "bytes | bytearray | memoryview | None", size: int) -> bool:
        if cur_chunk == 2:
            return await real_write(device, cmd, chunks, 1, b"x", 1)
        return await real_write(device, cmd, chunks, cur_chunk, data, size)

    pair.initiator._write_frame_with_ack = first_again  # type: ignore[method-assign]
    assert run(pair.with_listener(pair.initiator.uart_set(1, bytes(2 * PAYLOAD_SIZE)), listener_may_stall=True)) is False
    assert persisted(pair.responder)[:1] == [_e("UART_FRAME_INVALID")], persisted(pair.responder)


def test_the_boot_drain_reports_what_it_dropped_and_is_silent_when_it_dropped_nothing() -> None:
    for stale, expected in ((b"\x01\x02\x03", [("UART_B", "Drained", 3, "stale bytes at setup")]), (b"", [])):
        pair = Pair(get_callback=echo_get(b"ok"), set_callback=accept_set())
        pair.responder.pr.set_level(3)  # the once-level line
        pair.fake_b.feed_rx(stale)
        with record_prints(pair.responder.pr) as rec:
            assert run(pair.responder.setup()) is True
        assert [line for line in rec.lines if "Drained" in line] == expected, rec.lines


@_on_poll_rounds
def test_a_train_overshooting_its_expected_size_is_caught_before_the_copy() -> None:
    # The overshoot check names itself; past it, the copy into the sized destination would refuse under another text.
    for answer, exp_size in ((bytes(2 * PAYLOAD_SIZE), PAYLOAD_SIZE + 1), (b"x", 0)):
        pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(answer), set_callback=accept_set(), debug=ERROR_LEVEL))
        with record_prints(pair.initiator.pr) as rec:
            assert run(pair.with_listener(pair.initiator.uart_get(1, exp_size=exp_size), listener_may_stall=True)) is None
        assert f"train overshoots expected size {exp_size}" in rec.text(), rec.text()


@_on_poll_rounds
def test_a_push_callback_sees_each_chunk_at_its_own_length_and_only_true_accepts() -> None:
    source = bytes(range(2 * PAYLOAD_SIZE + 3))
    seen: list[bytes] = []

    def push(chunk: int, buf: memoryview) -> bool:
        seen.append(bytes(buf))
        return True

    pair = run(build_pair(get_callback=echo_get(source), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_get_stream(1, push))) == len(source)
    assert [len(chunk) for chunk in seen] == [PAYLOAD_SIZE, PAYLOAD_SIZE, 3], seen
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(source), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_get_stream(1, lambda chunk, buf: 1), listener_may_stall=True)) is None
    assert persisted(pair.initiator) == [_e("CALLBACK")], persisted(pair.initiator)


@_on_poll_rounds
def test_an_answer_filling_its_destination_exactly_lands_in_place() -> None:
    source = bytes(range(2 * PAYLOAD_SIZE))
    dest = bytearray(len(source))
    pair = run(build_pair(get_callback=echo_get(source), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_get_into(1, dest))) == len(source)
    assert (len(dest), bytes(dest)) == (len(source), source)


def test_a_resync_counts_the_bytes_a_failed_read_dropped_with_the_drained_ones() -> None:
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set(), debug=ERROR_LEVEL))
    pair.fake_a.feed_rx(b"xyz")
    pair.driver_a.discarded_bytes += 3  # 3 + 3: a sum, never a bitwise mix of the two counts

    async def scenario() -> None:
        async with pair.driver_a as device:
            await pair.initiator._resync(device)

    with record_prints(pair.initiator.pr) as rec:
        run(scenario())
    assert rec.lines == [("UART_A", "Resyncing the link, drained", 6, "bytes")], rec.lines


def test_a_delimited_frame_of_the_wrong_length_counts_exactly_its_own_bytes() -> None:
    bus = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS, rxbuf=1024, framing=FramingCOBS(64))
    bus.poller = LinkPoller(bus._uart)  # type: ignore[arg-type, assignment]  # never a real select.poll()
    fake_of(bus).rx_rate = float("inf")  # fed bytes land at once, not on the fake clock
    comm = UARTComm(bus, ROLE_INITIATOR, limits=transfer_limits())
    assert run(comm.setup()) is True

    async def scenario() -> int:
        short = bytearray(b"\x01\x02\x03\x04\x05")
        encoded = await FramingCOBS(64).encode_into(short, len(short))
        assert encoded is not None
        async with bus as device:
            fake_of(bus).feed_rx(bytes(encoded))
            assert await comm._read_frame(device, TIMEOUT_MS) is False
        return comm._take_discarded()

    assert run(scenario()) == 5


def test_a_codec_one_byte_short_of_a_frame_is_refused_at_every_payload_size() -> None:
    # Payloads of 6 and 3 under CRC16 set bits a merged sum would lose.
    for payload_size in (6, 3):
        frame = 5 + payload_size + CRC16().length()
        for size, expected in ((frame - 1, code("E", "UART_CODEC_SIZE")), (frame, 0)):
            bus = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS, rxbuf=1024, crc=CRC16(), framing=FramingCOBS(size))
            bus.poller = LinkPoller(bus._uart)  # type: ignore[arg-type, assignment]  # never a real select.poll()
            assert UARTComm(bus, ROLE_INITIATOR, limits=transfer_limits(payload_size=payload_size))._init_errno == expected, (payload_size, size)


@_on_poll_rounds
def test_a_set_from_a_read_only_buffer_is_sent() -> None:
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert _set_with_listener(pair, 1, memoryview(b"abc"))[0] is True  # type: ignore[arg-type]


def test_a_stream_without_a_declared_total_is_refused() -> None:
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.initiator.uart_set_stream(1, None, lambda chunk, buf: 0)) is False  # type: ignore[arg-type]
    assert persisted(pair.initiator) == [_e("BAD_ARG")], persisted(pair.initiator)


@_on_poll_rounds
def test_a_pull_callback_calling_back_in_is_refused_instead_of_deadlocking() -> None:
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    nested: list[bool] = []

    async def pull(chunk: int, buf: memoryview) -> int:
        nested.append(await pair.initiator.uart_set(9, b"x"))
        return len(buf)

    assert run(pair.with_listener(pair.initiator.uart_set_stream(1, 4, pull))) is True
    assert nested == [False]
    assert persisted(pair.initiator) == [_e("UART_REENTRANT")], persisted(pair.initiator)


@_on_poll_rounds
def test_a_pull_callback_may_short_fill_the_final_chunk() -> None:
    # Only a non-final short supply aborts; the last chunk carries what the callback had.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_set_stream(1, PAYLOAD_SIZE + 4, lambda chunk, buf: 2 if chunk == 3 else len(buf)))) is True


def test_a_callback_result_of_one_mapped_item_is_refused_like_any_malformed_result() -> None:
    # Its length is checked before any lookup, so a mapping missing key 1 is refused rather than raising KeyError.
    assert UARTComm._pair({0: True}) is None


@_on_poll_rounds
def test_a_get_answered_with_no_payload_delivers_nothing() -> None:
    pair = run(build_pair(get_callback=echo_get(None), set_callback=accept_set()))
    assert copied_out(run(pair.with_listener(pair.initiator.uart_get(1)))) == b""


def fail_write_after(fake: "FakeUART", successes: int) -> None:
    # machine.py's own write_limit is a fixed per-call cap; these paths need the Nth write of an
    # exchange to fail instead, which is what a TX path dying mid-transaction actually looks like.
    # None is the real rp2 return: its internal per-byte timeout hit before anything was sent.
    real = fake.write
    left = [successes]

    def counted(buf: object) -> "int | None":
        if left[0] <= 0:
            return None
        left[0] -= 1
        return real(buf)

    fake.write = counted  # type: ignore[method-assign]


@_on_poll_rounds
def test_a_write_failing_at_each_point_of_a_get_reports_and_resyncs() -> None:
    # Every writefrom() in the module is checked, and one GET passes through six: the request, its ACK, the
    # answer's header frame, the initiator's ACK for that, a mid-train ACK and the final one. All six report
    # UART_WRITE_FAILED and resync - a silent no-op write is what desynchronises the two sides.
    def get_with_a_failed_write(side: str, successes: int, answer: bytes) -> "tuple[PieceBuffer | None, tuple[int, list[str]], bool]":
        pair = Pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(answer), set_callback=accept_set())
        assert run(pair.setup()) is True
        initiating = side == "initiator"
        fail_write_after(pair.fake_a if initiating else pair.fake_b, successes)
        # A write cut at any point can leave the responder's round unfinished; that is the case under test.
        got = run(pair.with_listener(pair.initiator.uart_get(1), listener_may_stall=True))
        failing = pair.initiator if initiating else pair.responder
        return got, logged(failing), failing._holdoff_active

    long_answer = bytes(PAYLOAD_SIZE + 1)  # three chunks, so there is a mid-train ACK to lose
    cases = (
        ("initiator", 0, b"ab", "the GET request itself"),
        ("responder", 0, b"ab", "the ACK for that request"),
        ("responder", 1, b"ab", "the answer's own header frame"),
        ("initiator", 1, b"ab", "the ACK for that header"),
        ("initiator", 2, b"ab", "the final ACK of a two-chunk answer"),
        ("initiator", 2, long_answer, "a mid-train ACK of a three-chunk answer"),
    )
    for side, successes, answer, what in cases:
        got, log, resynced = get_with_a_failed_write(side, successes, answer)
        assert got is None, what
        assert log == (1, [_e("UART_WRITE_FAILED")]), (what, log)  # the failing side's one entry
        assert resynced is True, what  # every fault also resyncs, without exception


def test_a_responder_that_cannot_acknowledge_a_set_reports_and_resyncs() -> None:
    # The SET half of the same rule: the ACK for a SET's header is the one write a responder makes
    # before it has even asked its callback, so its failure must not read as a refused command.
    pair = Pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set())
    assert run(pair.setup()) is True
    fail_write_after(pair.fake_b, 0)

    async def scenario() -> "tuple[bool, ListenResult]":
        listener = asyncio.create_task(pair.responder.uart_listen())
        sent = await pair.initiator.uart_set(1, b"ab")
        return sent, await listener

    sent, result = run(scenario())
    assert sent is False
    assert result.cmd is None  # _LISTEN_FAILED, not a refusal: nothing was ever asked
    assert persisted(pair.responder) == [_e("UART_WRITE_FAILED")], persisted(pair.responder)


@_on_poll_rounds
def test_a_peer_answering_a_different_question_is_refused() -> None:
    # Over the wire: the answer's first chunk echoes the command id, and an echo that does not
    # match is a desynced or confused peer - accepting it would hand the caller another command's
    # data under the id it actually asked for.
    pair = Pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b"ab"), set_callback=accept_set())
    assert run(pair.setup()) is True
    real_send_train = pair.responder._send_train

    async def answers_the_wrong_question(
        device: UART, cmd_id: int, payload: "bytes | bytearray | memoryview | PieceBuffer | None", total: int, pull: "_PullCallback | None",
    ) -> bool:
        return await real_send_train(device, (cmd_id + 1) & 0xFF, payload, total, pull)

    pair.responder._send_train = answers_the_wrong_question  # type: ignore[method-assign]
    assert run(pair.with_listener(pair.initiator.uart_get(0x40))) is None
    assert persisted(pair.initiator) == [_e("UART_GET_ID_MISMATCH")], persisted(pair.initiator)


class _StarvedAlloc:
    # Shadows asy_uart_comm.py's module-global `bytearray` - tests/'s usual reassign-a-module-name
    # mocking pointed at an allocation (SPECIFICATION.md Part E.4). Armed and one-shot, since every
    # degraded path allocates too; `skip` names the allocation to starve by position, not by count.
    def __init__(self, err: Exception | None = None) -> None:
        self.err = MemoryError("starved") if err is None else err
        self.skip = 0
        self.armed = False
        self.fired = 0

    def __call__(self, *args: int) -> bytearray:
        if self.armed:
            if self.skip:
                self.skip -= 1
            else:
                self.armed = False
                self.fired += 1
                raise self.err
        return bytearray(*args)

    def __enter__(self) -> "_StarvedAlloc":
        asy_uart_comm.bytearray = self  # type: ignore[attr-defined]
        return self

    def __exit__(self, *exc: object) -> None:
        asy_uart_comm.bytearray = bytearray  # type: ignore[attr-defined]

    def arm(self, skip: int = 0) -> None:
        self.skip = skip
        self.armed = True


def test_a_scratch_allocation_that_fails_during_construction_refuses_the_object() -> None:
    # The real MemoryError behind the hand-starved refusal above, which substitutes _allocate()
    # wholesale and so never reaches its except clause: the three scratch buffers are guarded as
    # one group, and a heap that gives out between them leaves zero-length ones behind.
    with _StarvedAlloc() as starved:
        starved.arm()
        comm = _make_comm()
    assert starved.fired == 1
    assert comm._init_errno == code("E", "ALLOC")
    assert run(comm.setup()) is False


def test_a_failed_scratch_allocation_logs_its_own_text() -> None:
    # The logger carries the caught error's text, not only the construction errno, so the memory gates read it at
    # the error level the load tests log at.
    err = MemoryError("injected for the comm scratch")  # worded clear of the memory gates' markers
    with _StarvedAlloc(err) as starved, record_prints() as rec:
        starved.arm()
        comm = _make_comm(log=LogConfig(None, 4, ERROR_LEVEL))
    assert comm._init_errno == code("E", "ALLOC")
    assert rec.lines == [("UART", "Scratch buffer allocation failed:", err), ("UART", "Construction failed, errno", code("E", "ALLOC"))]


def test_every_internal_buffer_read_rechecks_rather_than_indexing_none() -> None:
    # J.8 below the public entry points. The frame read, the ACK scratch, the drain and the
    # stream region each fetch their buffer again and answer with their own sentinel, because an
    # AttributeError here would land in the middle of a transaction in a never-raise module.
    def pull(chunk: int, buf: memoryview) -> int:
        return 0

    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    comm = pair.responder
    bus = comm._uart
    assert bus is not None
    comm._tx._buf = None
    comm._rx._buf = None
    comm._ack = bytearray(0)

    async def internals() -> "tuple[bool, bool, int, int | None]":
        async with bus as device:
            return (
                await comm._read_frame(device, 10),
                await comm._send_ack(device, 1),
                await comm._drain(device, first_ms=1),
                await comm._pull_chunk(device, pull, 2, 4, is_last=False),
            )

    frame, ack, drained, pulled = run(internals())
    assert frame is False
    assert ack is False
    assert drained == 0
    assert pulled is None
    # _pull_chunk aborts mid-train, so it resyncs like any other fault - the drain reads through
    # the same missing buffer and returns 0 rather than raising, which is the point.
    assert persisted(comm) == [_e("ALLOC")], persisted(comm)


def test_a_cancelled_transaction_still_releases_the_re_entrancy_flag() -> None:
    # _busy is cleared in a finally rather than on the return path, so a task cancelled while holding the
    # bus - a supervisor restart, or clear() unsticking a wedged link - does not leave the instance refusing
    # every later call as re-entrant. The flag is not the lock: `async with` releases that, not this.
    def pull(chunk: int, buf: memoryview) -> int:
        return 0

    pair = run(build_pair(get_callback=echo_get(b"v"), set_callback=accept_set()))
    initiator = pair.initiator
    bus = initiator._uart
    assert bus is not None
    pair.link.direction_from(pair.fake_b).silent = True  # nothing answers, so every call parks

    async def cancel_midway(work: "Coroutine[object, object, object]") -> None:
        task = asyncio.create_task(work)
        # Waited for rather than assumed: cancelling a task that had not started yet would leave
        # _busy False for the trivial reason and read as a pass without testing anything.
        assert await wait_for_value(bus.session_lock.locked, True, _INSIDE_LOCK_LIMIT_MS), "the transaction was not in flight when cancelled"
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:  # expected; anything else is a real failure
            pass

    for work in (
        initiator.uart_set(1, b"x"),
        initiator.uart_set_stream(1, 4, pull),
        initiator.uart_get(1),
        initiator.uart_get_into(1, bytearray(16)),
    ):
        run(cancel_midway(work))
        assert initiator._busy is False, work
        # The lock is the more serious of the two: a leaked one is a permanently dead link, and it
        # would otherwise show only as the next iteration timing out rather than as a named failure.
        assert bus.session_lock.locked() is False, work


def test_cancelling_at_each_await_leaves_no_lock_or_busy_flag() -> None:
    # Each path cancelled after 0, 1, 2, ... turns on a fresh pair, every sleep a bare yield so a turn is one await: both
    # ends come back free. A count that cancelled with a session lock held proves the sweep reached the transaction.
    current: list[Pair] = []
    inside = [False]
    held = [0]

    async def build() -> Pair:
        current[:] = [await build_pair(get_callback=echo_get(b"v"), set_callback=accept_set())]
        inside[0] = False
        return current[0]

    async def turn() -> None:
        await asyncio.sleep(0)
        inside[0] = current[0].driver_a.session_lock.locked() or current[0].driver_b.session_lock.locked()

    def invariants(pair: Pair) -> None:
        held[0] += inside[0]
        for comm in (pair.initiator, pair.responder):
            assert comm._busy is False, comm.name + " is still marked busy"
            assert comm._in_resync is False, comm.name + " is still inside a resync"
        assert_unlocked(initiator=pair.driver_a.session_lock, responder=pair.driver_b.session_lock)

    async def paired(own: "Coroutine[object, object, T]", other: "Coroutine[object, object, U]") -> "tuple[T, U]":
        # The other end's call is a task cancelled at the same turn, never drained: an idle listener has no deadline.
        peer = asyncio.create_task(other)
        try:
            mine = await own
        except asyncio.CancelledError:
            peer.cancel()
            try:
                await peer
            except asyncio.CancelledError:  # expected; anything else is a real failure
                pass
            raise
        return mine, await peer

    async def set_path(pair: Pair) -> None:
        sent, _ = await paired(pair.initiator.uart_set(1, bytes(range(1, PAYLOAD_SIZE + 5))), pair.responder.uart_listen())
        assert sent is True

    async def get_path(pair: Pair) -> None:
        got, _ = await paired(pair.initiator.uart_get(1), pair.responder.uart_listen())
        assert copied_out(got) == b"v"

    async def listen_path(pair: Pair) -> None:
        heard, got = await paired(pair.responder.uart_listen(), pair.initiator.uart_get(1))
        assert (heard.cmd_id, copied_out(got)) == (1, b"v")

    with PollRoundClock() as clock:
        clock.pace(real=False)
        for name, path in (("uart_set", set_path), ("uart_get", get_path), ("uart_listen", listen_path)):
            held[0] = 0
            turns = cancel_at_each_await(build, path, invariants, turn=turn)
            assert held[0] > 0, f"{name}: no cancel in its {turns} turns landed with a session lock held"


def test_two_declined_ids_in_rotation_do_not_refill_the_history_either() -> None:
    # Alternating declined ids are one code, W56: one slot, every refusal counted (C.7.1).
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=returns((False, None)), set_callback=accept_set()))
    for _ in range(6):
        for cmd_id in (0x42, 0x43):
            assert run(pair.with_listener(pair.initiator.uart_get(cmd_id))) is None
    assert persisted(pair.responder) == [_w("UART_CMD_DECLINED")], persisted(pair.responder)
    assert run(pair.responder.get_error_counter())[pair.responder.name]["ErrCount"] == 12

    assert run(pair.with_listener(pair.initiator.uart_get(0x44))) is None
    assert persisted(pair.responder) == [_w("UART_CMD_DECLINED")], persisted(pair.responder)
    run(pair.responder.reset_error_counter())
    assert run(pair.with_listener(pair.initiator.uart_get(0x42))) is None
    assert persisted(pair.responder) == [_w("UART_CMD_DECLINED")], persisted(pair.responder)


@_on_poll_rounds
def test_a_pull_callback_failing_mid_train_quiesces_like_any_other_fault() -> None:
    # Chunk 1 is already sent and acknowledged by the time a pull callback is first asked for anything, so
    # every abort here leaves the peer mid-train: it drains for 1.5 x timeout while this side, without a
    # hold-off, is free to transmit into that window, where the drain swallows a real payload as a fault.
    def aborting_pull(kind: str) -> "_PullCallback":
        def pull(chunk: int, buf: memoryview) -> int:
            if chunk != 2:
                return len(buf)
            if kind == "short":
                return 1  # a short non-final chunk: UART_STREAM_SHORT
            if kind == "bool":
                return True  # not a byte count, and not an int on this runtime either (F.1)
            raise ValueError("callback exploded")  # CALLBACK through the guarded dispatch

        return pull

    for kind, errno in (("short", _e("UART_STREAM_SHORT")), ("bool", _e("CALLBACK")), ("raise", _e("CALLBACK"))):
        pair = Pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set())
        assert run(pair.setup()) is True

        async def scenario(link: Pair = pair, how: str = kind) -> bool:
            listener = asyncio.create_task(link.responder.uart_listen())
            try:
                return await link.initiator.uart_set_stream(0x50, 2 * PAYLOAD_SIZE, aborting_pull(how))
            finally:
                listener.cancel()
                try:
                    await listener
                except asyncio.CancelledError:  # expected; anything else is a real failure
                    pass

        assert run(scenario()) is False, kind
        assert persisted(pair.initiator) == [errno], (kind, persisted(pair.initiator))
        assert pair.initiator._holdoff_active is True, kind

# ---------------------------------------------------------------------------
# Conformance with the legacy BSEC use case (legacy/dev_drivers/asy_bsec_driver.py)
# ---------------------------------------------------------------------------
# A demonstration, deliberately not a constraint - the module is standalone and this use case
# constrains nothing about its design (SPECIFICATION.md Part J.1). Sizes and command ids are the
# ones legacy/dev_drivers/sensortask-dev.py actually deployed.


_BSEC_GET_MEASUREMENTS = 0x20
_BSEC_GET_STATE = 0x21
_BSEC_GET_SYSTEM_STATE = 0x22
_BSEC_SET_START = 0x30
_BSEC_SET_STATE = 0x31
_BSEC_SET_RESET = 0x32
_BSEC_SET_TEMP_COMP = 0x33
_BSEC_SET_DEBUG = 0x34
_BSEC_DATAFIELDS = 13
_BSEC_STATE_SIZE = 221
_BSEC_PAYLOAD_SIZE = 20  # BME688_Reader's own default, not this module's
# "<" pins the layout: the Unix port is 64-bit, so a native "L" is 8 bytes there and 4 on the
# rp2040 - the legacy code's bare "bbbbL" against a hardcoded size of 8 only holds on the target.
_BSEC_SYSTEM_STATE = struct.pack("<bbbbL", 0, 0, 0, 0, 12345)
_BSEC_FIELD_VALUES = [1.5] * _BSEC_DATAFIELDS + [1, 1]  # the trailing pair is valid/new_data
_BSEC_MEASUREMENTS = struct.pack("<" + _BSEC_DATAFIELDS * "f" + "HH", *_BSEC_FIELD_VALUES)
_BSEC_STATE = bytes((i * 7) & 0xFF for i in range(_BSEC_STATE_SIZE))


@_on_poll_rounds
def test_the_legacy_bsec_command_set_still_runs_end_to_end() -> None:
    # All five shapes the legacy driver used, opcode and payload kept separate, every transaction
    # initiated from this side only (SPECIFICATION.md Part J.1). clear() is included because the
    # legacy reset ran SET -> wait -> clear -> read status, and the hold-off must not break that.
    answers = {
        _BSEC_GET_SYSTEM_STATE: _BSEC_SYSTEM_STATE,
        _BSEC_GET_MEASUREMENTS: _BSEC_MEASUREMENTS,
        _BSEC_GET_STATE: _BSEC_STATE,
    }
    accepted = (_BSEC_SET_START, _BSEC_SET_STATE, _BSEC_SET_RESET, _BSEC_SET_TEMP_COMP, _BSEC_SET_DEBUG)
    received: dict[int, bytes] = {}

    def peer_get(cmd_id: int) -> "tuple[bool, bytes | None]":
        return cmd_id in answers, answers.get(cmd_id)

    def peer_set(cmd_id: int) -> "tuple[bool, None]":
        return cmd_id in accepted, None

    pair = Pair(payload_size=_BSEC_PAYLOAD_SIZE, get_callback=peer_get, set_callback=peer_set)
    assert run(pair.setup()) is True
    bme = pair.initiator

    async def peer() -> None:
        while True:  # an idle uart_listen() waits forever by design, so the task is cancelled out
            result = await pair.responder.uart_listen()
            got = copied_out(result.payload)
            if result.cmd_id is not None and got is not None:
                received[result.cmd_id] = got

    async def system_status() -> "tuple[int, ...] | None":
        res = copied_out(await bme.uart_get(_BSEC_GET_SYSTEM_STATE, exp_size=len(_BSEC_SYSTEM_STATE)))
        return None if res is None else struct.unpack("<bbbbL", res)

    async def scenario() -> "dict[str, object]":
        listener = asyncio.create_task(peer())
        out: dict[str, object] = {}
        try:
            out["status"] = await system_status()
            out["start"] = await bme.uart_set(_BSEC_SET_START, None)  # a command with no payload
            measurements = copied_out(await bme.uart_get(_BSEC_GET_MEASUREMENTS, exp_size=(4 * _BSEC_DATAFIELDS) + 4))
            out["measurements"] = None if measurements is None else struct.unpack("<" + _BSEC_DATAFIELDS * "f" + "HH", measurements)
            out["temp_comp"] = await bme.uart_set(_BSEC_SET_TEMP_COMP, struct.pack("<l", 21500))
            sized = await bme.uart_get(_BSEC_GET_STATE, exp_size=_BSEC_STATE_SIZE)
            out["state_sized"] = copied_out(sized)
            dont_care = await bme.uart_get(_BSEC_GET_STATE)  # the FRAM size was not always known
            out["state_dont_care"] = copied_out(dont_care)
            out["set_state"] = await bme.uart_set(_BSEC_SET_STATE, _BSEC_STATE)
            out["debug"] = await bme.uart_set(_BSEC_SET_DEBUG, struct.pack("<b", 1))
            out["reset"] = await bme.uart_set(_BSEC_SET_RESET, None)
            await bme.clear()  # the legacy reset sequence's own unstick, hold-off and all
            out["status_after_clear"] = await system_status()
        finally:
            listener.cancel()
            try:
                await listener
            except asyncio.CancelledError:  # expected; anything else is a real failure
                pass
        return out

    out = run(scenario())
    assert out["status"] == (0, 0, 0, 0, 12345), out["status"]
    assert out["start"] is True
    assert out["measurements"] == tuple(_BSEC_FIELD_VALUES), out["measurements"]
    assert out["temp_comp"] is True
    assert out["state_sized"] == _BSEC_STATE, "a 221-byte answer must arrive byte-identical"
    assert out["state_dont_care"] == _BSEC_STATE, "and identically without a declared size"
    assert out["set_state"] is True
    assert out["debug"] is True
    assert out["reset"] is True
    assert out["status_after_clear"] == (0, 0, 0, 0, 12345), "clear() must not break what follows"
    # The opcode reached the peer as its own field, and the payload arrived beside it intact.
    assert received[_BSEC_SET_STATE] == _BSEC_STATE
    assert struct.unpack("<l", received[_BSEC_SET_TEMP_COMP])[0] == 21500
    assert _BSEC_SET_START not in received, "a payload-less command carries no payload"


@_on_poll_rounds
def test_the_two_spellings_the_boards_own_uart_script_used_still_work() -> None:
    # legacy/dev_drivers/ext_uart.py, the exploratory script found on the board, exercised two shapes
    # the BSEC driver does not: a GET declaring an expected size of exactly zero - an answer that must be
    # empty, a different claim from "don't care" - and a SET whose payload is an empty bytearray, not None.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set(0)))
    empty = run(pair.with_listener(pair.initiator.uart_get(0x3C, exp_size=0)))
    assert empty is not None and len(empty) == 0, empty  # empty, not None (J.9)

    async def scenario() -> bool:
        listener = asyncio.create_task(pair.responder.uart_listen())
        sent = await pair.initiator.uart_set(0x30, bytearray())
        await listener
        return sent

    assert run(scenario()) is True, "an empty bytearray is as good a payload as None"

    # And the rejection half: a peer answering a zero-size GET with data is refused, not delivered.
    loud = run(build_pair(get_callback=echo_get(b"data"), set_callback=accept_set()))
    assert run(loud.with_listener(loud.initiator.uart_get(0x3C, exp_size=0))) is None


def test_the_legacy_bsec_bus_parameters_meet_every_floor_but_one() -> None:
    # The one value a legacy-faithful port has to change: the deployed rxbuf of 32 clears J.6's 27-byte whole-frame floor
    # but not its 80-byte per-poll floor. Kept rather than relaxed (agent, 2026-09-13), a drain
    # must survive a peer that does not stop (SPECIFICATION.md Part J.1).
    def deployed(rxbuf: int) -> UARTComm:
        bus = UART(0, tx_pin=0, rx_pin=1, baudrate=115200, rxbuf=rxbuf, poll_wait_ms=2, poll_idle_ms=50, crc=CRC16())
        bus.poller = LinkPoller(bus._uart)  # type: ignore[arg-type, assignment]
        return UARTComm(bus, ROLE_INITIATOR, limits=transfer_limits(payload_size=_BSEC_PAYLOAD_SIZE, timeout=1000))

    assert deployed(256)._min_rxbuf() == 80
    assert deployed(32)._init_errno == code("E", "UART_RXBUF"), "the deployed value is refused, not accepted quietly"
    assert deployed(64)._init_errno == code("E", "UART_RXBUF")
    assert deployed(128)._init_errno == 0
    # Everything else the legacy link declared is accepted unchanged: 115200 baud, a 1000ms reply
    # budget, payload_size 20, and a CRC16 underneath the protocol.
    assert deployed(128)._payload_size == _BSEC_PAYLOAD_SIZE


def test_a_drain_that_cannot_run_clears_the_previous_drains_verdict() -> None:
    # _drain()'s verdict outlives the call - the resync that called it reads it afterwards - so it is
    # cleared before the early return, not after. A construction whose RX buffer failed is the only
    # way to reach that return, and it must not hand the next resync the last drain's answer.
    comm = _make_comm()
    comm._drain_bound_hit = True
    comm._rx = RegionBuffer(-1)  # a failed allocation, which is what hands its owner None
    assert comm._rx.get_buf() is None  # the early return really is the path taken
    assert run(comm._drain(comm._uart)) == 0  # type: ignore[arg-type]
    assert comm._drain_bound_hit is False


def test_an_ack_arriving_at_a_listener_is_logged_as_the_wrong_kind() -> None:
    # A listener expects a GET or a SET; any other legal command is a frame of the wrong kind, not a malformed one.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    bus = pair.responder._uart
    assert bus is not None

    async def scenario() -> ListenResult:
        ack = build_frame(cmd=_CMD_ACK, size=0, chunks=1, cur=1)
        encoded = await bus.framing.encode_into(ack, len(ack))
        assert encoded is not None
        pair.fake_b.feed_rx(bytes(encoded))
        return await pair.responder.uart_listen()

    assert run(scenario()).cmd_id is None
    assert persisted(pair.responder) == [_e("UART_WRONG_KIND")], persisted(pair.responder)


def test_a_raising_uart_listen_is_logged_and_the_loop_backs_off_and_keeps_listening() -> None:
    # uart_listen() breaking its never-raise contract: logged as E UNEXPECTED, the loop backs off and listens once more; a
    # C-stack overflow is also recorded for the supervisor, a routine error not.
    for error, fatal in ((OSError(5), False), (stack_overflow(), True)):
        comm = _make_comm(role=ROLE_RESPONDER, get_callback=echo_get(b""), set_callback=accept_set())
        assert run(comm.setup()) is True
        calls = [0]

        async def raising(error: BaseException = error, calls: "list[int]" = calls) -> ListenResult:
            calls[0] += 1
            raise error

        comm.uart_listen = raising  # type: ignore[assignment, method-assign]
        recorder = _SleepRecorder(0)

        async def scenario(comm: UARTComm = comm, recorder: _SleepRecorder = recorder) -> bool:
            task = comm.start_asy_listen()
            while len(recorder.delays) < 2:
                await asyncio.sleep_ms(_RECORDER_POLL_MS)
            alive = not task.done()
            task.cancel()
            return alive

        try:
            assert run(scenario()) is True, error
        finally:
            recorder.restore()
        assert calls[0] >= 2, (error, calls)
        assert recorder.delays[:2] == [comm._backoff_initial_ms, comm._backoff_initial_ms * 2], recorder.delays
        assert run(comm.get_error_counter())[comm.name]["ErrNum"][-1] == code("E", "UNEXPECTED"), error
        assert fatal_reported() is fatal, error
        asy_print_log._fatal = False  # microtest fails a test that leaves it set


class _RefusingPieceBuffer(PieceBuffer):
    # Rebound as the module's PieceBuffer: a receive destination whose write_at() refuses every piece.
    def write_at(self, offset: int, data: "bytes | bytearray | memoryview") -> bool:
        return False


@_on_poll_rounds
def test_a_received_piece_its_destination_refuses_fails_the_transfer_as_a_size_mismatch() -> None:
    # The copy guard faults the train and the GET fails; the responder, its train cut after the first piece, waits
    # out an acknowledgement that never comes.
    payload = bytes(range(2 * PAYLOAD_SIZE))
    pair = run(build_pair(limits=transfer_limits(chunk_bytes=4), get_callback=echo_get(payload), set_callback=accept_set()))
    asy_uart_comm.PieceBuffer = _RefusingPieceBuffer  # type: ignore[misc]
    try:
        got = run(pair.with_listener(pair.initiator.uart_get(1), listener_may_stall=True))
    finally:
        _real_pieces()
    assert got is None
    errnums = run(pair.initiator.get_error_counter())[pair.initiator.name]["ErrNum"]
    assert code("E", "UART_SIZE_MISMATCH") in errnums, errnums



def _framed_bus(poll_ms: int = 2) -> UART:
    # COBS over CRC16: a codec and a checksum that both add bytes, so every frame-size formula shows its terms.
    DMA.reset_registry()
    bus = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=poll_ms, poll_idle_ms=poll_ms, rxbuf=1024, rx_ring=1024, framing=FramingCOBS(128), crc=CRC16())
    bus.poller = LinkPoller(bus._uart)  # type: ignore[arg-type, assignment]  # never a real select.poll()
    return bus


def test_the_receive_floors_and_buffers_count_header_payload_and_crc_once() -> None:
    # 5 + 121 + 2 = 128 bytes before framing, 130 after: the rxbuf floor and the ACK scratch hold one framed frame, and
    # at a 400 ms timeout the ring holds two of them, 260 bytes rounded up to 512 (256 would lose the last four).
    comm = UARTComm(_framed_bus(), ROLE_INITIATOR, limits=transfer_limits(payload_size=121, timeout=400))
    assert comm._uart is not None
    assert comm._uart.framing.max_encoded(128) == 130
    assert comm._min_rxbuf() == 130
    assert comm._min_rx_ring() == 512
    assert len(comm._ack) == 130


def test_the_ring_floor_adds_the_header_to_the_payload_and_crc() -> None:
    # 5 + 7 + 2 = 14 bytes, 16 framed; a 32 ms timeout admits 16 re-initiations: 17 frames are 272 bytes, a 512-byte ring.
    comm = UARTComm(_framed_bus(), ROLE_INITIATOR, limits=transfer_limits(payload_size=7, timeout=32))
    assert comm._min_rx_ring() == 512


def test_the_ring_floor_counts_each_re_initiation_a_flush_hold_admits() -> None:
    # At a 50 ms timeout one 2,129 ms flush hold admits 2129 // (4 x 50) = 10 re-initiations: eleven 13-byte frames are
    # 143 bytes, a 256-byte ring.
    assert _make_comm(timeout=50)._min_rx_ring() == 256


def test_the_timeout_floor_is_two_polls_plus_the_idle_poll_plus_the_gc_pause() -> None:
    # 2 x 3 + 3 + 21 = 30 ms: a timeout of 30 constructs, one of 29 is refused.
    def comm(timeout: int) -> UARTComm:
        DMA.reset_registry()
        bus = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=3, poll_idle_ms=3, rxbuf=1024, rx_ring=1024)
        bus.poller = LinkPoller(bus._uart)  # type: ignore[arg-type, assignment]
        return UARTComm(bus, ROLE_INITIATOR, limits=transfer_limits(timeout=timeout))

    assert comm(30)._init_errno == 0
    assert comm(29)._init_errno == code("E", "UART_TIMEOUT_PARAM")


def test_a_refused_payload_size_allocates_only_header_sized_buffers() -> None:
    # The size cannot be trusted, so nothing is sized from it: the frame buffers stay five-byte ones and exist.
    comm = _make_comm(payload_size=1 << 20)
    assert comm._init_errno == code("E", "UART_PAYLOAD_SIZE")
    tx, rx = comm._tx.get_buf(), comm._rx.get_buf()
    assert tx is not None and rx is not None
    assert (len(tx), len(rx), len(comm._ack)) == (5, 5, 5)


def test_a_short_frame_leaves_the_tx_buffer_at_its_allocated_length() -> None:
    comm = _make_comm()
    buf = comm._tx.get_buf()
    assert buf is not None
    allocated = len(buf)
    for size in (0, 1, PAYLOAD_SIZE - 1, PAYLOAD_SIZE):
        assert comm._prepare_tx(1, _CMD_SET, 2, 2, b"\xcc" * size, size) is True
        assert len(buf) == allocated, size


def test_setup_drains_for_two_polls_plus_the_jitter_first() -> None:
    # The boot drain's first probe waits 2 x 3 + 5 = 11 ms: a peer's frame in flight lands inside it.
    comm = _make_comm(uart=_framed_bus(3))
    seen: list[int | None] = []
    original = comm._drain

    async def recording_drain(device: UART, first_ms: int | None = None) -> int:
        seen.append(first_ms)
        return await original(device, first_ms)

    comm._drain = recording_drain  # type: ignore[method-assign]
    assert run(comm.setup()) is True
    assert seen == [11], seen


def test_setup_reports_a_drain_only_when_it_drained_something() -> None:
    def drained_lines(stale: bytes) -> "list[tuple[object, ...]]":
        comm = _make_comm()
        comm.pr.set_level(4)
        fake_of(comm._uart).feed_rx(stale)  # type: ignore[arg-type]
        with record_prints(comm.pr) as rec:
            assert run(comm.setup()) is True
        return [line for line in rec.lines if "Drained" in line]

    assert drained_lines(b"\x01\x02\x03") == [("UART", "Drained", 3, "stale bytes at setup")]
    assert drained_lines(b"") == []


def _even_cap_pair(cap_side: str, answer: bytes = b"", *, debug: int | None = None) -> Pair:
    # A three-payload cap: a train at it is four chunks, an even count.
    pair = _cap_pair(cap_side, answer, debug=debug)
    (pair.responder if cap_side == "responder" else pair.initiator)._max_transfer_bytes = 3 * PAYLOAD_SIZE
    return pair


@_on_poll_rounds
def test_a_train_at_a_cap_of_an_even_chunk_count_is_accepted() -> None:
    payload = bytes(range(3 * PAYLOAD_SIZE))
    sent, result = _set_with_listener(_even_cap_pair("responder"), 0x24, payload)
    assert sent is True
    assert copied_out(result.payload) == payload
    pair = _even_cap_pair("initiator", payload)
    assert copied_out(run(pair.with_listener(pair.initiator.uart_get(0x26)))) == payload


@_on_poll_rounds
def test_an_over_cap_refusal_logs_the_declared_size_and_the_cap() -> None:
    # Four chunks declare 3 x 8 = 24 bytes against a 16-byte cap, in either direction.
    pair = _cap_pair("responder", debug=ERROR_LEVEL)
    with record_prints(pair.responder.pr) as rec:
        _set_with_listener(pair, 0x23, bytes(2 * PAYLOAD_SIZE + 1))
    assert "train declares 24 bytes, the cap is 16" in rec.text(), rec.text()
    pair = _cap_pair("initiator", bytes(2 * PAYLOAD_SIZE + 1), debug=ERROR_LEVEL)
    with record_prints(pair.initiator.pr) as rec:
        run(pair.with_listener(pair.initiator.uart_get(0x25), listener_may_stall=True))
    assert "answer declares 24 bytes, the cap is 16" in rec.text(), rec.text()


@_on_poll_rounds
def test_a_set_callback_size_past_the_largest_train_is_its_own_fault() -> None:
    # 254 payloads is the largest train: one byte more is the callback's impossible size, 254 payloads themselves a
    # size this two-chunk train cannot carry, logged with what it can.
    def errno_for(want: int) -> "tuple[list[str], str]":
        pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set(want), debug=ERROR_LEVEL))
        with record_prints(pair.responder.pr) as rec:
            _set_with_listener(pair, 0x27, b"x")
        return persisted(pair.responder), rec.text()

    assert errno_for(254 * PAYLOAD_SIZE + 1)[0] == [_e("CALLBACK")]
    errnos, text = errno_for(254 * PAYLOAD_SIZE)
    assert errnos == [_e("UART_SIZE_MISMATCH")], errnos
    assert f"expected {254 * PAYLOAD_SIZE} bytes, train can carry at most 8" in text, text


@_on_poll_rounds
def test_a_get_into_a_destination_of_exactly_the_answer_size_is_filled() -> None:
    payload = bytes(range(3 * PAYLOAD_SIZE))
    pair = run(build_pair(get_callback=echo_get(payload), set_callback=accept_set()))
    dest = bytearray(len(payload))
    assert run(pair.with_listener(pair.initiator.uart_get_into(1, dest))) == len(payload)
    assert bytes(dest) == payload


@_on_poll_rounds
def test_a_streamed_get_expecting_nothing_pushes_no_byte_of_a_non_empty_answer() -> None:
    pushed: list[int] = []

    def push(chunk: int, buf: memoryview) -> bool:
        pushed.append(len(buf))
        return True

    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b"x"), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_get_stream(1, push, 0), listener_may_stall=True)) is None
    assert pushed == []
    assert persisted(pair.initiator) == [_e("UART_SIZE_MISMATCH")], persisted(pair.initiator)


@_on_poll_rounds
def test_a_resync_reports_drained_and_read_dropped_bytes_as_one_sum() -> None:
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set(), debug=ERROR_LEVEL))
    pair.fake_a.feed_rx(b"xyz")
    pair.driver_a.discarded_bytes += 1  # one byte a failed frame read dropped since setup

    async def scenario() -> None:
        async with pair.driver_a as device:
            await pair.initiator._resync(device)

    with record_prints(pair.initiator.pr) as rec:
        run(scenario())
    assert rec.lines == [("UART_A", "Resyncing the link, drained", 4, "bytes")], rec.lines


@_on_poll_rounds
def test_a_streamed_get_pushes_each_chunk_s_own_bytes() -> None:
    answer = bytes(range(2 * PAYLOAD_SIZE + 3))
    pushed: list[bytes] = []

    def push(chunk: int, buf: memoryview) -> bool:
        pushed.append(bytes(buf))
        return True

    pair = run(build_pair(get_callback=echo_get(answer), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_get_stream(1, push))) == len(answer)
    assert pushed == [answer[0:PAYLOAD_SIZE], answer[PAYLOAD_SIZE : 2 * PAYLOAD_SIZE], answer[2 * PAYLOAD_SIZE :]], pushed


@_on_poll_rounds
def test_a_get_expecting_more_than_the_answer_carries_logs_what_it_can() -> None:
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b"x"), set_callback=accept_set(), debug=ERROR_LEVEL))
    with record_prints(pair.initiator.pr) as rec:
        assert run(pair.with_listener(pair.initiator.uart_get(1, 3 * PAYLOAD_SIZE), listener_may_stall=True)) is None
    assert persisted(pair.initiator) == [_e("UART_SIZE_MISMATCH")], persisted(pair.initiator)
    assert f"expected {3 * PAYLOAD_SIZE} bytes, the train can carry at most {PAYLOAD_SIZE}" in rec.text(), rec.text()


class _WrappingOverrunDevice:
    # The overrun counter wraps from its cap to 0 inside the first read, then two bytes arrive.
    def __init__(self) -> None:
        self.rx_overruns = COUNTER_CAP
        self.reads = 0

    async def readinto(self, buf: bytearray, nbytes: int, timeout_ms: int = -1) -> int | None:
        self.reads += 1
        if self.reads == 1:
            self.rx_overruns = 0
            return None
        return 2 if self.reads == 2 else None


def test_a_drain_keeps_reading_after_an_overrun_that_wrapped_the_counter() -> None:
    device = _WrappingOverrunDevice()
    assert run(_make_comm()._drain(device)) == 2  # type: ignore[arg-type]  # the two members _drain() reads
    assert device.reads == 3


@_on_poll_rounds
def test_command_id_zero_is_a_valid_command_in_both_directions() -> None:
    # Each call may stall its listener: a refused id never sends the frame that would end it.
    pair = run(build_pair(get_callback=echo_get(b"hi"), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_set(0, b"ab"), listener_may_stall=True)) is True
    assert copied_out(run(pair.with_listener(pair.initiator.uart_get(0), listener_may_stall=True))) == b"hi"
    assert persisted(pair.initiator) == [], persisted(pair.initiator)


def test_a_size_of_minus_one_is_refused_rather_than_read_as_any_size() -> None:
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.initiator.uart_get(1, -1)) is None
    assert run(pair.initiator.uart_set_into(1, b"ab", -1)) is False
    assert persisted(pair.initiator) == [_e("BAD_ARG")], persisted(pair.initiator)


def test_a_codec_one_byte_below_a_frame_whose_header_and_crc_share_bits_is_refused() -> None:
    # 5 + 9 + 2 = 16 bytes: the boundary at a payload where the sum is not the header's bits merged in.
    frame = 5 + 9 + CRC16().length()
    for size, expected in ((frame - 1, code("E", "UART_CODEC_SIZE")), (frame, 0)):
        bus = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS, rxbuf=1024, crc=CRC16(), framing=FramingCOBS(size))
        bus.poller = LinkPoller(bus._uart)  # type: ignore[arg-type, assignment]  # never a real select.poll()
        assert UARTComm(bus, ROLE_INITIATOR, limits=transfer_limits(payload_size=9))._init_errno == expected, size


def test_a_chunk_repeating_an_earlier_index_is_invalid_even_with_the_expected_uid() -> None:
    comm = _make_comm()
    assert comm._validate(build_frame(uid=2, chunks=3, cur=1), _CMD_SET, 2, 3, 2) == code("E", "UART_FRAME_INVALID")


def test_a_chunk_with_an_earlier_uid_is_invalid_even_at_the_expected_index() -> None:
    comm = _make_comm()
    assert comm._validate(build_frame(uid=1, chunks=3, cur=2, size=PAYLOAD_SIZE), _CMD_SET, 2, 3, 2) == code("E", "UART_FRAME_INVALID")


@_on_poll_rounds
def test_a_train_interrupted_by_an_ack_persists_the_wrong_kind() -> None:
    # The fault names what _validate() found, not a generic invalid frame.
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set()))
    bus = pair.responder._uart
    assert bus is not None

    async def scenario() -> ListenResult:
        for frame in (build_frame(uid=0, chunks=3, cur=1), build_frame(uid=1, cmd=_CMD_ACK, size=0, chunks=1, cur=1)):
            encoded = await bus.framing.encode_into(frame, len(frame))
            assert encoded is not None
            pair.fake_b.feed_rx(bytes(encoded))
        return await pair.responder.uart_listen()

    assert run(scenario()).cmd_id is None
    assert persisted(pair.responder) == [_e("UART_WRONG_KIND")], persisted(pair.responder)


def test_the_padding_scratch_is_exactly_one_payload() -> None:
    assert len(_make_comm()._zero) == PAYLOAD_SIZE
    assert len(_make_comm(payload_size=7)._zero) == 7  # 12 - 5, where 12 ^ 5 would be 9
    assert len(_make_comm()._cmd_buf) == 1  # the command id is one byte


@_on_poll_rounds
def test_a_wrong_length_frame_adds_exactly_its_decoded_bytes_to_the_discard_count() -> None:
    # The driver drops nothing itself here: the five bytes the codec decoded are the whole count.
    bus = UART(0, tx_pin=0, rx_pin=1, poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS, rxbuf=1024, framing=FramingCOBS(64))
    bus.poller = LinkPoller(bus._uart)  # type: ignore[arg-type, assignment]  # never a real select.poll()
    fake_of(bus).rx_rate = float("inf")
    comm = UARTComm(bus, ROLE_INITIATOR, limits=transfer_limits())
    assert run(comm.setup()) is True

    async def scenario() -> int:
        short = bytearray(b"\x01\x02\x03\x04\x05")
        encoded = await FramingCOBS(64).encode_into(short, len(short))
        assert encoded is not None
        async with bus as device:
            fake_of(bus).feed_rx(bytes(encoded))
            assert await comm._read_frame(device, TIMEOUT_MS) is False
        return comm._take_discarded()

    assert run(scenario()) == 5
    assert bus.discarded_bytes == 0


def _bus(**kw: int) -> UART:
    bus = UART(0, tx_pin=0, rx_pin=1, **kw)  # type: ignore[arg-type]  # the driver's own int keywords
    bus.poller = LinkPoller(bus._uart)  # type: ignore[arg-type, assignment]  # never a real select.poll()
    return bus


def test_the_rxbuf_floor_counts_one_poll_interval_of_bytes_per_second_over_1000() -> None:
    # At 460,800 baud and a 5 ms poll, (46,080 x 10) // 1000 = 460 bytes arrive per poll interval plus jitter.
    comm = _make_comm(uart=_bus(baudrate=460800, poll_wait_ms=5, poll_idle_ms=5, rxbuf=1024, rx_ring=1024))
    assert comm._min_rxbuf() == 460


def test_an_rxbuf_of_exactly_the_floor_is_accepted() -> None:
    floor = _make_comm()._min_rxbuf()
    for rxbuf, expected in ((floor, 0), (floor - 1, code("E", "UART_RXBUF"))):
        comm = _make_comm(uart=_bus(poll_wait_ms=POLL_WAIT_MS, poll_idle_ms=POLL_WAIT_MS, rxbuf=rxbuf, rx_ring=1024))
        assert comm._init_errno == expected, rxbuf


def test_a_bad_timeout_is_reported_ahead_of_a_bad_poll_rate() -> None:
    # The timeout's own range is checked first: a negative one names itself, a positive one too short defers to the poll rate.
    for timeout, expected in ((-5, "UART_TIMEOUT_PARAM"), (0, "UART_TIMEOUT_PARAM"), (1, "UART_POLL_RATE")):
        comm = _make_comm(timeout=timeout, uart=_bus(poll_wait_ms=_const("_POLL_WAIT_MAX_MS") + 1, poll_idle_ms=POLL_WAIT_MS, rxbuf=1024, rx_ring=1024))
        assert comm._init_errno == code("E", expected), timeout


@_on_poll_rounds
def test_a_streamed_set_may_short_fill_its_final_chunk() -> None:
    def pull(chunk: int, buf: memoryview) -> int:
        buf[:] = bytes(len(buf))
        return len(buf) if chunk == 2 else 2

    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    sent, result = _stream_with_listener(pair, PAYLOAD_SIZE + 3, pull)
    assert sent is True
    assert copied_out(result.payload) == bytes(PAYLOAD_SIZE + 2)


@_on_poll_rounds
def test_a_pull_callback_returning_minus_one_is_a_callback_fault() -> None:
    def pull(chunk: int, buf: memoryview) -> int:
        return -1

    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_set_stream(0x50, 2 * PAYLOAD_SIZE, pull), listener_may_stall=True)) is False
    assert persisted(pair.initiator) == [_e("CALLBACK")], persisted(pair.initiator)


@_on_poll_rounds
def test_a_get_answered_with_no_payload_delivers_no_bytes() -> None:
    pair = run(build_pair(get_callback=echo_get(None), set_callback=accept_set()))
    assert copied_out(run(pair.with_listener(pair.initiator.uart_get(1)))) == b""


def test_a_construction_with_an_unknown_role_exposes_no_task() -> None:
    assert _make_comm(role="zzz").get_task_starters() == []


@_on_poll_rounds
def test_a_push_callback_answering_one_rather_than_true_rejects_the_chunk() -> None:
    def push(chunk: int, buf: memoryview) -> bool:
        return 1  # type: ignore[return-value]  # an int equal to True, never True itself

    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b"abc"), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_get_stream(1, push), listener_may_stall=True)) is None
    assert persisted(pair.initiator) == [_e("CALLBACK")], persisted(pair.initiator)


def test_a_streamed_set_needs_a_total_size() -> None:
    def pull(chunk: int, buf: memoryview) -> int:
        return len(buf)

    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.initiator.uart_set_stream(1, None, pull)) is False  # type: ignore[arg-type]  # the refused input
    assert persisted(pair.initiator) == [_e("BAD_ARG")], persisted(pair.initiator)


def test_a_missing_frame_buffer_fails_the_readiness_check_whatever_the_scratch_buffers() -> None:
    comm = _make_comm()
    comm._tx = RegionBuffer(-1)  # a failed allocation, which is what hands its owner None
    assert comm._buffers_ready(PAYLOAD_SIZE) is False


@_on_poll_rounds
def test_a_pull_callback_claiming_more_than_its_region_is_a_callback_fault() -> None:
    def pull(chunk: int, buf: memoryview) -> int:
        return len(buf) + 1

    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_set_stream(0x50, 2 * PAYLOAD_SIZE, pull), listener_may_stall=True)) is False
    assert persisted(pair.initiator) == [_e("CALLBACK")], persisted(pair.initiator)


def test_a_short_frame_zeroes_its_whole_padding_at_a_payload_of_seven() -> None:
    comm = _make_comm(payload_size=7)
    buf = comm._tx.get_buf()
    assert buf is not None
    buf[5:12] = b"\xff" * 7  # a previous frame's payload
    room = len(buf)
    assert comm._prepare_tx(0, _CMD_SET, 2, 2, b"a", 1) is True
    assert bytes(buf[5:12]) == b"a" + bytes(6)
    assert len(buf) == room  # a mis-sized padding slice resizes the bytearray rather than raising


def test_a_refused_timeout_backs_off_from_a_one_millisecond_base() -> None:
    for timeout in (-5, 0):
        comm = _make_comm(timeout=timeout)
        assert comm._init_errno == code("E", "UART_TIMEOUT_PARAM"), timeout
        assert comm._backoff_max_ms == _const("_BACKOFF_MAX_MULT"), timeout
        assert comm._backoff_initial_ms == 1, timeout  # never a zero-delay retry


def test_an_initiator_calling_uart_listen_is_refused_by_role() -> None:
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.initiator.uart_listen()).cmd is None
    assert persisted(pair.initiator) == [_e("UART_ROLE_REFUSED")], persisted(pair.initiator)


def _answering(pair: Pair, answer: "Callable[[UART, int], Coroutine[object, object, bool]]") -> None:
    async def send_train(
        device: UART, cmd_id: int, payload: "bytes | bytearray | memoryview | PieceBuffer | None", total: int, pull: "_PullCallback | None",
    ) -> bool:
        return await answer(device, cmd_id)

    pair.responder._send_train = send_train  # type: ignore[method-assign]


@_on_poll_rounds
def test_a_peer_answering_a_lower_numbered_question_is_refused() -> None:
    pair = Pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b"ab"), set_callback=accept_set())
    assert run(pair.setup()) is True
    real_send_train = pair.responder._send_train
    _answering(pair, lambda device, cmd_id: real_send_train(device, cmd_id - 1, b"ab", 2, None))
    assert run(pair.with_listener(pair.initiator.uart_get(0x40))) is None
    assert persisted(pair.initiator) == [_e("UART_GET_ID_MISMATCH")], persisted(pair.initiator)


@_on_poll_rounds
def test_an_ack_answering_a_get_persists_the_wrong_kind() -> None:
    pair = Pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b"ab"), set_callback=accept_set())
    assert run(pair.setup()) is True
    _answering(pair, lambda device, cmd_id: pair.responder._send_ack(device, 0))
    assert run(pair.with_listener(pair.initiator.uart_get(0x40))) is None
    assert persisted(pair.initiator) == [_e("UART_WRONG_KIND")], persisted(pair.initiator)


@_on_poll_rounds
def test_a_resync_resets_the_framing_codec() -> None:
    comm = _make_comm(uart=_framed_bus())
    assert run(comm.setup()) is True
    bus = comm._uart
    assert bus is not None
    calls: list[int] = []
    real = bus.resync_framing

    def counting() -> None:
        calls.append(1)
        real()

    bus.resync_framing = counting  # type: ignore[method-assign]

    async def scenario() -> None:
        async with bus as device:
            await comm._resync(device)

    run(scenario())
    assert calls == [1]


@_on_poll_rounds
def test_a_streamed_set_holds_the_busy_flag_while_it_pulls() -> None:
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    busy: list[bool] = []

    def pull(chunk: int, buf: memoryview) -> int:
        busy.append(pair.initiator._busy)
        return len(buf)

    sent, _ = _stream_with_listener(pair, 2, pull)
    assert sent is True
    assert busy == [True]


@_on_poll_rounds
def test_set_into_sends_from_a_read_only_memoryview() -> None:
    # A source is only read: the writability check that refuses a read-only destination never applies to it.
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_set_into(0x33, memoryview(b"ab")), listener_may_stall=True)) is True
    assert persisted(pair.initiator) == [], persisted(pair.initiator)



@_on_poll_rounds
def test_a_streamed_get_stops_before_pushing_the_chunk_that_overshoots() -> None:
    # Two payloads answered against an expected one: the second chunk would carry the total to 16, past 8.
    pushed: list[int] = []

    def push(chunk: int, buf: memoryview) -> bool:
        pushed.append(len(buf))
        return True

    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(bytes(2 * PAYLOAD_SIZE)), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_get_stream(1, push, PAYLOAD_SIZE), listener_may_stall=True)) is None
    assert pushed == [PAYLOAD_SIZE], pushed
    assert persisted(pair.initiator) == [_e("UART_SIZE_MISMATCH")], persisted(pair.initiator)


def test_a_hold_off_with_one_millisecond_left_still_waits_it() -> None:
    comm = _make_comm()
    assert _gate_sleeps(comm, Ticks30Time(1000), comm._resync_window_ms() - 1) == ([1], False)


def test_the_timeout_ceiling_is_an_integer() -> None:
    # rp2's float is single precision: a float ceiling of 89,478,485.33 rounds to 89,478,488 and admits three timeouts past it.
    assert isinstance(_make_comm()._max_timeout(), int)


def test_a_ring_floor_of_exactly_a_power_of_two_is_that_power() -> None:
    # 5 + 7 + 2 = 14 bytes, 16 framed; a 34 ms timeout admits 15 re-initiations: 16 frames are exactly 256 bytes.
    assert UARTComm(_framed_bus(), ROLE_INITIATOR, limits=transfer_limits(payload_size=7, timeout=34))._min_rx_ring() == 256


def test_the_ring_floor_counts_whole_re_initiations_and_one_frame() -> None:
    # 5 + 1 + 2 = 8 bytes, 10 framed; 2129 // 180 = 11 re-initiations at 45 ms: 12 frames are 120 bytes, a 128-byte ring.
    assert UARTComm(_framed_bus(), ROLE_INITIATOR, limits=transfer_limits(payload_size=1, timeout=45))._min_rx_ring() == 128


def test_the_rxbuf_floor_is_an_integer_count_of_whole_bytes() -> None:
    # (46,080 x 13) // 1000 = 599 at 460,800 baud and an 8 ms poll; rp2's float would make a fractional floor.
    floor = _make_comm(uart=_bus(baudrate=460800, poll_wait_ms=8, poll_idle_ms=8, rxbuf=1024, rx_ring=1024))._min_rxbuf()
    assert floor == 599
    assert isinstance(floor, int)


@_on_poll_rounds
def test_the_size_mismatch_logs_carry_three_chunk_trains_capacity() -> None:
    # Two data chunks carry 16 bytes: both directions log that against an expected 24.
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set(3 * PAYLOAD_SIZE), debug=ERROR_LEVEL))
    with record_prints(pair.responder.pr) as rec:
        _set_with_listener(pair, 0x27, bytes(2 * PAYLOAD_SIZE))
    assert f"expected {3 * PAYLOAD_SIZE} bytes, train can carry at most {2 * PAYLOAD_SIZE}" in rec.text(), rec.text()
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(bytes(2 * PAYLOAD_SIZE)), set_callback=accept_set(), debug=ERROR_LEVEL))
    with record_prints(pair.initiator.pr) as rec:
        run(pair.with_listener(pair.initiator.uart_get(1, 3 * PAYLOAD_SIZE), listener_may_stall=True))
    assert f"expected {3 * PAYLOAD_SIZE} bytes, the train can carry at most {2 * PAYLOAD_SIZE}" in rec.text(), rec.text()


@_on_poll_rounds
def test_a_set_callback_size_of_minus_two_is_a_callback_fault() -> None:
    # Only -1 means any size; another negative is a malformed answer, never a second spelling of it.
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set(-2)))
    _set_with_listener(pair, 0x27, b"x")
    assert persisted(pair.responder) == [_e("CALLBACK")], persisted(pair.responder)


@_on_poll_rounds
def test_command_ids_end_at_255_and_start_at_0() -> None:
    pair = run(build_pair(get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.with_listener(pair.initiator.uart_set(255, b"ab"), listener_may_stall=True)) is True
    pair = run(build_pair(timeout=_SHORT_REPLY_TIMEOUT_MS, get_callback=echo_get(b""), set_callback=accept_set()))
    assert run(pair.initiator.uart_set(-1, b"ab")) is False
    assert persisted(pair.initiator) == [_e("BAD_ARG")], persisted(pair.initiator)


if __name__ == "__main__":
    import microtest

    microtest.run(globals())
