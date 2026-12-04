# Mutation lanes: uart lane report

Branch `claude/mutation-uart`. Four modules, in the brief's order, each triaged and pushed as it went;
every new test hand-verified against the mutants it closes, every allowlist entry checked to match no
killed mutant in any of the four sessions. No `src/` file changed. Every change is Class B in
`UART_C_PORT_CHANGELOG.md` (B105 to B108: tests and the allowlist only, wire format untouched).

## Full checks

`scripts/_run_checks.sh lint typecheck unit unit-gc` (venv active):

- lint PASS, unit-gc PASS (files 121 passed, 30 skipped, 4 deselected; tests 5505 passed; L2
  scenarios for grkizi, arzi, wozi, dev all PASS; largest twin feed gap 3 of 8000 ms).
- typecheck FAIL on the first run: one finding of this lane's own, the main pass's `arg-type` on
  `len(copied_out(...))` in `test_a_streamed_set_may_short_fill_its_final_chunk` (`bytes | None`);
  fixed by comparing the train's bytes, then lint PASS, typecheck PASS (all three passes and the
  standalone files) and the file 254/254 at both GC stages.
- unit FAIL: L1 tests 5505 passed, 0 failed; `tests_scripts/` 6580 passed, 26 failed, all 26 the
  brief's known environment reds - `test_live_twin_ceiling_parser` (10: Node 22 here, `.nvmrc`
  pins 26) and `test_setup_cross_browser_toolchain_sh` (16: browsers preinstalled). Rerun once:
  the same 26 failed, 5 passed.

## Per module

| Module | Mutants run (skipped) | Test-file time | Wall | Survivors | Gaps closed | Equivalents allowlisted | Leftovers |
|---|---|---|---|---|---|---|---|
| asy_framing_codecs | 328 (66) | 3.15 h | 3163 s | 44 | 4 survivors, 3 tests | 40 entries | 0 |
| asy_uart_driver | 2031 (209) | 48.88 h | 46,967 s (8 legs, 7 at the 6000 s cap) | 374 | 93 survivors, 58 tests | 270 entries | 11 |
| asy_uart_link_driver | 434 (33) | 6.94 h | 2500 s after a leg lost to a container restart | 104 | 73 survivors, 9 tests | 31 entries | 0 |
| asy_uart_comm | 2330 (275) | 53.43 h | about 48,700 s (9 legs: 7 at the 6000 s cap, one lost to a restart after about 30 min, the last 4,870 s) | 295 | 98 survivors, 53 tests (plus added cases in 4 of them) | 197 entries | 0 |

Test-file time is the report's sum over the runs of each module, retries and flaky reruns included,
under 4 workers. The allowlist holds 1062 entries (865 at the lane's start, plus 197 for the comm module
this pass; the codec, driver and link entries went in with their modules).

False kills (killed only by a flaky twin file failing twice, `clock_jump` or `bus_hazard`), rerun one
by one against the module's own test file. No allowlist entry for any of them, since the session
records them as killed:

- asy_uart_driver: 17 - 6 killed by the driver tests, 1 gap (a test), 10 equivalent.
- asy_uart_link_driver: 11 - 10 genuine, 1 equivalent (role identity).
- asy_uart_comm: 22 - 9 genuine (one hangs the file: `_HEADER_LEN ** payload`), 2 gaps (a chunk
  with an earlier UID at the expected index; the command-id scratch is one byte), 11 equivalent
  (annotations and a TYPE_CHECKING alias, role identity, timeout 1 already the backoff base, the RX
  data length, a padding floor of 1 on a refused construction, chunks 0 and size -1 unreachable).

A one-by-one recheck of the 101 comm survivors the gap rules had covered found 18 no test killed.
Fifteen became tests (ring floor of exactly a power of two, whole re-initiations, an integer rxbuf
floor, size-mismatch numbers at three chunks, callback size -2, command ids 255 and -1, timeout 0 in
the errno order, a 1 ms first backoff, padding at payload 7) and three equivalents: `0xFF ^ 1` is
`0xFF - 1`, a ring doubled from 2 lands where one doubled from 1 does, and exp_size 0 was already
enforced per chunk.

