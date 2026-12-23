# Design review: the target design (the first phase, for the owner's review)

Written 2026-12-22 on `claude/design-review` at `0dd30779` (code identical to `55bb101f`), following
`.claude/briefs/design-review.md`. Nothing here is decided until the owner reviews it; every proposal names its
facts, and every "(agent, 2026-12-22)" is a recommendation. No code has changed.

## 1. The answer in short

The owner's hypothesis, checked against the code: the grown cost is **not** in monster functions (4 of 1,277 functions
reach a cyclomatic complexity of 25) but **between** modules. The same mechanisms are rebuilt in every module that needs
them, and the same facts are kept in several places by hand. The single largest cause is that the codebase never got
a common shape for "a module": only the sensor drivers share a base, and that base is also borrowed by three services
that need half of it.

The target design, as we would build it knowing everything today, rests on five decisions:

1. **One module shape in three layers**: `Module` (name, logger, error sources, loggers, tasks and timers as data,
   setup), `ConfiguredModule` (one config store, one public GET/PUT pair with stage, push, recover), `SensorModule`
   (sample, trigger, read cycle, error streak, recovery ladder). Every service and driver derives from the layer it
   needs, so the duck-typed protocol and its pass-throughs fall away.
2. **One typed config read**: a module reads its config as one snapshot per schema, all-or-nothing, typed by the
   schema. The length checks after every read (11 sites) and the three parallel typed batches fall away.
3. **One receive core per transport**: the UART driver's three receive loops and the link's three destination forms
   become one loop with an end condition and one sink.
4. **Every fact from one source**: a per-driver fact
   the tests need is declared once, by the driver, and read by the generator and the tests alike.
5. **Declared, not special-cased**: what the generator now hard-codes per driver (status providers, routes, log
   wiring) the driver declares, the way `@wiring` already does.

What stays as it is: the system service's reset sequence and its state machine, the FRAM block protocol, the logging
layer, the I2C and SPI bus primitives, the vendored `ext/`, the UART wire format, every decision in the brief's
section 7. They were read and found coherent; where they change, it is a local tidy, not a redesign.

## 2. The safety net: where the safety net stands

| Item | State |
|---|---|
| 1. Green baseline | Green on the start commit (section 8), the twin CI of every device included. |
| 2. Feature ledger | Built: `scripts/_feature_ledger.py`, 7,804 sorted lines from the generated API reference, website definitions, boot expectations, wiring plans, the error catalog, every `@tunable`, the reset and boot-phase codes, the UART wire and FRAM layout constants. Lines the secrets filter matches are never written; each device keeps their count and digest, so a change still shows. the verification phase runs it in a worktree at `55bb101f` and at the head and diffs the two, so no baseline file is committed. |
| 3. Metrics | `scripts/_design_metrics.py` (run the same way at both commits). Per function: lines, cyclomatic, cognitive, nesting (1,277 functions; 25 at cyclomatic 15 or more; 18 at cognitive 25 or more; 8 over 80 lines). Per device: image size and twin boot heap from item 1. Mutation: no per-module score is recorded (`build/mutation/state.json` is git-ignored); the baseline is the allowlist plus BACKLOG.md's leftovers, so the the verification phase measure is "no new untriaged survivor". Churn: the history is squashed (192 commits since 2026-11-03; the most complex functions show 1 to 5 commits each), so `git log -L` cannot show piled-up fixes; the code's own comments carry that record and were read instead. |
| 4. Behaviour pins | Scoped by the approved design: before a module is restructured, its uncovered lines and unproven survivors get characterization tests. Done per step in the execution phase, first. |
| 5. Differential harness | Designed (section 6), built as the execution phase's first step from the twin runner and the scenario harness. |

Two sandbox workarounds, neither in the repo: uv 0.13.7 came from PyPI (the installer host is blocked) and Playwright
ran on the preinstalled Chromium 1243 against the pinned 1254 (the download host is blocked).

## 3. The target design per area

Each area: what owns what, the red flags found (with the evidence), what falls away, what stays and why.

