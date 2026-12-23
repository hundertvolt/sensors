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
