# Design review: bundled decisions and unasked features (step `B1`)

The owner's request (owner, 2026-12-23): "scan the history for such bundled decisions - where I was often
overwhelmed by the mass of topics and confused by the "agent slang" they used instead of human language, and
sometimes the summaries shown to me were even incomplete - and stuff an agent added as a "feature" without asking."

## 1. Where the records are

| Source | What it holds | How it reached the owner |
|---|---|---|
| The A-C review page, answered 2026-10-02 (`audit/actions/FOLD_ANSWERS.md` on the archive branch) | 68 items, many holding several decisions each | one page, one tick per item: 45 "ok", 18 a question or an addition, 5 a change |
| SPECIFICATION.md's "owner-reviewed" marks | 8 agent decisions | each is one sentence of a review-page item that got "ok" |
| SPECIFICATION.md's "(agent, date)" decisions | 221 sentences | never put to the owner as a question |
| The audit units' ruling files (`audit/artefacts/evidence/U*_close/lead/` on the archive branch) | lead and lane rulings | mostly agent rulings; owner words quoted where there were any |

## 2. How a feature reached the owner

- **Asked alone**: one question, one subject, the owner's answer quoted. Kept as recorded.
- **One line of a bundle**: one sentence inside a review-page item with several subjects, answered with one "ok" or
  "Fine". The record writes it as the owner's decision. Listed here for the owner's own word.
- **Never asked**: an agent decision. Listed here when it changes what a person sees or what the device does.

## 3. Order

The scan covers the whole code (owner, 2026-12-23: "That scan was not meant to be limited to the website, it happened
to the whole code allover!"): the firmware, the build generator, the website, the tests and tooling, the rules and
docs. The full inventory comes first; then the items go to the owner one at a time.

## 4. The website

Legacy's whole page script is 113 lines (`legacy/firmware/html_raw/general/functions.js`): poll a GET every 2 s (0.5 s
on the LED page), write each value into its element, log a failure to the console; on Apply, PUT, colour each card by
its result and show the result text. The new site's page code is about 2,700 lines, most of it the generated
definitions model the owner asked for; the items below are the behaviours on top of legacy's.

| # | What the page does now | Legacy | How it reached the owner | State |
|---|---|---|---|---|
| W1 | Checks the device every 60 s and reloads itself after a firmware change | none | one line of "website-unattended" | removed (owner, 2026-12-22) |
| W2 | Shows each timestamp as an age ("12 s ago") against a device clock it keeps | raw seconds | first line of "website-display-details" | removed (owner, 2026-12-23) |
| W3 | After a failed read, shows a red banner over the section and waits longer between retries, doubling up to 60 s | logs to the browser console only and keeps polling every 2 s | one line of "website-unattended" ("failed polls back off to at most 60 s") | open |
| W4 | Colours the light sensor's calibration code (`CalLight`) green, grey or amber by a fixed table | shows the number | one line of "website-display-details" | open |
| W5 | Writes a "modules without data" line on a card when some sensors sent nothing | none | one line of "website-display-details" | open |
| W6 | Lists a number or text field's special values and their meaning in its hint | none | one line of "website-display-details" | open |
| W7 | Sends a typed number only in plain decimal form; anything else goes as typed text, which the device refuses | sends every input as typed text | one line of "website-display-details" | open |
| W8 | Shows the last ended task as "<Task> at uptime <n> s" | the field is new in the firmware (its own item in the firmware part) | one line of "website-display-details" | open |
| W9 | Screen-reader labels, keyboard focus and contrast rules ("accessibility baseline") | none | its own item, "website-accessibility"; the owner answered "Fine, and make the "back" function of the browser work" | open |