### B1. The module shape and the sensor lifecycle (largest lever)

**Found.**
- The module protocol is re-implemented per module: `get_task_starters` 13 times, `start_asy_*` 19, `get_timer_starters`
  8, `get_trigger_starters` 4, `get_error_counter` 10 (7 of them the identical one line), `reset_error_counter` 10,
  `get_error_sources` 9, `get_loggers` 10, `setup` 18. Only the sensors share a base; seven services duck-type it.
- `SensorReaderConfig` is the base of NTP, notification and Wi-Fi as well as the four sensors, so those services carry
  a measurement sample, a trigger loop and the I2C recovery ladder they never use (notification passes
  `max_module_error=0` to disarm it). The system service, which has a config store too, builds its own `ConfigManager`
  and re-implements the settings shape the webserver calls (`_set_dict_cfg` with an unused schema argument, pushing on
  "Unchanged" where the base pushes on a change only).
- The webserver drives every module's config through the private `_set_dict_cfg(fields, module.get_cfg_schema())`,
  handing a module its own schema back; 263 test lines call the private name.
- Every sensor driver rebuilds the same cycle: `_init_*` (reset the streak, `setup()` under ERR_INIT, apply config,
  `_init_done()`, "initialized"), `_read_loop` (wait, read, `_error_check`, store), `start_timer` with the same ENOMEM
  catch (4 copies), `start_asy_read`/`start_asy_trigger`, `get_data` narrowing, `get_dict_data` as `make_dict`.
- Per-field push adapters `type(value) is T and await self.set_x(value)`: 11 in ISL29125, 4 in BMP3XX, 1 in SGP40, 1 in
  Wi-Fi. Chip get/set wrappers: SCD30 has `_chip_get`/`_chip_set`, BMP3XX writes the same try/log/return six times by
  hand.

**Target.**
- `Module`: `name`, `pr`, `setup()`, `error_sources()`, `loggers()`, and `tasks`/`timers` declared as data (name,
  coroutine factory; name, period, flag), started by one base starter, so the generated task names come from the
  declaration and no `start_asy_*` is written by hand. The webserver, FRAM manager, UART comm and link, neopixel,
  captive DNS and system service derive from it.
- `ConfiguredModule(Module)`: one `ConfigManager`, one public `get_config()`/`put_config(fields)` with today's
  `_set_dict_cfg` orchestration (stage, push changed fields, recover a failed push, the PUT lock), and a field table
  `{name: (setter, getter)}` replacing the push adapters; the base does the typed call. NTP, notification, Wi-Fi and
  the system service derive from it; the system service's level push becomes its field's setter.
- `SensorModule(ConfiguredModule)`: the sample, the read cycle as one template (`_init()`, `_read()`, `_store()`
  hooks), the error streak and recovery ladder, the trigger as declared data (a divider of the 1 s base tick, a fixed
  period, or a pin), and one `_chip(call, errno, message)` helper for every guarded chip access.
- What each driver keeps is its chip: the protocol layer (`BMP3XX_I2C`, ...) unchanged, the compensation maths, the
  ISL29125 auto-range and calibration, the SGP40 VOC state and FRAM backup, the SCD30 FRC readiness.

**Falls away**: the duck-typed protocol, the pass-throughs, the per-driver read loop, init frame, timer start, push
adapters and hand-written chip wrappers (`C1`). Rough size: 400 to 600 lines of `src/` (estimate, to be measured).
**Stays**: every error code and its text, every log line's level, the ladder's thresholds and order, the PUT
semantics (stage, push only what changed, recovery chain), `ValueRef`, the fan-in providers the generated module
calls.

### B2. The bus layer

**Found**: `I2C`/`I2CDevice` and `SPI`/`SPIDevice` each have one owner and a clear split (bus primitive, device session).
SPI keeps sync and async twins of each transfer for FRAM's whole-operation rule (C.8). No red flag beyond naming.
**Target**: unchanged, apart from the recovery ladder's bus half moving with `B1`'s `SensorModule` (its rung logic is
already bus-owned through `recoveries`/`rebuilds`). **Stays**: the crossover-test rule and its four tiers; `C13`'s
unused library methods stay as library features.

