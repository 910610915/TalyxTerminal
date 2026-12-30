"""Build the macOS Apple Silicon (arm64) installer (``TALYX-macOS-arm64.dmg``) from the committed checkout.

Constructs a self-contained ``TALYX.app`` bundle from the SHA-256 pinned official Electron arm64 runtime:
- Stages tracked sources from ``git archive HEAD`` into ``TALYX.app/Contents/Resources/``;
- Bundles the managed CPython 3.13 runtime and relocatable ``.venv`` (with pinned macOS arm64 ``uv`` wheel);
- Compiles the Quant Rust strategy engine ``.so`` via ``scripts/build_quant_engine.py --build``;
- Builds ``web/dist`` (via ``installer/frontend.mjs``) and ``desktop/dist`` (via ``desktop/scripts/build.mjs``)
  and strips build-only ``node_modules/`` and ``desktop/src/``;
- Bundles a single SHA-256 pinned LLVM ``libomp.dylib`` (Apache-2.0 WITH LLVM-exception + license notice) into
  ``TALYX.app/Contents/Resources/lib/`` and patches ``lightgbm``'s ``lib_lightgbm.dylib`` rpath;
- Runs payload leak & upstream verification (using ``scripts/release/scan.py`` when present, 0 findings required);
- Performs free ad-hoc code signing (``codesign --force --deep -s -``), verifies ``lightgbm`` + Rust engine import,
  and packages ``output/installer/TALYX-macOS-arm64.dmg`` with an ``/Applications`` symlink.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "output/installer"

APP_NAME = "TALYX"
APP_BUNDLE_NAME = f"{APP_NAME}.app"
BUNDLE_ID = "com.talyx.desktop"
DMG_NAME = "TALYX-macOS-arm64.dmg"
MACOS_DEPLOYMENT_TARGET = "14.0"
MACOS_MAX_MINOS: tuple[int, int, int] = (14, 0, 0)

ELECTRON_VERSION = "35.7.5"
ELECTRON_ARCHIVE_NAME = f"electron-v{ELECTRON_VERSION}-darwin-arm64.zip"
ELECTRON_URL = (
    f"https://github.com/electron/electron/releases/download/v{ELECTRON_VERSION}/{ELECTRON_ARCHIVE_NAME}"
)
# Cross-checked against official Electron v35.7.5 SHASUMS256.txt.
ELECTRON_HASH = "2fe3a3cfad607a8c1627f6f2bb9834f959c665ef575b663206db11929634b92f"

# Cross-checked against PyPI JSON API for uv==0.12.21 (same version as installer/build.py).
UV_WHEEL = (
    "https://files.pythonhosted.org/packages/66/72/389b430ec12bd15547d4d3641622479cbf7a5c94af0ffb14fee2ed58f891/"
    "uv-0.12.21-py3-none-macosx_11_0_arm64.whl#sha256=eb4f75e8ed770e1f142e03a134b9507e7f4710c4b2cec385d4bf8c5810a91094"
)

# Pinned LLVM OpenMP arm64 runtime (minos=11.0, LC_ID_DYLIB=@rpath/libomp.dylib, Apache-2.0 WITH LLVM-exception).
LIBOMP_VERSION = "15.0.5"
LIBOMP_TARBALL_NAME = "llvm-openmp-15.0.5-h7cfbb63_0.tar.bz2"
LIBOMP_URL = f"https://conda.anaconda.org/conda-forge/osx-arm64/{LIBOMP_TARBALL_NAME}"
LIBOMP_TARBALL_HASH = "df8d545338b3a895d5d010aa1d672d484006b4f3f406ff5146b18f51f3acd0ea"
LIBOMP_DYLIB_MEMBER = "lib/libomp.dylib"
LIBOMP_DYLIB_HASH = "927bc0eb282a96c2dc8600c52f3eabb8a641eca09967fceff33ae25db6b63e2c"
LIBOMP_LICENSE_MEMBER = "info/licenses/openmp/LICENSE.TXT"
LIBOMP_LICENSE_HASH = "fdad1758a9e1f9d5a81e18879b3406772115edc92c24bfa36b70c654f325e8e4"

# Thin app shim under TALYX.app/Contents/Resources/app/ delegating to ../desktop/dist/main.cjs.
ELECTRON_APP_SHIM: dict[str, bytes] = {
    "package.json": (
        json.dumps(
            {
                "name": "talyx",
                "productName": APP_NAME,
                "version": "1.0.0",
                "private": True,
                "main": "index.cjs",
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8"),
    "index.cjs": b'require("../desktop/dist/main.cjs");\n',
}

HELPER_SPECS: tuple[tuple[str, str], ...] = (
    ("Helper", "helper"),
    ("Helper (GPU)", "helper.GPU"),
    ("Helper (Plugin)", "helper.plugin"),
    ("Helper (Renderer)", "helper.renderer"),
)

ARCHIVE_PATHS = (
    "desktop",
    "host",
    "kernel",
    "modules",
    "sdk",
    "vocabulary",
    "contracts",
    "scripts/contracts",
    "docs/developer-guide.md",
    "web",
    "examples",
    "LICENSE",
    "README.md",
    "pyproject.toml",
    "uv.lock",
    ".python-version",
)

_DESKTOP_RUNTIME_ENTRIES = frozenset({"dist", "assets"})
_FORBIDDEN_RPATH_PREFIXES: tuple[str, ...] = (
    "/opt/homebrew",
    "/usr/local",
    "/opt/local",
)
_MACHO_SINGLE_MAGICS = frozenset({
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
})
_MACHO_FAT_MAGICS_BE = frozenset({b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"})
_MACHO_FAT_MAGICS_LE = frozenset({b"\xbe\xba\xfe\xca", b"\xbf\xba\xfe\xca"})
_MINOS_RE = re.compile(r"^\s*minos\s+(\d+)\.(\d+)(?:\.(\d+))?\b")
_VERSION_MIN_RE = re.compile(r"^\s*version\s+(\d+)\.(\d+)(?:\.(\d+))?\b")


def run(*args, **kwargs) -> None:
    subprocess.run(args, check=True, **kwargs)


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_hash(path: Path, expected: str) -> None:
    actual = file_hash(path)
    if actual != expected:
        raise ValueError(f"SHA-256 mismatch for {path}: expected {expected}, got {actual}")


def system_node() -> str:
    node = shutil.which("node")
    if not node:
        raise FileNotFoundError("Node.js ('node') was not found on PATH")
    return node


def npm_executable() -> str:
    return shutil.which("npm") or "npm"


def read_project_version(pyproject_path: Path) -> str:
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    version = str(data["project"]["version"]).strip()
    if not version:
        raise ValueError(f"Missing project.version in {pyproject_path}")
    return version


def build_info_plist(
    base_plist: dict,
    *,
    version: str,
    app_name: str = APP_NAME,
    bundle_id: str = BUNDLE_ID,
) -> dict:
    """Return a branded ``Info.plist`` dict for ``TALYX.app`` based on Electron's original plist."""
    updated = dict(base_plist)
    updated["CFBundleName"] = app_name
    updated["CFBundleDisplayName"] = app_name
    updated["CFBundleExecutable"] = app_name
    updated["CFBundleIdentifier"] = bundle_id
    updated["CFBundleIconFile"] = "talyx.icns"
    updated["CFBundleShortVersionString"] = version
    updated["CFBundleVersion"] = version
    updated["LSMinimumSystemVersion"] = "14.0"
    updated["NSHighResolutionCapable"] = True
    updated["NSSupportsAutomaticGraphicsSwitching"] = True
    return updated


