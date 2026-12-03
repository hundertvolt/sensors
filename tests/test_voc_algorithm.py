"""The VOC Index port: the fixed-point helpers and the whole algorithm against Sensirion's C, and its persisted state and
restore."""

import struct

import micropython
from _async_harness import run
from _fram_builders import make_fram_manager
from voc_reference_vectors import DIV, EXP, INDEX_CRC32, INDEX_EVERY_500, MUL, SQRT, SRAW_COUNT, sraw_sequence

import voc_algorithm
from crc_checks import CRC32
from voc_algorithm import VOCAlgorithm

try:
    from typing import TYPE_CHECKING
except ImportError:  # typing has no runtime presence on MicroPython, on-device or in the Unix-port test build
    TYPE_CHECKING = False

if TYPE_CHECKING:
    from collections.abc import Callable

# The 32 persisted fields in pack_into()'s order; F16(n) is n in the port's Q16.16.
_PERSISTED_FIELDS = (
    "mvoc_index_offset", "mtau_mean_variance_hours", "mgating_max_duration_minutes", "msraw_std_initial", "muptime",
    "msraw", "mvoc_index", "m_mean_variance_estimator_gating_max_duration_minutes",
    "m_mean_variance_estimator_initialized", "m_mean_variance_estimator_mean", "m_mean_variance_estimator_sraw_offset",
    "m_mean_variance_estimator_std", "m_mean_variance_estimator_gamma", "m_mean_variance_estimator_gamma_initial_mean",
    "m_mean_variance_estimator_gamma_initial_variance", "m_mean_variance_estimator_gamma_mean",
    "m_mean_variance_estimator__gamma_variance", "m_mean_variance_estimator_uptime_gamma",
    "m_mean_variance_estimator_uptime_gating", "m_mean_variance_estimator_gating_duration_minutes",
    "m_mean_variance_estimator_sigmoid_l", "m_mean_variance_estimator_sigmoid_k", "m_mean_variance_estimator_sigmoid_x0",
    "m_mox_model_sraw_std", "m_mox_model_sraw_mean", "m_sigmoid_scaled_offset", "m_adaptive_lowpass_a1",
    "m_adaptive_lowpass_a2", "m_adaptive_lowpass_initialized", "m_adaptive_lowpass_x1", "m_adaptive_lowpass_x2",
    "m_adaptive_lowpass_x3",
)


def _f16(x: float) -> int:
    # C's F16() (libfixmath fix16.h): x * 65536, rounded half away from zero - the source folds its constants by it.
    return int(x * 65536.0 + 0.5) if x >= 0 else int(x * 65536.0 - 0.5)


# vocalgorithm_init(), then every sraw_sequence() sample: two tests only read this run, so the first to ask builds it
# once - each index as two little-endian bytes, and every 500th sample's index, pack_into() result and packed state.
_REFERENCE_TRAJECTORY: "list[tuple[bytearray, list[tuple[int, int, bool, bytes]]]]" = []


def reference_trajectory() -> "tuple[bytearray, list[tuple[int, int, bool, bytes]]]":
    if not _REFERENCE_TRAJECTORY:
        algo = VOCAlgorithm()
        algo.vocalgorithm_init()
        indices = bytearray(2 * SRAW_COUNT)
        checkpoints: list[tuple[int, int, bool, bytes]] = []
        buf = bytearray(VOCAlgorithm.get_params_memsize())
        for i, sraw in enumerate(sraw_sequence()):
            voc_index = algo.vocalgorithm_process(sraw)
            indices[2 * i] = voc_index & 0xFF
            indices[2 * i + 1] = voc_index >> 8
            if i % 500 == 0:
                checkpoints.append((i, voc_index, algo.params.pack_into(buf), bytes(buf)))
        _REFERENCE_TRAJECTORY.append((indices, checkpoints))
    return _REFERENCE_TRAJECTORY[0]


# ---------------------------------------------------------------------------
# get_params_memsize / initial state
# ---------------------------------------------------------------------------


def test_a_process_step_converts_no_float_on_a_64_bit_port() -> None:
    # Constants folded to ints and mul/div as exact int products: a step past the 45 s blackout makes no float, so on
    # this port (every int under 2**62 small) it runs with the heap locked; rp2's 31-bit ints still box the products.
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    for i in range(60):
        algo.vocalgorithm_process(20000 + (i * 7919) % 33000)
    micropython.heap_lock()
    try:
        for i in range(60):
            algo.vocalgorithm_process(20000 + (i * 7919) % 33000)
    finally:
        micropython.heap_unlock()


def test_get_params_memsize_matches_struct_size() -> None:
    assert VOCAlgorithm.get_params_memsize() == 256 == struct.calcsize("<32q")


def test_fresh_instance_has_zeroed_dynamic_state() -> None:
    algo = VOCAlgorithm()
    assert algo.params.muptime == 0
    assert algo.params.msraw == 0
    assert algo.params.mvoc_index == 0
    # __init__ delegates to reset(); vocalgorithm_init() (called separately by the driver) is what
    # actually fills in the fixed-point defaults - confirms these two steps stay distinct.
    assert algo.params.mvoc_index_offset == 0


def test_init_sets_up_default_tuning_parameters() -> None:
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    # mvoc_index_offset = f16(100) = 100 * 65536
    assert algo.params.mvoc_index_offset == 100 * 65536
    assert algo.params.muptime == 0
    assert algo.params.msraw == 0
    assert algo.params.mvoc_index == 0


# ---------------------------------------------------------------------------
# vocalgorithm_process - blackout, clamping, output range
# ---------------------------------------------------------------------------


def test_process_during_initial_blackout_only_advances_uptime() -> None:
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    for _ in range(45):  # _VOCALGORITHM_INITIAL_BLACKOUT
        voc_index = algo.vocalgorithm_process(30000)
        assert voc_index == 0  # mvoc_index never touched yet, cast(0 + f16(0.5)) == 0
    assert algo.params.muptime == 45 * 65536


def test_process_after_blackout_produces_index_in_documented_range() -> None:
    # Datasheet Table 1: VOC Index output range is 1-500. Blackout uses <=, so muptime==45s (the
    # 46th call, i==45) is still the last blackout call - real processing starts at i==46.
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    last = 0
    for i in range(120):
        last = algo.vocalgorithm_process(30000 + (i % 5) * 200)
        if i >= 46:
            assert 1 <= last <= 500
    assert 1 <= last <= 500