### B3. Storage and evidence

**Found.**
- `ConfigManager` holds its state in five flags (`valid`, `writable`, `faulted`, `unpersisted`, `_closed`); `setup()`
  (87 lines, cognitive 43) reads, validates, repairs and writes in one body.
- `_get_typed_values()` is all-or-nothing, yet 11 callers check the returned length; four modules read their config in
  three typed batches and check each (`C3`, wider than `C3` names).
- `_FRAMBaseChunk._read()` writes the block-0 and block-1 branches twice with mirrored log lines (cognitive 31).
- `get_chunk()` and `get_timestamped_chunk()` repeat the allocation (`C2`).

**Target.**
- `ConfigManager`: a pure `reconcile(stored, schema) -> (values, damaged, rewrite, warnings)` that `setup()` and
  `write_config()` share, around one load and one persist step; the five flags become one store state (absent,
  ready, read-only, invalid, closed) plus the `unpersisted` observation; one typed `read(schema)` returning a
  namedtuple of the schema's fields, or None.
- FRAM: one copy loop over the two blocks; one `_allocate(payload_size)` both chunk kinds call.
- **Stays**: the block protocol, status bytes and per-owner CRC seed, the compare-before-write and write-count rules,
  the one setup write per file per boot, `PrintLog` and its store.

### B4. The system

**Found**: `_supervise` (cognitive 45) and `_shutdown_sequence` (38) carry the reset state machine, which is coherent:
one phase variable, raised only, every transition commented with its reason. The command purpose is decoded by three
if/elif chains (`_purpose_name`, the message, the action).
**Target**: one purpose table (code, name, message, action, step); the supervisor's escalation as its own method;
config through `B1`'s `ConfiguredModule`. **Stays**: the phases, the reset record, the boot placement reset, the
watchdog feeding rules, the C-stack reboot.

### B5. The network

**Found**: the DNS wire format is parsed in two modules, the client (`asy_dns_client`) and the captive server
(`DNSQuery`); the server never checks the QR bit, which is `C26`'s unpinned captive-DNS survivor.
**Target**: one small DNS header and name codec both use; the captive server answers every on-subnet datagram as
today (section 5). Wi-Fi is read only through the filter:
its module shape moves with `B1`, its behaviour stays as built (section 7 of the brief), and `C27`'s reading rule holds.

### B6. The UART stack

**Found**: `read_until_complete()` and `readinto_until_complete()` hold the same fixed-length loop twice; with
`_read_delimited()` and `readline_until_complete()`, four loops share one skeleton (start timeout, `ready()`,
overrun, copy, discard count). `_recv_train()` branches three ways on its destination (push callback, `PieceBuffer`,
plain buffer) and keeps a guard its own comment calls unreachable; the bus-session and `_busy` frame is written four
times.
**Target**: one receive core with an end condition (length, delimiter, newline) and a sink; the allocating forms wrap
the in-place ones; one sink interface for the link's three GET forms; one session helper. The wire format, its
constants and timings do not move; every change gets its Class B entry in `UART_C_PORT_CHANGELOG.md`. The `ready()`
yield rule (CLAUDE.md) stays in `ready()`.

### B7. LED and notification

**Found**: `_monitor_loop` nests seven deep because it reads three typed config batches and checks each, then the
time window, then each signal. **Target**: `B3`'s typed read and a `_cycle()` that returns the interval; the
nesting falls with them. **Stays**: the window rule, the override pause, the flash timing.

### B8. The build generator

**Found.**
- `C9` confirmed: the UART timeout floor `2 x poll_wait + poll_idle + GC pause` and the wire-time formula live in
  `asy_uart_comm.py` and again in `buildgen/validate.py`; buildgen reads the constants by AST but re-implements the
  arithmetic.
