"""UDPSocket: connect, send and receive with readiness waits and timeouts, the malformed-input sentinels, retries and
self-healing, and the logged failures."""

import asyncio

# The stubs cover asyncio's public API only; this test reads the private core module's task queue.
import asyncio.core as asyncio_core  # type: ignore[import-not-found]
import select
import socket
import sys
import time

sys.path.insert(0, "digital_twin/unixport")  # the Unix-port UDP address shim (SPECIFICATION.md F.7 row 1)

import _unix_port_udp_addr_shim
from _async_harness import run
from _cancel_sweep import SocketLedger, assert_unlocked, cancel_at_each_await
from _fake_time import DrivenTime
from _fast_sleep import FastAsyncSleep
from _port_bands import PortAllocator
from _recording_print import record_prints
from _src_const import src_int
from _udp_port_redirect import redirect_udp_port
from _unix_port_udp_addr_shim import patch_asy_udp_socket_for_unix_port

import asy_udp_socket
from asy_dns_client import DNS_UDP_MAX
from asy_print_log import PrintLog
from asy_udp_socket import UDPSocket

# UDPSocket takes plain (host, port) tuples; on this Unix build the shim resolves them (once, class-wide).
patch_asy_udp_socket_for_unix_port()

try:
    from typing import TYPE_CHECKING
except ImportError:  # typing isn't available on the real MicroPython test interpreter
    TYPE_CHECKING = False

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Iterator
    from types import ModuleType
    from typing import NoReturn, TypeVar

    T = TypeVar("T")

_RECV_EMPTY_TIMEOUT_MS = 50
_PEER_RECV_TIMEOUT_MS = 1000
_PEER_POLL_MS = 5
_REPLY_TIMEOUT_MS = 500
_SPOOF_WAIT_MS = 150
_KERNEL_QUEUE_S = 0.05
_RECV_TIMEOUT_MS = 200
_IN_TIME_DELAY_MS = 40
_IN_TIME_TIMEOUT_MS = 300
_TOO_LATE_DELAY_MS = 300
_TOO_LATE_TIMEOUT_MS = 100
_READY_EMPTY_TIMEOUT_MS = 80
_TASK_PARK_S = 0.05
_ICMP_DELIVERY_S = 0.2
_ICMP_RECV_TIMEOUT_MS = 5000
_ICMP_ELAPSED_MAX_MS = 1000
_LONG_REPLY_TIMEOUT_MS = 1000
_UNREACHABLE_TIMEOUT_MS = 500
_NO_SENDER_TIMEOUT_MS = 100
_FIRST_ATTEMPT_S = 0.1
_RETRY_CYCLE_MAX_MS = 5000
_DEADLINE_CANCEL_ROUNDS = 10  # the rounds after a deadline passes a cancel is tried at: its whole handling


_HOST = "127.0.0.1"
# This file's own band of tests/_port_bands.py: files run concurrently, and a UDP collision is a silent timeout.
_PORTS = PortAllocator("asy_udp_socket")


def _arms_off_target(make_exc: "Callable[[str], BaseException]", logger: "PrintLog | None", *, expect_line: bool) -> "list[tuple[str, object, list[str]]]":
    # Every arm whose result is not its sentinel, or whose console lines are not the one expected line (or none),
    # as (name, result, lines); each arm runs from this synchronous scope, its socket given `logger`.
    wrong = []
    for arm, scenario, sentinel in _ARMS:
        with record_prints() as recorder:
            got = run(scenario(make_exc(arm), logger))
        lines = recorder.text().splitlines()
        if got != sentinel or lines != (["DNS UDPSocket: injected for " + arm] if expect_line else []):
            wrong.append((arm, got, lines))
    return wrong


def _make_addr() -> tuple[str, int]:  # a fresh loopback port per call, so tests never contend for the same address
    return (_HOST, _make_port())


def _make_port() -> int:  # a fresh port number only, for tests that build their own addr tuples
    return _PORTS.next()


async def _ntp_shaped_fetch(addr: tuple[str, int], timeout_ms: int) -> "tuple[bool, bytes | None, bool]":
    # asy_ntp_client.py's _fetch_ntp_reply() shape: no reply is awaited for a request that was not sent, and
    # the teardown runs in finally. Returns (sent, reply, torn down); no except here, so any raise fails the test.
    ntp_request = b"\x1b" + bytearray(47)
    cli = UDPSocket(addr, mode="client")
    msg: bytes | None = None
    try:
        sent = await cli.write(ntp_request, timeout_ms=timeout_ms) is not None
        if sent:
            msg, _ = await cli.recvfrom(_NTP_RECV_BUF, timeout_ms=timeout_ms)
    finally:
        torn_down = await cli.disconnect()
    return sent, msg, torn_down


def _raw(addr: tuple[str, int]) -> tuple[str, int]:
    # This Unix build's raw socket takes getaddrinfo()'s opaque sockaddr, never a tuple (SPECIFICATION.md F.7
    # row 1): only _AdversarialPeer's own socket uses it, every UDPSocket gets the plain tuple.
    return socket.getaddrinfo(addr[0], addr[1])[0][-1]  # type: ignore[return-value]


def _record_ready_sleeps(timeout_ms: int, stop_after: int = 0) -> "list[int]":
    # ready(POLLIN) on a bound socket nothing ever reaches; a wait with no deadline ends at the recorder's stop_after.
    recorder = _RecordingAsyncio(asy_udp_socket.asyncio, stop_after)
    asy_udp_socket.asyncio = recorder  # type: ignore[assignment]
    try:
        sock = UDPSocket(_make_addr(), mode="server")
        try:
            run(sock.ready(select.POLLIN, timeout_ms=timeout_ms))
            assert not stop_after, "ready() returned with nothing to read and no deadline"
        except _EnoughRoundsError:
            pass
        finally:
            run(sock.disconnect())
    finally:
        asy_udp_socket.asyncio = recorder._real
    return recorder.sleep_ms_calls


def _unbindable_addr() -> tuple[str, int]:
    # 10.255.255.254 is never a local interface address in this environment, so bind() there
    # raises OSError(EADDRNOTAVAIL) - a deterministic forced bind() failure. A same-port "blocker"
    # socket would not work: SO_REUSEADDR, set by _connect() itself, lets a second UDP socket bind.
    return ("10.255.255.254", 51999)


# The shipped values, read from source (tests/_src_const.py).
_RETRY_BACKOFF_MS: int = src_int("src/asy_udp_socket.py", "_RETRY_BACKOFF_MS")
_POLL_WAIT_MS: int = src_int("src/asy_udp_socket.py", "_POLL_WAIT_MS")
_POLL_IDLE_MS: int = src_int("src/asy_udp_socket.py", "_POLL_IDLE_MS")
_NTP_RECV_BUF = 1024  # asy_ntp_client.py _fetch_ntp_reply()'s receive size


# ---------------------------------------------------------------------------
# __init__ configuration: every valid combination, plus single and multiple invalid parameter
# recombinations. These only construct the object: no socket call happens until _connect() runs.
# ---------------------------------------------------------------------------


def test_init_accepts_every_valid_mode() -> None:
    for mode in ("client", "server"):
        sock = UDPSocket(("127.0.0.1", 12345), mode=mode)
        assert sock._mode == mode
        assert sock.connected is False
        assert sock._sock is None


def test_init_rejects_a_pre_resolved_sockaddr() -> None:
    # src/ only ever hands over (host, port) tuples; this build's opaque sockaddr is the address shim's
    # business, so a bytes or bytearray address fails at construction like any other non-tuple.
    resolved = socket.getaddrinfo("127.0.0.1", 51500)[0][-1]
    for sockaddr in (bytes(resolved), bytearray(resolved)):  # type: ignore[arg-type]
        try:
            UDPSocket(sockaddr, mode="server")  # type: ignore[arg-type]
            raise AssertionError(f"expected TypeError for addr={sockaddr!r}")
        except TypeError:
            pass


def test_init_rejects_malformed_addr_tuple() -> None:
    # Bug: a malformed addr tuple (right shape, wrong element types) used to raise an uncaught
    # TypeError from deep inside _connect()'s sock.connect()/bind() call - confirmed directly,
    # bypassing every except OSError clause in the file. Fixed: validated eagerly here.
    for bad_addr in (
        (12345, 80),  # host not a str
        ("127.0.0.1", "80"),  # port not an int
        ("127.0.0.1",),  # wrong length
        ("127.0.0.1", 80, 0, 0),  # wrong length
        (),
    ):
        try:
            UDPSocket(bad_addr, mode="client")  # type: ignore[arg-type]
            raise AssertionError(f"expected TypeError for addr={bad_addr!r}")
        except TypeError:
            pass


def test_init_rejects_addr_of_the_wrong_type_entirely() -> None:
    for bad_addr in (None, 12345, "127.0.0.1", ["127.0.0.1", 80], 3.14, b"\x00" * 16):
        try:
            UDPSocket(bad_addr, mode="client")  # type: ignore[arg-type]
            raise AssertionError(f"expected TypeError for addr={bad_addr!r}")
        except TypeError:
            pass


def test_init_rejects_multiple_invalid_parameters_at_once() -> None:
    # Multiple invalid parameters together must still fail cleanly - not silently succeed, not
    # crash with something other than ValueError/TypeError.
    try:
        UDPSocket(("bad", "addr", "shape"), mode="bogus")  # type: ignore[arg-type]
        raise AssertionError("expected an exception for all-invalid parameters")
    except (TypeError, ValueError):
        pass

    try:
        UDPSocket(12345, mode="nope")  # type: ignore[arg-type]
        raise AssertionError("expected an exception for addr+mode both invalid")
    except (TypeError, ValueError):
        pass

    try:
        UDPSocket(None, mode=42)  # type: ignore[arg-type]
        raise AssertionError("expected an exception for addr+mode both invalid, mode not even a str")
    except (TypeError, ValueError):
        pass


# ---------------------------------------------------------------------------
# Lazy connect + basic client/server round trip
# ---------------------------------------------------------------------------


