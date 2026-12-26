"""Incremental safety and type-check ratchet for production Python, TypeScript, and Rust code.

Enforces objective, low-false-positive rules against ``ratchet_baseline.json`` so existing legacy debt
does not block development while new changes cannot silently regress error handling or typing:
1. ``broad-except`` & ``mixed-io-logic-except`` (error): blocks new Python broad exception
   swallowing (``except:`` / ``except Exception:`` / ``except BaseException:`` unless cleanup +
   ``raise``) and 3+ exception tuples mixing IO/network errors with programming logic errors.
2. ``ts-empty-catch`` (error): blocks newly added empty TypeScript/TSX ``catch {}`` blocks.
3. ``rust-crash-call`` (error): blocks production Rust ``crates/*/src/**/*.rs`` calls to
   ``.unwrap()``, ``panic!()``, ``todo!()``, and ``unimplemented!()`` outside ``#[cfg(test)]``
   items, comments, and string literals (0 baseline).
4. ``ratchet-allow`` (warning when surfaced): requires a non-empty reason (``ratchet-allow: <why>``)
   and surfaces every exemption in incremental runs so reviewers never miss a bypass.
5. ``pyright-type-error`` (error with ``--pyright``): runs Pyright on target Python files and
   fails on any errors in new/clean files or error-count increases in legacy baselined files.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = Path(__file__).resolve().with_name("ratchet_baseline.json")
TS_SCANNER = Path(__file__).resolve().with_name("ts_ratchet.mjs")

PY_ROOTS = ("host", "contracts", "sdk/talyx_sdk", "modules", "kernel", "vocabulary", "examples")
RUST_CRATES_DIR = "crates"
SKIP_DIRS = frozenset(
    {"__pycache__", "tests", "node_modules", "public", "locales", "engine_materials", "sounds", "dist", "build", "runtime"}
)

ALLOW_MARKER = "ratchet-allow:"
MIN_ALLOW_REASON_CHARS = 8

_RUST_CFG_ATTR_RE = re.compile(r"#\s*\[\s*cfg\s*\(([^]]*)\)\s*\]")
_RUST_UNWRAP_RE = re.compile(r"\.\s*unwrap\s*\(\s*\)")
_RUST_PANIC_MACRO_RE = re.compile(r"(?<![A-Za-z0-9_])(panic|todo|unimplemented)\s*!\s*[\(\[\{]")

BROAD_EXCEPTIONS = frozenset({"Exception", "BaseException"})
IO_EXCEPTIONS = frozenset(
    {
        "OSError",
        "IOError",
        "TimeoutError",
        "ConnectionError",
        "BrokenPipeError",
        "ConnectionResetError",
        "EOFError",
        "PermissionError",
        "FileNotFoundError",
        "ClientError",
        "HTTPError",
        "URLError",
        "RequestException",
        "WebSocketException",
        "ConnectionClosed",
        "OperationalError",
        "DatabaseError",
    }
)
LOGIC_EXCEPTIONS = frozenset(
    {"AttributeError", "NameError", "UnboundLocalError", "TypeError", "KeyError", "IndexError"}
)


@dataclass(frozen=True)
class Finding:
    rule: str
    severity: Literal["error", "warning"]
    source: str
    line: int
    target: str
    detail: str


@dataclass(frozen=True)
class PythonScan:
    broad_excepts: dict[str, list[tuple[int, str]]]
    mixed_excepts: dict[str, list[tuple[int, tuple[str, ...]]]]
    allows: list[tuple[int, str, str]]  # (line, target, reason)


@dataclass(frozen=True)
class RustScan:
    crash_calls: list[tuple[int, str]]  # (line, kind)
    allows: list[tuple[int, str, str]]  # (line, target, reason)


def _is_production_file(root: Path, path: Path, suffixes: tuple[str, ...]) -> bool:
    if not path.is_file() or path.suffix.lower() not in suffixes:
        return False
    if path.name.startswith("test_") or ".test." in path.name or ".spec." in path.name:
        return False
    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        return False
    return not any(part in SKIP_DIRS for part in rel_parts)


def _is_production_rust_file(root: Path, path: Path) -> bool:
    if not path.is_file() or path.suffix.lower() != ".rs":
        return False
    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        return False
    if len(rel_parts) < 4 or rel_parts[0] != RUST_CRATES_DIR or rel_parts[2] != "src":
        return False
    return not any(part in SKIP_DIRS for part in rel_parts)


def _iter_rust_files(root: Path) -> list[Path]:
    base = root / RUST_CRATES_DIR
    if not base.is_dir():
        return []
    found: list[Path] = []
    for crate_dir in sorted(base.iterdir()):
        src_dir = crate_dir / "src"
        if not src_dir.is_dir():
            continue
        for item in sorted(src_dir.rglob("*.rs")):
            if _is_production_rust_file(root, item):
                found.append(item)
    return found


def _iter_files(root: Path, areas: tuple[str, ...], suffixes: tuple[str, ...]) -> list[Path]:
    found: list[Path] = []
    for area in areas:
        base = root / area
        if not base.exists():
            continue
        for item in sorted(base.rglob("*")):
            if _is_production_file(root, item, suffixes):
                found.append(item)
    return found


def _exc_names(node: ast.expr | None) -> set[str]:
    if node is None:
        return set()
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Attribute):
        return {node.attr}
    if isinstance(node, ast.Tuple):
        names: set[str] = set()
        for elt in node.elts:
            names |= _exc_names(elt)
        return names
    return set()


def _is_broad_handler(handler: ast.ExceptHandler) -> str | None:
    if handler.type is None:
        return "bare except"
    names = _exc_names(handler.type)
    hit = sorted(names & BROAD_EXCEPTIONS)
    return hit[0] if hit else None


def _ends_with_reraise(body: list[ast.stmt]) -> bool:
    return bool(body) and isinstance(body[-1], ast.Raise)


def _extract_allow_reason(lines: list[str], lineno: int) -> tuple[int, str] | None:
    for idx in (lineno - 1, lineno - 2):
        if not (0 <= idx < len(lines)):
            continue
        pos = lines[idx].find(ALLOW_MARKER)
        if pos == -1:
            continue
        reason = lines[idx][pos + len(ALLOW_MARKER) :].strip()
        if len("".join(reason.split())) >= MIN_ALLOW_REASON_CHARS:
            return (idx + 1, reason)
    return None


def _walk_excepts(
    node: ast.AST,
    scope: str,
    raw_lines: list[str],
    broad: dict[str, list[tuple[int, str]]],
    mixed: dict[str, list[tuple[int, tuple[str, ...]]]],
    allows: dict[int, tuple[str, str]],
) -> None:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            next_scope = f"{scope}.{child.name}" if scope != "<module>" else child.name
            _walk_excepts(child, next_scope, raw_lines, broad, mixed, allows)
            continue
        if isinstance(child, ast.ExceptHandler):
            broad_label = _is_broad_handler(child)
            if broad_label is not None and not _ends_with_reraise(child.body):
                allow = _extract_allow_reason(raw_lines, child.lineno)
                if allow is not None:
                    allows.setdefault(allow[0], (scope, allow[1]))
                else:
                    broad[scope].append((child.lineno, broad_label))
            elif isinstance(child.type, ast.Tuple):
                names = _exc_names(child.type)
                if len(names) >= 3 and (names & IO_EXCEPTIONS) and (names & LOGIC_EXCEPTIONS):
                    allow = _extract_allow_reason(raw_lines, child.lineno)
                    if allow is not None:
                        allows.setdefault(allow[0], (scope, allow[1]))
                    else:
                        mixed[scope].append((child.lineno, tuple(sorted(names))))
        _walk_excepts(child, scope, raw_lines, broad, mixed, allows)


def scan_python_source(source: str, filename: str = "<string>") -> PythonScan:
    """Parse one Python module and collect broad/mixed except handlers and allow markers."""
    raw_lines = source.splitlines()
    tree = ast.parse(source, filename=filename)
    broad: dict[str, list[tuple[int, str]]] = defaultdict(list)
    mixed: dict[str, list[tuple[int, tuple[str, ...]]]] = defaultdict(list)
    allows: dict[int, tuple[str, str]] = {}

    _walk_excepts(tree, "<module>", raw_lines, broad, mixed, allows)

    for idx, line in enumerate(raw_lines, 1):
        if idx not in allows and ALLOW_MARKER in line:
            reason = line[line.find(ALLOW_MARKER) + len(ALLOW_MARKER) :].strip()
            allows[idx] = ("<file>", reason)

    allow_list = [(ln, sym, reason) for ln, (sym, reason) in sorted(allows.items())]
    return PythonScan(
        broad_excepts=dict(broad),
        mixed_excepts=dict(mixed),
        allows=allow_list,
    )


def scan_ts_files(root: Path, paths: list[str] | None = None) -> dict[str, dict[str, Any]]:
    """Invoke ``ts_ratchet.mjs`` to collect TypeScript/TSX empty catch blocks and allow comments."""
    cmd = ["node", str(TS_SCANNER), str(root)]
    if paths is not None:
        if not paths:
            return {}
        cmd.extend(paths)
    res = subprocess.run(cmd, check=True, capture_output=True, text=True, encoding="utf-8")
    payload = json.loads(res.stdout or "{}")
    return payload.get("results", {})


def _strip_rust_comments_and_literals(source: str) -> str:
    """Replace Rust comments and string/char literals with spaces while preserving line numbers."""
    n = len(source)
    out: list[str] = []
    i = 0
    while i < n:
        ch = source[i]
        # Line comment
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            out.append("  ")
            i += 2
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
            continue
        # Nested block comment
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            depth = 1
            out.append("  ")
            i += 2
            while i < n and depth > 0:
                if source[i] == "/" and i + 1 < n and source[i + 1] == "*":
                    depth += 1
                    out.append("  ")
                    i += 2
                elif source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    depth -= 1
                    out.append("  ")
                    i += 2
                else:
                    out.append("\n" if source[i] == "\n" else " ")
                    i += 1
            continue
        # Raw string literal: r"...", r#"..."#, br#"..."#, cr#"..."#
        prev_is_ident = i > 0 and (source[i - 1].isalnum() or source[i - 1] == "_")
        if not prev_is_ident and ch in ("r", "b", "c"):
            r_pos = i
            if ch in ("b", "c") and i + 1 < n and source[i + 1] == "r":
                r_pos = i + 1
            if source[r_pos] == "r":
                j = r_pos + 1
                hashes = 0
                while j < n and source[j] == "#":
                    hashes += 1
                    j += 1
                if j < n and source[j] == '"':
                    out.append(" " * (j - i + 1))
                    i = j + 1
                    closing = '"' + "#" * hashes
                    while i < n:
                        if source.startswith(closing, i):
                            out.append(" " * len(closing))
                            i += len(closing)
                            break
                        out.append("\n" if source[i] == "\n" else " ")
                        i += 1
                    continue
        # Regular / byte / C string literal
        if ch == '"' or (not prev_is_ident and ch in ("b", "c") and i + 1 < n and source[i + 1] == '"'):
            if ch != '"':
                out.append("  ")
                i += 2
            else:
                out.append(" ")
                i += 1
            while i < n:
                c2 = source[i]
                if c2 == "\\" and i + 1 < n:
                    out.append(" ")
                    out.append("\n" if source[i + 1] == "\n" else " ")
                    i += 2
                elif c2 == '"':
                    out.append(" ")
                    i += 1
                    break
                else:
                    out.append("\n" if c2 == "\n" else " ")
                    i += 1
            continue
        # Char / byte literal (avoid lifetimes like 'a, 'py, 'static)
        if ch == "'" or (not prev_is_ident and ch == "b" and i + 1 < n and source[i + 1] == "'"):
            q = i + 1 if ch == "b" else i
            if q + 3 < n and source[q + 1] == "\\":
                # The backslash escapes source[q + 2] (e.g. '\\', '\'', '\n', '\x41', '\u{1F600}').
                end = q + 3
                while end < n and source[end] not in ("'", "\n") and (end - q) <= 16:
                    end += 1
                if end < n and source[end] == "'":
                    out.append(" " * (end - i + 1))
                    i = end + 1
                    continue
            elif q + 2 < n and source[q + 1] not in ("'", "\n") and source[q + 2] == "'":
                out.append(" " * (q + 3 - i))
                i = q + 3
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _is_cfg_test_expr(expr: str) -> bool:
    if re.search(r"\bnot\s*\(\s*test\s*\)", expr):
        return False
    return bool(re.search(r"\btest\b", expr))


def _mask_cfg_test_items(code: str) -> str:
    """Blank out items annotated with ``#[cfg(test)]`` while keeping line numbers intact."""
    chars = list(code)
    n = len(chars)
    idx = 0
    while idx < n:
        match = _RUST_CFG_ATTR_RE.search(code, idx)
        if match is None:
            break
        if not _is_cfg_test_expr(match.group(1)):
            idx = match.end()
            continue
        pos = match.end()
        bracket_depth = 0
        # Walk past any stacked attributes and item header to the opening `{` or terminating `;`.
        while pos < n:
            ch = code[pos]
            if ch == "[":
                bracket_depth += 1
            elif ch == "]":
                bracket_depth = max(0, bracket_depth - 1)
            elif bracket_depth == 0 and ch == ";":
                for k in range(match.start(), pos + 1):
                    if chars[k] != "\n":
                        chars[k] = " "
                pos += 1
                break
            elif bracket_depth == 0 and ch == "{":
                brace_depth = 1
                pos += 1
                while pos < n and brace_depth > 0:
                    if code[pos] == "{":
                        brace_depth += 1
                    elif code[pos] == "}":
                        brace_depth -= 1
                    pos += 1
                for k in range(match.start(), pos):
                    if chars[k] != "\n":
                        chars[k] = " "
                break
            pos += 1
        idx = pos
    return "".join(chars)


