#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Per-function design metrics over Python source folders: lines, cyclomatic complexity, cognitive complexity (the
SonarSource rules, approximated on the AST) and the deepest nesting, as JSON, or as a summary with the top functions.

Usage: python3 scripts/_design_metrics.py [--json] DIR...; the design review compares a run against its baseline."""

import argparse
import ast
import json
import sys
from pathlib import Path

_NESTING = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.ExceptHandler, ast.Match, ast.IfExp)
_LOOPS = (ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp, ast.Match)
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
_TOP = 25
_CC_HIGH = 15
_COG_HIGH = 25
_LONG_LINES = 80


def cyclomatic(fn: "ast.FunctionDef | ast.AsyncFunctionDef") -> int:
    # McCabe: one plus each decision point; a boolean chain counts each extra operand.
    count = 1
    for node in ast.walk(fn):
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.IfExp, ast.ExceptHandler, ast.comprehension, ast.match_case)):
            count += 1
        elif isinstance(node, ast.BoolOp):
            count += len(node.values) - 1
    return count


def _bool_ops(node: ast.AST) -> int:
    return sum(isinstance(n, ast.BoolOp) for n in ast.walk(node))


class _Cognitive:
    # Increments for each break in linear flow, plus the nesting depth for a nested one; elif and else add one flat.
    def __init__(self) -> None:
        self.total = 0

    def body(self, stmts: "list[ast.stmt]", depth: int) -> None:
        for stmt in stmts:
            self.node(stmt, depth)

    def chain(self, node: ast.If, depth: int) -> None:
        self.total += 1 + _bool_ops(node.test)
        self.body(node.body, depth + 1)
        self.rest(node.orelse, depth)

    def node(self, node: ast.AST, depth: int) -> None:
        if isinstance(node, ast.If):
            self.total += 1 + depth + _bool_ops(node.test)
            self.body(node.body, depth + 1)
            self.rest(node.orelse, depth)
            return
        if isinstance(node, (*_FUNCS, ast.Lambda)):
            for child in ast.iter_child_nodes(node):
                self.node(child, depth + 1)
            return
        if isinstance(node, _LOOPS):
            self.total += 1 + depth
            for child in ast.iter_child_nodes(node):
                self.node(child, depth + 1)
            return
        if isinstance(node, (ast.Break, ast.Continue, ast.BoolOp)):
            self.total += 1
        for child in ast.iter_child_nodes(node):
            self.node(child, depth)

    def rest(self, orelse: "list[ast.stmt]", depth: int) -> None:
        if len(orelse) == 1 and isinstance(orelse[0], ast.If):
            self.chain(orelse[0], depth)
        elif orelse:
            self.total += 1
            self.body(orelse, depth + 1)


def cognitive(fn: "ast.FunctionDef | ast.AsyncFunctionDef") -> int:
    counter = _Cognitive()
    counter.body(fn.body, 0)
    return counter.total


def nesting(fn: "ast.FunctionDef | ast.AsyncFunctionDef") -> int:
    # The deepest chain of control blocks inside the function, nested definitions excluded.
    def walk(node: ast.AST, depth: int) -> int:
        best = depth
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _FUNCS):
                continue
            best = max(best, walk(child, depth + 1 if isinstance(child, _NESTING) else depth))
        return best

    return walk(fn, 0)


def measure(folders: "list[Path]") -> "list[dict[str, str | int]]":
    rows: list[dict[str, str | int]] = []
    for folder in folders:
        for path in sorted(folder.glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, _FUNCS):
                    end = node.end_lineno if node.end_lineno is not None else node.lineno
                    rows.append({"file": str(path), "fn": node.name, "line": node.lineno, "lines": end - node.lineno + 1, "cc": cyclomatic(node), "cog": cognitive(node), "nest": nesting(node)})
    return rows


def summary(rows: "list[dict[str, str | int]]") -> str:
    def num(row: "dict[str, str | int]", key: str) -> int:
        value = row[key]
        return value if isinstance(value, int) else 0

    head = (
        f"functions {len(rows)}; cyclomatic >= {_CC_HIGH}: {sum(num(r, 'cc') >= _CC_HIGH for r in rows)}; "
        f"cognitive >= {_COG_HIGH}: {sum(num(r, 'cog') >= _COG_HIGH for r in rows)}; over {_LONG_LINES} lines: {sum(num(r, 'lines') > _LONG_LINES for r in rows)}"
    )
    top = sorted(rows, key=lambda r: -num(r, "cog"))[:_TOP]
    return "\n".join([head, "cog cc nest lines function", *(f"{r['cog']} {r['cc']} {r['nest']} {r['lines']} {r['file']}:{r['fn']}" for r in top)]) + "\n"


def main(argv: "list[str]") -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="every function as JSON instead of the summary")
    parser.add_argument("folders", nargs="+", type=Path)
    args = parser.parse_args(argv)
    rows = measure(args.folders)
    sys.stdout.write(json.dumps(rows, indent=0) + "\n" if args.json else summary(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