def build_helper_info_plist(
    base_plist: dict,
    *,
    helper_suffix: str,
    bundle_id_suffix: str,
    app_name: str = APP_NAME,
    bundle_id: str = BUNDLE_ID,
) -> dict:
    """Return a branded ``Info.plist`` dict for one Electron Helper sub-bundle under ``Contents/Frameworks/``."""
    updated = dict(base_plist)
    helper_name = f"{app_name} {helper_suffix}"
    updated["CFBundleName"] = helper_name
    updated["CFBundleDisplayName"] = helper_name
    updated["CFBundleExecutable"] = helper_name
    updated["CFBundleIdentifier"] = f"{bundle_id}.{bundle_id_suffix}"
    return updated


def compute_lightgbm_rpath(lgbm_dylib: Path, lib_dir: Path) -> str:
    """Compute the relative ``@loader_path/...`` rpath from ``lib_lightgbm.dylib`` to ``Contents/Resources/lib``."""
    rel = os.path.relpath(lib_dir, lgbm_dylib.parent).replace("\\", "/")
    return f"@loader_path/{rel}"


def _cache_candidates(filename: str, cache_dirs: Sequence[Path], extra_roots: Sequence[Path]) -> list[Path]:
    dirs: list[Path] = [Path(d) for d in cache_dirs]
    dirs.extend(extra_roots)
    candidates: list[Path] = []
    seen: set[Path] = set()
    for base in dirs:
        if not base.is_dir():
            continue
        direct = base / filename
        if direct.is_file():
            resolved = direct.resolve()
            if resolved not in seen:
                seen.add(resolved)
                candidates.append(resolved)
        for child in sorted(base.iterdir()):
            if not child.is_dir():
                continue
            nested = child / filename
            if nested.is_file():
                resolved = nested.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    candidates.append(resolved)
    return candidates