def scan_rust_source(source: str) -> RustScan:
    """Scan one Rust production source file for crash calls outside ``#[cfg(test)]`` blocks."""
    raw_lines = source.splitlines()
    masked = _mask_cfg_test_items(_strip_rust_comments_and_literals(source))
    hits: list[tuple[int, str]] = []

    for match in _RUST_UNWRAP_RE.finditer(masked):
        lineno = masked.count("\n", 0, match.start()) + 1
        hits.append((lineno, ".unwrap()"))
    for match in _RUST_PANIC_MACRO_RE.finditer(masked):
        lineno = masked.count("\n", 0, match.start()) + 1
        hits.append((lineno, f"{match.group(1)}!"))

    hits.sort()
    crash_calls: list[tuple[int, str]] = []
    allows: dict[int, tuple[str, str]] = {}
    for lineno, kind in hits:
        allow = _extract_allow_reason(raw_lines, lineno)
        if allow is not None:
            allows.setdefault(allow[0], (kind, allow[1]))
        else:
            crash_calls.append((lineno, kind))

    for idx, line in enumerate(raw_lines, 1):
        if idx not in allows and ALLOW_MARKER in line:
            reason = line[line.find(ALLOW_MARKER) + len(ALLOW_MARKER) :].strip()
            allows[idx] = ("<file>", reason)

    allow_list = [(ln, target, reason) for ln, (target, reason) in sorted(allows.items())]
    return RustScan(crash_calls=crash_calls, allows=allow_list)