def test_process_sraw_out_of_valid_range_still_produces_an_index() -> None:
    # sraw <= 0 or >= 65000 skips updating msraw, so the cycle runs on the last valid sample, as a repeat of it does;
    # the index lies in the SGP40 datasheet v1.2 Table 1 range, 1-500 VOC Index points.
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    reference = VOCAlgorithm()
    reference.vocalgorithm_init()
    for _ in range(50):  # past blackout
        algo.vocalgorithm_process(30000)
        reference.vocalgorithm_process(30000)
    for out_of_window in (0, 65535):
        voc_index = algo.vocalgorithm_process(out_of_window)
        assert 1 <= voc_index <= 500
        assert voc_index == reference.vocalgorithm_process(30000)


def test_process_sraw_clamped_to_20001_52767_window() -> None:
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    for _ in range(50):
        algo.vocalgorithm_process(30000)
    algo.vocalgorithm_process(1)  # below 20001 -> clamped to 20001 internally
    assert algo.params.msraw == (20001 - 20000) * 65536
    algo.vocalgorithm_process(60000)  # above 52767 -> clamped to 52767 internally
    assert algo.params.msraw == (52767 - 20000) * 65536
    algo.vocalgorithm_process(30000)
    algo.vocalgorithm_process(64999)  # the last valid sraw below 65000, clamped the same way
    assert algo.params.msraw == (52767 - 20000) * 65536


def test_the_first_valid_sample_after_the_blackout_seeds_the_estimator() -> None:
    # A zero sraw leaves msraw at 0, which the estimator skips; the next valid one becomes its offset, C's mean F16(0).
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    p = algo.params
    for _ in range(46):
        algo.vocalgorithm_process(30000)
    algo.vocalgorithm_process(0)
    assert (p.msraw, p.m_mean_variance_estimator_initialized) == (0, 0)
    algo.vocalgorithm_process(30000)
    assert (p.m_mean_variance_estimator_initialized, p.m_mean_variance_estimator_mean) == (1, 0)  # C's true
    assert p.m_mean_variance_estimator_sraw_offset == p.msraw == _f16(10000)


def test_the_index_floor_is_half_an_index_point() -> None:
    # The highest sraw on a fresh estimator scales to index 0, which C floors to F16(0.5) before it rounds to 1.
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    for _ in range(46):
        algo.vocalgorithm_process(30000)
    assert algo.vocalgorithm_process(52767) == 1
    assert algo.params.mvoc_index == _f16(0.5)


def test_process_oscillating_extreme_readings_widens_the_variance_scaling() -> None:
    # Found via direct tracing against the real interpreter: the mean/variance estimator's "c > 1440.0 ->
    # additional_scaling = 4.0" branch and the adaptive lowpass filter's "abs_delta < 0 -> negate" branch
    # are only reached once the internal variance estimate has grown large.
    #
    # A smoothly-varying reading, like the other process() tests above, never drives it there; sustained
    # min/max oscillation across many cycles does.
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    last = 0
    for i in range(400):
        sraw = 20500 if i % 2 == 0 else 52500
        last = algo.vocalgorithm_process(sraw)
    assert 1 <= last <= 500  # still a valid index despite the adversarial input


def test_process_sustained_extreme_low_then_high_readings_clamps_the_sigmoid() -> None:
    # Each estimator branch this reaches hangs on its uptime counters, so they are restored (as from FRAM), not counted:
    # at 4953 s, what 5000 low readings leave, a full-scale step overflows _fix16_mul(std, std / 256); from 7703 s the
    # gamma-mean sigmoid (x0 2700 s, k 0.01) is past its x > 50 clamp, and the variance one (x0 5220 s) at 1 s below -50.
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    for _ in range(46):  # the blackout calls, as in the after-blackout test above
        algo.vocalgorithm_process(20001)
    for uptime, sraw in ((None, 20001), (4953, 52767), (7702, 52767)):
        if uptime is not None:
            algo.params.m_mean_variance_estimator_uptime_gamma = _f16(uptime)
            algo.params.m_mean_variance_estimator_uptime_gating = _f16(uptime)
        for _ in range(100):
            assert 1 <= algo.vocalgorithm_process(sraw) <= 500  # still a valid index despite the sustained-extreme input


# ---------------------------------------------------------------------------
# reset
# ---------------------------------------------------------------------------


def test_reset_reinitializes_to_fresh_state() -> None:
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    for i in range(60):
        algo.vocalgorithm_process(30000 + i * 50)
    assert algo.params.muptime > 0
    algo.vocalgorithm_reset()
    assert algo.params.muptime == 0
    assert algo.params.msraw == 0
    assert algo.params.mvoc_index == 0
    assert algo.params.mvoc_index_offset == 100 * 65536  # vocalgorithm_init() ran again


# ---------------------------------------------------------------------------
# get_states / set_states - Sensirion's own short-interruption-only API
# ---------------------------------------------------------------------------


def test_get_states_set_states_round_trip_mean_and_std() -> None:
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    for i in range(60):
        algo.vocalgorithm_process(30000 + i * 37)
    state0, state1 = algo._vocalgorithm_get_states()

    fresh = VOCAlgorithm()
    fresh.vocalgorithm_init()
    fresh._vocalgorithm_set_states(state0, state1)
    assert fresh.params.msraw == state0
    assert fresh.params.m_mean_variance_estimator_initialized  # C's true: the next sample updates, not reseeds
    _got0, got1 = fresh._vocalgorithm_get_states()
    assert got1 == state1


# ---------------------------------------------------------------------------
# vocalgorithm_proc_ser_des - pack/unpack full-state persistence (the FRAM backup mechanism)
# ---------------------------------------------------------------------------


def test_proc_ser_des_no_buf_never_serializes_or_deserializes() -> None:
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    voc_index, serialized, deserialized = algo.vocalgorithm_proc_ser_des(30000, None, serialize=True, deserialize=True)
    assert isinstance(voc_index, int)
    assert serialized is False
    assert deserialized is False


def test_proc_ser_des_serialize_writes_full_state_into_buffer() -> None:
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    for i in range(50):
        algo.vocalgorithm_process(30000 + i * 11)
    buf = bytearray(VOCAlgorithm.get_params_memsize())
    _voc_index, serialized, deserialized = algo.vocalgorithm_proc_ser_des(31000, buf, serialize=True, deserialize=False)
    assert serialized is True
    assert deserialized is False
    assert buf != bytearray(len(buf))  # not left all-zero


