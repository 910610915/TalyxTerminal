"""Build the Windows installers from the committed checkout.

Two installers come from one build (output/installer):

- ``TALYX-Setup-x64.exe``, the full installer: the program and its dependencies.
- ``TALYX-Update-x64-<fingerprint>.exe``, the update package: TALYX's own program alone. It installs only over the
  dependencies it was built for, whose fingerprint (``dependencies``) it is named by, and replaces the program there.

The dependencies are what the program runs on and does not change from version to version (``DEPENDENCIES``): the
Python runtime, the environment uv installs from uv.lock (with uv itself), and the pinned official Electron runtime
(``electron/``). Their fingerprint is taken from the files as built, so whatever changes in them changes it; the full
installer writes it beside the program (``dependencies.json``) and the update package checks it before it changes
anything (installer/setup.iss). host/updates.py chooses between the two by it.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
import zipfile
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "output/installer"
INNO_URL = "https://api.nuget.org/v3-flatcontainer/tools.innosetup/6.7.3/tools.innosetup.6.7.3.nupkg"
INNO_HASH = "f780898e402ff80612cc8d9fcb8c6e02932bd1cb4c900ffdaa31f9341cfb49f4"
ELECTRON_VERSION = "35.7.5"
ELECTRON_ARCHIVE_NAME = f"electron-v{ELECTRON_VERSION}-win32-x64.zip"
ELECTRON_URL = (
    f"https://github.com/electron/electron/releases/download/v{ELECTRON_VERSION}/{ELECTRON_ARCHIVE_NAME}"
)
# Cross-checked against official Electron v35.7.5 SHASUMS256.txt.
ELECTRON_HASH = "b87b2d6167845ece1d373eb37f5ce49868a07ec90203de44b6bd415d6c673c6d"
# Static version-independent Electron app shim so TALYX version bumps keep electron/ and dependencies.json stable.
ELECTRON_APP_SHIM: dict[str, bytes] = {
    "package.json": (
        json.dumps(
            {
                "name": "talyx",
                "productName": "TALYX",
                "version": "1.0.0",
                "private": True,
                "main": "index.cjs",
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8"),
    "index.cjs": b'require("../../../desktop/dist/main.cjs");\n',
}
UV_WHEEL = (
    "https://files.pythonhosted.org/packages/2a/06/bda383b338dd21bcd74c9b4ba47301315573fdb5aba46fe40835f8299482/"
    "uv-0.12.21-py3-none-win_amd64.whl#sha256=8c7c3eb32d84c711906dedd09df7379cf4d9f5bb84b8e58a1244ca0a8a1209d4"
)
FULL = "TALYX-Setup-x64.exe"
UPDATE = "TALYX-Update-x64-{}.exe"   # the first 16 digits of the dependencies' fingerprint (host/updates.py)
# Tracked paths included in the installed program payload (Rust crate sources stay build-only).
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
# The installed folders the update package leaves as they are. The project itself is installed into the environment
# too (the talyx wheel, for its entry points): those entries are the program's (`PROJECT`).
DEPENDENCIES = ("python", ".venv", "electron")
SITE = ".venv/Lib/site-packages"
PROJECT = ("host", "talyx_sdk", "talyx-*.dist-info")
# Written by the installers about the files, differing between two builds of the same dependencies and not read when
# TALYX runs: each package's file list with hashes, uv's cache stamp (the wheel's time) and where a local wheel was
# installed from (the build folder), and the environment's configuration (rewritten by the installer; the runtime's
# version is in its files).
UNREAD = ("*.dist-info/RECORD", "*.dist-info/uv_cache.json", "*.dist-info/direct_url.json", ".venv/pyvenv.cfg")
_DESKTOP_RUNTIME_ENTRIES = frozenset({"dist", "assets"})


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def system_node() -> str:
    node = shutil.which("node")
    if not node:
        raise FileNotFoundError("Node.js ('node') was not found on PATH")
    return node


def npm_executable() -> str:
    return shutil.which("npm.cmd") or shutil.which("npm") or "npm"


def check_hash(path: Path, expected: str) -> None:
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError(f"SHA-256 mismatch: {path}")


def project_entry(relative: PurePosixPath) -> bool:
    """Whether an installed file is the project's own copy in the environment (program, not dependency)."""
    site = PurePosixPath(SITE)
    return relative.is_relative_to(site) and len(relative.parts) > len(site.parts) and any(
        fnmatch.fnmatch(relative.parts[len(site.parts)], pattern) for pattern in PROJECT)


