# Design review: the brief for its own branch and session (on hold)

**Status: on hold.** The mutation branch (`claude/mutation-testing`, PR hundertvolt/sensors#113) merged into
`claude/whole-project-audit-plan` on 2026-12-22 at 15:39 UTC (`55bb101f`); the package starts on the owner's go. Before
that: no runs, no agents, no scheduled check-ins. On the go: create `claude/design-review` off the then-current
`claude/whole-project-audit-plan`, copy this brief to `.claude/briefs/design-review.md` there, open a draft PR into
the audit branch, and follow the phases below to each stop point.

Written 2026-12-22 from the owner's request of that day, the research below, a measurement of the code at the
mutation head `b8dea740`, and every open item in the records.

---

## 1. The owner's words, verbatim (owner, 2026-12-22 14:45 UTC)

"I want to pre-plan a new work package which will get its own branch and own session, once the mutation branch has
merged - it's close to that meanwhile. Anyhow, even when it is back, wait for my go, but already note the
instructions which the new branch will follow on my sign: I want to do a global and substantial code design and
setup review now. Over the time, much code and tests have accumulated, features were added, and by this, fixes,
additions and improvements added up at many different spots allover the code. This may work from a functional point
of view, but is very grown and surely not efficient. In my experience, there may be grown functions with dozens of
spotwise fixes, unreadable for humans, extremely complex, ressource hogging, slow. And, unseen of all reviewers, many
of these spotwise fixes had one common cause: insufficient design, tunnel vision onto a the found issues, and nobody
ever looking at the design and setup as a whole. That often significantly simplifies and shrinks the code, while not
dropping any single feature, and makes it more resilient and readable, even might fix yet unseen issues all in one
go, just by better design and architecture. So the question now is: How would the code have looked like if we had
known everything we know today from the very beginning on, and which architecture / design would we have chosen to
implement this as lean, smart, efficient as possible? Which grown parts will simply fall away in favor of a bird's
eye perspective design - not dropping any feature, not introducing new gaps, not getting any regression? In cases
where it changes little, try to keep as close to the original as possible, so it stays recognizable, but this shall
never block any real improvements. Take care: I do not necessarily see issues like too many lines of code or too slow
performance, that was only an example. What I indeed want to have is one coherent and lean design, resilient by
itself, the contrary of brittle. Mostly, the lines of code and performance improvements come along with this
naturally. This will need a to do list, a scan, a plan how to do this, it will involve our full existing test suite
(the more behavior-pinning, the better), and it will surely include some more unit tests for the insurance of no gaps,
feature keeping and no regressions. What would you suggest? And double check your to do list contains all our
discussed items, all issues and topics, so that nothing is lost on the way. Make a research of how such redesigns for
efficiency are usually done best, also research to verify your hypotheses instead of just remembering. Make the list
complete, write down all details."

**Read as the acceptance rules of this package:**
1. The target is one coherent, lean design that is resilient by itself. Fewer lines and faster code are expected
   side effects, not the measure.
2. No feature dropped, no new gap, no regression, at any level.
3. Where the target design changes little, the code stays close to today's, so it stays recognizable. That never
   blocks a real improvement.
4. Spot fixes that share a root cause are replaced by the design that removes the cause.
5. The full existing test suite is the safety net; behaviour-pinning tests are added where the redesign touches
   behaviour nothing pins yet.

The standing rules apply in full: CLAUDE.md, SPECIFICATION.md Part 0 ("Restraint in practice"), the skills in
`.claude/skills/`. In particular: real, verified findings only; root causes, no runaway chains; keep good working
tests; ask before removing anything that could be a feature; a later clear owner decision supersedes an earlier rule;
questions to the owner one at a time, short, with one recommendation.

---

## 2. What the research says (checked 2026-12-22, sources at the end)

1. **Prioritise by churn and complexity together, not by taste.** Code that is both complex and often changed carries most of the
   ongoing cost; plot change frequency against complexity and start in the top-right corner (Tornhill). Caveat from
   the same sources: a fragile area people avoid touching has low churn, so churn alone hides it.
2. **Pin behaviour before changing it.** Characterization (golden-master, approval) tests record what the code does
   today, oddities included, so a structural change that alters behaviour shows up (Feathers). A golden master shows
   a change, not correctness; nondeterministic values need masking, as little as possible.
3. **Old against new, on the same inputs.** Differential testing runs the old and the new implementation on
   identical inputs with the old one as the oracle; each run needs its own isolated starting state; it complements
   unit tests and does not replace them. Research on refactoring tools found that projects' own regression tests
   miss most semantics-changing edits, which is why an extra oracle pays off here.
4. **Design red flags to look for** (Ousterhout): shallow modules (interface as complex as what they do), information
   leakage (one design decision reflected in several modules), temporal decomposition (code split by when things
   run instead of what knowledge they hold), pass-through methods, repetition. And "define errors out of existence":
   design the interface so a condition never has to be reported, with the book's own warning against taking it too
   far.
5. **Separate structure changes from behaviour changes.** "Make the change easy (this may be hard), then make the
   easy change" (Beck): tidy first in behaviour-preserving steps, then make the change.
6. **Incremental, never big-bang.** The Mikado method (try the goal, record each blocker as a sub-goal, revert,
   work leaves first), parallel change (expand, migrate, contract) for interfaces, the strangler fig for replacing a
   part while the rest runs. Brooks' second-system effect is the warning: the redesign of a working system tends to
   overreach.
7. **Measure understandability, not only branches.** Cognitive complexity (nesting and breaks in flow) tracks how
   hard code is to read better than cyclomatic complexity, which tracks testability; its validation is partial, so
   it is one signal among several.
8. **Our own net:** the mutation baseline (PR #113) triaged every `src/` and `buildgen/` module; re-running it on
   changed modules shows whether the redesigned code is still pinned as tightly as before.

---

## 3. What the code shows (measured on the mutation head `b8dea740`, 2026-12-22)

The owner's hypothesis was checked against the code, not assumed. Findings:

- **Few giant grown functions.** `src/` and `buildgen/` hold 1,277 functions; 943 have a cyclomatic complexity
  under 5, 30 reach 15 or more, 4 reach 25 or more, and 8 are longer than 80 lines. The highest:
  `asy_system_service._shutdown_sequence` (32), `asy_config_manager.setup` (29, 87 lines),
  `buildgen/graph.build_construction_order` (28), `asy_sgp40_driver._read_sgp` (26, 84 lines),
  `buildgen/codegen._emit_build_system` (23), `asy_isl29125_driver.configure` (22) and `_read_isl` (20, nesting 5),
  `asy_system_service._supervise` (20, nesting 5), `asy_base_classes._set_dict_cfg` and
  `asy_scd30_driver._set_mgr_cfg` (20 each), `asy_fram_manager._read` (19), `asy_config_manager.write_config` (19),
  `asy_uart_comm._recv_train` (18), and the three UART read variants below. So "the one monster function" is the
  exception here; the grown cost sits between modules.
- **Few exact copies, much parallel structure.** Only 5 groups of structurally identical functions (6 lines or
  more). But the four sensor drivers each carry the same lifecycle plumbing beside a 53-method shared base: the read
  loop (11 to 14 lines each), the timer start (10 to 17), setup, reset, the config snapshot, the data getters, and
  five 2-to-3-line pass-throughs (`get_task_starters`, `start_asy_read`, `stop_timer`, `get_data`, ...).
- **Information leakage across the build chain and the tests.** Adding one sensor module means extending 13 kinds
  of hand-kept per-driver rows (SPECIFICATION.md K.6): the twin CI suite's tables, the twin tests' driver maps, the
  generic integration's vocabularies, the scenario lists, the tag inventories, `_KNOWN_TICKS_USERS`, the persisting
  helpers, the request-body pins, `pyproject.toml`'s per-file-ignores, and specification rows in I.2, L.3, E.6.6 and
  Part N. That contradicts the pillar "extensible without edits elsewhere".
- **The same fact in two places.** The UART timing formulas exist in the firmware and again in
  `buildgen/validate.py`; the CRC-mode table is copied with a sync test; constants are mirrored between `src/` and
  `buildgen/` with a gate that keeps the copies equal (`tests_scripts/test_const_mirrors.py`).
- **Repeated mechanisms.** Three UART read variants (`read_until_complete`, `readline_until_complete`,
  `_read_delimited`, complexity 14 to 18 each); two allocation paths in the FRAM manager (`get_chunk`,
  `get_timestamped_chunk`); the timer-arm code in four drivers; three atomic-write helpers and two CLIs that each
  generate one device's module; one file lock implemented three times (shell, Python, JavaScript).
- **Change frequency.** Files changed most since the pre-audit baseline (commit counts, squashed snapshots make them
  coarse): `asy_scd30_driver` 30, `asy_webserver_service` 30, `asy_base_classes` 29, `buildgen/codegen` 29,
  `asy_sgp40_driver` 25, `asy_system_service` 25, `asy_isl29125_driver` 24, `asy_uart_comm` 24, `asy_bmp3xx_driver`
  23, `asy_wifi_service` 23, `buildgen/validate` 22.
- **Size.** Product: `src/` 14,912 lines, `buildgen/` 5,900, `js/` 3,536 (24,348). Test and tool machinery:
  `tests/` 106,974, `tests_scripts/` 62,462, `tests_hardware/` 26,694, `digital_twin/` 7,529, `tests_js/` 11,696,
  `scripts/` 32,403. About ten lines of machinery per product line; the mutation baseline added about 26,000 test
  lines.
- **Suite time** (the mutation pilot's measurement): default run 652 s wall, `GC_THRESHOLD=32768` 658 s; twin
  processes about 2,200 s of the work, the `dev` and `grkizi` scenario sums the critical path; pytest tier 307 s; CI
  24.5 min, longest job 744 s. Slowest unit files: `bus_hazard_concurrency` 94 s, `clock_jump` 87 s,
  `uart_field_sweep` 61 s, `bus_hazard_generated` 60 s, `ntp` 52 s, `isl29125_autorange` 50 s, `uart_comm_hazard`
  48 s.

**Consequence for the method:** the redesign's main lever is architectural (one owner per concern, shared engines,
facts derived from one source), with a short list of complex functions as a second front. A function-by-function
cleanup alone would miss most of the gain.

---

## 4. Method

### Phase 0: the safety net and the baseline (before any design change)
1. Full green baseline on the start commit: `scripts/test.sh` at both GC stages, the twin suite and harness at both
   stages for every device, npm lint/typecheck/unit, lint, the three mypy passes, every firmware build; record the
   numbers.
2. **The feature ledger**: one list of every externally visible behaviour, built from the machine-readable sources
   that already exist, not by hand: the REST API reference and its golden fixture, the error and warning catalog, the
   tunables register (Part N), the config schemas, the FRAM chunk layout, the website's field definitions, the LED
   and notification states, the reset codes, the boot and shutdown sequences, the timing contracts (Part F), the UART
   wire contract (Part J). No item on it may disappear without the owner's word.
3. **Metrics baseline** per module: lines, functions, cyclomatic and cognitive complexity, nesting, duplication,
   change frequency, mutation score from the baseline, image size per device, the twin's boot heap figures, test
   runtimes.
4. **Behaviour pins where the redesign will cut**: before a module is restructured, its behaviour must be pinned.
   The mutation baseline shows where it already is; where it is not (an untested line, a survivor left as unproven),
   add characterization tests first, marked as pinning today's behaviour.
5. **Differential harness**: a worktree at the start commit is the oracle. Unit level: the same fake-bus transcripts
   through old and new; twin level: the same scenarios on old and new, comparing REST answers, log entries, FRAM
   images and config files, normalized only where a value must differ (timestamps). Built from existing pieces (the
   twin runner, the scenario harness), not as new machinery.

### Phase 1: the scan (read-only) and the target design
For each area in section 5: map responsibilities and data flow; name the single owner of every concern; list the
red flags (section 2, item 4) and the spot fixes that share a root cause (`git log -L` on the most complex, most changed functions shows
the fixes that piled up); then write the target design as "how we would build it knowing everything today":
what each module owns, its interface, what falls away, what stays as it is and why. One short decision record per
significant choice. Check every proposal against the feature ledger and the owner's do-not-reopen decisions
(section 7). **Stop point: the owner reviews the target design before any code changes.**

### Phase 2: the plan
A Mikado-style dependency graph of steps: each step behaviour-preserving, small, one commit, its own checks.
Order: the shared foundations first (the sensor lifecycle engine, the bus and IO primitives, the FRAM and logging
layer), then the drivers on top, then the services, then `buildgen/` (one source for every fact), then the test
machinery (derived tables instead of hand-kept rows), then the docs. Interfaces change by expand, migrate, contract.
**Stop point: the owner's go on the plan.**

### Phase 3: execution, step by step
Per step: preparatory refactoring, then the change; unit tier at both GC stages; the differential comparison for
the touched modules; the diff-scoped mutation run with the allowlist re-triaged (entries keyed on changed text go
stale and must be re-proven, never carried over blindly); twin suite; firmware builds and image size; the twin's boot
heap check. No step depends on a later one to be green. Independent areas may run as parallel sessions only where
the owner agrees (budget).

### Phase 4: verification and close
Full suite at both GC stages; full mutation run on every changed module against its baseline score (a new survivor
is a finding until proven equivalent); differential twin runs on every device; a bench round for whatever touches
silicon-sensitive behaviour (memory placement, timing, FRAM layout, UART), on the owner's go; metrics compared
against the baseline; the feature ledger checked item by item; docs, skills and the new-module checklist (Part K)
updated to the new design. **Stop point: report to the owner.**

---

## 5. To-do list

### A. Setup
- A1. Branch, brief, draft PR, as in the status line above.
- A2. Phase 0 items 1 to 5.

### B. Scan areas (Phase 1), each with its target design
- B1. **The sensor lifecycle**: `asy_base_classes` with the four sensor drivers (BMP3XX, SCD30, SGP40, ISL29125),
  `voc_algorithm`, `math_helpers`, `crc_checks`. One lifecycle engine (setup, timer, read loop, error check, recovery
  ladder, publish, config) with per-sensor hooks, so the per-driver plumbing and the pass-throughs fall away. The
  complex functions `_read_sgp`, `configure`, `_read_isl`, `_measure_gain_ratio`, `_set_dict_cfg`, `_set_mgr_cfg`.
- B2. **The bus layer**: `asy_i2c_driver`, `asy_spi_driver`, the recovery ladder's bus half, the hazard and
  crossover behaviour (the owner's crossover-test rule stays).
- B3. **Storage and evidence**: `asy_fram_driver`, `asy_fram_manager` (one allocation path; `_read` and `_write`),
  `asy_print_log`, `asy_config_manager` (`setup` and `write_config`), the per-owner CRC seed (stays), the layout.
- B4. **The system**: `asy_system_service`: boot, the two one-time lists with the placement reset (stays), the
  supervisor (`_supervise`), the reboot and shutdown (`_shutdown_sequence`), the watchdog feeding, the reset record.
- B5. **The network**: `asy_wifi_service` (with the owner's permission for the filtered lines, see C27),
  `asy_ntp_client`, `asy_dns_client`, `asy_captive_dns` (`run`), `asy_udp_socket`, `asy_webserver_service` (`_serve`),
  `asy_api_response`.
- B6. **The UART stack**: `asy_framing_codecs`, `asy_uart_driver` (the three read variants, `ready`),
  `asy_uart_comm` (`_recv_train`, `_get_unlocked`, `_accept_set`), `asy_uart_link_driver`. The wire format, its
  constants and timings stay (a two-implementation contract); only internal design moves, each change logged in
  `UART_C_PORT_CHANGELOG.md`.
- B7. **LED and notification**: `asy_neopixel_driver`, `asy_notification_service` (`_monitor_loop`, nesting 7).
- B8. **The build generator**: `model`, `validate`, `codegen` (`_emit_build_system`, `_emit_header_and_imports`),
  `definitions`, `graph` (`build_construction_order`), `web_tag`, `tag_comments`, `api_reference`, `limits`,
  `schema_ast`, `driver_registry`: every fact from one source, never copied.
- B9. **The website**: `js/` and `html/` against the API reference; the look stays (owner's earlier word).
- B10. **The test machinery and tools**: `tests/`, `tests_scripts/`, `digital_twin/`, `tests_hardware/`,
  `tests_js/`, `scripts/`, CI. Derive the per-driver tables from the build chain instead of listing them; one file
  lock; the speed figures in section 3. Working tests stay (owner, 2026-11-13: "prefer to keep existing, working
  tests"); a test changes only where the design it pins changes, and its depth never drops.
- B11. **The docs**: SPECIFICATION.md, CLAUDE.md, BACKLOG.md, README.md, the skills, the Part K checklist, to the
  new design.

### C. Items carried over from the records (each must be resolved, kept with its reason, or put to the owner)
- C1. The timer-arm code copied into four sensor drivers (final scan, left as pre-audit; part of B1).
- C2. The FRAM manager's two allocation paths (final scan; part of B3).
- C3. Length checks on config getter results that cannot fail, in the NTP and notification modules (final scan,
  pre-audit).
- C4. Typing-only `isinstance` guards in `UARTComm` (pre-audit part) and `buildgen`'s internal-invariant raises with
  the double narrowing (cast in `codegen`, raise in `validate`).
- C5. The test fixtures `devices/zz_test_*.toml` written into the real `devices/`, filtered by six build scripts.
- C6. Three atomic-write helpers; two CLIs that each generate one device's module.
- C7. The installer's `_signals_held` (15 lines, no recorded trigger).
- C8. The hazard-run form and the link wiring written by hand in `buildgen` against the owner's 2026-11-06 words
  "all hazard code goes into that module".
- C9. The UART timing formulas implemented twice (firmware and `buildgen/validate.py`).
- C10. The CRC-mode table copied with its sync test; the wrong justification comment at `devices/dev.toml` line 43.
- C11. The website's device watch fetching `/status` every 60 s for the clock.
- C12. The hazard mode as test machinery inside `dev`'s firmware (owner-accepted; keep unless the design removes the
  need).
- C13. Unused library methods (`SPIDevice.session_begin()` and others): kept as library features unless the owner
  says otherwise; the two specification lines describing `session_begin()` wrongly were fixed.
- C14. A test-facing comment in `asy_uart_comm.py`.
- C15. The tests of the test machinery (about 8,400 lines of growth), the twin harness growth, the file lock in three
  languages: the owner kept them (2026-11-13); the redesign may derive or merge them, never drop depth.
- C16. The 13 kinds of hand-kept per-driver rows (Part K.6): derive from one source.
- C17. SPECIFICATION.md 0.2's pillar list (P1 to P11) against the audit's P1 to P12, which also had "extensible
  without edits elsewhere" and "only the owner's words are decisions".
- C18. Specification "Record:" lines that narrate superseded decisions (history in the docs).
- C19. CLAUDE.md's clause that sweeps in every agreed but deferred item once its trigger is met, read against the
  owner's "no runaway chains".
- C20. Specification FRAM rows promising a figure "re-measured on the next image" that no image recorded.
- C21. The boot placement reset is back; its hardware-tier suppressed arm was not restored; relay 41's silicon
  figures (largest free block after the build 72,128 B, highest new block 61 %) belong in Part I.
- C22. Test-side `_Holder` leftovers after the API response cleanup.
- C23. In operation, the largest free block read 16 to 53 KB after the restore against 20 to 58 KB before (every
  test passed); watch it when memory placement is redesigned.
- C24. The bench loop-lag test's teardown W51 (a WEBSERVER reclaim during a WLAN reconnect), test-side, recurring.
- C25. The Altitude warning's freshness after the Apply change: the pre-audit behaviour, kept (no extra store).
- C26. The mutation baseline's remainder (BACKLOG.md): the captive DNS opcode survivors (a QR-set datagram's reply no
  test pins); `is` against `==` on integers, equal on the 64-bit host but not on rp2 where an int above 2**30 is
  boxed (a design rule: integers are never compared with `is`; and a harness gap: the host cannot show rp2's boxing);
  the NTP `DNSFallback` bounds seen only by the website's length hint; the UART driver's dropped-line saturation and
  zero frame size; the BMP3XX bounds; SCD30's `s_ii // 6` in float32; `voc_algorithm`'s `uptime_limit` and gating
  constants; ISL29125's `_CCT_MIN`; the harness gaps (a module with no function maps to no test file, a test reading
  source text is outside the map, the generator step has no timeout).
- C27. `asy_wifi_service` and `buildgen/validate.py`, first triaged only through the secrets filter, were triaged in
  full before the merge (`c38cd5fe`); one Wi-Fi mutant is left (`restart(1)`, proven equivalent, no exact
  allowlist entry possible). The roughly 18 leftovers not worth a test stay in BACKLOG.md (owner, 2026-12-22:
  "Not accepted, but backlog."). Reading the filtered lines again needs the owner's rule for this package.
- C28. Timing-sensitive twin files that flaked under parallel mutation load (`clock_jump`, `bus_hazard_concurrency`,
  the `wozi` and `grkizi` sensortask integrations): design for determinism (the driven clock).
- C29. Splitting the slowest device's scenario job (about 1.5 min off the critical path), proposed in the pilot.
- C30. The real-hardware work owed (BACKLOG.md): the redesign must not invalidate it silently; whatever it changes on
  silicon-sensitive paths goes into one bench round at the end.
- C31. The bench bridge rebuild (left out by the owner) and the owner's periodic two-chroot run: every tooling change
  adds its line to BACKLOG.md's build-environment list.
- C32. The upstream findings bundle (BACKLOG.md): unaffected; new upstream findings join it.
- C33. The mutation allowlist and the optional CI mutation job: both keep working through the redesign.

### D. Verification (Phase 4)
- D1. Full suite both stages; D2. full mutation run on changed modules against the baseline; D3. differential twin
  runs on every device; D4. the feature ledger item by item; D5. metrics against the baseline; D6. the bench round
  on the owner's go; D7. firmware builds and image size for every device.

### E. Close
- E1. Docs and skills to the new design, the Part K checklist shrunk to what the design still needs.
- E2. The final report on the PR, the owner's merge into the audit branch.

---

## 6. Budget and pacing
The owner is on the Max plan with half the earlier budget (2026-11-18). This package is larger than the mutation
pilot. Rough guide from earlier rounds: Phases 0 and 1 about 2 to 4 million tokens; Phase 3 depends on the approved
target design and is paced area by area, each with its own report. Lean working: one session does the work, a
helper agent only for a self-contained piece, parallel sessions only on the owner's word, long runs in the
background with summaries only, no polling, no scheduled check-ins.

## 7. Decisions that hold (do not reopen; the redesign builds around them)
The Wi-Fi behaviour as built; the FRAM per-owner CRC seed; the C-stack reboot; the boot placement reset
(`gc.collect()` between the units of the two one-time boot lists) and `gc.threshold(32768)`; SCD30's config log on
FRAM; Apply sends only what the user changed; the crossover-test rule (I2C/SPI with FRAM on four levels, software-only
shared resources in the twin); working tests stay; the hardcoded Wi-Fi fallback secret as an accepted risk (never shown
or copied); `modules/_boot.py` and the legacy tree are reference-only; `ext/` is vendored and never edited; the
watchdog as the backstop for a wedged I2C bus and the Wi-Fi false positive; the UART wire format and its parameters
are a two-implementation contract; `dev`'s bench-only quirks; the CI `uv sync` retry and the hang backstops; the
website's look.

## 8. How to work
- Secrets: filter every view or grep of repo text through `grep -v -i -E "hotspot|passw|psk|ssid|wificonfig|credential"`;
  never view whole `devices/*.toml`, the generated modules, SPECIFICATION.md, CLAUDE.md, BACKLOG.md, README.md or
  `src/asy_wifi_service.py`; a hidden line is unread, never evidence of absence. Before each push no added line may
  contain one of those words (a quoted copy of this filter aside).
- Never read `arduino/` (`':!arduino'` on every `git grep`, `git diff`, `git log`); no hardware from the session;
  comment blocks at most three lines; no review IDs in repo text; product checks never weakened.
- Record every owner word verbatim with its real `date -u` time (taken in a separate call first) in
  `audit/artefacts/evidence/U35_close/redo/recovered/owner_rulings_after_LN118.md` on `claude/u35-audit-archive`.
- A red in a test you did not touch: record it, rerun once, do not fix it unless it blocks a verdict on the product.

## Sources
- Churn and complexity: [InfoQ on Tornhill](https://www.infoq.com/news/2017/04/tornhill-prioritise-tech-debt),
  [SSW rule](https://www.ssw.com.au/rules/prioritize-tech-debt)
- Characterization tests: [Wikipedia](https://en.wikipedia.org/wiki/Characterization_test),
  [Fowler, Legacy Seam](https://martinfowler.com/bliki/LegacySeam.html)
- Differential testing: [freeCodeCamp](https://www.freecodecamp.org/news/differential-testing-legacy-migration/)
- Ousterhout: [Stanford CS190 modular design](https://web.stanford.edu/~ouster/cgi-bin/cs190-winter18/lecture.php?topic=modularDesign),
  [error handling lecture](https://web.stanford.edu/~ouster/cgi-bin/cs190-spring16/lecture.php?topic=exceptions)
- Beck: [Tidy First? example](https://tidyfirst.substack.com/p/tidy-first-example)
- Incremental change: [Fowler, Parallel Change](https://www.martinfowler.com/bliki/ParallelChange.html),
  [Fowler, Rewriting Strangler Fig](https://www.martinfowler.com/articles/2024-strangler-fig-rewrite.html),
  [Strangler fig, Wikipedia](https://en.wikipedia.org/wiki/Strangler_fig_pattern)
- Second-system effect: [Wikipedia](https://en.wikipedia.org/wiki/Second-system_effect)
- Cognitive complexity: [SonarSource](https://www.sonarsource.com/blog/cognitive-complexity-because-testability-understandability/),
  [validation study](https://arxiv.org/pdf/2007.12520)