def test_pack_into_unpack_from_round_trip_is_byte_exact() -> None:
    # Pure pack/unpack fidelity, via DFRobot_vocalgorithmParams directly - vocalgorithm_proc_ser_des()
    # itself always also runs vocalgorithm_process() around (de)serializing (see the next test), so
    # isolating just the struct round-trip needs the params object's own methods, not that wrapper.
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    for i in range(80):
        algo.vocalgorithm_process(30000 + (i * 53) % 4000)
    buf = bytearray(VOCAlgorithm.get_params_memsize())
    assert algo.params.pack_into(buf) is True
    original_state = dict(algo.params.__dict__)

    restored = VOCAlgorithm()  # a fresh instance, never initialized
    assert restored.params.unpack_from(buf) is True
    assert dict(restored.params.__dict__) == original_state


def test_proc_ser_des_restore_resumes_identically_to_the_original() -> None:
    # This is the actual mechanism asy_sgp40_driver.py relies on to survive a reboot: not Sensirion's own
    # get_states()/set_states(), which carry mean and std only, but a full 32-field dump and restore, the
    # uptime_gamma/uptime_gating learning-progress counters included.
    #
    # vocalgorithm_proc_ser_des() always processes the given sraw around (de)serializing, so a restore-with-
    # deserialize call also advances state by one sample, exactly as the original would have - proven below
    # by feeding both the same sample and comparing.
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    for i in range(80):
        algo.vocalgorithm_process(30000 + (i * 53) % 4000)
    buf = bytearray(VOCAlgorithm.get_params_memsize())
    assert algo.params.pack_into(buf) is True

    restored = VOCAlgorithm()  # a fresh instance, never initialized
    voc_index_original = algo.vocalgorithm_process(30500)
    voc_index_restored, _serialized, deserialized = restored.vocalgorithm_proc_ser_des(30500, buf, deserialize=True)
    assert deserialized is True
    assert voc_index_restored == voc_index_original

    # Continuing to process on both from here must keep producing identical output.
    for i in range(10):
        a = algo.vocalgorithm_process(30000 + i * 90)
        b = restored.vocalgorithm_process(30000 + i * 90)
        assert a == b


def test_proc_ser_des_offset_places_state_at_given_position() -> None:
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    for i in range(30):
        algo.vocalgorithm_process(30000 + i * 7)
    size = VOCAlgorithm.get_params_memsize()
    buf = bytearray(16 + size)
    algo.vocalgorithm_proc_ser_des(30500, buf, serialize=True, offset=16)
    assert buf[0:16] == bytearray(16)  # nothing written before the offset
    assert buf[16:] != bytearray(size)


def test_pack_into_buffer_too_small_returns_false_not_raise() -> None:
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    too_small = bytearray(VOCAlgorithm.get_params_memsize() - 1)
    assert algo.params.pack_into(too_small) is False


def test_unpack_from_buffer_too_small_returns_false_not_raise() -> None:
    algo = VOCAlgorithm()
    too_small = bytearray(VOCAlgorithm.get_params_memsize() - 1)
    assert algo.params.unpack_from(too_small) is False


class _RaisingStruct:
    # Stands in for the module's struct: both calls the persisted state makes raise the given exception.
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def pack_into(self, *_args: object) -> None:
        raise self._exc

    def unpack_from(self, *_args: object) -> "tuple[int, ...]":
        raise self._exc


def _with_struct(exc: BaseException, call: "Callable[[], bool]") -> bool:
    real = voc_algorithm.struct
    voc_algorithm.struct = _RaisingStruct(exc)  # type: ignore[assignment]  # monkeypatch, restored below
    try:
        return call()
    finally:
        voc_algorithm.struct = real


def test_a_buffer_or_offset_struct_refuses_is_a_false_answer() -> None:
    # A read-only buffer (TypeError) and an offset past a machine word (OverflowError), as struct raises them.
    params = VOCAlgorithm().params
    assert params.pack_into(memoryview(bytes(VOCAlgorithm.get_params_memsize()))) is False  # a read-only memoryview
    assert params.pack_into(bytearray(VOCAlgorithm.get_params_memsize()), offset=1 << 70) is False
    assert params.unpack_from(bytearray(VOCAlgorithm.get_params_memsize()), offset=1 << 70) is False


def test_a_stack_overflow_or_an_allocation_failure_in_the_state_codec_propagates() -> None:
    # The handlers take only what struct raises for a bad buffer or offset: anything else, a C-stack overflow or the
    # unpack's allocation failing among them, reaches the SGP40 read path's own handler, which logs its text.
    params = VOCAlgorithm().params
    buf = bytearray(VOCAlgorithm.get_params_memsize())
    cases = (
        (RuntimeError("maximum recursion depth exceeded"), lambda: params.pack_into(buf)),
        (RuntimeError("maximum recursion depth exceeded"), lambda: params.unpack_from(buf)),
        (MemoryError("injected for the handler"), lambda: params.unpack_from(buf)),
    )
    for exc, call in cases:
        try:
            _with_struct(exc, call)
            raised = None
        except (MemoryError, RuntimeError) as e:
            raised = e
        assert raised is exc, (exc, raised)


def test_deserialize_with_malformed_buffer_leaves_algorithm_usable() -> None:
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    bad_buf = bytearray(4)  # far too small
    voc_index, _serialized, deserialized = algo.vocalgorithm_proc_ser_des(30000, bad_buf, deserialize=True)
    assert deserialized is False
    assert isinstance(voc_index, int)  # processing still ran despite the failed deserialize


def test_pack_into_writes_little_endian() -> None:
    algo = VOCAlgorithm()
    expected = bytearray()
    for position, name in enumerate(_PERSISTED_FIELDS):
        value = (position + 1) * 0x01020305 * (-1 if position % 3 == 0 else 1)
        setattr(algo.params, name, value)
        expected += value.to_bytes(8, "little", signed=True)
    buf = bytearray(VOCAlgorithm.get_params_memsize())
    assert algo.params.pack_into(buf) is True
    assert buf == expected


def test_the_ports_own_state_always_restores() -> None:
    _indices, checkpoints = reference_trajectory()
    for i, _voc_index, packed, state in checkpoints:
        assert packed is True, i
        for value in struct.unpack_from("<32q", state):
            assert -0x80000000 <= value <= 0x7FFFFFFF, (i, value)
        assert VOCAlgorithm().params.unpack_from(state) is True, i