def run_pyright_counts(root: Path, rel_paths: list[str] | None = None) -> tuple[dict[str, int], dict[str, list[tuple[int, str]]]]:
    """Run Pyright in JSON mode on target Python production files (or all production Python files)."""
    targets = sorted(rel_paths) if rel_paths is not None else [p.relative_to(root).as_posix() for p in _iter_files(root, PY_ROOTS, (".py",))]
    if not targets:
        return {}, {}
    py_exe = root / ".venv" / "Scripts" / "python.exe"
    exe = str(py_exe if py_exe.is_file() else sys.executable)
    res = subprocess.run(
        [exe, "-B", "-m", "pyright", "--outputjson", *targets],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if not res.stdout.strip():
        raise RuntimeError(f"pyright produced no JSON output (exit {res.returncode}): {res.stderr.strip()}")
    data = json.loads(res.stdout)
    counts: dict[str, int] = defaultdict(int)
    details: dict[str, list[tuple[int, str]]] = defaultdict(list)
    root_resolved = root.resolve()
    for diag in data.get("generalDiagnostics", []):
        if diag.get("severity") != "error":
            continue
        raw_file = diag.get("file")
        if not raw_file:
            continue
        try:
            rel = Path(raw_file).resolve().relative_to(root_resolved).as_posix()
        except ValueError:
            continue
        line = int(diag.get("range", {}).get("start", {}).get("line", 0)) + 1
        rule = diag.get("rule") or "typeError"
        first_line = str(diag.get("message", "")).splitlines()[0]
        counts[rel] += 1
        details[rel].append((line, f"{first_line} ({rule})"))
    return dict(counts), dict(details)


def load_baseline(path: Path = BASELINE_PATH) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "version": 3,
        "broad_excepts": {},
        "mixed_excepts": {},
        "ts_empty_catches": {},
        "rust_crash_calls": {},
        "pyright_errors": {},
    }
    if not path.is_file():
        return empty
    loaded = json.loads(path.read_text(encoding="utf-8"))
    return {
        "version": 3,
        "broad_excepts": dict(loaded.get("broad_excepts", {})),
        "mixed_excepts": dict(loaded.get("mixed_excepts", {})),
        "ts_empty_catches": dict(loaded.get("ts_empty_catches", {})),
        "rust_crash_calls": dict(loaded.get("rust_crash_calls", {})),
        "pyright_errors": dict(loaded.get("pyright_errors", {})),
    }


