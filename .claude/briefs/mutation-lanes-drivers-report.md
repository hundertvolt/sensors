# Mutation lanes: drivers lane report

Branch `claude/mutation-drivers`. Modules in order: `asy_bmp3xx_driver`, `asy_scd30_driver`, `asy_sgp40_driver`,
`voc_algorithm`, `asy_isl29125_driver`, `asy_neopixel_driver`. Every run used 4 workers. Wall time is the sum of the
run segments (capped runs resumed with `--resume`). Survivors are the session's SURVIVED verdicts; each one is either
closed by a test (the mutant applied by hand and the test seen to fail), matched by an allowlist entry, or a leftover.

## Per module

| Module | Mutants run (skipped by allowlist) | Test-file time | Wall time | Survivors | Gaps closed | Equivalents allowlisted | Leftovers |
|---|---|---|---|---|---|---|---|
| asy_bmp3xx_driver | 1994 (314) | 21.33 h | about 5.5 h (3 x 6000 s capped + 1940 s) | 155 | 91 mutants | 43 entries, 61 mutants | 3 |
| asy_scd30_driver | 1658 (253) | 21.77 h | about 5.6 h (6000 + 1740 lost to a restart + 6000 + 6000 + 590 s) | 174 | 97 mutants | 64 entries, 76 mutants | 1 |
| asy_sgp40_driver | 1107 (230) | 19.14 h | about 4.8 h (2 x 6000 s capped + about 5200 s) | 145 | 40 mutants | 74 entries, 105 mutants | 0 |
| voc_algorithm | 1639 (155) | 22.17 h | about 5.7 h (2 x 6000 s capped + about 1800 s + 6609 s) | 227 | 102 mutants | 79 entries, 118 mutants | 7 |
| asy_isl29125_driver | 3063 (1228) | 33.86 h | about 7.7 h (about 1800 + 6900 + 6500 + 5100 lost to a restart + 6500 + 900 s) | 241 | 89 mutants | 115 entries, 151 mutants | 1 |
| asy_neopixel_driver | 259 (11) | 1.65 h | about 26 min | 4 | 0 | 4 entries, 4 mutants | 0 |

