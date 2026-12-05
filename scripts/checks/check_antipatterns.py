"""Static AST checks for recurring anti-patterns across Python and TypeScript production code.

Enforces two high-regression rules:
1. Python `swallowed-broad-exception`: bare `except: pass` or `except Exception: pass` / `except BaseException: pass`
   that silently discards failures instead of catching specific boundary exceptions or logging/raising.
2. TypeScript `unshallowed-store-selector`: `useStore` / `use*Store` selectors returning a fresh array/object literal
   or `.map()` / `.filter()` / `.flatMap()` / `.slice()` / `.concat()` without `useShallow` or a shallow equality fn,
   which causes React #185 infinite re-render loops.
"""

from __future__ import annotations

import argparse
import ast
import json
import subprocess
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY_ROOTS = ("host", "contracts", "sdk/talyx_sdk", "modules", "kernel", "vocabulary", "examples")
BROAD_NAMES = {"Exception", "BaseException"}


def _is_broad_exception_type(exc_type: ast.expr | None) -> bool:
    if exc_type is None:
        return True
    if isinstance(exc_type, ast.Name):
        return exc_type.id in BROAD_NAMES
    if isinstance(exc_type, ast.Attribute):
        return exc_type.attr in BROAD_NAMES
    if isinstance(exc_type, ast.Tuple):
        return any(_is_broad_exception_type(elt) for elt in exc_type.elts)
    return False


def _is_noop_body(body: list[ast.stmt]) -> bool:
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
        return True
    return False


def scan_python_source(source: str, filename: str = "<string>") -> list[dict]:
    tree = ast.parse(source, filename=filename)
    violations: list[dict] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and _is_broad_exception_type(node.type) and _is_noop_body(node.body):
            label = "bare except" if node.type is None else ast.unparse(node.type)
            violations.append(
                {
                    "rule": "swallowed-broad-exception",
                    "line": node.lineno,
                    "detail": f"`except {label}: pass` silently swallows errors" if node.type else "`except: pass` silently swallows errors",
                }
            )
    return sorted(violations, key=lambda item: item["line"])


def python_violations(root: Path) -> dict:
    files = sorted(
        p
        for area in PY_ROOTS
        if (root / area).exists()
        for p in (root / area).rglob("*.py")
        if not {"__pycache__", "tests", "node_modules", "runtime"}.intersection(p.relative_to(root).parts)
        and not p.name.startswith("test_")
    )
    violations: list[dict] = []
    for file in files:
        rel = file.relative_to(root).as_posix()
        for item in scan_python_source(file.read_text(encoding="utf-8-sig"), filename=rel):
            violations.append({"source": rel, **item})
    return {"files": len(files), "violations": violations}


def check(root: Path = ROOT, *, include_ts: bool = True) -> dict:
    py = python_violations(root)
    ts = {"files": 0, "violations": []}
    if include_ts:
        output = subprocess.run(
            ["node", str(ROOT / "scripts/checks/ts_antipatterns.mjs"), str(root)],
            check=True,
            capture_output=True,
            encoding="utf-8",
        )
        ts = json.loads(output.stdout)
    violations = py["violations"] + ts["violations"]
    return {
        "version": 1,
        "pythonFiles": py["files"],
        "typescriptFiles": ts["files"],
        "counts": dict(sorted(Counter(v["rule"] for v in violations).items())),
        "total": len(violations),
        "violations": violations,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_args()
    report = check(args.root.resolve())
    for item in report["violations"]:
        print(f"[{item['rule']}] {item['source']}:{item['line']}: {item['detail']}")
    print(
        json.dumps(
            {k: report[k] for k in ("pythonFiles", "typescriptFiles", "counts", "total")},
            ensure_ascii=False,
        )
    )
    if args.strict and report["total"] > 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