def fetch_electron_zip(work: Path, *, cache_dirs: Sequence[Path] = ()) -> Path:
    """Return a locally cached or freshly downloaded official macOS arm64 Electron zip verified against ``ELECTRON_HASH``."""
    extra = [ROOT / "output/electron-cache", ROOT / "output/release-cache/electron"]
    for env_key in ("electron_config_cache", "ELECTRON_CACHE"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            extra.insert(0, Path(raw))
    for candidate in _cache_candidates(ELECTRON_ARCHIVE_NAME, cache_dirs, extra):
        if file_hash(candidate) == ELECTRON_HASH:
            return candidate
    dest = work / ELECTRON_ARCHIVE_NAME
    part = dest.with_name(dest.name + ".part")
    urllib.request.urlretrieve(ELECTRON_URL, part)
    check_hash(part, ELECTRON_HASH)
    part.replace(dest)
    return dest


def fetch_libomp_tarball(work: Path, *, cache_dirs: Sequence[Path] = ()) -> Path:
    """Return a cached or downloaded pinned LLVM OpenMP tarball verified against ``LIBOMP_TARBALL_HASH``."""
    extra = [ROOT / "output/electron-cache", ROOT / "output/release-cache/libomp"]
    for candidate in _cache_candidates(LIBOMP_TARBALL_NAME, cache_dirs, extra):
        if file_hash(candidate) == LIBOMP_TARBALL_HASH:
            return candidate
    dest = work / LIBOMP_TARBALL_NAME
    part = dest.with_name(dest.name + ".part")
    urllib.request.urlretrieve(LIBOMP_URL, part)
    check_hash(part, LIBOMP_TARBALL_HASH)
    part.replace(dest)
    return dest


def extract_libomp_from_tarball(tarball: Path, lib_dir: Path) -> tuple[Path, Path]:
    """Extract and SHA-256 verify ``libomp.dylib`` and its Apache-2.0 WITH LLVM-exception license into ``lib_dir``."""
    check_hash(tarball, LIBOMP_TARBALL_HASH)
    lib_dir.mkdir(parents=True, exist_ok=True)
    dylib_dst = lib_dir / "libomp.dylib"
    license_dst = lib_dir / "LICENSE-libomp.txt"
    with tarfile.open(tarball, mode="r:bz2") as tf:
        dylib_stream = tf.extractfile(LIBOMP_DYLIB_MEMBER)
        lic_stream = tf.extractfile(LIBOMP_LICENSE_MEMBER)
        if dylib_stream is None or lic_stream is None:
            raise FileNotFoundError(f"Expected {LIBOMP_DYLIB_MEMBER} and {LIBOMP_LICENSE_MEMBER} in {tarball}")
        dylib_bytes = dylib_stream.read()
        lic_bytes = lic_stream.read()

    if hashlib.sha256(dylib_bytes).hexdigest() != LIBOMP_DYLIB_HASH:
        raise ValueError(f"Extracted libomp.dylib SHA-256 mismatch from {tarball}")
    if hashlib.sha256(lic_bytes).hexdigest() != LIBOMP_LICENSE_HASH:
        raise ValueError(f"Extracted LLVM LICENSE.TXT SHA-256 mismatch from {tarball}")

    dylib_dst.write_bytes(dylib_bytes)
    license_dst.write_bytes(lic_bytes)
    if os.name != "nt":
        os.chmod(dylib_dst, 0o755)
        os.chmod(license_dst, 0o644)
    return dylib_dst, license_dst


def stage_libomp(
    resources_dir: Path,
    work: Path,
    *,
    tarball_path: Path | None = None,
    cache_dirs: Sequence[Path] = (),
) -> tuple[Path, Path]:
    """Stage the single pinned arm64 ``libomp.dylib`` and its license into ``Contents/Resources/lib/``."""
    archive = tarball_path if tarball_path is not None else fetch_libomp_tarball(work, cache_dirs=cache_dirs)
    return extract_libomp_from_tarball(archive, resources_dir / "lib")


def _extract_electron_zip(archive: Path, dest: Path) -> None:
    """Extract macOS Electron zip preserving symlinks and executable permissions (uses ``ditto`` on macOS)."""
    dest.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin" and Path("/usr/bin/ditto").is_file():
        run("/usr/bin/ditto", "-xk", str(archive), str(dest))
        return
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(dest)


def stage_electron_app(
    work: Path,
    *,
    version: str,
    icon_path: Path,
    electron_zip: Path | None = None,
    cache_dirs: Sequence[Path] = (),
) -> tuple[Path, Path, dict[str, str], dict[str, bytes]]:
    """Construct branded ``TALYX.app`` from pinned official Electron zip and return verification maps.

    Returns ``(app_bundle, archive_path, renames_map, generated_map)`` where ``renames_map`` maps renamed
    bundle-relative paths back to original ``Electron.app`` relative paths and ``generated_map`` holds exact
    bytes of rewritten ``Info.plist`` files, ``talyx.icns``, and ``Contents/Resources/app/*`` shim files.
    """
    archive = electron_zip if electron_zip is not None else fetch_electron_zip(work, cache_dirs=cache_dirs)
    check_hash(archive, ELECTRON_HASH)
    if not icon_path.is_file():
        raise FileNotFoundError(f"Expected macOS app icon: {icon_path}")

    extract_dir = work / "electron-unpack"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    _extract_electron_zip(archive, extract_dir)

    raw_app = extract_dir / "Electron.app"
    if not raw_app.is_dir():
        raise FileNotFoundError(f"Expected Electron.app inside {archive}")

    app_bundle = work / APP_BUNDLE_NAME
    if app_bundle.exists():
        shutil.rmtree(app_bundle)
    raw_app.rename(app_bundle)

    renames: dict[str, str] = {}
    generated: dict[str, bytes] = {}

    # 1. Main executable rename: Contents/MacOS/Electron -> Contents/MacOS/TALYX
    old_exec = app_bundle / "Contents/MacOS/Electron"
    new_exec = app_bundle / "Contents/MacOS" / APP_NAME
    if not old_exec.is_file():
        raise FileNotFoundError(f"Expected main executable inside {app_bundle}: {old_exec}")
    old_exec.rename(new_exec)
    renames[f"Contents/MacOS/{APP_NAME}"] = "Contents/MacOS/Electron"

    # 2. Brand main Info.plist
    info_plist_path = app_bundle / "Contents/Info.plist"
    base_plist = plistlib.loads(info_plist_path.read_bytes())
    new_plist_bytes = plistlib.dumps(build_info_plist(base_plist, version=version), fmt=plistlib.FMT_XML, sort_keys=True)
    info_plist_path.write_bytes(new_plist_bytes)
    generated["Contents/Info.plist"] = new_plist_bytes

    # 3. Replace electron.icns with talyx.icns, drop default_app.asar, write app shim
    resources_dir = app_bundle / "Contents/Resources"
    (resources_dir / "electron.icns").unlink(missing_ok=True)
    (resources_dir / "default_app.asar").unlink(missing_ok=True)
    icon_bytes = icon_path.read_bytes()
    (resources_dir / "talyx.icns").write_bytes(icon_bytes)
    generated["Contents/Resources/talyx.icns"] = icon_bytes

    shim_dir = resources_dir / "app"
    shim_dir.mkdir(parents=True, exist_ok=True)
    for rel_name, content in ELECTRON_APP_SHIM.items():
        (shim_dir / rel_name).write_bytes(content)
        generated[f"Contents/Resources/app/{rel_name}"] = content

    # 4. Rename Electron Helper*.app bundles, inner binaries, and helper Info.plists
    frameworks_dir = app_bundle / "Contents/Frameworks"
    for helper_suffix, bundle_id_suffix in HELPER_SPECS:
        old_helper_name = f"Electron {helper_suffix}"
        new_helper_name = f"{APP_NAME} {helper_suffix}"
        old_helper_app = frameworks_dir / f"{old_helper_name}.app"
        if not old_helper_app.is_dir():
            continue
        new_helper_app = frameworks_dir / f"{new_helper_name}.app"
        old_helper_app.rename(new_helper_app)

        old_bin = new_helper_app / "Contents/MacOS" / old_helper_name
        new_bin = new_helper_app / "Contents/MacOS" / new_helper_name
        if old_bin.is_file():
            old_bin.rename(new_bin)

        helper_plist_path = new_helper_app / "Contents/Info.plist"
        if helper_plist_path.is_file():
            h_base = plistlib.loads(helper_plist_path.read_bytes())
            h_bytes = plistlib.dumps(
                build_helper_info_plist(h_base, helper_suffix=helper_suffix, bundle_id_suffix=bundle_id_suffix),
                fmt=plistlib.FMT_XML,
                sort_keys=True,
            )
            helper_plist_path.write_bytes(h_bytes)
            generated[f"Contents/Frameworks/{new_helper_name}.app/Contents/Info.plist"] = h_bytes

        # Record renames for every remaining file/symlink inside the renamed helper bundle
        old_prefix = f"Contents/Frameworks/{old_helper_name}.app"
        for item in new_helper_app.rglob("*"):
            if item.is_dir() and not item.is_symlink():
                continue
            rel_bundle = item.relative_to(app_bundle).as_posix()
            if rel_bundle in generated:
                continue
            sub_in_helper = item.relative_to(new_helper_app).as_posix()
            if sub_in_helper == f"Contents/MacOS/{new_helper_name}":
                renames[rel_bundle] = f"{old_prefix}/Contents/MacOS/{old_helper_name}"
            else:
                renames[rel_bundle] = f"{old_prefix}/{sub_in_helper}"

    return app_bundle, archive, renames, generated


def _unlink_entry(path: Path) -> None:
    if not (path.exists() or path.is_symlink()):
        return
    if path.is_symlink() or not path.is_dir():
        path.unlink()
    else:
        shutil.rmtree(path)


def stage_desktop(
    resources_dir: Path,
    *,
    node: str | Path | None = None,
    prebuilt_node_modules: Path | None = None,
) -> None:
    """Compile ``desktop/dist/{main,preload}.cjs`` and strip build-only sources/node_modules."""
    desktop = resources_dir / "desktop"
    node_cmd = str(node) if node is not None else system_node()
    staged_nm = desktop / "node_modules"
    _unlink_entry(staged_nm)
    linked_nm = False
    try:
        if prebuilt_node_modules is not None and prebuilt_node_modules.is_dir():
            os.symlink(prebuilt_node_modules, staged_nm, target_is_directory=True)
            linked_nm = True
        else:
            env = {**os.environ, "ELECTRON_SKIP_BINARY_DOWNLOAD": "1"}
            run(npm_executable(), "ci", "--no-audit", "--no-fund", cwd=desktop, env=env)
        run(node_cmd, "scripts/build.mjs", cwd=desktop)
    finally:
        if linked_nm or staged_nm.exists() or staged_nm.is_symlink():
            _unlink_entry(staged_nm)

    for required in (
        desktop / "dist" / "main.cjs",
        desktop / "dist" / "preload.cjs",
        desktop / "assets" / "talyx.icns",
        desktop / "assets" / "tray-template.png",
    ):
        if not required.is_file():
            raise FileNotFoundError(f"Expected built desktop runtime file: {required}")

    for entry in list(desktop.iterdir()):
        if entry.name not in _DESKTOP_RUNTIME_ENTRIES:
            _unlink_entry(entry)


def build_quant_engine(
    resources_dir: Path,
    python: Path,
    *,
    repo_root: Path = ROOT,
    commit: str | None = None,
    work: Path | None = None,
) -> Path:
    """Compile and install the sanitized Quant Rust engine ``.so`` into ``Contents/Resources/modules/quant/native/strategy_engine/``."""
    eff_repo = repo_root
    if commit is not None:
        stage_base = work if work is not None else resources_dir.parent
        crate_archive = stage_base / "quant-engine-src.tar"
        eff_repo = stage_base / "quant-engine-src"
        if eff_repo.exists():
            shutil.rmtree(eff_repo)
        eff_repo.mkdir(parents=True)
        run(
            "git",
            "archive",
            "-o",
            crate_archive,
            commit,
            "--",
            "crates/talyx_quant_engine",
            "scripts/build_quant_engine.py",
            cwd=repo_root,
        )
        with tarfile.open(crate_archive) as source:
            source.extractall(eff_repo, filter="data")

    script = eff_repo / "scripts/build_quant_engine.py"
    dest = resources_dir / "modules/quant/native/strategy_engine"
    target_dir = repo_root / "output/cargo-target"
    env = {**os.environ, "MACOSX_DEPLOYMENT_TARGET": MACOS_DEPLOYMENT_TARGET}
    run(
        sys.executable,
        "-B",
        str(script),
        "--build",
        "--repo-root",
        str(eff_repo),
        "--python",
        str(python),
        "--dest",
        str(dest),
        "--target-dir",
        str(target_dir),
        cwd=eff_repo,
        env=env,
    )
    return dest


def _site_packages_dirs(app: Path) -> list[Path]:
    """Return existing Windows and/or POSIX site-packages directories inside ``app/.venv``."""
    found: list[Path] = []
    win_site = app / ".venv/Lib/site-packages"
    if win_site.is_dir():
        found.append(win_site)
    posix_lib = app / ".venv/lib"
    if posix_lib.is_dir():
        for candidate in sorted(posix_lib.glob("python*/site-packages")):
            if candidate.is_dir() and candidate not in found:
                found.append(candidate)
    return found


def strip_build_direct_urls(app: Path) -> None:
    """Remove project ``direct_url.json`` entries pointing into the build directory and update ``RECORD``."""
    prefix_uri = app.resolve().as_uri().lower()
    for site in _site_packages_dirs(app):
        for dist in site.glob("*.dist-info"):
            url_file = dist / "direct_url.json"
            if url_file.is_file() and json.loads(url_file.read_bytes()).get("url", "").lower().startswith(prefix_uri):
                url_file.unlink()
                record = dist / "RECORD"
                if record.is_file():
                    rows = list(csv.reader(record.read_text(encoding="utf-8").splitlines()))
                    with record.open("w", encoding="utf-8", newline="") as out:
                        csv.writer(out, lineterminator="\n").writerows(
                            r for r in rows if r and r[0] != f"{dist.name}/direct_url.json"
                        )


def _is_abs_symlink_target(target: str) -> bool:
    return target.startswith("/") or os.path.isabs(target)


def sanitize_posix_venv(resources_dir: Path) -> None:
    """Make a POSIX ``.venv`` fully relocatable independent of bundle path and CWD.

    1. Rewrites absolute symlinks inside ``.venv/bin/`` targeting ``resources_dir`` to relative symlinks
       (e.g. ``../../python/bin/python3.13``) and verifies zero absolute symlinks remain.
    2. Omits ``home = ...`` from ``.venv/pyvenv.cfg`` (never writing CWD-relative ``home = ../python/bin``) so
       CPython 3.13 resolves ``sys.base_prefix`` via ``realpath(.venv/bin/python)`` while ``site.py`` sets
       ``sys.prefix`` to ``.venv`` with ``include-system-site-packages = false``.
    3. Removes build-directory ``direct_url.json`` files and updates their ``RECORD`` listings.
    """
    resources_resolved = resources_dir.resolve()
    python_root = (resources_dir / "python").resolve()
    bin_dir = resources_dir / ".venv/bin"
    if bin_dir.is_dir():
        bin_resolved = bin_dir.resolve()
        for entry in sorted(bin_dir.iterdir()):
            if not entry.is_symlink():
                continue
            raw_target = os.readlink(entry)
            if not _is_abs_symlink_target(raw_target):
                continue
            # Windows readlink can return the extended-length path for a local drive.
            if os.name == "nt" and raw_target.startswith("\\\\?\\") and raw_target[5:6] == ":":
                raw_target = raw_target[4:]
            resolved_target = Path(raw_target).resolve()
            if not resolved_target.is_relative_to(resources_resolved):
                raise RuntimeError(
                    f"Absolute symlink in .venv/bin escapes bundle resources: {entry.name} -> {raw_target}"
                )
            rel_target = os.path.relpath(resolved_target, bin_resolved).replace("\\", "/")
            entry.unlink()
            os.symlink(rel_target, entry)
        for entry in sorted(bin_dir.iterdir()):
            if not entry.is_symlink():
                continue
            raw_target = os.readlink(entry)
            if _is_abs_symlink_target(raw_target):
                raise RuntimeError(f"Absolute symlink remains in .venv/bin: {entry.name} -> {raw_target}")
            if entry.name.startswith("python") and python_root.is_dir():
                resolved_target = entry.resolve()
                if not resolved_target.is_relative_to(python_root):
                    raise RuntimeError(
                        f"Python symlink in .venv/bin does not resolve inside bundled python/: "
                        f"{entry.name} -> {raw_target} ({resolved_target})"
                    )

    cfg = resources_dir / ".venv/pyvenv.cfg"
    if cfg.is_file():
        kept_lines: list[str] = []
        has_system_site = False
        for line in cfg.read_text(encoding="utf-8").splitlines():
            key, sep, _val = line.partition("=")
            key_lower = key.strip().lower()
            if sep and key_lower == "home":
                continue
            if sep and key_lower == "include-system-site-packages":
                has_system_site = True
            kept_lines.append(line)
        if not has_system_site:
            kept_lines.append("include-system-site-packages = false")
        cfg.write_text("\n".join(kept_lines) + "\n", encoding="utf-8")

    strip_build_direct_urls(resources_dir)


def is_macho_file(path: Path) -> bool:
    """Return True if ``path`` is a regular non-symlink Mach-O single-arch or universal binary."""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open("rb") as stream:
            header = stream.read(8)
    except OSError:
        return False
    if len(header) < 4:
        return False
    magic = header[:4]
    if magic in _MACHO_SINGLE_MAGICS:
        return True
    if len(header) >= 8 and path.suffix.lower() != ".class":
        if magic in _MACHO_FAT_MAGICS_BE:
            nfat = int.from_bytes(header[4:8], "big")
            return 1 <= nfat <= 20
        if magic in _MACHO_FAT_MAGICS_LE:
            nfat = int.from_bytes(header[4:8], "little")
            return 1 <= nfat <= 20
    return False


def parse_macho_minos(tool_output: str) -> list[tuple[int, int, int]]:
    """Extract all ``(major, minor, patch)`` macOS ``minos`` values from ``otool -l`` or ``vtool -show-build``."""
    found: list[tuple[int, int, int]] = []
    in_version_min_macos = False
    for line in tool_output.splitlines():
        stripped = line.strip()
        if stripped.startswith("cmd "):
            in_version_min_macos = "LC_VERSION_MIN_MACOSX" in stripped
            continue
        m = _MINOS_RE.match(line)
        if m:
            found.append((int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)))
            continue
        if in_version_min_macos:
            mv = _VERSION_MIN_RE.match(line)
            if mv:
                found.append((int(mv.group(1)), int(mv.group(2)), int(mv.group(3) or 0)))
                in_version_min_macos = False
    return found


