"""Verify tests under `tests/` stay self-contained for the public repository.

Catches two recurring failure classes in <0.5s during local development instead of 7+ minutes into a public release:
1. Importing unavailable release-only `scripts.release` modules from `tests/`.
2. Referencing restricted internal recordings listed in `tests/fixtures/restricted_recordings.json` from any
   test file outside the legacy internal-only set.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CONFIG_REL = Path("tests") / "fixtures" / "restricted_recordings.json"


def _load_config(root: Path) -> dict[str, Any]:
    path = root / CONFIG_REL
    if not path.is_file():
        path = ROOT / CONFIG_REL
    return json.loads(path.read_text(encoding="utf-8"))


def _restricted_stems(root: Path, cfg: dict[str, Any]) -> dict[str, set[str]]:
    recorded_dir = root / str(cfg["recordedDir"])
    stems: dict[str, set[str]] = {
        src: set(names) for src, names in (cfg.get("knownStems") or {}).items()
    }
    for src in cfg.get("restrictedSources") or ():
        folder = recorded_dir / str(src)
        stems.setdefault(str(src), set())
        if folder.is_dir():
            stems[str(src)] |= {p.stem for p in folder.glob("*.json")}
    return stems


def scan_file(
    path: Path,
    root: Path,
    restricted: dict[str, set[str]],
    exempt_files: frozenset[str],
) -> list[str]:
    rel = path.relative_to(root).as_posix()
    text = path.read_text(encoding="utf-8-sig", errors="ignore")
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError as exc:
        return [f"{rel}:{exc.lineno}: syntax error: {exc.msg}"]

    issues: list[str] = []
    allow_restricted = rel in exempt_files

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "scripts.release" or alias.name.startswith("scripts.release."):
                    issues.append(f"{rel}:{node.lineno}: imports unavailable release module `{alias.name}`")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "scripts.release" or mod.startswith("scripts.release.") or (
                mod == "scripts" and any(a.name == "release" for a in node.names)
            ):
                issues.append(f"{rel}:{node.lineno}: imports unavailable release module `{mod}`")

        if allow_restricted:
            continue

        if (
            isinstance(node, ast.Tuple)
            and len(node.elts) == 2
            and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts)
        ):
            src, name = node.elts[0].value, node.elts[1].value
            if src in restricted and name in restricted[src]:
                issues.append(f"{rel}:{node.lineno}: uses restricted internal recording ({src!r}, {name!r}); use inline synthetic fixtures")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "recorded"
            and len(node.args) >= 2
            and all(isinstance(a, ast.Constant) and isinstance(a.value, str) for a in node.args[:2])
        ):
            src, name = node.args[0].value, node.args[1].value
            if src in restricted and name in restricted[src]:
                issues.append(f"{rel}:{node.lineno}: calls recorded({src!r}, {name!r}); use inline synthetic fixtures")

    return issues


def scan_repo(root: Path = ROOT, files: list[Path] | None = None) -> list[str]:
    cfg = _load_config(root)
    restricted = _restricted_stems(root, cfg)
    exempt_files = frozenset(cfg.get("legacyExemptFiles") or ())
    targets = files if files is not None else sorted((root / "tests").rglob("*.py"))
    issues: list[str] = []
    for path in targets:
        if path.is_file() and "__pycache__" not in path.parts:
            issues.extend(scan_file(path, root, restricted, exempt_files))
    return issues


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true", help="Exit 1 when any violation is found")
    parser.add_argument("paths", nargs="*", help="Optional test file paths to check")
    args = parser.parse_args()
    targets = [Path(p).resolve() for p in args.paths] if args.paths else None
    issues = scan_repo(ROOT, targets)
    if issues:
        print("\n".join(issues))
        return 1 if args.strict else 0
    print("check_public_tests: 0 violations")
    return 0


if __name__ == "__main__":
    sys.exit(main())
