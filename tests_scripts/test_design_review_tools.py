"""The design review's two measuring tools, run as a session runs them: _design_metrics.py's per-function figures on a
known function, and _feature_ledger.py's lines over a planted tree: keyed lists, routes, tunables, constants, and the
secrets filter that withholds a matching line, keeping its count and digest."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS = REPO_ROOT / "scripts"
# The filter's first word, read from the ledger's own pattern so no test line spells it.
_WORD = re.search(r'_SECRET = re\.compile\("(\w+)', (_SCRIPTS / "_feature_ledger.py").read_text(encoding="utf-8")).group(1)  # type: ignore[union-attr]
_FUNCTION = """
def f(a, b):
    if a and b:
        for x in a:
            if x:
                break
    elif b:
        return 1
    else:
        return 2
    return 0
"""


def _run(script: Path, *args: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True, timeout=120, check=False)


def test_metrics_measure_a_known_function(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(_FUNCTION, encoding="utf-8")
    result = _run(_SCRIPTS / "_design_metrics.py", "--json", str(tmp_path))
    assert result.returncode == 0, result.stderr
    (row,) = json.loads(result.stdout)
    # if(1) + and(1) + for(2) + nested if(3) + break(1) + elif(1) + else(1); McCabe: 1 + if, and, for, if, elif
    assert (row["fn"], row["lines"], row["cog"], row["cc"], row["nest"]) == ("f", 10, 10, 6, 3)


def test_metrics_summary_counts_and_ranks(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(_FUNCTION + "\ndef g():\n    return 0\n", encoding="utf-8")
    result = _run(_SCRIPTS / "_design_metrics.py", str(tmp_path))
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == "functions 2; cyclomatic >= 15: 0; cognitive >= 25: 0; over 80 lines: 0"
    assert lines[2].endswith("m.py:f")


def _planted_repo(root: Path) -> Path:
    (root / "scripts").mkdir()
    shutil.copy(_SCRIPTS / "_feature_ledger.py", root / "scripts")
    (root / "devices").mkdir()
    (root / "devices" / "d1.toml").write_text("", encoding="utf-8")
    gen = root / "build" / "generated_src"
    (gen / "api").mkdir(parents=True)
    (gen / "definitions").mkdir()
    api = {"routes": [{"method": "GET", "path": "/b", "groups": [{"key": "G", "fields": [{"key": "F", "kind": "readonly"}]}]}, {"method": "PUT", "path": "/a"}]}
    (gen / "api" / "d1.json").write_text(json.dumps(api), encoding="utf-8")
    (gen / "definitions" / "d1.json").write_text(json.dumps({"schemaVersion": 3, "sections": [{"key": "net", "label": f"a {_WORD} field"}]}), encoding="utf-8")
    (gen / "sensortask_d1_expected.json").write_text(json.dumps({"fram_wired": ["x"]}), encoding="utf-8")
    (gen / "sensortask_d1_wiring_plan.json").write_text(json.dumps({"uart": None}), encoding="utf-8")
    (root / "buildgen").mkdir()
    (root / "buildgen" / "error_catalog.json").write_text(json.dumps({"codes": {"E": {"1": "streak"}}}), encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "asy_system_service.py").write_text("_RR_REBOOT = const(3)\nBOOT_DONE = const(6)\n_OTHER = const(1)\n", encoding="utf-8")
    (root / "src" / "asy_uart_comm.py").write_text("_HEADER_LEN = const(5)\n# @tunable uart.timeout_ms = 200\n", encoding="utf-8")
    (root / "src" / "asy_fram_manager.py").write_text("_STATUS_IDLE = const(0xA5)\n", encoding="utf-8")
    return root / "scripts" / "_feature_ledger.py"


def test_ledger_lines_over_a_planted_tree(tmp_path: Path) -> None:
    result = _run(_planted_repo(tmp_path))
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines == sorted(lines)
    for expected in (
        'd1 api .routes[GET /b].groups[G].fields[F].kind = "readonly"',
        '* errors .codes.E.1 = "streak"',
        'd1 boot .fram_wired = ["x"]',
        "d1 wiring .uart = null",
        "* tunable uart.timeout_ms = 200",
        "* system _RR_REBOOT = 3",
        "* system BOOT_DONE = 6",
        "* uart-wire _HEADER_LEN = 5",
        "* fram-layout _STATUS_IDLE = 165",
    ):
        assert expected in lines, expected
    assert not any("_OTHER" in line or "schemaVersion" in line for line in lines)


def test_ledger_withholds_secret_lines_keeping_count_and_digest(tmp_path: Path) -> None:
    result = _run(_planted_repo(tmp_path))
    assert result.returncode == 0, result.stderr
    assert _WORD not in result.stdout
    (withheld,) = [line for line in result.stdout.splitlines() if " withheld " in line]
    assert withheld.startswith("d1 withheld 1 lines sha256=")