def dependency(relative: PurePosixPath) -> bool:
    return any(relative.is_relative_to(part) for part in DEPENDENCIES) and not project_entry(relative)


def counted(relative: PurePosixPath) -> bool:
    """Whether a dependency file is part of the fingerprint."""
    return ("__pycache__" not in relative.parts and relative.suffix != ".pyc"
            and not any(relative.match(pattern) for pattern in UNREAD))


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def dependencies(app: Path) -> dict:
    """The fingerprint of the installed dependencies: every file's path and content, part by part."""
    parts = {}
    # Read side by side: freshly built files are slow to open the first time (the virus scanner reads each one).
    with ThreadPoolExecutor(8) as pool:
        for part in DEPENDENCIES:
            files = sorted(
                (PurePosixPath(path.relative_to(app).as_posix()) for path in (app / part).rglob("*") if path.is_file()),
                key=str,
            )
            files = [relative for relative in files if dependency(relative) and counted(relative)]
            digest = hashlib.sha256()
            for relative, found in zip(files, pool.map(file_hash, [app / relative for relative in files])):
                digest.update(f"{relative}\0{found}\n".encode())
            parts[part] = digest.hexdigest()
    python = subprocess.check_output(
        [app / "python/python.exe", "-I", "-c", "import platform; print(platform.python_version())"],
        text=True,
    ).strip()
    return {
        "fingerprint": hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest(),
        "python": python,
        "electron": ELECTRON_VERSION,
        "parts": parts,
    }


def _electron_cache_candidates(cache_dirs: Sequence[Path]) -> list[Path]:
    dirs: list[Path] = [Path(d) for d in cache_dirs]
    for env_key in ("electron_config_cache", "ELECTRON_CACHE"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            dirs.append(Path(raw))
    dirs.append(ROOT / "output/electron-cache")
    dirs.append(ROOT / "output/release-cache/electron")
    candidates: list[Path] = []
    seen: set[Path] = set()
    for base in dirs:
        if not base.is_dir():
            continue
        direct = base / ELECTRON_ARCHIVE_NAME
        if direct.is_file():
            resolved = direct.resolve()
            if resolved not in seen:
                seen.add(resolved)
                candidates.append(resolved)
        for child in sorted(base.iterdir()):
            if not child.is_dir():
                continue
            nested = child / ELECTRON_ARCHIVE_NAME
            if nested.is_file():
                resolved = nested.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    candidates.append(resolved)
    return candidates


def fetch_electron_zip(work: Path, *, cache_dirs: Sequence[Path] = ()) -> Path:
    """Return a locally cached or freshly downloaded official Electron zip verified against ``ELECTRON_HASH``."""
    for candidate in _electron_cache_candidates(cache_dirs):
        if file_hash(candidate) == ELECTRON_HASH:
            return candidate
    dest = work / ELECTRON_ARCHIVE_NAME
    part = dest.with_name(dest.name + ".part")
    urllib.request.urlretrieve(ELECTRON_URL, part)
    check_hash(part, ELECTRON_HASH)
    part.replace(dest)
    return dest


def stage_electron(
    app: Path,
    work: Path,
    *,
    electron_zip: Path | None = None,
    cache_dirs: Sequence[Path] = (),
) -> Path:
    """Extract the pinned official Electron runtime into ``app/electron`` with ``TALYX.exe`` and the 2-file shim."""
    archive = electron_zip if electron_zip is not None else fetch_electron_zip(work, cache_dirs=cache_dirs)
    check_hash(archive, ELECTRON_HASH)
    electron_dir = app / "electron"
    if electron_dir.exists():
        shutil.rmtree(electron_dir)
    electron_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(electron_dir)
    raw_exe = electron_dir / "electron.exe"
    target_exe = electron_dir / "TALYX.exe"
    if not raw_exe.is_file():
        raise FileNotFoundError(f"Expected electron.exe inside {archive}")
    raw_exe.replace(target_exe)
    (electron_dir / "resources" / "default_app.asar").unlink(missing_ok=True)
    shim_dir = electron_dir / "resources" / "app"
    shim_dir.mkdir(parents=True, exist_ok=True)
    for rel_name, content in ELECTRON_APP_SHIM.items():
        (shim_dir / rel_name).write_bytes(content)
    return archive


def _unlink_dir_or_junction(path: Path) -> None:
    if not (path.exists() or path.is_symlink()):
        return
    if os.name == "nt" and path.is_junction():
        os.rmdir(path)
    elif path.is_symlink():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


def _link_dir(link_path: Path, target: Path) -> None:
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target)],
            check=True,
            capture_output=True,
            text=True,
        )
    else:
        os.symlink(target, link_path, target_is_directory=True)


