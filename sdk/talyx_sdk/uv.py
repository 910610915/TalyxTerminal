"""Python environments made with uv, kept where every module can use them, with who holds each.

The platform gives every module the same directory (``platform.storage.directories`` → ``environmentsDir``). An
environment is named by what it is made of (the Python version, the lock and the imports it must have), so two modules
asking for the same thing share one. Whoever relies on an environment writes a hold (``hold``) and takes it back when
it stops (``release``); ``prune`` deletes only environments nobody holds and nobody asked for lately, so an environment
a saved result was made in (say a published version) stays as long as that result does.

Preparation runs in the asking process, in a job of its own (``talyx_sdk.jobs``): ``submit`` returns at once, ``get``
reads the state (queued, running, completed, failed, cancelled; interrupted when the process preparing it went away,
missing when it was completed and its folder has since been deleted). Asking again prepares an interrupted or missing one.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import sys
import sysconfig
import time
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit

from .atomic import read_text_shared, write_json_atomic, write_text_atomic
from .errors import ContractError
from .i18n import platform_t
from .jobs import spawn
from .network import system_route

UV_ISOLATED = ("--no-config",)
_PYTHON_VERSION = re.compile(r"^3\.(8|9|10|11|12|13)(\.\d+)?$")
_IMPORT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_PACKAGES_MARKER = "__TALYX_PACKAGES__:"


_PROXY_VARIABLES = {"http_proxy", "https_proxy", "all_proxy"}


def uv_proxy_variables(*, python_download: bool = False) -> dict[str, str]:
    """uv takes its proxy from its environment: the system route of the host it downloads from (GitHub for a managed
    Python, otherwise the package index). None when that host is reached directly."""
    origin = ("https://github.com" if python_download else
              os.environ.get("UV_DEFAULT_INDEX") or os.environ.get("UV_INDEX_URL") or "https://pypi.org/simple")
    target = urlsplit(origin)
    variables = {}
    for scheme in ("http", "https"):
        if proxy := system_route(target._replace(scheme=scheme).geturl()).remote_dns_address:
            variables[scheme.upper() + "_PROXY"] = proxy
    return variables


def uv_environment(*, python_download: bool = False) -> dict[str, str]:
    """This process's environment for a uv child, its proxy variables replaced by ``uv_proxy_variables``."""
    env = {key: value for key, value in os.environ.items() if key.casefold() not in _PROXY_VARIABLES}
    return {**env, **uv_proxy_variables(python_download=python_download)}


def _now() -> int:
    return int(time.time() * 1000)


def _write(path: Path, value: dict) -> None:
    write_json_atomic(path, value, sort_keys=True)


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED means the process exists
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def runtime_roots(interpreter: str | Path) -> list[str]:
    """The folders an interpreter runs from: its environment and the base Python it was made from."""
    executable = Path(interpreter).resolve(strict=True)
    root = executable.parent.parent if executable.parent.name.casefold() in {"scripts", "bin"} else executable.parent
    roots = [str(root)]
    configuration = root / "pyvenv.cfg"
    if configuration.is_file():
        for line in configuration.read_text(encoding="utf-8").splitlines():
            key, separator, value = line.partition("=")
            if separator and key.strip() == "home":
                roots.append(str(Path(value.strip()).resolve(strict=True)))
    return list(dict.fromkeys(roots))


@cache
def base_packages() -> dict:
    """Identity of the host installation for opt-in overlays. Installed wheels
    supply per-file hashes in RECORD. The host installation is fixed per process.
    """
    roots = sorted({str(Path(sysconfig.get_path(key)).resolve()) for key in ("purelib", "platlib")})
    packages = []
    for dist in importlib.metadata.distributions(path=roots):
        record = dist.read_text("RECORD") or ""
        packages.append((dist.name, dist.version, hashlib.sha256(record.encode()).hexdigest()))
    identity = {"interpreter": sys.executable, "python": sys.version, "roots": roots, "packages": sorted(packages)}
    return {"roots": roots, "digest": hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()}