def build_baseline(root: Path = ROOT, *, include_ts: bool = True, include_pyright: bool = True) -> dict[str, Any]:
    broad: dict[str, int] = {}
    mixed: dict[str, int] = {}
    for file_path in _iter_files(root, PY_ROOTS, (".py",)):
        rel = file_path.relative_to(root).as_posix()
        scan = scan_python_source(file_path.read_text(encoding="utf-8-sig"), filename=rel)
        for scope, hits in sorted(scan.broad_excepts.items()):
            broad[f"{rel}::{scope}"] = len(hits)
        for scope, hits in sorted(scan.mixed_excepts.items()):
            mixed[f"{rel}::{scope}"] = len(hits)

    ts_catches: dict[str, int] = {}
    if include_ts and TS_SCANNER.is_file():
        for rel, data in sorted(scan_ts_files(root).items()):
            for scope, lines in sorted(data.get("empty_catches", {}).items()):
                if lines:
                    ts_catches[f"{rel}::{scope}"] = len(lines)

    rust_crashes: dict[str, int] = {}
    for file_path in _iter_rust_files(root):
        rel = file_path.relative_to(root).as_posix()
        rscan = scan_rust_source(file_path.read_text(encoding="utf-8-sig"))
        if rscan.crash_calls:
            rust_crashes[rel] = len(rscan.crash_calls)

    pyright_errors: dict[str, int] = {}
    if include_pyright:
        counts, _ = run_pyright_counts(root)
        pyright_errors = dict(sorted((k, v) for k, v in counts.items() if v > 0))

    return {
        "version": 3,
        "broad_excepts": dict(sorted(broad.items())),
        "mixed_excepts": dict(sorted(mixed.items())),
        "ts_empty_catches": dict(sorted(ts_catches.items())),
        "rust_crash_calls": dict(sorted(rust_crashes.items())),
        "pyright_errors": pyright_errors,
    }


