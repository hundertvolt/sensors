#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""The feature ledger: every externally visible behaviour, one sorted line each, read from the build chain's machine-readable
outputs and the firmware's tagged constants, so a design change that drops or alters one shows as a line diff.

Usage: python3 scripts/_feature_ledger.py [OUT]; run scripts/_generate_sensortask_modules.py and the website build first."""

import ast
import hashlib
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GEN = REPO / "build" / "generated_src"
_SECRET = re.compile("hotspot|passw|psk|ssid|wificonfig|credential", re.IGNORECASE)


def _flatten(prefix: str, value: object, out: "list[str]") -> None:
    # A JSON tree as path=value lines; a list of keyed objects is indexed by its "key" so reordering alone is no diff.
    if isinstance(value, dict):
        for k in sorted(value):
            _flatten(f"{prefix}.{k}", value[k], out)
    elif isinstance(value, list) and value and all(isinstance(v, dict) and "key" in v for v in value):
        for v in value:
            _flatten(f"{prefix}[{v['key']}]", {k: x for k, x in v.items() if k != "key"}, out)
    elif isinstance(value, list) and value and all(isinstance(v, dict) and "method" in v and "path" in v for v in value):
        for v in value:
            _flatten(f"{prefix}[{v['method']} {v['path']}]", {k: x for k, x in v.items() if k not in ("method", "path")}, out)
    elif isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
        for i, v in enumerate(value):
            _flatten(f"{prefix}[{i}]", v, out)
    else:
        out.append(f"{prefix} = {json.dumps(value, sort_keys=True, ensure_ascii=False)}")


def _devices() -> "list[str]":
    return sorted(p.stem for p in (REPO / "devices").glob("*.toml"))


def _module_consts(path: Path, pattern: str) -> "list[str]":
    # Module-level NAME = const(literal) bindings whose name matches pattern, as name = value.
    out: list[str] = []
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and re.fullmatch(pattern, node.targets[0].id):
            value = node.value
            if isinstance(value, ast.Call) and getattr(value.func, "id", "") == "const" and value.args:
                value = value.args[0]
            try:
                out.append(f"{node.targets[0].id} = {ast.literal_eval(value)!r}")
            except ValueError:
                out.append(f"{node.targets[0].id} = <{ast.unparse(value)}>")
    return out


def ledger() -> "list[str]":
    lines: list[str] = []
    for dev in _devices():
        for kind, name in (("api", f"api/{dev}.json"), ("web", f"definitions/{dev}.json"), ("boot", f"sensortask_{dev}_expected.json"), ("wiring", f"sensortask_{dev}_wiring_plan.json")):
            out: list[str] = []
            _flatten("", json.loads((GEN / name).read_text(encoding="utf-8")), out)
            lines.extend(f"{dev} {kind} {line}" for line in out if not line.startswith((".websiteVersion", ".schemaVersion")))
    catalog: list[str] = []
    _flatten("", json.loads((REPO / "buildgen" / "error_catalog.json").read_text(encoding="utf-8")), catalog)
    lines.extend(f"* errors {line}" for line in catalog)
    for path in sorted([*REPO.glob("src/*.py"), *REPO.glob("js/**/*.js")]):
        lines.extend(f"* tunable {m.group(1)} = {m.group(2)}" for m in re.finditer(r"@tunable\s+(\S+)\s*=\s*(\S+)", path.read_text(encoding="utf-8")))
    lines.extend(f"* system {c}" for c in _module_consts(REPO / "src" / "asy_system_service.py", r"_?RR_\w+|BOOT_\w+|_PHASE_\w+"))
    lines.extend(f"* uart-wire {c}" for c in _module_consts(REPO / "src" / "asy_uart_comm.py", r"_?(CMD|MSG|HEADER|ROLE|ACK)\w*"))
    lines.extend(f"* fram-layout {c}" for c in _module_consts(REPO / "src" / "asy_fram_manager.py", r"_(STATUS|NUM|ADDR|TS)\w*"))
    # Lines the secrets filter hides are never written out: each device's count and digest still show a change.
    kept = sorted(set(lines))
    hidden: dict[str, list[str]] = {}
    for line in kept:
        if _SECRET.search(line):
            hidden.setdefault(line.split(" ", 1)[0], []).append(line)
    out = [line for line in kept if not _SECRET.search(line)]
    out.extend(f"{dev} withheld {len(v)} lines sha256={hashlib.sha256(chr(10).join(v).encode()).hexdigest()[:16]}" for dev, v in sorted(hidden.items()))
    return sorted(out)


def main() -> int:
    text = "\n".join(ledger()) + "\n"
    if len(sys.argv) > 1:
        Path(sys.argv[1]).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
