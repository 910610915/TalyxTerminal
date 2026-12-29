"""External module (3m) lifecycle: inspection, install, atomic upgrade, zero-network rollback, update checks and logs."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
import sysconfig
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from talyx_sdk.atomic import write_json_atomic
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.jobs import spawn
from talyx_sdk.uv import uv_environment

from . import catalog as catalog_module
from .files import finish_before_cancel
from .module_packages import (
    GitHubTarget,
    SourceRecord,
    StagedPackage,
    compare_versions,
    download_github_package,
    normalize_repository_slug,
    parse_github_source,
    platform_version_satisfies,
    rename_with_retry,
    resolve_github_target,
    rmtree_with_retry,
    stage_to_two_layer,
)
from .secrets import redact_text
from .supervisor import wait_process_ready
from .updates import current_version

if TYPE_CHECKING:
    from .app import Host

log = logging.getLogger("talyx.module_lifecycle")

UPGRADE_READY_SECONDS = 30.0
ENV_READY_MARKER = ".talyx-env-ready.json"
MAX_LOG_CHARS_HARD_CAP = 16_000
CONTRACT_GENERATE_TIMEOUT = 60.0
UV_VENV_TIMEOUT = 60.0
SYSCONFIG_PROBE_TIMEOUT = 30.0
UV_PIP_INSTALL_TIMEOUT = 300.0
_PURELIB_MARKER = "__TALYX_PURELIB__:"


def resolve_uv_executable() -> str | None:
    """Locate bundled uv beside the active interpreter first, falling back to PATH."""
    bundled = Path(sys.executable).with_name("uv.exe" if sys.platform == "win32" else "uv")
    if bundled.is_file():
        return str(bundled)
    return shutil.which("uv")


async def run_bounded_subprocess(
    args: Sequence[str],
    *,
    timeout: float,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
) -> tuple[int, str]:
    """Run a child process in its own Job Object with DEVNULL stdin, timeout, and full-tree cleanup."""
    options: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.STDOUT,
        "env": env,
        "cwd": str(cwd) if cwd is not None else None,
    }
    if sys.platform == "win32":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc, job = await spawn(args, **options)
    try:
        output_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        returncode = 0 if proc.returncode is None else proc.returncode
        return returncode, output_bytes.decode("utf-8", "replace")
    finally:
        async def _reap_tree() -> None:
            await job.ended()
            if proc.returncode is None:
                with contextlib.suppress(TimeoutError, OSError):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)

        try:
            job.terminate()
            await finish_before_cancel(_reap_tree())
        finally:
            job.close()


async def run_contract_generator(
    python_exe: str,
    platform_root: Path,
    module_dir: Path,
    *,
    env: dict[str, str],
) -> None:
    """Run ``scripts/contracts/generate.py`` for ``module_dir`` in a bounded Job Object."""
    try:
        returncode, output = await run_bounded_subprocess(
            [
                python_exe,
                "-B",
                "-X",
                "utf8",
                str(platform_root / "scripts/contracts/generate.py"),
                "--module-dir",
                str(module_dir),
            ],
            timeout=CONTRACT_GENERATE_TIMEOUT,
            env=env,
            cwd=platform_root,
        )
    except TimeoutError as exc:
        raise ContractError(
            "unavailable",
            t("Generating the contract timed out after {seconds} s.", seconds=int(CONTRACT_GENERATE_TIMEOUT)),
        ) from exc
    except OSError as exc:
        raise ContractError(
            "unavailable",
            t("Could not run contract generator ({exc}).", exc=exc),
        ) from exc
    if returncode != 0:
        raw = output[-3000:].strip()
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        summary = lines[-1] if lines else "contract generation failed"
        raise ContractError(
            "invalid_module",
            t("Its contract could not be generated: {summary}", summary=summary),
            {"output": raw},
        )


def _shared_site_packages() -> list[str]:
    return list(dict.fromkeys(p for p in (sysconfig.get_path("purelib"), sysconfig.get_path("platlib")) if p))


def _source_record_for_local(manifest: dict[str, Any]) -> SourceRecord:
    return SourceRecord(
        sourceType="local",
        repo=normalize_repository_slug(manifest.get("repository")),
    )


def _environment_ready(folder: Path, python: Path, requirements: list[str]) -> bool:
    marker = folder / ENV_READY_MARKER
    if not python.exists() or not marker.is_file():
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        data.get("requirements") == list(requirements)
        and data.get("basePython") == sys.executable
        and data.get("pythonVersion") == sys.version
        and data.get("shared") == _shared_site_packages()
    )


async def ensure_environment_for(host: Host, module_id: str, requirements: list[str]) -> tuple[Path, str | None]:
    """Build or reuse a content-addressed Python environment ``<id>-<req_hash>`` without touching other versions."""
    folder = host.catalog.environment_folder(module_id, requirements)
    python = folder / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if _environment_ready(folder, python, requirements):
        return python, None
    if folder.exists():
        await asyncio.to_thread(rmtree_with_retry, folder, ignore_errors=True)
    uv_bin = resolve_uv_executable()
    if uv_bin is None:
        return python, "Its Python environment could not be created: uv was not found."
    safe_cwd = folder.parent
    try:
        await asyncio.to_thread(safe_cwd.mkdir, parents=True, exist_ok=True)
    except OSError as exc:
        return python, f"Its Python environment could not be created:\n{exc}"
    uv_env = await asyncio.to_thread(uv_environment)
    ready = False
    try:
        try:
            code, output = await run_bounded_subprocess(
                [
                    uv_bin,
                    "--no-config",
                    "venv",
                    "--no-project",
                    "--link-mode",
                    "copy",
                    "--python",
                    sys.executable,
                    str(folder),
                ],
                timeout=UV_VENV_TIMEOUT,
                env=uv_env,
                cwd=safe_cwd,
            )
        except TimeoutError:
            return python, f"Its Python environment could not be created: timed out after {int(UV_VENV_TIMEOUT)} s."
        except OSError as exc:
            return python, f"Its Python environment could not be created:\n{exc}"
        if code != 0:
            return python, f"Its Python environment could not be created:\n{output[-3000:]}"

        try:
            code, output = await run_bounded_subprocess(
                [
                    str(python),
                    "-B",
                    "-X",
                    "utf8",
                    "-c",
                    f"import sysconfig; print({_PURELIB_MARKER!r} + sysconfig.get_path('purelib'))",
                ],
                timeout=SYSCONFIG_PROBE_TIMEOUT,
                cwd=safe_cwd,
            )
            if code != 0:
                return python, f"Its Python environment could not be configured:\n{output[-3000:]}"
            purelib_line = next(
                (
                    line.removeprefix(_PURELIB_MARKER).strip()
                    for line in reversed(output.splitlines())
                    if line.startswith(_PURELIB_MARKER)
                ),
                "",
            )
            if not purelib_line:
                return python, f"Its Python environment could not be configured:\n{output[-3000:]}"
            shared = _shared_site_packages()
            await asyncio.to_thread(
                (Path(purelib_line) / "talyx-platform.pth").write_text,
                "".join(f"import site; site.addsitedir({path!r})\n" for path in shared),
                encoding="utf-8",
            )
        except TimeoutError:
            return python, f"Its Python environment could not be configured: timed out after {int(SYSCONFIG_PROBE_TIMEOUT)} s."
        except OSError as exc:
            return python, f"Its Python environment could not be configured:\n{exc}"

        try:
            code, output = await run_bounded_subprocess(
                [
                    uv_bin,
                    "--no-config",
                    "pip",
                    "install",
                    "--link-mode",
                    "copy",
                    "--python",
                    str(python),
                    *requirements,
                ],
                timeout=UV_PIP_INSTALL_TIMEOUT,
                env=uv_env,
                cwd=safe_cwd,
            )
        except TimeoutError:
            return python, (
                "Its packages could not be installed ("
                + ", ".join(requirements)
                + f"): timed out after {int(UV_PIP_INSTALL_TIMEOUT)} s."
            )
        except OSError as exc:
            return python, "Its packages could not be installed (" + ", ".join(requirements) + f"):\n{exc}"
        if code != 0:
            return python, (
                "Its packages could not be installed (" + ", ".join(requirements) + "):\n" + output[-3000:]
            )

        try:
            await asyncio.to_thread(
                write_json_atomic,
                folder / ENV_READY_MARKER,
                {
                    "requirements": list(requirements),
                    "basePython": sys.executable,
                    "pythonVersion": sys.version,
                    "shared": shared,
                },
            )
        except OSError as exc:
            return python, f"Its Python environment could not be configured:\n{exc}"
        ready = True
        return python, None
    finally:
        if not ready and folder.exists():
            await finish_before_cancel(asyncio.to_thread(rmtree_with_retry, folder, ignore_errors=True))


async def generate_contract_for_dir(
    host: Host,
    directory: Path,
    *,
    python_override: str | None = None,
    module_id: str | None = None,
    locked: bool = False,
) -> dict[str, Any]:
    """Generate ``public/contract.json`` (and Python client) using the target module's own Python environment."""
    resolved = directory.expanduser().resolve()
    if not resolved.is_dir():
        raise ContractError("not_found", t("Module directory does not exist: {path}", path=str(directory)))
    manifest = await asyncio.to_thread(catalog_module.read_manifest, resolved)
    if not manifest.get("entries", {}).get("backend"):
        raise ContractError(
            "invalid_module",
            t("{id}: external modules must declare entries.backend (frontend-only modules are not supported yet)",
              id=manifest["id"]),
        )
    mid = module_id or manifest["id"]
    lock_cm = contextlib.nullcontext() if locked else host._module_lock(mid)
    async with lock_cm:
        requirements = list(manifest.get("python", {}).get("requirements") or [])
        if python_override is not None:
            python_exe = python_override
        elif requirements:
            python_path, problem = await ensure_environment_for(host, mid, requirements)
            if problem:
                raise ContractError("invalid_module", problem)
            python_exe = str(python_path)
        else:
            python_exe = sys.executable

        # scripts/contracts/generate.py:module_at() imports ``<dir.name>.<backend>``.
        # When a project folder has a different name (e.g. a GitHub repo clone), run in a temporary
        # two-layer ``<id>`` folder and copy the generated ``public/`` outputs back cleanly.
        temp_stage: Path | None = None
        run_dir = resolved
        official_root = host.config.official_root.resolve()
        if resolved.parent != official_root and resolved.name != manifest["id"]:
            staged = await asyncio.to_thread(
                stage_to_two_layer,
                host.catalog.installed_root,
                source_path=resolved,
                source_record=_source_record_for_local(manifest),
                source_display=str(resolved),
            )
            temp_stage = staged.stage_container
            run_dir = staged.module_dir

        try:
            root = host.config.platform_root
            import_parent = root if run_dir.parent == official_root else run_dir.parent
            env = {
                **os.environ,
                "PYTHONPATH": os.pathsep.join([str(root), str(root / "sdk"), str(import_parent)]),
            }
            await run_contract_generator(python_exe, root, run_dir, env=env)
            if temp_stage is not None:
                try:
                    for rel in (Path("public") / "contract.json", Path("public") / "python" / "client.py"):
                        src_file = run_dir / rel
                        if src_file.is_file():
                            dst_file = resolved / rel
                            await asyncio.to_thread(dst_file.parent.mkdir, parents=True, exist_ok=True)
                            data = await asyncio.to_thread(src_file.read_bytes)
                            await asyncio.to_thread(dst_file.write_bytes, data)
                except OSError as exc:
                    raise ContractError(
                        "unavailable",
                        t("{id}: could not write generated contract files ({exc})", id=manifest["id"], exc=exc),
                    ) from exc
            contract_path = resolved / "public" / "contract.json"
            try:
                contract = json.loads(contract_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ContractError(
                    "invalid_module",
                    t("{id}: the contract cannot be read ({exc})", id=manifest["id"], exc=exc),
                ) from exc
            if contract.get("module") != manifest["id"]:
                raise ContractError(
                    "invalid_module",
                    t("{id}: the contract belongs to {value}", id=manifest["id"], value=contract.get("module")),
                )
            return {
                "moduleId": manifest["id"],
                "contractPath": str(contract_path),
                "actions": len(contract.get("actions", {})),
                "streams": len(contract.get("streams", {})),
                "events": len(contract.get("events", {})),
            }
        finally:
            if temp_stage is not None:
                await finish_before_cancel(asyncio.to_thread(rmtree_with_retry, temp_stage, ignore_errors=True))


async def _stage_from_source(host: Host, source: str, *, allow_remote: bool) -> StagedPackage:
    target = parse_github_source(source)
    if target is not None:
        if not allow_remote:
            raise ContractError(
                "invalid_input",
                t("Remote GitHub sources require sourceKind='remote'."),
            )
        resolution = await resolve_github_target(target, session_factory=host._github_session_factory)
        if resolution is None:
            raise ContractError("unavailable", t("Could not resolve a release or version tag for {repo}.", repo=target.slug))
        return await download_github_package(
            resolution,
            host.catalog.installed_root,
            session_factory=host._github_session_factory,
        )
    local_path = Path(source.strip()).expanduser()
    if not local_path.exists():
        raise ContractError("not_found", t("Source path does not exist: {source}", source=source))
    pkg = await asyncio.to_thread(
        stage_to_two_layer,
        host.catalog.installed_root,
        source_path=local_path,
        source_record=SourceRecord(
            sourceType="local",
            installedAsset=local_path.name if local_path.is_file() else None,
        ),
        source_display=str(local_path),
    )
    pkg.source_record.repo = normalize_repository_slug(pkg.manifest.get("repository"))
    return pkg


def _validate_manifest_basics(host: Host, manifest: dict[str, Any], directory: Path) -> None:
    if not manifest.get("entries", {}).get("backend"):
        raise ContractError(
            "invalid_module",
            t("{id}: external modules must declare entries.backend (frontend-only modules are not supported yet)",
              id=manifest["id"]),
        )
    min_ver = manifest.get("minPlatformVersion")
    current_ver = current_version()
    if min_ver and not platform_version_satisfies(min_ver, current_ver):
        raise ContractError(
            "invalid_module",
            t("{name} requires TALYX {required} or newer (this version is {current}).",
              name=manifest["name"], required=min_ver, current=current_ver),
        )
    catalog_module.locale_files(directory, manifest)
    if "ai" in manifest:
        catalog_module.read_guide(directory, manifest["ai"]["guide"])
        catalog_module.read_docs(directory, manifest["ai"].get("docs", []))


async def inspect_source(host: Host, source: str) -> dict[str, Any]:
    """Inspect a local folder/ZIP or GitHub repo/release/tag and stage it safely for confirmation."""
    pkg = await _stage_from_source(host, source, allow_remote=True)
    host.staging.put(pkg)
    manifest = pkg.manifest
    module_id = manifest["id"]
    version = manifest["version"]
    existing = host.catalog.modules.get(module_id)
    compatible = True
    warnings: list[str] = []
    if not manifest.get("entries", {}).get("backend"):
        compatible = False
        warnings.append(
            t("{id}: external modules must declare entries.backend (frontend-only modules are not supported yet)",
              id=module_id)
        )
    if existing is not None and existing.source == "official":
        compatible = False
        warnings.append(t("{module_id} comes with TALYX and cannot be replaced by an external package.", module_id=module_id))
    min_ver = manifest.get("minPlatformVersion")
    current_ver = current_version()
    if min_ver and not platform_version_satisfies(min_ver, current_ver):
        compatible = False
        warnings.append(
            t("{name} requires TALYX {required} or newer (this version is {current}).",
              name=manifest["name"], required=min_ver, current=current_ver)
        )
    try:
        catalog_module.locale_files(pkg.module_dir, manifest)
        if "ai" in manifest:
            catalog_module.read_guide(pkg.module_dir, manifest["ai"]["guide"])
            catalog_module.read_docs(pkg.module_dir, manifest["ai"].get("docs", []))
    except ContractError as exc:
        compatible = False
        warnings.append(exc.message)
    require_enabled = existing.enabled if existing is not None else True
    try:
        host.catalog.check_dependencies(module_id, manifest.get("requires", {}), require_enabled=require_enabled)
    except ContractError as exc:
        compatible = False
        warnings.append(exc.message)
    if existing is None:
        action = "install"
    else:
        cmp = compare_versions(version, existing.manifest["version"])
        action = "upgrade" if cmp > 0 else "downgrade" if cmp < 0 else "same"
        if action == "downgrade":
            warnings.append(
                t("Downgrading from {old} to {new} may not be compatible with data written by the newer version.",
                  old=existing.manifest["version"], new=version)
            )
    if pkg.source_record.sourceKind == "tag":
        warnings.append(t("This repository has no published Release; installing from semantic version tag {tag}.", tag=pkg.source_record.installedRef or version))
    has_contract = (pkg.module_dir / "public" / "contract.json").is_file()
    return {
        "id": module_id,
        "name": manifest["name"],
        "version": version,
        "description": manifest.get("description", ""),
        "author": manifest.get("author"),
        "homepage": manifest.get("homepage"),
        "repository": manifest.get("repository"),
        "minPlatformVersion": min_ver,
        "pythonRequirements": list(manifest.get("python", {}).get("requirements") or []),
        "hasContract": has_contract,
        "existingVersion": existing.manifest["version"] if existing else None,
        "existingEnabled": existing.enabled if existing else None,
        "action": action,
        "sourceType": pkg.source_record.sourceType,
        "sourceKind": pkg.source_record.sourceKind,
        "sourceDisplay": pkg.source_display,
        "compatible": compatible,
        "warnings": warnings,
        "stagingToken": pkg.token,
    }


async def _wait_process_ready(process, timeout: float = UPGRADE_READY_SECONDS) -> tuple[bool, str | None]:
    return await wait_process_ready(process, timeout)


async def _acquire_staged_package(
    host: Host,
    *,
    path: str | None,
    staging_token: str | None,
    source_kind: str,
) -> StagedPackage:
    if staging_token is not None:
        pkg = host.staging.pop(staging_token)
        if pkg.source_record.sourceType == "github" and source_kind != "remote":
            await asyncio.to_thread(rmtree_with_retry, pkg.stage_container, ignore_errors=True)
            raise ContractError("invalid_input", t("Remote GitHub sources require sourceKind='remote'."))
        return pkg
    assert path is not None
    return await _stage_from_source(host, path, allow_remote=(source_kind == "remote"))


async def install_module(
    host: Host,
    *,
    path: str | None = None,
    staging_token: str | None = None,
    source_kind: str = "local",
) -> dict[str, Any]:
    """Freshly install an external module from a local path, GitHub source, or inspected staging token."""
    if bool(path) == bool(staging_token):
        raise ContractError("invalid_input", t("Specify either path or stagingToken."))
    # Preserve in-place install for folders already created directly inside ``installed-modules/``.
    if path is not None and parse_github_source(path) is None:
        source_path = Path(path).expanduser()
        if source_path.is_dir() and source_path.resolve().parent == host.catalog.installed_root.resolve():
            manifest = await asyncio.to_thread(catalog_module.read_manifest, source_path)
            module_id = manifest["id"]
            async with host._module_lock(module_id):
                created_env: Path | None = None
                try:
                    if module_id in host.catalog.modules:
                        existing = host.catalog.modules[module_id]
                        if existing.source == "official":
                            raise ContractError("permission_denied", t("{module_id} comes with TALYX and cannot be replaced by an external package.", module_id=module_id))
                        raise ContractError("conflict", t("{id} is already installed; uninstall it first", id=module_id))
                    if module_id != source_path.name:
                        raise ContractError("invalid_module", t("The folder of module {id} must be named {id}", id=module_id))
                    _validate_manifest_basics(host, manifest, source_path)
                    host.catalog.check_dependencies(module_id, manifest.get("requires", {}), require_enabled=True)
                    reqs = list(manifest.get("python", {}).get("requirements") or [])
                    if not (source_path / "public" / "contract.json").is_file():
                        env_dir = host.catalog.environment_folder(module_id, reqs) if reqs else None
                        if env_dir is not None and not env_dir.exists():
                            created_env = env_dir
                        await generate_contract_for_dir(host, source_path, module_id=module_id, locked=True)
                    item = await asyncio.to_thread(host.catalog.load, source_path, "installed", manifest=manifest)
                    host.catalog.register(item)
                    host.module_sources.set(module_id, _source_record_for_local(manifest))
                    created_env = None  # env is now owned by the installed module
                    await host.start_module(item)
                    await host.maybe_pin_installed_module(item)
                    host.modules_changed()
                    return host.module_state(item)
                except BaseException:
                    if created_env is not None:
                        await finish_before_cancel(asyncio.to_thread(rmtree_with_retry, created_env, ignore_errors=True))
                    raise

    pkg = await _acquire_staged_package(host, path=path, staging_token=staging_token, source_kind=source_kind)

    module_id = pkg.manifest["id"]
    try:
        async with host._module_lock(module_id):
            created_env = None
            try:
                existing = host.catalog.modules.get(module_id)
                if existing is not None:
                    if existing.source == "official":
                        raise ContractError("permission_denied", t("{module_id} comes with TALYX and cannot be replaced by an external package.", module_id=module_id))
                    raise ContractError("conflict", t("{id} is already installed; uninstall it first", id=module_id))
                _validate_manifest_basics(host, pkg.manifest, pkg.module_dir)
                host.catalog.check_dependencies(module_id, pkg.manifest.get("requires", {}), require_enabled=True)
                reqs = list(pkg.manifest.get("python", {}).get("requirements") or [])
                if not (pkg.module_dir / "public" / "contract.json").is_file():
                    env_dir = host.catalog.environment_folder(module_id, reqs) if reqs else None
                    if env_dir is not None and not env_dir.exists():
                        created_env = env_dir
                    await generate_contract_for_dir(host, pkg.module_dir, module_id=module_id, locked=True)
                item = await asyncio.to_thread(host.catalog.load, pkg.module_dir, "installed", manifest=pkg.manifest)
                target = host.catalog.installed_root / module_id
                skipped_key = f"installed:{target.name}"
                if target.exists() and skipped_key in host.catalog.skipped:
                    await asyncio.to_thread(catalog_module.remove_code, target, host.catalog.skipped[skipped_key].name)
                    host.catalog.skipped.pop(skipped_key, None)
                elif target.exists():
                    raise ContractError("conflict", t("{id} is already installed; uninstall it first", id=module_id))
                await asyncio.to_thread(rename_with_retry, pkg.module_dir, target)
                item.directory = target
                host.catalog.register(item)
                host.module_sources.set(module_id, pkg.source_record)
                created_env = None  # env is now owned by the installed module
                await host.start_module(item)
                await host.maybe_pin_installed_module(item)
                host.modules_changed()
                return host.module_state(item)
            except BaseException:
                if created_env is not None:
                    await finish_before_cancel(asyncio.to_thread(rmtree_with_retry, created_env, ignore_errors=True))
                raise
    finally:
        await finish_before_cancel(asyncio.to_thread(rmtree_with_retry, pkg.stage_container, ignore_errors=True))


async def upgrade_module(
    host: Host,
    *,
    path: str | None = None,
    staging_token: str | None = None,
    source_kind: str = "local",
    allow_downgrade: bool = False,
    expected_id: str | None = None,
) -> dict[str, Any]:
    """Atomically upgrade an installed external module with pre-built versioned venv and zero-network rollback."""
    if bool(path) == bool(staging_token):
        raise ContractError("invalid_input", t("Specify either path or stagingToken."))
    pkg = await _acquire_staged_package(host, path=path, staging_token=staging_token, source_kind=source_kind)

    module_id = pkg.manifest["id"]
    try:
        if expected_id is not None and expected_id != module_id:
            raise ContractError(
                "invalid_input",
                t("Package module id {actual} does not match target module {expected}.", actual=module_id, expected=expected_id),
            )
        async with host._module_lock(module_id):
            created_new_env: Path | None = None
            try:
                existing = host.catalog.modules.get(module_id)
                if existing is None:
                    raise ContractError("not_found", t("No module {module_id} is installed", module_id=module_id))
                if existing.source != "installed":
                    raise ContractError("permission_denied", t("{module_id} comes with TALYX and cannot be replaced by an external package.", module_id=module_id))
                old_version = existing.manifest["version"]
                new_version = pkg.manifest["version"]
                if compare_versions(new_version, old_version) < 0 and not allow_downgrade:
                    raise ContractError(
                        "conflict",
                        t("Version {new} is older than installed {old}; confirm downgrade to proceed.", new=new_version, old=old_version),
                    )
                _validate_manifest_basics(host, pkg.manifest, pkg.module_dir)
                host.catalog.check_dependencies(module_id, pkg.manifest.get("requires", {}), require_enabled=existing.enabled)

                # Step 1: Prepare new version-addressed venv and contract BEFORE stopping the running old module.
                old_reqs = list(existing.manifest.get("python", {}).get("requirements") or [])
                new_reqs = list(pkg.manifest.get("python", {}).get("requirements") or [])
                old_env_dir = host.catalog.environment_folder(module_id, old_reqs) if old_reqs else None
                new_env_dir = host.catalog.environment_folder(module_id, new_reqs) if new_reqs else None
                new_python = sys.executable
                if new_reqs:
                    assert new_env_dir is not None
                    was_absent = not new_env_dir.exists()
                    if was_absent and (old_env_dir is None or new_env_dir.resolve() != old_env_dir.resolve()):
                        created_new_env = new_env_dir
                    python_path, env_problem = await ensure_environment_for(host, module_id, new_reqs)
                    if env_problem:
                        raise ContractError("invalid_module", env_problem)
                    new_python = str(python_path)
                if not (pkg.module_dir / "public" / "contract.json").is_file():
                    await generate_contract_for_dir(
                        host, pkg.module_dir, python_override=new_python, module_id=module_id, locked=True
                    )
                # Validate staged contract & metadata before stopping the old process.
                await asyncio.to_thread(host.catalog.load, pkg.module_dir, "installed", manifest=pkg.manifest)

                # Step 2: Stop old module cleanly (respects window onBeforeStop guards).
                was_enabled = existing.enabled
                if was_enabled:
                    await host.stop_module(module_id, "upgrade")

                # Step 3: Same-volume atomic directory swap with Windows lock retries.
                target_dir = host.catalog.installed_root / module_id
                backup_dir = host.catalog.installed_root / f".backup-{module_id}-{uuid4().hex}"

                async def _rollback(reason_text: str, *, restart: bool = True) -> None:
                    log.warning("Upgrade of %s to %s failed (%s); rolling back to %s", module_id, new_version, reason_text, old_version)
                    failed_proc = host.supervisor.processes.pop(module_id, None)
                    if failed_proc is not None:
                        with contextlib.suppress(Exception):
                            await failed_proc.stop()
                    failed_dir = host.catalog.installed_root / f".stage-failed-{uuid4().hex}"
                    if target_dir.exists():
                        await asyncio.to_thread(rename_with_retry, target_dir, failed_dir)
                    if backup_dir.exists():
                        await asyncio.to_thread(rename_with_retry, backup_dir, target_dir)
                    restored = await asyncio.to_thread(host.catalog.load, target_dir, "installed", manifest=existing.manifest)
                    restored.enabled = was_enabled
                    host.catalog.modules[module_id] = restored
                    if failed_dir.exists():
                        await asyncio.to_thread(rmtree_with_retry, failed_dir, ignore_errors=True)
                    if restart and was_enabled:
                        restored_proc = await host.start_module(restored)
                        await _wait_process_ready(restored_proc, timeout=15.0)
                    host.modules_changed()

                async def _swap_backup_in() -> None:
                    await asyncio.to_thread(rename_with_retry, target_dir, backup_dir)

                async def _swap_new_in() -> None:
                    await asyncio.to_thread(rename_with_retry, pkg.module_dir, target_dir)

                try:
                    try:
                        await finish_before_cancel(_swap_backup_in())
                    except OSError as exc:
                        if was_enabled and not getattr(host, "_closing", False):
                            await host.start_module(existing)
                            host.modules_changed()
                        raise ContractError(
                            "unavailable",
                            t("Could not replace {name} because its folder is in use ({exc}). Close programs using it and try again.",
                              name=existing.manifest["name"], exc=exc),
                        ) from exc

                    try:
                        await finish_before_cancel(_swap_new_in())
                    except OSError as exc:
                        await finish_before_cancel(
                            _rollback(str(exc), restart=was_enabled and not getattr(host, "_closing", False))
                        )
                        raise ContractError(
                            "unavailable",
                            t("Could not move the upgraded files of {name} into place ({exc}); restored previous version.",
                              name=existing.manifest["name"], exc=exc),
                        ) from exc
                except asyncio.CancelledError:
                    should_restart = was_enabled and not getattr(host, "_closing", False)
                    if backup_dir.exists() or not target_dir.exists():
                        with contextlib.suppress(Exception):
                            await finish_before_cancel(_rollback("upgrade cancelled", restart=should_restart))
                    elif should_restart:
                        with contextlib.suppress(Exception):
                            await finish_before_cancel(host.start_module(existing))
                            host.modules_changed()
                    raise

                # Step 4: Load new version (preserving enabled/disabled state) and verify startup if enabled.
                try:
                    new_item = await asyncio.to_thread(host.catalog.load, target_dir, "installed", manifest=pkg.manifest)
                    new_item.enabled = was_enabled
                    host.catalog.modules[module_id] = new_item
                    if was_enabled:
                        process = await host.start_module(new_item)
                        ok, reason = await _wait_process_ready(process, timeout=UPGRADE_READY_SECONDS)
                        if not ok:
                            await finish_before_cancel(_rollback(reason or "startup failed"))
                            raise ContractError(
                                "invalid_module",
                                t("Upgrade to {version} failed and was rolled back to {old} (module data was preserved): {reason}",
                                  version=new_version, old=old_version, reason=reason or ""),
                            )
                except ContractError as exc:
                    if backup_dir.exists():
                        await finish_before_cancel(_rollback(exc.message))
                        raise ContractError(
                            "invalid_module",
                            t("Upgrade to {version} failed and was rolled back to {old} (module data was preserved): {reason}",
                              version=new_version, old=old_version, reason=exc.message),
                        ) from exc
                    raise
                except asyncio.CancelledError:
                    if backup_dir.exists():
                        with contextlib.suppress(Exception):
                            await finish_before_cancel(
                                _rollback("upgrade cancelled", restart=was_enabled and not getattr(host, "_closing", False))
                            )
                    raise
                except Exception as exc:  # noqa: BLE001 -- any failure after swap must roll back cleanly
                    if backup_dir.exists():
                        await finish_before_cancel(_rollback(str(exc)))
                    raise ContractError(
                        "invalid_module",
                        t("Upgrade to {version} failed and was rolled back to {old} (module data was preserved): {reason}",
                          version=new_version, old=old_version, reason=str(exc)),
                    ) from exc

                # Step 6: Commit cleanup & metadata update.
                async def _commit_upgrade() -> dict[str, Any]:
                    nonlocal created_new_env
                    created_new_env = None
                    await asyncio.to_thread(rmtree_with_retry, backup_dir, ignore_errors=True)
                    await asyncio.to_thread(host.catalog.cleanup_old_environments, module_id, keep=new_env_dir)
                    prev_source = host.module_sources.get(module_id)
                    next_source = pkg.source_record
                    if next_source.sourceType == "local" and not next_source.repo and prev_source and prev_source.repo:
                        next_source.repo = prev_source.repo
                    host.module_sources.set(module_id, next_source)
                    host.modules_changed()
                    return host.module_state(new_item)

                return await finish_before_cancel(_commit_upgrade())
            except BaseException:
                if created_new_env is not None:
                    await finish_before_cancel(asyncio.to_thread(rmtree_with_retry, created_new_env, ignore_errors=True))
                raise
    finally:
        await finish_before_cancel(asyncio.to_thread(rmtree_with_retry, pkg.stage_container, ignore_errors=True))


def _has_newer_version(latest: str | None, current: str) -> bool:
    if not latest:
        return False
    with contextlib.suppress(ContractError):
        return compare_versions(latest, current) > 0
    return False


def _update_entry(
    item: catalog_module.Installed,
    repo: str,
    stored: SourceRecord,
    *,
    not_modified: bool = False,
    problem: str | None = None,
) -> dict[str, Any]:
    current = item.manifest["version"]
    return {
        "moduleId": item.id,
        "repo": repo,
        "currentVersion": current,
        "latestVersion": stored.latestVersion,
        "latestTag": stored.latestTag,
        "latestUrl": stored.latestUrl,
        "sourceKind": stored.latestSourceKind or stored.sourceKind,
        "hasUpdate": _has_newer_version(stored.latestVersion, current),
        "notModified": not_modified,
        "problem": problem,
    }


def list_module_sources(host: Host) -> list[dict[str, Any]]:
    """Return persisted source and latest-version metadata for every installed external module."""
    rows: list[dict[str, Any]] = []
    for item in host.catalog.modules.values():
        if item.source != "installed":
            continue
        stored = host.module_sources.get(item.id)
        repo = (stored.repo if stored else None) or normalize_repository_slug(item.manifest.get("repository"))
        latest_version = stored.latestVersion if stored else None
        rows.append({
            "moduleId": item.id,
            "sourceType": stored.sourceType if stored else "local",
            "repo": repo,
            "sourceKind": stored.sourceKind if stored else None,
            "installedRef": stored.installedRef if stored else None,
            "installedAsset": stored.installedAsset if stored else None,
            "latestVersion": latest_version,
            "latestTag": stored.latestTag if stored else None,
            "latestCheckedAt": stored.latestCheckedAt if stored else None,
            "latestUrl": stored.latestUrl if stored else None,
            "latestSourceKind": stored.latestSourceKind if stored else None,
            "hasUpdate": _has_newer_version(latest_version, item.manifest["version"]),
        })
    return rows


async def check_module_updates(host: Host, *, module_id: str | None = None, silent: bool = False) -> dict[str, Any]:
    """Check GitHub (using ETag / If-None-Match) for newer versions of installed external modules."""
    now_ms = int(time.time() * 1000)
    targets = [
        item for item in host.catalog.modules.values()
        if item.source == "installed" and (module_id is None or item.id == module_id)
    ]
    if module_id is not None and not targets:
        raise ContractError("not_found", t("No external module {module_id} is installed", module_id=module_id))

    results: list[dict[str, Any]] = []
    overall_problem: str | None = None
    changed = False
    rate_limited = False

    for item in targets:
        stored = host.module_sources.get(item.id) or _source_record_for_local(item.manifest)
        repo = stored.repo or normalize_repository_slug(item.manifest.get("repository"))
        if not repo:
            continue
        if rate_limited:
            results.append(_update_entry(item, repo, stored, problem=overall_problem))
            continue
        owner, _, repo_name = repo.partition("/")
        try:
            resolution = await resolve_github_target(
                GitHubTarget(owner, repo_name),
                etag=stored.etag,
                session_factory=host._github_session_factory,
            )
        except ContractError as exc:
            if silent:
                log.info("Background module update check skipped for %s (%s): %s", item.id, repo, exc.message)
                if exc.code == "rate_limited":
                    break
                continue
            overall_problem = exc.message
            if exc.code == "rate_limited":
                rate_limited = True
            results.append(_update_entry(item, repo, stored, problem=exc.message))
            continue

        not_modified = resolution is None
        prev_latest = stored.latestVersion
        if resolution is not None:
            stored.repo = repo
            stored.etag = resolution.etag or stored.etag
            stored.latestVersion = resolution.version
            stored.latestTag = resolution.tag
            stored.latestUrl = resolution.html_url
            stored.latestSourceKind = resolution.source_kind
        stored.latestCheckedAt = now_ms
        host.module_sources.set(item.id, stored)
        if stored.latestVersion != prev_latest:
            changed = True
        results.append(_update_entry(item, repo, stored, not_modified=not_modified))

    if changed:
        host.modules_changed()
    return {
        "checkedAt": now_ms,
        "updates": results,
        "problem": overall_problem,
    }


def read_module_logs(
    host: Host,
    module_id: str,
    *,
    tail: int = 200,
    max_chars: int = 12_000,
) -> dict[str, Any]:
    """Read bounded, secret-redacted runtime/startup logs of a module (never exceeds AI 20k char limit)."""
    item = host.catalog.modules.get(module_id)
    skipped = (
        host.catalog.skipped.get(module_id)
        or host.catalog.skipped.get(f"installed:{module_id}")
        or host.catalog.skipped.get(f"official:{module_id}")
    )
    if item is None and skipped is None:
        raise ContractError("not_found", t("No module {module_id} is installed", module_id=module_id))
    process = host.supervisor.processes.get(module_id)
    state = process.state if process is not None else ("failed" if skipped is not None else "stopped")
    total_seq, raw_entries = host.supervisor.read_logs(module_id, tail=tail)
    known = host.secrets.known_values(module_id, "platform")
    envelope_reserve = 256 + len(module_id)
    budget = max(256, min(max_chars, MAX_LOG_CHARS_HARD_CAP) - envelope_reserve)
    selected: list[dict[str, Any]] = []
    used = 0
    truncated_chars = False
    for seq, ts, text in reversed(raw_entries):
        redacted = redact_text(text, known)
        entry = {"seq": seq, "ts": ts, "text": redacted}
        entry_cost = len(json.dumps(entry, ensure_ascii=False)) + 2
        if selected and used + entry_cost > budget:
            truncated_chars = True
            break
        if not selected and entry_cost > budget:
            # Trim tail until JSON-encoded entry fits strictly inside budget (handles dense JSON escapes).
            keep = max(1, min(len(redacted), budget - 64))
            while keep > 1:
                candidate = {"seq": seq, "ts": ts, "text": "…" + redacted[-keep:]}
                cand_cost = len(json.dumps(candidate, ensure_ascii=False)) + 2
                if cand_cost <= budget:
                    entry = candidate
                    entry_cost = cand_cost
                    break
                keep = max(1, keep // 2)
            else:
                entry = {"seq": seq, "ts": ts, "text": "…"}
                entry_cost = len(json.dumps(entry, ensure_ascii=False)) + 2
            truncated_chars = True
        selected.append(entry)
        used += entry_cost
    selected.reverse()
    truncated_lines = max(0, total_seq - len(selected))
    return {
        "moduleId": module_id,
        "state": state,
        "totalLines": total_seq,
        "truncatedLines": truncated_lines,
        "truncatedChars": truncated_chars,
        "lines": selected,
    }
