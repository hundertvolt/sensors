# Mutation pilot: buildgen lane report

Lane branch `claude/mutation-buildgen`, for the lead to merge into `claude/mutation-testing` (draft PR #113). Scope:
every `buildgen/*.py` but `schema_ast` (done before the lane), largest first, every survivor triaged. Runs used
`scripts/_mutation_run.sh buildgen/<module>.py --workers 4` on 4 x86 cores, pytest map built with
`scripts/_mutation_map.py --skip-unit` at `f6ee92f`. One commit per module.

## Per module

Test-file time and wall time are the harness's own figures. "Gaps closed" counts survivors now killed by a new test,
each checked by applying the mutant by hand and seeing the test fail.

| Module | Mutants run (skipped) | Test-file time | Wall time | Survivors | Gaps closed | Equivalents allowlisted | Leftovers |
|---|---|---|---|---|---|---|---|
| validate | 1504 (0) | 8.24 h | 8017 s (6000 s cap, then a resume) | 158 | 107, by 43 new tests | 41 | 10 |
| codegen | 848 (0) | 4.24 h | 4076 s | 71 | 26, by 11 new tests | 39 | 0 (6 more are killed by a test outside the map, below) |
| definitions | 647 (0) | 4.38 h | 4130 s | 109 | 74, by 22 new tests | 33 | 0 (2 more killed outside the map) |
| web_tag | 294 (0) | 1.01 h | about 2600 s (one hung mutant stopped by hand) | 30 | 6, by 6 new tests | 24 | 0 |
| tag_comments | 348 (0) | 1.06 h | 1098 s | 47 | 18, by 6 new tests and 9 new cases | 29 | 0 |
| api_reference | 315 (0) | 0.37 h | 410 s | 32 | 18, by 6 new tests | 14 | 0 |
| model | 63 (0) | 0.14 h | 219 s | 2 | 1, by 1 new test | 1 | 0 |
| driver_registry | 185 (0) | 1.31 h | 1275 s | 36 | 12, by 3 new tests | 24 | 0 |
| limits | 68 (0) | 0.31 h | 331 s | 7 | 3, by 1 new test (3 cases) | 4 | 0 |
| twin_wiring | 124 (0) | 0.84 h | 795 s | 38 | 5, by 2 new tests | 33 | 0 |
| requires_tag | 22 (0) | 0.10 h | 164 s | 2 | 0 | 2 | 0 |
| graph | 89 (0) | 0.45 h | 527 s | 9 | 3, by 2 new tests | 6 | 0 |
| generate | 81 (0) | 0.29 h | 278 s | 6 | 3, by 2 new tests | 3 | 0 |
| frozen_modules | 90 (0) | 0.73 h | 728 s | 19 | 11, by 3 new tests | 8 | 0 |
| buildspec | 48 (0), all untested by the map | 0 h | 2 s | 48 untested | 0; by hand, 43 are killed by existing tests | 5 | 0 |
| pico_gpio | 93 (0) | 0.41 h | 400 s | 8 | 1, by 1 new test | 7 | 0 |
| wiring | 18 (0) | 0.09 h | 159 s | 2 | 0 | 2 | 0 |
| value_wiring | 16 (0) | 0.10 h | 173 s | 2 | 0 | 2 | 0 |
| defaults | 74 (0) | 0.21 h | 254 s | 8 | 4, by 1 new test (4 cases) | 4 | 0 |
| signals | 38 (0), all untested by the map | 0 h | 2 s | 38 untested | 12, by 1 new test; by hand, 25 more are killed by existing tests | 1 | 0 |
| errors | 59 (0) | 0.03 h | 66 s | 1 | 0 | 1 | 0 |
| source_ast | 4 (0) | 0.12 h | 191 s | 2 | 0 | 2 | 0 |
| version, jsontypes, `__init__` | 0 (no mutable operator) | - | 1 s | 0 | 0 | 0 | 0 |

Leftovers, one line each:

- validate (10): module-level mutants on lines the secrets filter hides (operators Sub_Add, Sub_BitOr, Sub_BitXor,
  Sub_FloorDiv, Sub_Mul, Sub_Pow, Pow_LShift, NumberReplacer x3). Those lines are unread, so they are neither proven
  equivalent nor covered; a session allowed to read them can triage them.

The 8 survivors killed outside the map (codegen's `_MAX_MODULE_ERROR`, `_DNS_TIMEOUT_MS` and `_NTP_FETCH_TIMEOUT_MS`,
definitions' `_POLL_INTERVAL_MS`) fail `tests_scripts/test_tunables_register.py` when applied by hand: no gap and no
equivalent, so they carry no allowlist entry.

Allowlist: 285 entries below `# ---- buildgen lane ----`, each an exact entry per operator with its proof as `reason`.
Checked against every session under `build/mutation/` of this lane: no entry matches a killed mutant. The two
removed-cache mutants of `driver_registry` render an empty mutated line, which the loader refuses, so those two entries
use `mutated = "*"` with function, operator and original pinned.

## Findings for the harness (lead)

- **Function-less modules are untested by the map.** `_mutation_map.py` maps an import-time line to every test file
  that covers another line of the same module; a module with no function (buildspec, signals, jsontypes, `__init__`)
  has none, so its lines map to no test file and every mutant runs nothing (the report says "untested"). Run by hand
  against the files that import them, buildspec's mutants were 43 of 48 killed and signals' 25 of 38.
- **Text-reading tests are outside the map.** A test that reads a source file's text instead of importing it
  (`test_tunables_register.py` and its `@tunable` tags) is never selected for that module's mutants: 8 survivors were
  in fact killed by it.
- **The generator step has no timeout.** `_mutation_test.py` runs `_generate_sensortask_modules.py --if-stale` before
  the tests; a web_tag mutant sent it into an endless loop that held one worker for 30 minutes until stopped by hand
  (counted killed, as a hang).

## Improvement candidates (code unchanged)

Simpler equivalent forms the triage proved, for the owner:

- `frozen_modules.compute_frozen_modules`: `if module in closure: continue` never runs (the frontier is a set fed only
  with modules outside the closure).
- `web_tag._parse_kv_pairs`: after the whitespace skip, `if pos >= n: break` never fires (the tag text is stripped).
- `tag_comments._levenshtein`: the row's starting values `[0] * len(b)` are never read.
- `validate.init_int_default`: `strict=True` on the positional zip guards lengths that the slice already makes equal.
- `codegen._tuple` and the other trailing-comma helpers: the comma is needed for one element only, which all of them
  already do; no change suggested, listed because four survivors turned on it.

## Reds and reruns

- Baseline `unit` (before any lane change): `tests_scripts/test_setup_cross_browser_toolchain_sh.py` (16 tests, the
  known environment red, browsers preinstalled) and `test_tool_help.py::...[toolchain/setup_toolchain.py]`. The rerun
  of `test_tool_help.py` passed: a stray `uv` wheel the session's own setup left in the repository root had tripped its
  "touches nothing" check; the wheel was removed.
- Setup: `env --tier generic` failed installing Playwright's Chromium (browsers preinstalled); rerun with `--skip-npm`
  passed.
- No red in the lane's own gates; the final full checks are recorded below.

## Owner words

None received during the lane.

## Final checks

`scripts/_run_checks.sh lint typecheck unit unit-gc` at the lane's last code commit, venv active:

- lint: pass. typecheck: pass. unit-gc: pass.
- unit: the MicroPython tier passed (5382 tests); `tests_scripts/` had 17 failures. 16 are the known environment red
  `test_setup_cross_browser_toolchain_sh.py`. The 17th, `test_tool_help.py::...[scripts/run_bench_soak_tests.sh]`,
  and the run's checkout guard both tripped on this report file, which was written while the run was going; the rerun
  of `test_tool_help.py` passed (45 tests).