def test_fresh_client_and_server_round_trip() -> None:
    # Every I/O method must call ready() (which lazily binds/connects via _connect()) before ever
    # touching self._sock - a fresh object must actually send/receive, not return None forever.
    addr = _make_addr()

    async def scenario() -> tuple[int | None, bytes | None, bytes | None]:
        server = UDPSocket(addr, mode="server")
        client = UDPSocket(addr, mode="client")
        try:
            await server._connect()  # deterministically bind before the client sends
            server_task = asyncio.create_task(server.recvfrom(64))
            sent = await client.write(b"ping")
            data, client_addr = await server_task
            reply_sent = await server.sendto(b"pong", client_addr) if client_addr is not None else None
            assert reply_sent == 4
            reply, _ = await client.recvfrom(64)
            return sent, data, reply
        finally:
            await client.disconnect()
            await server.disconnect()

    sent, data, reply = run(scenario())
    assert sent == 4  # len(b"ping")
    assert data == b"ping"
    assert reply == b"pong"


def test_sendto_returns_byte_count_like_write() -> None:
    # sendto() used to be typed `-> None` while actually returning the underlying int byte count
    # at runtime; now typed (and behaves) consistently with write().
    addr = _make_addr()

    async def scenario() -> int | None:
        server = UDPSocket(addr, mode="server")
        try:
            await server._connect()
            return await server.sendto(b"hello", addr)  # a bound UDP socket may send to itself
        finally:
            await server.disconnect()

    assert run(scenario()) == 5


def test_recvfrom_returns_none_sentinel_on_timeout() -> None:
    addr = _make_addr()

    async def scenario() -> tuple[bytes | None, tuple[str, int] | None]:
        server = UDPSocket(addr, mode="server")
        try:
            return await server.recvfrom(64, timeout_ms=_RECV_EMPTY_TIMEOUT_MS)
        finally:
            await server.disconnect()

    data, from_addr = run(scenario())
    assert data is None
    assert from_addr is None


# ---------------------------------------------------------------------------
# _connect() retry/self-heal
# ---------------------------------------------------------------------------


class _AdversarialPeer:
    # A genuine, independent UDP endpoint - a real socket.socket(), never an UDPSocket - used
    # to drive real-world edge-case traffic (oversized/zero-length/delayed/burst/off-path
    # datagrams) at an UDPSocket under test over actual loopback packets, not mocks.
    def __init__(self, addr: tuple[str, int]) -> None:
        self.addr = addr
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(_raw(addr))
        self.sock.setblocking(False)

    def close(self) -> None:
        self.sock.close()

    async def recv(self, bufsize: int, timeout_ms: int = _PEER_RECV_TIMEOUT_MS) -> tuple[bytes, tuple[str, int]]:
        poller = select.poll()
        poller.register(self.sock, select.POLLIN)
        t0 = time.ticks_ms()
        try:
            while True:
                # Each event's mask is read: ipoll() returns the poll object itself, always truthy (extmod/modselect.c:583-594,
                # v1.29.0).
                for _, event in poller.ipoll(0):
                    if event & select.POLLIN:
                        return self.sock.recvfrom(bufsize)  # type: ignore[return-value]  # AF_INET only, see asy_udp_socket.py
                if time.ticks_diff(time.ticks_ms(), t0) > timeout_ms:
                    raise OSError("_AdversarialPeer.recv() timed out")
                await asyncio.sleep_ms(_PEER_POLL_MS)
        finally:
            poller.unregister(self.sock)

    def send(self, data: bytes, target: tuple[str, int]) -> None:  # to a UDPSocket under test, by its plain tuple
        self.sock.sendto(data, _raw(target))

    async def send_after(self, target: tuple[str, int], data: bytes, delay_ms: int = 0) -> None:
        if delay_ms:
            await asyncio.sleep_ms(delay_ms)
        self.sock.sendto(data, target)


def test_the_adversarial_peer_times_out_with_nothing_pending() -> None:
    # recv() waits on the event mask: with no datagram queued it ends at its own timeout, never with EAGAIN.
    peer = _AdversarialPeer(_make_addr())
    try:
        run(peer.recv(64, timeout_ms=_RECV_EMPTY_TIMEOUT_MS))
        message = "returned"
    except OSError as exc:
        message = str(exc)
    finally:
        peer.close()
    assert message == "_AdversarialPeer.recv() timed out", message


# ---------------------------------------------------------------------------
# Real-world UDP edge cases: truncation, zero-length datagrams, oversized sends, kernel-level
# source filtering, burst ordering, and realistically delayed replies - against a genuine
# independent peer, not just "nobody ever responds".
# ---------------------------------------------------------------------------


def test_recvfrom_silently_truncates_an_oversized_datagram() -> None:
    # POSIX UDP behavior, confirmed against this project's Unix-port build: a datagram larger than
    # the recv buffer is truncated to buf bytes with no error and no signal (MSG_TRUNC/recvmsg()
    # are not exposed). Documented rather than "fixed" - the contract callers must design around.
    addr = _make_addr()
    peer_addr = _make_addr()
    oversized = b"X" * 500

    async def scenario() -> bytes | None:
        server = UDPSocket(addr, mode="server")
        peer = _AdversarialPeer(peer_addr)
        try:
            await server._connect()
            peer.send(oversized, addr)
            data, _ = await server.recvfrom(10, timeout_ms=_REPLY_TIMEOUT_MS)
            return data
        finally:
            peer.close()
            await server.disconnect()

    assert run(scenario()) == b"X" * 10  # truncated, not the full 500 bytes, no exception


def test_recvfrom_treats_a_zero_length_datagram_as_a_real_reply_not_a_timeout() -> None:
    # UDP explicitly allows zero-length payloads (RFC 768). recvfrom() must return (b"", addr) -
    # distinguishable from the (None, None) timeout/error sentinel, since a None test is exactly how
    # asy_dns_client.py's resolver and asy_ntp_client.py decide a reply arrived.
    addr = _make_addr()
    peer_addr = _make_addr()

    async def scenario() -> bytes | None:
        server = UDPSocket(addr, mode="server")
        peer = _AdversarialPeer(peer_addr)
        try:
            await server._connect()
            peer.send(b"", addr)
            data, _ = await server.recvfrom(64, timeout_ms=_REPLY_TIMEOUT_MS)
            return data
        finally:
            peer.close()
            await server.disconnect()

    data = run(scenario())
    assert data == b""
    assert data is not None


def test_sendto_returns_none_sentinel_for_a_too_large_outgoing_payload() -> None:
    # Confirmed directly: sendto() with a payload over the ~65507-byte max IPv4 UDP payload
    # raises OSError (EMSGSIZE) - must be caught and converted like every other socket failure.
    addr = _make_addr()
    huge = b"X" * 70000

    async def scenario() -> int | None:
        client = UDPSocket(addr, mode="client")
        try:
            return await client.sendto(huge, addr)
        finally:
            await client.disconnect()

    assert run(scenario()) is None


def test_arbitrary_binary_content_round_trips_untouched() -> None:
    # This module is a content-agnostic transport - a datagram with invalid/non-UTF8 bytes, bogus
    # "header" values, etc. must still be delivered byte-for-byte. Validating payload structure
    # (NTP header, DNS query) is the caller's job, not this module's.
    addr = _make_addr()
    garbage = bytes(range(256)) + b"\xff\xfe\x00\x00" + bytes([0xDE, 0xAD, 0xBE, 0xEF]) * 10

    async def scenario() -> bytes | None:
        server = UDPSocket(addr, mode="server")
        client = UDPSocket(addr, mode="client")
        try:
            await server._connect()
            task = asyncio.create_task(server.recvfrom(1024))
            await client.write(garbage)
            data, _ = await task
            return data  # asyncio.Task's stub now preserves recvfrom()'s precise return type
        finally:
            await client.disconnect()
            await server.disconnect()

    assert run(scenario()) == garbage


def test_client_mode_filters_datagrams_from_unexpected_sources() -> None:
    # connect() on the client socket is not just convenience - the kernel refuses to deliver
    # datagrams from any address other than the connected peer. Proven with a genuine third,
    # independent endpoint acting as an off-path sender against the exact same port.

    # This is the Unix-port/BSD-socket half of the UDP source-filter check; real rp2/lwIP is a
    # different socket implementation and is covered instead by tests_hardware/bench/
    # test_network_resilience.py, which confirmed the same property holds on real hardware.
    peer_addr = _make_addr()
    attacker_addr = _make_addr()

    async def scenario() -> tuple[bytes | None, bytes | None]:
        peer = _AdversarialPeer(peer_addr)
        attacker = _AdversarialPeer(attacker_addr)
        client = UDPSocket(peer_addr, mode="client")
        try:
            await client._connect()
            await client.write(b"hello")  # lets peer discover the client's real ephemeral address
            _, client_addr = await peer.recv(64)
            assert client_addr is not None

            attacker.sock.sendto(b"spoofed", client_addr)
            spoofed_result, _ = await client.recvfrom(64, timeout_ms=_SPOOF_WAIT_MS)

            peer.sock.sendto(b"legit", client_addr)
            legit_result, _ = await client.recvfrom(64, timeout_ms=_REPLY_TIMEOUT_MS)
            return spoofed_result, legit_result
        finally:
            peer.close()
            attacker.close()
            await client.disconnect()

    spoofed_result, legit_result = run(scenario())
    assert spoofed_result is None  # filtered at the kernel level, never delivered
    assert legit_result == b"legit"


def test_recvfrom_drains_a_burst_of_queued_datagrams_in_order() -> None:
    # A flood/burst of datagrams queued before the server ever drains them must come out in the
    # order they were sent, with none lost or merged.
    addr = _make_addr()
    peer_addr = _make_addr()

    async def scenario() -> list[bytes | None]:
        server = UDPSocket(addr, mode="server")
        peer = _AdversarialPeer(peer_addr)
        try:
            await server._connect()
            for i in range(5):
                peer.send(f"pkt-{i}".encode(), addr)
            await asyncio.sleep(_KERNEL_QUEUE_S)  # let the kernel queue all 5 before draining starts
            results = []
            for _ in range(5):
                data, _ = await server.recvfrom(64, timeout_ms=_RECV_TIMEOUT_MS)
                results.append(data)
            return results
        finally:
            peer.close()
            await server.disconnect()

    assert run(scenario()) == [b"pkt-0", b"pkt-1", b"pkt-2", b"pkt-3", b"pkt-4"]


