"""Fast targeted development check: maps changed files to pure unit tests, matching Vitest specs, ruff, and fast
static checks so mid-coding verification finishes in <60 seconds and prints only failures.

Usage:
    python -B scripts/checks/fast_check.py                     # check working-tree changes vs HEAD
    python -B scripts/checks/fast_check.py --base main         # check changes since branch/ref
    python -B scripts/checks/fast_check.py path/a.py path/b.ts # check explicit paths
    python -B scripts/checks/fast_check.py --include-slow      # include process-spawning @pytest.mark.slow tests
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
OUTPUT = ROOT / "output"


def _env() -> dict[str, str]:
    tmp = OUTPUT / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    return {
        **os.environ,
        "TEMP": str(tmp),
        "TMP": str(tmp),
        "UV_CACHE_DIR": str(OUTPUT / "uv-cache"),
        "npm_config_cache": str(OUTPUT / "npm-cache"),
        "PYTHONUTF8": "1",
    }


def _git_changed(base: str | None) -> list[str]:
    found: set[str] = set()
    if base:
        out = subprocess.check_output(["git", "diff", "--name-only", base], cwd=ROOT, text=True)
        found |= {ln.strip() for ln in out.splitlines() if ln.strip()}
    else:
        for cmd in (
            ["git", "diff", "--name-only"],
            ["git", "diff", "--cached", "--name-only"],
            ["git", "ls-files", "--others", "--exclude-standard"],
        ):
            out = subprocess.check_output(cmd, cwd=ROOT, text=True)
            found |= {ln.strip() for ln in out.splitlines() if ln.strip()}
    return sorted(p.replace("\\", "/") for p in found if (ROOT / p).is_file())


def map_python_tests(files: list[str]) -> list[str]:
    targets: set[str] = set()
    for rel in files:
        if not rel.endswith(".py"):
            continue
        p = Path(rel)
        parts = p.parts
        if rel.startswith("tests/") and p.name.startswith("test_"):
            targets.add(rel)
            continue
        if rel.startswith("scripts/checks/"):
            for cand in (ROOT / "tests/governance").glob("test_*.py"):
                targets.add(cand.relative_to(ROOT).as_posix())
            continue
        if len(parts) >= 2 and parts[0] == "modules":
            mod = parts[1]
            stem = p.stem
            mod_dir = ROOT / "tests/unit" / mod
            # Prefer stem-matched tests when editing a specific module file, otherwise the module's unit dir.
            stem_hits = [
                cand.relative_to(ROOT).as_posix()
                for folder in (mod_dir, ROOT / "tests/unit")
                if folder.is_dir()
                for cand in folder.glob(f"test_*{stem}*.py")
            ]
            if stem_hits:
                targets.update(stem_hits)
            else:
                if mod_dir.is_dir():
                    targets.add(mod_dir.relative_to(ROOT).as_posix())
                for cand in (ROOT / "tests/unit").glob(f"test_*{mod}*.py"):
                    targets.add(cand.relative_to(ROOT).as_posix())
        elif parts and parts[0] in ("host", "kernel", "sdk", "vocabulary"):
            stem = p.stem
            for folder in (ROOT / "tests/unit", ROOT / "tests/platform", ROOT / "tests/governance"):
                if not folder.is_dir():
                    continue
                for cand in folder.glob(f"test_*{stem}*.py"):
                    targets.add(cand.relative_to(ROOT).as_posix())
            if parts[0] == "vocabulary" and (ROOT / "tests/unit/test_linkage_vocabulary.py").is_file():
                targets.add("tests/unit/test_linkage_vocabulary.py")
    return sorted(targets)


def map_vitest_targets(files: list[str]) -> list[str]:
    targets: set[str] = set()
    for rel in files:
        if not rel.endswith((".ts", ".tsx")):
            continue
        p = ROOT / rel
        if p.name.endswith((".test.ts", ".test.tsx")):
            targets.add(rel)
            continue
        # Look for sibling foo.test.ts / foo.test.tsx or module frontend tests.
        for suffix in (".test.ts", ".test.tsx"):
            sibling = p.with_name(p.stem + suffix)
            if sibling.is_file():
                targets.add(sibling.relative_to(ROOT).as_posix())
        parts = Path(rel).parts
        if len(parts) >= 3 and parts[0] == "modules" and parts[2] == "frontend":
            for cand in (ROOT / "modules" / parts[1] / "frontend").rglob("*.test.ts*"):
                targets.add(cand.relative_to(ROOT).as_posix())
    return sorted(targets)


def _run_step(label: str, cmd: list[str], cwd: Path = ROOT) -> tuple[bool, float]:
    t0 = time.monotonic()
    res = subprocess.run(cmd, cwd=cwd, env=_env(), capture_output=True, text=True, encoding="utf-8", errors="replace")
    elapsed = time.monotonic() - t0
    if res.returncode == 0:
        print(f"  PASS  {label} ({elapsed:.1f}s)")
        return True, elapsed
    print(f"  FAIL  {label} ({elapsed:.1f}s, exit {res.returncode})")
    combined = (res.stdout or "") + ("\n" + res.stderr if res.stderr else "")
    lines = [ln for ln in combined.splitlines() if ln.strip()]
    for ln in lines[-40:]:
        print("    " + ln)
    return False, elapsed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", help="Compare against git ref instead of working tree vs HEAD")
    parser.add_argument("--include-slow", action="store_true", help="Include @pytest.mark.slow process-spawning tests")
    parser.add_argument("--basetemp", default="output/pt-fast", help="Pytest basetemp directory (default output/pt-fast)")
    parser.add_argument("paths", nargs="*", help="Explicit file paths to check instead of git diff")
    args = parser.parse_args()

    files = [p.replace("\\", "/") for p in args.paths] if args.paths else _git_changed(args.base)
    if not files:
        print("fast_check: no changed files")
        return 0

    t_all = time.monotonic()
    py_exe = str(PYTHON if PYTHON.is_file() else sys.executable)
    ok = True

    py_files = [f for f in files if f.endswith(".py") and (ROOT / f).is_file()]
    if py_files:
        passed, _ = _run_step(f"ruff ({len(py_files)} file(s))", [py_exe, "-B", "-m", "ruff", "check", *py_files])
        ok = ok and passed

    if any(f.startswith("tests/") and f.endswith(".py") for f in files):
        passed, _ = _run_step("check_public_tests", [py_exe, "-B", "scripts/checks/check_public_tests.py", "--strict"])
        ok = ok and passed

    if any(
        f.endswith("entry.py") or f.startswith(("contracts/", "vocabulary/")) or "/public/" in f
        for f in files
    ):
        passed, _ = _run_step("contracts --check", [py_exe, "-B", "scripts/contracts/generate.py", "--check"])
        ok = ok and passed

    if any(
        f.startswith(("host/", "kernel/", "sdk/", "modules/", "web/src/")) and f.endswith((".py", ".ts", ".tsx"))
        for f in files
    ):
        passed, _ = _run_step("check_antipatterns", [py_exe, "-B", "scripts/checks/check_antipatterns.py", "--strict"])
        ok = ok and passed

    if any("/locales/" in f or f.endswith(".tsx") for f in files):
        passed, _ = _run_step("check_i18n", [py_exe, "-B", "scripts/checks/check_i18n.py", "--strict"])
        ok = ok and passed

    py_tests = map_python_tests(files)
    if py_tests:
        marker_expr = "not timing" if args.include_slow else "not slow and not timing"
        cmd = [
            py_exe, "-B", "-m", "pytest", *py_tests,
            "-m", marker_expr, "--tb=short", "-q",
            f"--basetemp={args.basetemp}",
        ]
        t0 = time.monotonic()
        res = subprocess.run(cmd, cwd=ROOT, env=_env(), capture_output=True, text=True, encoding="utf-8", errors="replace")
        elapsed = time.monotonic() - t0
        # Pytest exit code 5 means all collected tests in those targets were filtered out by -m slow/timing.
        if res.returncode in (0, 5):
            note = " (all slow/skipped; pass --include-slow to run)" if res.returncode == 5 else ""
            print(f"  PASS  pytest ({len(py_tests)} target(s), {elapsed:.1f}s){note}")
        else:
            ok = False
            print(f"  FAIL  pytest ({len(py_tests)} target(s), {elapsed:.1f}s, exit {res.returncode})")
            lines = [ln for ln in ((res.stdout or "") + "\n" + (res.stderr or "")).splitlines() if ln.strip()]
            for ln in lines[-50:]:
                print("    " + ln)

    web_tests = map_vitest_targets(files)
    if web_tests:
        npx = shutil.which("npx.cmd") or shutil.which("npx") or "npx"
        # Vitest runs from web/, so translate paths relative to web/.
        rel_web = [os.path.relpath(ROOT / f, ROOT / "web").replace("\\", "/") for f in web_tests]
        passed, _ = _run_step(f"vitest ({len(rel_web)} file(s))", [npx, "vitest", "run", *rel_web], cwd=ROOT / "web")
        ok = ok and passed

    total = time.monotonic() - t_all
    print(f"fast_check: {'PASS' if ok else 'FAIL'} in {total:.1f}s ({len(files)} changed file(s))")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