No module's survivors include code that writes flash or the SCD30's NVM without a closing test or a proof: the SCD30's
NVM paths (TempOffset, the FRC/ASC commands, AmbPres) were triaged first and their gaps closed; the other drivers write
no limited-endurance store of their own (the ISL29125's "persist" is interrupt persistence).

### Leftovers, one line each

- bmp3xx `pressure_hpa <= 1250` -> `<`: differs only at exactly 1250.0 hPa, which no integer ADC reading under a test
  calibration lands on; not provable for every calibration.
- bmp3xx `temperature <= 85` -> `<`: the same at exactly 85.0 degC.
- bmp3xx `trigger_s: int = 2` default: the stored SampleInterval overwrites the period at init and the pre-init divider
  phase is timing-dependent, so neither a proof nor a deterministic test.
- scd30 `s_ii // 6`: equal in double precision (Unix port); in float32 (rp2) it differs by 0.5 for about 32 values of n
  in 5.7e6, which the test tier cannot observe.
- voc 376 and 381 `< uptime_limit` -> `is not`: the same as `!=` on the 64-bit Unix port (small ints to 2**62); on the
  RP2040 2147352576 is a boxed int and `is not` is always true. Device-only, untestable on the host.
- voc 405 and 442 (two mutants each) gating threshold constants +-1: the same as Sensirion's compiled C reference on
  every sequence run (154,000 samples), unproven.
- voc 684 `LP_TAU_SLOW` constant + 1: moves a3 below its rounding; the same as the C reference on every sequence run,
  unproven.
- isl29125 `cct_mccamy` `_CCT_MIN < cct` -> `<=`: differs only for a cubic result of exactly 2000.0; no input found
  that reaches it.

## Improvement candidates (code unchanged; for the owner)

- scd30: `_frc_measuring` is written in four places and read only by tests.
- sgp40: the `mv[0]`/`mv[1]` command-byte writes at 727/728 are redundant (the bytes never change); the length checks
  at 253 and 321 are dead (ConfigManager returns one value per key or None); `_run_backup`'s `cfg_values[0] > 0` guard
  is always true (a backup starts only at a period above 0); `raw < 0` at 714 is dead (an unsigned word), so
  `raw is None` alone is the same test.
- isl29125: `fraction_to_counts()`'s NaN line is redundant, since `not counts > 0.0` already catches NaN, and its
  comment says otherwise; the hue's `% 6.0` is redundant given the final `hue %= 360.0`; `ema_step()` at coefficient
  1.0 could short-circuit; `_init_isl()`'s three length checks are dead for the same ConfigManager reason as sgp40's;
  `configure()`'s `sync` and `conven` parameters are only ever passed 0.
- bmp3xx, voc_algorithm, neopixel: none.

Observations, no action: bmp3xx's optional TOML `trigger_s` is overwritten by the stored SampleInterval in
`_apply_stored_config()` before any read; voc's `_init_instances()` passes a literal `F16(50)` where the C passes
`params->mSraw_Std_Initial`, which differs only through `_vocalgorithm_set_tuning_parameters()`, which has no caller;
for x in [10.4, 50] the C sigmoid returns -2 through a signed overflow (undefined behaviour in C), which the port
reproduces through its int32 wrap.

## Production change (owner-approved)

`ff39cc7`: `_fix16_mul` wraps its rounded result to int32, as the C reference does (`fix16_mul`): a product rounding
up to 2**31 now gives -2**31 instead of 2**31. Regression test: `test_fix16_mul_wraps_a_product_rounding_up_to_two_to_the_31`,
which fails on the old code. The compiled C reference gave the port's results on 240,000 random helper calls and about
154,000 index samples (six sequences, invalid samples included); three earlier leftovers proved real gaps against it and
are tested, three were proven equivalent by an exhaustive 2**32 sweep.

## Allowlist check (`check_allow.py` over every session)

The only KILLED-MATCH lines are false kills by the known-flaky twin files, each on a line no test can tell apart
(annotations MicroPython never evaluates, or a placeholder the code overwrites before use); every entry keeps its
structural proof:

- bmp3xx: `BMPResults` alias `int - None` (under `if TYPE_CHECKING:`), "killed" by `test_digital_twin_clock_jump`.
- sgp40: parameter annotations at 186, 457 and 702, "killed" by `test_digital_twin_sensortask_integration[wozi]`.
- isl29125: parameter annotations at 1314 (two), 1315, 1316, 1318, 1319 and the `ISLResults` alias at 201, plus the
  `config3` `| -> +` at 1431, by `test_digital_twin_ntp` / `test_digital_twin_clock_jump`; the `_trigger_counter = -1`
  placeholder at 346 by `test_digital_twin_clock_jump`.
- scd30, voc_algorithm, neopixel: none.

## Reds and reruns

- Baseline `scripts/test.sh` at gc -1 (`0792152`): `tests_scripts` 26 failed, all in two files this lane never touched:
  `test_live_twin_ceiling_parser.py` (10: node v22 on PATH where `.nvmrc` pins 26) and
  `test_setup_cross_browser_toolchain_sh.py` (16: `apt-get update` reports errors in this container). All 121
  MicroPython test files passed. `_mutation_map.py`'s `tests_scripts` part failed on the same two files; they are
  marked broken in `map.json` and were never mutation candidates.
- Final gate at `8737c57`: lint PASS, typecheck PASS, unit-gc PASS; unit FAIL on the same 26 tests in the same two
  files, every MicroPython file passing (5411 tests). Rerun once (both files, 2026-12-03 about 09:35 UTC): the same 26
  failed for the same two environment reasons. Not fixed: neither blocks a verdict on the firmware or the build generator.
- Final gate at the lane head (`4752de0`): lint PASS, typecheck PASS, unit-gc PASS (5414 tests); unit FAIL on the
  same 26 `tests_scripts` tests in the same two files, 0 of 5414 MicroPython tests failing. Its checkout guard also
  named this report, written while the run was going (an untracked path, not a test result); not rerun, since the
  26 had just been rerun with the same result.
- Reds in tests this lane wrote, fixed in the same session: the isl29125 dwell-boundary test first ran with a settle
  deadline armed on the real clock (fixed by stubbing the settle query, as the file's other fake-clock tests do); the
  scd30 TempOffset bound test needed a second queued snapshot; an isl29125 deadline test's fake tick assignment failed
  the main mypy pass (fixed with the file's ignore idiom); a test comment's wording failed `test_decision_vocabulary.py`.
- Run interruptions: isl29125 r0 and r1 and voc r2 were stopped by the background-job limit, and the scd30 r1 and
  isl29125 r3 runs were lost to container restarts; each resumed with `--resume`. isl29125 r3 had tested against the
  batch-2 tests, so its survivors were rechecked by hand. One such recheck ran while a newly added test was still
  failing on the real code, which made its later verdicts false kills; a full recheck of every unmatched survivor
  against the committed tests replaced it and closed four more gaps (`4752de0`). A voc r3 start crashed once because
  a hand check rewrote the module at that moment; the rerun was clean.

## Owner words

- Question (2026-12-03, asked in session): "1. Fix an overflow in the VOC calculation in voc_algorithm.py
  (_fix16_mul)?" and "2. May I compile and run Sensirion's C reference code for the VOC algorithm in this session?"
  Answer, verbatim, at 2026-12-03 06:20:14 UTC (`date -u`): "1 yes, 2 yes". Both were carried out (above).
- Before that answer, the owner wrote, verbatim: "Repeat the questions, management style, precise and short". It was
  received shortly before 06:20:14 UTC; no `date -u` reading was taken at its receipt.

## Commits

One commit per module was the plan; bmp3xx, scd30, sgp40, voc_algorithm and isl29125 also have interim commits,
because their runs spanned several capped segments and each segment's triage was committed as it closed:
bmp3xx (`2732745` and earlier), scd30 (`dfc359e` .. `8697872`), sgp40 (`456594e` .. `4e0fda9`), voc_algorithm
(`7abd0d1` .. `92b0653`, then `ff39cc7`), isl29125 (`bdae029`, `050fbce`, `f9ff3d0`, `8d2ad88`, `13dba9e`, `4752de0`),
neopixel (`8737c57`).