def evaluate_python_file(rel: str, scan: PythonScan, baseline: dict[str, Any], *, surface_allows: bool = False) -> list[Finding]:
    """Evaluate one scanned Python file against the ratchet baseline."""
    findings: list[Finding] = []
    base_broad: dict[str, int] = baseline.get("broad_excepts", {})
    base_mixed: dict[str, int] = baseline.get("mixed_excepts", {})

    for scope, hits in sorted(scan.broad_excepts.items()):
        allowed_count = base_broad.get(f"{rel}::{scope}", 0)
        for lineno, label in hits[allowed_count:]:
            findings.append(
                Finding(
                    rule="broad-except",
                    severity="error",
                    source=rel,
                    line=lineno,
                    target=scope,
                    detail=f"broad `{label}` swallows errors without reraise; catch concrete boundary exceptions",
                )
            )

    for scope, hits in sorted(scan.mixed_excepts.items()):
        allowed_count = base_mixed.get(f"{rel}::{scope}", 0)
        for lineno, names in hits[allowed_count:]:
            findings.append(
                Finding(
                    rule="mixed-io-logic-except",
                    severity="error",
                    source=rel,
                    line=lineno,
                    target=scope,
                    detail=f"except tuple mixes IO and logic errors: ({', '.join(names)})",
                )
            )

    if surface_allows:
        for lineno, item_name, reason in scan.allows:
            findings.append(
                Finding(
                    rule="ratchet-allow",
                    severity="warning",
                    source=rel,
                    line=lineno,
                    target=item_name,
                    detail=f"exemption on `{item_name}`: {reason or '(missing justification)'}",
                )
            )
    return findings


