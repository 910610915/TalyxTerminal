"""On-demand optional ML package manager (XGBoost & CatBoost) for Quant.

Design invariants:
- Stored under ``<quantDataDir>/ml-extras/py<major>.<minor>-<arch>/<pkg>-<ver>/`` with
  ``site-packages/`` and ``manifest.json`` (protected via ``QUANT_PRESERVE_PATHS``).
- Hash-locked installation via ``uv pip install --no-deps --require-hashes --target <staging>``
  respecting TALYX system proxy via ``talyx_sdk.uv.uv_environment()``, verified inside an
  isolated child Python process (placing ``<staging>`` first on ``sys.path``, asserting every
  declared top-level import resolves inside ``<staging>``, plus macOS ``TALYX_LIBOMP_PATH``
  ``RTLD_GLOBAL`` preload) before atomic swap into place.
- Runtime injection NEVER writes to ``PYTHONPATH``; subprocesses receive installed paths via
  ``TALYX_QUANT_ML_EXTRAS_PATHS`` and ``sys.path.append`` them after ``site`` initialization so
  user ``common/requirements.txt`` overlays and host ``.venv`` always take precedence.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from functools import cache
from pathlib import Path
from typing import Any
from uuid import uuid4

from talyx_sdk import ContractError
from talyx_sdk.atomic import write_json_atomic, write_text_atomic
from talyx_sdk.i18n import t
from talyx_sdk.jobs import spawn
from talyx_sdk.uv import uv_environment

from ..native.ml_runtime import LIBOMP_PATH_ENV
from .packages import normalized, requirement_key

OPTIONAL_ML_PACKAGES: tuple[str, ...] = ("xgboost", "catboost")
SETTINGS_SECTION_ID = "quant.optional_packages"
LOCK_PATH = Path(__file__).resolve().parent / "ml_extras_lock.json"
INSTALL_TIMEOUT = 900.0
VERIFY_TIMEOUT = 60.0

_VERIFY_SCRIPT = """
import ctypes
import importlib
import json
import os
import sys
from pathlib import Path

if sys.platform == "darwin":
    libomp = os.environ.get("TALYX_LIBOMP_PATH", "").strip()
    if libomp and Path(libomp).is_file():
        ctypes.CDLL(libomp, mode=ctypes.RTLD_GLOBAL)

staging = Path(os.environ["TALYX_QUANT_ML_EXTRAS_VERIFY_TARGET"]).resolve()
import_names = json.loads(os.environ["TALYX_QUANT_ML_EXTRAS_VERIFY_IMPORTS"])
sys.path.insert(0, str(staging))
importlib.invalidate_caches()
for import_name in import_names:
    mod = importlib.import_module(import_name)
    candidates = []
    mod_file = getattr(mod, "__file__", None)
    if mod_file:
        candidates.append(Path(mod_file).resolve())
    mod_path = getattr(mod, "__path__", None)
    if mod_path:
        for entry in mod_path:
            candidates.append(Path(entry).resolve())
    if not candidates:
        raise RuntimeError(f"Imported module {import_name!r} has no file or package path.")
    if not all(candidate.is_relative_to(staging) for candidate in candidates):
        resolved = ", ".join(str(c) for c in candidates)
        raise RuntimeError(
            f"Imported module {import_name!r} resolved outside staging directory {staging}: {resolved}"
        )