def test_recvfrom_respects_timeout_against_a_realistically_delayed_genuine_reply() -> None:
    # Not just "nobody ever responds" - a genuine independent peer that actually replies, but
    # late. Proves timeout correctness under realistic network-like latency: a reply comfortably
    # inside the window is delivered; one arriving after the window already closed is not.
    peer_addr = _make_addr()

    async def scenario() -> tuple[bytes | None, bytes | None]:
        client = UDPSocket(peer_addr, mode="client")
        peer = _AdversarialPeer(peer_addr)
        try:
            await client._connect()
            await client.write(b"hello")  # lets peer discover the client's real ephemeral address
            _, client_addr = await peer.recv(64)
            assert client_addr is not None

            in_time_sender = asyncio.create_task(peer.send_after(client_addr, b"in-time", delay_ms=_IN_TIME_DELAY_MS))
            in_time, _ = await client.recvfrom(64, timeout_ms=_IN_TIME_TIMEOUT_MS)
            await in_time_sender  # already finished - the reply above is what it sent

            too_late_sender = asyncio.create_task(peer.send_after(client_addr, b"too-late", delay_ms=_TOO_LATE_DELAY_MS))
            too_late, _ = await client.recvfrom(64, timeout_ms=_TOO_LATE_TIMEOUT_MS)
            await too_late_sender  # let the delayed send actually happen before teardown
            return in_time, too_late
        finally:
            peer.close()
            await client.disconnect()

    in_time, too_late = run(scenario())
    assert in_time == b"in-time"
    assert too_late is None


# ---------------------------------------------------------------------------
# ready()'s two poll rates: _POLL_WAIT_MS with a deadline, _POLL_IDLE_MS without one
# ---------------------------------------------------------------------------


class _EnoughRoundsError(Exception):
    pass


class _RecordingAsyncio:
    # asyncio is a frozen Python package whose attributes tests may assign (test_asy_bmp3xx_driver.py patches
    # asyncio.sleep); this wraps it instead so the recording also sees ready()'s own sleep_ms() calls through
    # asy_udp_socket's module-level name, the way _RaisingSocketModule replaces the read-only C `socket`.
    def __init__(self, real: "ModuleType", stop_after: int = 0) -> None:
        self._real = real
        self.sleep_ms_calls: list[int] = []
        self._stop_after = stop_after  # stop_after > 0 ends a wait with no deadline

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)

    def sleep_ms(self, ms: int) -> "Awaitable[None]":
        self.sleep_ms_calls.append(ms)
        if self._stop_after and len(self.sleep_ms_calls) >= self._stop_after:
            raise _EnoughRoundsError
        # Bound to its own local first: a module attribute is statically untyped, and this
        # wrapper's own callers (ready()'s poll loop) do await what it hands back.
        sleeper: Awaitable[None] = self._real.sleep_ms(ms)
        return sleeper


def test_ready_with_a_deadline_polls_at_the_transaction_rate() -> None:
    # A wait with a deadline sits inside an exchange (DNS, NTP): every round sleeps _POLL_WAIT_MS, never
    # a busy-spin of ipoll(0)+sleep_ms(0) on RP2040's single core.
    sleeps = _record_ready_sleeps(_READY_EMPTY_TIMEOUT_MS)
    assert len(sleeps) > 0
    assert all(ms == _POLL_WAIT_MS for ms in sleeps[:-1]), sleeps
    assert 0 < sleeps[-1] <= _POLL_WAIT_MS, sleeps


def test_ready_without_a_deadline_polls_at_the_idle_rate() -> None:
    # A wait with no deadline is a listen whose traffic may not come at all (the captive DNS): every round
    # sleeps the slower _POLL_IDLE_MS (SPECIFICATION.md F.5.9's shape).
    sleeps = _record_ready_sleeps(-1, stop_after=2)
    assert len(sleeps) == 2, sleeps
    assert all(ms == _POLL_IDLE_MS for ms in sleeps), sleeps


def test_a_cancel_in_any_round_after_the_deadline_passes_raises_out_of_ready() -> None:
    # A deadline wait sits inside an exchange the shutdown cancels (NTP's sync task): a cancel delivered while it runs
    # raises, never reads as False. wait_for_ms() took one landing after its timeout for the timeout (SPECIFICATION.md F.2).
    sock = UDPSocket(_make_addr(), mode="server")  # bound; nothing ever reaches it

    async def scenario(clock: DrivenTime, rounds: int) -> str:
        waiter = asyncio.create_task(sock.ready(select.POLLIN, timeout_ms=_READY_EMPTY_TIMEOUT_MS))
        await clock.elapse(_READY_EMPTY_TIMEOUT_MS - 1)
        clock.advance(1)  # the deadline passes; what it wakes runs from the next round
        for _ in range(rounds):
            await asyncio.sleep_ms(0)
        if waiter.done():
            return f"returned {await waiter} before the cancel"
        waiter.cancel()
        try:
            result = await waiter
        except asyncio.CancelledError:
            return "cancelled"
        return f"returned {result} after the cancel"

    outcomes: list[str] = []
    try:
        for k in range(_DEADLINE_CANCEL_ROUNDS):
            with DrivenTime(asy_udp_socket, sleeps=True) as clock:
                outcomes.append(run(scenario(clock, k)))
    finally:
        run(sock.disconnect())
    lost = [k for k, outcome in enumerate(outcomes) if outcome.endswith("after the cancel")]
    assert not lost, f"a cancel in these rounds after the deadline read as no readiness: {lost} ({outcomes})"


def test_a_failed_setup_backs_off_with_one_sleep_ms_of_the_shipped_value() -> None:
    # The backoff is one sleep_ms() of the shipped int, never a seconds sleep(), whose ms conversion
    # (int(t * 1000), extmod/asyncio/core.py, v1.29.0) allocates a float on every call.
    sock = UDPSocket(_make_addr(), mode="server")
    original = asy_udp_socket.socket
    asy_udp_socket.socket = _FailingSocketModule(OSError("injected setup failure"))  # type: ignore[assignment]
    fast = FastAsyncSleep()

    async def attempt() -> "tuple[list[int], list[float]]":
        await sock._connect()
        task = asyncio.current_task()
        return fast.ms_of(task), fast.of(task)

    try:
        with fast:
            asked = run(attempt())
    finally:
        asy_udp_socket.socket = original
    assert sock.connected is False
    assert asked == ([_RETRY_BACKOFF_MS], [_RETRY_BACKOFF_MS / 1000]), asked


# lwIP's per-socket UDP receive queue on rp2: extmod/modlwip.c:299 LWIP_INCOMING_PACKET_QUEUE_LEN, v1.29.0.
_LWIP_UDP_QUEUE_LEN = 4


def test_queued_datagrams_are_read_without_an_idle_sleep() -> None:
    # Every ready() reads ipoll(0) before it sleeps, so a listener drains a full lwIP queue back to back:
    # no poll round sleeps between the queued datagrams, and the whole drain fits inside one _POLL_IDLE_MS.
    addr = _make_addr()
    recorder = _RecordingAsyncio(asy_udp_socket.asyncio)

    async def scenario() -> "tuple[list[bytes | None], int]":
        server = UDPSocket(addr, mode="server")
        peer = _AdversarialPeer(_make_addr())
        try:
            await server._connect()
            for i in range(_LWIP_UDP_QUEUE_LEN):
                peer.send(f"q-{i}".encode(), addr)
            await asyncio.sleep(_KERNEL_QUEUE_S)  # all queued before the drain starts
            asy_udp_socket.asyncio = recorder  # type: ignore[assignment]
            got: list[bytes | None] = []
            t0 = time.ticks_ms()
            for _ in range(_LWIP_UDP_QUEUE_LEN):
                data, _ = await server.recvfrom(64)  # no deadline: the captive DNS listen's call
                got.append(data)
            return got, time.ticks_diff(time.ticks_ms(), t0)
        finally:
            asy_udp_socket.asyncio = recorder._real
            peer.close()
            await server.disconnect()

    got, elapsed = run(scenario())
    assert got == [f"q-{i}".encode() for i in range(_LWIP_UDP_QUEUE_LEN)]
    assert recorder.sleep_ms_calls == [], recorder.sleep_ms_calls
    assert elapsed < _POLL_IDLE_MS, elapsed


class _NeverReadyPoller:
    # Bounded stand-in, never a real select.poll(): its readiness is scripted (never), not polled in
    # real time (CLAUDE.md "Known hang cause"); register()/unregister() accept anything.
    def ipoll(self, _timeout: int) -> "list[tuple[object, int]]":
        return []

    def register(self, *_args: object) -> None:
        pass

    def unregister(self, *_args: object) -> None:
        pass


def test_a_bounded_ready_leaves_no_poll_task_behind() -> None:
    # The deadline is the poll loop's own (SPECIFICATION.md F.2): the loop ends there, in ready()'s own
    # task, so nothing keeps polling after ready() answered False.
    addr = _make_addr()

    async def scenario() -> "tuple[bool, int, object]":
        sock = UDPSocket(addr, mode="server")
        try:
            await sock._connect()
            sock.poller = _NeverReadyPoller()  # type: ignore[assignment]
            t0 = time.ticks_ms()
            result = await sock.ready(select.POLLIN, timeout_ms=_RECV_EMPTY_TIMEOUT_MS)
            elapsed = time.ticks_diff(time.ticks_ms(), t0)
            await asyncio.sleep_ms(0)  # let a cancelled poll task finish unwinding
            return result, elapsed, asyncio_core._task_queue.peek()
        finally:
            await sock.disconnect()

    result, elapsed, leftover = run(scenario())
    assert result is False
    assert elapsed >= _RECV_EMPTY_TIMEOUT_MS, elapsed
    assert leftover is None, "a poll task outlived ready()'s deadline"


# ---------------------------------------------------------------------------
# MemoryError must be caught everywhere OSError is - confirmed directly it is NOT an OSError
# subclass in MicroPython, and RP2040's 264KB SRAM makes allocation failure realistic.
# ---------------------------------------------------------------------------


class _MemoryErrorOnceSocketModule:
    # Same monkeypatch technique as _RaisingSocketModule below - socket() itself raises
    # MemoryError instead of OSError, proving _connect()'s outer try/except catches it too.
    AF_INET = socket.AF_INET
    SOCK_DGRAM = socket.SOCK_DGRAM
    SOL_SOCKET = socket.SOL_SOCKET
    SO_REUSEADDR = socket.SO_REUSEADDR

    def socket(self, _af: int, _sock_type: int) -> "NoReturn":  # asy_udp_socket.py calls socket() positionally
        raise MemoryError("simulated allocation failure")


