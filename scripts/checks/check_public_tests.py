"""Verify tests under `tests/` stay self-contained for the public repository.

Catches recurring public-release failure classes in <0.5s during local development:
1. Importing unavailable release-only `scripts.release` modules from `tests/`.
2. Referencing restricted internal recordings listed in `tests/fixtures/restricted_recordings.json` from any
   test file outside the legacy internal-only set.
3. Referencing scratch fixture paths under `output/tmp` — setting `TEMP`/`TMP` env vars to the `output/tmp`
   directory itself is allowed.
4. Hardcoding machine-specific user-home or local repository absolute paths.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CONFIG_REL = Path("tests") / "fixtures" / "restricted_recordings.json"

_OUTPUT_TMP_SUBPATH_RE = re.compile(r"(?i)(?:^|[/\\])output[/\\]+tmp[/\\]+[^\s\"']+")
_OUTPUT_TMP_EXACT_RE = re.compile(r"(?i)(?:^|[/\\])output[/\\]+tmp[/\\]*$")
_TEMP_ENV_KEYS = frozenset({"TEMP", "TMP"})


def _machine_path_re(root: Path, home: Path | None = None) -> re.Pattern[str]:
    """Match absolute paths pointing to this machine's repo checkout or current user home."""
    repo_name = re.escape(root.resolve().name)
    home_dir = (home if home is not None else Path.home()).resolve()
    home_parts = [re.escape(part) for part in home_dir.parts]
    patterns = [
        rf"[A-Za-z]:[/\\]+{repo_name}(?:[/\\]|$)",
        rf"(?:/Users/|/home/)[^/\s\"']+/{repo_name}(?:[/\\]|$)",
    ]
    if len(home_parts) >= 2:
        # Match e.g. C:\Users\<current-user> or /Users/<current-user> or /home/<current-user>
        tail = r"[/\\]+".join(home_parts[1:])
        drive_prefix = re.escape(home_dir.drive) + r"[/\\]+" if home_dir.drive else r"/"
        patterns.append(rf"{drive_prefix}{tail}(?:[/\\]|$)")
    return re.compile("(?i)(?:" + "|".join(patterns) + ")")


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


