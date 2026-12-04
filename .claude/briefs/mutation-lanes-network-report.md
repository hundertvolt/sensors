# Mutation lanes: network lane report

Branch `claude/mutation-network`. Seven modules, each triaged and pushed in its own commit; every new
test hand-verified against the mutants it closes, every allowlist entry checked to match no killed
mutant (except the confirmed false kills noted). No `src/` file changed.

## Full checks

`scripts/_run_checks.sh lint typecheck unit unit-gc` (venv active):

- lint PASS, typecheck PASS, unit-gc PASS (files 121 passed; tests 5335 passed; L2 scenarios for
  grkizi, arzi, wozi, dev all PASS).
- unit FAIL on the first run: 17 `tests_scripts/` reds. 16 are `test_setup_cross_browser_toolchain_sh`
  (the known environment red: browsers preinstalled). 1 was this lane's own:
  `test_code_conventions::test_every_python_scope_follows_d15`, the `_SetupSocket` fake in
  `tests/test_asy_udp_socket.py` out of D.15 member order; fixed by reordering its methods (no
  meaning change), then the convention file passed 26/26. Unit rerun: tests 5335 passed, 0 failed;
  `tests_scripts/` 6593 passed, 16 failed, all 16 the known cross-browser red.

## Per module

| Module | Mutants run (skipped) | Test-file time | Wall | Survivors | Gaps closed | Equivalents allowlisted | Leftovers |
|---|---|---|---|---|---|---|---|
| asy_udp_socket | 162 final run (94); run 1 132 (55) | 7.12 h | 6000 s cap + 417 s | 43 (run 1), 1 (final) | 9 tests | 17 entries | 0 |
| asy_dns_client | 714 (55) | 2.69 h | 2757 s | 113 | 63 survivors, 12 tests | 50 survivors, 51 entries | 0 |
| asy_captive_dns | 268 (11) | 1.08 h | 1095 s | 28 | 18 survivors, 5 tests | 5 entries | 5 |
| asy_ntp_client | 933 (194) | 8.46 h | 6000 s cap + about 35 min | 60 | 23 survivors, 7 tests | 35 survivors, 40 entries | 2 |
| asy_webserver_service | 803 (33) | 8.87 h | 6000 s cap + about 40 min | 107 | 47 survivors, 13 tests | 59 survivors, 24 entries | 0 |
| asy_notification_service | 434 (44) | 3.02 h | 3018 s | 27 | 11 survivors, 3 tests | 16 entries | 0 |
| asy_wifi_service | 1207 (179) | 13.45 h | 6000 s cap + 6000 s cap + 507 s | 119 | 29 survivors, 14 tests | 31 survivors, 31 entries (2 more by existing entries) | 57 |

False kills (killed only by a flaky twin file, passing by hand, kept allowlisted): udp 1 (sendto
default, by `test_asy_dns_client`), dns 1 (rdlength `|` to `+`), ntp 1 (`tm[6] ^ 1`), webserver 7
(annotation and alias mutants, twin files at positions 31 to 40), notification 2 (length checks, by
`test_digital_twin_ntp`), wifi 0.

## Leftovers

asy_captive_dns (5):
- `* 15`, `/ 15`, `** 15`, `<< 15` in place of `& 15` on the opcode: they differ only on a datagram
  with QR set, which the code answers by reading the opcode alone; that reply is not pinned.
- `(addr_int & netmask_int) is network`: agrees on the 64-bit Unix port (tagged ints), but on rp2 an
  address above 2**30 is boxed, so `is` would refuse every client; not testable on the host.

asy_ntp_client (2):
- DNSFallback min -1 and max 48: firmware-equivalent (a length is never negative; no valid list of at
  most three IPv4 addresses exceeds 47 characters), but buildgen copies the bounds into the website's
  length hint, which no `src/` test sees.