def test_connect_setup_memoryerror_self_heals_instead_of_raising() -> None:
    addr = _make_addr()
    sock = UDPSocket(addr, mode="server")
    original_socket = asy_udp_socket.socket
    asy_udp_socket.socket = _MemoryErrorOnceSocketModule()  # type: ignore[assignment]
    try:
        run(sock._connect())  # must not raise despite socket() raising MemoryError
    finally:
        asy_udp_socket.socket = original_socket

    assert sock.connected is False
    assert sock._sock is None

    try:
        run(sock._connect())  # the fault is gone now - should self-heal and succeed
        assert sock.connected is True
    finally:
        run(sock.disconnect())


class _MemoryErrorSocketWrapper:
    # Wraps a real, already-connected/bound socket whose sendto()/write()/recvfrom() raise
    # MemoryError instead of doing I/O, proving each public method's except clause catches that
    # too, not only OSError. Everything else falls through to the real socket via __getattr__.
    def __init__(self, real: "socket.socket") -> None:
        self._real = real

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)

    def recvfrom(self, *_a: object, **_k: object) -> "NoReturn":
        raise MemoryError("simulated allocation failure")

    def sendto(self, *_a: object, **_k: object) -> "NoReturn":
        raise MemoryError("simulated allocation failure")

    def write(self, *_a: object, **_k: object) -> "NoReturn":
        raise MemoryError("simulated allocation failure")


def test_write_returns_none_sentinel_on_memoryerror() -> None:
    addr = _make_addr()

    async def scenario() -> int | None:
        client = UDPSocket(addr, mode="client")
        try:
            await client._connect()
            assert client._sock is not None
            client._sock = _MemoryErrorSocketWrapper(client._sock)  # type: ignore[assignment]
            return await client.write(b"x")
        finally:
            await client.disconnect()

    assert run(scenario()) is None


def test_sendto_returns_none_sentinel_on_memoryerror() -> None:
    addr = _make_addr()

    async def scenario() -> int | None:
        server = UDPSocket(addr, mode="server")
        try:
            await server._connect()
            assert server._sock is not None
            server._sock = _MemoryErrorSocketWrapper(server._sock)  # type: ignore[assignment]
            return await server.sendto(b"x", addr)
        finally:
            await server.disconnect()

    assert run(scenario()) is None


def test_recvfrom_returns_none_sentinel_on_memoryerror() -> None:
    addr = _make_addr()
    peer_addr = _make_addr()

    async def scenario() -> tuple[bytes | None, tuple[str, int] | None]:
        server = UDPSocket(addr, mode="server")
        peer = _AdversarialPeer(peer_addr)
        try:
            await server._connect()
            peer.send(b"data", addr)
            await asyncio.sleep(_KERNEL_QUEUE_S)  # a genuinely pending datagram, so recvfrom() actually
            # reaches sock.recvfrom() instead of timing out inside ready() first
            assert server._sock is not None
            server._sock = _MemoryErrorSocketWrapper(server._sock)  # type: ignore[assignment]
            return await server.recvfrom(64, timeout_ms=_RECV_TIMEOUT_MS)
        finally:
            peer.close()
            await server.disconnect()

    assert run(scenario()) == (None, None)


# ---------------------------------------------------------------------------
# A caught MemoryError's own text goes out through the logger its builder gives the socket, so the memory gates
# read it from level 1 up (CLAUDE.md); without one, or at level 0, nothing prints. Every arm keeps its sentinel.
# ---------------------------------------------------------------------------


class _FailingSocketModule:
    # The _RaisingSocketModule technique with the exception chosen per case: socket() raises `exc`.
    AF_INET = socket.AF_INET
    SOCK_DGRAM = socket.SOCK_DGRAM
    SOL_SOCKET = socket.SOL_SOCKET
    SO_REUSEADDR = socket.SO_REUSEADDR

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def socket(self, _af: int, _sock_type: int) -> "NoReturn":  # asy_udp_socket.py calls socket() positionally
        raise self._exc


class _FailingSocket:
    # Wraps a real bound or connected socket: the named method raises `exc`, every other call reaches the real one.
    def __init__(self, real: "socket.socket", method: str, exc: BaseException) -> None:
        self._real = real
        self._method = method
        self._exc = exc

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)

    def _call(self, name: str, *args: object) -> object:
        if name == self._method:
            raise self._exc
        return getattr(self._real, name)(*args)

    def close(self) -> object:
        return self._call("close")

    def recvfrom(self, *args: object) -> object:
        return self._call("recvfrom", *args)

    def sendto(self, *args: object) -> object:
        return self._call("sendto", *args)

    def write(self, *args: object) -> object:
        return self._call("write", *args)


class _FailingPoller:
    # Wraps the socket's real poller (a real fd, never a fake stream): the named method raises `exc`.
    def __init__(self, real: "select.poll", method: str, exc: BaseException) -> None:
        self._real = real
        self._method = method
        self._exc = exc

    def ipoll(self, *args: object) -> "Iterator[tuple[object, int]]":
        if self._method == "ipoll":
            raise self._exc
        return self._real.ipoll(*args)

    def register(self, *args: object) -> None:
        self._real.register(*args)

    def unregister(self, *args: object) -> None:
        if self._method == "unregister":
            raise self._exc
        self._real.unregister(*args)


async def _connect_arm(exc: BaseException, logger: "PrintLog | None") -> object:
    # socket() raises: the attempt fails, the backoff still runs, and the object stays torn down.
    sock = UDPSocket(_make_addr(), mode="server", logger=logger)
    original = asy_udp_socket.socket
    asy_udp_socket.socket = _FailingSocketModule(exc)  # type: ignore[assignment]
    try:
        t0 = time.ticks_ms()
        await sock._connect()
        backoff_waited = time.ticks_diff(time.ticks_ms(), t0) >= _RETRY_BACKOFF_MS
    finally:
        asy_udp_socket.socket = original
    return sock.connected, sock._sock is None, backoff_waited


async def _unregister_arm(exc: BaseException, logger: "PrintLog | None") -> object:
    sock = UDPSocket(_make_addr(), mode="server", logger=logger)
    await sock._connect()
    assert sock.poller is not None
    sock.poller = _FailingPoller(sock.poller, "unregister", exc)  # type: ignore[assignment]
    ok = await sock.disconnect()
    return ok, sock._sock is None, sock.connected


async def _close_arm(exc: BaseException, logger: "PrintLog | None") -> object:
    sock = UDPSocket(_make_addr(), mode="server", logger=logger)
    await sock._connect()
    real = sock._sock
    assert real is not None
    sock._sock = _FailingSocket(real, "close", exc)  # type: ignore[assignment]
    ok = await sock.disconnect()
    real.close()  # the double kept the real socket open
    return ok, sock._sock is None, sock.connected


async def _ready_arm(exc: BaseException, logger: "PrintLog | None") -> object:
    sock = UDPSocket(_make_addr(), mode="server", logger=logger)
    try:
        await sock._connect()
        assert sock.poller is not None
        sock.poller = _FailingPoller(sock.poller, "ipoll", exc)  # type: ignore[assignment]
        return await sock.ready(select.POLLIN, timeout_ms=_RECV_EMPTY_TIMEOUT_MS)
    finally:
        await sock.disconnect()


async def _sendto_arm(exc: BaseException, logger: "PrintLog | None") -> object:
    addr = _make_addr()
    sock = UDPSocket(addr, mode="server", logger=logger)
    try:
        await sock._connect()
        assert sock._sock is not None
        sock._sock = _FailingSocket(sock._sock, "sendto", exc)  # type: ignore[assignment]
        return await sock.sendto(b"x", addr)
    finally:
        await sock.disconnect()


async def _write_arm(exc: BaseException, logger: "PrintLog | None") -> object:
    sock = UDPSocket(_make_addr(), mode="client", logger=logger)
    try:
        await sock._connect()
        assert sock._sock is not None
        sock._sock = _FailingSocket(sock._sock, "write", exc)  # type: ignore[assignment]
        return await sock.write(b"x")
    finally:
        await sock.disconnect()


async def _recvfrom_arm(exc: BaseException, logger: "PrintLog | None") -> object:
    addr = _make_addr()
    sock = UDPSocket(addr, mode="server", logger=logger)
    try:
        await sock._connect()
        assert await sock.sendto(b"x", addr) == 1  # a pending datagram, so recvfrom() reaches the socket call
        await asyncio.sleep(_KERNEL_QUEUE_S)
        assert sock._sock is not None
        sock._sock = _FailingSocket(sock._sock, "recvfrom", exc)  # type: ignore[assignment]
        return await sock.recvfrom(64, timeout_ms=_RECV_TIMEOUT_MS)
    finally:
        await sock.disconnect()


# (arm, scenario, the arm's sentinel): _connect() also reports that its backoff ran, the two teardown arms
# disconnect()'s False with the state cleared.
_ARMS: "tuple[tuple[str, Callable[[BaseException, PrintLog | None], Coroutine[object, object, object]], object], ...]" = (
    ("_connect", _connect_arm, (False, True, True)),
    ("unregister", _unregister_arm, (False, True, False)),
    ("close", _close_arm, (False, True, False)),
    ("ready", _ready_arm, False),
    ("sendto", _sendto_arm, None),
    ("write", _write_arm, None),
    ("recvfrom", _recvfrom_arm, (None, None)),
)


def test_an_allocation_failure_in_each_arm_prints_its_text_through_the_logger_at_level_1() -> None:
    # Injected text worded clear of the memory gates' markers; a real failure's own text is meant to trip them.
    wrong = _arms_off_target(lambda arm: MemoryError("injected for " + arm), PrintLog(1, name="DNS"), expect_line=True)
    assert not wrong, wrong


def test_an_allocation_failure_in_each_arm_prints_nothing_without_a_logger_or_at_level_0() -> None:
    for logger in (None, PrintLog(0, name="DNS")):
        wrong = _arms_off_target(lambda arm: MemoryError("injected for " + arm), logger, expect_line=False)
        assert not wrong, (logger, wrong)


def test_an_os_error_in_each_arm_prints_nothing_and_keeps_the_sentinel() -> None:
    wrong = _arms_off_target(lambda arm: OSError("injected for " + arm), PrintLog(5, name="DNS"), expect_line=False)
    assert not wrong, wrong


# ---------------------------------------------------------------------------
# disconnect() must clear its own state even when unregister()/close() themselves fail
# ---------------------------------------------------------------------------