def evaluate_ts_file(rel: str, data: dict[str, Any], baseline: dict[str, Any], *, surface_allows: bool = False) -> list[Finding]:
    """Evaluate one scanned TypeScript/TSX file against the ratchet baseline."""
    findings: list[Finding] = []
    base_catches: dict[str, int] = baseline.get("ts_empty_catches", {})
    for scope, lines in sorted(data.get("empty_catches", {}).items()):
        allowed_count = base_catches.get(f"{rel}::{scope}", 0)
        for lineno in lines[allowed_count:]:
            findings.append(
                Finding(
                    rule="ts-empty-catch",
                    severity="error",
                    source=rel,
                    line=int(lineno),
                    target=scope,
                    detail="empty catch block silently swallows errors; handle or surface the failure",
                )
            )

    if surface_allows:
        for item in data.get("allows", []):
            findings.append(
                Finding(
                    rule="ratchet-allow",
                    severity="warning",
                    source=rel,
                    line=int(item["line"]),
                    target=str(item["target"]),
                    detail=f"exemption on `{item['target']}`: {item.get('reason') or '(missing justification)'}",
                )
            )
    return findings


def evaluate_rust_file(
    rel: str,
    scan: RustScan,
    baseline: dict[str, Any],
    *,
    surface_allows: bool = False,
) -> list[Finding]:
    """Evaluate one scanned Rust production source file against the ratchet baseline."""
    findings: list[Finding] = []
    base_crashes: dict[str, int] = baseline.get("rust_crash_calls", {})
    allowed_count = int(base_crashes.get(rel, 0))
    for lineno, kind in scan.crash_calls[allowed_count:]:
        findings.append(
            Finding(
                rule="rust-crash-call",
                severity="error",
                source=rel,
                line=lineno,
                target=kind,
                detail=f"production Rust `{kind}` aborts/panics on error; handle explicitly via match / ok_or / ?",
            )
        )

    if surface_allows:
        for lineno, item_name, reason in scan.allows:
            findings.append(
                Finding(
                    rule="ratchet-allow",
                    severity="warning",
                    source=rel,
                    line=lineno,
                    target=item_name,
                    detail=f"exemption on `{item_name}`: {reason or '(missing justification)'}",
                )
            )
    return findings


def evaluate_pyright_counts(
    counts: dict[str, int],
    details: dict[str, list[tuple[int, str]]],
    baseline: dict[str, Any],
) -> list[Finding]:
    """Fail when any new/clean Python file has Pyright errors or a legacy file's error count increases."""
    findings: list[Finding] = []
    base_errors: dict[str, int] = baseline.get("pyright_errors", {})
    for rel, count in sorted(counts.items()):
        allowed = int(base_errors.get(rel, 0))
        if count <= allowed:
            continue
        sample = details.get(rel, [])
        for lineno, msg in sample[:5]:
            findings.append(
                Finding(
                    rule="pyright-type-error",
                    severity="error",
                    source=rel,
                    line=lineno,
                    target="<pyright>",
                    detail=f"{msg} (file errors: {count}, baseline: {allowed})",
                )
            )
    return findings


def check(
    root: Path = ROOT,
    paths: list[str] | None = None,
    *,
    baseline_path: Path = BASELINE_PATH,
    include_ts: bool = True,
    include_pyright: bool = False,
    surface_allows: bool | None = None,
) -> dict[str, Any]:
    """Run ratchet checks on explicit ``paths`` (incremental) or all production Python/TS/Rust files."""
    baseline = load_baseline(baseline_path)
    show_allows = (paths is not None) if surface_allows is None else surface_allows
    findings: list[Finding] = []
    if paths is not None:
        normalized = sorted({p.replace("\\", "/") for p in paths})
        py_files = [root / rel for rel in normalized if _is_production_file(root, root / rel, (".py",))]
        ts_rels: list[str] | None = [rel for rel in normalized if _is_production_file(root, root / rel, (".ts", ".tsx"))]
        rs_files = [root / rel for rel in normalized if _is_production_rust_file(root, root / rel)]
    else:
        py_files = _iter_files(root, PY_ROOTS, (".py",))
        ts_rels = None
        rs_files = _iter_rust_files(root)

    for file_path in py_files:
        rel = file_path.relative_to(root).as_posix()
        scan = scan_python_source(file_path.read_text(encoding="utf-8-sig"), filename=rel)
        findings.extend(evaluate_python_file(rel, scan, baseline, surface_allows=show_allows))

    ts_count = 0
    if include_ts and TS_SCANNER.is_file() and (ts_rels is None or ts_rels):
        ts_results = scan_ts_files(root, ts_rels)
        ts_count = len(ts_results)
        for rel, data in sorted(ts_results.items()):
            findings.extend(evaluate_ts_file(rel, data, baseline, surface_allows=show_allows))

    for file_path in rs_files:
        rel = file_path.relative_to(root).as_posix()
        rscan = scan_rust_source(file_path.read_text(encoding="utf-8-sig"))
        findings.extend(evaluate_rust_file(rel, rscan, baseline, surface_allows=show_allows))

    if include_pyright and py_files:
        py_rels = [f.relative_to(root).as_posix() for f in py_files]
        counts, details = run_pyright_counts(root, py_rels)
        findings.extend(evaluate_pyright_counts(counts, details, baseline))

    errors = [asdict(f) for f in findings if f.severity == "error"]
    warnings = [asdict(f) for f in findings if f.severity == "warning"]
    allow_count = sum(1 for f in findings if f.rule == "ratchet-allow")
    return {
        "version": 3,
        "pythonFiles": len(py_files),
        "tsFiles": ts_count,
        "rustFiles": len(rs_files),
        "errors": errors,
        "warnings": warnings,
        "errorCount": len(errors),
        "warningCount": len(warnings),
        "allowCount": allow_count,
    }