# ---------------------------------------------------------------------------
# Fixed-point (fix16) helpers - the arithmetic primitives every formula above builds on
# ---------------------------------------------------------------------------


def test_fix16_mul_and_div_are_approximate_inverses() -> None:
    algo = VOCAlgorithm()
    a = algo._fix16_from_int(10)
    b = algo._fix16_from_int(4)
    product = algo._fix16_mul(a, b)
    assert algo._fix16_cast_to_int(product) == 40
    quotient = algo._fix16_div(product, b)
    assert algo._fix16_cast_to_int(quotient) == 10


def test_fix16_mul_with_a_negative_operand_takes_the_masking_branches() -> None:
    # _fix16_mul()'s two low-word masking branches - the C reference's unsigned-halves trick, reproduced on
    # MicroPython's arbitrary-precision ints - are only reached with a negative operand, and every direct
    # test above passes two positive ones, leaving them exercised only via process()'s internal calls.
    #
    # Pinned directly here instead, the way the _fix16_div minimum-value test does for that function's own
    # negative-input path. Expected values are computed exactly as the approximate-inverses test does, just
    # with a negative operand.
    algo = VOCAlgorithm()
    a = algo._fix16_from_int(10)
    b = algo._fix16_from_int(4)
    positive_product = algo._fix16_mul(a, b)
    assert algo._fix16_cast_to_int(positive_product) == 40  # the all-positive reference case

    assert algo._fix16_cast_to_int(algo._fix16_mul(-a, b)) == -40  # inarg0 < 0 branch
    assert algo._fix16_cast_to_int(algo._fix16_mul(a, -b)) == -40  # inarg1 < 0 branch
    assert algo._fix16_cast_to_int(algo._fix16_mul(-a, -b)) == 40  # both branches, sign cancels
    # Exact fixed-point values, not just their truncated integer part: a single negated operand
    # must produce the exact negation of the positive product, and negating both must return it.
    assert algo._fix16_mul(-a, b) == -positive_product
    assert algo._fix16_mul(a, -b) == -positive_product
    assert algo._fix16_mul(-a, -b) == positive_product


def test_fix16_div_by_zero_returns_minimum_sentinel() -> None:
    algo = VOCAlgorithm()
    assert algo._fix16_div(algo._fix16_from_int(5), 0) == -0x80000000  # _FIX16_MINIMUM


def test_fix16_mul_overflow_returns_overflow_sentinel() -> None:
    # fix16 has 16 integer bits (signed) - a real product past ~32767 can't be represented.
    algo = VOCAlgorithm()
    a = algo._fix16_from_int(200)
    b = algo._fix16_from_int(200)  # 200*200 = 40000 > 32767
    assert algo._fix16_mul(a, b) == -0x80000000  # _FIX16_OVERFLOW


def test_fix16_mul_wraps_a_product_rounding_up_to_two_to_the_31() -> None:
    # Products from 2**47 - 2**15 to 2**47 - 1 pass the overflow guard and round to 2**31, which C's int32 result
    # wraps to -2**31 (Sensirion's fix16_mul, compiled and run); the neighbours below stay in range.
    algo = VOCAlgorithm()
    assert algo._fix16_mul(2147450880, 65537) == -0x80000000  # 2**47 - 2**15
    assert algo._fix16_mul(10610063, 13264529) == -0x80000000  # 2**47 - 1
    assert algo._fix16_mul(2147450879, 65537) == 2147483646
    assert algo._fix16_mul(-2147450880, 65537) == -0x80000000


def _mixed_sraw(seed: int, count: int) -> "list[int]":
    # Integer-only LCG: one sample in eight random in -100..70000, one in 10000..60000, the rest edge values.
    picks = (0, 65535, 65536, -1, 1, 20000)
    x, out = seed, []

    def step() -> int:
        nonlocal x
        x = (1103515245 * x + 12345) & 0x7FFFFFFF
        return x >> 8

    for _ in range(count):
        k = step() % 8
        out.append(step() % 70101 - 100 if k == 0 else step() % 50001 + 10000 if k == 1 else picks[k - 2])
    return out


def test_the_index_follows_the_c_reference_through_mixed_and_invalid_samples() -> None:
    # Expected values from Sensirion's sensirion_voc_algorithm.c, compiled and run on the same sequences: the index
    # at the named sample and the sum of every index up to it.
    for seed, count, last, total in ((1, 2750, 254, 859558), (6, 14487, 361, 4412612)):
        algo = VOCAlgorithm()
        algo.vocalgorithm_init()
        indices = [algo.vocalgorithm_process(sraw) for sraw in _mixed_sraw(seed, count)]
        assert (indices[-1], sum(indices)) == (last, total), (seed, indices[-1], sum(indices))


def test_fix16_sqrt_matches_integer_square_root() -> None:
    algo = VOCAlgorithm()
    x = algo._fix16_from_int(144)
    result = algo._fix16_sqrt(x)
    assert algo._fix16_cast_to_int(result) == 12


def test_fix16_sqrt_rounds_its_remainder_as_the_c_reference() -> None:
    # One of the 127 int32 inputs where a 0x7FFF remainder bias would round differently; the value is
    # Sensirion's fix16_sqrt, compiled and run.
    assert VOCAlgorithm()._fix16_sqrt(1094815615) == 8470527


def test_fix16_exp_saturates_at_documented_bounds() -> None:
    algo = VOCAlgorithm()
    # Values from the C reference's own overflow guards (x >= f16(10.3972) -> FIX16_MAXIMUM,
    # x <= f16(-11.7835) -> 0).
    assert algo._fix16_exp(_f16(11.0)) == 0x7FFFFFFF
    assert algo._fix16_exp(_f16(-12.0)) == 0
    assert algo._fix16_exp(_f16(0.0)) == _f16(1.0)  # e^0 == 1


def test_fix16_div_dividing_the_minimum_value_takes_the_shifted_quotient_branch() -> None:
    # Dividing FIX16_MINIMUM by 2 drives divider to bit 31, the branch the divisions above never reach.
    algo = VOCAlgorithm()
    assert algo._fix16_div(-2147483648, 0x20000) == -0x40000000


def test_fix16_div_result_equal_to_minimum_returns_overflow_sentinel() -> None:
    # A second, distinct FIX16_MINIMUM case: here the raw quotient itself comes out exactly at
    # FIX16_MINIMUM before the final sign flip - negating it would overflow right back to the same
    # bit pattern, so _fix16_div() reports it as an overflow rather than a real result.
    algo = VOCAlgorithm()
    assert algo._fix16_div(-2147483648, 65536) == -0x80000000  # _FIX16_OVERFLOW


