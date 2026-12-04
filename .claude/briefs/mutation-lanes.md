# Mutation pilot: parallel lanes

Handover for the lane sessions of the mutation baseline (draft PR #113, branch
`claude/mutation-testing`). The lead session merges each lane branch back and removes this file
when the baseline closes. Owner's ruling (2026-12-01): two parallel lanes, "most of the time it's
just CPU work, that should be much more parallel than now"; a third lane for the UART pair (owner,
2026-12-02: "yes, set up the UART lane"); a fourth for `buildgen/` (owner, 2026-12-02: "are there
more independent work packages we could run? one more session would be ok"). The network lane is
done and merged. The lead lane, done with I2C and SPI, takes `asy_uart_comm` (owner, 2026-12-02:
"do as you recommended").

## Lanes

| Lane | Branch | Modules, in this order |
|---|---|---|
| lead | `claude/mutation-testing` | `asy_i2c_driver`, `asy_spi_driver`, then `asy_uart_comm` under the UART lane rules |
| network | `claude/mutation-network` | `asy_udp_socket`, `asy_dns_client`, `asy_captive_dns`, `asy_ntp_client`, `asy_webserver_service`, `asy_notification_service`, `asy_wifi_service` |
| uart | `claude/mutation-uart` | `asy_framing_codecs`, `asy_uart_driver`, `asy_uart_link_driver` |
| buildgen | `claude/mutation-buildgen` | every `buildgen/*.py` but `schema_ast` (done), largest first |
| drivers | `claude/mutation-drivers` | `asy_bmp3xx_driver`, `asy_scd30_driver`, `asy_sgp40_driver` with `voc_algorithm`, `asy_isl29125_driver`, `asy_neopixel_driver` |

A lane commits and pushes only to its own branch. It never merges, never opens a pull request,
never subscribes to PR activity and schedules no check-ins or wakeups (the owner's budget rule).
At most one subagent at a time, no parallel lanes inside a lane.

## Hard constraints (owner's words for this pilot, verbatim)

- Secrets: filter every view or grep of repo text through
  `grep -v -i -E "hotspot|passw|psk|ssid|wificonfig|credential"`; never view whole `devices/*.toml`,
  the generated modules, SPECIFICATION.md, CLAUDE.md, BACKLOG.md, README.md or
  `src/asy_wifi_service.py`; a line the filter hides is unread, never evidence of absence. Before
  each push, no added line of the diff may contain one of those words (a quoted copy of this filter
  aside); if one does, stop and ask.
- Never read `arduino/` (add `':!arduino'` to every `git grep`, `git diff` and `git log`), never edit
  `ext/` or the legacy tree, no real hardware or hardware tools. Comment blocks at most three lines;
  no review or audit IDs in repo text; product checks never weakened; the UART wire format
  untouched.
- A red in a test you did not touch: record it and rerun it once; do not fix it unless it blocks a
  verdict on the firmware or the build generator.
- Real gaps only; every survivor is a hint for a gap, not a proof. Proven harmless equivalents go on
  the allowlist. More efficient equivalent forms are listed for the owner as improvement candidates;
  the code is not changed. Keep the budget low.
- Any finding that would change production behaviour in `src/` goes to the owner as a question
  first: one at a time, plain lines, one recommendation, never the question tool.
- No model identifiers in commits or repo text. Commits carry `[skip ci]` and the attribution lines
  this session's own system reminder gives.

## Triage depth

- Network, UART and buildgen lanes: every survivor is triaged (shared modules; buildgen's output is
  every device's firmware).
- Drivers lane (leaf drivers): the class rules first, then every survivor in code that writes flash
  or the SCD30's NVM, then the rest.
- A survivor left untriaged is a leftover, counted per module in the lane report (below).

## Per module

1. Run in the background (Bash `run_in_background: true`, timeout 7200000), never with `&`:
   `timeout --signal=TERM 6000 scripts/_mutation_run.sh src/<module>.py --workers 4 > logs/mut_<module>.log 2>&1; echo "exit $?" >> logs/mut_<module>.log`.
   The harness kills a background job at 2 h, so the 6000 s cap leaves room to clean up. Resume a
   capped run with `--resume`; after a harness kill, first `git worktree remove --force` every
   `build/mutation/<module>/worker*`, `git worktree prune`, and kill orphan micropython processes.
2. Read the run's summary and `.venv/bin/python scripts/_mutation_report.py build/mutation/<module>`.
3. List survivors: `.venv/bin/python -I <scratchpad>/survivors.py <session.sqlite>` from the repo root
   (for `asy_wifi_service`, through the secrets filter).
4. For each survivor: a gap gets a test in the module's existing test file, verified by applying
   that mutant by hand and seeing the test fail, then reverting; a proven equivalent gets an exact
   allowlist entry with its proof as `reason`.
5. Check the allowlist: `.venv/bin/python <scratchpad>/check_allow.py <every session.sqlite>`
   must print no `KILLED-MATCH`.
6. Quick gates: `scripts/_run_checks.sh mpy:tests/<file>.py lint typecheck` (lint and typecheck need
   `source .venv/bin/activate`; never run lint, typecheck or `scripts/test.sh` concurrently).
7. Secrets check on the diff, commit, push to the lane branch, one commit per module.

## UART lane rules

- `src/asy_uart_comm.py` is a contract with its C peer (CLAUDE.md, SPECIFICATION.md Part J): every
  change to the UART modules' tests or code gets an entry in `UART_C_PORT_CHANGELOG.md`, a new test
  Class B ("no C impact"), in that file's own format. The wire format, accept/reject rules and
  recovery timings never change; a survivor that suggests one is an owner question.
- The UART driver and comm layer may never block the asyncio loop (CLAUDE.md); a test double for a
  poller is a bounded fake like `_StepPoller`, never a real `select.poll()`.

## Buildgen lane rules

- `buildgen/` is CPython host code tested by `tests_scripts/` under pytest: a parameter annotation
  there is evaluated at def time unless the file defers it, so the MicroPython annotation rule does
  not carry over; prove each from the file's own imports and the pinned Python.

## Allowlist rules

- One file, `scripts/mutation_allowlist.toml`. Add a lane's entries only below its own section
  header (`# ---- network lane ----`, `# ---- uart lane ----`, `# ---- buildgen lane ----` or
  `# ---- drivers lane ----`), so the
  merge stays clean.
- `matches()` uses `fnmatch.fnmatchcase` after turning `[` into `[[]`: `[` and `]` are literal, `*`
  and `?` are wildcards. Never escape anything yourself and never use a character class; write
  exact entries per operator, with `before` to pin an operand, rather than wide patterns.
- An entry must match no killed mutant. A wide pattern that also covers a killed mutant is split or
  dropped; an equivalent that cannot be singled out stays a leftover.

## Known traps

- False kills: the network tests (DNS client, `digital_twin_ntp`, `clock_jump`, EADDRINUSE in
  `bus_hazard_concurrency`) sometimes fail twice at a run's start, while 4 workers start together.
  A kill by one of them on a line no test runs is not a kill; triage that mutant as a survivor.
- Project gates on new tests: `test_decision_vocabulary` rejects actorless decision words in
  comments (reword, as "yield no buffer"); a bare literal in a tuple compare next to logged codes reads as a code
  (`test_error_catalog`, split the asserts); no `__import__` or dynamic imports; no `json.loads` in
  `tests/`; ruff UP037 (no quoted local annotations); mypy: type literal dicts explicitly.
- MicroPython facts used in proofs: annotations and `if TYPE_CHECKING:` blocks never run; small ints
  and interned strings are one object, so `==` and `is` agree on them; `asyncio.sleep_ms` clamps a
  negative wait to 0.
- Known environment reds (rerun gave the same): `test_live_twin_ceiling_parser` (needs Node 26) and
  `test_setup_cross_browser_toolchain_sh` (browsers preinstalled).
- Set the tree up with the `tree-care` skill first; run and read checks with `work-routines`.

## Lane report

At the lane's end: the full checks (`lint typecheck unit unit-gc`, venv active), then
`.claude/briefs/mutation-lanes-<lane>-report.md` on the lane branch with, per module: mutants run
(skipped), test-file time, wall time, survivors, gaps closed, equivalents allowlisted, leftovers
with a one-line reason each; the improvement candidates; every red and its rerun; and every owner
word the lane received, verbatim with its `date -u` time and the question it answered. Push, then
stop and say in one line that the lane is done. The lead merges it, carries the rows into the PR
body and the leftovers into BACKLOG.md, and records the owner words.

## Helpers

Write these two into your scratchpad (Python outside the lint scopes is not committed) and run
them from the repo root.

`survivors.py`:

```python
# Lists each survivor's matching fields.
import sys
from pathlib import Path
sys.path.insert(0, ".")
from scripts import _mutation_allowlist as al
from cosmic_ray.work_db import use_db
with use_db(sys.argv[1]) as db:
    res = {r[0]: r[1] for r in db.results}
    for item in db.work_items:
        r = res.get(item.job_id)
        if r is None or "SURVIVED" not in str(r.test_outcome):
            continue
        m = item.mutations[0]
        f = al.describe(Path(m.module_path), m.operator_name, dict(m.operator_args), m.occurrence, m.start_pos, m.definition_name)
        print(f["function"], "|", f["operator"].split("/")[-1], "|", f["original"], "=>", f["mutated"], "| before:", f["before"])
```

`check_allow.py`:

```python
# For each session db: which allowlist entry matches each run mutant, by outcome.
import sys, collections
from pathlib import Path
sys.path.insert(0, ".")
from scripts import _mutation_allowlist as al
from cosmic_ray.work_db import use_db
entries = al.load(Path("scripts/mutation_allowlist.toml"))
for session in sys.argv[1:]:
    with use_db(session) as db:
        res = {r[0]: r[1] for r in db.results}
        c = collections.Counter()
        for item in db.work_items:
            r = res.get(item.job_id)
            if r is None or str(r.worker_outcome).endswith("SKIPPED"):
                continue
            m = item.mutations[0]
            f = al.describe(Path(m.module_path), m.operator_name, dict(m.operator_args), m.occurrence, m.start_pos, m.definition_name)
            hit = next((e for e in entries if al.matches(e, f)), None)
            if hit:
                c[str(r.test_outcome)] += 1
                if "SURVIVED" not in str(r.test_outcome):
                    print("KILLED-MATCH", f["original"], "->", f["mutated"], "|", hit["reason"][:40])
        print(session, dict(c))
```