""".strip()


@cache
def load_lock_manifest() -> dict[str, Any]:
    """Load and return the hash-locked optional ML package manifest.

    Each wheel entry records PyPI provenance metadata (``name``, ``version``, ``filename``,
    ``url``, ``size``, ``sha256``). Display download sizes are derived directly from
    ``sum(w["size"])`` via :func:`estimated_download_mb` so wheel metadata remains the
    single source of truth.
    """
    return json.loads(LOCK_PATH.read_text(encoding="utf-8"))


def estimated_download_mb(plat: dict[str, Any]) -> float:
    """Derive display download size in MiB (1 decimal place) from locked wheel byte sizes."""
    total_bytes = sum(int(wheel["size"]) for wheel in plat["wheels"])
    return round(total_bytes / (1024 * 1024), 1)


def _verify_imports(spec: dict[str, Any]) -> list[str]:
    """Return ordered top-level import names to verify in staging for ``spec``."""
    names: list[str] = []
    raw = spec.get("verifyImports")
    if isinstance(raw, list):
        for item in raw:
            cleaned = str(item).strip()
            if cleaned and cleaned not in names:
                names.append(cleaned)
    primary = str(spec["importName"]).strip()
    if primary and primary not in names:
        names.insert(0, primary)
    return names


def current_platform_tag(*, sys_platform: str | None = None, machine: str | None = None) -> str:
    """Return canonical wheel/storage platform tag (``win_amd64`` or ``macosx_arm64``)."""
    plat = (sys_platform or sys.platform).lower()
    mach = (machine or platform.machine()).lower()
    if plat == "win32" and mach in {"amd64", "x86_64", "x64"}:
        return "win_amd64"
    if plat == "darwin" and mach in {"arm64", "aarch64"}:
        return "macosx_arm64"
    return f"{plat}_{mach}"


def required_ml_extra_for_settings(
    settings: dict[str, Any] | None,
    *,
    kind: str | None = None,
    mode: str | None = None,
) -> str | None:
    """Return ``'xgboost'`` or ``'catboost'`` if ``settings`` selects an optional tabular ML package."""
    if kind is not None and kind != "signal":
        return None
    cfg = settings if isinstance(settings, dict) else {}
    effective_mode = mode or cfg.get("mode")
    if effective_mode != "tabular_ml":
        return None
    params = cfg.get("params") if isinstance(cfg.get("params"), dict) else {}
    algo = str(params.get("algorithm") or "").strip().lower()
    return algo if algo in OPTIONAL_ML_PACKAGES else None


def _dir_bytes(path: Path) -> int:
    total = 0
    if not path.is_dir():
        return 0
    for item in path.rglob("*"):
        if item.is_file() and not item.is_symlink():
            with contextlib.suppress(OSError):
                total += item.stat().st_size
    return total


def _default_env_checker(import_name: str) -> bool:
    return importlib.util.find_spec(import_name) is not None


def _overlay_site_packages_dirs(env_root: Path) -> list[Path]:
    dirs: list[Path] = []
    win_site = env_root / "Lib" / "site-packages"
    if win_site.is_dir():
        dirs.append(win_site)
    lib_dir = env_root / "lib"
    if lib_dir.is_dir():
        for site_dir in sorted(lib_dir.glob("python*/site-packages")):
            if site_dir.is_dir():
                dirs.append(site_dir)
    return dirs


def _format_requirements_lock(wheels: list[dict[str, Any]]) -> str:
    """Build a ``--require-hashes`` requirements file from locked wheel metadata."""
    by_pkg: dict[tuple[str, str], list[str]] = {}
    for wheel in wheels:
        key = (str(wheel["name"]), str(wheel["version"]))
        by_pkg.setdefault(key, []).append(str(wheel["sha256"]))
    lines: list[str] = []
    for (name, version), hashes in by_pkg.items():
        hash_args = " ".join(f"--hash=sha256:{digest}" for digest in hashes)
        lines.append(f"{name}=={version} {hash_args}")
    return "\n".join(lines) + "\n"


async def _run_subprocess_in_job(
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: Path,
    timeout: float,
) -> tuple[int, str]:
    """Run ``cmd`` inside a ``talyx_sdk.jobs.Job`` with deterministic process-tree termination on cancel/timeout."""
    spawn_options: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "env": env,
        "cwd": str(cwd),
    }
    if sys.platform == "win32":
        spawn_options["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc, job = await spawn(cmd, **spawn_options)
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    finally:
        async def _reap_tree() -> None:
            await job.ended(seconds=3.0)
            if proc.returncode is None:
                with contextlib.suppress(TimeoutError, OSError):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)

        try:
            job.terminate()
            reap_task = asyncio.create_task(_reap_tree())
            cancelled = False
            while not reap_task.done():
                try:
                    await asyncio.shield(reap_task)
                except asyncio.CancelledError:
                    cancelled = True
            reap_task.result()
            if cancelled:
                raise asyncio.CancelledError
        finally:
            job.close()
    detail = (stderr_b or stdout_b or b"").decode("utf-8", errors="replace").strip()
    return int(proc.returncode or 0), detail


class MlExtrasManager:
    """Manages independent on-demand installation, verification, path injection, and removal of XGBoost & CatBoost."""

    def __init__(
        self,
        ctx: Any,
        data_dir: Path | str,
        packages: Any = None,
        *,
        records: Any = None,
        run_store: Any = None,
        run_controller: Any = None,
        kernels: Any = None,
        platform_tag: str | None = None,
        python_version: str | None = None,
        env_checker: Callable[[str], bool] | None = None,
        installer: Callable[[dict[str, Any], dict[str, Any], Path, Path], Awaitable[None]] | None = None,
        verifier: Callable[[dict[str, Any], Path], Awaitable[None]] | None = None,
    ) -> None:
        self.ctx = ctx
        self.data_dir = Path(data_dir)
        self.packages = packages
        self.records = records
        self.run_store = run_store
        self.run_controller = run_controller
        self.kernels = kernels
        self.platform_tag = platform_tag or current_platform_tag()
        self.python_version = python_version or f"{sys.version_info.major}.{sys.version_info.minor}"
        self.root = self.data_dir / "ml-extras"
        self.platform_dir = self.root / f"py{self.python_version}-{self.platform_tag}"
        self._env_checker = env_checker or _default_env_checker
        self._installer = installer
        self._verifier = verifier
        self._install_locks: dict[str, asyncio.Lock] = {pkg: asyncio.Lock() for pkg in OPTIONAL_ML_PACKAGES}
        self._installing: set[str] = set()
        self._uninstalling: set[str] = set()
        self._install_task_ids: dict[str, str | None] = {pkg: None for pkg in OPTIONAL_ML_PACKAGES}
        self._progress: dict[str, dict[str, Any] | None] = {pkg: None for pkg in OPTIONAL_ML_PACKAGES}
        self._errors: dict[str, str | None] = {pkg: None for pkg in OPTIONAL_ML_PACKAGES}
        self._cleanup_stale_work_dirs()

    def _cleanup_stale_work_dirs(self) -> None:
        if not self.platform_dir.is_dir():
            return
        for child in list(self.platform_dir.iterdir()):
            if child.is_dir() and (child.name.startswith(".staging-") or child.name.startswith(".removing-")):
                shutil.rmtree(child, ignore_errors=True)

    @staticmethod
    def lock_manifest() -> dict[str, Any]:
        return load_lock_manifest()

    def _spec(self, package: str) -> dict[str, Any]:
        pkg = (package or "").strip().lower()
        packages = self.lock_manifest()["packages"]
        if pkg not in packages:
            raise ContractError(
                "invalid_input",
                t("Unknown optional ML package '{package}'; choose xgboost or catboost.", package=package),
            )
        return packages[pkg]

    def _platform_entry(self, spec: dict[str, Any]) -> dict[str, Any]:
        platforms = spec["platforms"]
        if self.platform_tag in platforms:
            return platforms[self.platform_tag]
        # Fallback metadata for unsupported platform status reporting (install still rejects cleanly).
        return next(iter(platforms.values()))

    def package_dir(self, package: str) -> Path:
        spec = self._spec(package)
        return self.platform_dir / f"{spec['id']}-{spec['version']}"

    def site_packages_dir(self, package: str) -> Path:
        return self.package_dir(package) / "site-packages"

    def manifest_path(self, package: str) -> Path:
        return self.package_dir(package) / "manifest.json"

    # ── availability & source detection ───────────────────────────────────────

    def _in_user_overlay(self, package: str) -> bool:
        if self.packages is None:
            return False
        state = getattr(self.packages, "state", None)
        overlay = state.get("overlay") if isinstance(state, dict) else None
        if not isinstance(overlay, dict):
            return False
        interp = overlay.get("interpreterPath")
        if not isinstance(interp, str) or not Path(interp).is_file():
            return False
        target_key = normalized(package)
        for req_spec in overlay.get("packages") or ():
            if isinstance(req_spec, str) and requirement_key(req_spec) == target_key:
                return True
        env_path = overlay.get("environmentPath")
        if isinstance(env_path, str) and Path(env_path).is_dir():
            site_dirs = _overlay_site_packages_dirs(Path(env_path))
            if site_dirs:
                for dist in importlib.metadata.distributions(path=[str(d) for d in site_dirs]):
                    name = dist.metadata.get("Name")
                    if name and normalized(name) == target_key:
                        return True
        return False

    def _in_ml_extras(self, package: str) -> tuple[bool, int | None]:
        spec = self._spec(package)
        if spec["id"] in self._uninstalling:
            return False, None
        m_path = self.manifest_path(package)
        site_dir = self.site_packages_dir(package)
        if not m_path.is_file() or not site_dir.is_dir():
            return False, None
        try:
            manifest = json.loads(m_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False, None
        if not isinstance(manifest, dict):
            return False, None
        if (
            manifest.get("id") != spec["id"]
            or manifest.get("version") != spec["version"]
            or manifest.get("platform") != self.platform_tag
            or manifest.get("pythonVersion") != self.python_version
        ):
            return False, None
        recorded_bytes = manifest.get("installedBytes")
        installed_bytes = int(recorded_bytes) if isinstance(recorded_bytes, int) and recorded_bytes >= 0 else _dir_bytes(site_dir)
        return True, installed_bytes

    def detect_source(self, package: str) -> tuple[str, int | None]:
        """Return ``(source, installed_bytes)`` where source is ``user_overlay | ml_extras | environment | missing``."""
        spec = self._spec(package)
        in_extras, extras_bytes = self._in_ml_extras(spec["id"])
        if self._in_user_overlay(spec["id"]):
            return "user_overlay", extras_bytes if in_extras else None
        if in_extras:
            return "ml_extras", extras_bytes
        if self._env_checker(spec["importName"]):
            return "environment", None
        return "missing", None

    def is_available(self, package: str) -> bool:
        source, _ = self.detect_source(package)
        return source != "missing"

    def installed_package_ids(self) -> list[str]:
        """Return package IDs currently installed in ``<quantDataDir>/ml-extras``."""
        return [pkg for pkg in OPTIONAL_ML_PACKAGES if self._in_ml_extras(pkg)[0]]

    def installed_site_packages(self) -> list[str]:
        """Return installed ``ml-extras`` ``site-packages/`` directory paths (never user overlay or host .venv)."""
        return [str(self.site_packages_dir(pkg)) for pkg in self.installed_package_ids()]

    # ── status & precheck helpers ─────────────────────────────────────────────

    def package_status(self, package: str) -> dict[str, Any]:
        spec = self._spec(package)
        pkg_id = spec["id"]
        plat = self._platform_entry(spec)
        source, _ = self.detect_source(pkg_id)
        in_extras, extras_bytes = self._in_ml_extras(pkg_id)
        installing = pkg_id in self._installing
        if installing:
            state = "installing"
        elif source == "user_overlay":
            state = "user_overlay"
        elif source in {"ml_extras", "environment"}:
            state = "installed"
        else:
            state = "not_installed"
        return {
            "id": pkg_id,
            "displayName": spec["displayName"],
            "version": spec["version"],
            "status": state,
            "source": source,
            "canUninstall": in_extras and not installing,
            "estimatedDownloadMb": estimated_download_mb(plat),
            "installedBytes": extras_bytes if in_extras else None,
            "taskId": self._install_task_ids[pkg_id] if installing else None,
            "progress": dict(self._progress[pkg_id]) if installing and self._progress[pkg_id] else None,
            "error": self._errors[pkg_id],
            "algorithms": list(spec["algorithms"]),
        }

    def status(self) -> dict[str, Any]:
        manifest = self.lock_manifest()
        return {
            "platform": self.platform_tag,
            "pythonVersion": self.python_version,
            "builtInAlternatives": list(manifest["builtInAlternatives"]),
            "packages": [self.package_status(pkg) for pkg in OPTIONAL_ML_PACKAGES],
        }

    def missing_package_details(self, package: str) -> dict[str, Any]:
        spec = self._spec(package)
        plat = self._platform_entry(spec)
        manifest = self.lock_manifest()
        return {
            "package": spec["id"],
            "displayName": spec["displayName"],
            "estimatedDownloadMb": estimated_download_mb(plat),
            "builtInAlternatives": list(manifest["builtInAlternatives"]),
            "settingsSection": SETTINGS_SECTION_ID,
        }

    def missing_package_error(self, package: str) -> ContractError:
        details = self.missing_package_details(package)
        return ContractError(
            "optional_package_missing",
            t(
                "{name} is an optional ML package (~{mb} MB download) and is not installed. "
                "Install it in Settings › Quant › Optional packages, or use a built-in algorithm ({alternatives}).",
                name=details["displayName"],
                mb=details["estimatedDownloadMb"],
                alternatives=", ".join(details["builtInAlternatives"]),
            ),
            details=details,
            execution="not_started",
            effects="none",
        )

    def require_for_settings(
        self,
        settings: dict[str, Any] | None,
        *,
        kind: str | None = None,
        mode: str | None = None,
    ) -> None:
        pkg = required_ml_extra_for_settings(settings, kind=kind, mode=mode)
        if pkg is not None and not self.is_available(pkg):
            raise self.missing_package_error(pkg)

    def require_for_object(self, obj: dict[str, Any] | None) -> None:
        if not isinstance(obj, dict):
            return
        self.require_for_settings(
            obj.get("settings"),
            kind=obj.get("kind"),
            mode=obj.get("mode"),
        )

    def validation_issue_for_settings(
        self,
        settings: dict[str, Any] | None,
        *,
        kind: str | None = None,
        mode: str | None = None,
    ) -> dict[str, Any] | None:
        pkg = required_ml_extra_for_settings(settings, kind=kind, mode=mode)
        if pkg is None or self.is_available(pkg):
            return None
        error = self.missing_package_error(pkg)
        details = error.details
        return {
            "field": "algorithm",
            "code": "optional_package_missing",
            "severity": "error",
            "package": details["package"],
            "displayName": details["displayName"],
            "estimatedDownloadMb": details["estimatedDownloadMb"],
            "builtInAlternatives": details["builtInAlternatives"],
            "settingsSection": details["settingsSection"],
            "message": error.message,
        }

    # ── events & progress ─────────────────────────────────────────────────────

    def _publish_changed(self, package: str) -> None:
        if self.ctx is None:
            return
        publish = getattr(self.ctx, "publish", None)
        if not callable(publish):
            return
        item = self.package_status(package)
        publish(
            "optional_packages_changed",
            {"package": item["id"], "status": item["status"], "source": item["source"]},
        )

    def _report_progress(self, package: str, stage: str, progress: float, message: str, call: Any) -> None:
        payload = {"stage": stage, "progress": round(float(progress), 3), "message": message}
        self._progress[package] = payload
        if call is not None and hasattr(call, "progress"):
            call.progress({"package": package, **payload})

    # ── install & verify ──────────────────────────────────────────────────────

    def _uv_binary(self) -> str:
        bundled = Path(sys.executable).with_name("uv.exe" if sys.platform == "win32" else "uv")
        if bundled.is_file():
            return str(bundled)
        envs = getattr(self.ctx, "environments", None) if self.ctx is not None else None
        if envs is not None and getattr(envs, "uv", None):
            return str(envs.uv)
        found = shutil.which("uv")
        if not found:
            raise ContractError("unavailable", t("Could not locate uv to install optional ML packages."))
        return found

    async def _default_install(
        self,
        spec: dict[str, Any],
        plat: dict[str, Any],
        staging_site: Path,
        req_file: Path,
    ) -> None:
        uv_bin = self._uv_binary()
        uv_env = await asyncio.to_thread(uv_environment)
        cmd = [
            uv_bin,
            "pip",
            "install",
            "--no-config",
            "--no-deps",
            "--require-hashes",
            "--only-binary",
            ":all:",
            "--link-mode",
            "copy",
            "--python",
            sys.executable,
            "--target",
            str(staging_site),
            "-r",
            str(req_file),
        ]
        try:
            rc, detail = await _run_subprocess_in_job(
                cmd,
                env=uv_env,
                cwd=req_file.parent,
                timeout=INSTALL_TIMEOUT,
            )
        except TimeoutError as exc:
            raise ContractError(
                "unavailable",
                t("Installing {name} timed out after {seconds} s.", name=spec["displayName"], seconds=int(INSTALL_TIMEOUT)),
            ) from exc
        except OSError as exc:
            raise ContractError(
                "unavailable",
                t("Could not install {name}: {detail}", name=spec["displayName"], detail=str(exc)),
            ) from exc
        if rc != 0:
            raise ContractError(
                "unavailable",
                t("Could not install {name}: {detail}", name=spec["displayName"], detail=detail[-800:] or f"exit code {rc}"),
            )

    async def _default_verify(self, spec: dict[str, Any], staging_site: Path) -> None:
        import_names = _verify_imports(spec)
        for import_name in import_names:
            if not ((staging_site / import_name).exists() or (staging_site / f"{import_name}.py").exists()):
                raise ContractError(
                    "unavailable",
                    t("Verification of {name} failed: installed files are missing.", name=spec["displayName"]),
                )
        env = {
            key: os.environ[key]
            for key in (
                "SystemRoot", "WINDIR", "TEMP", "TMP", "PATH", "COMSPEC", "PATHEXT",
                "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                "HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL",
                "DYLD_FALLBACK_LIBRARY_PATH", LIBOMP_PATH_ENV,
            )
            if key in os.environ
        }
        env.update(
            PYTHONUTF8="1",
            PYTHONDONTWRITEBYTECODE="1",
            TALYX_QUANT_ML_EXTRAS_VERIFY_TARGET=str(staging_site),
            TALYX_QUANT_ML_EXTRAS_VERIFY_IMPORTS=json.dumps(import_names),
        )
        cmd = [sys.executable, "-B", "-s", "-c", _VERIFY_SCRIPT]
        try:
            rc, detail = await _run_subprocess_in_job(
                cmd,
                env=env,
                cwd=staging_site.parent,
                timeout=VERIFY_TIMEOUT,
            )
        except TimeoutError as exc:
            raise ContractError(
                "unavailable",
                t("Verifying {name} timed out.", name=spec["displayName"]),
            ) from exc
        except OSError as exc:
            raise ContractError(
                "unavailable",
                t("Could not verify {name}: {detail}", name=spec["displayName"], detail=str(exc)),
            ) from exc
        if rc != 0:
            raise ContractError(
                "unavailable",
                t("Verification of {name} failed: {detail}", name=spec["displayName"], detail=detail[-800:] or f"exit code {rc}"),
            )

    def _atomic_swap(self, staging_dir: Path, target_dir: Path) -> None:
        backup_dir: Path | None = None
        if target_dir.exists():
            backup_dir = target_dir.with_name(f".removing-{target_dir.name}-{uuid4().hex[:8]}")
            target_dir.rename(backup_dir)
        try:
            staging_dir.rename(target_dir)
        except OSError:
            if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
                with contextlib.suppress(OSError):
                    backup_dir.rename(target_dir)
            raise
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)

    async def install(self, package: str, *, call: Any = None) -> dict[str, Any]:
        """Download, hash-verify, import-verify, and atomically install one optional ML package."""
        spec = self._spec(package)
        pkg_id = spec["id"]
        platforms = spec["platforms"]
        if self.platform_tag not in platforms:
            raise ContractError(
                "unavailable",
                t(
                    "{name} does not have a locked optional package build for platform '{platform}'.",
                    name=spec["displayName"],
                    platform=self.platform_tag,
                ),
            )
        plat = platforms[self.platform_tag]
        lock = self._install_locks[pkg_id]
        if lock.locked():
            if pkg_id in self._uninstalling:
                raise ContractError(
                    "conflict",
                    t("{name} is currently being uninstalled.", name=spec["displayName"]),
                )
            raise ContractError(
                "conflict",
                t("{name} installation is already running.", name=spec["displayName"]),
            )

        async with lock:
            self._installing.add(pkg_id)
            self._install_task_ids[pkg_id] = getattr(call, "task_id", None) if call is not None else None
            self._errors[pkg_id] = None
            self.platform_dir.mkdir(parents=True, exist_ok=True)
            staging_dir = self.platform_dir / f".staging-{pkg_id}-{uuid4().hex[:12]}"
            staging_site = staging_dir / "site-packages"
            req_file = staging_dir / "requirements.txt"
            try:
                staging_site.mkdir(parents=True, exist_ok=True)
                write_text_atomic(req_file, _format_requirements_lock(plat["wheels"]), encoding="utf-8", newline="\n")
                self._report_progress(
                    pkg_id,
                    "downloading",
                    0.15,
                    t("Downloading and installing {name}…", name=spec["displayName"]),
                    call,
                )
                self._publish_changed(pkg_id)

                if self._installer is not None:
                    await self._installer(spec, plat, staging_site, req_file)
                else:
                    await self._default_install(spec, plat, staging_site, req_file)

                self._report_progress(
                    pkg_id,
                    "verifying",
                    0.8,
                    t("Verifying {name}…", name=spec["displayName"]),
                    call,
                )
                if self._verifier is not None:
                    await self._verifier(spec, staging_site)
                else:
                    await self._default_verify(spec, staging_site)

                self._report_progress(
                    pkg_id,
                    "finalizing",
                    0.95,
                    t("Finalizing {name}…", name=spec["displayName"]),
                    call,
                )
                with contextlib.suppress(OSError):
                    req_file.unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    (staging_site / ".lock").unlink(missing_ok=True)

                installed_bytes = await asyncio.to_thread(_dir_bytes, staging_site)
                manifest_payload = {
                    "schemaVersion": 1,
                    "id": pkg_id,
                    "displayName": spec["displayName"],
                    "version": spec["version"],
                    "importName": spec["importName"],
                    "pythonVersion": self.python_version,
                    "platform": self.platform_tag,
                    "wheels": plat["wheels"],
                    "installedBytes": installed_bytes,
                    "installedAt": int(time.time() * 1000),
                }
                write_json_atomic(staging_dir / "manifest.json", manifest_payload, sort_keys=True)
                target_dir = self.package_dir(pkg_id)
                await asyncio.to_thread(self._atomic_swap, staging_dir, target_dir)
                self._progress[pkg_id] = None
                self._errors[pkg_id] = None
                if call is not None and hasattr(call, "progress"):
                    call.progress({"package": pkg_id, "stage": "completed", "progress": 1.0})
            except asyncio.CancelledError:
                self._installing.discard(pkg_id)
                self._install_task_ids[pkg_id] = None
                self._progress[pkg_id] = None
                await asyncio.to_thread(shutil.rmtree, staging_dir, True)
                self._publish_changed(pkg_id)
                raise
            except ContractError as exc:
                self._installing.discard(pkg_id)
                self._install_task_ids[pkg_id] = None
                self._progress[pkg_id] = None
                self._errors[pkg_id] = exc.message
                await asyncio.to_thread(shutil.rmtree, staging_dir, True)
                self._publish_changed(pkg_id)
                raise
            except Exception as exc:
                self._installing.discard(pkg_id)
                self._install_task_ids[pkg_id] = None
                self._progress[pkg_id] = None
                msg = t("Could not install {name}: {detail}", name=spec["displayName"], detail=str(exc))
                self._errors[pkg_id] = msg
                await asyncio.to_thread(shutil.rmtree, staging_dir, True)
                self._publish_changed(pkg_id)
                raise ContractError("unavailable", msg) from exc
            finally:
                self._installing.discard(pkg_id)
                self._install_task_ids[pkg_id] = None

        self._publish_changed(pkg_id)
        return self.package_status(pkg_id)

    # ── uninstall & active-use conflict checks ────────────────────────────────

    @staticmethod
    def _run_may_use_package(run: dict[str, Any], package: str, injected: set[str]) -> bool:
        req_pkg = required_ml_extra_for_settings(
            run.get("settings"),
            kind=run.get("objectKind"),
        )
        if req_pkg == package:
            return True
        if package not in injected:
            return False
        settings = run.get("settings") if isinstance(run.get("settings"), dict) else {}
        data_req = run.get("dataRequest") if isinstance(run.get("dataRequest"), dict) else {}
        settings_data = settings.get("data") if isinstance(settings.get("data"), dict) else {}
        return (
            run.get("objectKind") == "strategy"
            or settings.get("mode") == "code"
            or data_req.get("universe") == "code"
            or settings_data.get("universe") == "code"
        )

    def _active_run_conflicts(self, package: str) -> list[str]:
        controller = self.run_controller
        if controller is None and self.run_store is not None:
            controller = getattr(self.run_store, "jobs", None)
        if controller is None:
            return []
        active_map = getattr(controller, "active", None) or {}
        active_runs = getattr(controller, "active_runs", None) or {}
        analyses = getattr(controller, "analyses", None) or set()
        active_extras = getattr(controller, "active_ml_extras", None) or {}
        records = self.records
        if records is None and self.run_store is not None:
            records = getattr(self.run_store, "records", None)

        conflicts: list[str] = []
        seen_parent_runs: set[str] = set()
        exec_ids = list(dict.fromkeys([*active_map.keys(), *active_runs.keys(), *active_extras.keys()]))
        for exec_id in exec_ids:
            parent_run_id = active_runs.get(exec_id, exec_id)
            seen_parent_runs.add(parent_run_id)
            run = records.find("qrun", parent_run_id) if records is not None else None
            injected = set(active_extras.get(exec_id) or ()) | set(active_extras.get(parent_run_id) or ())
            if run is not None:
                if self._run_may_use_package(run, package, injected):
                    conflicts.append(exec_id)
            elif package in injected:
                conflicts.append(exec_id)

        for rid in analyses:
            if rid in seen_parent_runs or rid in conflicts:
                continue
            run = records.find("qrun", rid) if records is not None else None
            injected = set(active_extras.get(rid) or ())
            if run is not None:
                if self._run_may_use_package(run, package, injected):
                    conflicts.append(rid)
            elif package in injected:
                conflicts.append(rid)
        return conflicts

    def _active_kernel_conflicts(self, package: str) -> list[str]:
        kernels = self.kernels
        if kernels is None and self.packages is not None:
            kernels = getattr(self.packages, "kernels", None)
        if kernels is None:
            return []
        sessions = getattr(kernels, "sessions", None) or {}
        in_extras = self._in_ml_extras(package)[0]
        names: list[str] = []
        for session in sessions.values():
            state = getattr(session, "state", "stopped")
            if state in {"stopped", "dead"}:
                continue
            used = getattr(session, "ml_extras_packages", None)
            if used is None:
                env = getattr(session, "environment", None) or {}
                used = env.get("mlExtrasPackages")
            if (used and package in used) or (state in {"preparing", "starting", "restarting"} and in_extras):
                names.append(str(getattr(session, "name", getattr(session, "object_id", "notebook"))))
        return names

    def _ensure_not_in_use(self, spec: dict[str, Any]) -> None:
        pkg_id = spec["id"]
        run_conflicts = self._active_run_conflicts(pkg_id)
        if run_conflicts:
            raise ContractError(
                "conflict",
                t(
                    "Cannot uninstall {name} while an active Quant run is using it.",
                    name=spec["displayName"],
                ),
                details={"runIds": run_conflicts},
            )
        kernel_conflicts = self._active_kernel_conflicts(pkg_id)
        if kernel_conflicts:
            raise ContractError(
                "conflict",
                t(
                    "Cannot uninstall {name} while a running notebook kernel ({notebooks}) may use it. "
                    "Stop or restart the kernel first.",
                    name=spec["displayName"],
                    notebooks=", ".join(kernel_conflicts[:3]),
                ),
                details={"notebooks": kernel_conflicts},
            )

    async def uninstall(self, package: str) -> dict[str, Any]:
        """Remove an installed optional ML package from ``<quantDataDir>/ml-extras/``."""
        spec = self._spec(package)
        pkg_id = spec["id"]
        lock = self._install_locks[pkg_id]
        if lock.locked():
            if pkg_id in self._uninstalling:
                raise ContractError(
                    "conflict",
                    t("{name} is currently being uninstalled.", name=spec["displayName"]),
                )
            raise ContractError(
                "conflict",
                t("{name} is currently being installed.", name=spec["displayName"]),
            )

        async with lock:
            self._ensure_not_in_use(spec)

            in_extras, _ = self._in_ml_extras(pkg_id)
            if not in_extras:
                source, _ = self.detect_source(pkg_id)
                if source == "user_overlay":
                    raise ContractError(
                        "conflict",
                        t(
                            "{name} is provided by your Extra packages overlay (requirements.txt) and cannot be uninstalled here.",
                            name=spec["displayName"],
                        ),
                    )
                if source == "environment":
                    raise ContractError(
                        "conflict",
                        t(
                            "{name} is provided by the base Python environment and cannot be uninstalled here.",
                            name=spec["displayName"],
                        ),
                    )
                return self.package_status(pkg_id)

            target_dir = self.package_dir(pkg_id)
            removing_dir = target_dir.with_name(f".removing-{pkg_id}-{uuid4().hex[:12]}")
            self._uninstalling.add(pkg_id)
            try:
                try:
                    await asyncio.to_thread(target_dir.rename, removing_dir)
                except OSError as exc:
                    raise ContractError(
                        "conflict",
                        t(
                            "Cannot uninstall {name} while its files are in use by a running process.",
                            name=spec["displayName"],
                        ),
                    ) from exc
                await asyncio.to_thread(shutil.rmtree, removing_dir, True)
                self._errors[pkg_id] = None
            finally:
                self._uninstalling.discard(pkg_id)

        self._publish_changed(pkg_id)
        return self.package_status(pkg_id)