def _tighten_int_map(current: dict[str, int], existing: dict[str, int]) -> dict[str, int]:
    out: dict[str, int] = {}
    for key, old_val in existing.items():
        now_val = current.get(key, 0)
        if now_val > 0:
            out[key] = min(old_val, now_val)
    return dict(sorted(out.items()))


def tighten_baseline(current: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    """Monotonically tighten ``existing`` against ``current``: drop resolved items and lower ceilings, never raise."""
    return {
        "version": 3,
        "broad_excepts": _tighten_int_map(current.get("broad_excepts", {}), existing.get("broad_excepts", {})),
        "mixed_excepts": _tighten_int_map(current.get("mixed_excepts", {}), existing.get("mixed_excepts", {})),
        "ts_empty_catches": _tighten_int_map(current.get("ts_empty_catches", {}), existing.get("ts_empty_catches", {})),
        "rust_crash_calls": _tighten_int_map(current.get("rust_crash_calls", {}), existing.get("rust_crash_calls", {})),
        "pyright_errors": _tighten_int_map(current.get("pyright_errors", {}), existing.get("pyright_errors", {})),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--baseline", type=Path, default=BASELINE_PATH)
    parser.add_argument("--strict", action="store_true", help="Exit non-zero when any ratchet error is found")
    parser.add_argument("--pyright", action="store_true", help="Also run Pyright type-error ratchet on target Python files")
    parser.add_argument("--show-allows", action="store_true", help="Surface all ratchet-allow exemptions as warnings")
    parser.add_argument("--no-ts", action="store_true", help="Skip TypeScript AST ratchet scan")
    parser.add_argument("--tighten-baseline", action="store_true", help="Monotonically lower baseline ceilings for resolved items")
    parser.add_argument("--reset-baseline", action="store_true", help="Rebuild full legacy baseline JSON from scratch")
    parser.add_argument("paths", nargs="*", help="Optional explicit file paths to check incrementally")
    args = parser.parse_args()

    root = args.root.resolve()
    if args.tighten_baseline or args.reset_baseline:
        current = build_baseline(root, include_ts=not args.no_ts, include_pyright=True)
        data = current if args.reset_baseline else tighten_baseline(current, load_baseline(args.baseline))
        args.baseline.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(
            f"Updated {args.baseline}: "
            f"{len(data['broad_excepts'])} broad_excepts, "
            f"{len(data['mixed_excepts'])} mixed_excepts, "
            f"{len(data['ts_empty_catches'])} ts_empty_catches, "
            f"{len(data['rust_crash_calls'])} rust_crash_calls, "
            f"{len(data['pyright_errors'])} pyright_files"
        )
        return 0

    report = check(
        root,
        args.paths or None,
        baseline_path=args.baseline,
        include_ts=not args.no_ts,
        include_pyright=args.pyright,
        surface_allows=True if args.show_allows else None,
    )
    for item in report["errors"]:
        print(f"[ERROR:{item['rule']}] {item['source']}:{item['line']}: {item['detail']}")
    for item in report["warnings"]:
        print(f"[WARN:{item['rule']}] {item['source']}:{item['line']}: {item['detail']}")
    summary = {k: report[k] for k in ("pythonFiles", "tsFiles", "rustFiles", "errorCount", "warningCount", "allowCount")}
    print(json.dumps(summary, ensure_ascii=False))
    return 1 if (args.strict and report["errorCount"] > 0) else 0


if __name__ == "__main__":
    sys.exit(main())