def _format_minos(version: tuple[int, int, int]) -> str:
    return f"{version[0]}.{version[1]}" if version[2] == 0 else f"{version[0]}.{version[1]}.{version[2]}"


def verify_macho_deployment_target(
    resources_dir: Path,
    *,
    max_minos: tuple[int, int, int] = MACOS_MAX_MINOS,
    inspect_output: Callable[[Path], str] | None = None,
) -> list[str]:
    """Fail if any Mach-O binary under ``Contents/Resources/{.venv,lib,modules}`` has ``minos > max_minos``."""
    violations: list[str] = []
    inspector = inspect_output or (lambda p: subprocess.check_output(["otool", "-l", str(p)], text=True))
    for sub in (".venv", "lib", "modules"):
        root = resources_dir / sub
        if not root.is_dir():
            continue
        for entry in sorted(root.rglob("*")):
            if "__pycache__" in entry.parts or not is_macho_file(entry):
                continue
            rel = entry.relative_to(resources_dir).as_posix()
            output = inspector(entry)
            for ver in parse_macho_minos(output):
                if ver > max_minos:
                    violations.append(
                        f"{rel}: Mach-O minos {_format_minos(ver)} exceeds macOS {_format_minos(max_minos)}"
                    )
    return violations


def _has_forbidden_rpath_prefix(value: str) -> bool:
    return any(value == prefix or value.startswith(prefix + "/") for prefix in _FORBIDDEN_RPATH_PREFIXES)