def stage_desktop(
    app: Path,
    *,
    node: str | Path | None = None,
    prebuilt_node_modules: Path | None = None,
) -> None:
    """Compile ``desktop/dist/{main,preload}.cjs`` and strip build-only sources/node_modules from ``app/desktop``."""
    desktop = app / "desktop"
    node_cmd = str(node) if node is not None else system_node()
    staged_nm = desktop / "node_modules"
    _unlink_dir_or_junction(staged_nm)
    linked_nm = False
    try:
        if prebuilt_node_modules is not None and prebuilt_node_modules.is_dir():
            _link_dir(staged_nm, prebuilt_node_modules)
            linked_nm = True
        else:
            env = {**os.environ, "ELECTRON_SKIP_BINARY_DOWNLOAD": "1"}
            run(npm_executable(), "ci", "--no-audit", "--no-fund", cwd=desktop, env=env)
        run(node_cmd, "scripts/build.mjs", cwd=desktop)
    finally:
        if linked_nm or staged_nm.exists() or staged_nm.is_symlink():
            _unlink_dir_or_junction(staged_nm)

    for required in (desktop / "dist" / "main.cjs", desktop / "dist" / "preload.cjs", desktop / "assets" / "talyx.ico"):
        if not required.is_file():
            raise FileNotFoundError(f"Expected built desktop runtime file: {required}")

    for entry in list(desktop.iterdir()):
        if entry.name not in _DESKTOP_RUNTIME_ENTRIES:
            _unlink_dir_or_junction(entry)


def build_quant_engine(
    app: Path,
    python: Path,
    *,
    repo_root: Path = ROOT,
    commit: str | None = None,
    work: Path | None = None,
) -> Path:
    """Compile and copy the sanitized Quant Rust engine ``.pyd`` into ``app/modules/quant/native/strategy_engine/``.

    When ``commit`` is supplied (as in ``stage()``), the Rust crate and build script are exported from that
    exact commit via ``git archive`` so the compiled native binary can never drift from the packaged Python.
    """
    eff_repo = repo_root
    if commit is not None:
        stage_base = work if work is not None else app.parent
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
    dest = app / "modules/quant/native/strategy_engine"
    target_dir = repo_root / "output/cargo-target"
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
    )
    return dest


def stage(work: Path) -> Path:
    """The installed program and its dependencies, built from the committed checkout."""
    work = work.resolve()
    app = work / "app"
    app.mkdir()
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    print(f"Packaging {commit}", flush=True)
    archive = work / "source.tar"
    run("git", "archive", "-o", archive, commit, "--", *ARCHIVE_PATHS, cwd=ROOT)
    with tarfile.open(archive) as source:
        source.extractall(app, filter="data")

    base = Path(subprocess.check_output(
        ["uv", "python", "find", "--system", "--managed-python", "--no-project", "3.13"], text=True,
    ).strip()).parent
    shutil.copytree(base, app / "python",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "site-packages"))
    env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(app / ".venv"), "UV_LINK_MODE": "copy"}
    run("uv", "venv", "--relocatable", "--python", app / "python/python.exe", app / ".venv", env=env, cwd=app)
    run("uv", "sync", "--locked", "--no-dev", "--no-editable", env=env, cwd=app)
    python = app / ".venv/Scripts/python.exe"
    run(python, "-I", "-c", "import pathlib, sys; assert pathlib.Path(sys.base_prefix).samefile(sys.argv[1])",
        app / "python", cwd=app)
    run("uv", "pip", "install", "--no-deps", "--python", python, UV_WHEEL, env=env, cwd=app)
    build_quant_engine(app, python, commit=commit, work=work)
    stage_electron(app, work)

    node = system_node()
    stage_desktop(app, node=node)

    web = app / "web"
    run(npm_executable(), "ci", "--no-audit", "--no-fund", cwd=web)
    run(node, "scripts/typecheck.mjs", cwd=web)
    shutil.copy2(ROOT / "installer/frontend.mjs", web)
    run(node, "--max-old-space-size=4096", "frontend.mjs", cwd=web)
    (web / "frontend.mjs").unlink()
    # Installed builds serve compiled web/dist directly from the Host; drop build-only node_modules
    # so neither the full installer nor the compact update package ships it.
    shutil.rmtree(web / "node_modules")
    shutil.copy2(ROOT / "installer/launch.py", app)
    return app


