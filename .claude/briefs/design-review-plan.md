# Design review: the plan (the second phase, for the owner's go)

Written 2026-12-22 on `claude/design-review`, after the owner's review of the target design
(`.claude/briefs/design-review-target.md`) and the five questions. Every step is one commit, behaviour-preserving
unless it names the owner ruling that changes behaviour, and green on its own checks before the next starts.
Interfaces change by expand, migrate, contract: the new form is added, every caller moves, the old form goes.

## 1. The owner's rulings this plan carries (2026-12-22)

| Ruling | What the plan does |
|---|---|
| `Q1`, "i do not like the idea" (no shared formula module) | No formula module. The firmware and buildgen keep their own UART limit computations; buildgen's receive-buffer floor counts the frame as the codec encodes it, as the firmware does (step `G4`). |
| `Q2`, "drop this" (the device watch) | The timed watch, the build compare and its reload, and the Apply deferral go; the page keeps no device clock (step `R1`). |
| "drop the version check and websiteVersion, keep the rest" | `schemaVersion`'s major check and `websiteVersion` go (`R1`); the FRAM per-owner CRC seed and `Cache-Control: no-cache` stay. |
| "no, that's not the intention" (validation) | Every input check stays where it is: build-time checks repeated at boot, schema checks repeated in drivers, argument checks on the project's own calls. `C4`'s guards stay. No step removes a check. |
| "Keep it, go on" (Wi-Fi stored-value fallback) | `_radio_values()` stays; its comment keeps the hand-edited file and drops the older-firmware cause (`R2`). |
| `Q3`, "adopt the audit's twelve pillars" | SPECIFICATION.md 0.2 takes `audit/CONSOLIDATION.md`'s `P1-P12`, the workaround rule folded into "grounded and traceable", `P1-P6` marked the owner's (`R2`). |
| `Q4`, "narrow it to the work's own scope" | CLAUDE.md's closing clause sweeps in a met trigger only inside the closing work's scope; others go to the closing report (`R2`). |
| "I would always have liked to keep the raw UTC timestamps" (2026-12-23) | Every `format=epoch` field shows the raw Unix seconds with its UTC instant as the title, as legacy showed them; the age display, its device clock and Part N's `web.clock_mismatch_s` row go (`R1`). |
| "scan the history for such bundled decisions" (2026-12-23) | Step `B1`: every recorded decision and agent-added feature is checked for how it reached the owner. |
| `Q5`, "keep answering as today" | The captive DNS answers every on-subnet datagram as today; the shared DNS codec (step `N1`) adds no QR check to it. |

## 2. The steps

Each row: what changes, its checks, and what it needs first. Checks use `scripts/_run_checks.sh` step names; "area
gate" is the full set at the end of an area (below). "Pins" are characterization tests for the module's uncovered
lines and open survivors, written in the module's existing test file before the change.

### S. The safety net
| Step | Change | Checks | Needs |
|---|---|---|---|
| `S1` | Differential mode in `scripts/_digital_twin_scenarios.py`: the same scenarios on a `55bb101f` worktree and the head, comparing REST answers, `errcount`, the FRAM image and the config files, timestamps and boot signatures masked; a `tests_scripts` test for the mode | `py:` its test; `lint typecheck` | - |
| `S2` | Unit-level transcript comparison: the hazard catalog's fake-bus transcripts run through both trees' drivers, call by call | `py:` its test | `S1` |

### R. The owner's rulings (independent, small, first)
| Step | Change | Checks | Needs |
|---|---|---|---|
| `R1` | Website: `js/shell.js` loses the device watch, the build compare, the reload and the Apply deferral; `js/definitions.js` loses the schema-major check; `buildgen/definitions.py` stops writing `schemaVersion` and `websiteVersion` (nothing else reads them); Part N's `web.device_watch_interval_ms` row and Parts H and L.7 follow; `tests_js` mechanically | `npm`; `py:tests_scripts` for definitions; `twin` | - |
| `R2` | Docs and one comment: SPECIFICATION.md 0.2's twelve pillars; CLAUDE.md's closing clause narrowed; `asy_wifi_service._radio_values()` comment | citations, comment cap, decision vocabulary | - |
| `R3` | The wrong justification comment at `devices/dev.toml` line 43 (`C10`), read through the filter | `fw:dev` | - |

### B. Bundled decisions and unasked features (the owner, 2026-12-23)

| Step | What changes | Checks | Owner |
|---|---|---|---|
| `B1` | A scan of the whole code, area by area (firmware, build generator, website, tests and tooling, rules and docs; owner, 2026-12-23: "it happened to the whole code allover!"), the full inventory first and then the items one at a time, of every recorded decision: the A-C review page's 68 items, the units' ruling files, every "(agent, ...)" and "owner-reviewed" decision in SPECIFICATION.md, and each behaviour that departs from legacy. Each item is listed in plain words with what legacy did, how it reached the owner (asked alone, one line of a bundle, or never asked), what it costs in code, and a recommendation. The list goes to the owner a few items at a time; an item comes out only on the owner's word (owner, 2026-12-23: "scan the history for such bundled decisions"), and its record is corrected to the owner's actual words | doc gates; each removal its own step with its checks | each item |