class Environments:
    """The shared environments, as one module process uses them."""

    def __init__(self, root: str | Path, *, uv: str | None = None):
        self.root = Path(root)
        self.locks = self.root / "locks"
        self.logs = self.root / "logs"
        self.held = self.root / "holders"
        for folder in (self.root, self.locks, self.logs, self.held):
            folder.mkdir(parents=True, exist_ok=True)
        self.uv = uv or shutil.which("uv")
        self.running: dict[str, asyncio.Task] = {}
        self.jobs: dict[str, object] = {}
        self._active_records: dict[str, dict] = {}

    # ── identity and records ────────────────────────────────────────────────────────────────────────────────────────
    def _record_path(self, preparation_id: str) -> Path:
        if not re.fullmatch(r"pep_[0-9a-f]{32}", preparation_id or ""):
            raise ContractError("not_found", platform_t("No environment {preparation_id}", preparation_id=preparation_id))
        return self.root / (preparation_id[4:24] + ".json")

    def _record(self, preparation_id: str) -> dict:
        path = self._record_path(preparation_id)
        try:
            return json.loads(read_text_shared(path, encoding="utf-8"))
        except FileNotFoundError:
            raise ContractError("not_found", platform_t("No environment {preparation_id}", preparation_id=preparation_id), {"preparationId": preparation_id}) from None

    def _save(self, record: dict) -> None:
        record["updatedAt"] = _now()
        _write(self._record_path(record["preparationId"]), record)
        if record["preparationId"] in self.running:
            self._active_records[record["preparationId"]] = dict(record)

    def get(self, preparation_id: str) -> dict:
        """The environment's state, where it is and what it holds."""
        if preparation_id in self.running and preparation_id in self._active_records:
            record = dict(self._active_records[preparation_id])
        else:
            record = self._record(preparation_id)
        if record["state"] in {"queued", "running"} and preparation_id not in self.running and not self._alive(record):
            record = {**record, "state": "interrupted"}   # the process preparing it went away
        folder = self.root / record["preparationId"][4:24]
        interpreter = folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if record["state"] == "completed" and not interpreter.is_file():
            record = {**record, "state": "missing"}   # deleted since (by hand, or a disk clean-up)
        if record["state"] == "completed" and record.get("base") and record["base"] != base_packages():
            record = {**record, "state": "missing"}
        ready = record["state"] == "completed"
        return {**record, "environmentPath": str(folder),
                "interpreterPath": str(interpreter) if ready else None,
                "runtimeRoots": record.get("runtimeRoots", []) if ready else [],
                "lockPath": str(self.locks / f"{record['lockDigest']}.requirements.txt") if ready else None,
                "stdoutPath": str(self.logs / f"{preparation_id}.stdout.log"),
                "stderrPath": str(self.logs / f"{preparation_id}.stderr.log")}

    async def aget(self, preparation_id: str) -> dict:
        """Non-blocking version of ``get`` that keeps NTFS I/O off the asyncio event loop."""
        if preparation_id in self.running and preparation_id in self._active_records:
            return self.get(preparation_id)
        return await asyncio.to_thread(self.get, preparation_id)

    @staticmethod
    def _alive(record: dict) -> bool:
        pid = record.get("pid")
        if not isinstance(pid, int) or pid <= 0:
            return False
        if pid == os.getpid():
            return False
        return _pid_is_alive(pid)

    # ── asking for one ──────────────────────────────────────────────────────────────────────────────────────────────
    def submit(self, *, python_version: str, requirements_lock: str, verify_imports: list[str], profile_id: str = "",
               lock_digest: str | None = None, inherit_packages: bool = False, **_ignored) -> dict:
        """The environment for this lock; preparation starts now unless it is there or under way. ``duplicate`` says
        it existed. Asking again is using it (it keeps it from being pruned)."""
        if not _PYTHON_VERSION.fullmatch(python_version):
            raise ContractError("invalid_input", platform_t("pythonVersion must name CPython 3.8 to 3.13"), {"pythonVersion": python_version})
        if len(requirements_lock.encode()) > 1024 * 1024:
            raise ContractError("invalid_input", platform_t("The lock is over 1 MiB"))
        actual = hashlib.sha256(requirements_lock.encode()).hexdigest()
        if lock_digest is not None and lock_digest != actual:
            raise ContractError("conflict", platform_t("The lock does not match its digest"), {"expected": lock_digest, "actual": actual})
        if not verify_imports or any(not _IMPORT.fullmatch(name) for name in verify_imports):
            raise ContractError("invalid_input", platform_t("verifyImports names an invalid module"))
        identity = {"python": python_version, "lock": actual, "imports": verify_imports}
        if inherit_packages:
            if python_version != f"{sys.version_info.major}.{sys.version_info.minor}":
                raise ContractError("invalid_input", platform_t("pythonVersion must name CPython 3.8 to 3.13"))
            identity["base"] = base_packages()
        intent = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        preparation_id = "pep_" + intent[:32]
        lock = self.locks / f"{actual}.requirements.txt"
        if not lock.exists():
            write_text_atomic(lock, requirements_lock, encoding="utf-8", newline="\n")
        path = self._record_path(preparation_id)
        if path.exists():
            record = self._record(preparation_id)
            state = self.get(preparation_id)["state"]
            if state in {"interrupted", "missing"}:
                return {**self.retry(preparation_id), "duplicate": True}
            self._save(record)
            return {**self.get(preparation_id), "duplicate": True}
        record = {"preparationId": preparation_id, "profileId": profile_id, "profileDigest": intent,
                  "pythonVersion": python_version, "lockDigest": actual, "verifyImports": list(verify_imports),
                  "state": "queued", "attempt": 1, "error": None, "packages": [], "createdAt": _now()}
        if inherit_packages:
            record["base"] = identity["base"]
        self._save(record)
        self._start(preparation_id)
        return {**self.get(preparation_id), "duplicate": False}

    def retry(self, preparation_id: str) -> dict:
        """Prepare a failed, cancelled, interrupted or missing environment again."""
        current = self.get(preparation_id)
        if current["state"] not in {"failed", "cancelled", "interrupted", "missing"}:
            raise ContractError("conflict", platform_t("Only a failed, cancelled, interrupted or missing environment is prepared again"),
                                {"state": current["state"]})
        record = self._record(preparation_id)
        record.update(state="queued", attempt=record["attempt"] + 1, error=None)
        self._save(record)
        self._start(preparation_id)
        return self.get(preparation_id)

    async def cancel(self, preparation_id: str) -> dict:
        task = self.running.get(preparation_id)
        if task is not None:
            job = self.jobs.get(preparation_id)
            if job is not None:
                job.terminate()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return await self.aget(preparation_id)

    async def ready(self, preparation_id: str, *, poll: float = 0.2) -> dict:
        """Wait until the preparation ends; its final state."""
        while True:
            state = await self.aget(preparation_id)
            if state["state"] not in {"queued", "running"}:
                return state
            await asyncio.sleep(poll)

    # ── who holds it ────────────────────────────────────────────────────────────────────────────────────────────────
    def _holder_file(self, preparation_id: str, holder: str) -> Path:
        return self.held / preparation_id[4:24] / (hashlib.sha256(holder.encode()).hexdigest()[:32] + ".json")

    def hold(self, preparation_id: str, holder: str) -> None:
        """Say ``holder`` relies on this (completed) environment: it is not pruned while any hold remains."""
        if self.get(preparation_id)["state"] != "completed":
            raise ContractError("conflict", platform_t("Only a completed environment can be held"), {"preparationId": preparation_id})
        path = self._holder_file(preparation_id, holder)
        path.parent.mkdir(exist_ok=True)
        _write(path, {"holder": holder, "since": _now()})

    def release(self, preparation_id: str, holder: str) -> None:
        with contextlib.suppress(FileNotFoundError, ContractError):
            self._holder_file(preparation_id, holder).unlink()

    def holders(self, preparation_id: str) -> list[str]:
        folder = self.held / preparation_id[4:24]
        if not folder.is_dir():
            return []
        result = []
        for path in folder.glob("*.json"):
            with contextlib.suppress(FileNotFoundError):
                result.append(json.loads(read_text_shared(path, encoding="utf-8"))["holder"])
        return result

    def prune(self, *, min_age_days: float) -> list[str]:
        """Delete completed environments nobody holds and nobody asked for in ``min_age_days``."""
        cutoff = _now() - min_age_days * 86_400_000
        removed = []
        for path in self.root.glob("*.json"):
            try:
                record = json.loads(read_text_shared(path, encoding="utf-8"))
            except FileNotFoundError:
                continue
            identity = record["preparationId"]
            in_progress = record.get("state") in {"queued", "running"} and (identity in self.running or self._alive(record))
            if record["updatedAt"] > cutoff or identity in self.running or in_progress or self.holders(identity):
                continue
            folder = self.root / identity[4:24]
            doomed = folder.with_name(folder.name + ".deleting")
            if folder.exists():
                try:
                    folder.rename(doomed)
                except OSError:
                    continue    # in use
            path.unlink(missing_ok=True)
            self._active_records.pop(identity, None)
            shutil.rmtree(doomed, ignore_errors=True)
            removed.append(identity)
        return removed

    # ── preparing ───────────────────────────────────────────────────────────────────────────────────────────────────
    def _start(self, preparation_id: str) -> None:
        task = asyncio.get_running_loop().create_task(self._prepare(preparation_id))
        self.running[preparation_id] = task

        def _cleanup(_task: asyncio.Task) -> None:
            self.running.pop(preparation_id, None)
            self._active_records.pop(preparation_id, None)

        task.add_done_callback(_cleanup)

    async def _run(self, preparation_id: str, argv: list[str], env: dict[str, str] | None = None) -> int:
        # Close parent copies of log file handles immediately after spawn and keep them non-inheritable
        # so concurrent subprocess launches on Windows cannot inherit stray handles.
        out = await asyncio.to_thread(open, self.logs / f"{preparation_id}.stdout.log", "ab")
        err = await asyncio.to_thread(open, self.logs / f"{preparation_id}.stderr.log", "ab")
        try:
            os.set_inheritable(out.fileno(), False)
            os.set_inheritable(err.fileno(), False)
            process, job = await spawn(
                argv,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                cwd=str(self.root),
                close_fds=True,
            )
        finally:
            out.close()
            err.close()
        self.jobs[preparation_id] = job
        try:
            return await process.wait()
        finally:
            job.terminate()
            await job.ended()
            job.close()
            self.jobs.pop(preparation_id, None)

    async def _prepare(self, preparation_id: str) -> None:
        record = await asyncio.to_thread(self._record, preparation_id)
        record.update(state="running", pid=os.getpid())
        self._active_records[preparation_id] = dict(record)
        await asyncio.to_thread(self._save, record)
        folder = self.root / preparation_id[4:24]
        interpreter = folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        lock = self.locks / f"{record['lockDigest']}.requirements.txt"
        for stream_name in ("stdout", "stderr"):
            await asyncio.to_thread((self.logs / f"{preparation_id}.{stream_name}.log").unlink, missing_ok=True)
        try:
            if not self.uv:
                raise RuntimeError("uv is needed to prepare Python environments; install uv and try again")
            base = record.get("base")
            if base and base != base_packages():
                raise RuntimeError("The base Python installation changed.")
            if folder.exists():
                await asyncio.to_thread(shutil.rmtree, folder)
            python = [sys.executable] if base else [record["pythonVersion"], "--managed-python"]
            if await self._run(preparation_id, [self.uv, *UV_ISOLATED, "venv", "--no-project", "--python",
                                                *python, str(folder)],
                               await asyncio.to_thread(uv_environment, python_download=not base)):
                raise RuntimeError("uv venv failed; see the preparation log")
            # Each environment owns its files (no hard links into uv's cache): one environment changing a file must
            # not change another's.
            if await self._run(preparation_id, [self.uv, *UV_ISOLATED, "pip", "sync", "--python", str(interpreter),
                                                "--link-mode", "copy", "--require-hashes", str(lock)],
                               await asyncio.to_thread(uv_environment)):
                raise RuntimeError("uv pip sync failed; see the preparation log")
            if base:
                # An overlay owns only its additions. The base directory comes after
                # installed packages and is never an install/sync destination.
                packages = folder / ("Lib/site-packages" if os.name == "nt" else
                                     f"lib/python{record['pythonVersion']}/site-packages")
                write_text_atomic(packages / "talyx-base.pth", "\n".join(base["roots"]) + "\n")
            check = (
                "import importlib,json;"
                f"[importlib.import_module(n) for n in {record['verifyImports']!r}];"
                "import importlib.metadata as m;"
                f"print({_PACKAGES_MARKER!r}+json.dumps(sorted((d.metadata.get('Name') or '',d.version) for d in m.distributions())))"
            )
            if await self._run(preparation_id, [str(interpreter), "-B", "-X", "utf8", "-c", check]):
                raise RuntimeError("The environment does not import what it must; see the preparation log")
            stdout_text = await asyncio.to_thread(read_text_shared, self.logs / f"{preparation_id}.stdout.log", encoding="utf-8", errors="replace")
            marker_line = next(
                (line for line in reversed(stdout_text.splitlines()) if line.startswith(_PACKAGES_MARKER)),
                None,
            )
            if marker_line is None:
                raise RuntimeError("The environment verification did not report installed packages; see the preparation log")
            payload = marker_line.removeprefix(_PACKAGES_MARKER)
            roots = await asyncio.to_thread(runtime_roots, interpreter)
            record = await asyncio.to_thread(self._record, preparation_id)
            record.update(state="completed", error=None, pid=None, runtimeRoots=roots,
                          packages=[{"name": name, "version": version} for name, version in json.loads(payload)])
            await asyncio.to_thread(self._save, record)
        except asyncio.CancelledError:
            record = await asyncio.to_thread(self._record, preparation_id)
            record.update(state="cancelled", pid=None)
            await asyncio.to_thread(self._save, record)
            raise
        except Exception as exc:
            record = await asyncio.to_thread(self._record, preparation_id)
            record.update(state="failed", pid=None, error={"code": "preparation_failed", "message": str(exc)})
            await asyncio.to_thread(self._save, record)