def _parse_otool_deps(deps_out: str) -> list[str]:
    deps: list[str] = []
    for line in deps_out.splitlines()[1:]:
        stripped = line.strip()
        if stripped:
            deps.append(stripped.split(" ", 1)[0])
    return deps


def _parse_otool_rpaths(load_out: str) -> list[str]:
    rpaths: list[str] = []
    lines = load_out.splitlines()
    for idx, line in enumerate(lines):
        if "cmd LC_RPATH" in line:
            for probe in lines[idx + 1 : idx + 6]:
                stripped = probe.strip()
                if stripped.startswith("path "):
                    rpaths.append(stripped.removeprefix("path ").split(" (", 1)[0].strip())
                    break
    return rpaths


def _find_lightgbm_dylib(resources_dir: Path) -> Path | None:
    posix_lib = resources_dir / ".venv/lib"
    if not posix_lib.is_dir():
        return None
    for candidate in sorted(posix_lib.glob("python*/site-packages/lightgbm/lib/lib_lightgbm.dylib")):
        if candidate.is_file():
            return candidate
    return None


def patch_lightgbm_rpath(
    resources_dir: Path,
    *,
    otool_runner: Callable[[list[str]], str] | None = None,
    install_name_tool_runner: Callable[[list[str]], None] | None = None,
) -> Path:
    """Rewrite ``lib_lightgbm.dylib`` to resolve ``@rpath/libomp.dylib`` from ``Contents/Resources/lib`` and assert clean rpaths."""
    lgbm_dylib = _find_lightgbm_dylib(resources_dir)
    if lgbm_dylib is None:
        raise FileNotFoundError(f"lib_lightgbm.dylib not found under {resources_dir / '.venv/lib'}")
    lib_dir = resources_dir / "lib"
    if not (lib_dir / "libomp.dylib").is_file():
        raise FileNotFoundError(f"Bundled libomp.dylib missing at {lib_dir / 'libomp.dylib'}")

    rel_rpath = compute_lightgbm_rpath(lgbm_dylib, lib_dir)
    run_otool = otool_runner or (lambda args: subprocess.check_output(args, text=True))
    run_int = install_name_tool_runner or (lambda args: run(*args))

    # 1. Rewrite any hardcoded libomp install-name path to @rpath/libomp.dylib.
    for dep in _parse_otool_deps(run_otool(["otool", "-L", str(lgbm_dylib)])):
        if dep.endswith("libomp.dylib") and dep != "@rpath/libomp.dylib":
            run_int(["install_name_tool", "-change", dep, "@rpath/libomp.dylib", str(lgbm_dylib)])

    # 2. Strip ANY Homebrew/MacPorts/usr-local LC_RPATH and add the exact relative bundled rpath.
    existing_rpaths = _parse_otool_rpaths(run_otool(["otool", "-l", str(lgbm_dylib)]))
    for stale in dict.fromkeys(rp for rp in existing_rpaths if _has_forbidden_rpath_prefix(rp)):
        run_int(["install_name_tool", "-delete_rpath", stale, str(lgbm_dylib)])

    if rel_rpath not in existing_rpaths:
        run_int(["install_name_tool", "-add_rpath", rel_rpath, str(lgbm_dylib)])

    # 3. Post-patch verification: assert @rpath/libomp.dylib, bundled rel_rpath, and ZERO external prefixes.
    post_deps = _parse_otool_deps(run_otool(["otool", "-L", str(lgbm_dylib)]))
    if "@rpath/libomp.dylib" not in post_deps:
        raise RuntimeError(f"Post-patch lib_lightgbm.dylib missing @rpath/libomp.dylib in otool -L: {post_deps}")
    bad_deps = [d for d in post_deps if _has_forbidden_rpath_prefix(d)]
    if bad_deps:
        raise RuntimeError(f"Post-patch lib_lightgbm.dylib still references external libraries: {bad_deps}")

    post_rpaths = _parse_otool_rpaths(run_otool(["otool", "-l", str(lgbm_dylib)]))
    if rel_rpath not in post_rpaths:
        raise RuntimeError(f"Post-patch lib_lightgbm.dylib missing bundled rpath {rel_rpath}: {post_rpaths}")
    bad_rpaths = [rp for rp in post_rpaths if _has_forbidden_rpath_prefix(rp)]
    if bad_rpaths:
        raise RuntimeError(f"Post-patch lib_lightgbm.dylib still has forbidden external rpaths: {bad_rpaths}")

    return lgbm_dylib