- `codegen._emit_build_system` special-cases drivers by name (the FRAM log config, SGP40 maintenance status, the UART
  link's routes and hazard report: `C8`), and `driver_registry` reads a class's source to learn whether it declares
  `get_trigger_starters`.
**Target**: the two limit computations stay independent (section 5), buildgen's counting the encoded frame as the
firmware's does; the per-driver facts as declarations in the driver (status providers, routes, capabilities),
read through the existing tag mechanism. **Stays**: the TOML model, validation rules and messages, the generated
module's shape and boot order, the error catalog.

### B9. The website

**Found**: coherent; one finding, `C11`: the device watch fetches the whole `/status` every 60 s for `system.UnixTime` and
the build compare, while `/system` carries the build but no clock. **Target**: the watch, the build compare and its reload
go, as do the definitions' version check and `websiteVersion` (section 5). The look stays.

### B10. The test machinery

**Found**: Part K.6's 13 kinds of hand-kept per-driver rows; for example `scripts/_digital_twin_ci_suite.py` keeps each
driver's log name (a copy of the driver's `_NAME`), the measurement-driver set (the `SensorReader` subclasses) and four
per-driver bus-operation maps. The driven clock covers the UART modules only; the files that flaked under load (`C28`)
run on wall time.
**Target**: `B8`'s driver declarations are the one source these rows derive from; Part K.6 shrinks to what a driver
must still write by hand (its own unit file, its sensor-specific hazards). The driven clock extends to the flaky
files. Working tests stay; a test changes only where the design it pins changes, and its depth never drops.

### B11. The docs

Follow the code: SPECIFICATION.md Parts A, C, G and K, CLAUDE.md's few rules that name a mechanism that moves, the
skills. No history is written into them.

## 4. The carried-over items

| Item | Disposition |
|---|---|
| `C1` timer-arm copies | Falls away in `B1`. |
| `C2` FRAM allocation paths | One `_allocate` (`B3`). |
| `C3` can't-fail length checks | Falls away with the typed read (`B3`); 11 sites, not only NTP and notification. |
| `C4` typing-only guards | Stay: every check stays (owner, 2026-12-22, section 5). |
| `C5` `zz_test_*` TOMLs in the device directory | Tests write fixtures to a temporary directory the build scripts are pointed at; the six filters fall away. |
| `C6` three atomic-write helpers, two generator CLIs | One helper, one CLI. |
| `C7` `_signals_held` | Kept unless a trigger is found; asked only if it blocks a step. |
| `C8` hazard wiring hand-written in buildgen | The link declares it (`B8`). |
| `C9` UART timing twice | Two independent computations stay (section 5); buildgen counts the encoded frame. |
| `C10` CRC-mode table copy, wrong comment at `devices/dev.toml` line 43 | The table read from its source; the comment corrected. |
| `C11` device watch | Dropped (section 5). |
| `C12` hazard mode in `dev`'s firmware | Stays (owner's earlier word); its wiring becomes declared (`C8`). |
| `C13` unused library methods | Stay. |
| `C14` test-facing comment in `asy_uart_comm.py` | Rewritten to the code's own reason when `B6` touches it. |
| `C15` test-machinery growth, three file locks | Kept by the owner (2026-11-13); merged only where depth stays; the lock in three languages stays (three runtimes). |
| `C16` 13 kinds of per-driver rows | Derived (`B10`). |
| `C17` pillar lists `P1-P11` against `P1-P12` | The audit's twelve (section 5). |
| `C18` "Record:" lines narrating superseded decisions | Pruned in `B11` without meaning change. |
| `C19` the sweep-in clause against "no runaway chains" | Narrowed to the work's scope (section 5). |
| `C20` FRAM rows promising an unrecorded re-measure | Measured on the twin image in the verification phase or the promise removed. |
| `C21` hardware-tier suppressed arm, relay 41's figures into Part I | Figures added in `B11`; the arm restored with the bench round. |
| `C22` `_Holder` leftovers | Removed where `B1` touches the tests. |
| `C23` largest free block after the restore | Watched: the twin boot heap per step, the silicon figure in the bench round. |
| `C24` `W51` in the loop-lag teardown | Test-side; looked at with `C28`. |
| `C25` Altitude warning freshness | Stays. |
| `C26` mutation remainder | Captive DNS answers as today (section 5); integer `is` as a lint rule (a design rule needs no per-site proof); the rest stays in BACKLOG.md. |
| `C27` Wi-Fi filtered lines | Unread; the owner's rule holds. |
| `C28` timing-sensitive flakes | The driven clock (`B10`). |
| `C29` split of the slowest scenario job | Done with `B10`. |
| `C30` owed real-hardware work | Not invalidated silently: the silicon-sensitive changes go into one bench round at the end. |
| `C31` bench bridge, two-chroot run | Each tooling change adds its line to BACKLOG.md's chroot entry. |
| `C32` upstream findings bundle | Unaffected. |
| `C33` mutation allowlist and CI job | Keep working; entries keyed on changed text are re-proven. |