def test_fix16_div_overflow_returns_the_overflow_sentinel() -> None:
    # A quotient past 16 integer bits shifts bit out of its 32 bits: C's `if (!bit)` path.
    algo = VOCAlgorithm()
    assert algo._fix16_div(-2147483648, 1) == -0x80000000  # _FIX16_OVERFLOW
    assert algo._fix16_div(0x7FFFFFFF, 1) == -0x80000000  # _FIX16_OVERFLOW


def test_fix16_div_by_a_multiple_of_two_to_the_32_returns_at_once() -> None:
    # Wrapped to int32 the divisor is 0, so the call returns the sentinel instead of shifting forever.
    algo = VOCAlgorithm()
    assert algo._fix16_div(_f16(1.0), -(1 << 32)) == -0x80000000  # _FIX16_MINIMUM


# ---------------------------------------------------------------------------
# Reference vectors - the C helpers and the whole C algorithm (tests/voc_reference_vectors.py)
# ---------------------------------------------------------------------------


def test_fix16_helpers_match_the_c_reference_vectors() -> None:
    algo = VOCAlgorithm()
    for a, b, expected in MUL:
        assert algo._fix16_mul(a, b) == expected, ("mul", a, b)
    for a, b, expected in DIV:
        assert algo._fix16_div(a, b) == expected, ("div", a, b)
    for x, expected in SQRT:
        assert algo._fix16_sqrt(x) == expected, ("sqrt", x)
    for x, expected in EXP:
        assert algo._fix16_exp(x) == expected, ("exp", x)


def test_the_index_sequence_matches_the_c_reference() -> None:
    indices, checkpoints = reference_trajectory()
    assert tuple(voc_index for _i, voc_index, _packed, _state in checkpoints) == INDEX_EVERY_500
    framed = CRC32().add(indices)
    assert framed is not None
    assert int.from_bytes(framed[-4:], "big") == INDEX_CRC32


# ---------------------------------------------------------------------------
# Real-FRAM integration and fault propagation - VOCAlgorithm's own pack_into()/unpack_from() through a real
# FRAMManager plus simulated chip, decoupled from asy_sgp40_driver.py entirely, whose own FRAM tests
# exercise the same mechanism but always coupled to a full sensor read cycle. Part E.4's mocking boundary.
# ---------------------------------------------------------------------------


def test_voc_state_round_trips_through_a_real_fram_chunk_across_a_simulated_reboot() -> None:
    manager, chip = make_fram_manager()
    run(manager.setup())
    chunk = manager.get_chunk(VOCAlgorithm.get_params_memsize(), crc=CRC32(), owner="SGP40_VOC")
    assert chunk is not None

    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    for i in range(80):
        algo.vocalgorithm_process(30000 + (i * 53) % 4000)

    async def write() -> None:
        buf = chunk.get_buffer()
        dbuf = buf.get_data_buf()
        assert dbuf is not None
        assert algo.params.pack_into(dbuf) is True
        assert chunk.write_into(buf) is True

    run(write())

    # A second manager sharing the same underlying chip - simulates a real reboot: fresh
    # VOCAlgorithm, never processed a single sample, must recover the exact converged state.
    manager2, _ = make_fram_manager(chip=chip)
    run(manager2.setup())
    chunk2 = manager2.get_chunk(VOCAlgorithm.get_params_memsize(), crc=CRC32(), owner="SGP40_VOC")
    assert chunk2 is not None

    async def read() -> bytearray:
        buf = chunk2.get_buffer()
        assert chunk2.read_into(buf) is True
        dbuf = buf.get_data_buf()
        assert dbuf is not None
        return bytearray(dbuf)

    raw = run(read())
    restored = VOCAlgorithm()  # fresh instance, never initialized
    assert restored.params.unpack_from(raw) is True
    assert dict(restored.params.__dict__) == dict(algo.params.__dict__)

    # Continuing to process on both must produce identical output - proves the *whole* state (not
    # just mean/std) survived a real FRAM round trip, not just the in-memory struct round trip
    # test_pack_into_unpack_from_round_trip_is_byte_exact already covers.
    for i in range(10):
        a = algo.vocalgorithm_process(30000 + i * 90)
        b = restored.vocalgorithm_process(30000 + i * 90)
        assert a == b


def test_voc_state_restore_from_a_hard_fram_read_failure_leaves_algorithm_state_untouched() -> None:
    # Both redundant on-chip copies corrupted, not just one, which would self-heal - so chunk.read_into()
    # cleanly returns False, the shape every other modelled FRAM hardware failure takes.
    #
    # asy_sgp40_driver.py's _run_restore() never calls unpack_from() at all once read_into() has failed -
    # proven here directly against VOCAlgorithm, not inferred from that caller's short-circuit logic.
    manager, chip = make_fram_manager()
    run(manager.setup())
    chunk = manager.get_chunk(VOCAlgorithm.get_params_memsize(), crc=CRC32(), owner="SGP40_VOC")
    assert chunk is not None

    async def write() -> None:
        buf = chunk.get_buffer()
        dbuf = buf.get_data_buf()
        assert dbuf is not None
        writer = VOCAlgorithm()
        writer.vocalgorithm_init()
        for i in range(20):
            writer.vocalgorithm_process(30000 + i * 13)
        assert writer.params.pack_into(dbuf) is True
        assert chunk.write_into(buf) is True

    run(write())
    addr0, addr1 = chunk._block_addr
    chip.memory[addr0] ^= 0xFF  # both copies corrupted - a real, unrecoverable hardware fault
    chip.memory[addr1] ^= 0xFF

    restored = VOCAlgorithm()
    restored.vocalgorithm_init()
    before_state = dict(restored.params.__dict__)

    async def read() -> "bool | None":
        buf = chunk.get_buffer()
        ok = chunk.read_into(buf)
        if ok:
            dbuf = buf.get_data_buf()
            assert dbuf is not None
            restored.params.unpack_from(dbuf)
        return ok

    assert run(read()) is False
    assert dict(restored.params.__dict__) == before_state  # nothing touched restored.params