def _parent_map(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _is_not_in_operand(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """True when `node` is tested in a negative `... not in ...` assertion."""
    cur = node
    while cur in parents:
        parent = parents[cur]
        if isinstance(parent, ast.Compare) and parent.left is cur and all(isinstance(op, ast.NotIn) for op in parent.ops):
            return True
        if isinstance(parent, ast.JoinedStr):
            cur = parent
            continue
        break
    return False


def _is_temp_env_value(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """True when `node` (optionally wrapped in `str(...)`) is assigned to a `TEMP` / `TMP` env var."""
    cur = node
    while cur in parents:
        parent = parents[cur]
        if (
            isinstance(parent, ast.Call)
            and isinstance(parent.func, ast.Name)
            and parent.func.id in ("str", "Path")
            and len(parent.args) == 1
            and parent.args[0] is cur
        ):
            cur = parent
            continue
        if isinstance(parent, ast.Dict):
            for key, val in zip(parent.keys, parent.values, strict=False):
                if val is cur and isinstance(key, ast.Constant) and key.value in _TEMP_ENV_KEYS:
                    return True
            return False
        if isinstance(parent, ast.keyword) and parent.value is cur and parent.arg in _TEMP_ENV_KEYS:
            return True
        if isinstance(parent, ast.Assign) and parent.value is cur:
            for target in parent.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and target.slice.value in _TEMP_ENV_KEYS
                ):
                    return True
                if isinstance(target, ast.Name) and target.id in _TEMP_ENV_KEYS:
                    return True
            return False
        return False
    return False


def _div_chain_segments(node: ast.BinOp) -> list[str | None]:
    """Flatten left-associative `a / b / c` path expressions into literal segment strings (or None for dynamic parts)."""
    parts: list[str | None] = []
    cur: ast.expr = node
    while isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
        parts.append(cur.right.value if isinstance(cur.right, ast.Constant) and isinstance(cur.right.value, str) else None)
        cur = cur.left
    parts.append(cur.value if isinstance(cur, ast.Constant) and isinstance(cur.value, str) else None)
    parts.reverse()
    return parts


def _output_tmp_segment_issue(segments: list[str | None]) -> str | None:
    """Return 'subpath' if segments pass through output/tmp/<more>, 'exact' if ending at output/tmp, else None."""
    norm: list[str | None] = []
    for seg in segments:
        if seg is None:
            norm.append(None)
        else:
            for piece in re.split(r"[/\\]+", seg):
                if piece:
                    norm.append(piece.lower())
    for idx in range(len(norm) - 1):
        if norm[idx] == "output" and norm[idx + 1] == "tmp":
            return "subpath" if idx + 2 < len(norm) else "exact"
    return None


def scan_file(
    path: Path,
    root: Path,
    restricted: dict[str, set[str]],
    exempt_files: frozenset[str],
    home: Path | None = None,
) -> list[str]:
    rel = path.relative_to(root).as_posix()
    text = path.read_text(encoding="utf-8-sig", errors="ignore")
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError as exc:
        return [f"{rel}:{exc.lineno}: syntax error: {exc.msg}"]

    parents = _parent_map(tree)
    machine_path_re = _machine_path_re(root, home=home)
    issues: list[str] = []
    allow_restricted = rel in exempt_files

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "scripts.release" or alias.name.startswith("scripts.release."):
                    issues.append(f"{rel}:{node.lineno}: imports internal-only `{alias.name}` (move to scripts/release/test_release.py)")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "scripts.release" or mod.startswith("scripts.release.") or (
                mod == "scripts" and any(a.name == "release" for a in node.names)
            ):
                issues.append(f"{rel}:{node.lineno}: imports internal-only `{mod}` (move to scripts/release/test_release.py)")

        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value
            if not _is_not_in_operand(node, parents):
                if machine_path_re.search(val):
                    issues.append(
                        f"{rel}:{node.lineno}: hardcoded machine-specific path {val!r}; derive paths from ROOT or tmp_path"
                    )
                if _OUTPUT_TMP_SUBPATH_RE.search(val):
                    issues.append(
                        f"{rel}:{node.lineno}: references scratch fixture path under output/tmp in {val!r}; use inline synthetic fixtures"
                    )
                elif _OUTPUT_TMP_EXACT_RE.search(val) and not _is_temp_env_value(node, parents):
                    # Allow only when wrapped inside a BinOp `/` or Path(...) checked below, or TEMP/TMP env var.
                    parent = parents.get(node)
                    if not (isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.Div)) and not (
                        isinstance(parent, ast.Call) and _is_temp_env_value(parent, parents)
                    ):
                        issues.append(
                            f"{rel}:{node.lineno}: references output/tmp outside TEMP/TMP env setup ({val!r}); use tmp_path"
                        )

        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parent = parents.get(node)
            if isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.Div):
                continue
            kind = _output_tmp_segment_issue(_div_chain_segments(node))
            if kind == "subpath":
                issues.append(
                    f"{rel}:{node.lineno}: constructs fixture path under output/tmp/...; use inline synthetic fixtures or tmp_path"
                )
            elif kind == "exact" and not _is_temp_env_value(node, parents):
                issues.append(
                    f"{rel}:{node.lineno}: constructs output/tmp path outside TEMP/TMP env setup; use tmp_path"
                )

        elif isinstance(node, ast.Call):
            fn_name = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else node.func.attr
                if isinstance(node.func, ast.Attribute)
                else ""
            )
            if fn_name in ("Path", "PurePath", "PurePosixPath", "PureWindowsPath", "join") and len(node.args) >= 2:
                segs = [a.value if isinstance(a, ast.Constant) and isinstance(a.value, str) else None for a in node.args]
                kind = _output_tmp_segment_issue(segs)
                if kind == "subpath":
                    issues.append(
                        f"{rel}:{node.lineno}: builds fixture path under output/tmp/... via {fn_name}(); use inline synthetic fixtures"
                    )
                elif kind == "exact" and not _is_temp_env_value(node, parents):
                    issues.append(
                        f"{rel}:{node.lineno}: builds output/tmp path via {fn_name}() outside TEMP/TMP env setup; use tmp_path"
                    )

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