class _RaisingUnregisterPoller:
    # unregister() raises - register()/ipoll() still delegate to the real poller so the rest of
    # the object's lifecycle (which already ran before this gets swapped in) is unaffected.
    def __init__(self, real: "select.poll") -> None:
        self._real = real

    def ipoll(self, *a: object, **k: object) -> "Iterator[tuple[object, ...]]":
        return self._real.ipoll(*a, **k)

    def register(self, *a: object, **k: object) -> None:
        self._real.register(*a, **k)

    def unregister(self, _sock: "socket.socket") -> "NoReturn":  # asy_udp_socket.py calls unregister() positionally
        raise OSError("simulated unregister failure")


def test_disconnect_clears_state_even_when_unregister_raises() -> None:
    # disconnect()'s single try/except used to wrap unregister()+close()+state-clearing together,
    # so a raising unregister() aborted the block before self._sock/self.poller/self.connected were
    # reset - leaving the object stuck half-connected forever, with no self-heal.
    addr = _make_addr()

    async def scenario() -> tuple[bool, bool, bool, bool]:
        sock = UDPSocket(addr, mode="server")
        await sock._connect()
        assert sock.connected
        real_poller = sock.poller
        assert real_poller is not None  # a connected socket always has one
        sock.poller = _RaisingUnregisterPoller(real_poller)  # type: ignore[assignment]
        ok = await sock.disconnect()
        return sock._sock is None, sock.poller is None, sock.connected is False, ok

    sock_cleared, poller_cleared, not_connected, ok = run(scenario())
    assert sock_cleared and poller_cleared and not_connected
    # Step 6 silent-failure-masking finding: disconnect() now reports a failed unregister() via its
    # own return value, since this logger-less class has no other way to signal it to the caller.
    assert ok is False


class _RaisingCloseSocket:
    def __init__(self, real: "socket.socket") -> None:
        self._real = real

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)

    def close(self) -> "NoReturn":
        raise OSError("simulated close failure")


def test_disconnect_clears_state_even_when_sock_close_raises() -> None:
    addr = _make_addr()

    async def scenario() -> tuple[bool, bool, bool, bool]:
        sock = UDPSocket(addr, mode="server")
        await sock._connect()
        assert sock.connected
        real_sock = sock._sock
        assert real_sock is not None  # a connected socket always has one
        sock._sock = _RaisingCloseSocket(real_sock)  # type: ignore[assignment]
        ok = await sock.disconnect()
        return sock._sock is None, sock.poller is None, sock.connected is False, ok

    sock_cleared, poller_cleared, not_connected, ok = run(scenario())
    assert sock_cleared and poller_cleared and not_connected
    assert ok is False  # Step 6 finding - see the unregister-raises test above for the full note


# ---------------------------------------------------------------------------
# ready() must survive a concurrent disconnect() on the same instance
# ---------------------------------------------------------------------------


class _DisconnectingPoller:
    # Wraps a real poller but nulls the owning UDPSocket's self.poller the first time ipoll()
    # is called - simulates disconnect() firing concurrently on the same instance from another
    # coroutine while ready()'s poll loop is still in flight.
    def __init__(self, owner: "UDPSocket", real: "select.poll") -> None:
        self.owner = owner
        self._real = real
        self.fired = False

    def ipoll(self, *a: object, **k: object) -> "Iterator[tuple[object, ...]]":
        if not self.fired:
            self.fired = True
            self.owner.poller = None
        return self._real.ipoll(*a, **k)

    def register(self, *a: object, **k: object) -> None:
        self._real.register(*a, **k)


def test_ready_survives_a_concurrent_disconnect_mid_poll_loop() -> None:
    # ready()'s poll loop only checked `self.poller is None` once, before the loop, so a
    # concurrent disconnect() made the next self.poller.ipoll(0) raise AttributeError.

    # Neither real caller does this today (both use one UDPSocket from a single coroutine at a
    # time), but nothing enforced or documented that constraint - so ready() re-checks every
    # iteration and returns False, matching this file's "never raises" contract.
    addr = _make_addr()

    async def scenario() -> bool:
        sock = UDPSocket(addr, mode="server")
        try:
            await sock._connect()
            real_poller = sock.poller
            assert real_poller is not None  # a connected socket always has one
            sock.poller = _DisconnectingPoller(sock, real_poller)  # type: ignore[assignment]
            return await sock.ready(select.POLLIN, timeout_ms=_RECV_TIMEOUT_MS)
        finally:
            await sock.disconnect()

    assert run(scenario()) is False


# ---------------------------------------------------------------------------
# _connect() retry/self-heal
# ---------------------------------------------------------------------------


def test_connect_self_heals_after_a_failed_bind() -> None:
    # Bug: once self._sock was created, a failed attempt left _connect() a permanent
    # no-op (self._sock stayed non-None) - the object was stuck forever. It must now tear itself
    # down so a later call gets a fresh attempt.
    bad_addr = _unbindable_addr()
    good_addr = _make_addr()

    async def scenario() -> tuple[bool, bool, bool]:
        contender = UDPSocket(bad_addr, mode="server")
        try:
            await contender._connect()  # its one attempt fails against an unbindable address
            first_connected = contender.connected
            first_sock_cleared = contender._sock is None

            contender._addr = good_addr  # simulate the underlying condition clearing
            await contender._connect()  # should self-heal: fresh attempt now succeeds
            second_connected = contender.connected
            return first_connected, first_sock_cleared, second_connected
        finally:
            await contender.disconnect()

    first_connected, first_sock_cleared, second_connected = run(scenario())
    assert first_connected is False
    assert first_sock_cleared is True
    assert second_connected is True


# ---------------------------------------------------------------------------
# disconnect() / object reuse
# ---------------------------------------------------------------------------


def test_disconnect_is_idempotent_and_resets_state() -> None:
    addr = _make_addr()

    async def scenario() -> tuple[bool, bool, bool, bool, bool]:
        sock = UDPSocket(addr, mode="server")
        await sock._connect()
        assert sock.connected
        first_ok = await sock.disconnect()
        sock_cleared, poller_cleared, not_connected = sock._sock is None, sock.poller is None, sock.connected is False
        second_ok = await sock.disconnect()  # must not raise when already disconnected
        return sock_cleared, poller_cleared, not_connected, first_ok, second_ok

    sock_cleared, poller_cleared, not_connected, first_ok, second_ok = run(scenario())
    assert sock_cleared and poller_cleared and not_connected
    # A clean teardown (nothing raised) reports True; an already-disconnected no-op also reports
    # True (there was nothing to fail at) - only a genuine unregister()/close() failure is False.
    assert first_ok is True
    assert second_ok is True


def test_object_is_reusable_after_disconnect() -> None:
    addr = _make_addr()

    async def scenario() -> tuple[bytes | None, bytes | None]:
        server = UDPSocket(addr, mode="server")
        client = UDPSocket(addr, mode="client")
        try:
            await server._connect()
            first_task = asyncio.create_task(server.recvfrom(64))
            await client.write(b"one")
            first, _ = await first_task
            await server.disconnect()

            await server._connect()  # rebind the same object from scratch
            second_task = asyncio.create_task(server.recvfrom(64))
            await client.write(b"two")
            second, _ = await second_task
            return first, second
        finally:
            await client.disconnect()
            await server.disconnect()

    first, second = run(scenario())
    assert first == b"one"
    assert second == b"two"


# ---------------------------------------------------------------------------
# Cancellation must not be swallowed by this file's `except OSError` blocks
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ready()'s poll rates must be milliseconds, not seconds
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _connect()'s own setup code (socket()/setsockopt()/poll()/register()) must not raise
# ---------------------------------------------------------------------------


class _RaisingSocketModule:
    # MicroPython's real `socket` module is a read-only builtin, so this replaces
    # asy_udp_socket's own module-level `socket` name. Mirrors the constants that module
    # references, but socket() always raises - resource exhaustion at the first setup step.
    AF_INET = socket.AF_INET
    SOCK_DGRAM = socket.SOCK_DGRAM
    SOL_SOCKET = socket.SOL_SOCKET
    SO_REUSEADDR = socket.SO_REUSEADDR

    def socket(self, _af: int, _sock_type: int) -> "NoReturn":  # asy_udp_socket.py calls socket() positionally
        raise OSError("simulated resource exhaustion")


def test_connect_setup_failure_self_heals_instead_of_raising() -> None:
    # Bug: socket()/setsockopt()/poll()/register() ran with zero exception handling - violated
    # this file's own "never raises" contract, and would have leaked a half-initialized socket.
    addr = _make_addr()
    sock = UDPSocket(addr, mode="server")
    original_socket = asy_udp_socket.socket
    asy_udp_socket.socket = _RaisingSocketModule()  # type: ignore[assignment]  # deliberate monkeypatch, not a real caller mismatch
    try:
        run(sock._connect())  # must not raise despite socket() failing
    finally:
        asy_udp_socket.socket = original_socket

    assert sock.connected is False
    assert sock._sock is None

    try:
        run(sock._connect())  # the fault is gone now - should self-heal and succeed
        assert sock.connected is True
    finally:
        run(sock.disconnect())


# ---------------------------------------------------------------------------
# ready() must notice POLLERR/POLLHUP, not just its own requested mask
# ---------------------------------------------------------------------------


def test_recvfrom_detects_pollerr_instead_of_waiting_out_the_full_timeout() -> None:
    # Confirmed empirically: a connected UDP client socket with a pending ICMP port-unreachable
    # reports POLLOUT|POLLERR, never POLLIN, and ready(POLLIN) used to check only `event & mask`,
    # waiting out the full timeout for a failure the kernel already knew about.
    addr = _make_addr()  # nobody ever binds/listens on this address

    async def scenario() -> tuple[bytes | None, int]:
        client = UDPSocket(addr, mode="client")
        try:
            sent = await client.write(b"ping")
            assert sent == 4
            await asyncio.sleep(_ICMP_DELIVERY_S)  # let the kernel deliver the ICMP unreachable
            t0 = time.ticks_ms()
            data, _ = await client.recvfrom(64, timeout_ms=_ICMP_RECV_TIMEOUT_MS)  # generously long if the old bug were still present
            return data, time.ticks_diff(time.ticks_ms(), t0)
        finally:
            await client.disconnect()

    data, elapsed = run(scenario())
    assert data is None  # recvfrom() itself still raises OSError, correctly converted to the sentinel
    assert elapsed < _ICMP_ELAPSED_MAX_MS  # detected via POLLERR promptly, not by waiting out the 5000ms timeout


# ---------------------------------------------------------------------------
# Integration-level: real-world call patterns of the upstream callers - asy_ntp_client.py's
# write() checked before its recvfrom(), the shape asy_dns_client.py's resolver repeats per try,
# and asy_captive_dns.py's CaptiveDNS - plus how a real UDP fault propagates up through each path.

