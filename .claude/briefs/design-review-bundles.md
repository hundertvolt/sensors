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
| F8 | SCD30 "ready for forced recalibration" status (`FRCState` 0-4, `FRCWait`). It comes with three new saved user settings: `FRCNoise` 20 ppm, `FRCRate` 10 ppm/min and `FRCWindow` 60 s, plus a temperature-drift test. | none (legacy SCD30 has `ForceCalRef` only) | The owner set the four readiness criteria. The three settings are one line of `scd30-calibration-readiness`, ticked ok. They are marked "provisional until measured on the bench (agent, 2026-09-29; owner-reviewed, 2026-10-02)" and were never measured. The temperature criterion (`FRCNoise / 2.5` °C) appears only in SPEC M.2 | readiness logic in asy_scd30_driver.py (FRC mentioned 136 times between lines 7-698, roughly 150-200 lines), plus three schema fields and website rows | Simplify. Keep the readiness code the owner asked for. Make the three tuning values fixed constants, not user settings, unless the owner wants them settable |
| F9 | `CalLight` (ISL29125 light suitability) has a fourth code, 0 "not applicable now (fixed range or range changing)". | none | One line of `state-code-values`, ticked ok, which says itself: "The fourth CalLight code is the planning's addition." | a few lines plus catalog and website rows | Ask the owner. It is small, but it is an explicitly agent-added code |
| F10 | `VOCState` 0-3 (blackout, learning, settled, restored from backup). | none (legacy shows backup and restore timestamps only, sensortask-wozi.py:470-482) | Ticked ok in `state-code-values`. It cites two earlier owner questions whose wording was not traced | ~20 lines in asy_sgp40_driver.py plus a catalog row | Keep if those two show the owner asked; otherwise ask |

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