def stage_resources(resources_dir: Path, work: Path, *, commit: str) -> dict:
    """Populate ``TALYX.app/Contents/Resources/`` with source, Python 3.13, ``.venv``, Rust engine, frontend, desktop, and libomp."""
    resources_dir.mkdir(parents=True, exist_ok=True)
    print(f"Packaging macOS arm64 {commit}", flush=True)
    archive = work / "source.tar"
    run("git", "archive", "-o", archive, commit, "--", *ARCHIVE_PATHS, cwd=ROOT)
    with tarfile.open(archive) as source:
        source.extractall(resources_dir, filter="data")

    found_py = Path(
        subprocess.check_output(
            ["uv", "python", "find", "--system", "--managed-python", "--no-project", "3.13"], text=True
        ).strip()
    )
    base = found_py.parent.parent if found_py.parent.name == "bin" else found_py.parent
    shutil.copytree(
        base,
        resources_dir / "python",
        symlinks=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "site-packages"),
    )
    base_python = resources_dir / "python/bin/python3.13"
    if not base_python.is_file():
        base_python = resources_dir / "python/bin/python3"
    env = {
        **os.environ,
        "UV_PROJECT_ENVIRONMENT": str(resources_dir / ".venv"),
        "UV_LINK_MODE": "copy",
        "MACOSX_DEPLOYMENT_TARGET": MACOS_DEPLOYMENT_TARGET,
    }
    run("uv", "venv", "--relocatable", "--python", base_python, resources_dir / ".venv", env=env, cwd=resources_dir)
    run(
        "uv",
        "sync",
        "--locked",
        "--no-dev",
        "--no-editable",
        "--python-platform",
        "aarch64-apple-darwin",
        env=env,
        cwd=resources_dir,
    )
    venv_python = resources_dir / ".venv/bin/python"
    run(
        venv_python,
        "-I",
        "-c",
        "import pathlib, sys; assert pathlib.Path(sys.base_prefix).samefile(sys.argv[1])",
        resources_dir / "python",
        cwd=resources_dir,
    )
    run("uv", "pip", "install", "--no-deps", "--python", venv_python, UV_WHEEL, env=env, cwd=resources_dir)

    build_quant_engine(resources_dir, venv_python, commit=commit, work=work)
    stage_libomp(resources_dir, work)

    node = system_node()
    stage_desktop(resources_dir, node=node)

    web = resources_dir / "web"
    run(npm_executable(), "ci", "--no-audit", "--no-fund", cwd=web)
    run(node, "scripts/typecheck.mjs", cwd=web)
    shutil.copy2(ROOT / "installer/frontend.mjs", web)
    run(node, "--max-old-space-size=4096", "frontend.mjs", cwd=web)
    (web / "frontend.mjs").unlink()
    shutil.rmtree(web / "node_modules")

    py_ver = subprocess.check_output(
        [str(base_python), "-I", "-c", "import platform; print(platform.python_version())"],
        text=True,
    ).strip()
    meta = {
        "platform": "darwin-arm64",
        "commit": commit,
        "python": py_ver,
        "electron": ELECTRON_VERSION,
        "libomp": LIBOMP_VERSION,
    }
    (resources_dir / "dependencies.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    sanitize_posix_venv(resources_dir)
    return meta


def _find_managed_python_root() -> Path | None:
    result = subprocess.run(
        ["uv", "python", "find", "--system", "--managed-python", "--no-project", "3.13"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    exe = Path(result.stdout.strip())
    return exe.parent.parent if exe.parent.name == "bin" else exe.parent


def _load_python_record_hashes(resources_dir: Path, pinned_urls: set[str]) -> dict[Path, str]:
    """Return ``resolved_path -> urlsafe_b64_sha256`` for registry/pinned wheels in ``resources_dir/.venv``."""
    lock_file = resources_dir / "uv.lock"
    registry: set[tuple[str, str]] = set()
    if lock_file.is_file():
        lock = tomllib.loads(lock_file.read_text(encoding="utf-8"))
        registry = {
            (re.sub(r"[-_.]+", "-", p["name"]).lower(), p["version"])
            for p in lock.get("package", [])
            if "registry" in p.get("source", {})
        }
    record_hashes: dict[Path, str] = {}
    for site in _site_packages_dirs(resources_dir):
        for dist in site.glob("*.dist-info"):
            meta_file = dist / "METADATA"
            record_file = dist / "RECORD"
            if not meta_file.is_file() or not record_file.is_file():
                continue
            meta = meta_file.read_text(encoding="utf-8", errors="replace")
            name_m = re.search(r"(?m)^Name: (.+)$", meta)
            ver_m = re.search(r"(?m)^Version: (.+)$", meta)
            if not name_m or not ver_m:
                continue
            name = re.sub(r"[-_.]+", "-", name_m[1].strip()).lower()
            version = ver_m[1].strip()
            url_file = dist / "direct_url.json"
            from_pin = url_file.is_file() and json.loads(url_file.read_bytes()).get("url") in pinned_urls
            if (name, version) not in registry and not from_pin:
                continue
            for row in csv.reader(record_file.read_text(encoding="utf-8").splitlines()):
                if len(row) >= 2 and row[1].startswith("sha256="):
                    record_hashes[(site / row[0]).resolve()] = row[1][7:]
    return record_hashes


def _compile_byte_patterns(needles: set[str]) -> re.Pattern[bytes] | None:
    ordered = sorted((s for s in needles if s), key=lambda s: (-len(s), s))
    if not ordered:
        return None
    forms = [re.escape(form) for s in ordered for form in (s.encode("utf-8"), s.encode("utf-16-le"))]
    return re.compile(b"|".join(forms), re.I)


def _fallback_public_bundle_scan(
    app_bundle: Path,
    resources_dir: Path,
    work: Path,
    *,
    electron_archive: Path | None = None,
    renames: dict[str, str] | None = None,
    generated: dict[str, bytes] | None = None,
    managed_python: Path | None = None,
) -> list[str]:
    """Self-contained leak & pinned-upstream check used when internal ``scripts/release/scan.py`` is absent (public CI)."""
    findings: list[str] = []
    app_resolved = app_bundle.resolve()
    resources_resolved = resources_dir.resolve()
    # 1. Verify pinned libomp.dylib and license byte-for-byte.
    lib_dir = resources_dir / "lib"
    for name, expected in (("libomp.dylib", LIBOMP_DYLIB_HASH), ("LICENSE-libomp.txt", LIBOMP_LICENSE_HASH)):
        target = lib_dir / name
        if not target.is_file():
            findings.append(f"Contents/Resources/lib/{name}: missing pinned file")
        elif file_hash(target) != expected:
            findings.append(f"Contents/Resources/lib/{name}: SHA-256 mismatch")

    # 2. Separate strictly forbidden needles (ROOT, work, hostname, personal home) from generic CI `/Users/runner`.
    home_dir = Path.home()
    is_generic_runner = home_dir.name.lower() == "runner"
    home_forms = {str(home_dir), str(home_dir).replace("\\", "/")}
    if home_dir.exists():
        resolved_home = str(home_dir.resolve())
        home_forms |= {resolved_home, resolved_home.replace("\\", "/")}
    strict_needles: set[str] = set()
    host_name = socket.gethostname().strip()
    if host_name:
        strict_needles.add(host_name)
    for folder in (ROOT.resolve(), work.resolve()):
        text = str(folder)
        strict_needles |= {text, text.replace("\\", "/")}
    if not is_generic_runner:
        strict_needles |= home_forms
    strict_re = _compile_byte_patterns(strict_needles)
    runner_home_re = _compile_byte_patterns(home_forms) if is_generic_runner else None

    # Lazy upstream verifiers used ONLY when generic `/Users/runner` matches a non-strict-hit file.
    renames_map = dict(renames or {})
    generated_set = set(generated or ())
    managed_checked = False
    managed_root: Path | None = managed_python
    record_hashes: dict[Path, str] | None = None
    electron_hashes: dict[str, str] | None = None

    def is_verified_upstream_for_runner(entry: Path, rel: str, data: bytes) -> bool:
        nonlocal managed_checked, managed_root, record_hashes, electron_hashes
        entry_resolved = entry.resolve()
        # a. Pinned libomp.dylib / LICENSE
        if rel == "Contents/Resources/lib/libomp.dylib":
            return hashlib.sha256(data).hexdigest() == LIBOMP_DYLIB_HASH
        if rel == "Contents/Resources/lib/LICENSE-libomp.txt":
            return hashlib.sha256(data).hexdigest() == LIBOMP_LICENSE_HASH
        # b. Byte-verified managed Python under Contents/Resources/python/
        python_root = resources_resolved / "python"
        if entry_resolved.is_relative_to(python_root):
            if managed_root is None and not managed_checked:
                managed_root = _find_managed_python_root()
                managed_checked = True
            if managed_root is not None:
                src = managed_root / entry_resolved.relative_to(python_root)
                if src.is_file() and src.read_bytes() == data:
                    return True
        # c. Non-generated byte-verified Electron archive file
        if electron_archive is not None and rel not in generated_set:
            in_resources = rel.startswith("Contents/Resources/")
            in_lproj = in_resources and rel.removeprefix("Contents/Resources/").split("/", 1)[0].endswith(".lproj")
            if not in_resources or rel in renames_map or in_lproj:
                if electron_hashes is None:
                    check_hash(electron_archive, ELECTRON_HASH)
                    electron_hashes = {}
                    with zipfile.ZipFile(electron_archive) as zf:
                        for info in zf.infolist():
                            if not info.is_dir():
                                electron_hashes[info.filename] = hashlib.sha256(zf.read(info)).hexdigest()
                zip_entry = "Electron.app/" + renames_map.get(rel, rel)
                expected_sha = electron_hashes.get(zip_entry)
                if expected_sha is not None and hashlib.sha256(data).hexdigest() == expected_sha:
                    return True
        # d. RECORD-verified wheel file inside Contents/Resources/.venv/
        if entry_resolved.is_relative_to(resources_resolved / ".venv"):
            if record_hashes is None:
                record_hashes = _load_python_record_hashes(resources_dir, {UV_WHEEL.split("#", 1)[0]})
            expected_b64 = record_hashes.get(entry_resolved)
            if expected_b64 is not None:
                actual_b64 = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
                if actual_b64 == expected_b64:
                    return True
        return False

    for entry in app_resolved.rglob("*"):
        if "__pycache__" in entry.parts:
            continue
        rel = entry.relative_to(app_resolved).as_posix()
        if entry.is_symlink():
            target_bytes = os.readlink(entry).encode("utf-8", errors="replace")
            if (strict_re is not None and strict_re.search(target_bytes)) or (
                runner_home_re is not None and runner_home_re.search(target_bytes)
            ):
                findings.append(f"{rel}: symlink target leaks build machine path or hostname")
            continue
        if not entry.is_file() or entry.suffix == ".pyc":
            continue
        data = entry.read_bytes()
        if strict_re is not None:
            match = strict_re.search(data)
            if match:
                hit = match.group(0).decode("utf-8", errors="replace").replace("\0", "")
                findings.append(f"{rel}: leaked build path or hostname ({hit})")
                continue
        if runner_home_re is not None:
            match = runner_home_re.search(data)
            if match and not is_verified_upstream_for_runner(entry, rel, data):
                hit = match.group(0).decode("utf-8", errors="replace").replace("\0", "")
                findings.append(f"{rel}: leaked build path or hostname ({hit})")
    return findings


def verify_bundle_payload(
    app_bundle: Path,
    resources_dir: Path,
    work: Path,
    *,
    electron_archive: Path,
    renames: dict[str, str],
    generated: dict[str, bytes],
) -> list[str]:
    """Run full cross-platform ``scripts/release/scan.py`` verification when present, else self-contained scan."""
    scan_script = ROOT / "scripts/release/scan.py"
    if scan_script.is_file():
        root_str = str(ROOT)
        if root_str not in sys.path:
            sys.path.insert(0, root_str)
        from scripts.release import scan

        this_module = sys.modules[__name__]
        pinned = {UV_WHEEL.split("#", 1)[0]}
        electron_spec = scan.macos_electron_archive_spec(
            this_module,
            electron_archive,
            renames=renames,
            generated=generated,
        )
        libomp_files = scan.macos_libomp_pinned_files(this_module, prefix="Contents/Resources/")
        report = work / "payload-macos-upstream.tsv"
        return scan.payload(
            app_bundle,
            report,
            pinned,
            pinned_archives=[electron_spec],
            pinned_files=libomp_files,
            payload_root=resources_dir,
            extra_forbidden=(str(work.resolve()),),
        )
    return _fallback_public_bundle_scan(
        app_bundle,
        resources_dir,
        work,
        electron_archive=electron_archive,
        renames=renames,
        generated=generated,
    )


def _macho_files_deepest_first(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    found = [p for p in root.rglob("*") if "__pycache__" not in p.parts and is_macho_file(p)]
    return sorted(found, key=lambda p: (-len(p.parts), p.as_posix()))


def ad_hoc_sign(app_bundle: Path) -> None:
    """Strip extended attributes, ad-hoc sign all nested Mach-O binaries/frameworks/helpers inside-out, and verify."""
    run("xattr", "-cr", str(app_bundle))

    # 1. Sign all Mach-O binaries (.so, .dylib, executables) under Contents/Resources/ deepest-first.
    resources_dir = app_bundle / "Contents/Resources"
    for binary in _macho_files_deepest_first(resources_dir):
        run("codesign", "--force", "-s", "-", str(binary))

    # 2. Sign nested frameworks and helper apps under Contents/Frameworks/ inside-out.
    frameworks_dir = app_bundle / "Contents/Frameworks"
    if frameworks_dir.is_dir():
        # Any standalone Mach-O directly under Contents/Frameworks/
        for child in sorted(frameworks_dir.iterdir()):
            if is_macho_file(child):
                run("codesign", "--force", "-s", "-", str(child))
        # Frameworks: inner Mach-O libraries/helpers first, then the .framework bundle itself.
        for fw in sorted(p for p in frameworks_dir.glob("*.framework") if p.is_dir() and not p.is_symlink()):
            fw_main_name = fw.stem
            for inner_app in sorted(
                (p for p in fw.rglob("*.app") if p.is_dir() and not p.is_symlink()),
                key=lambda p: (-len(p.parts), p.as_posix()),
            ):
                for inner_bin in _macho_files_deepest_first(inner_app / "Contents/Resources"):
                    run("codesign", "--force", "-s", "-", str(inner_bin))
                run("codesign", "--force", "-s", "-", str(inner_app))
            for inner_bin in _macho_files_deepest_first(fw):
                if inner_bin.name == fw_main_name:
                    continue
                if any(parent.suffix == ".app" and parent != app_bundle for parent in inner_bin.parents):
                    continue
                run("codesign", "--force", "-s", "-", str(inner_bin))
            run("codesign", "--force", "-s", "-", str(fw))
        # Helper .app bundles (TALYX Helper*.app)
        for helper_app in sorted(p for p in frameworks_dir.glob("*.app") if p.is_dir() and not p.is_symlink()):
            for inner_bin in _macho_files_deepest_first(helper_app / "Contents/Resources"):
                run("codesign", "--force", "-s", "-", str(inner_bin))
            run("codesign", "--force", "-s", "-", str(helper_app))

    # 3. Sign the top-level TALYX.app bundle itself (without --deep) and strictly verify.
    run("codesign", "--force", "-s", "-", str(app_bundle))
    run("codesign", "--verify", "--deep", "--strict", str(app_bundle))


def smoke_check_bundle(app_bundle: Path) -> None:
    """Relocate ``TALYX.app`` and verify CWD-independent venv, bundled ``libomp.dylib`` (zero Homebrew), and Rust engine."""
    smoke_script = (
        "import ctypes, os, pathlib, sys; "
        "resources = pathlib.Path(sys.argv[1]).resolve(); "
        "assert pathlib.Path(sys.prefix).samefile(resources / '.venv'), f'prefix mismatch: {sys.prefix}'; "
        "assert pathlib.Path(sys.base_prefix).samefile(resources / 'python'), f'base_prefix mismatch: {sys.base_prefix}'; "
        "import lightgbm, numpy as np; "
        "lightgbm.Dataset(np.array([[1.0, 2.0], [3.0, 4.0]]), label=[0.0, 1.0]).construct(); "
        "libsystem = ctypes.CDLL('/usr/lib/libSystem.B.dylib'); "
        "libsystem._dyld_image_count.argtypes = []; "
        "libsystem._dyld_image_count.restype = ctypes.c_uint32; "
        "libsystem._dyld_get_image_name.argtypes = [ctypes.c_uint32]; "
        "libsystem._dyld_get_image_name.restype = ctypes.c_char_p; "
        "images = [os.fsdecode(libsystem._dyld_get_image_name(i)) for i in range(libsystem._dyld_image_count()) if libsystem._dyld_get_image_name(i)]; "
        "forbidden = [img for img in images if img.startswith(('/opt/homebrew/', '/usr/local/opt/', '/opt/local/'))]; "
        "assert not forbidden, f'Forbidden external Mach-O images loaded: {forbidden}'; "
        "libomp_imgs = [img for img in images if os.path.basename(img) == 'libomp.dylib']; "
        "expected_omp = resources / 'lib' / 'libomp.dylib'; "
        "assert libomp_imgs and all(pathlib.Path(img).samefile(expected_omp) for img in libomp_imgs), "
        "f'Unexpected libomp.dylib images: {libomp_imgs} (expected {expected_omp})'; "
        "from modules.quant.native.strategy_engine import _talyx_quant_engine; "
        "print('lightgbm:', lightgbm.__version__, 'libomp:', libomp_imgs[0], 'engine abi:', _talyx_quant_engine.abi_version())"
    )
    with tempfile.TemporaryDirectory(prefix="talyx-relocated-smoke-") as relocated_root:
        relocated_app = Path(relocated_root) / APP_BUNDLE_NAME
        run("/usr/bin/ditto", str(app_bundle), str(relocated_app))
        relocated_resources = relocated_app / "Contents/Resources"
        venv_python = relocated_resources / ".venv/bin/python"
        env = {
            "PATH": "/usr/bin:/bin",
            "PYTHONUTF8": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": f"{relocated_resources}:{relocated_resources / 'sdk'}",
        }
        run(
            str(venv_python),
            "-s",
            "-c",
            smoke_script,
            str(relocated_resources),
            cwd="/",
            env=env,
        )


def create_dmg(app_bundle: Path, out_dmg: Path, work: Path) -> Path:
    """Package ``TALYX.app`` and an ``/Applications`` symlink into ``TALYX-macOS-arm64.dmg``."""
    dmg_stage = work / "dmg-stage"
    if dmg_stage.exists():
        shutil.rmtree(dmg_stage)
    dmg_stage.mkdir(parents=True)
    # Use ditto to preserve symlinks, permissions, and ad-hoc signatures inside TALYX.app.
    run("/usr/bin/ditto", str(app_bundle), str(dmg_stage / APP_BUNDLE_NAME))
    os.symlink("/Applications", dmg_stage / "Applications")

    out_dmg.parent.mkdir(parents=True, exist_ok=True)
    tmp_dmg = work / f".{out_dmg.name}.tmp.dmg"
    if tmp_dmg.exists():
        tmp_dmg.unlink()
    run(
        "hdiutil",
        "create",
        "-volname",
        APP_NAME,
        "-srcfolder",
        str(dmg_stage),
        "-ov",
        "-format",
        "UDZO",
        str(tmp_dmg),
    )
    shutil.move(str(tmp_dmg), str(out_dmg))
    return out_dmg


def build(work: Path, out: Path) -> Path:
    """Build, verify, ad-hoc sign, and package ``output/installer/TALYX-macOS-arm64.dmg``."""
    if sys.platform != "darwin":
        raise RuntimeError("installer/build_macos.py builds macOS .app/.dmg bundles and must run on macOS")
    work = work.resolve()
    out = out.resolve()
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    version = read_project_version(ROOT / "pyproject.toml")
    icon_path = ROOT / "desktop/assets/talyx.icns"

    app_bundle, electron_archive, renames, generated = stage_electron_app(
        work,
        version=version,
        icon_path=icon_path,
    )
    resources_dir = app_bundle / "Contents/Resources"
    meta = stage_resources(resources_dir, work, commit=commit)

    # Enforce macOS 14.0 deployment target across all staged Mach-O binaries (.so/.dylib/executables).
    minos_violations = verify_macho_deployment_target(resources_dir)
    if minos_violations:
        raise SystemExit(
            f"macOS {MACOS_DEPLOYMENT_TARGET} deployment target check failed:\n" + "\n".join(minos_violations)
        )

    # Run strict byte-for-byte payload verification BEFORE install_name_tool/codesign mutate Mach-O bytes.
    findings = verify_bundle_payload(
        app_bundle,
        resources_dir,
        work,
        electron_archive=electron_archive,
        renames=renames,
        generated=generated,
    )
    if findings:
        raise SystemExit("macOS payload verification failed:\n" + "\n".join(findings))

    patch_lightgbm_rpath(resources_dir)
    ad_hoc_sign(app_bundle)
    smoke_check_bundle(app_bundle)

    out_dmg = create_dmg(app_bundle, out / DMG_NAME, work)
    digest = file_hash(out_dmg)
    print(
        f"{commit}: {out_dmg} ({out_dmg.stat().st_size:,} bytes) sha256={digest}",
        flush=True,
    )
    print(
        f"macOS arm64 bundle ready (version {version}, Python {meta['python']}, Electron {ELECTRON_VERSION}, libomp {LIBOMP_VERSION})",
        flush=True,
    )
    return out_dmg


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    temp = ROOT / "output/tmp"
    temp.mkdir(parents=True, exist_ok=True)
    electron_cache = ROOT / "output/electron-cache"
    electron_cache.mkdir(parents=True, exist_ok=True)
    os.environ.update(
        TEMP=str(temp),
        TMP=str(temp),
        UV_CACHE_DIR=str(ROOT / "output/uv-cache"),
        npm_config_cache=str(ROOT / "output/npm-cache"),
        electron_config_cache=str(electron_cache),
        ELECTRON_CACHE=str(electron_cache),
    )
    with tempfile.TemporaryDirectory(prefix="build-macos-", dir=OUT) as scratch:
        build(Path(scratch), OUT)