def program(app: Path, update: Path) -> None:
    """The update package's payload: every installed file but the dependencies (and their fingerprint)."""
    record = next((app / SITE).glob("talyx-*.dist-info")) / "RECORD"
    for line in record.read_text(encoding="utf8").splitlines():
        installed = PurePosixPath(SITE) / line.split(",")[0]
        if not project_entry(installed):   # the update package would leave this one behind, out of step with the rest
            raise ValueError(f"The project installs {installed}, outside {PROJECT}")
    for path in app.rglob("*"):
        relative = PurePosixPath(path.relative_to(app).as_posix())
        if path.is_file() and not dependency(relative) and relative != PurePosixPath("dependencies.json"):
            (update / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, update / relative)


def tools(work: Path) -> Path:
    """Inno Setup's compiler, verified by SHA-256."""
    package = work / "inno.zip"
    urllib.request.urlretrieve(INNO_URL, package)
    check_hash(package, INNO_HASH)
    with zipfile.ZipFile(package) as compiler:
        compiler.extractall(work / "inno")
    return work / "inno/tools/ISCC.exe"


def compile_installer(iscc: Path, work: Path, payload: Path, script: Path, fingerprint: str | None = None) -> Path:
    """The full installer of `payload`, or with `fingerprint` the update package that installs it over those dependencies."""
    version = tomllib.loads((payload / "pyproject.toml").read_text(encoding="utf8"))["project"]["version"]
    update = [f"/DDependencies={fingerprint}", "/DKept=" + ";".join(part.replace("/", "\\") for part in DEPENDENCIES),
              "/DProject=" + ";".join(f"{SITE}/{entry}".replace("/", "\\") for entry in PROJECT)]
    run(iscc, "/Qp", f"/DPayload={payload}", f"/DBuild={work}", f"/DVersion={version}", *(update if fingerprint else []), script)
    return work / (UPDATE.format(fingerprint[:16]) if fingerprint else FULL)


def build(work: Path, out: Path) -> dict:
    """Both installers and the dependencies' fingerprint (``dependencies.json``) into `out`."""
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    app = stage(work)
    found = dependencies(app)
    (app / "dependencies.json").write_text(json.dumps(found, indent=1), encoding="utf8")
    update = work / "update"
    program(app, update)
    iscc = tools(work)
    script = ROOT / "installer/setup.iss"
    installers = [compile_installer(iscc, work, app, script), compile_installer(iscc, work, update, script, found["fingerprint"])]
    for old in out.glob(UPDATE.format("*")):
        old.unlink()
    shutil.copy2(app / "dependencies.json", out)
    for installer in installers:
        installer.replace(out / installer.name)
        print(f"{commit}: {out / installer.name} ({(out / installer.name).stat().st_size:,} bytes)", flush=True)
    print(f"Dependencies {found['fingerprint']} (Python {found['python']}, Electron {found['electron']})", flush=True)
    return found


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    temp = ROOT / "output/tmp"
    temp.mkdir(exist_ok=True)
    electron_cache = ROOT / "output/electron-cache"
    electron_cache.mkdir(exist_ok=True)
    os.environ.update(
        TEMP=str(temp),
        TMP=str(temp),
        UV_CACHE_DIR=str(ROOT / "output/uv-cache"),
        npm_config_cache=str(ROOT / "output/npm-cache"),
        electron_config_cache=str(electron_cache),
        ELECTRON_CACHE=str(electron_cache),
    )
    with tempfile.TemporaryDirectory(prefix="build-", dir=OUT) as scratch:
        build(Path(scratch), OUT)