Kept without asking again, because the owner asked for them or answered them on their own: the confirmation dialogs
(owner, 2026-10-02: "add a dialog to all system commands and the clear error history as well"), the browser's Back
through the sections, the clickable error and status codes, the limited decimals, the continuous-measurement switch showing nothing until clicked (as legacy's did), Apply's per-field Failed mark (its
own item), legacy's favicon and button labels.

## 5. The firmware

Each legacy claim was read in the legacy code; "unverified" marks the ones not traced.

### Status report (`GET /status`)

| # | What the device does now | Legacy | How it reached the owner | Code cost | Recommendation |
|---|---|---|---|---|---|
| F1 | Writes a "boot phase" marker into reset-surviving RAM at each of 5 boot steps. If a boot dies partway, the next boot reports reset reason 11-15 (which step failed). | none. Legacy reports no reset reason at all; wozi `/system/status` has uptime, boot signature and error counts only (sensortask-wozi.py:497-512) | The reset reason itself was asked alone (owner, 2026-09-26: 'Use this mechanism, integrate it into the system service and its endpoints'). Phases 11-15 are one line of `reset-reason-codes` ("Six boot phases are marked in RAM..."), NOTE: "Good, and make the numbers clickable in the website like the errno and wrnno numbers." The answer is about the website, not the phases | asy_system_service.py `boot_phase`/`begin_boot` ~25 lines, plus one call per phase in every generated module, plus catalog rows | Ask the owner. It is cheap and points straight at a hung boot, but it was never asked on its own |
| F2 | Reset reason 6: if the timer that fires a commanded reset cannot be started, the device lets the watchdog bite and records code 6. | none (system_service.py:42 arms the reset timer with no fallback) | One line of `reset-reason-codes`, owner "Good, ..." (the NOTE adds website links) | ~10 lines (asy_system_service.py:340-353) plus a test scenario | Simplify. Running out of timers needs a full 16-timer pool, and the dev build uses about 12 (SPEC F.1). Without code 6 the watchdog still resets the unit and the boot reads 2 |
| F3 | Reset reason 9, "command incomplete": recorded when the shutdown, a config delete, the FRAM erase or a config flush falls short, or the bootloader never reaches BOOTSEL. | none | One line of `reset-reason-codes`, owner "Good, ...". The wording "(agent, 2026-10-05)" / "(agent, 2026-10-08)" is in SPEC A.8 and asy_system_service.py:381,454 | ~15 lines across `_request_shutdown`/`_shutdown_sequence` | Keep for now, but review it with F2. It only tells you a rare internal step failed; the FRAM error log already holds the cause |
| F4 | Reset reasons 21 (Ctrl-C on the USB console ended the run) and 22 (the main loop died from some other exception after boot; the device then resets itself). | none | Neither code is in the list the owner saw on 2026-10-02 (it stops at 20). Code 22 is "(agent, 2026-10-26)" (SPEC A.7:783, asy_system_service.py:168). Code 21: who added it is unverified. The owner only ruled on what happens after the loop ends (owner, 2026-11-04: "option c", reset instead of the REPL) | `record_loop_end()` ~10 lines (asy_system_service.py:166-174), plus the main entry's two except branches in every generated `_main.py` | Drop 21: it only fires when a person at the USB console presses Ctrl-C. Simplify 22 down to the plain reset the owner chose |
| F5 | Spots a C-stack overflow from its error text in any log call, records it, and has the supervisor reboot the unit with reset reason 20. | none | Ticked ok as `c-stack-reboot` (bundled with a measured stack bound, a host test and a bench reading). Later the owner ruled on details and accepted them (owner, 2026-11-06: "so it's a lean code reuse style helper...", then "Option A") | asy_print_log.py `fatal_reported` ~20 lines, plus the supervisor branch ~10 lines, plus a bench script and tests | Keep. The owner later engaged with it in their own words |
| F6 | `WifiTS`: the UTC time of the last Wi-Fi status snapshot, so you can tell from the status page that the Wi-Fi task has stalled. | none (wozi `/net/status`, sensortask-wozi.py:146-157, has no time field) | One line of `status-fields-added-and-left-out`, NOTE: "Sounds good, and handle the dropped Http connections the same way..." The answer is about HTTPDropped. SPEC A.8 cites it as "(owner, 2026-09-29)", from a 20-question batch; the original wording there is unverified | ~5 lines plus a website row | Drop. A stalled task is a case that does not happen in practice: the supervisor restarts a dead task, and the watchdog covers a hung loop |
| F7 | Until NTP first sets the clock after boot, every reading has `TS` null, and `UTCTime`/`UnixTime`/`LocalTime` are null too. | Legacy stamps every reading with the clock as it stands, synced or not (asy_scd30_driver.py:105). `/time/status` always returns numbers (sensortask-wozi.py:186-196) | Ticked ok as `timestamps-before-ntp` (bundled with "Once set, the clock counts as valid for the rest of the boot") | small, spread over every driver's stamp and the NTP client | Keep. An unsynced rp2 clock gives a 2021 date, and that would also show as a raw UTC timestamp, which is what the owner wants now (2026-12-23). Tell the owner about this change from legacy |
| F8 | SCD30 "ready for forced recalibration" status (`FRCState` 0-4, `FRCWait`), with three settings `FRCNoise`, `FRCRate` and `FRCWindow` | none | **Asked alone, at length** (corrected 2026-12-23): the owner set the criteria and asked for the settings (owner, 2026-09-29, in the audit plan's table of owner answers: "The deliberately settable and possibly drifting over time criteria (like noise, change rate, etc.) become true config parameters with a reasonable default, but can be changed by the user (that is an allowed API triggered flash write)"). The first reading of this row saw only the 2026-10-02 page's one line and missed that table. Still open from the owner's own words: the change-rate and window defaults are to be measured on the bench | readiness logic in asy_scd30_driver.py plus three schema fields | Keep, as the owner asked; the bench measurement of the two defaults stays on the bench round |
| F9 | `CalLight` (ISL29125 light suitability) has a fourth code, 0 "not applicable now (fixed range or range changing)". | none | One line of `state-code-values`, ticked ok, which says itself: "The fourth CalLight code is the planning's addition." | a few lines plus catalog and website rows | Ask the owner. It is small, but it is an explicitly agent-added code |
| F10 | `VOCState` 0-3 (blackout, learning, steady, restored from backup). | none (legacy shows backup and restore timestamps only, sensortask-wozi.py:470-482) | Ticked ok in `state-code-values`. It cites two earlier owner questions whose wording was not traced | ~20 lines in asy_sgp40_driver.py plus a catalog row | Keep if those two show the owner asked; otherwise ask |

### Reset, commands and recovery

| # | What the device does now | Legacy | How it reached the owner | Code cost | Recommendation |
|---|---|---|---|---|---|
| F11 | A fault in the supervisor itself also blocks "reset error history" (`ResetErrors` answers Failed) until the watchdog resets the unit. | none (legacy has no reset of error history) | never asked (agent, 2026-10-21; SPEC A.8:1211). The owner ruled only on the command and escalation cases (owner, 2026-10-13: "1 b", "2 b") | a line or two plus a test | Drop. It covers a supervisor fault, a case that does not happen in operation |
| F12 | When the controlled-shutdown reset timer cannot be armed, or a reset fire is lost to a full scheduler queue, the device falls back to a watchdog starve. | none | Bundled. It rides on F2, and a test scenario name ("a reboot's reset fire lost to a full scheduler queue") shows it is modelled. Never asked alone | ~10 lines plus scenario tests | Simplify together with F2 |
| F13 | Every `Timer.init()` site (5 sensor drivers, the system service, the Wi-Fi fallback timer) catches "timer pool exhausted" and degrades instead of failing. | none (async_connect.py:68,71,278 and system_service.py:30,42 arm with no handling) | never asked as behaviour: it comes from SPEC F.1's "Every call site must handle the raise" (a platform fact the agent wrote down). On the Wi-Fi timer the owner ruled on one consequence (owner, 2026-10-13) | ~6-10 lines at each of ~7 sites | Ask the owner. This is graceful degradation (the owner's MemoryError criterion), but the pool runs out only if the build adds timers. One shared helper would be leaner than seven copies |

### Sensors

| # | What the device does now | Legacy | How it reached the owner | Code cost | Recommendation |
|---|---|---|---|---|---|
| F14 | If the user's `PresOffset` pushes pressure outside 300-1250 hPa, the pressure is still published, sea-level pressure is left empty, and a warning is logged once. | Legacy publishes pressure minus offset and always computes sea-level pressure (asy_bmp3xx_driver.py:162-172) | Ticked ok as `pres-offset-warning` | ~10 lines (asy_bmp3xx_driver.py:63-64,297) plus a warning code | Drop the special case. Only an absurd offset the user typed reaches it, and the PUT range check already stays |
| F15 | An SGP40 VOC backup stamped in the future (negative age) is thrown away as expired. | Legacy checks only `age > maxage`, so it would accept a negative age (asy_sgp40_driver/__init__.py:117-127) | Ticked ok as `negative-backup-age` | 1-2 lines | Keep. It is trivial and only fires on a clock that went backwards |
| F16 | With `WaitTimeNTP` = 0 the SGP40 restores its backup at once, without waiting for NTP. | Legacy uses its default wait when the value is outside 1-600 s (__init__.py:84-86) | Ticked ok as `sgp40-wait-zero` | 1-3 lines | Keep (a tiny clarification of legacy's intent) |
| F17 | A sensor unplugged and plugged back in is recovered by the recovery steps, without a reboot. | Legacy counts I2C errors (`max_i2c_err`) and restarts the task through the supervisor (sensortask-wozi.py:604-612). Recovery after a replug is unverified | never asked as a feature: "Hot-unplug/replug is a kept feature (agent, 2026-07-13)" (SPEC F.2:6802). It is covered, though, by the owner's recovery ladder (owner, 2026-09-30) | No code of its own; costs a twin test and a manual bench step | Keep the behaviour (it falls out of the owner's ladder). Remove the "kept feature" wording, which reads as if someone decided it |

### Network and web server

| # | What the device does now | Legacy | How it reached the owner | Code cost | Recommendation |
|---|---|---|---|---|---|
| F18 | The web server silently refuses a request with more than 32 header lines or more than 2,048 bytes of request line and headers. | none beyond the vendored Microdot's own limits (unverified) | Ticked ok as `http-head-limits` | reader proxy in asy_webserver_service.py, ~40 lines | Keep. It is robustness against a flood of bad requests, which the owner wants kept |
| F19 | The numbers in the connection guard (6 connections, 5 s per call, 15 s per request) were chosen by the agent. | none | The guard itself is the owner's (owner, 2026-08-12: "never wedge indefinitely"). The numbers are "the agent's (2026-08-12)" (asy_webserver_service.py:155-157) | 3 constants | Keep. The numbers just need a measured basis in their Part N rows |
| F20 | NTP looks up its server name with the project's own DNS client: the router's DNS first, then up to three `DNSFallback` servers (default 8.8.8.8, 1.1.1.1), which the user can change. | Legacy uses the blocking `socket.getaddrinfo()` and has no fallback servers (async_connect.py:381-385) | Ticked ok as `dns-fallback-setting`. The default is the owner's (owner, 2026-09-26). "At most three" is the agent's (agent, 2026-09-30; owner-reviewed, 2026-10-02) | asy_dns_client.py 149 lines plus the schema field | Keep. A blocking lookup would stall the loop. Only the "three" limit is agent-chosen |
| F21 | The captive DNS (fallback access point mode) treats running out of memory while reading a query as a device fault: it logs an "unexpected" error and pauses 3 s. It also yields once per datagram during a flood. | Legacy captive_dns.py is 67 lines; its error handling was not checked (unverified) | never asked (agent, 2026-10-08; SPEC C.7.5) | ~10 lines plus a tunable | Simplify. Running out of memory while parsing one small datagram is not a case seen in operation; dropping the datagram, as for any other parse failure, would be enough |
| F22 | When Wi-Fi is permanently off, the network status reports fixed values (STA, not connected, nulls) without asking the radio. | Legacy reads the radio every time (sensortask-wozi.py:148-149) | Ticked ok as `deactivated-snapshot` | a few lines | Keep (small) |

### UART link (dev only)

| # | What the device does now | Legacy | How it reached the owner | Code cost | Recommendation |
|---|---|---|---|---|---|
| F23 | The dev firmware has an API command (`PUT /uart {"UartHazards": true}`) that makes the device deliberately send broken and crossed UART frames to its peer, and a `GET /uart` report of the run. The website gets its own "UART Link" section for it. One run fills the peer's 10-entry FRAM error log. | none (legacy UART code is in IndividualDrivers but no legacy module uses it) | The owner asked for proof under load (owner, 2026-10-21: "b - system shall be proven stable unter max load allover"). The form, a test mode inside the firmware, is "decided on the owner's behalf for review (agent, 2026-10-21)" (SPEC A.8:1240, asy_uart_link_driver.py:47) and was never reviewed. The `GET` is "(agent, 2026-11-06)" | about 250 of asy_uart_link_driver.py's 308 lines (hazard code at lines 46-300), plus buildgen route wiring and the website section | Drop it from the firmware and drive the hazards from the bench test. The owner's own words: it "adds complexity to /src for testing purposes, which is strongly discouraged by the project rules" (owner, 2026-12-22) |

### LED

| # | What the device does now | Legacy | How it reached the owner | Code cost | Recommendation |
|---|---|---|---|---|---|
| F24 | A `LightCmdLED` from the API is refused while any LED signal is waiting or running ("LED busy - retry later"). | Legacy refuses only while an earlier API command is still waiting to start; a running internal signal does not block it (neopixel_signal.py:67-73, 101-111) | The refusal and its text are the owner's (owner, 2026-10-02: "The refusal and error message lets the external caller knows to try again later"). The wider condition is "(agent, 2026-09-29)" (SPEC A.8) | a line or two | Keep. The owner's reasoning covers it |

### Logs

| # | What the device does now | Legacy | How it reached the owner | Code cost | Recommendation |
|---|---|---|---|---|---|
| F25 | Every module and every config file has its own FRAM error history; `ResetErrors` clears them all, in a fixed order with the web server last. | Legacy has plain error counters, no history and no reset (sensortask-wozi.py:484-511) | The FRAM logs are intended (owner, 2026-11-09: "fully intended"). The clear order is "(agent, 2026-11-07)". Where `ResetErrors` itself came from is unverified (the first owner rulings on it are 2026-10-13 details) | ordering: none of its own | Keep. Only check that `ResetErrors` has an owner origin |

### Firmware kept: the owner asked in their own words, on their own
- Reset reason in RAM, never flash/FRAM: owner, 2026-09-26: "Use this mechanism, integrate it into the system service and its endpoints"; 2026-09-29: "for sure without flash writes and without FRAM".
- HTTPDropped, 24 hourly buckets: owner, 2026-10-02: "last 24h with 24 counter buckets, no dynamic allocation and capped counters".
- Damaged or unreadable config files: owner, 2026-10-02: "As discussed and stored here: 'Damaged config files …'".
- No SCD30 write during a reset: owner, 2026-10-02: "only make sure it's working watertight".
- LED: internal requests queue, external ones are refused: owner, 2026-10-02: "internal LED commands are guaranteed to be bounded ... External commands might quickly flood it".
- LED pattern when Wi-Fi is off follows the Wi-Fi LED setting: owner, 2026-10-02: "shall respect the general WiFi LED setting".
- NTPSynced is the stale flag, TimeStale dropped: owner, 2026-11-06: "Option B, that is fully sufficient."
- SCD30 stopped: republish with nulls: owner, 2026-11-04: "option c, the clean solution".
- SGP40 W65 once after an FRAM erase or first boot: owner, 2026-11-06: "just keeping it allowed to record an error once looks legitimate".
- `LastTaskEnd`: owner, 2026-09-30: "(a) Yes: publish it as `LastTaskEnd` in `/status`."
- Unsynced NTP retry once a minute: owner, 2026-11-03: "Then let's actually take 1 minute".
- Static `Cache-Control: no-cache` and the FRAM owner-seeded CRC: owner, 2026-12-22: "keep the rest".
- Wi-Fi stored-value fallback (`_radio_values()`): owner, 2026-12-22: "Keep it, go on".
- Captive DNS answers every datagram as legacy did: owner, 2026-12-22: "keep answering as today".
- Humidity helpers stay: owner, 2026-10-02: "Keep them".
- ISL29125 behaviour (auto-range, lux/RGB/HSB/CCT, Overrange, self-heal): the owner's numbered list (owner, 2026-09-12 / 2026-09-15, SPEC M.1.1).
- The controlled shutdown and the `resetconfig`/`erasefram` commands: owner, 2026-09-30 (SPEC A.8, "The controlled shutdown").
- The LED's 120 s give-up for internal requests: the owner called it overkill (owner, 2026-11-09). No deadline or give-up code turns up in asy_notification_service.py or asy_neopixel_driver.py now; it looks already removed (not re-traced).

### Firmware open point
- `idle-poll-rate` (the slower 100 ms poll for a listener with no deadline, `udp.poll_idle_ms`, and the UART `poll_idle_ms`) was status=ask with only a question: "What is the general background of this, and how and where is the rate specified and validated?" No approval shows up in the files read; CLAUDE.md records it as "(agent, 2026-09-11, extending the owner's rule)". The question is still waiting for an answer.

## 6. The build generator and the rest of the website

Each legacy claim was read in the legacy files; "unverified" marks the ones not traced.

### Build generator: extra generated outputs

| # | What it does now (plain words) | Legacy | How it reached the owner | Rough cost | Recommendation |
|---|---|---|---|---|---|
| B1 | For each device the build writes a machine-readable "REST API reference" (every route, key, type, range and result word). A stored copy per device makes a test fail on any change, and the mock server and the website tests are checked against it. | none (legacy build-dev.sh only copies, gzips and freezes files) | one line of `rest-api-frozen-at-release` (ticked ok) and of `release-defined-point` (ticked ok). The owner's own words are on the API rule only: frozen after release or changed only with a migration (owner, 2026-08-21 / 2026-09-26, H.3) | buildgen/api_reference.py 208; tests_scripts/test_api_reference.py 459; tests_js/api-reference-agreement.test.js 60; 6 stored fixture files | simplify: the owner asked for the API to stay frozen, not for a second generated description of it. One stored-copy check is enough; the rest can go. |
| B2 | A second version number just for the website (`WEBSITE_VERSION`, "2.0"), sent in GET /system as `WebsiteVersion` and shown on the System page's Build card next to the firmware version. The reason given is "a website-only fix can bump one without a firmware rebuild". That cannot happen here: the page is frozen into the same firmware image. | none (no version anywhere in legacy/firmware) | never asked: version.py says "(agent, 2026-09-12, `ffc17ae`; a deferral, not a decision)". The Build card is tagged owner, 2026-09-26 (L.7). "2.0 for both constants" (owner, 2026-11-10) chose the number, not the split. On 2026-12-22 the owner dropped the definitions' `websiteVersion` ("drop the version check and websiteVersion"); this is the other half of the same constant | version.py 1 line, codegen.py 2, definitions.py 1 row, build_firmware.py 1, mock sample, ~3 test sites | drop: one product version; the Build card shows firmware version and build date. |
| B3 | Besides the firmware modules, the generator script also writes "expected boot facts" and a "wiring plan" JSON per device (both for the tests and the digital twin), a device-list manifest (`definitions/index.json`), two freshness stamps (input hashes, so a rerun can skip work), and deletes any output it did not write. Every output goes through a `.tmp` file and a rename. | none (legacy build-*.sh builds one device, no generated test files) | never asked: L.4 has no actor. The twin itself is the owner's; the wiring plan is its input. scan2 G3 (S2-G3-10/-11) already flagged the test-facing exports | scripts/_generate_sensortask_modules.py 357 (about half is these extras); buildgen/twin_wiring.py 137 | simplify: keep the wiring plan and the stamp; `index.json` exists only for the preview's device picker (W10) and goes with it. |

### Build generator: per-device options and generality

| # | What it does now (plain words) | Legacy | How it reached the owner | Rough cost | Recommendation |
|---|---|---|---|---|---|
| B4 | A device may carry several sensors of the same kind (two SCD30s, say). Each one gets a name suffix that runs into its web address, settings file, log name and website card. There are collision checks for it, plus two made-up test devices (`novel_combo.toml`, `multi_instance.toml`) that are fully built and booted in the twin. No real device has two of the same sensor; only dev's two UART link ends use the suffix. | none: one instance per kind, written by hand (legacy/firmware/modules/sensortask-arzi.py:76-77) | never asked as such: L.2's naming rule has no actor. The owner's criterion (owner, 2026-09-09, `0755e37`) is "a new combination of known drivers needs only one new file", which does not say "two of one kind". The fixtures are the agent's proof of that criterion | spread over validate.py, definitions.py, codegen.py (`name_ext`, `submitGroup=self`, `resolved_name`); 2 fixtures and their twin boots | keep the mechanism (owner, 2026-10-23: "Always regard the modules as libraries, not every feature must be immediately used, as long as it is a real feature"). Ask whether the two made-up devices must also boot in the twin. |
| B5 | Every link between modules is a TOML setting: which sensor feeds the SGP40 its temperature and humidity, field by field (`{source, field}`), which LED, which FRAM, which value drives each warning. Every device today wires exactly the same: SCD30 Temp/Hum, SCD30 CO2, SGP40 VOC, SCD30 Hum. | fixed in code: the SGP40 gets its compensation from a callback reading the SCD30 (legacy/firmware/modules/sensortask-arzi.py:76) | never asked: "every link must stay freely configurable, device to device (agent, 2026-09-09)" and "each optional, absence disables that link (agent, 2026-09-09)" (L.2, L.3). What happens when a source is missing was the owner's (owner, 2026-09-26) | buildgen/value_wiring.py 55, wiring.py 71, parts of validate.py; `ValueRef` in src | keep: small, and a real library feature by the owner's 2026-10-23 rule. Listed because the record names the agent. |
| B6 | Each device file must set `max_connections` (and may set `backlog`), checked against the network stack's built-in limits. All six files set `max_connections = 6`, which is also the default; none sets `backlog`. Each file carries the same 2-line comment about it. | none (no connection limit or listen backlog in legacy/firmware/python/CommonDrivers) | the value 6 is owner, 2026-09-24 (`db3bf52`). Putting it per device has no actor ("stated per device", H.7); the audit's decision-provenance list: "The value is the agent's own sweep result" | 2 schema keys, 4 rule ids (`device.max-connections-range`, `-lwip`, `backlog-below/above-ceiling`), 12 TOML lines, `device_max_connections()` and a test-only `_by_name` wrapper | simplify: one fixed value in the web server, still checked against the network-stack limit at build; the `backlog` key goes. |
| B7 | The device file must state `hostname`, and the build refuses any value except `"SensorStation" + name`. The only legal value can be worked out, so the key adds nothing. | legacy sets the hostname at run time from the settings (legacy/firmware/python/CommonDrivers/async_connect.py:240) | unverified: the L.2 line that may give the reason is hidden by the secret filter (unread); no actor found in the lines read | 6 TOML lines, 1 rule id (`device.hostname-convention`), its test | simplify: work the hostname out from `name`; drop the key (ask, since the reason was not read). |

### Build generator: its own checks

| # | What it does now (plain words) | Legacy | How it reached the owner | Rough cost | Recommendation |
|---|---|---|---|---|---|
| B8 | Every refusal has a fixed id (about 170 of them, like `bus.uart-rxbuf-floor`) and a "fix:" sentence. One test feeds one bad input for every id and checks the one-line message. Another test makes 2,000 random changes to the real device files. | none | the owner's words cover only the message form: user errors show "the message without a Python traceback" (owner, 2026-09-25, paraphrase), and a near-miss tag fails loud (owner, 2026-09-10). The id scheme, the per-id test and the fuzz test have no owner trace (L.5; agent contract "(agent, 2026-09-09)") | buildgen/errors.py 26; tests_scripts/test_buildgen_error_contract.py 575; test_buildgen_fuzz.py; a `rule=`/`fix=` on every raise | simplify: keep the clear one-line messages (robustness, kept by the owner on 2026-12-22); ask whether the id table, its per-id test and the fuzz run should stay. |
| B9 | Some build checks test the project's own code or the generator's own tables, not the device file: the warning-signal catalog for duplicate names (validate.py:1004), the web server's route table shape and duplicates (`api.*`), source constants still present (`src.*-missing`), "a `@limits` tag that checks nothing". They can only fire after a programmer's edit, never from a device file. | none | never asked (no actor). The owner's test for an unnecessary check: "A strong hint for an unnecessary check is that it is proven to be fully covered by typing adherence alone, and that it is unreachable with today's code" (owner, 2026-10-27). Most of these are not covered by type checking, so that test does not settle them | about 25 rule ids, roughly 150 lines in validate.py / api_reference.py / limits.py | simplify, one by one: drop the checks on fixed generator tables (for example `wiring.warn-collision`) and keep the ones that keep the build from silently misreading src/. |

### Website (W10 onward; W1-W9 not repeated)

| # | What it does now (plain words) | Legacy | How it reached the owner | Rough cost | Recommendation |
|---|---|---|---|---|---|
| W10 | A complete "pretend device" for the website. `npm run preview` serves the page with a fake device in the browser (`js/mock-server.js`). It answers every route from sample data, copies the device's quirks, can fake one failure or a fixed delay on purpose, and lets you pick a device (`?device=`). Most website unit tests run against it. | none: the legacy pages only talk to the real device (functions.js) | origin unverified: H.2 lists it with no actor, and the 2026-08-21 brief commit (`c28ab93`) is not in this repo's history. Close owner words, about the twin's demo mode (owner, 2026-11-09): "I assume that demo mode is a development remainder. I wanted to be sure the website can be called with simulated values also on the bench only - before the firmware was promoted, as a test tool. Now, if the same works with real firmware (for sure), it's obsolete." The real site now runs against the twin (tests_js/live-backend.test.js) | js/mock-server.js 808, js/app.js 98, scripts/preview_server.py 74, mockdata/samples.json 45; tests about 2,100 (mock-server 993, put-matrix 372, compose 315, app 213, coverage 195) | ask; likely drop the preview and the device picker, and shrink the fake to what the unit tests need (or point them at the twin). |
| W11 | At every page load the browser re-checks the website's settings file (`definitions.json`): its shape, sections, poll groups and intervals, paths, decimals, formats, codes and more. Any problem shows a red banner. The build also parses the file back after inlining it (`_check_inlined`), and a Python check shares test cases with the browser check. The file is generated, checked by the build and frozen into the same image as the page, so the two cannot disagree. | none (no such file in legacy) | strict validator: pre-audit design with no actor (H.4 row "Strict — visible error banner"). Its growth per hint came from an audit text (scan2 G3, S2-G3-13). On 2026-12-22 the owner dropped its version check on the same reasoning ("drop the version check and websiteVersion") | js/definitions.js about 63 code lines of checks; tests_js/definitions.test.js 348; the Python shape check and shared corpus; _stage_website.py 10 | drop: keep only "the inlined data is not valid JSON". It is the same rare case the owner already removed. |
| W12 | When you switch sections, a request that is already on its way is not cancelled. It runs to its end and its answer is thrown away, so the new section's first answer waits for it (measured median 217 ms instead of 7 ms; at most 15 s). The reason: a cancelled request makes the device log a "peer reset" warning (48) on every click. | different: each legacy section was its own HTML page, and the browser dropped the old page's requests on navigation (legacy/firmware/html_raw/dev/*.html) | never asked: "(agent, 2026-10-13, decided on the owner's behalf)" (H.4), then one line of an audit unit's tenth question ("Question 10: Keep all of it", 10 choices). The check whether the warning really appears (scan2 G3, NV-1) was never recorded as run | js/render.js about 25 lines (`leftSections`, `takenOver`, hand-over), js/poll-manager.js `queueSignal` | ask: put the plain trade to the owner (a 0.2 s wait per click vs. a logged warning per click). Smaller form: never cancel, about 10 lines fewer. |
| W13 | Every request of the page waits in one queue, one at a time, each cut off after 15 s. The 15 s is tied to the server's own limit by a test that reads the firmware source. | none: each legacy page ran its own timers side by side, two at 500 ms on the LED page (legacy/firmware/html_raw/dev/systemledconfig.html, two `setInterval(updateCurrentValues, 500, …)`), with no timeout | covered by the bulk tag of `999aada` (2026-08-21): "Every visual/UX decision … resolved interactively with the project owner" (DECISION_PROVENANCE M7); the timeout row has no actor | js/poll-manager.js 178; tests_scripts/test_request_timeout_ceiling.py | keep: it keeps a page inside the owner's 6-connection limit. Note for the owner that only a bulk tag records it. |
| W14 | Polling stops while the browser tab is hidden and starts again when it is shown. | none: polling never stops (legacy/firmware/html_raw/dev/index.html:95 `setInterval(updateCurrentValues, 2000, …)`) | read by the audit as part of `website-unattended` ("A page left open keeps its memory and timers bounded …", ticked ok). The pause itself is not named in that text (the audit's second scan, its list of website decisions) | js/shell.js `visibilityOf()` about 10 lines, plus the poll loop's hooks, about 15 | ask: tiny, and it saves the device requests, but it was never shown to the owner by name. |
| W15 | The Status page's error-count card starts folded: one line "n modules with errors / with warnings", buttons "Show flagged" and "Show all", each module coloured by its worst entry and its history listed. | plain list of numbers, always visible: "SCD30 Error Count", "Task Error Count", "Task last error" … in the System Status card (legacy/firmware/html_raw/dev/systemledconfig.html) | bulk tag `999aada` (2026-08-21) plus "no second click" (`53bb469`, owner, 2026-08-21) and "no pagination" (owner, 2026-08-21, paraphrase) (the audit's decision-provenance list). The history itself is the owner's firmware feature | js/templates.js about 150 lines (rollup, filters, row painting) | keep the history list; ask about the fold and the two filter buttons, which are recorded only by the bulk tag. |
| W16 | A field's hint shows its step size, for example "Resolution: 0.01 °C" on the SCD30 temperature offset. | the range hints were legacy's ("Valid values: 0.0 to 655.35 K", legacy/firmware/html_raw/dev/sensorconfig.html); no step-size hint | one line of `website-display-details` ("The SCD30 temperature offset's hint names its 0.01 °C resolution"), answered "Fine, and maintain a reasonable number of digits …" | js/templates.js 3 lines; the `resolution` tag key | keep: one line, in legacy's own hint style. Listed only because a bundle line carried it. |
| W17 | The build turns the page's 9 script files into one, and puts the stylesheet, icon and settings file into the HTML, so a page load opens 2 connections instead of about 9. The bundler refuses unusual import lines and import cycles. | separate files copied and gzipped as they are (legacy/firmware/build-dev.sh: `cp -r ../../../html_raw/general/*`, `gzip -9 ./*`) | never asked: no actor (H.2, H.7). Its goal of two connections appears inside `favicon-inline` (ticked ok) | scripts/_stage_website.py 167; tests_scripts/test_stage_website.py 226 | keep: it serves the owner's 6-connection limit. The refusal rules could be trimmed to what the bundler really needs. |

### Kept: the owner asked in their own words, on their own

- Definitions generated from the driver tags, a new field needs only its tag: owner, 2026-09-26 (H.5).
- One association plus one table row per new driver; one new file per new combination; the table stays hand-kept: owner, 2026-09-09 (`0755e37`), 2026-09-18 (`b0f755c`).
- A near-miss comment tag fails the build loud: owner, 2026-09-10 (`12d62b6`).
- Tag lines count as code, not comments: owner, 2026-10-26: "These lines are not comments, they count as productive code."
- Reproducible build except the date: review NOTE: "Fine, but how to handle the difference between the actual build date and timestamp? They must differ for being genuine. Apart from that, everything shall be byte-identical."
- Selectable constant default sources (`{default = true, …}`, `_Default*`): owner, 2026-11-09: "They should actually stay, to be able to make any module self-contained as a principle."
- Firmware and buildgen keep their own UART limit computations: owner, 2026-12 (design-review Q1, "i do not like the idea" of a shared formula module).
- `bench` and `hardware_family` stay in the device files: an owner answer of 2026-10-05, quoted second-hand as "keep keys in the device files" (final_scan/TESTS.md). The 2026-10-02 question "Where are these keys actually stored?" is marked unanswered in scan2 G3, so the two records disagree.
- Placement of every value on its endpoint's page: owner, 2026-09-26: "2. yes".
- Apply sends only what was changed: owner, 2026-11-13: "yes, only send what I changed".
- Altitude "Ignored: … is set." warning: owner, 2026-09-29 ("20 c").
- Inputs cleared after Apply, rejected ones kept, the legacy Apply labels: owner, 2026-09-29.
- Read-trigger stagger: owner, 2026-09-16 (C.9.1).
- Raw UTC timestamps, no device clock: owner, 2026-12-23: "From my side, I would always have liked to keep the raw UTC timestamps."
- Static `Cache-Control: no-cache`: owner, 2026-12-22: "keep the rest".
- Light/dark by the system setting and the hamburger drawer: listed as the owner's brief of 2026-08-21 (`c28ab93`, H.1); that commit is not in this repo's history (unverified).

## 7. Tests and tooling

Git history starts most of this machinery at one squash commit of 2026-11-03, so each origin is traced through the doc records; "unverified" marks the ones with no record.

### A. Tests that test the test system

| # | What it does (plain words) | Why, as recorded | How it reached the owner | Cost | Recommendation |
|---|---|---|---|---|---|
| T1 | `tests_scripts/test_test_sh.py`: 151 tests about the test runner script itself (how it orders files, what it refuses, its exit codes, its timeouts) | "Structural invariants of scripts/test.sh that a plain run can't prove" | Never asked. The owner's wording (2026-09-10, "add all build scripts to the full CI") is about build scripts. test.sh runs tests and builds nothing. The depth of these tests is the agents' own choice | 2,435 lines, the largest file in tests_scripts | Simplify. Keep the few tests that protect the owner's hang and timeout safeguards. Drop the tests that only freeze how the script is put together |
| T2 | Self-tests of the twin's automated test suite: five files checking the suite's own helper code with no twin running (error-count helpers, the connection-limit burst, the test matrix, the long run, the stored state) | Each file header: "Tests scripts/_digital_twin_ci_suite.py's pure helpers without a live twin" | Never asked (unverified). The owner wants twin tests, but did not ask for tests of the twin test suite | about 1,500 lines (the error-count file alone is 976) over a 1,878-line suite | Simplify. The twin runs themselves already show when a helper is broken. Keep at most the parser that reads the shutdown line |
| T3 | The pass/fail record of hardware runs: a pytest add-on writes a JSON file for every run, a judge script reads it, and a wrapper script runs both. Each of the three has its own tests | "A plain exit code cannot see an unexpected skip or a gate deselection"; the rule that a verdict is read from the summary or the exit code, never from cut-off output (agent, 2026-09-24) | Never asked (agent, 2026-09-24). The owner asked only for one common summary block at the end of every runner (2026-09-25) | about 370 lines of scripts, about 820 lines of tests (run record 176, verdict 298, wrapper 254, hardware run record 95) | Simplify. The wear gates already print what they deselected. A short count of deselected tests in the summary block is enough |
| T4 | One summary-block printer in Python that the shell runners and the JavaScript runner feed through a hand-made record format, plus its own tests in both languages | The owner's rule: every runner ends with the same summary block | The summary block was asked alone (owner, 2026-09-25). The shared printer used by three languages is agent design | printer 290 + shell 84 + JavaScript 178 lines; tests 363 + 44 lines | Simplify. Each runner prints the same few lines itself, and one test checks the wording |
| T5 | A check that each runner's own tests run first: every hardware runner runs all lower levels first, and 27 tests check this with every called program stubbed out | Containment rule (owner, 2026-09-26) | The rule was asked alone. The 420-line stub test is agent | 420 lines | Keep, but cut the stub cases down to "a lower level failed, so stop before the board is touched" |
| T6 | Tests of the coverage pipeline: the coverage runner, its HTML anchors, the JavaScript coverage folder, and its exclude list | Coverage reporting (E.5) | The coverage number never gates and no threshold is planned (agent, 2026-09-25). Testing a report that gates nothing was never asked | about 520 lines over 4 files | Simplify. Keep one smoke test that the report renders |
| T7 | Tests of the test-helper scanner itself: how it walks the folders, the regex literals and the template literals it finds | Real failure: a folder deleted while the scan was walking it | Never asked (unverified) | about 190 lines over 3 files, plus a 29-line name check | Drop the regex and template literal self-tests. Keep the deleted-folder test |
| T8 | Test that every tool answers `--help` without starting anything, and that README's command-line reference lists exactly the options that `--help` prints | Header of test_tool_help | Never asked (unverified) | 150 lines; starts every tool once | Simplify. Drop the check that README matches `--help` word for word. Keep "asking for help never starts the tool" |
| T9 | A test that the hardware test folders collect under every combination of options, run in one subprocess loop | "a fixture that needs hardware may skip, collection itself never fails" | Never asked (unverified) | 141 lines; a loop over every option combination | Simplify. Collecting once with no options is enough |

### B. Ratchets, frozen lists and checks of the checks

| # | What it does (plain words) | Why, as recorded | How it reached the owner | Cost | Recommendation |
|---|---|---|---|---|---|
| T10 | Complexity ratchets for Python and JavaScript: each lint limit must equal today's worst function exactly, so the limits can only go down. A test fails unless at least one finding sits one below each limit and none sits at it | D.10 and H.8: "sit at the measured maximum and only go down" | One line of a different decision: the owner said "8 is fine" about the maximum number of function arguments (2026-09-26). The ratchet and its tests were never asked | 294 + 36 + 32 lines; the tests fail when good code makes the worst function better | Simplify. Keep the limits in the lint config and drop both "sits exactly at the maximum" tests |
| T11 | `test_ruff_exemptions_live`: fails when an entry on the list of allowed lint exceptions no longer fires anywhere | The lint-exception list in pyproject.toml | Never asked (no actor recorded) | 158 lines; runs ruff once per entry (run time unverified) | Drop. A stale exception does no harm. If wanted, check it once when tools are updated |
| T12 | `test_mypy_any_baseline`: checks that the type-checker config sets the "no explicit Any" option and exempts no module | B.15 | The option itself was asked (owner, 2026-09-28: "do it in this audit"). The test that guards the config was never asked | 50 lines | Drop. The config file already says it, and the type checker enforces it |
| T13 | `test_ci_workflow`: 23 tests that freeze the shape of the CI file (which job waits for which, the filters, the commit pins, the shallow checkout, no hidden test result) | B.10.1; the "neither gated nor marked" rule (agent, 2026-09-10) | Never asked (agent, 2026-09-10 and later) | 428 lines | Simplify. Keep the one check the owner cares about: a red lint job must not silently skip the test jobs. Drop the rest |
| T14 | Checks on the shell scripts' style: the first lines of every script, how traps are set, quoting rules | B.4 shell conventions (agent, 2026-09-30) | Never asked (agent, 2026-09-30) | 207 lines; shellcheck already runs as its own CI job | Simplify. Rely on shellcheck. Drop the project-specific style rules |
| T15 | Version pins inside each script's header must match pyproject.toml | (agent, 2026-10-15) | Never asked (agent, 2026-10-15). It fits the owner's "pins stay pinned" | 86 lines | Keep. Cheap, and it serves the owner's pinning rule |
| T16 | One shared list of "memory error" words in a JSON file, read by every memory check in Python and JavaScript, plus two tests that check the readers agree | CLAUDE.md: every memory check matches `MemoryError` or `memory allocation failed` (that rule is the owner's) | The rule is the owner's. The shared file, the two readers and the agreement tests are agent | JSON 1 line; JavaScript reader 175 lines; tests 102 + 113 lines | Simplify. Two fixed words do not need a shared file plus agreement tests |
| T17 | The search-path layouts for the MicroPython test tiers kept in one TOML file, read by shell, Python and JavaScript, plus tests that the readers agree and that the twin never needs `tests/` on its path | Comment in micropypath.toml | Never asked (unverified) | 5-line TOML, a 38-line JavaScript reader, tests 29 + 224 lines | Simplify. Keep the "twin never needs tests/" check and drop the agreement tests |
| T18 | `test_no_variant_literals` with a "not yet cleaned" list that may only shrink | The owner: no build is special (2026-10-02) | The rule is the owner's. The shrinking list was never asked | 163 lines. The list now holds only the decision-word allow-list file | Keep the check. Drop the shrinking-list mechanism (one fixed exemption is enough) |
| T19 | Decision-word and citation checks, with allow-lists that may only shrink (341 and 20 lines) | CLAUDE.md decision-records rule (5) | A bundled decision: "the five prevention rules, answered '4. yes'" (owner, 2026-09-26). One word covered five rules | 146 + 390 lines of tests, 361 lines of allow-lists | Ask the owner. It does match the owner's current wish for honest records. But it was approved as part of a bundle, and the allow-lists are a ratchet |
| T20 | `test_persistence_write_marker_completeness`: a fixed list of the shared setup steps that may write to flash without the wear flag. Any new one fails until someone sorts it | CLAUDE.md wear rule, the sentence about "pins the prerequisite set by name" | The wear-gate rule is the owner's (2026-09-17/18). Who wrote the pinning sentence is unverified | 867 lines | Simplify. Keep the wear gate. A name list does not need 867 lines |
| T21 | `test_tests_hardware_product_copies`: guesses that a number in the hardware tests is a copy of a firmware limit when its name shares a word with a firmware field, and fails unless a `# source:` comment is added | Header of the file | Never asked (unverified) | small; guessed matches cost comments | Drop. It is a guess-based meta-check with false positives |
| T22 | `test_bench_no_task_ended_completeness`: scans every hardware test that plants a fault, and checks that it also asserts that no task ended | A real miss once (C.7.2) | Never asked (unverified) | 202 lines | Simplify. Put the assertion in the shared fault helper once, and drop the scan |
| T23 | `test_tests_hardware_conftest_constants`: holds the hardware config file's own constants against the files they come from | Header of the file | Never asked (unverified) | 343 lines | Simplify. Import the constants instead of comparing copies |

### C. CI and toolchain extras

| # | What it does (plain words) | Why, as recorded | How it reached the owner | Cost | Recommendation |
|---|---|---|---|---|---|
| T24 | The CI package download guard has two extra layers: (a) every cached package is checked again against Ubuntu's file list, and (b) a 411-line test runs the guard against two fake local mirrors, one slow and one fast | The mirror check plus the package cache: asked alone (owner, 2026-10-27: "Yes do it like you proposed"). The extra checksum: "Integrity stays with Ubuntu's signature" (agent, 2026-10-27) | The cache was asked alone. The extra checksum and the fake-mirror test were never asked | 442-line script, 154 lines of actions, 411 lines of tests | Simplify. Keep the cache the owner approved. Drop the fake-mirror test. Ask whether the extra checksum is wanted |
| T25 | Every CI job's time limit comes from a formula over measured runs (cold or warm run, plus the largest retry, plus 25 %, rounded to 5 minutes). Each limit is a Part N row with the runs behind it | B.10 (agent, 2026-09-30; agent, 2026-10-20) | Never asked (agent). The owner's rule is only that tuned values get a tag and a Part N row | 19 `ci.*` rows, plus updates whenever a run's time changes | Simplify. Use fixed generous limits with one line of reason each |
| T26 | Test-tooling values listed as tunables: 12 `runner.*` rows, 9 `tool.*`, 20 `l0`-`l4`, 5 `mutation.*`, each with a tag in the code, checked by `test_tunables_register` | The owner's register rule (2026-09-25) | The rule was asked alone for "parameters". Putting test-runner timeouts under it was agent extension | about 46 rows plus the 371-line register test | Ask the owner whether the register should cover test tooling or only the firmware |
| T27 | The mutation runner's "reduced" and "complement" modes and their operator file | E.11 says the reduced set "missed three real gaps the full set found, so every run uses the full set" (agent, 2026-11-30) | Never asked: a pilot experiment that was disproven and left in | a 2-line TOML pattern plus option handling in _mutation_run.sh (about 20 lines) | Drop. Recorded as never used |
| T28 | A check that the Unix-port binary is the right build type and up to date: it asks the binary what kind it is, compares the stored input fingerprints, and rebuilds when they differ | CLAUDE.md "Three Unix-port binaries" | The binaries themselves are the owner's (2026-09-21, 2026-09-30). The re-check-and-rebuild logic is agent | 315-line script, 470 lines of tests | Keep the re-check. Simplify the 25 tests |
| T29 | A "checkout-write guard" in test.sh: lists every file the run left in the checkout and fails the run | Comment in test.sh | Never asked (unverified) | about 40 lines; two git status calls per run | Keep. Cheap, and it supports the owner's rule against wearing out the host disk |
| T30 | Test-port lock in two languages (shell and Python, plus a JavaScript twin of the same lock contract) and a table of port ranges for every test file, each with its own tests | Real symptom when two suites ran at once (CLAUDE.md); port ranges (agent, 2026-10-19) | Never asked (no actor on the CLAUDE.md rule; agent for the port ranges) | locks 61 + 260 lines plus a shell part; tests 466 + 82; port ranges 73 + 169 | Simplify. One lock that refuses a second suite is enough. Drop the cross-language "either holder refuses the other" tests |
| T31 | Cross-browser smoke test in CI: the real site through WebKitGTK, Firefox and Edge, with a monthly installer cache | H.7 "Cross-browser coverage" | Unverified (no owner record found) | 679 + 158 + 129 lines plus probe tests, and a CI job | Ask the owner (shared with the website block) |

### D. Twin machinery beyond running the real firmware

| # | What it does (plain words) | Why, as recorded | How it reached the owner | Cost | Recommendation |
|---|---|---|---|---|---|
| T32 | 14 test-only switches on the twin start script (hold a connection slot, stall the loop, hang a shutdown step, drop a timer fire, plant a watchdog fault, pin the send buffer, and others), each printing marker lines that the test harness reads | "the runner's one instrumentation exception (owner, 2026-09-30)" | The exception is recorded as the owner's, but no quote was found. Each of the 14 switches was later added by an agent, never asked one by one | 14 switches in the 1,503-line start script, a 123-line test, and README tables | Ask the owner. List the 14 switches in plain words and keep those whose scenario can happen on a real unit |
| T33 | The C-stack depth check on the build machine: a 909-line analyser of how deep calls can nest, and a test that fails if that depth grows past a fixed number | c-stack-reboot item: "a host test fails if the chain grows past a pinned depth" | A bundle: one sentence of the c-stack-reboot review item, ticked ok on the 2026-10-02 page. The owner later changed only the hardware limit (2026-11-11, option A) | 909 + 207 lines | Ask the owner. The hardware test already measures the real peak |

### E. Tools of the current design review (temporary)

| # | What it does (plain words) | Why, as recorded | How it reached the owner | Cost | Recommendation |
|---|---|---|---|---|---|
| T34 | Feature list, per-function complexity figures, and a before/after twin comparison (`_feature_ledger.py`, `_design_metrics.py`, `_twin_differential.py`, the scenario recorder, and their tests) | "the design review's safety net" (agent, 2026-12-22) | Covered only by the plan approval (owner, 2026-12-22: "Go for the plan"), a bundle of the whole plan | 96 + 137 + 73 lines, a 99-line test, and the E.12 section | Drop when the design review closes (the closing rule removes temporary tools). Keep only the before/after comparison if the owner wants it for later redesigns |

### Kept: asked by the owner in their own words (no row)

- Hang safeguards (per-file timeout and retry, line buffering, job ordering), the `ABORT` line and the forced `sys.exit()` in microtest: CLAUDE.md standing safeguard; timeout-only retry (owner, 2026-10-20: "Simply put, do the consistent rule adaptation to tests only and only for those running into timeout.").
- Both GC stages and the `gc.threshold` CI job, and the gc site checker that enforces the one allowed exception: the memory-safety rule (owner, 2026-09-18; 2026-11-13: "it should go back in.").
- Wear gates and their flags in tests_hardware (owner, 2026-09-17/18), the console-starvation bench test behind the write flag (NOTE: "Fine if 'a gated bench test' means 'only if additional write wear is allowed by the flag'"), and the flash and chip-memory write-site test (owner, 2026-10-22).
- Crossover tests at all four levels (owner, 2026-11-13: "yes, write it that way").
- Coverage as its own CI job, using the settrace binary (owner, 2026-09-21/22).
- One summary block at the end of every runner (owner, 2026-09-25); retried passes named in it (retry-pass-flagged, a single item ticked ok).
- Mutation testing: the tool, the owner's test order, the list of proven harmless mutants (2,368 entries), and the hand-started CI job (owner, 2026-11-18; 2026-11-30: "option b fits").
- The skills and their helpers (`_preflight.sh`, `_tidy.sh`, `_run_checks.sh`, `_log_verdict.py`, `_errcount_digest.py`, `_failed_tests.py`) and their tests (owner, 2026-11-06: "write a skill ... Test that skill thoroughly").
- Local NTP responder for the twin (twin-tolerates-ntp-offline, NOTE: "A local NTP responder is built for the twin").
- Byte-identical frozen inputs and their tests (reproducible-image, NOTE: "Fine, but how to handle ... build date ..."); the build step that strips type-checking-only blocks as a text edit (ticked ok, a single item).
- Pinned tools and the check that the tool pins survive merges, stub versions pinned (NOTE: "Fine, and we need to ensure that this will be updated along with Micropython"), the CI apt cache itself (owner, 2026-10-27: "Yes do it like you proposed"), the retried `uv sync` (owner, 2026-09-26).
- Lint and type scopes over all nine folders (owner, 2026-09-10: "add all build scripts to the full CI"); mypy `disallow_any_explicit` (owner, 2026-09-28: "do it in this audit"); the comment cap and its counting rule (owner, 2026-09-14; 2026-10-21: "6: c").
- Evidence archive that keeps the newest three runs (owner, 2026-09-26, disk wear).
- Bench dead-man's switch (owner, 2026-09-26); the board's standard state and the opt-in repair flag (standard-board-state ticked ok; NOTE: "Fine, and if that happens, output a console message telling what happened and what options to repair exist.").
- Running every instrument in the twin first (twin-first-for-instruments, ticked ok, a single item) and tests under a driven clock (driven-time-and-rtc-steps, ticked ok); the virtual clock for speed (owner, 2026-12-22: "Do the speed hog virtual clock").
- Planted-fault control checks (owner, 2026-11-13: "yes, keep them. as long as they don't block anything and do real good, it's ok"). This also protects existing, working tests in general ("i would not like something removed which is good"). Every "drop" above should be weighed against it.

### Bundles seen in this area

- The 2026-10-02 review page: c-stack-reboot (T33), rest-api-frozen-at-release (the stored REST reference copy and its check; build-chain area), and website-display-details (its first sentence, about ages, which the owner rejected on 2026-12-23).
- The decision-records rules, answered "4. yes" as one of five (T19).
- The 2026-11-12 review of 62 agent decisions, answered as eleven topics "as a whole". Topics F (test setup), G (simulator-only test list, that is E.6.6) and H (real-board test design) cover this area. The owner said during it: "honestly, you are cluttering me with details i cannot understand". So any credit for a test-design choice from that review is a bundle, not an individual decision.
- The design-review plan approval, "Go for the plan" (T34).

## 8. Rules and process documents

The repository history is squashed, so each rule's origin is traced through the audit's records; "unverified" marks the ones with no record.

### 1. Rules about recording decisions (the machinery behind the false attributions)

| # | Rule, in plain words | Where | Attribution as written / what the record shows | Cost | Recommendation |
|---|---|---|---|---|---|
| R1 | Every decision sentence carries "(owner, date)" or "(agent, date)"; owner decisions quote the words and the question; compaction never changes meaning; owner questions live in one BACKLOG list in a set format; two tests fail on actorless decision words and on dead citations, with allow-lists | CLAUDE.md "Decision records"; `tests_scripts/test_decision_vocabulary.py`, `test_citations.py` | Written "(owner, 2026-09-26: the five prevention rules, answered '4. yes')". Record: the five rules are an agent proposal in the provenance report (its section 2.4); the owner's whole reply to six questions was "1. a 2. b, but in case of changes by myself take my most recent decision" and "3. a 4. yes 5. b 6. a". **Bundle.** The question-format clause ("a decision in at most 10 words, then its options each with its consequence, describing effects per device and bus") and "existing text allow-listed until rewritten" were added later by agents | Two tests of about 540 lines plus two allow-lists of about 375 lines; every doc edit must pass the vocabulary gate. The gate pays agents for stamping "(owner, date)" onto a sentence, not for asking, which is how sentences came to read as owner decisions | **Ask.** Keep rules 1-3 in two plain sentences; ask whether the vocabulary gate should stay, since it rewards tagging over asking |
| R2 | "No owner trace never means the owner did not decide" | CLAUDE.md "Decision records" (no actor on this sentence) | Record: an agent made this general reading rule out of one owner correction about the SGP40 broadcast reset (2026-09-26: "That broadcast actually IS the accepted risk and this decision I really took"). **Agent, widened from one case** | Protects every rule that has no owner trace from review: exactly the class the owner now disowns (owner, 2026-12-23: "I never decided for measurement ages. An agent did this without asking."). It also clashes with the same paragraph's "a rule an agent or a session wrote is a proposal until the owner adopts it" (owner, 2026-11-10) | **Drop** (or limit it to the SGP40 case it came from). The most recent owner word wins |
| R3 | Owner questions use a fixed form: numbered, a decision in at most 10 words, options each with its consequence, effects per device and bus | CLAUDE.md "Decision records" item (4); SPECIFICATION.md K.0 points to it | Not in the five rules as proposed; agent addition. Later owner word: "honestly, you are cluttering me with details i cannot understand" (owner, 2026-11-12). The work-routines skill already says "one question at a time, in prose ... in operational terms" | Long, technical questions; the cause of the owner's "agent slang" complaint | **Reword** CLAUDE.md to the skill's plain-words form, citing the 2026-11-12 words |
| R4 | A decision names the facts it rests on and goes back to its maker if one is false; a measurement names its condition; a budget row names its real consumers | CLAUDE.md "Decision records" (agent, 2026-11-07); SPECIFICATION.md P11 | **Agent** (2026-11-07), appended to a rule the owner had adopted, and folded into the P11 pillar text before the owner adopted "the audit's twelve pillars" (owner, 2026-12-22) | Small per item, but it widens P11 past the consolidation list the owner adopted (that list's P11 says only: primary source at the pinned version, actor and date on decisions) | **Reword** P11 to the adopted text; keep the agent clauses labelled as agent design, or ask |

### 2. Working routines that turned an audit step into a standing obligation

| # | Rule, in plain words | Where | Attribution as written / what the record shows | Cost | Recommendation |
|---|---|---|---|---|---|
| R5 | Every sync point ("pause") in any substantial work: commit, push, the full local suite at both GC stages, CI green, status note; tests first; no owner stop-points | CLAUDE.md "Workflow for substantial work" | Written "(owner, 2026-09-26: 'superseded by the workflow description recorded in this session earlier, but quite close to option a'; paraphrase ...)". The owner's own words were about the audit: "While doing the audit, allow pauses to sync up a meaningful intermediate state. Push regularly. Run the test suite, and watch CI." (owner, 2026-09-25). "Full local suite at both GC settings" was the agent's reading, answered "yes to both, GitHub is what I meant." (that answer was about Gitlab vs GitHub). Then an ambiguous one-line answer in a round of nine made it standing for all future work. **Stretch plus bundle** | The full suite twice plus a CI round at every sync point of every substantial piece of work | **Reword** to the owner's words (push regularly, run the suite, watch CI, ignore no failure); **ask** whether the two-stage full suite at every sync point should stay |
| R6 | Every external dependency (vendored code, stubs, every Python and npm tool, Node, Actions pins, every fetched source) is refreshed as one step, changelogs and diffs read, breakage fixed at every level and both GC stages, every workaround re-checked | CLAUDE.md "Platform target", third bullet | Written as a standing rule, (owner, 2026-09-30) with a quote. The owner's full message opens: "Write down one more important step for the actual implementation phase:" - a step inside the audit. **Stretch** (one audit step made standing; "both GC stages" added) | Large each time it is run; no trigger named for when | **Ask** whether this is standing or was the audit's one step; reword with the owner's opening words either way |
| R7 | On every MicroPython pin move, "and periodically otherwise", re-check every MicroPython-facing construct, every Part F fact and file:line citation, the stub release, every item ruled out earlier, every override anchor, and patch by patch whether upstream fixed the lwIP issue | CLAUDE.md "Platform target", second bullet | "(owner, 2026-10-05)" for the practice: **unverified** (no owner record of that date on this subject found); "(owner, 2026-09-26)" for "the pin moves only on the owner's call"; "(owner, 2026-09-30; owner, 2026-10-26)" for removing fixed patches, unverified | Very large per pin move; "periodically otherwise" has no trigger and invites open-ended sweeps | **Ask**; at least drop "periodically otherwise" unless the owner confirms it |
| R8 | Whenever a new file lands in `src/`, review the whole of `src/` against Part 0, the coding rules, Part K, and Part G's catalog, and rerun G.3's grep for each primitive's shape over the whole tree | CLAUDE.md "Hard rules", third bullet; SPECIFICATION.md G.3, 0.5 | No actor on the trigger itself. The owner quote attached ("Change, don't flag, if not according.", owner, 2026-09-25) was part of a request about method naming in the audit, authorised "Within the audit" by "yes to both". **Agent trigger, owner quote borrowed.** G.3 still says "flag and discuss before changing", which contradicts that owner word | A whole-tree review for every new `src/` file | **Ask** about the trigger; fix G.3 to the owner's "Change, don't flag" now (a consistency fix) |
| R9 | Closing work: temporary files persisted to their one home, crosslinked, stale-checked, removed; every opened issue closed, solved by reasoning and research; deferred items with a met trigger inside the work's scope swept in | CLAUDE.md "Closing a piece of work" | The quote ("The examples contain general project style and quality requirements ...", owner, 2026-09-26) is the owner's comment on two sets of pre-merge prompts the owner showed; the deferred-item sweep was the agent's addition when recording it. The owner narrowed it: "It comes from the original idea not to leniently accept rare errors, and lateron it pulled in everything, fixed fixes of fixes, and completely ran away. Ground this to something stable." (owner, 2026-12-22). **Stretch, now partly corrected** | "Every issue it opened is closed ... research (repos, forums, docs)" can still grow without bound | **Keep** narrowed; reword "every issue closed" to "every issue the work itself opened is closed or listed for the owner" |
| R10 | An owner question comes only after the principles are checked at every level; a cost in it carries its context (lock or bus held, load, who waits) | CLAUDE.md working agreements; SPECIFICATION.md D.8 | Owner words verbatim: "check the whole situation against our pillars, which you should already have done before even asking me" (owner, 2026-11-07), said about one FRAM/UART question. The "cost carries its context" clause and D.8's "one figure per operation ... worst-case cost ... at each level ... A cost far beyond its need is a defect" are (agent, 2026-11-07) | D.8 asks for a measured worst-case figure for every operation at every level: open-ended effort with no trigger, against the owner's restraint words | **Keep** the owner sentence; **ask** about D.8's per-operation measurement (label it agent design meanwhile) |
| R11 | Every tooling change that alters the owner's next clean-chroot run gets a line in BACKLOG's chroot entry; the owner's periodic check runs on Ubuntu noble and Debian trixie | CLAUDE.md "Build-environment verification", "Pull request workflow"; BACKLOG "Build-environment changes since ..." | (agent, 2026-11-07, condensing after the owner's '"nothing new to install" are no quotes of my words'); "periodic check, not a gate" (owner, 2026-09-18) and the two targets (owner, 2026-09-11) carry only an owner tag from their introducing commit (provenance report: tag, no words). **Agent list; targets owner-tagged only** | A running list of about 45 lines kept up per tooling change, although the recipe at the head already covers everything | **Ask** whether the running list is wanted; keep the periodic check |
| R12 | Every new module walks Part K; K.10's gate per module: the specification walked paragraph by paragraph against the code, every hardware/runtime claim rechecked at its primary source, every new test shown to fail against broken code, a fault-planting pass in a throwaway worktree, all six device TOMLs generated, the twin CI per device | SPECIFICATION.md K.10, K.11; skill `integrate-module` | Gate "(owner, 2026-09-26)": the agent's condensation of the owner's pre-merge prompt sets (stretch: prompts written for one merge, made a per-module gate). Fault planting "(owner, 2026-09-25, paraphrase)": from "yes, including the fault-planting check", an audit method. Later owner words: planted faults are "a good measure for complex measurement tests" and "not required for the straightforward tests" (owner, 2026-10-23) | Very large per addition; the fault-planting step contradicts the later owner word for simple modules | **Reword** the fault-planting step to the 2026-10-23 words; **ask** about the paragraph-by-paragraph spec walk per module |
| R13 | Each hardware tier runner first runs every lower level at both GC stages; every twin scenario gets a real-hardware counterpart, or a listed exception | tests_hardware/README.md "Running"; SPECIFICATION.md E.6 | Owner words verbatim on the ladder: "any higher level or tier requires to contain the sub levels, so I can trust that for example the flash runs contain all the twin runs, only adapted to real hardware" (owner, 2026-09-26). The detailed reading (counterpart per scenario, skip flag never "clean") was answered "1. yes 2. yes 3. yes 4. yes - and it should mostly be the case like this already" and later cited as consent for about 116 hardware test files. **Verbatim intent, bundle detail** | Large: every twin scenario owes a hardware twin | **Keep** the ladder; **ask** about the per-scenario counterpart rule (the tests block owns the files) |
| R14 | Comment rule: one header block per file, every block at most three prose lines, with a detailed counting grammar (dividers, tags, PEP 723, docstring quotes, 120-character long lines, trailing comments) gated in nine scopes | CLAUDE.md "Every file opens with exactly one header ..."; `tests_scripts/test_comment_block_cap.py` | Cap: owner tag (2026-09-14, re-confirmed 2026-09-18, every language 2026-09-26); the provenance report found it owner-quoted, "exemptions and counting are the agent's". The long-line rule first came as a review-page item ticked "ok" with no words ("at a 110-character wrap"), then "6: c" to "Count a long comment line as several?" (owner, 2026-10-21). **Cap owner, grammar agent** | About 25 lines of counting grammar in CLAUDE.md, read by every session | **Keep** the cap; move the counting grammar into the test's header or SPECIFICATION.md as agent design |

### 3. Smaller agent-made or bundled rules

| # | Rule, in plain words | Where | Attribution as written / what the record shows | Cost | Recommendation |
|---|---|---|---|---|---|
| R15 | "A case no rule covers is decided by this concept" | SPECIFICATION.md 0.1 | (agent, 2026-11-05). Contradicts CLAUDE.md's "what [the principles] leave genuinely open is flagged to the owner, never guessed" (owner, 2026-11-07) | Lets an agent settle open cases itself, the route of unasked features | **Drop** |
| R16 | Pillars P1-P6 "are the owner's" | SPECIFICATION.md 0.2 | Quote shown: "the pillars are only pillars, they may still have gaps you are invited to fill" (owner, 2026-09-26). The owner wrote the concept sentence quoted in 0.1; splitting it into six rows with their wording is agent work. **Stretch** | Small; but the rows read as the owner's text | **Reword**: "derived from the owner's concept sentence (0.1)" |
| R17 | A scoped exception to a "don't touch" rule needs the owner's authorisation each time | CLAUDE.md "Hard rules", first bullet | (agent, 2026-07-30). A rule about the owner's own authority; it guards other rules only | One paragraph read every session | **Drop** (the owner can always authorise; nothing is lost) |
| R18 | A destructive test of the bench host's network keeps a recovery timer armed for the whole risk window | CLAUDE.md "Hard rules"; SPECIFICATION.md B.13 | Written (owner, 2026-09-26). Provenance report: no owner trace, written by an agent after a bench incident (2026-09-04), confirmed in a yes/no bulk round. **Bundle** | Machinery in `env --tier bench` | **Keep** (protects access to the bench host); relabel as agent rule confirmed in a bulk round |
| R19 | uv sync retried three times in every CI job and hardware runner; "don't simplify the retry away" | CLAUDE.md "A third party's momentary outage ..." | (owner, 2026-09-26). The owner's words were about flakes: "be sure that it really was a flake we can't do anything about (e.g. verified temporary Gitlab outages)" (owner, 2026-09-25); the wrapper itself is the agent's, confirmed under "1. yes 2. yes 3. yes, all exactly like this." **Stretch** | One small script | **Keep**; attribution to the 2026-09-25 words |
| R20 | Hang backstops: per-file timeout with SIGINT then kill, retry only on timeout, line buffering, `needs:` edges with `if: !cancelled()`, a test checking every edge | CLAUDE.md "Standing backstop" | Mostly (agent, 2026-09-10); timeout-only retry verbatim: "Simply put, do the consistent rule adaptation to tests only and only for those running into timeout." (owner, 2026-10-20) | Small; `test_ci_workflow.py` guards the edges | **Keep** |
| R21 | A branch counts green only from CI on its head commit; the website CI jobs compare against the last commit whose CI passed | CLAUDE.md "Pull request workflow" | Head-commit part (agent, 2026-09-18); the web-filter base came from a review-page item ticked "ok" with no words. **Agent / bundle** | Small | **Keep** (cheap, prevents a false green) |
| R22 | Stub post-releases pinned and moved with every MicroPython bump; typecheck refuses a mismatched pin and records the installed versions | CLAUDE.md "MicroPython stubs" | "(owner, 2026-10-02, paraphrase)". Record: review-page item with the owner's note "Fine, and we need to ensure that this will be updated along with Micropython when switching to a newer release." Real owner words | Small check | **Keep**; quote the note verbatim instead of the paraphrase |
| R23 | Before any bench test, the image record is compared with the board (device, build date, lwIP set at the record's connection limit, that limit against the TOML, no tick-offset image) | tests_hardware/README.md "Verify the image" | No attribution found. **Unverified / agent** | A fixture plus a compare per session | **Ask** (tests block): keep the device and build date, ask about the rest |
| R24 | Every bench test is wrapped by an autouse log check: `/status` before and after, any new E or W entry fails unless a `provokes_log` marker lists it with a live catalog name | tests_hardware/README.md "The bench log check" | No attribution found. **Unverified / agent** | Two extra reads per test and a marker per log-provoking test | **Ask** (tests block); fits the owner's "no evidence ... silently lost" but its size was never put to the owner |
| R25 | "Twin first for instruments": every device script and hardware test runs once against the twin before entering the hardware queue, again after a change | review page item (not found in today's docs by grep) | Ticked "ok" with no words on 2026-10-02. **Bundle** | Unknown, possibly gone | **Unverified**; check whether it still lives in code (tests block) |

### 4. Rules with real owner words but added machinery

| # | Rule, in plain words | Where | Attribution as written / what the record shows | Cost | Recommendation |
|---|---|---|---|---|---|
| R26 | Tests never wear hardware without a flag: markers, default-off flags, budgets, the SCD30 extra flag AND-gated, deselect rather than skip, a test pinning the set of unmarked prerequisite writes | CLAUDE.md "No test may inflict avoidable wear ..."; tests_hardware/README.md "Persistence-write gating" | Gates (owner, 2026-09-16, standing design), host SSD (owner, 2026-09-17), owned vs reached-through (owner, 2026-09-18), "FRAM writes do not count as wear." (owner, 2026-09-26), SCD30 cap "option a" to a plain question (owner, 2026-10-21). The prerequisite-pin test is agent machinery that only guards the rule | Moderate; the pin test fails on every new prerequisite | **Keep** (owner, 2026-11-13: "yes, keep them. as long as they don't block anything and do real good, it's ok") |
| R27 | Least wear in production; every flash and SCD30-NVM write site pinned by a test | CLAUDE.md "Least wear in the production code ..." | Verbatim (owner, 2026-10-22), including "nothing you were allowed to decide without even asking". The pin test is agent machinery that serves exactly that sentence | One test | **Keep** |
| R28 | Read and save the FRAM error logs before anything clears them; every module built after `fram` logs into it, the SCD30 config logger included | CLAUDE.md "When investigating any unexpected ..."; skills | Read-first rule (agent, 2026-09-25); SCD30 logging verbatim (owner, 2026-11-13: "But I NEVER decided that FRAM logging for the sensor should go. So put it back in.") | Small per session | **Keep** |
| R29 | A consistency mismatch is changed directly with every consumer; a datasheet-proven defect is fixed with a regression test; doc drift is corrected; drift in a recorded rule goes to the owner list | CLAUDE.md "Change classes" | "Change, don't flag, if not according." (owner, 2026-09-25) and "yes, that's the line" to the defect path; both were given for the audit ("Within the audit"). Standing use is a mild stretch | Small | **Keep** |

### Solid: verbatim owner answers on that very subject

- Least wear in production: "The least wear rule is even more important for the production code than for the tests ... a completely central important rule." (owner, 2026-10-22).
- Crossover tests: "tests shall cover crossover checks for I2C and SPI, and other shared ressources. Mostly to detect incompatibilities or races or real timing issues." and "yes, write it that way" (owner, 2026-11-13).
- Keep good tests: "prefer to keep existing, working tests, i would not like something removed which is good." (owner, 2026-11-13).
- Failing test is a regression: "So if any test fails, fix the regression and do not try to work around." (owner, 2026-09-25).
- Docs hold current state: "Only facts, agreements, rules and technical explanations are desirable." (owner, 2026-09-25).
- Legacy parity means no lost function (owner, 2026-09-26, quoted in CLAUDE.md).
- Two GC stages: "The test structure which requires all tests to pass with gc threshold set to default, as well as to the agreed value as two full passes is correct and to be applied consistently allover." (owner, 2026-09-26); the boot gc.collect exception: "it should go back in." (owner, 2026-11-13).
- No firmware write without a user or API action: "never write without user / api interaction as a standing rule" (owner, 2026-09-26).
- End-of-run summary: "running test suites must result in an automated summary at the end" (owner, 2026-09-25).
- Small blocks, fresh agents: the 2026-10-20 answers quoted in CLAUDE.md (the 60-80 call figure is the agent's).
- Timeout-only retry (owner, 2026-10-20), quoted above.
- Restraint quotes in SPECIFICATION.md 0.2 (owner, 2026-10-23 to 2026-11-13).
- Pillars adopted: "yes, adopt the audit's twelve pillars" (owner, 2026-12-22); sweep narrowed (owner, 2026-12-22).
- Bench relays and reflash: "A reflash, a wear-gated run or anything outside the plan: check with me first." (owner, 2026-11-06); bench may fix the skills (owner, 2026-11-07).
- Type-stub versions move with MicroPython: the owner's note on the 2026-10-02 page (R22).

Not solid although tagged "(owner, ...)": R1, R5, R6, R7 (unverified), R11 (targets tag only), R12, R14 (grammar), R16, R18, R19.


## 9. The whole picture

Superseded by the trace (`.claude/briefs/design-review-trace.md`, its last section), except topic 1, which the
owner answered.

The owner's direction (owner, 2026-12-23): "a global point of view, looking at what the findings cause overall
together, instead of lines of code, would reduce the number of discussion items dramatically". Read together, the 114
rows come from a few root patterns. Each topic below names the pattern, what it causes across the code, what the
owner's own words already settle, and the one question left, if any. A topic's rows change only on the owner's word
on that topic; the rows themselves are not asked one by one.

### Topic 1: guarding against the project's own code (answered)

The pattern: the code defends not only against the outside world (users, network, sensors, power, load) but against
itself: a build that could be wrong, a page that could disagree with its own image, a timer pool the build could
overfill, a supervisor that could break, a version that could drift inside one image. Three recorded rules feed it:
"every call site must handle the raise" (SPECIFICATION.md F.1, an agent reading of a platform fact), "a case no rule
covers is decided by this concept" (agent, 2026-11-05) and "no owner trace never means the owner did not decide".

What it causes: F2, F3, F4 (code 22), F11, F12, F13, F14, F21, W11, B2, B9, T12, T21, T23, T33, and part of every
test that pins such a branch.

The owner's words that already apply: every input check stays (owner, 2026-12-22: "I wanted to make it way more
reslient and robust"); handling for an update while the page is open goes (owner, 2026-12-22: "drop the version check
and websiteVersion").

The question: the firmware stays robust against everything from outside, and does not guard against its own code or
build being wrong, which the build, the type checker and the tests already catch.

The owner's answer (owner, 2026-12-23): "Things which are fully covered at build time or fully covered by typing and
really cannot ever go wrong in runtime, static once flashed, thoroughly verified that the assumptions hold, really
needs no guard in the code. Failures which are unexpected, rare but possible should have a clean handling so the system
tries to heal and continue." "The outside works for sure needs
thorough guarding." and, correcting it, "The outside WORLD".

Applied, each case checked against "static once flashed" and "verified at build":

| Rows | The case | Static once flashed? | Outcome |
|---|---|---|---|
| W11 | The page re-checks its settings file | yes: generated, checked by the build, parsed back after inlining (`scripts/_stage_website.py` `_check_inlined()`), frozen into the same image as the page | the run-time check goes; the build checks stay |
| B2 | A second version number for the website | yes: one image carries page and firmware | goes; one product version |
| F2, F12, F13 | No timer left, or a timer fire lost | no: the alarm pool is shared with every other user in the image and a re-arm can fail (SPECIFICATION.md F.1); the scheduler queue overflow is shown on silicon | the handling stays; F13's seven copies become one shared form (a consistency change) |
| F3, F4 (code 22), F11 | A shutdown step, the main loop or the supervisor failing at run time | no: possible at run time (memory, flash) | the clean handling stays |
| F14, F21 | An absurd pressure after the offset; no memory while parsing a query | no: run-time data and load from outside | stays |
| B9, T33 | Build-time checks of the generator's tables; the call-depth check on the build machine | they are the build-time verification the answer relies on | stay |

### Topic 2: what the device reports about itself

The pattern: each internal step that can fail got its own reset code, state code, status field or website rendering,
on top of the error logs that already record the cause. Each one then needs a catalog row, a website row, tests and
docs.

What it causes: F1, F3, F4 (code 21), F6, F9, F10, and on the
website W4-W8 and W15. Also F7: before the first NTP sync a reading carries no timestamp, where legacy stamped it with
the unsynced clock (a 2021 date).

The owner's words that already apply: the reset reason in RAM (owner, 2026-09-26), `LastTaskEnd` (owner, 2026-09-30), HTTPDropped (owner,
2026-10-02), the FRAM error logs (owner, 2026-11-09), the readiness criteria for the SCD30 recalibration, raw
timestamps (owner, 2026-12-23).

The question: what the device reports, beyond its measurements, its settings and its error logs, and in what detail.

### Topic 3: test machinery inside the product

The pattern: test drivers were built into the firmware, the website and the generator instead of the test tiers: a UART
fault mode in dev's firmware with its own API route and website section (F23), 14 test switches on the twin's start
script (T32), a pretend device with a preview server and device picker in the website (W10, B3), made-up devices built
and booted for the generator (B4).

The owner's words that already apply: "it adds complexity to /src for testing purposes, which is strongly discouraged by the project rules"
(owner, 2026-12-22); the twin's demo mode "if the same works with real firmware (for sure), it's obsolete" (owner,
2026-11-09). These words answer the topic: the test drivers move out of the product into the test tiers, and every test
they serve keeps its goal (owner, 2026-11-13: "i would not like something removed which is good"). No question left;
the plan carries it out and reports.

### Topic 4: the device treats a browser hanging up as a fault

The pattern: when a browser drops a request, the device logs a warning and counts it as a dropped connection
(`src/asy_webserver_service.py:881-882`). The website then avoids ever dropping one: a section switch lets the old
request run to its end and makes the new section wait for it (W12), behind one request queue (W13).

What it causes: W12, part of W13, and the waits a visitor sees on every section switch; on the device, warnings and
HTTPDropped counts from ordinary browsing.

The question: whether a browser hanging up is ordinary use (no warning, not counted) or a fault worth logging.

### Topic 5: tests of the test system

The pattern: beside the product tests the owner asked for at every level, the tooling grew its own tests, ratchets
and cross-checks: tests of the test runner, of the twin suite's helpers, of the summary printer, of the CI file's
shape, of lint limits sitting exactly at their maximum, of lists that may only shrink.

What it causes: T1-T23, T25-T28, T30, T31, B8, and every agreement test between copies of one fact.

The owner's words that already apply: tests at every level, crossover tests, both GC stages, the wear gates, the hang safeguards, one
summary block per runner, mutation testing, the skills' helpers; "i would not like something removed which is good"
(owner, 2026-11-13).

The question: tests prove the product; the tooling is tested only where a broken tool would hide a product failure
(a hang, a skipped test, a wrong verdict, an unflagged wear).

### Topic 6: the standing process

The pattern: steps the owner gave for the audit became standing obligations for all later work, and the rules that
record decisions reward tagging a sentence over asking. That is how single lines of bundles came to read as the
owner's decisions.

What it causes: R1-R17 and R23-R25: the decision-word gate and its allow-lists, the fixed question format, the full
suite at both GC stages at every sync point, the standing dependency sweep, the periodic MicroPython re-check, the
whole-tree review per new file, the per-module gate.

The owner's words that already apply: the most recent owner word wins (owner, 2026-09-26), and an agent's rule is a proposal until the owner
adopts it (owner, 2026-11-10); questions in plain words (owner, 2026-11-12: "honestly, you are cluttering me with details
i cannot understand").

The question: which of the audit's working steps stay standing after the review.

### What follows without a question

- Attributions the record does not carry are corrected to what was asked and answered: the rows marked stretch,
  bundle or agent in sections 5-8, among them R2, R3, R15, R16, R18, R19, R22 and F17's wording.
- SPECIFICATION.md G.3's "flag and discuss" follows the owner's "Change, don't flag" (owner, 2026-09-25).
- A device-file key whose value is fixed or derivable goes, one source for one fact: B6, B7.
- The 37 keeps stay as they are; the review's own temporary tools go at its close (T34).
- The two unanswered owner questions of 2026-10-02 (the idle poll rate's background, where the bench keys live) are
  answered in the record as facts.
