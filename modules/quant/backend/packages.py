"""Python 3.13 single-environment package management with isolated overlay via ``ctx.environments``.

Invariants (design.md 一.4, build.md B1, contracts.md #24/#25):
- Host ``.venv`` carries the 70 core Quant packages under Python 3.13 and is NEVER mutated.
- When ``<userDir>/common/requirements.txt`` has zero extra packages, ``point_vscode()`` and
  all Quant code execution point directly to host ``.venv`` (``sys.executable``) without
  creating an empty overlay environment.
- When extra packages are requested (e.g. ``torch``), Quant resolves an overlay lock pinned
  against host installed versions and builds an isolated Python 3.13 environment via
  ``ctx.environments`` (holding a ref so running work stays isolated).
- ``install_packages`` supports explicit modes: ``from_common_file`` (default),
  ``replace_requirements``, and ``add_requirements``.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib.metadata
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from talyx_sdk import ContractError
from talyx_sdk.atomic import write_text_atomic
from talyx_sdk.i18n import t
from talyx_sdk.jobs import spawn
from talyx_sdk.uv import base_packages, uv_environment

from . import edit_files
from .materials import plain

OWNER = "quant-overlay"
VSCODE_OWNER = "quant-vscode"
REQUIREMENTS = "requirements.txt"
SETTINGS = ".vscode/settings.json"
RESOLVE_TIMEOUT = 300.0
HEADER = (
    "# Extra Python 3.13 packages for TALYX Quant (one requirement per line, e.g. torch, ta>=0.11).\n"
    "# Installed into an isolated overlay environment; the host .venv is never modified.\n"
)


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def requested_names(text: str) -> list[str]:
    return [line.split("#", 1)[0].strip() for line in text.splitlines() if line.split("#", 1)[0].strip()]


def requirement_key(spec: str) -> str:
    head = re.split(r"[<>=!~;\s\[]", spec.strip(), maxsplit=1)[0]
    return normalized(head)


def jsonc(text: str) -> dict:
    """Parse VS Code JSONC (comments and trailing commas)."""
    output, index = [], 0
    while index < len(text):
        char = text[index]
        if char == '"':
            end = index + 1
            while end < len(text) and text[end] != '"':
                end += 2 if text[end] == "\\" else 1
            output.append(text[index : end + 1])
            index = end + 1
        elif text.startswith("//", index):
            index = text.find("\n", index) if "\n" in text[index:] else len(text)
        elif text.startswith("/*", index):
            close = text.index("*/", index) + 2
            index = close
        else:
            output.append(char)
            index += 1
    return json.loads(re.sub(r",(\s*[}\]])", r"\1", "".join(output)))


def host_environment_info() -> dict:
    """Descriptor for the host Python 3.13 ``.venv``."""
    exe = Path(sys.executable).resolve()
    env_root = exe.parent.parent if exe.parent.name.casefold() in {"scripts", "bin"} else exe.parent
    ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    return {
        "mode": "host",
        "baseDigest": base_packages()["digest"],
        "preparationId": None,
        "interpreterPath": str(exe),
        "environmentPath": str(env_root),
        "pythonVersion": ver,
    }


def _host_constraints_and_core_reqs() -> tuple[str, list[str]]:
    """Emit installed host package versions as constraints + non-editable core requirements for overlay venv."""
    constraints: set[str] = set()
    core_reqs: set[str] = set()
    for dist in importlib.metadata.distributions():
        name = dist.metadata.get("Name")
        version = dist.version
        if not name or not version or "+" in version:
            continue
        norm = normalized(name)
        pin = f"{norm}=={version}"
        constraints.add(pin)
        # Skip local editable / direct path distributions (e.g. talyx workspace packages) from PyPI compile input.
        direct_url_raw = dist.read_text("direct_url.json")
        if direct_url_raw:
            try:
                du = json.loads(direct_url_raw)
                if du.get("dir_info") or str(du.get("url") or "").startswith("file://"):
                    continue
            except ValueError:
                pass
        core_reqs.add(pin)
    return "\n".join(sorted(constraints)) + "\n", sorted(core_reqs)


def _host_constraints_text() -> str:
    """Emit installed host package versions as constraints so overlay resolution never drifts core packages."""
    text, _ = _host_constraints_and_core_reqs()
    return text


class UserPackages:
    """Single Python 3.13 environment manager (host ``.venv`` + optional ``ctx.environments`` overlay)."""

    def __init__(self, ctx, records, common, store):
        self.ctx = ctx
        self.records = records
        self.common = common
        self.store = store
        self.root = records.root / "packages"
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "state.json"
        self.state = self._load_state()
        self.kernels = None
        self._install_lock = asyncio.Lock()
        self._active_preparation_id: str | None = None

    def _load_state(self) -> dict:
        if not self.state_path.is_file():
            return {"overlay": None, "vscode": None}
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        return {"overlay": raw.get("overlay"), "vscode": raw.get("vscode")}

    def save_state(self) -> None:
        write_text_atomic(self.state_path, json.dumps(self.state, indent=1))

    @property
    def requirements_path(self) -> Path:
        return self.common.root / REQUIREMENTS

    def requirements(self) -> str:
        path = self.requirements_path
        if not path.is_file():
            return HEADER
        return path.read_text(encoding="utf-8")

    async def write_requirements(self, lines: list[str], *, replace: bool) -> list[str]:
        cleaned = [line.strip() for line in lines if isinstance(line, str) and line.strip() and not line.strip().startswith("#")]
        if replace:
            final = list(dict.fromkeys(cleaned))
        else:
            existing = requested_names(self.requirements())
            by_key = {requirement_key(spec): spec for spec in existing}
            for spec in cleaned:
                by_key[requirement_key(spec)] = spec
            final = list(by_key.values())
        body = HEADER + ("\n".join(final) + "\n" if final else "")
        # A single common file has no research object or settings transaction.
        # Reuse the same buffer checks and atomic per-file replacement as projects.
        edit = edit_files.ProjectEdit(self.records, {"directory": str(self.common.root)},
                                      {REQUIREMENTS: body.encode()}, overwrite=True)
        await edit.prepare(self.ctx)
        edit.apply_local()
        await edit.apply_managed(self.ctx)
        return final

    def active_environment(self) -> dict:
        """Return the active Python 3.13 environment: host ``.venv`` when no overlay, else the overlay."""
        overlay = self.state.get("overlay")
        if overlay is not None:
            if (not Path(overlay["interpreterPath"]).is_file()
                    or self.ctx.environments.get(overlay["preparationId"])["state"] != "completed"):
                raise ContractError("unavailable", t("Package environment preparation failed."))
            return {
                "mode": "overlay",
                "baseDigest": base_packages()["digest"],
                "preparationId": overlay["preparationId"],
                "lockDigest": overlay["lockDigest"],
                "interpreterPath": overlay["interpreterPath"],
                "environmentPath": overlay["environmentPath"],
                "pythonVersion": overlay.get("pythonVersion") or f"{sys.version_info.major}.{sys.version_info.minor}",
                "packages": list(overlay.get("packages") or []),
            }
        return {**host_environment_info(), "packages": []}

    def active_interpreter(self) -> str:
        return self.active_environment()["interpreterPath"]

    def status(self) -> dict:
        env = self.active_environment()
        requested = requested_names(self.requirements())
        return {
            "pythonVersion": env["pythonVersion"],
            "mode": env["mode"],
            "interpreterPath": env["interpreterPath"],
            "environmentPath": env["environmentPath"],
            "requirementsPath": str(self.requirements_path),
            "requested": requested,
            "installed": env["packages"],
            "installing": self._install_lock.locked(),
        }

    async def install(
        self,
        *,
        mode: str = "from_common_file",
        requirements: list[str] | None = None,
        call=None,
    ) -> dict:
        """Install extra packages according to ``mode`` into an isolated Python 3.13 overlay (never mutating host ``.venv``)."""
        if mode not in ("from_common_file", "replace_requirements", "add_requirements"):
            raise ContractError(
                "invalid_input",
                t("mode must be 'from_common_file', 'replace_requirements', or 'add_requirements'."),
            )
        if mode in ("replace_requirements", "add_requirements") and requirements is None:
            raise ContractError("invalid_input", t("requirements list is required for mode '{mode}'.", mode=mode))

        if self._install_lock.locked():
            raise ContractError("conflict", t("Package installation is already running."))

        async with self._install_lock:
            if mode in ("replace_requirements", "add_requirements"):
                requested = await self.write_requirements(requirements, replace=(mode == "replace_requirements"))
            else:
                await edit_files.check_project(self.ctx, {"directory": str(self.common.root)})
                requested = requested_names(self.requirements())

            if not requested:
                previous = self.state.get("overlay")
                self.state["overlay"] = None
                self.save_state()
                if previous and previous.get("preparationId"):
                    with contextlib.suppress(ContractError):
                        self.ctx.environments.release(previous["preparationId"], OWNER)
                await self.point_vscode()
                self.ctx.publish("packages_changed", {"state": "completed", "mode": "host", "packages": []})
                return {**self.status(), "installing": False}

            if call is not None:
                call.progress({"stage": "resolving", "progress": 0.2})

            lock_text = await self._resolve_overlay_lock(requested)
            if call is not None:
                call.progress({"stage": "installing", "progress": 0.5})

            py_ver = f"{sys.version_info.major}.{sys.version_info.minor}"
            lock_digest = hashlib.sha256(lock_text.encode("utf-8")).hexdigest()
            verify_imports = ["numpy", "pandas", "ipykernel"]
            prep_id = None
            try:
                submitted = plain(
                    self.ctx.environments.submit(
                        python_version=py_ver,
                        requirements_lock=lock_text,
                        verify_imports=verify_imports,
                        profile_id=OWNER,
                        inherit_packages=True,
                        lock_digest=lock_digest,
                    )
                )
                prep_id = submitted["preparationId"]
                self._active_preparation_id = prep_id
                while True:
                    state = plain(await self.ctx.environments.aget(prep_id))
                    if state["state"] == "completed":
                        break
                    if state["state"] in ("failed", "cancelled", "interrupted"):
                        err_obj = state.get("error")
                        err_msg = err_obj.get("message") if isinstance(err_obj, dict) else None
                        raise ContractError(
                            "unavailable",
                            err_msg or t("Package environment preparation failed."),
                        )
                    await asyncio.sleep(0.25)
            except asyncio.CancelledError:
                if prep_id is not None:
                    with contextlib.suppress(ContractError, OSError):
                        await self.ctx.environments.cancel(prep_id)
                self.ctx.publish("packages_changed", {"state": "cancelled", "mode": self.active_environment()["mode"], "packages": requested})
                raise
            finally:
                self._active_preparation_id = None

            lock_file = self.root / f"overlay-{lock_digest[:16]}.lock"
            write_text_atomic(lock_file, lock_text)
            overlay_record = {
                "preparationId": prep_id,
                "interpreterPath": state["interpreterPath"],
                "environmentPath": state["environmentPath"],
                "pythonVersion": state.get("pythonVersion") or py_ver,
                "lockDigest": lock_digest,
                "lockPath": str(lock_file),
                "packages": list(requested),
                "installedAt": int(time.time() * 1000),
            }
            previous = self.state.get("overlay")
            self.ctx.environments.hold(prep_id, OWNER)
            self.state["overlay"] = overlay_record
            self.save_state()
            if previous and previous.get("preparationId") and previous["preparationId"] != prep_id:
                with contextlib.suppress(ContractError):
                    self.ctx.environments.release(previous["preparationId"], OWNER)

            await self.point_vscode()
            self.ctx.publish("packages_changed", {"state": "completed", "mode": "overlay", "packages": list(requested)})
            return {**self.status(), "installing": False}

    async def _resolve_overlay_lock(self, requested: list[str]) -> str:
        """Resolve host core + requested extra packages with SHA-256 hashes using ``uv pip compile``."""
        work_dir = self.root / "resolve"
        work_dir.mkdir(parents=True, exist_ok=True)
        req_file = work_dir / "overlay.in"
        constraints_file = work_dir / "host-constraints.txt"
        out_file = work_dir / "overlay.lock"

        constraints_text, core_reqs = _host_constraints_and_core_reqs()
        req_file.write_text("\n".join(requested) + "\n", encoding="utf-8")
        constraints_file.write_text(constraints_text, encoding="utf-8")

        bundled_uv = Path(sys.executable).with_name("uv.exe" if sys.platform == "win32" else "uv")
        uv_bin = str(bundled_uv) if bundled_uv.is_file() else (self.ctx.environments.uv or shutil.which("uv") or "uv")
        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}"
        cmd = [
            str(uv_bin),
            "pip",
            "compile",
            "--no-config",
            "--generate-hashes",
            "--no-header",
            *[value for req in core_reqs for value in ("--no-emit-package", requirement_key(req))],
            "--python-version",
            py_ver,
            "--constraint",
            str(constraints_file),
            "--output-file",
            str(out_file),
            str(req_file),
        ]
        uv_env = await asyncio.to_thread(uv_environment)
        spawn_options: dict = {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "env": uv_env,
            "cwd": str(work_dir),
        }
        if sys.platform == "win32":
            spawn_options["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            proc, job = await spawn(cmd, **spawn_options)
        except OSError as exc:
            raise ContractError("unavailable", t("Could not resolve extra packages: {detail}", detail=str(exc))) from exc
        try:
            try:
                _, stderr = await asyncio.wait_for(proc.communicate(), timeout=RESOLVE_TIMEOUT)
            except TimeoutError as exc:
                raise ContractError(
                    "unavailable",
                    t("Could not resolve extra packages: {detail}", detail=f"timed out after {int(RESOLVE_TIMEOUT)} s"),
                ) from exc
        finally:
            async def _reap_tree() -> None:
                await job.ended()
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
        if proc.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise ContractError("invalid_input", t("Could not resolve extra packages: {detail}", detail=detail[:800]))
        return f"# base {base_packages()['digest']}\n" + out_file.read_text(encoding="utf-8")

    async def point_vscode(self, records: list[dict] | None = None) -> str:
        """Point notebook ``.vscode/settings.json`` directly to host ``.venv`` (when no overlay) or to the active overlay."""
        env = self.active_environment()
        prep_id = env.get("preparationId")
        previous = self.state.get("vscode")
        interpreter = env["interpreterPath"]
        notebooks = (
            records
            if records is not None
            else [item for item in self.store.records.list("qobject") if item.get("kind") == "notebook" and not item.get("deleted")]
        )
        for record in notebooks:
            await self.write_interpreter(record, interpreter)
        if prep_id is not None:
            self.ctx.environments.hold(prep_id, VSCODE_OWNER)
        self.state["vscode"] = prep_id
        self.save_state()
        if previous is not None and previous != prep_id:
            self.ctx.environments.release(previous, VSCODE_OWNER)
        return interpreter

    async def write_interpreter(self, record: dict, interpreter: str) -> None:
        """Update ``python.defaultInterpreterPath`` in a notebook project's ``.vscode/settings.json``."""
        digest = edit_files.project_digest(record)
        path = edit_files.file_path(Path(record["directory"]), SETTINGS)
        try:
            current = jsonc(path.read_text(encoding="utf-8")) if path.is_file() else {}
            if not isinstance(current, dict):
                raise ValueError
        except (ValueError, IndexError) as error:
            raise ContractError("invalid_input", t(".vscode/settings.json is not valid JSON. Fix it in VS Code, then retry.")) from error
        if current.get("python.defaultInterpreterPath") != interpreter:
            content = json.dumps({**current, "python.defaultInterpreterPath": interpreter}, indent=2) + "\n"
            await self.store.save(record, record, {SETTINGS: content.encode()}, {
                "expectedVersion": record["version"], "expectedProjectDigest": digest,
            })