# These mirror each caller's documented, stable call shape (mode, buffer sizes, timeouts, the
# checked write, acquire-use-release) rather than importing implementation details - proving the
# contract is robust protects a future refactored caller too, not just today's.
# ---------------------------------------------------------------------------


def test_ntp_client_pattern_end_to_end_success() -> None:
    # An NTP-shaped exchange: the checked write(), a 48-byte reply read into the caller's 48-byte buffer,
    # and a clean teardown - with no broad except Exception backstop anywhere in the call shape.
    server_addr = _make_addr()
    ntp_reply = b"\x1c" + bytearray(47)  # a realistic 48-byte NTP-shaped reply

    async def responder(peer: _AdversarialPeer) -> None:
        _, from_addr = await peer.recv(1024, timeout_ms=_PEER_RECV_TIMEOUT_MS)
        assert from_addr is not None
        peer.sock.sendto(ntp_reply, from_addr)

    async def scenario() -> "tuple[bool, bytes | None, bool]":
        peer = _AdversarialPeer(server_addr)
        try:
            responder_task = asyncio.create_task(responder(peer))
            result = await _ntp_shaped_fetch(server_addr, _LONG_REPLY_TIMEOUT_MS)
            await responder_task
            return result
        finally:
            peer.close()

    assert run(scenario()) == (True, ntp_reply, True)


def test_ntp_client_pattern_no_server_reachable() -> None:
    # The same call shape against an address nobody listens on - a real network fault (ICMP
    # port-unreachable, exactly like an offline NTP server): the request is sent and the reply is None,
    # the caller's "No reply from NTP server" branch, never its "not sent" one.
    server_addr = _make_addr()  # nobody ever binds/listens here
    assert run(_ntp_shaped_fetch(server_addr, _UNREACHABLE_TIMEOUT_MS)) == (True, None, True)


def test_ntp_client_pattern_garbage_reply_is_delivered_not_rejected() -> None:
    # Content-agnostic transport, exercised through the same NTP-shaped call: a "server" that
    # replies with garbage (not a valid 48-byte NTP packet at all) must still be delivered
    # faithfully - validating NTP structure is asy_ntp_client.py's own job, not this module's.
    server_addr = _make_addr()
    garbage_reply = b"\x00\x01\x02not-an-ntp-packet-at-all"  # 27 bytes, inside the caller's 48-byte buffer

    async def responder(peer: _AdversarialPeer) -> None:
        _, from_addr = await peer.recv(1024, timeout_ms=_PEER_RECV_TIMEOUT_MS)
        assert from_addr is not None
        peer.sock.sendto(garbage_reply, from_addr)

    async def scenario() -> "tuple[bool, bytes | None, bool]":
        peer = _AdversarialPeer(server_addr)
        try:
            responder_task = asyncio.create_task(responder(peer))
            result = await _ntp_shaped_fetch(server_addr, _LONG_REPLY_TIMEOUT_MS)
            await responder_task
            return result
        finally:
            peer.close()

    assert run(scenario()) == (True, garbage_reply, True)


def test_dns_server_pattern_bound_to_all_interfaces_end_to_end() -> None:
    # Mirrors asy_captive_dns.py's exact call shape: a server-mode socket bound to ("0.0.0.0", port),
    # recvfrom(DNS_UDP_MAX), conditional sendto(response, addr) - including the real bind-any-interface
    # then receive-via-the-twin-host path (the shim's twin_host) that every other test in this file skips.
    port = _make_port()
    server_addr = ("0.0.0.0", port)
    client_addr = _make_addr()
    query = b"\x00\x01fake-dns-query"
    response = b"\x00\x01fake-dns-response"

    async def scenario() -> tuple[bytes | None, tuple[str, int] | None, bytes]:
        server = UDPSocket(server_addr, mode="server")
        client = _AdversarialPeer(client_addr)
        try:
            await server._connect()
            client.send(query, (_unix_port_udp_addr_shim.twin_host, port))
            data, addr = await server.recvfrom(DNS_UDP_MAX, timeout_ms=_LONG_REPLY_TIMEOUT_MS)
            if data is not None and addr is not None:  # asy_captive_dns.py's exact guard
                await server.sendto(response, addr)
            reply, _ = await client.recv(4096, timeout_ms=_LONG_REPLY_TIMEOUT_MS)
            return data, addr, reply
        finally:
            client.close()
            await server.disconnect()

    data, addr, reply = run(scenario())
    assert data == query
    assert addr == client_addr  # the sender, as the (host, port) tuple every received address is
    assert reply == response


def test_a_wildcard_server_bind_stays_on_the_loopback_beside_a_specific_address_holder() -> None:
    # A host resolver holding one loopback address without SO_REUSEADDR (a CI runner's dns-resolver on 127.0.0.100:53)
    # refuses a wildcard bind on its port: the twin's server binds the loopback its interfaces live on, and still serves.
    port = _make_port()
    holder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    holder.bind(socket.getaddrinfo("127.0.0.100", port)[0][-1])
    client_addr = _make_addr()
    query = b"\x00\x02fake-dns-query"

    async def scenario() -> tuple[bool, bool, bytes | None]:
        server = UDPSocket(("0.0.0.0", port), mode="server")
        client = _AdversarialPeer(client_addr)
        try:
            await server._connect()
            on_loopback = server._addr == socket.getaddrinfo(_unix_port_udp_addr_shim.twin_host, port)[0][-1]
            client.send(query, (_unix_port_udp_addr_shim.twin_host, port))
            data, _ = await server.recvfrom(DNS_UDP_MAX, timeout_ms=_LONG_REPLY_TIMEOUT_MS)
            return server.connected, on_loopback, data
        finally:
            client.close()
            await server.disconnect()

    try:
        assert run(scenario()) == (True, True, query)
    finally:
        holder.close()

def test_dns_server_pattern_recvfrom_never_returns_a_mismatched_pair() -> None:
    # asy_captive_dns.py's guard is `if data is not None and addr is not None:`, implicitly assuming
    # the two are always both set or both None. This confirms that holds: recvfrom() never returns
    # (bytes, None) or (None, tuple) in either the timeout or the success path.
    addr = _make_addr()
    peer_addr = _make_addr()

    async def scenario() -> tuple[tuple[bytes | None, tuple[str, int] | None], tuple[bytes | None, tuple[str, int] | None]]:
        server = UDPSocket(addr, mode="server")
        peer = _AdversarialPeer(peer_addr)
        try:
            await server._connect()
            timeout_result = await server.recvfrom(64, timeout_ms=_NO_SENDER_TIMEOUT_MS)  # nobody sends - timeout path
            peer.send(b"real query", addr)
            success_result = await server.recvfrom(64, timeout_ms=_REPLY_TIMEOUT_MS)  # success path
            return timeout_result, success_result
        finally:
            peer.close()
            await server.disconnect()

    timeout_result, success_result = run(scenario())
    assert timeout_result == (None, None)
    assert (success_result[0] is None) == (success_result[1] is None)  # always paired, never mismatched
    assert success_result[0] == b"real query"


def test_dns_server_pattern_sendto_failure_does_not_corrupt_subsequent_serving() -> None:
    # asy_captive_dns.py checks sendto()'s result and persists a failed reply as DNS_REPLY_DROPPED, one
    # level above this module.

    # What this module is responsible for is that such a failure cannot corrupt the server socket
    # for the next, unrelated query in the same long-lived CaptiveDNS loop.
    addr = _make_addr()
    unreachable_client_addr = ("10.255.255.254", 12345)  # never routable in this environment
    real_peer_addr = _make_addr()

    async def scenario() -> bytes | None:
        server = UDPSocket(addr, mode="server")
        peer = _AdversarialPeer(real_peer_addr)
        try:
            await server._connect()
            await server.sendto(b"reply to nobody", unreachable_client_addr)  # never raises either way

            peer.send(b"next real query", addr)
            _data, from_addr = await server.recvfrom(64, timeout_ms=_REPLY_TIMEOUT_MS)
            assert from_addr is not None
            await server.sendto(b"real reply", from_addr)
            reply, _ = await peer.recv(64, timeout_ms=_REPLY_TIMEOUT_MS)
            return reply
        finally:
            peer.close()
            await server.disconnect()

    assert run(scenario()) == b"real reply"  # the server socket kept working for the next query


# ---------------------------------------------------------------------------
# Fifth pass: __init__'s validation only runs at construction, so a direct post-construction
# mutation of _addr can still reach the shapes it was meant to prevent. Closed by
# widening every touching except clause to catch TypeError, not by re-validating on each access.
# ---------------------------------------------------------------------------


def test_connect_self_heals_when_addr_mutated_to_a_malformed_value() -> None:
    # Mutating ._addr directly after construction bypasses __init__'s validation and used to
    # raise an uncaught TypeError from sock.connect()/bind(), reintroducing the very bug that
    # eager validation closed. _connect()'s connect()/bind() try now also catches TypeError.
    addr = _make_addr()
    sock = UDPSocket(addr, mode="client")
    sock._addr = (12345, 80)  # type: ignore[assignment]  # malformed - host is an int, not a str
    try:
        run(sock._connect())  # must not raise
        assert sock.connected is False
    finally:
        run(sock.disconnect())


def test_connect_treats_a_mutated_mode_as_server_like_without_crashing() -> None:
    # Not a bug: _connect()'s mode branch is a plain if/else since __init__ guarantees only
    # "client"/"server" reach it. A mutated ._mode bypasses that, but the binary shape falls
    # through to bind() rather than hanging the way the old three-way branch did.
    addr = _make_addr()
    sock = UDPSocket(addr, mode="client")
    sock._mode = "bogus"  # type: ignore[assignment]
    try:
        run(sock._connect())
        assert sock.connected is True  # treated as bind(), which succeeds on a fresh address
    finally:
        run(sock.disconnect())


def test_sendto_returns_none_sentinel_for_a_malformed_explicit_addr() -> None:
    # Same class of bug as ._addr mutation above, but for sendto()'s own per-call addr parameter -
    # confirmed directly this used to raise an uncaught TypeError too.
    addr = _make_addr()

    async def scenario() -> int | None:
        server = UDPSocket(addr, mode="server")
        try:
            await server._connect()
            return await server.sendto(b"x", (12345, 80))  # type: ignore[arg-type]
        finally:
            await server.disconnect()

    assert run(scenario()) is None