def test_voc_state_self_heals_from_a_single_corrupted_copy_through_real_fram() -> None:
    # Mirror of the hard-failure test above, but only one of the two redundant copies is
    # corrupted - _FRAMBaseChunk's own dual-copy redundancy must recover from the other,
    # untouched copy and still hand back the exact original state, not just "read succeeded".
    manager, chip = make_fram_manager()
    run(manager.setup())
    chunk = manager.get_chunk(VOCAlgorithm.get_params_memsize(), crc=CRC32(), owner="SGP40_VOC")
    assert chunk is not None

    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    for i in range(30):
        algo.vocalgorithm_process(30000 + i * 19)

    async def write() -> None:
        buf = chunk.get_buffer()
        dbuf = buf.get_data_buf()
        assert dbuf is not None
        assert algo.params.pack_into(dbuf) is True
        assert chunk.write_into(buf) is True

    run(write())
    addr0, _addr1 = chunk._block_addr
    chip.memory[addr0] ^= 0xFF  # only block 0 corrupted

    restored = VOCAlgorithm()

    async def read() -> "bool | None":
        buf = chunk.get_buffer()
        ok = chunk.read_into(buf)
        if ok:
            dbuf = buf.get_data_buf()
            assert dbuf is not None
            restored.params.unpack_from(dbuf)
        return ok

    assert run(read()) is True
    assert dict(restored.params.__dict__) == dict(algo.params.__dict__)


# ---------------------------------------------------------------------------
# Negative offsets and the uncalled tuning API
# ---------------------------------------------------------------------------


def test_pack_into_negative_offset_returns_false_not_raise() -> None:
    # A negative offset counts from the buffer's end, as in CPython (py/modstruct.c, v1.29.0): 300 - 50 leaves no
    # room for the 256-byte state, so struct raises ValueError and pack_into() answers False. No caller passes one.
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    buf = bytearray(300)
    assert algo.params.pack_into(buf, offset=-50) is False


def test_unpack_from_negative_offset_returns_false_not_raise() -> None:
    algo = VOCAlgorithm()
    buf = bytearray(300)
    assert algo.params.unpack_from(buf, offset=-50) is False


def test_set_tuning_parameters_smoke_test_normal_values() -> None:
    # No caller in this codebase uses it; kept as Sensirion-mirroring API surface. A smoke test that it threads the
    # values through and leaves the algorithm usable.
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    algo._vocalgorithm_set_tuning_parameters(
        voc_index_offset=100.0,
        learning_time_hours=12.0,
        gating_max_duration_minutes=180.0,
        std_initial=50.0,
    )
    assert algo.params.mvoc_index_offset == algo._fix16_from_int(100.0)
    assert algo.params.mtau_mean_variance_hours == algo._fix16_from_int(12.0)
    assert algo.params.mgating_max_duration_minutes == algo._fix16_from_int(180.0)
    assert algo.params.msraw_std_initial == algo._fix16_from_int(50.0)
    voc_index = algo.vocalgorithm_process(30000)  # must still produce a valid index afterward
    assert isinstance(voc_index, int)


def test_both_estimator_uptimes_stop_at_the_uptime_limit() -> None:
    # Checked before the step: one sampling interval below the limit steps onto it, at the limit both stay.
    algo = VOCAlgorithm()
    limit, step, params = _f16(32767 - 1), _f16(1), algo.params  # FIX16_MAX less one sampling interval (1 s)
    params.m_mean_variance_estimator_uptime_gamma = params.m_mean_variance_estimator_uptime_gating = limit - step
    for _ in range(2):
        algo._vocalgorithm__mean_variance_estimator___calculate_gamma(0)
        assert (params.m_mean_variance_estimator_uptime_gamma, params.m_mean_variance_estimator_uptime_gating) == (limit, limit)



def test_init_leaves_the_state_the_c_reference_formulas_give() -> None:
    # VocAlgorithm_init() and its __init_instances(), each field as F16() of the header's constants.
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    p = algo.params
    gamma = algo._fix16_div(_f16(64 * (1 / 3600)), _f16(12) + _f16(1 / 3600))
    assert (p.m_mean_variance_estimator_std, p.m_mox_model_sraw_std, p.m_mox_model_sraw_mean) == (_f16(50), _f16(50), 0)
    assert (p.m_mean_variance_estimator_gamma, p.m_mean_variance_estimator_gating_max_duration_minutes) == (gamma, _f16(180))
    assert p.m_mean_variance_estimator_gamma_initial_mean == _f16(64 / 21)
    assert p.m_mean_variance_estimator_gamma_initial_variance == _f16(64 / 2501)
    assert (p.m_mean_variance_estimator_gamma_mean, p.m_mean_variance_estimator__gamma_variance) == (0, 0)
    assert (p.m_mean_variance_estimator_uptime_gamma, p.m_mean_variance_estimator_uptime_gating) == (0, 0)
    assert p.m_mean_variance_estimator_gating_duration_minutes == 0
    assert (p.mtau_mean_variance_hours, p.mgating_max_duration_minutes, p.msraw_std_initial) == (_f16(12), _f16(180), _f16(50))
    assert (p.m_adaptive_lowpass_a1, p.m_adaptive_lowpass_a2, p.m_sigmoid_scaled_offset) == (_f16(1 / 21), _f16(1 / 501), _f16(100))
    algo._vocalgorithm__mean_variance_estimator__set_parameters(_f16(50), _f16(0.1), _f16(180))  # a short learning time
    assert p.m_mean_variance_estimator_gamma == algo._fix16_div(_f16(64 * (1 / 3600)), _f16(0.1) + _f16(1 / 3600))


def _settled_gating(duration: int) -> VOCAlgorithm:
    # Both estimator uptimes at their limit, so the initial-phase sigmoids read 0 and the gating threshold is F16(340).
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    p = algo.params
    p.m_mean_variance_estimator_uptime_gamma = p.m_mean_variance_estimator_uptime_gating = _f16(32767 - 1)
    p.m_mean_variance_estimator_gating_duration_minutes = duration
    algo._vocalgorithm__mean_variance_estimator___calculate_gamma(_f16(340))
    return algo


def test_an_index_at_the_gating_threshold_adds_the_c_gating_step_and_leaves_its_sigmoid() -> None:
    # The sigmoid reads 0.5 at its threshold: the duration grows by F16(1/60) * ((1 - 0.5) * 1.3 - 0.3) minutes.
    algo = _settled_gating(1000)
    p = algo.params
    step = algo._fix16_mul(_f16(1 / 60), algo._fix16_mul(_f16(1) - _f16(0.5), _f16(1 + 0.3)) - _f16(0.3))
    assert p.m_mean_variance_estimator_gating_duration_minutes == 1000 + step
    sigmoid = (p.m_mean_variance_estimator_sigmoid_l, p.m_mean_variance_estimator_sigmoid_k, p.m_mean_variance_estimator_sigmoid_x0)
    assert sigmoid == (_f16(1), _f16(0.09), _f16(340))
    assert p.m_mean_variance_estimator_uptime_gating == _f16(32767 - 1)
    assert _settled_gating(_f16(180)).params.m_mean_variance_estimator_uptime_gating == 0  # past the maximum: restarts