asy_wifi_service (57), triaged only through the secrets filter:
- 37 on lines the filter hides, unread (line: operator): 66 NumberReplacer; 77 NumberReplacer;
  290 Eq_GtE, Eq_Is; 345 Eq_Is, Eq_LtE; 357 NotEq_Gt, NotEq_IsNot, NotEq_Lt, OrWithAnd x2; 359
  FalseWithTrue; 412 Eq_Is; 468 Eq_Is; 469 NotEq_Gt, NotEq_IsNot, NotEq_Lt; 508 Eq_Is; 559
  Gt_NotEq; 611 Eq_Is, Eq_LtE; 672 Eq_GtE, Eq_Is; 675 Sub_RShift, Lt_IsNot, Lt_NotEq; 711 Eq_GtE,
  Eq_Is; 720 Eq_GtE, Eq_Is; 764 NotEq_IsNot, NotEq_Lt; 821 Eq_Is; 948 Eq_Is; 962 Eq_Is,
  NotEq_IsNot, NotEq_Lt.
- 111 (`_radio_value_ok`), `field[4]`, `is field[5]`, `or` to `and` x2: the proof needs the fifth
  schema, defined on a hidden line (its special value and whether its bounds are mixed).
- 129 and 130 `schema[-1]` (`_with_default`): equivalent only if every schema passed holds one
  field; the one caller is on a hidden line.
- 227 `max_module_error` default 6: whether every build passes its own value is on a hidden line of
  the generated constructor call.
- 341 `!=` to `<`, `>`, `is not` (`_attempt_sta_connect`): the config read it checks is on a hidden
  line.
- 375 and 656 `!=` to `is not` (`_cfg_overlay`, `_radio_values`): equivalent only if every default
  passes the radio check; one schema is hidden.
- 414, 531, 589, 731 (`<`/`>=` against `_PHASE_SILENT`) and 754 (`<=` against
  `_PHASE_STA_ESTABLISHED`): the proof needs the phase constant on a hidden line.
- 763 `retry_due = True` (`_run_sta_mode`): its effect depends on the hidden line after it.
- 797 `mode >= network.AP_IF`: one of the mode-switch callers is on a hidden line.
- 853 `restart(1)` in `_uptime_loop`'s deactivated arm: proven equivalent (deactivation is terminal
  and keeps `_wifi_connected` False, so the uptime is never read), but its line text is shared with
  two killed sites in the same function, so no exact entry exists.

## Improvement candidates (code unchanged)

- asy_dns_client: `test_build_query_size_matches_exactly_no_reliance_on_slice_autogrow` cannot see
  what its name claims (slice assignment grows to the same final length); the new allocation test
  does.
- asy_ntp_client: the RTC weekday `tm[6] + 1` is never read by rp2's setter (could pass 0);
  `cettime`'s `int(5 * year / 4 + k)` has the all-integer form `5 * year // 4 + k`; LastSyncAge
  stored at success is never read (could store None).
- asy_notification_service: `set_override_led`'s `max(secs, 0)` repeats `TickSeconds.restart()`'s
  own clamp.

## Reds and reruns

- `tests_scripts/test_setup_cross_browser_toolchain_sh.py` (16 tests): known environment red,
  browsers preinstalled; same in the rerun.
- `tests_scripts/test_code_conventions.py::test_every_python_scope_follows_d15`: this lane's own,
  fixed (above); passes in the rerun.
- Mutation-run flakies (failed, then passed their rerun inside the runner; none touched): mostly
  `test_digital_twin_clock_jump.py`, also `test_digital_twin_bus_hazard_concurrency.py`,
  `test_digital_twin_sensortask_integration.py`, `test_digital_twin_loop_end.py`,
  `test_digital_twin_ntp.py`, `test_asy_dns_client.py`, `test_asy_ntp_client.py`,
  `test_asy_captive_dns.py`, `test_asy_webserver_connections.py`.

## Owner words

None: no owner question arose in this lane.