# ---------------------------------------------------------------------------
# Fifth pass: _connect()/disconnect() concurrency - a per-instance asyncio.Lock serializes them
# against each other, so a concurrent disconnect() can't crash an in-flight retry, and a
# concurrent caller joins an in-flight connect instead of getting a premature "not ready".
# ---------------------------------------------------------------------------


def test_disconnect_no_longer_crashes_a_concurrent_in_flight_connect_retry() -> None:
    # Before the connect-lock, a disconnect() concurrent with another coroutine's in-flight
    # _connect() retry could null self._sock/self.poller out from under it. disconnect() now takes
    # the same lock, waiting for the attempt (bounded by one backoff) instead.
    bad_addr = _unbindable_addr()

    async def scenario() -> tuple[bool, int]:
        sock = UDPSocket(bad_addr, mode="server")
        try:
            t0 = time.ticks_ms()
            connect_task = asyncio.create_task(sock._connect())
            await asyncio.sleep(_FIRST_ATTEMPT_S)  # let it fail its first attempt and start backing off
            await sock.disconnect()  # must not raise, and must not crash connect_task either
            await connect_task
            elapsed = time.ticks_diff(time.ticks_ms(), t0)
            return sock.connected, elapsed
        finally:
            await sock.disconnect()

    connected, elapsed = run(scenario())
    assert connected is False  # bad_addr never becomes bindable
    # disconnect() waited out the one backoff the failed attempt holds the lock for
    assert elapsed >= _RETRY_BACKOFF_MS - int(_FIRST_ATTEMPT_S * 1000), elapsed
    assert elapsed < _RETRY_CYCLE_MAX_MS  # ...but didn't hang forever either


def test_concurrent_caller_joins_an_in_flight_connect_instead_of_a_premature_none() -> None:
    # A coroutine calling a public method while another's _connect() was mid-retry used to get a
    # spurious None immediately instead of waiting. B's sendto() must block until A's attempt
    # resolves, then genuinely succeed on the fresh attempt it makes once A's has failed.
    bad_addr = _unbindable_addr()
    good_addr = _make_addr()

    async def scenario(clock: DrivenTime) -> tuple[bool, int | None]:
        sock = UDPSocket(bad_addr, mode="server")
        try:
            a_task = asyncio.create_task(sock._connect())
            # A has failed its first attempt and is backing off, holding the lock, on the driven clock
            await clock.run_until(lambda: clock.wakes() == [_RETRY_BACKOFF_MS] and sock._connect_lock.locked(), 0)
            sock._addr = good_addr  # the fault clears while A still holds the lock
            b_task = asyncio.create_task(sock.sendto(b"x", good_addr))
            clock.advance(_RETRY_BACKOFF_MS)
            await a_task
            b_result = await b_task
            return sock.connected, b_result
        finally:
            await sock.disconnect()

    with DrivenTime(asy_udp_socket, sleeps=True) as clock:
        connected, b_result = run(scenario(clock))
    assert connected is True
    assert b_result == 1  # len(b"x") - B's call succeeded once A's retry succeeded, not None


def test_cancelling_a_task_waiting_on_the_connect_lock_leaves_it_healthy() -> None:
    # The other half of the same concern: B blocked *waiting* to acquire the lock (not holding
    # it) gets cancelled - confirms this doesn't corrupt the lock's internal waiter state, so a
    # later caller can still acquire it once the current holder finishes.
    bad_addr = _unbindable_addr()

    async def scenario() -> bool:
        sock = UDPSocket(bad_addr, mode="server")
        a_task = asyncio.create_task(sock._connect())
        await asyncio.sleep(_FIRST_ATTEMPT_S)
        b_task = asyncio.create_task(sock.disconnect())  # blocks waiting for the lock A holds
        await asyncio.sleep(_TASK_PARK_S)  # let B actually start waiting
        b_task.cancel()
        b_cancelled_cleanly = False
        try:
            await b_task
        except asyncio.CancelledError:
            b_cancelled_cleanly = True

        await a_task  # A completes; a lock B's cancel left held would hang it, or the disconnect below
        await sock.disconnect()
        return b_cancelled_cleanly

    assert run(scenario())