def test_folding_the_mean_into_the_offset_keeps_their_sum() -> None:
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    p = algo.params
    p.m_mean_variance_estimator_initialized = 1
    p.m_mean_variance_estimator_mean, p.m_mean_variance_estimator_sraw_offset = _f16(100), _f16(10)
    algo._vocalgorithm__mean_variance_estimator__process(_f16(110), _f16(100))  # a sample on the mean: no update
    assert (p.m_mean_variance_estimator_mean, algo._vocalgorithm__mean_variance_estimator__get_mean()) == (0, _f16(110))


def test_the_lowpass_starts_from_the_first_sample_after_the_blackout() -> None:
    # A low sraw scales to an index near 100 at once: every filter stage starts there, not at zero.
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    for _ in range(47):
        algo.vocalgorithm_process(20001)
    p = algo.params
    assert p.m_adaptive_lowpass_x1 > _f16(50)
    assert abs(p.m_adaptive_lowpass_x2 - p.m_adaptive_lowpass_x1) <= 2 >= abs(p.m_adaptive_lowpass_x3 - p.m_adaptive_lowpass_x1)


def _c_sigmoid_scaled(algo: VOCAlgorithm, sample: int, offset: int) -> int:
    # VocAlgorithm__sigmoid_scaled__process() with the header's SIGMOID_K, _X0, _L and VOC_INDEX_OFFSET_DEFAULT.
    mul, div = algo._fix16_mul, algo._fix16_div
    x = mul(_f16(-0.0065), sample - _f16(213))
    if x < _f16(-50):
        return _f16(500)
    if x > _f16(50):
        return 0
    if sample >= 0:
        shift = div(_f16(500) - mul(_f16(5), offset), _f16(4))
        return div(_f16(500) + shift, _f16(1) + algo._fix16_exp(x)) - shift
    return mul(div(offset, _f16(100)), div(_f16(500), _f16(1) + algo._fix16_exp(x)))


def test_the_scaled_sigmoid_follows_the_c_formula_on_both_sides_of_zero() -> None:
    algo = VOCAlgorithm()
    for offset in (_f16(100), _f16(250)):
        algo._vocalgorithm__sigmoid_scaled__set_parameters(offset)
        for sample in list(range(_f16(-300), _f16(700), 72931)) + [0, 30637850, _f16(-10000), _f16(10000)]:
            assert algo._vocalgorithm__sigmoid_scaled__process(sample) == _c_sigmoid_scaled(algo, sample, offset), (offset, sample)



def test_fix16_sqrt_of_a_large_value_keeps_its_first_remainder_exact() -> None:
    # Past 2**30 the first pass leaves a remainder above 0xFFFF; both results are the nearest root of x * 2**16.
    algo = VOCAlgorithm()
    assert (algo._fix16_sqrt(2069688576), algo._fix16_sqrt(1588725713)) == (11646421, 10203859)
    assert (algo._fix16_sqrt(2014566267), algo._fix16_sqrt(1837065320)) == (11490283, 10972416)
    assert (algo._fix16_sqrt(1979253568), algo._fix16_sqrt(1328595137)) == (11389133, 9331174)
    assert algo._fix16_sqrt(1 << 30) == 1 << 23  # the first bit already equals the value: sqrt(16384) == 128


def test_the_variance_gamma_follows_the_c_warm_up_sigmoids() -> None:
    # A zero learning time makes gamma large enough that a one-step change in either warm-up sigmoid shows.
    for uptime in range(_f16(5000), _f16(5400), _f16(7)):
        algo = VOCAlgorithm()
        algo.vocalgorithm_init()
        algo._vocalgorithm__mean_variance_estimator__set_parameters(_f16(50), 0, _f16(180))
        p = algo.params
        p.m_mean_variance_estimator_uptime_gamma = uptime - _f16(1)
        algo._vocalgorithm__mean_variance_estimator___calculate_gamma(_f16(-1000))  # far below the gate: it reads 1
        sigmoid = VOCAlgorithm()
        sigmoid._vocalgorithm__mean_variance_estimator___sigmoid__set_parameters(_f16(1), _f16(2700), _f16(0.01))
        mean = sigmoid._vocalgorithm__mean_variance_estimator___sigmoid__process(uptime)
        sigmoid._vocalgorithm__mean_variance_estimator___sigmoid__set_parameters(_f16(1), _f16(5220), _f16(0.01))
        variance = sigmoid._vocalgorithm__mean_variance_estimator___sigmoid__process(uptime)
        gamma = p.m_mean_variance_estimator_gamma
        expected = gamma + algo._fix16_mul(_f16(64 / 2501) - gamma, variance - mean)
        assert p.m_mean_variance_estimator__gamma_variance == expected, uptime


def _one_variance_step(sraw: int, std: int) -> VOCAlgorithm:
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    # A learning time whose one-step update rounds differently under the two scalings.
    algo._vocalgorithm__mean_variance_estimator__set_parameters(_f16(50), 2992, _f16(180))
    p = algo.params
    p.m_mean_variance_estimator_initialized = 1
    p.m_mean_variance_estimator_std = std
    algo._vocalgorithm__mean_variance_estimator__process(sraw, 0)
    return algo


def _std_after_one_step(sraw: int) -> int:
    return _one_variance_step(sraw, _f16(1440)).params.m_mean_variance_estimator_std


def test_the_variance_step_takes_the_absolute_deviation() -> None:
    # A deviation of one step either way puts std + 1 just past F16(1440): both take the larger scaling.
    assert _std_after_one_step(-64) == _std_after_one_step(64)