## 5. The owner's answers (2026-12-22)

1. Shared limit formulas: no (owner, 2026-12-22: "i do not like the idea"); the two computations stay independent.
2. The device watch: dropped, with the build compare and reload (owner, 2026-12-22: "Yes, drop this").
3. The pillars: the audit's twelve (owner, 2026-12-22: "yes, adopt the audit's twelve pillars").
4. The sweep-in clause: narrowed to the work's own scope (owner, 2026-12-22: "yes, narrow it to the work's own scope").
5. Captive DNS: answers as today (owner, 2026-12-22: "yes, keep answering as today").

Also: every input check stays (owner, 2026-12-22: "no, that's not the intention"). The full wording and how each
lands: `.claude/briefs/design-review-plan.md`, section 1.

## 6. The differential harness (built first in the execution phase)

A worktree at `55bb101f` is the oracle. Unit level: the fake-bus transcripts the hazard catalog already records, run
through old and new driver code, compared call by call. Twin level: the existing scenario runner on both trees, the
same scenarios, comparing REST answers, `errcount`, the FRAM image and the config files, with timestamps and boot
signatures masked. No new runner: a mode of `scripts/_digital_twin_scenarios.py`.

## 7. The order (the plan's input)

Foundations first, each step behaviour-preserving with its own checks: `B3`'s typed read and `reconcile`; `B1`'s
`Module`, then `ConfiguredModule` (services migrate one by one: expand, migrate, contract), then `SensorModule` (one
driver per step, BMP3XX first as the simplest); `B6`; `B4` and `B7`; `B5`; `B8`'s declarations and formula module; `B10`'s
derived rows and driven clock; `B11`. the plan phase turns this into the step graph for the owner's go.

## 8. Baseline results (start commit, 2026-12-22, 4 x86 cores)

| Check | Result |
|---|---|
| lint, the three mypy passes | PASS (5 s, 26 s) |
| unit, gc -1 | 5,694 MicroPython tests and the scenarios PASS (669 s); `tests_scripts` 6,753 passed, 16 failed, all in `test_setup_cross_browser_toolchain_sh.py`: this sandbox shadows `rm` with a guard script that the test links into its stub PATH; with the guard's folder off PATH the file passes 20 of 20. Sandbox artefact, recorded, no product change. |
| unit, gc 32768 | PASS (686 s): 121 files, 5,694 tests; scenarios dev 63, arzi 62, grkizi 61, wozi 61 passed |
| npm lint, typecheck, unit | PASS, 1,192 tests (242 s) |
| hardware collect | 216 of 247 collected, 31 deselected by the wear gates |
| twin CI `dev`, both GC stages | PASS, 656 + 26 checks (1,363 s); largest watchdog feed gap 19 of 8,000 ms |
| firmware image, free before the filesystem | dev 71,916 B (94.1 %); arzi 132,628 B; grkizi, klkizi, schlafzi 132,612 B; wozi 122,344 B |
| twin CI, the other five devices | PASS at both GC stages: arzi, grkizi, klkizi, schlafzi 570 checks each, wozi 608; scenarios passed |