def test_cancelling_connect_or_ready_at_each_await_leaves_the_lock_free() -> None:
    # Driven turns of half each path's one sleep (the connect's backoff, the listen's idle poll), so each wait is a cancel
    # point. The sockets are real loopback descriptors, so their own poll stays real (the hang rule concerns non-fd objects).
    good_addr = _make_addr()
    ledger = SocketLedger(asy_udp_socket)

    async def build_bad() -> UDPSocket:
        return UDPSocket(_unbindable_addr(), mode="server")

    async def build_good() -> UDPSocket:
        return UDPSocket(good_addr, mode="server")

    async def connect(sock: UDPSocket) -> None:
        await sock._connect()

    async def listen(sock: UDPSocket) -> None:
        await sock.recvfrom(DNS_UDP_MAX)  # no deadline: the idle poll, until cancelled

    def invariants(sock: UDPSocket) -> None:
        assert_unlocked(_connect_lock=sock._connect_lock)

    async def reconnect(sock: UDPSocket) -> None:
        await sock.disconnect()  # every caller tears its socket down in its own finally
        sock._addr = good_addr  # a following connect to a good address succeeds; then no socket is left open
        await sock._connect()
        connected = sock.connected
        await sock.disconnect()
        ledger.assert_closed()
        assert connected, "the next connect to a good address failed"

    with DrivenTime(asy_udp_socket, sleeps=True) as clock, ledger:
        counts = (
            cancel_at_each_await(build_bad, connect, invariants, turn=lambda: clock.elapse(_RETRY_BACKOFF_MS // 2), teardown=reconnect),
            cancel_at_each_await(build_good, listen, invariants, max_steps=4, turn=lambda: clock.elapse(_POLL_IDLE_MS // 2), teardown=reconnect, endless=True),
        )
        assert clock.wakes() == [], clock.wakes()
    assert counts == (2, 4), counts  # the connect completes at its backoff's end; the listen never does


# ---------------------------------------------------------------------------
# Fifth pass: already-correct boundary/misuse behaviors, confirmed directly, previously untested
# ---------------------------------------------------------------------------


def test_write_on_an_unconnected_server_mode_socket_returns_none_sentinel() -> None:
    # write() semantically requires a connected socket, so calling it on a bound-but-unconnected
    # server-mode socket is a caller misuse this file deliberately does not guard structurally.
    # The real ENOTCONN-style OSError is caught like any other socket failure.
    addr = _make_addr()

    async def scenario() -> int | None:
        server = UDPSocket(addr, mode="server")
        try:
            await server._connect()
            assert server.connected
            return await server.write(b"x")
        finally:
            await server.disconnect()

    assert run(scenario()) is None


def test_sendto_empty_bytes_succeeds() -> None:
    # UDP allows a zero-length outgoing datagram, symmetric to the zero-length *receive* case
    # already covered - confirmed directly this just works, no exception.
    addr = _make_addr()

    async def scenario() -> int | None:
        server = UDPSocket(addr, mode="server")
        try:
            await server._connect()
            return await server.sendto(b"", _make_addr())
        finally:
            await server.disconnect()

    assert run(scenario()) == 0


def test_recvfrom_buf_zero_returns_empty_bytes_not_the_timeout_sentinel() -> None:
    # An extreme instance of the documented truncation contract, not a new behavior: buf=0
    # against a genuinely pending datagram returns (b"", addr), not the (None, None) timeout
    # sentinel - distinguishing "nothing because buf=0" from "nothing because nothing arrived".
    addr = _make_addr()
    peer_addr = _make_addr()

    async def scenario() -> bytes | None:
        server = UDPSocket(addr, mode="server")
        peer = _AdversarialPeer(peer_addr)
        try:
            await server._connect()
            peer.send(b"real data", addr)
            await asyncio.sleep(_KERNEL_QUEUE_S)
            data, _ = await server.recvfrom(0, timeout_ms=_RECV_TIMEOUT_MS)
            return data
        finally:
            peer.close()
            await server.disconnect()

    assert run(scenario()) == b""


def test_disconnect_on_a_fresh_never_connected_object_is_a_clean_no_op() -> None:
    addr = _make_addr()

    async def scenario() -> tuple[bool, bool]:
        sock = UDPSocket(addr, mode="client")
        await sock.disconnect()  # _connect() was never called - must not raise
        return sock._sock is None, sock.connected is False

    sock_is_none, not_connected = run(scenario())
    assert sock_is_none and not_connected


# ---------------------------------------------------------------------------
# Sixth pass: ready()'s poll loop sits inside its try/except, and a cancel still propagates through it.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# redirect_udp_port(): the shared stand-in for a privileged port (DNS 53, NTP 123) in other files' tests
# ---------------------------------------------------------------------------


def test_the_port_redirect_maps_only_its_port_and_counts_constructions() -> None:
    original = asy_udp_socket.UDPSocket
    with redirect_udp_port(asy_udp_socket, 53, 23053) as redirect:
        redirected = asy_udp_socket.UDPSocket
        assert redirected is not original
        mapped = redirected(("127.0.0.1", 53), mode="client")
        other = redirected(("127.0.0.1", 54))
        try:
            redirected(b"\x00" * 16)  # type: ignore[arg-type]
            raise AssertionError("a sockaddr passed the redirect")
        except TypeError:
            pass  # reached the real constructor as given
        assert isinstance(mapped, UDPSocket)
        assert (mapped._addr, mapped._mode) == (("127.0.0.1", 23053), "client")
        assert other._addr == ("127.0.0.1", 54)
        assert redirect.constructed == 3
    assert asy_udp_socket.UDPSocket is original


def test_the_port_redirect_restores_the_module_after_an_exception() -> None:
    original = asy_udp_socket.UDPSocket
    try:
        with redirect_udp_port(asy_udp_socket, 123, 23123):
            raise ValueError("raised inside the block")
    except ValueError:
        pass
    assert asy_udp_socket.UDPSocket is original


def test_a_redirected_socket_reaches_the_fake_port() -> None:
    server_addr = _make_addr()

    async def scenario() -> "tuple[int | None, bytes | None]":
        server = UDPSocket(server_addr, mode="server")
        with redirect_udp_port(asy_udp_socket, 53, server_addr[1]):
            client = asy_udp_socket.UDPSocket(("127.0.0.1", 53), mode="client")
        try:
            await server._connect()
            sent = await client.write(b"query")
            data, _ = await server.recvfrom(64, timeout_ms=_REPLY_TIMEOUT_MS)
            return sent, data
        finally:
            await client.disconnect()
            await server.disconnect()

    assert run(scenario()) == (5, b"query")



# ---------------------------------------------------------------------------
# The poll loop's shape: the default no-deadline wait, a zero or one-ms timeout, ipoll(0) only, a POLLHUP-only
# event, a socket whose setup failed, and no socket call once a deadline passed; then the setup's own socket calls.
# ---------------------------------------------------------------------------


class _RecordingPoller:
    # Bounded stand-in, never a real select.poll(): reports `event` (none when 0) and records each ipoll() timeout.
    def __init__(self, event: int = 0) -> None:
        self.event = event
        self.ipoll_timeouts: list[int] = []

    def ipoll(self, timeout: int) -> "list[tuple[object, int]]":
        self.ipoll_timeouts.append(timeout)
        return [(None, self.event)] if self.event else []

    def register(self, *_args: object) -> None:
        pass

    def unregister(self, *_args: object) -> None:
        pass


def _default_wait_sleeps(call: "Callable[[UDPSocket], Awaitable[object]]") -> "list[int]":
    # One call with no timeout_ms given, on a bound socket whose poller never reports: its first two poll sleeps.
    recorder = _RecordingAsyncio(asy_udp_socket.asyncio, stop_after=2)

    async def scenario() -> None:
        sock = UDPSocket(_make_addr(), mode="server")
        try:
            await sock._connect()
            sock.poller = _RecordingPoller()  # type: ignore[assignment]
            asy_udp_socket.asyncio = recorder  # type: ignore[assignment]
            try:
                await call(sock)
            finally:
                asy_udp_socket.asyncio = recorder._real
        finally:
            await sock.disconnect()

    try:
        run(scenario())
    except _EnoughRoundsError:
        pass
    return recorder.sleep_ms_calls


def test_every_io_call_left_without_a_timeout_waits_with_no_deadline_at_the_idle_rate() -> None:
    # The captive DNS listen calls recvfrom() and sendto() with no timeout_ms: the default is a wait with no deadline.
    # The shim's wrappers restate the default, so the product's own two methods are called past them.
    calls: dict[str, Callable[[UDPSocket], Awaitable[object]]] = {
        "ready": lambda sock: sock.ready(select.POLLIN),
        "recvfrom": lambda sock: _unix_port_udp_addr_shim._real_recvfrom(sock, DNS_UDP_MAX),
        "sendto": lambda sock: _unix_port_udp_addr_shim._real_sendto(sock, b"x", sock._addr),
        "write": lambda sock: sock.write(b"x"),
    }
    got = {name: _default_wait_sleeps(call) for name, call in calls.items()}
    assert got == {name: [_POLL_IDLE_MS, _POLL_IDLE_MS] for name in calls}, got


def test_a_zero_timeout_is_a_wait_with_no_deadline_at_the_idle_rate() -> None:
    # Only timeout_ms > 0 sets a deadline: 0 waits like the default -1, at the idle rate.
    sleeps = _record_ready_sleeps(0, stop_after=2)
    assert sleeps == [_POLL_IDLE_MS, _POLL_IDLE_MS], sleeps


def test_a_one_ms_deadline_polls_at_the_transaction_rate_and_ends() -> None:
    # The smallest deadline is still a deadline: transaction-rate rounds, and ready() answers False soon after it.
    recorder = _RecordingAsyncio(asy_udp_socket.asyncio, stop_after=_DEADLINE_CANCEL_ROUNDS)
    sock = UDPSocket(_make_addr(), mode="server")
    asy_udp_socket.asyncio = recorder  # type: ignore[assignment]
    try:
        result = run(sock.ready(select.POLLIN, timeout_ms=1))
    finally:
        asy_udp_socket.asyncio = recorder._real
        run(sock.disconnect())
    assert result is False
    assert recorder.sleep_ms_calls, recorder.sleep_ms_calls
    assert all(ms == _POLL_WAIT_MS for ms in recorder.sleep_ms_calls), recorder.sleep_ms_calls


def test_every_poll_round_asks_ipoll_for_no_wait() -> None:
    # ipoll() with any other timeout would hold the whole asyncio loop inside one poll call.
    poller = _RecordingPoller()

    async def scenario() -> bool:
        sock = UDPSocket(_make_addr(), mode="server")
        try:
            await sock._connect()
            sock.poller = poller  # type: ignore[assignment]
            return await sock.ready(select.POLLIN, timeout_ms=_READY_EMPTY_TIMEOUT_MS)
        finally:
            await sock.disconnect()

    assert run(scenario()) is False
    assert poller.ipoll_timeouts, poller.ipoll_timeouts
    assert all(t == 0 for t in poller.ipoll_timeouts), poller.ipoll_timeouts


def test_a_pollhup_alone_answers_ready_at_once() -> None:
    # A hang-up is reported whatever the mask asked for, so the caller's own socket call surfaces it.
    async def scenario(event: int) -> bool:
        sock = UDPSocket(_make_addr(), mode="server")
        try:
            await sock._connect()
            sock.poller = _RecordingPoller(event)  # type: ignore[assignment]
            return await sock.ready(select.POLLIN, timeout_ms=_READY_EMPTY_TIMEOUT_MS)
        finally:
            await sock.disconnect()

    assert run(scenario(select.POLLHUP)) is True
    assert run(scenario(select.POLLERR)) is True


def test_ready_on_a_socket_whose_setup_failed_answers_false() -> None:
    sock = UDPSocket(_unbindable_addr(), mode="server")
    try:
        assert run(sock.ready(select.POLLIN, timeout_ms=_READY_EMPTY_TIMEOUT_MS)) is False
        assert sock.connected is False
    finally:
        run(sock.disconnect())


def test_no_socket_call_runs_once_the_deadline_passed() -> None:
    # A queued datagram stays unread and nothing is sent when ready() answered False at its deadline.
    server_addr = _make_addr()

    async def scenario() -> "tuple[object, object, object, bytes | None]":
        server = UDPSocket(server_addr, mode="server")
        client = UDPSocket(server_addr, mode="client")
        peer = _AdversarialPeer(_make_addr())
        try:
            await server._connect()
            await client._connect()
            peer.send(b"queued", server_addr)
            await asyncio.sleep(_KERNEL_QUEUE_S)
            real = server.poller
            server.poller = _RecordingPoller()  # type: ignore[assignment]
            recv = await server.recvfrom(64, timeout_ms=_RECV_EMPTY_TIMEOUT_MS)
            server.poller = real
            client.poller = _RecordingPoller()  # type: ignore[assignment]
            sent = await client.sendto(b"late", server_addr, timeout_ms=_RECV_EMPTY_TIMEOUT_MS)
            written = await client.write(b"late", timeout_ms=_RECV_EMPTY_TIMEOUT_MS)
            await asyncio.sleep(_KERNEL_QUEUE_S)
            data, _ = await server.recvfrom(64, timeout_ms=_REPLY_TIMEOUT_MS)
            return recv, sent, written, data
        finally:
            peer.close()
            await client.disconnect()
            await server.disconnect()

    recv, sent, written, data = run(scenario())
    assert recv == (None, None), recv
    assert sent is None, sent
    assert written is None, written
    assert data == b"queued", data


class _SetupSocket:
    # Records the socket calls _connect() makes; nothing reaches the kernel.
    def __init__(self, calls: "list[tuple[object, ...]]") -> None:
        self._calls = calls

    def setsockopt(self, level: int, opt: int, val: int) -> None:
        self._calls.append(("setsockopt", level, opt, bool(val)))

    def setblocking(self, flag: bool) -> None:
        self._calls.append(("setblocking", flag))

    def connect(self, _addr: object) -> None:
        self._calls.append(("connect",))

    def bind(self, _addr: object) -> None:
        self._calls.append(("bind",))

    def close(self) -> None:
        self._calls.append(("close",))


class _SetupSocketModule:
    AF_INET = socket.AF_INET
    SOCK_DGRAM = socket.SOCK_DGRAM
    SOL_SOCKET = socket.SOL_SOCKET
    SO_REUSEADDR = socket.SO_REUSEADDR

    def __init__(self, calls: "list[tuple[object, ...]]") -> None:
        self._calls = calls

    def socket(self, family: int, kind: int) -> _SetupSocket:
        self._calls.append(("socket", family, kind))
        return _SetupSocket(self._calls)


class _SetupPoller(_RecordingPoller):
    def __init__(self, calls: "list[tuple[object, ...]]") -> None:
        super().__init__()
        self._calls = calls

    def register(self, *args: object) -> None:
        self._calls.append(("register", args[-1]))


class _SetupSelectModule:
    POLLIN = select.POLLIN
    POLLOUT = select.POLLOUT
    POLLERR = select.POLLERR
    POLLHUP = select.POLLHUP

    def __init__(self, calls: "list[tuple[object, ...]]") -> None:
        self._calls = calls

    def poll(self) -> _SetupPoller:
        return _SetupPoller(self._calls)


def test_setup_makes_a_reusable_non_blocking_socket_polled_for_in_and_out() -> None:
    # Non-blocking is what keeps a socket call that meets no readiness off the loop; the mode picks connect or bind.
    got = {}
    for mode in ("client", "server", "bogus"):  # a mode outside the two binds, as a server does
        calls: list[tuple[object, ...]] = []
        saved = (asy_udp_socket.socket, asy_udp_socket.select)
        asy_udp_socket.socket = _SetupSocketModule(calls)  # type: ignore[assignment]
        asy_udp_socket.select = _SetupSelectModule(calls)  # type: ignore[assignment]
        try:
            sock = UDPSocket(_make_addr(), mode=mode)  # type: ignore[arg-type]  # a loop variable over both modes
            run(sock._connect())
            got[mode] = (sock.connected, list(calls))
            run(sock.disconnect())
        finally:
            asy_udp_socket.socket, asy_udp_socket.select = saved
    setup = [
        ("socket", socket.AF_INET, socket.SOCK_DGRAM),
        ("setsockopt", socket.SOL_SOCKET, socket.SO_REUSEADDR, True),
        ("setblocking", False),
        ("register", select.POLLIN | select.POLLOUT),
    ]
    assert got == {"client": (True, setup + [("connect",)]), "server": (True, setup + [("bind",)]), "bogus": (True, setup + [("bind",)])}, got


if __name__ == "__main__":
    import microtest

    microtest.run(globals())