def test_the_variance_step_scales_only_past_1440() -> None:
    # VocAlgorithm__mean_variance_estimator__process(): F16(4) only once std + |delta| exceeds F16(1440), here at one step.
    for std, sraw in ((_f16(1440) - 2, 128), (_f16(1440) - 1, 128), (_f16(1440) - 1, -128)):
        algo = _one_variance_step(sraw, std)
        mul, div, sqrt = algo._fix16_mul, algo._fix16_div, algo._fix16_sqrt
        delta, gamma = div(sraw, _f16(64)), algo.params.m_mean_variance_estimator__gamma_variance
        scaling = _f16(4) if std + abs(delta) > _f16(1440) else _f16(1)
        root = sqrt(mul(std, div(std, mul(_f16(64), scaling))) + mul(div(mul(gamma, delta), scaling), delta))
        assert algo.params.m_mean_variance_estimator_std == mul(sqrt(mul(scaling, _f16(64) - gamma)), root), (std, sraw)


def test_the_estimator_sigmoid_keeps_its_formula_at_fifty() -> None:
    # C returns 0 only past F16(50): at 50 the saturated exponential still gives the value it gives above 10.4.
    algo = VOCAlgorithm()
    algo._vocalgorithm__mean_variance_estimator___sigmoid__set_parameters(_f16(1), 0, _f16(1))
    process = algo._vocalgorithm__mean_variance_estimator___sigmoid__process
    assert process(_f16(50)) == process(_f16(20)) != process(_f16(50) + 1) == process(_f16(51)) == 0


def test_fix16_mul_rounds_half_a_step_up() -> None:
    # libfixmath adds 0x8000 to a positive product: 0x7FFF / 65536 rounds to 0, 0x8000 / 65536 to 1.
    algo = VOCAlgorithm()
    assert (algo._fix16_mul(0x7FFF, 1), algo._fix16_mul(0x8000, 1)) == (0, 1)
    # A negative one subtracts one more (sensirion_voc_algorithm.c fix16_mul()): -0x7FFF rounds to 0, -0x8000 to -1.
    assert (algo._fix16_mul(-0x7FFF, 1), algo._fix16_mul(-0x8000, 1)) == (0, -1)


def test_int32_wraps_like_the_c_fix16_t() -> None:
    assert (voc_algorithm._int32(0x100000001), voc_algorithm._int32(0x180000000)) == (1, -0x80000000)


def test_the_mox_model_follows_the_c_formula() -> None:
    # VocAlgorithm__mox_model__process() with the header's SRAW_STD_BONUS 220 and VOC_INDEX_GAIN 230.
    algo = VOCAlgorithm()
    mul, div = algo._fix16_mul, algo._fix16_div
    for mean, sraw in ((0, -30773657), (0, -30313424), (_f16(3), _f16(-100)), (_f16(3), _f16(250))):
        algo._vocalgorithm__mox_model__set_parameters(_f16(10), mean)
        assert algo._vocalgorithm__mox_model__process(sraw) == mul(div(sraw - mean, -(_f16(10) + _f16(220))), _f16(230)), sraw


def _c_gating(ug: int, voc: int) -> tuple[int, int, int]:
    # VocAlgorithm__mean_variance_estimator___calculate_gamma() from a fresh init: gamma_mean, gamma_variance, duration.
    algo, s = VOCAlgorithm(), VOCAlgorithm()
    algo.vocalgorithm_init()
    p, mul = algo.params, algo._fix16_mul

    def sigmoid(x: int, x0: int, k: int) -> int:
        s._vocalgorithm__mean_variance_estimator___sigmoid__set_parameters(_f16(1), x0, k)
        return s._vocalgorithm__mean_variance_estimator___sigmoid__process(x)

    g, ug = p.m_mean_variance_estimator_gamma, ug + _f16(1)
    mean, variance = sigmoid(_f16(1), _f16(2700), _f16(0.01)), sigmoid(_f16(1), _f16(5220), _f16(0.01))
    gate_mean = sigmoid(voc, _f16(340) + mul(_f16(170), sigmoid(ug, _f16(2700), _f16(0.01))), _f16(0.09))
    gate_variance = sigmoid(voc, _f16(340) + mul(_f16(170), sigmoid(ug, _f16(5220), _f16(0.01))), _f16(0.09))
    gamma_mean = mul(gate_mean, g + mul(p.m_mean_variance_estimator_gamma_initial_mean - g, mean))
    gamma_variance = mul(gate_variance, g + mul(p.m_mean_variance_estimator_gamma_initial_variance - g, variance - mean))
    return gamma_mean, gamma_variance, max(mul(_f16(1 / 60), mul(_f16(1) - gate_mean, _f16(1.3)) - _f16(0.3)), 0)


def test_the_gating_follows_the_c_formula() -> None:
    # Points where one step in the threshold, the ratio or the clamp changes a result; at (0, 0) the step is negative.
    for ug, voc in ((0, 0), (101842944, 32730634), (181862400, 25208190), (232783872, 26208515), (240058368, 18365967)):
        algo = VOCAlgorithm()
        algo.vocalgorithm_init()
        p = algo.params
        p.m_mean_variance_estimator_uptime_gating = ug
        algo._vocalgorithm__mean_variance_estimator___calculate_gamma(voc)
        got = (p.m_mean_variance_estimator_gamma_mean, p.m_mean_variance_estimator__gamma_variance, p.m_mean_variance_estimator_gating_duration_minutes)
        assert got == _c_gating(ug, voc), (ug, voc)


def test_the_adaptive_lowpass_follows_the_c_formula() -> None:
    # VocAlgorithm__adaptive_lowpass__process() with the header's LP_TAU_FAST 20, LP_TAU_SLOW 500 and LP_ALPHA -0.2.
    algo = VOCAlgorithm()
    algo.vocalgorithm_init()
    mul, div = algo._fix16_mul, algo._fix16_div
    samples, level, seed = [_f16(100)], _f16(100), 82  # a seeded walk of up to 8 index points a step
    for _ in range(60):
        seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
        level = max(0, level + seed % _f16(16) - _f16(8))
        samples.append(level)
    x1 = x2 = x3 = samples[0]
    for sample in samples:
        x1 = mul(_f16(1) - _f16(1 / 21), x1) + mul(_f16(1 / 21), sample)
        x2 = mul(_f16(1) - _f16(1 / 501), x2) + mul(_f16(1 / 501), sample)
        tau = mul(_f16(480), algo._fix16_exp(mul(_f16(-0.2), abs(x1 - x2)))) + _f16(20)
        a3 = div(_f16(1), _f16(1) + tau)
        x3 = mul(_f16(1) - a3, x3) + mul(a3, sample)
        assert algo._vocalgorithm__adaptive_lowpass__process(sample) == x3, sample
    assert algo.params.m_adaptive_lowpass_initialized == 1  # C's true

if __name__ == "__main__":
    import microtest

    microtest.run(globals())