### F. Foundations: storage and the module shape
| Step | Change | Checks | Needs |
|---|---|---|---|
| `F1` | `ConfigManager.read(schema)`: one typed snapshot or None (expand); the 11 callers move one module per commit; each caller's length check becomes the None check on the snapshot (`C3`), so every failed read is still caught | pins; `mpy:` per module; area gate at `F3` | `S1` |
| `F2` | `ConfigManager`: a pure `reconcile()` shared by `setup()` and `write_config()`; the five flags become one store state plus `unpersisted`. Every write site unchanged (`test_firmware_write_sites` pins it) | pins; `mpy:tests/test_asy_config_manager.py`; `unit unit-gc` | `F1` |
| `F3` | FRAM: one `_allocate()` for both chunk kinds (`C2`), one copy loop over the two blocks in `_read()`; the layout stays byte-identical (`S1`'s FRAM image) | pins; `mpy:`; `S1` diff; area gate | `S1` |
| `F4` | `Module` base (name, logger, error sources, loggers, setup, tasks and timers declared as data, one starter); then one service per commit: captive DNS, neopixel, FRAM manager, UART comm, UART link, webserver, system service; then the duck-typed pass-throughs go. Generated task names stay identical (ledger) | `mpy:` per module; `fw` all; ledger diff | `F1` |
| `F5` | `ConfiguredModule`: public `get_config()`/`put_config()` (today's `_set_dict_cfg` orchestration), a field table in place of the push adapters; the webserver moves to the public pair; NTP, notification, Wi-Fi, system service migrate one per commit; tests' `_set_dict_cfg` calls renamed mechanically; the old name goes last | pins; `mpy:`; `unit unit-gc twin` | `F4` |
| `F6` | `SensorModule`: the read cycle as one template, the error streak and ladder, the trigger declared, one `_chip()` helper, one timer start (`C1`); drivers one per commit, BMP3XX, SGP40, SCD30, ISL29125, each with pins and `S2` first; `_Holder` leftovers where touched (`C22`) | pins; `S2`; `mpy:`; area gate | `F5`, `S2` |

### U. Services on the new shape
| Step | Change | Checks | Needs |
|---|---|---|---|
| `U1` | UART stack (`B6`): one receive core with an end condition and a sink, the allocating forms wrapping the in-place ones; one sink interface for the link's GET forms; one session helper; the test-facing comment rewritten (`C14`). Wire format, constants and timings unchanged; a Class B entry in `UART_C_PORT_CHANGELOG.md` per commit; the `ready()` yield rule stays | pins; `mpy:`; uart scenarios; area gate | `F4` |
| `U2` | System (`B4`): one purpose table; the supervisor's escalation as its own method | pins; `mpy:`; `twin` | `F5` |
| `U3` | Notification (`B7`): the typed read and a `_cycle()` | pins; `mpy:` | `F1`, `F5` |
| `N1` | Network (`B5`): one DNS header and name codec for client and captive server; behaviour of both unchanged (`Q5`) | pins; `mpy:`; captive scenarios | `F4` |

### G. The build generator and the test machinery
| Step | Change | Checks | Needs |
|---|---|---|---|
| `G1` | Driver declarations (status providers, routes, capabilities, hazard wiring) read through the tag mechanism; `codegen`'s per-driver special cases and `driver_registry`'s source read go (`C8`; `C12`'s wiring) | `py:tests_scripts`; `fw` all; ledger diff | `F6`, `U1` |
| `G2` | `C5`: test fixture TOMLs go to a temporary directory; the six filters go. `C6`: one atomic-write helper, one generator CLI | `py:`; `unit` | - |
| `G3` | `C10`: the CRC-mode table read from its source; its copy and sync test become one | `py:` | - |
| `G4` | `Q1`: buildgen's receive-buffer floor counts the encoded frame, as the firmware does; a test pins the two computations to agree over a sweep | `py:`; `fw:dev` | - |
| `T1` | Per-driver rows derived from `G1`'s declarations (`C16`); Part K.6 shrinks | `unit twin`; ledger diff | `G1` |
| `T2` | The driven clock for the files that flaked under load (`C28`) and the `W51` teardown (`C24`); the slowest scenario job split (`C29`) | `unit unit-gc`; CI | - |
| `T3` | `C26`'s design rule: integers are never compared with `is`, as a lint guard | `lint` | - |

### D. Docs and close
| Step | Change | Checks | Needs |
|---|---|---|---|
| `D1` | Each step above updates the docs it invalidates in its own commit; this step sweeps Parts A, C, G, K, N, the skills, the "Record:" lines (`C18`, no meaning change), `C20`'s FRAM rows, `C21`'s Part I figures | citations, comment cap, decision vocabulary | all |

## 3. Order and pacing

- `S1 -> S2`
- `R1, R2, R3, G2, G3, G4, T2, T3   (independent; R first)`
- `R1 -> B1`, its removals before `F1` where they touch the same files
- `S1 -> F1 -> F2`
- `S1 -> F3`
- `F1 -> F4 -> F5 -> F6 (S2) -> G1 -> T1`
- `F4 -> U1, N1;  F5 -> U2, U3`
- `all -> D1` -> the verification phase

One session, one step at a time. A short status note to the owner at the end of each area (S+R, F, U+N, G+T), then
on, unless the owner wants a stop there. Area gate: `lint typecheck unit unit-gc twin npm collect fw` for every
device, the `S1` differential on every device, the diff-scoped mutation run with the allowlist re-triaged, the ledger
and metrics diffs against `55bb101f`. Long runs in the background, summaries only.

## 4. What needs the owner later

- The bench round (`C30`, `C21`'s suppressed arm): `F3` (FRAM), `F4-F6` (the heap's object graph, `C23`), `U1` (UART) touch
  silicon-sensitive paths; one round at the end, on the owner's go.
- Anything a step finds that the rulings above do not answer comes as one question, not a guess.
- the verification phase's report, then the owner's merge into the audit branch.

## 5. Size

Roughly 45 commits. `src/` should shrink by the target design's 400 to 600 lines (estimate); no check, error code,
log text, REST key or written byte changes except where a ruling above names it.