## Leftovers

asy_uart_driver (11 survivors, three classes):

- `readline_until_complete`'s dropped-line saturation (`COUNTER_CAP - n` to `+ * ** << |`, and `<=`
  to `< != is not`, 9 survivors): they differ only once a single dropped line passes about 2**30
  bytes, more than a day of one line at 115200 baud; no host test feeds a gigabyte.
- `readinto_until_complete`'s `nbytes < 0` to `< 1` and `<= 0` (2): differ only on a zero-size
  frame read; no caller passes 0 (the comm and link modules pass a positive frame size), and with
  a CRC a zero payload consumes and fails a CRC-only frame where the mutant refuses it unread.
- `_arm_rx`'s reload `count=2` (1): a second trigger write to the running data channel, equivalent
  on silicon only if a busy channel ignores it (RP2040 datasheet section 2.5); the datasheets
  submodule did not clone in this sandbox, so it stays open.

The other three modules: none.

## Improvement candidates

Equivalent forms the mutants showed, listed for the owner and left unchanged:

- `asy_framing_codecs`: `encode_into()`'s `out[0] = 0` placeholder is always overwritten before the
  return (a dead store).
- `asy_uart_comm`: the RX `RegionBuffer`'s `data_start`/`data_length` are never read; nothing asks
  for the RX data region, so any value passes.
- `asy_uart_comm`: `_resync()`'s `_in_resync` guard is never read while set: nothing inside its try
  reaches `_resync()` a second time, and `_gate()`'s busy flag keeps a second transaction out.
- `asy_uart_comm`: `_drain()`'s `max(first_ms, 1)` floor is unreachable; its one caller, `setup()`,
  passes at least 2 x 1 + `_POLL_JITTER_MS`.
- The `work-routines` skill's mutation section says identity against a string is not equivalent,
  "since a parse on the device makes a new object". At the pinned v1.29.0, `py/objstr.c`'s
  `mp_obj_new_str()` and `mp_obj_new_str_type_from_vstr()` return the existing qstr for any new str
  whose bytes match one (measured on the Unix port: join, concatenation, slicing, `json.loads()` and
  `.decode()` all give an object that `is` the module's `const()` string). The brief already says so;
  the skill's sentence is the one to correct.

## Reds and reruns

No red in an untouched test beyond the two known environment files above (rerun: same). Reds of this lane's own new tests while they were being written, each
fixed before its commit:

- Two tests hung under their mutant instead of failing (command id 0, `uart_set_into` from a
  read-only buffer): a refused call never sends the frame that would end the listener. Both now wait
  with `listener_may_stall=True`.
- Four tests first missed their mutant and were corrected: the setup drain test at 2 ms polls
  (`2 x 2 == 2 + 2`), the ring floor test at payload 121 (`5 | 123` rounds alike), the payload-7
  padding test (a mis-sized slice assignment resizes the bytearray and the bytes in view still read
  right; it now pins the length), and the `uart_set_into` test (a `bytes` source is never checked;
  it now uses a read-only memoryview).
- Mutation runs: flaky twin files (failed, then passed their rerun) per module, as the report lists
  them - codec: clock_jump 2, bus_hazard 2, ntp 1; driver: clock_jump 42, bus_hazard 9,
  sensortask_integration 4, ntp 1; link: clock_jump 12, bus_hazard 2, ntp 1, sensortask_integration
  1; comm: clock_jump 36, bus_hazard 10, sensortask_integration 2.
- Two container restarts each lost a running leg (link once, comm once); both resumed with
  `--resume`. One interrupted a mutant check while a mutation was in `src/asy_uart_comm.py`, which
  was restored from HEAD before any commit.

## Owner words

None: the lane received no owner words and asked no owner question.
