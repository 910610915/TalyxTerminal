"""Build, fetch, sanitize-verify, and license-check the Quant Rust strategy engine.

Produces ``modules/quant/native/strategy_engine/_talyx_quant_engine.<abi>.pyd`` (Windows) or
``.so`` (POSIX) directly inside the program payload — never inside ``.venv`` — so ``dependencies.json``
and user Quant package overlays stay untouched across updates.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CRATE_REL = Path("crates") / "talyx_quant_engine"
NATIVE_ENGINE_REL = Path("modules") / "quant" / "native" / "strategy_engine"
DEFAULT_TARGET_REL = Path("output") / "cargo-target"
EXPECTED_ABI_VERSION = 2
DEFAULT_FETCH_URL_ENV = "TALYX_QUANT_ENGINE_URL"


def compute_source_hash(crate_dir: Path | None = None) -> str:
    """Delegate to ``native_bridge.compute_local_source_hash`` (single source of truth including ``build.rs``)."""
    root_str = str(ROOT)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    from modules.quant.native.strategy_engine.native_bridge import compute_local_source_hash

    target = (crate_dir or (ROOT / CRATE_REL)).resolve()
    digest = compute_local_source_hash(target)
    if digest is None:
        raise FileNotFoundError(f"Rust crate manifest not found under {target}")
    return digest


def expected_binary_name(python_exe: Path | None = None) -> str:
    """Return the platform-specific Python extension filename (e.g. ``_talyx_quant_engine.cp313-win_amd64.pyd``)."""
    suffix: str | None = None
    if python_exe is not None and Path(python_exe).resolve() != Path(sys.executable).resolve():
        out = subprocess.check_output(
            [str(python_exe), "-I", "-c", "import sysconfig; print(sysconfig.get_config_var('EXT_SUFFIX') or '')"],
            text=True,
        ).strip()
        suffix = out or None
    if suffix is None:
        raw = sysconfig.get_config_var("EXT_SUFFIX")
        suffix = str(raw) if raw else (".pyd" if os.name == "nt" else ".so")
    return f"_talyx_quant_engine{suffix}"


def find_cargo() -> Path:
    """Locate ``cargo`` on PATH or under ``$USERPROFILE/.cargo/bin``."""
    found = shutil.which("cargo")
    if found:
        # Keep the cargo filename when the Rustup proxy is a symlink.
        return Path(found).absolute()
    exe_name = "cargo.exe" if os.name == "nt" else "cargo"
    candidate = Path.home() / ".cargo" / "bin" / exe_name
    if candidate.is_file():
        return candidate.absolute()
    raise FileNotFoundError(f"Rust cargo executable not found on PATH or at {candidate}")


def _remap_pairs(repo_root: Path, cargo_target_dir: Path, extra_roots: Sequence[Path]) -> list[tuple[str, str]]:
    """Build deterministic ``--remap-path-prefix`` pairs ordered short-prefix-first (rustc last-match wins)."""
    home = Path(os.environ.get("USERPROFILE") or Path.home()).resolve()
    cargo_home = Path(os.environ.get("CARGO_HOME") or (home / ".cargo")).resolve()
    rustup_home = Path(os.environ.get("RUSTUP_HOME") or (home / ".rustup")).resolve()

    raw: dict[str, str] = {}
    entries: list[tuple[Path, str]] = [
        (home, "/user"),
        (cargo_home, "/cargo"),
        (rustup_home, "/rustup"),
        (repo_root.resolve(), "/repo"),
        (cargo_target_dir.resolve(), "/target"),
    ]
    for idx, extra in enumerate(extra_roots):
        entries.append((extra.resolve(), f"/workspace{idx}"))

    for folder, alias in entries:
        key = str(folder)
        raw[key] = alias
    return sorted(raw.items(), key=lambda item: (len(item[0]), item[0]))


def build_sanitized_rustflags_list(
    repo_root: Path,
    cargo_target_dir: Path,
    *,
    extra_roots: Sequence[Path] = (),
) -> list[str]:
    """Return individual rustc flag tokens with ordered ``--remap-path-prefix`` rules and Windows ``/PDBALTPATH``."""
    flags = [f"--remap-path-prefix={src}={dst}" for src, dst in _remap_pairs(repo_root, cargo_target_dir, extra_roots)]
    if os.name == "nt":
        flags.extend(("-C", "link-arg=/PDBALTPATH:%_PDB%"))
    return flags


def build_sanitized_encoded_rustflags(
    repo_root: Path,
    cargo_target_dir: Path,
    *,
    extra_roots: Sequence[Path] = (),
) -> str:
    """Return ``CARGO_ENCODED_RUSTFLAGS`` (0x1f-delimited, safe for paths containing spaces)."""
    return "\x1f".join(build_sanitized_rustflags_list(repo_root, cargo_target_dir, extra_roots=extra_roots))


def build_sanitized_rustflags(
    repo_root: Path,
    cargo_target_dir: Path,
    *,
    extra_roots: Sequence[Path] = (),
) -> str:
    """Return space-joined sanitized flags (prefer ``build_sanitized_encoded_rustflags`` for Cargo env)."""
    return " ".join(build_sanitized_rustflags_list(repo_root, cargo_target_dir, extra_roots=extra_roots))


def verify_sanitized_binary(
    binary_path: Path,
    repo_root: Path = ROOT,
    *,
    extra_roots: Sequence[Path] = (),
) -> list[str]:
    """Scan a compiled native binary for leaked machine names, user profile paths, or repo paths."""
    data = binary_path.read_bytes()
    names: set[str] = set()
    computer = os.environ.get("COMPUTERNAME")
    if computer:
        names.add(computer)
    roots = [Path(os.environ.get("USERPROFILE") or Path.home()).resolve(), repo_root.resolve(), *(p.resolve() for p in extra_roots)]
    for folder in roots:
        text = str(folder)
        names |= {text, text.replace("\\", "/"), text.replace("\\", "\\\\")}

    violations: list[str] = []
    for name in sorted(names):
        for enc_label, needle in (("utf8", name.encode("utf-8")), ("utf16le", name.encode("utf-16-le"))):
            if re.search(re.escape(needle), data, re.I):
                violations.append(f"{binary_path.name}: leaked private string ({enc_label}): {name}")
    return violations


def _compiled_library_path(cargo_target_dir: Path) -> Path:
    release_dir = cargo_target_dir / "release"
    if os.name == "nt":
        return release_dir / "talyx_quant_engine.dll"
    if sys.platform == "darwin":
        return release_dir / "libtalyx_quant_engine.dylib"
    return release_dir / "libtalyx_quant_engine.so"


def _atomic_copy(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=dst.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(src, tmp_path)
        os.replace(tmp_path, dst)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return dst


def build_engine(
    *,
    repo_root: Path = ROOT,
    python_exe: Path | None = None,
    dest_dir: Path | None = None,
    cargo_target_dir: Path | None = None,
    verify_sanitized: bool = True,
) -> Path:
    """Compile ``crates/talyx_quant_engine`` in release mode and install the sanitized ``.pyd``/``.so``."""
    repo = repo_root.resolve()
    crate_dir = repo / CRATE_REL
    manifest = crate_dir / "Cargo.toml"
    if not manifest.is_file():
        raise FileNotFoundError(f"Rust crate manifest not found: {manifest}")

    cargo = find_cargo()
    py = (python_exe or Path(sys.executable)).resolve()
    target_dir = (cargo_target_dir or (ROOT / DEFAULT_TARGET_REL)).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    temp_dir = target_dir.parent / "tmp"
    temp_dir.mkdir(parents=True, exist_ok=True)

    extra_roots = [ROOT] if repo != ROOT.resolve() else []
    env = dict(os.environ)
    env["CARGO_TARGET_DIR"] = str(target_dir)
    env["PYO3_PYTHON"] = str(py)
    env["TEMP"] = str(temp_dir)
    env["TMP"] = str(temp_dir)
    env.pop("RUSTFLAGS", None)
    env["CARGO_ENCODED_RUSTFLAGS"] = build_sanitized_encoded_rustflags(repo, target_dir, extra_roots=extra_roots)
    cargo_bin = str(cargo.parent)
    if cargo_bin not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = f"{cargo_bin}{os.pathsep}{env.get('PATH', '')}"

    subprocess.run(
        [str(cargo), "build", "--release", "--locked", "--manifest-path", str(manifest), "--features", "extension-module"],
        cwd=crate_dir,
        env=env,
        check=True,
    )

    compiled = _compiled_library_path(target_dir)
    if not compiled.is_file():
        raise FileNotFoundError(f"Compiled engine artifact missing: {compiled}")

    out_dir = (dest_dir or (repo / NATIVE_ENGINE_REL)).resolve()
    out_path = _atomic_copy(compiled, out_dir / expected_binary_name(py))

    if verify_sanitized:
        leaks = verify_sanitized_binary(out_path, repo, extra_roots=extra_roots)
        if leaks:
            out_path.unlink(missing_ok=True)
            raise RuntimeError("Sanitization check failed:\n" + "\n".join(leaks))

    return out_path


# ── SPDX expression evaluator & license policy checker ────────────────────────

_SPDX_TOKEN_RE = re.compile(r"\(|\)|\bAND\b|\bOR\b|/|[^\s()/]+")


def _tokenize_spdx(expr: str) -> list[str]:
    raw = _SPDX_TOKEN_RE.findall(expr.strip())
    merged: list[str] = []
    idx = 0
    while idx < len(raw):
        tok = raw[idx]
        if tok == "WITH" and merged and idx + 1 < len(raw):
            merged[-1] = f"{merged[-1]} WITH {raw[idx + 1]}"
            idx += 2
            continue
        merged.append("OR" if tok == "/" else tok)
        idx += 1
    return merged


def eval_spdx_expression(expr: str, allowed: frozenset[str]) -> bool:
    """Evaluate an SPDX license expression against an allowlist (supports ``OR``, ``AND``, ``/``, ``WITH``, ``()``)."""
    tokens = _tokenize_spdx(expr)
    if not tokens:
        return False
    pos = 0

    def parse_or() -> bool:
        nonlocal pos
        val = parse_and()
        while pos < len(tokens) and tokens[pos] == "OR":
            pos += 1
            rhs = parse_and()
            val = val or rhs
        return val

    def parse_and() -> bool:
        nonlocal pos
        val = parse_atom()
        while pos < len(tokens) and tokens[pos] == "AND":
            pos += 1
            rhs = parse_atom()
            val = val and rhs
        return val

    def parse_atom() -> bool:
        nonlocal pos
        if pos >= len(tokens):
            return False
        tok = tokens[pos]
        if tok == "(":
            pos += 1
            val = parse_or()
            if pos < len(tokens) and tokens[pos] == ")":
                pos += 1
            return val
        pos += 1
        return tok in allowed

    result = parse_or()
    return result and pos == len(tokens)


def _check_cargo_toml_wildcards(cargo_toml: Path) -> list[str]:
    doc = tomllib.loads(cargo_toml.read_text(encoding="utf-8"))
    violations: list[str] = []
    for section in ("dependencies", "dev-dependencies", "build-dependencies"):
        deps = doc.get(section)
        if not isinstance(deps, dict):
            continue
        for name, spec in deps.items():
            ver = spec if isinstance(spec, str) else (spec.get("version") if isinstance(spec, dict) else None)
            if isinstance(ver, str) and "*" in ver:
                violations.append(f"Cargo.toml [{section}] {name} uses wildcard version {ver!r}")
    return violations


def _check_lock_sources(cargo_lock: Path, allowed_registries: set[str], allowed_git: set[str]) -> list[str]:
    lock = tomllib.loads(cargo_lock.read_text(encoding="utf-8"))
    violations: list[str] = []
    for pkg in lock.get("package", []):
        source = pkg.get("source")
        if source is None:
            continue
        if source.startswith("registry+"):
            reg = source.removeprefix("registry+")
            if reg not in allowed_registries:
                violations.append(f"{pkg['name']} {pkg['version']}: disallowed registry {reg}")
        elif source.startswith("git+"):
            if source not in allowed_git:
                violations.append(f"{pkg['name']} {pkg['version']}: disallowed git source {source}")
        else:
            violations.append(f"{pkg['name']} {pkg['version']}: unknown source {source}")
    return violations


def check_licenses(crate_dir: Path | None = None) -> dict[str, Any]:
    """Audit ``Cargo.toml``, ``Cargo.lock``, and transitive crate licenses against ``deny.toml``."""
    root = (crate_dir or (ROOT / CRATE_REL)).resolve()
    deny_path = root / "deny.toml"
    manifest_path = root / "Cargo.toml"
    lock_path = root / "Cargo.lock"

    deny = tomllib.loads(deny_path.read_text(encoding="utf-8"))
    allowed_licenses = frozenset(deny.get("licenses", {}).get("allow", ()))
    allowed_registries = set(deny.get("sources", {}).get("allow-registry", ()))
    allowed_git = set(deny.get("sources", {}).get("allow-git", ()))

    violations: list[str] = []
    if deny.get("bans", {}).get("wildcards") == "deny":
        violations.extend(_check_cargo_toml_wildcards(manifest_path))
    if lock_path.is_file():
        violations.extend(_check_lock_sources(lock_path, allowed_registries, allowed_git))

    cargo = find_cargo()
    raw = subprocess.check_output(
        [str(cargo), "metadata", "--format-version", "1", "--locked", "--manifest-path", str(manifest_path)],
        cwd=root,
        text=True,
    )
    meta = json.loads(raw)
    packages = meta.get("packages", [])
    for pkg in packages:
        name = f"{pkg.get('name')} {pkg.get('version')}"
        lic = pkg.get("license")
        if not lic:
            lic_file = pkg.get("license_file")
            violations.append(f"{name}: missing SPDX license field (license_file={lic_file!r})")
            continue
        if not eval_spdx_expression(str(lic), allowed_licenses):
            violations.append(f"{name}: disallowed license expression {lic!r}")

    return {
        "checked": len(packages),
        "allowedLicenses": sorted(allowed_licenses),
        "violations": violations,
    }


# ── Prebuilt artifact fetch with mandatory SHA-256 + source-hash check ────────


def _is_url(source: str) -> bool:
    parsed = urllib.parse.urlparse(source)
    return parsed.scheme in ("http", "https", "file")


def _join_source(source: str, rel: str) -> str:
    if _is_url(source):
        return source.rstrip("/") + "/" + rel.lstrip("/")
    return str((Path(source) / rel).resolve())


def _read_bytes_from(location: str, *, timeout: int) -> bytes:
    if _is_url(location):
        with urllib.request.urlopen(location, timeout=timeout) as resp:  # noqa: S310 - controlled release/local URL
            return resp.read()
    return Path(location).read_bytes()


def _try_read_text(location: str, *, timeout: int) -> str | None:
    try:
        return _read_bytes_from(location, timeout=timeout).decode("utf-8")
    except (FileNotFoundError, OSError, urllib.error.URLError, ValueError):
        return None


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _resolve_fetch_spec(
    source: str,
    source_hash: str,
    binary_name: str,
    explicit_sha256: str | None,
    timeout: int,
) -> tuple[str, str]:
    """Return ``(artifact_location, expected_sha256)`` from manifest, sidecar, or explicit hash."""
    prefix = source_hash[:12]
    for manifest_rel in (f"{prefix}/manifest.json", "manifest.json"):
        raw = _try_read_text(_join_source(source, manifest_rel), timeout=timeout)
        if raw is None:
            continue
        manifest = json.loads(raw)
        declared_hash = manifest.get("sourceHash")
        if declared_hash and declared_hash != source_hash:
            raise ValueError(
                f"Prebuilt manifest sourceHash mismatch: manifest={declared_hash[:12]}, local={source_hash[:12]}"
            )
        artifacts = manifest.get("artifacts") or {}
        entry = artifacts.get(binary_name)
        if isinstance(entry, dict) and entry.get("sha256"):
            rel_url = str(entry.get("url") or entry.get("path") or binary_name)
            loc = rel_url if _is_url(rel_url) else _join_source(
                _join_source(source, prefix) if manifest_rel.startswith(prefix) else source,
                rel_url,
            )
            return loc, str(entry["sha256"]).strip().lower()

    for rel in (f"{prefix}/{binary_name}", binary_name):
        sha_text = _try_read_text(_join_source(source, f"{rel}.sha256"), timeout=timeout)
        if sha_text is not None:
            expected = sha_text.strip().split()[0].lower()
            return _join_source(source, rel), expected

    if explicit_sha256:
        return _join_source(source, f"{prefix}/{binary_name}"), explicit_sha256.strip().lower()

    raise ValueError(
        f"No SHA-256 verification metadata found at {source!r} for {binary_name}; "
        "refusing to install unverified native binary."
    )


def _verify_staged_binary_load(staged: Path, expected_source_hash: str, python_exe: Path) -> None:
    """Verify the staged ``.pyd``/``.so`` imports cleanly and matches ABI version + source hash."""
    script = (
        "import importlib.util, pathlib, sys; "
        "p = pathlib.Path(sys.argv[1]); "
        "spec = importlib.util.spec_from_file_location('_talyx_quant_engine', p); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "abi = int(mod.abi_version()); sh = str(mod.source_hash()); "
        "assert abi == int(sys.argv[2]), f'ABI mismatch: {abi} != {sys.argv[2]}'; "
        "assert sh == sys.argv[3], f'source_hash mismatch: {sh[:12]} != {sys.argv[3][:12]}'"
    )
    subprocess.run(
        [str(python_exe), "-I", "-B", "-c", script, str(staged), str(EXPECTED_ABI_VERSION), expected_source_hash],
        check=True,
        capture_output=True,
        text=True,
    )


def fetch_prebuilt(
    *,
    repo_root: Path = ROOT,
    source: str | None = None,
    dest_dir: Path | None = None,
    python_exe: Path | None = None,
    expected_sha256: str | None = None,
    verify_load: bool = True,
    timeout: int = 60,
) -> Path:
    """Download a prebuilt Quant engine binary, enforce SHA-256 + source-hash checks, and install atomically."""
    resolved_source = source or os.environ.get(DEFAULT_FETCH_URL_ENV)
    if not resolved_source:
        raise ValueError(
            f"Prebuilt source not specified. Pass --source <url_or_dir> or set {DEFAULT_FETCH_URL_ENV}."
        )
    repo = repo_root.resolve()
    py = (python_exe or Path(sys.executable)).resolve()
    src_hash = compute_source_hash(repo / CRATE_REL)
    binary_name = expected_binary_name(py)
    artifact_loc, want_sha = _resolve_fetch_spec(resolved_source, src_hash, binary_name, expected_sha256, timeout)
    if explicit := (expected_sha256.strip().lower() if expected_sha256 else None):
        if explicit != want_sha:
            raise ValueError(f"Explicit --sha256 ({explicit[:12]}) disagrees with source metadata ({want_sha[:12]})")

    raw = _read_bytes_from(artifact_loc, timeout=timeout)
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != want_sha:
        raise ValueError(f"SHA-256 mismatch for {binary_name}: expected {want_sha}, got {actual_sha}")

    out_dir = (dest_dir or (repo / NATIVE_ENGINE_REL)).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{binary_name}.", suffix=Path(binary_name).suffix, dir=out_dir)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_bytes(raw)
        if verify_load:
            _verify_staged_binary_load(tmp_path, src_hash, py)
        target = out_dir / binary_name
        os.replace(tmp_path, target)
        return target
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--build", action="store_true", help="Build sanitized release .pyd/.so from crates/talyx_quant_engine")
    group.add_argument("--fetch", action="store_true", help="Fetch SHA-256 verified prebuilt .pyd/.so for local source hash")
    group.add_argument("--check-licenses", action="store_true", help="Audit Cargo.lock and transitive crate licenses against deny.toml")
    group.add_argument("--source-hash", action="store_true", help="Print the deterministic local Rust crate source SHA-256")
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    parser.add_argument("--crate-dir", type=Path, default=None)
    parser.add_argument("--python", type=Path, default=None)
    parser.add_argument("--dest", type=Path, default=None)
    parser.add_argument("--target-dir", type=Path, default=None)
    parser.add_argument("--source", type=str, default=None, help="Base URL or local directory for --fetch")
    parser.add_argument("--sha256", type=str, default=None, help="Expected artifact SHA-256 for --fetch")
    parser.add_argument("--skip-sanitize-check", action="store_true")
    parser.add_argument("--skip-load-check", action="store_true")
    args = parser.parse_args(argv)

    if args.source_hash:
        print(compute_source_hash(args.crate_dir or (args.repo_root / CRATE_REL)))
        return 0
    if args.check_licenses:
        report = check_licenses(args.crate_dir or (args.repo_root / CRATE_REL))
        print(json.dumps(report, indent=2))
        return 1 if report["violations"] else 0
    if args.build:
        out = build_engine(
            repo_root=args.repo_root,
            python_exe=args.python,
            dest_dir=args.dest,
            cargo_target_dir=args.target_dir,
            verify_sanitized=not args.skip_sanitize_check,
        )
        print(f"Built {out} ({out.stat().st_size:,} bytes, sha256={_file_sha256(out)[:16]})")
        return 0
    out = fetch_prebuilt(
        repo_root=args.repo_root,
        source=args.source,
        dest_dir=args.dest,
        python_exe=args.python,
        expected_sha256=args.sha256,
        verify_load=not args.skip_load_check,
    )
    print(f"Fetched {out} ({out.stat().st_size:,} bytes, sha256={_file_sha256(out)[:16]})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
