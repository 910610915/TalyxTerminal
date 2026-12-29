"""Fast targeted development check: maps changed files to pure unit tests, matching Vitest specs, ruff,
Rust crate checks, and fast static/governance checks so mid-coding verification finishes in <60 seconds
and prints only failures.

Usage:
    python -B scripts/checks/fast_check.py                        # check working-tree changes vs HEAD
    python -B scripts/checks/fast_check.py --base main            # check changes since branch/ref
    python -B scripts/checks/fast_check.py --module chart         # check only changed files in a module (repeatable)
    python -B scripts/checks/fast_check.py path/a.py path/b.ts    # check explicit paths
    python -B scripts/checks/fast_check.py --include-slow         # include process-spawning @pytest.mark.slow tests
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

_PLATFORM_PREFIXES = (
    "desktop/",
    "host/",
    "kernel/",
    "sdk/",
    "vocabulary/",
    "contracts/",
    "web/src/",
    "tests/unit/platform/",
    "tests/platform/",
    "tests/governance/",
)
_PLATFORM_UNIT_KEYWORDS = (
    "platform",
    "linkage_vocabulary",
    "updates",
    "workspace",
    "ws_limits",
    "desktop",
    "proxy",
    "antipattern",
)
_DECLARATION_STEM_PARTS = ("public", "decl", "contract", "schema", "action", "input", "result")


def _env() -> dict[str, str]:
    tmp = OUTPUT / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    return {
        **os.environ,
        "TEMP": str(tmp),
        "TMP": str(tmp),
        "UV_CACHE_DIR": str(OUTPUT / "uv-cache"),
        "npm_config_cache": str(OUTPUT / "npm-cache"),
        "CARGO_TARGET_DIR": str(OUTPUT / "cargo-target"),
        "PYTHONUTF8": "1",
    }


def _find_cargo() -> str | None:
    found = shutil.which("cargo")
    if found:
        return found
    exe = "cargo.exe" if sys.platform == "win32" else "cargo"
    cand = Path.home() / ".cargo" / "bin" / exe
    return str(cand) if cand.is_file() else None


def _cargo_has_clippy(cargo: str) -> bool:
    res = subprocess.run(
        [cargo, "clippy", "--version"],
        cwd=ROOT,
        env=_env(),
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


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


def matches_module(rel: str, module_name: str) -> bool:
    """True when `rel` belongs to `module_name` (a module id, 'platform', or a scripts area)."""
    rel = rel.replace("\\", "/")
    mod = module_name.strip().lower()
    if not mod:
        return False
    p = Path(rel)
    if mod == "platform":
        if rel.startswith(_PLATFORM_PREFIXES):
            return True
        return p.parent == Path("tests/unit") and any(kw in p.stem.lower() for kw in _PLATFORM_UNIT_KEYWORDS)
    if mod == "scripts":
        return rel.startswith("scripts/")
    if mod in ("release", "acceptance", "checks"):
        return rel.startswith(f"scripts/{mod}/")
    if rel.startswith("crates/") and len(p.parts) >= 2:
        if mod in p.parts[1].lower().split("_"):
            return True
    if rel.startswith((f"modules/{mod}/", f"tests/unit/{mod}/", f"tests/fixtures/{mod}/")):
        return True
    if p.parent in (Path("tests/unit"), Path("tests/platform")) and mod in p.stem.lower():
        return True
    return False


def needs_contract_check(files: list[str], root: Path = ROOT) -> bool:
    """True when changed files may affect generated public contracts or clients."""
    for rel in files:
        if rel.startswith(("contracts/", "vocabulary/", "host/platform/")):
            return True
        if "/public/" in rel or rel.endswith("talyx.module.json"):
            return True
        if rel.startswith("modules/") and rel.endswith(".py") and "/tests/" not in rel:
            p = Path(rel)
            if p.name == "entry.py" or any(part in p.stem.lower() for part in _DECLARATION_STEM_PARTS):
                return True
            full = root / rel
            if full.is_file():
                try:
                    text = full.read_text(encoding="utf-8-sig", errors="replace")
                except OSError:
                    text = ""
                if "talyx_sdk.declare" in text or "BaseModel" in text:
                    return True
    return False


def needs_manifest_tests(files: list[str], root: Path = ROOT) -> bool:
    """True when changed files may affect module manifests, AI guides/docs, or declared AI actions."""
    if needs_contract_check(files, root):
        return True
    for rel in files:
        if rel.endswith(("talyx.module.json", "GUIDE.md", "contract.json")):
            return True
        if rel.startswith(("contracts/", "host/public/")):
            return True
        if rel.startswith("modules/") and ("/docs/" in rel or "/public/" in rel or rel.endswith("entry.py")):
            return True
    return False


def map_rust_crates(files: list[str], root: Path = ROOT) -> list[Path]:
    """Return sorted Cargo.toml paths for any crates under ``crates/`` touched by ``files``."""
    found: set[Path] = set()
    for rel in files:
        if not rel.startswith("crates/"):
            continue
        parts = Path(rel).parts
        if len(parts) < 2:
            continue
        manifest = root / "crates" / parts[1] / "Cargo.toml"
        if manifest.is_file():
            found.add(manifest)
    return sorted(found)


def map_python_tests(files: list[str], root: Path = ROOT) -> list[str]:
    targets: set[str] = set()
    if needs_manifest_tests(files, root):
        for gov in ("tests/governance/test_manifests.py", "tests/governance/test_ai_declarations.py"):
            if (root / gov).is_file():
                targets.add(gov)

    for rel in files:
        if rel.startswith("desktop/"):
            for cand_rel in (
                "tests/platform/test_desktop.py",
                "tests/unit/platform/test_desktop_lifecycle.py",
                "tests/unit/platform/test_desktop_channel.py",
                "tests/unit/platform/test_updates.py",
                "tests/unit/test_updates.py",
            ):
                if (root / cand_rel).is_file():
                    targets.add(cand_rel)
            continue
        if not rel.endswith(".py"):
            continue
        p = Path(rel)
        parts = p.parts
        if rel.startswith("tests/") and p.name.startswith("test_"):
            targets.add(rel)
            continue
        if rel.startswith("scripts/checks/"):
            for cand in (root / "tests/governance").glob("test_*.py"):
                targets.add(cand.relative_to(root).as_posix())
            continue
        if len(parts) >= 2 and parts[0] == "modules":
            mod = parts[1]
            stem = p.stem
            mod_dir = root / "tests/unit" / mod
            stem_hits: list[str] = []
            if stem and stem != "__init__":
                if mod_dir.is_dir():
                    stem_hits.extend(
                        cand.relative_to(root).as_posix()
                        for cand in mod_dir.rglob(f"test_*{stem}*.py")
                    )
                for cand in (root / "tests/unit").glob(f"test_*{mod}*.py"):
                    if stem in cand.stem:
                        stem_hits.append(cand.relative_to(root).as_posix())
            if stem_hits:
                targets.update(stem_hits)
            else:
                if mod_dir.is_dir():
                    targets.add(mod_dir.relative_to(root).as_posix())
                for cand in (root / "tests/unit").glob(f"test_*{mod}*.py"):
                    targets.add(cand.relative_to(root).as_posix())
        elif parts and parts[0] in ("host", "kernel", "sdk", "vocabulary"):
            area = parts[0]
            stem = p.stem
            plat_unit = root / "tests/unit/platform"
            hits: set[str] = set()
            if stem and stem != "__init__":
                for folder in (plat_unit, root / "tests/platform", root / "tests/governance"):
                    if not folder.is_dir():
                        continue
                    for cand in folder.glob(f"test_*{stem}*.py"):
                        hits.add(cand.relative_to(root).as_posix())
                for prefix in (area, "platform"):
                    for cand in (root / "tests/unit").glob(f"test_*{prefix}*.py"):
                        if stem in cand.stem:
                            hits.add(cand.relative_to(root).as_posix())
            if area == "vocabulary":
                for cand_rel in (
                    "tests/unit/platform/test_linkage_vocabulary.py",
                    "tests/unit/test_linkage_vocabulary.py",
                ):
                    if (root / cand_rel).is_file():
                        hits.add(cand_rel)
            if not hits:
                if plat_unit.is_dir():
                    hits.add("tests/unit/platform")
                for pattern in (f"test_*{area}*.py", "test_*platform*.py"):
                    for cand in (root / "tests/unit").glob(pattern):
                        hits.add(cand.relative_to(root).as_posix())
                if not hits and (root / "tests/platform").is_dir():
                    hits.add("tests/platform")
            targets.update(hits)
    return sorted(targets)


def map_vitest_targets(files: list[str], root: Path = ROOT) -> list[str]:
    targets: set[str] = set()
    for rel in files:
        if rel.startswith("desktop/") or not rel.endswith((".ts", ".tsx")):
            continue
        p = root / rel
        if p.name.endswith((".test.ts", ".test.tsx")):
            targets.add(rel)
            continue
        for suffix in (".test.ts", ".test.tsx"):
            sibling = p.with_name(p.stem + suffix)
            if sibling.is_file():
                targets.add(sibling.relative_to(root).as_posix())
        parts = Path(rel).parts
        if len(parts) >= 3 and parts[0] == "modules" and parts[2] == "frontend":
            for cand in (root / "modules" / parts[1] / "frontend").rglob("*.test.ts*"):
                targets.add(cand.relative_to(root).as_posix())
    return sorted(targets)


def _run_step(label: str, cmd: list[str], cwd: Path = ROOT, *, show_warnings: bool = False) -> tuple[bool, float]:
    t0 = time.monotonic()
    res = subprocess.run(cmd, cwd=cwd, env=_env(), capture_output=True, text=True, encoding="utf-8", errors="replace")
    elapsed = time.monotonic() - t0
    if res.returncode == 0:
        print(f"  PASS  {label} ({elapsed:.1f}s)")
        if show_warnings:
            warns = [ln for ln in (res.stdout or "").splitlines() if ln.startswith("[WARN:")]
            for ln in warns[:15]:
                print("    " + ln)
            if len(warns) > 15:
                print(f"    ... and {len(warns) - 15} more warning(s)")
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
    parser.add_argument(
        "--module",
        action="append",
        default=[],
        dest="modules",
        help="Check only changed files belonging to this module/area (repeatable, e.g. --module chart)",
    )
    parser.add_argument("--include-slow", action="store_true", help="Include @pytest.mark.slow process-spawning tests")
    parser.add_argument("--basetemp", default="output/pt-fast", help="Pytest basetemp directory (default output/pt-fast)")
    parser.add_argument("paths", nargs="*", help="Explicit file paths to check instead of git diff")
    args = parser.parse_args()

    files = [p.replace("\\", "/") for p in args.paths] if args.paths else _git_changed(args.base)
    if args.modules:
        files = [f for f in files if any(matches_module(f, m) for m in args.modules)]
    if not files:
        scope_note = f" matching --module {','.join(args.modules)}" if args.modules else ""
        print(f"fast_check: no changed files{scope_note}")
        return 0

    t_all = time.monotonic()
    py_exe = str(PYTHON if PYTHON.is_file() else sys.executable)
    ok = True
    warned_zero_tests = False

    py_files = [f for f in files if f.endswith(".py") and (ROOT / f).is_file()]
    if py_files:
        passed, _ = _run_step(f"ruff ({len(py_files)} file(s))", [py_exe, "-B", "-m", "ruff", "check", *py_files])
        ok = ok and passed

    test_py_files = [f for f in files if f.startswith("tests/") and f.endswith(".py") and (ROOT / f).is_file()]
    if test_py_files:
        cmd_pub = [py_exe, "-B", "scripts/checks/check_public_tests.py", "--strict", *test_py_files]
        passed, _ = _run_step(f"check_public_tests ({len(test_py_files)} file(s))", cmd_pub)
        ok = ok and passed

    if needs_contract_check(files):
        passed, _ = _run_step("contracts --check", [py_exe, "-B", "scripts/contracts/generate.py", "--check"])
        ok = ok and passed

    prod_files = [
        f
        for f in files
        if f.startswith(("desktop/src/", "host/", "kernel/", "sdk/", "modules/", "vocabulary/", "contracts/", "examples/", "web/src/"))
        and f.endswith((".py", ".ts", ".tsx"))
    ]
    if prod_files or any(f.endswith("talyx.module.json") for f in files):
        passed, _ = _run_step("check_boundaries", [py_exe, "-B", "scripts/checks/check_boundaries.py", "--strict"])
        ok = ok and passed

    if prod_files:
        passed, _ = _run_step("check_antipatterns", [py_exe, "-B", "scripts/checks/check_antipatterns.py", "--strict"])
        ok = ok and passed
        ratchet_cmd = [py_exe, "-B", "scripts/checks/check_ratchet.py", "--strict"]
        if any(f.endswith(".py") for f in prod_files):
            ratchet_cmd.append("--pyright")
        ratchet_cmd.extend(prod_files)
        passed, _ = _run_step(f"check_ratchet ({len(prod_files)} file(s))", ratchet_cmd, show_warnings=True)
        ok = ok and passed
        if any(not f.startswith("desktop/") and f.endswith((".ts", ".tsx")) for f in prod_files):
            ts_cache = str(OUTPUT / "tmp" / "web-typecheck.tsbuildinfo")
            passed, _ = _run_step("web typecheck (incremental)", ["node", "web/scripts/typecheck.mjs", "--incremental", ts_cache])
            ok = ok and passed

    if any(
        "/locales/" in f or f.endswith(".tsx") or (f.startswith("desktop/src/") and f.endswith(".ts"))
        for f in files
    ):
        i18n_cmd = [py_exe, "-B", "scripts/checks/check_i18n.py", "--strict"]
        if args.modules:
            valid_owners = [
                m.strip().lower()
                for m in args.modules
                if m.strip().lower() == "platform" or (ROOT / "modules" / m.strip().lower()).is_dir()
            ]
            for owner in valid_owners:
                i18n_cmd.extend(["--owner", owner])
        passed, _ = _run_step("check_i18n", i18n_cmd)
        ok = ok and passed

    desktop_changed = any(f.startswith("desktop/") or f == "web/src/kernel/desktop.d.ts" for f in files)
    if desktop_changed and (ROOT / "desktop" / "package.json").is_file():
        npm = shutil.which("npm.cmd") or shutil.which("npm") or "npm"
        passed, _ = _run_step("desktop typecheck", [npm, "run", "typecheck"], cwd=ROOT / "desktop")
        ok = ok and passed
        passed, _ = _run_step("desktop test", [npm, "test"], cwd=ROOT / "desktop")
        ok = ok and passed

    rust_crates = map_rust_crates(files)
    if rust_crates:
        cargo = _find_cargo()
        if cargo is None:
            print("  FAIL  cargo not found on PATH or ~/.cargo/bin (needed for changed crates)")
            ok = False
        else:
            has_clippy = _cargo_has_clippy(cargo)
            for manifest in rust_crates:
                crate_name = manifest.parent.name
                if has_clippy:
                    passed, _ = _run_step(
                        f"cargo clippy ({crate_name})",
                        [cargo, "clippy", "--manifest-path", str(manifest), "--all-targets", "--", "-D", "clippy::correctness"],
                    )
                else:
                    passed, _ = _run_step(
                        f"cargo check ({crate_name})",
                        [cargo, "check", "--manifest-path", str(manifest), "--all-targets"],
                    )
                ok = ok and passed
                passed, _ = _run_step(
                    f"cargo test ({crate_name})",
                    [cargo, "test", "--manifest-path", str(manifest)],
                )
                ok = ok and passed

    py_tests = map_python_tests(files)
    if py_tests:
        marker_expr = "not timing" if args.include_slow else "not slow and not timing"
        use_parallel = any((ROOT / t).is_dir() for t in py_tests) or len(py_tests) >= 4
        cmd = [
            py_exe, "-B", "-m", "pytest", *py_tests,
            *(["-n", "4"] if use_parallel else []),
            "-m", marker_expr, "--tb=short", "-q",
            f"--basetemp={args.basetemp}",
        ]
        t0 = time.monotonic()
        res = subprocess.run(cmd, cwd=ROOT, env=_env(), capture_output=True, text=True, encoding="utf-8", errors="replace")
        elapsed = time.monotonic() - t0
        if res.returncode == 0:
            print(f"  PASS  pytest ({len(py_tests)} target(s), {elapsed:.1f}s)")
        elif res.returncode == 5:
            warned_zero_tests = True
            print(
                f"  SKIP/WARN  pytest ({len(py_tests)} target(s), {elapsed:.1f}s): "
                "0 fast tests ran; pass --include-slow to run slow tests"
            )
        else:
            ok = False
            print(f"  FAIL  pytest ({len(py_tests)} target(s), {elapsed:.1f}s, exit {res.returncode})")
            lines = [ln for ln in ((res.stdout or "") + "\n" + (res.stderr or "")).splitlines() if ln.strip()]
            for ln in lines[-50:]:
                print("    " + ln)

    web_tests = map_vitest_targets(files)
    if web_tests:
        npx = shutil.which("npx.cmd") or shutil.which("npx") or "npx"
        rel_web = [os.path.relpath(ROOT / f, ROOT / "web").replace("\\", "/") for f in web_tests]
        passed, _ = _run_step(f"vitest ({len(rel_web)} file(s))", [npx, "vitest", "run", *rel_web], cwd=ROOT / "web")
        ok = ok and passed

    total = time.monotonic() - t_all
    if not ok:
        verdict = "FAIL"
    elif warned_zero_tests:
        verdict = "PASS (WARN: 0 fast tests ran)"
    else:
        verdict = "PASS"
    print(f"fast_check: {verdict} in {total:.1f}s ({len(files)} changed file(s))")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
