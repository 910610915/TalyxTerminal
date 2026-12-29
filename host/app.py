"""The Host: the platform's own process. It holds the router, the module processes and the platform's services;
it runs no module code."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import itertools
import json
import logging
import os
import secrets
import shutil
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from talyx_sdk import i18n, memory, network, network_changes, stall, upgrade, wire
from talyx_sdk.contract import build
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.process import Codec, error_value

from kernel.router import Endpoint, Route, Router

from . import catalog as catalog_module
from . import module_lifecycle
from .ai import AI, MCP
from .catalog import Catalog, read_docs, read_guide
from .community import CommunityService
from .desktop_channel import DesktopChannel
from .files import PLATFORM_LOCALES, finish_before_cancel, platform_locale_files
from .files import default_data_dir as default_data_dir
from .migration import (
    JOURNAL_NAME,
    LAST_REPORT_NAME,
    PENDING_NAME,
    MigrationService,
    make_rollback_report,
    recover_interrupted_swap,
    rollback_from_journal,
)
from .module_packages import ModuleSourcesStore, StagingStore
from .notifications import ChannelSecrets, NotificationService, Toasts
from .platform import declarations as platform
from .platform import services
from .proxy import (
    PROXY_PASSWORD_SECRET as PROXY_PASSWORD_SECRET,
)
from .proxy import (
    PROXY_SETTING_KEYS as PROXY_SETTING_KEYS,
)
from .proxy import (
    PROXY_TEST_PROBES as PROXY_TEST_PROBES,
)
from .proxy import (
    merge_proxy_inputs,
    probe_proxy_connectivity,
)
from .records import CallLog, Runs, Tasks
from .secrets import Secrets, redact_text
from .settings import GLOBAL, Settings
from .signals import SignalSecrets, SignalService, SignalWebhookServer
from .supervisor import ModuleEndpoint, ModuleProcess, Supervisor
from .updates import Updates, installed_dependencies, update_folder
from .workspaces import Workspaces, panel_modules

log = logging.getLogger("talyx.host")
ROOT = Path(__file__).resolve().parents[1]

# A module must stop a closing workspace's work within this time, or its process is restarted.
STOP_SECONDS = 5.0
# The folder among the user's files that holds the code of the modules the user installs or writes (not ``modules``:
# with the data root as the user's folder, as the installed TALYX has it, that is where modules keep their data).
INSTALLED_MODULES = "installed-modules"


def separate_installed_modules(config: HostConfig) -> None:
    """Format 2: installed modules' code no longer shares ``<user>/modules/<id>`` with their data. In format 1 the code
    was there, and the installed TALYX (its user folder is its data root) keeps each module's data in that same folder.
    Each module folder there is copied to the new code folder and left as it is: it stays the module's data folder,
    with whatever the module wrote in it. Runs again after a copy cut short."""
    old, new = config.user_dir / "modules", config.user_dir / INSTALLED_MODULES
    if not old.is_dir():
        return
    for folder in sorted(old.iterdir()):
        if folder.name.startswith(".") or not (folder / catalog_module.MANIFEST).is_file() or (new / folder.name).exists():
            continue
        staging = new / f".copy-{folder.name}"
        shutil.rmtree(staging, ignore_errors=True)   # what a copy cut short left
        shutil.copytree(folder, staging, ignore=shutil.ignore_patterns("__pycache__"))
        staging.rename(new / folder.name)


# The format of the platform's own data (settings, workspaces, call records, notification channels under platform/, the
# installed modules' folder), and for each version after 1 the step from the version before (talyx_sdk.upgrade), given
# the Host's config. Bump it with a step whenever that format changes: installed users' data is brought up before the
# Host reads it.
PLATFORM_FORMAT = 2
PLATFORM_FORMAT_STEPS: dict = {2: separate_installed_modules}
# How long a module may take to be ready for, and then to do, its part of copying a workspace.
COPY_SECONDS = 60.0
WINDOW_CALL_SECONDS = 30.0
WINDOW_SAVE_SECONDS = 60.0
FOCUS_WORKSPACE_SECONDS = 15.0
MAX_PINNED_MODULES = 10


@dataclass
class HostConfig:
    data_dir: Path
    user_dir: Path
    port: int = 8000
    ui_url: str = "http://127.0.0.1:5173/"
    official_root: Path = ROOT / "modules"
    platform_root: Path = ROOT
    secrets_store: Any = None
    only: set[str] | None = field(default=None)   # start only these modules (tests)
    desktop_token: str | None = field(default=None, repr=False)
    desktop: bool = False                         # run for the desktop app: enable update checks and stdin exit
    web_dist: Path | None = None                  # compiled frontend directory served directly in non-dev mode
    signal_port: int | None = None                # None = signalWebhookPort setting (8752); 0 = ephemeral loopback; -1 = disabled


class PlatformEndpoint(Endpoint):
    """The platform's own actions and streams, run in the Host."""

    name, module = "platform", "platform"

    def __init__(self, host: Host):
        self.host = host
        self.tasks: dict[str, asyncio.Task] = {}
        self.long_tasks: dict[str, asyncio.Task] = {}
        self.codecs: dict[int, Codec] = {}

    def codec(self, annotation) -> Codec:
        if id(annotation) not in self.codecs:
            self.codecs[id(annotation)] = Codec(annotation)
        return self.codecs[id(annotation)]

    def caller(self, envelope: dict) -> dict:
        raise ContractError("permission_denied", t("The platform does not call itself through the router"))

    def cancel_task(self, task_id: str) -> None:
        task = self.long_tasks.get(task_id)
        if task is not None and not task.done():
            task.cancel()

    async def close_tasks(self) -> None:
        current = asyncio.current_task()
        pending = [
            task
            for task in (*list(self.long_tasks.values()), *list(self.tasks.values()))
            if task is not current and not task.done()
        ]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def deliver(self, envelope: dict, body: bytes = b"") -> None:
        kind = envelope["t"]
        if kind == "call":
            self.tasks[envelope["id"]] = asyncio.create_task(self._call(envelope, body))
        elif kind == "sub":
            self.tasks[envelope["sub"]] = asyncio.create_task(self._stream(envelope, body))
        elif kind in ("unsub", "cancel"):
            task = self.tasks.pop(envelope.get("sub") or envelope.get("id"), None)
            if task is not None:
                task.cancel()

    async def _call(self, envelope: dict, body: bytes) -> None:
        name = envelope["cap"].removeprefix("platform.")
        spec = platform.module.actions[name]
        ran = False
        try:
            value = self.codec(spec.input).parse(body)
            if spec.task:
                task_id = self.host.tasks.start(envelope["from"], f"platform.{spec.name}", owner="platform")["taskId"]
                settled = {"sent": False}
                call = HostCall(
                    envelope["from"],
                    task_id=task_id,
                    on_progress=lambda progress: self.host.tasks.progress("platform", task_id, progress),
                )
                task = asyncio.create_task(self._run_long_task(task_id, spec, value, call, settled))
                self.long_tasks[task_id] = task

                def _finalize_task(_done: asyncio.Task, tid=task_id, flag=settled) -> None:
                    self.long_tasks.pop(tid, None)
                    if not flag["sent"]:
                        flag["sent"] = True
                        self.host.tasks.end(
                            "platform",
                            tid,
                            None,
                            ContractError("cancelled", t("Cancelled"), execution="not_started", effects="none").to_dict(),
                        )

                task.add_done_callback(_finalize_task)
                self.host.router.answer(self, {"t": "result", "id": envelope["id"]}, wire.encode({"taskId": task_id}))
                return
            ran = True
            result = await spec.handler(value, HostCall(envelope["from"]))
            try:
                data = self.codec(spec.output).check(result)
            except ContractError as exc:
                exc.effects = "may_have_occurred"
                raise
            self.host.router.answer(self, {"t": "result", "id": envelope["id"]}, data)
        except asyncio.CancelledError:
            self.host.router.answer(self, {"t": "error", "id": envelope["id"], "err": ContractError(
                "cancelled", t("Cancelled"), execution="unknown" if ran else "not_started",
                effects="may_have_occurred" if ran else "none").to_dict()}, b"")
        except Exception as exc:  # noqa: BLE001 - every failure answers in the one error format
            self.host.router.answer(self, {"t": "error", "id": envelope["id"], "err": error_value(exc, invalid_input=True)},
                                    b"")
        finally:
            self.tasks.pop(envelope["id"], None)

    async def _run_long_task(self, task_id: str, spec, value, call: HostCall, settled: dict) -> None:
        try:
            result = await spec.handler(value, call)
            try:
                checked = self.codec(spec.output).check(result)
            except ContractError as exc:
                if spec.effects != ("read",):
                    exc.execution, exc.effects = "unknown", "may_have_occurred"
                raise
            settled["sent"] = True
            self.host.tasks.end("platform", task_id, wire.decode(checked), None)
        except asyncio.CancelledError:
            settled["sent"] = True
            self.host.tasks.end(
                "platform",
                task_id,
                None,
                ContractError("cancelled", t("Cancelled"), execution="failed", effects="may_have_occurred").to_dict(),
            )
        except Exception as exc:  # noqa: BLE001
            settled["sent"] = True
            self.host.tasks.end("platform", task_id, None, error_value(exc))
        finally:
            self.long_tasks.pop(task_id, None)

    async def _stream(self, envelope: dict, body: bytes) -> None:
        name = envelope["cap"].removeprefix("platform.")
        spec = platform.module.streams[name]
        error = None
        try:
            params = self.codec(spec.params).parse(body)
            item = self.codec(spec.item)
            call = HostCall(envelope["from"])
            items = spec.handler(params, call, envelope.get("cursor")) if spec.cursor else spec.handler(params, call)
            async for value in items:
                cursor = None
                if spec.cursor:
                    value, cursor = value
                out = {"t": "item", "sub": envelope["sub"]}
                if cursor is not None:
                    out["cursor"] = cursor
                self.host.router.item(self, out, item.check(value))
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001
            error = error_value(exc, invalid_input=True)
        finally:
            self.tasks.pop(envelope["sub"], None)
        self.host.router.end(self, {"t": "end", "sub": envelope["sub"], **({"err": error} if error else {})})


class HostCall:
    def __init__(self, caller: dict, *, task_id: str | None = None, on_progress=None):
        self.caller = caller
        self.task_id = task_id
        self._on_progress = on_progress

    def progress(self, done: Any, total: int | float | None = None, detail: str | None = None) -> None:
        if self._on_progress is None:
            return
        if total is None and detail is None and isinstance(done, dict):
            self._on_progress(done)
            return
        payload: dict[str, Any] = {"done": done}
        if total is not None:
            payload["total"] = total
        if detail is not None:
            payload["detail"] = detail
        self._on_progress(payload)


class InternalEndpoint(Endpoint):
    """Calls the Host itself makes for someone else (AI, running code, a window action): the caller is given."""

    name, module = "internal", None

    def __init__(self, host: Host):
        self.host = host
        self.ids = itertools.count(1)
        self.pending: dict[str, asyncio.Future] = {}

    def caller(self, envelope: dict) -> dict:
        return envelope["from"]

    def deliver(self, envelope: dict, body: bytes = b"") -> None:
        future = self.pending.pop(envelope.get("id"), None)
        if future is None or future.done():
            return
        if envelope["t"] == "result":
            future.set_result(body)
        else:
            future.set_exception(ContractError.from_dict(envelope["err"]))

    async def call_raw(self, caller: dict, capability: str, value, *, endpoint: Endpoint | None = None,
                       host_id: str | None = None) -> bytes:
        request_id = f"i{next(self.ids)}"
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        self.host.router.call(self, {"t": "call", "id": request_id, "cap": capability, "from": caller},
                              wire.encode(value), route=Route("window", endpoint) if endpoint else None,
                              host_id=host_id)
        try:
            return await future
        except asyncio.CancelledError:
            if request_id in self.pending:
                self.host.router.receive(self, {"t": "cancel", "id": request_id}, b"")
            raise
        finally:
            self.pending.pop(request_id, None)

    async def call(self, caller: dict, capability: str, value, **options):
        return wire.decode(await self.call_raw(caller, capability, value, **options))


class Host:
    def __init__(self, config: HostConfig):
        self.config = config
        data = config.data_dir
        self._restart_requested = False
        self._restart_trigger = None
        self._closing = False
        recovered_report = recover_interrupted_swap(data)
        if recovered_report is not None:
            from talyx_sdk.atomic import write_json_atomic
            write_json_atomic(data / "platform" / LAST_REPORT_NAME, recovered_report)
        fresh = not (data / "platform").exists()   # no earlier version ran on this data: no release notes to show
        try:
            self._init_platform_services(fresh=fresh)
        except Exception as exc:  # noqa: BLE001
            pending_file = data / "platform" / PENDING_NAME
            journal_file = data / "platform" / JOURNAL_NAME
            if not (pending_file.is_file() and journal_file.is_file()):
                raise
            log.error("Platform initialization failed after configuration import (%s); rolling back", exc)
            self._close_partial_init_handles()
            backup_path = rollback_from_journal(journal_file)
            from talyx_sdk.atomic import write_json_atomic
            write_json_atomic(
                data / "platform" / LAST_REPORT_NAME,
                make_rollback_report(
                    backup_path=backup_path,
                    error=t("Platform upgrade failed after import: {reason}", reason=str(exc)),
                ),
            )
            self._init_platform_services(fresh=False)

    def _close_partial_init_handles(self) -> None:
        for attr in ("signals", "notifications"):
            svc = getattr(self, attr, None)
            if svc is None:
                continue
            with contextlib.suppress(Exception):
                if attr == "signals":
                    svc.store.db.close()
                    svc.store.thread.shutdown(wait=True)
                else:
                    svc.db.close()
                    svc.thread.shutdown(wait=True)
            setattr(self, attr, None)

    def _bind_platform_stores(self, data: Path) -> None:
        """Create or re-open all disk-backed platform stores from ``data`` (single source for startup and rollback)."""
        self.catalog = Catalog(
            self.config.official_root,
            self.config.user_dir / INSTALLED_MODULES,
            data / "platform" / "modules.json",
            data / "platform" / "environments",
        )
        self.staging = StagingStore(self.catalog.installed_root)
        self.module_sources = ModuleSourcesStore(data / "platform" / "module-sources.json")
        self.calls = CallLog(data / "platform" / "calls")
        self.workspaces = Workspaces(
            data / "platform",
            self.config.user_dir / "workspaces",
            (data.resolve(), self.catalog.installed_root.resolve()),
        )
        self.settings = Settings(
            data / "platform" / "settings.json",
            self.setting_declarations,
            self.workspaces.knows,
        )
        self.settings.validators.append(self._validate_settings_write)
        self.settings.observers.append(self.settings_changed)
        i18n.configure(platform_locale_files(), self.language())
        self.notifications = NotificationService(data / "platform" / "notifications", ChannelSecrets(self.secrets))
        self.signals = SignalService(
            data / "platform" / "signals",
            SignalSecrets(self.secrets),
            host_port=lambda: self.config.port,
            signal_port=lambda: self.signal_server.bound_port,
            listener_status=self._signal_listener_status,
            redactor=lambda text: redact_text(text, self.secrets.known_values("platform")),
        )
        self.signal_server = SignalWebhookServer(self.signals)
        self._proxy_password = self.secrets.read("platform", PROXY_PASSWORD_SECRET)
        self._apply_network_policy(broadcast=False)

    def _signal_listener_status(self) -> dict[str, Any]:
        srv = getattr(self, "signal_server", None)
        if srv is not None and srv.state != "stopped":
            return srv.status_dict()
        configured = self._configured_signal_port()
        return {
            "configuredPort": configured,
            "boundPort": None,
            "state": srv.state if srv is not None else "stopped",
            "problem": srv.problem if srv is not None else None,
        }

    def _configured_signal_port(self) -> int:
        entry = self.settings.read("platform", GLOBAL, ["signalWebhookPort"])["values"]["signalWebhookPort"]
        if entry["source"] == "global":
            return int(entry["value"])
        if self.config.signal_port is not None and self.config.signal_port > 0:
            return int(self.config.signal_port)
        return int(entry["value"])

    def _requested_signal_port(self) -> tuple[int, int]:
        entry = self.settings.read("platform", GLOBAL, ["signalWebhookPort"])["values"]["signalWebhookPort"]
        configured = int(entry["value"])
        if entry["source"] == "global":
            return configured, configured
        if self.config.signal_port is not None:
            return int(self.config.signal_port), (int(self.config.signal_port) if self.config.signal_port > 0 else configured)
        return configured, configured

    async def _start_signal_server(self) -> bool:
        async with self._signal_server_lock:
            requested, configured = self._requested_signal_port()
            return await self.signal_server.start(
                requested,
                configured_port=configured,
                main_port=self.config.port,
            )

    async def rebind_signal_server(self) -> dict[str, Any]:
        await self._start_signal_server()
        await self.signals.notify_listener_changed()
        return await self.signals.status()

    def _init_platform_services(self, *, fresh: bool) -> None:
        config = self.config
        data = config.data_dir
        steps = {version: functools.partial(step, config) for version, step in PLATFORM_FORMAT_STEPS.items()}
        for version in upgrade.bring_up_to_date_now(data / "platform", PLATFORM_FORMAT, steps):
            log.info("Platform data brought up to format %s", version)
        self.instance = secrets.token_hex(8)
        self.boot_id = uuid4().hex
        self._module_locks: dict[str, asyncio.Lock] = {}
        self._signal_server_lock = asyncio.Lock()
        self._github_session_factory = None
        self.catalog_version = 0
        self.platform_contract = build(platform.module)
        self.secrets = Secrets(data, config.secrets_store)
        self._bind_platform_stores(data)
        self.router = Router(self.resolve, self.authorize, self.record)
        self.platform = PlatformEndpoint(self)
        self.internal = InternalEndpoint(self)
        self.asked: dict[str, tuple[ModuleProcess, asyncio.Future]] = {}
        self.sessions: dict[str, Endpoint] = {}
        self.shell_sessions: list[str] = []
        self.tasks = Tasks(self.cancel_task)
        self.runs = Runs(lambda: f"http://127.0.0.1:{self.config.port}/api/runs/call", self.calls)
        self.community = CommunityService(self)
        self.migration = MigrationService(self)
        self.desktop_channel = DesktopChannel(on_power_resume=self.handle_power_resume)
        self.toasts = Toasts(self.desktop_channel, on_activate=self._emit_toast_click)
        self.desktop_channel.on_toast_clicked = self.toasts.handle_click
        self.click_listeners: set[asyncio.Queue] = set()
        self.banner_listeners: set[asyncio.Queue] = set()
        self.supervisor = Supervisor(self.router, config.platform_root, self.check_workspace, self.process_changed,
                                     self.module_frame, on_connected=self.on_module_connected,
                                     redactor=self.redact_log_text)
        # Shared by every module: request-limit domains and cooldowns of remote APIs several modules call.
        self.supervisor.environment["TALYX_SHARED_DIR"] = str(data / "shared")
        self.supervisor.module_data = data / "modules"
        # The SDK's own words in module processes come from the platform's dictionary.
        self.supervisor.environment[i18n.PLATFORM_LOCALES_ENV] = json.dumps({
            language: str(path) for language, path in platform_locale_files().items()})
        self.ai = AI(self)
        self.mcp = MCP(self.ai)
        self.change_listeners: set[asyncio.Queue] = set()
        self.activity_listeners: set[asyncio.Queue] = set()
        services.HOST = self
        self.updates = Updates(lambda: self.settings.read("platform", GLOBAL, ["checkForUpdates"])["values"]["checkForUpdates"]["value"],
                               update_folder(data), fresh=fresh, dependencies=installed_dependencies())
        self.update_checks: asyncio.Task | None = None
        self.module_update_checks: asyncio.Task | None = None

    def can_restart(self) -> bool:
        return self._restart_trigger is not None

    def request_restart(self) -> bool:
        self._restart_requested = True
        if self._restart_trigger is not None:
            self._restart_trigger()
            return True
        return False

    async def stop_runtime_services(self) -> None:
        """Stop running module processes, drain signal webhook listener, and close platform SQLite/log stores cleanly."""
        await self.supervisor.stop_all()
        self.supervisor.processes.clear()
        await self.calls.written()
        async with self._signal_server_lock:
            await self.signal_server.stop()
        await self.signals.close()
        await self.notifications.close()

    async def reload_platform_state_after_rollback(self) -> None:
        """Re-read restored platform stores and restart original modules after an import rollback."""
        prev_settings = getattr(self, "settings", None)
        prev_workspaces = getattr(self, "workspaces", None)
        settings_listeners = set(prev_settings.listeners) if prev_settings is not None else set()
        ws_listeners = set(prev_workspaces.listeners) if prev_workspaces is not None else set()
        ws_change_listeners = set(prev_workspaces.change_listeners) if prev_workspaces is not None else set()
        if prev_settings is not None:
            prev_settings.listeners.clear()
        if prev_workspaces is not None:
            prev_workspaces.listeners.clear()
            prev_workspaces.change_listeners.clear()
        self._bind_platform_stores(self.config.data_dir)
        self.settings.listeners.update(settings_listeners)
        self.workspaces.listeners.update(ws_listeners)
        self.workspaces.change_listeners.update(ws_change_listeners)
        if ws_listeners:
            self.workspaces.publish(None)
        self.runs.log = self.calls
        await self.notifications.start()
        await self.signals.start()
        await self._start_signal_server()
        self.supervisor.tokens.clear()
        self.supervisor.log_buffers.clear()
        self.catalog.recover_incomplete_operations()
        self.catalog.discover()
        self.catalog_version += 1
        self.mcp.refresh_instructions()
        if self.supervisor.server is not None:
            with contextlib.suppress(Exception):
                await self.supervisor.server.wait_closed()
            self.supervisor.server = None
        await self.supervisor.listen()
        await self._start_configured_modules()
        self.modules_changed()

    def language(self) -> str:
        return self.settings.read("platform", GLOBAL, ["language"])["values"]["language"]["value"]

    def _raw_proxy_settings(self) -> dict[str, Any]:
        values = self.settings.read("platform", GLOBAL, sorted(PROXY_SETTING_KEYS))["values"]
        return {
            "mode": values["proxyMode"]["value"],
            "protocol": values["proxyProtocol"]["value"],
            "host": values["proxyHost"]["value"],
            "port": values["proxyPort"]["value"],
            "username": values["proxyUsername"]["value"],
        }

    def network_policy_payload(self) -> dict[str, Any]:
        cfg = self._raw_proxy_settings()
        return {**cfg, "password": self._proxy_password}

    @staticmethod
    def _has_launcher_panel(item: catalog_module.Installed) -> bool:
        return any(bool(spec.get("launcher")) for spec in item.manifest.get("panels", {}).values())

    def _pinnable_module_ids(self) -> set[str]:
        return {
            item.id for item in self.catalog.modules.values()
            if item.enabled and self._has_launcher_panel(item)
        }

    def sanitize_pinned_modules(self, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        pinnable = self._pinnable_module_ids()
        return [mid for mid in dict.fromkeys(value) if isinstance(mid, str) and mid in pinnable][:MAX_PINNED_MODULES]

    async def maybe_pin_installed_module(self, item: catalog_module.Installed) -> None:
        if not item.enabled or not self._has_launcher_panel(item):
            return
        raw = self.settings.values["global"].get("platform", {}).get("pinnedModules")
        if not isinstance(raw, list):
            return
        pinnable = self._pinnable_module_ids()
        valid = [mid for mid in dict.fromkeys(raw) if isinstance(mid, str) and mid in pinnable]
        if item.id in valid or len(valid) >= MAX_PINNED_MODULES:
            return
        await self.settings.write("platform", GLOBAL, {"pinnedModules": [*valid, item.id]})

    async def unpin_module(self, module_id: str) -> None:
        raw = self.settings.values["global"].get("platform", {}).get("pinnedModules")
        if not isinstance(raw, list) or module_id not in raw:
            return
        pinnable = self._pinnable_module_ids()
        next_pinned = [
            mid for mid in dict.fromkeys(raw)
            if isinstance(mid, str) and mid != module_id and mid in pinnable
        ][:MAX_PINNED_MODULES]
        await self.settings.write("platform", GLOBAL, {"pinnedModules": next_pinned})

    def _validate_settings_write(self, module: str, workspace_id: str, values: dict[str, Any]) -> None:
        if module != "platform" or workspace_id != GLOBAL:
            return
        if "pinnedModules" in values and values["pinnedModules"] is not None:
            raw = values["pinnedModules"]
            if not isinstance(raw, list) or not all(isinstance(mid, str) for mid in raw):
                raise ContractError("invalid_input", t("Pinned modules must be a list of module ids"))
            deduped = list(dict.fromkeys(raw))
            if len(deduped) > MAX_PINNED_MODULES:
                raise ContractError(
                    "invalid_input",
                    t("At most {max} modules can be pinned", max=MAX_PINNED_MODULES),
                )
            pinnable = self._pinnable_module_ids()
            invalid = [mid for mid in deduped if mid not in pinnable]
            if invalid:
                raise ContractError(
                    "invalid_input",
                    t("Only enabled modules with a workspace panel can be pinned ({modules})", modules=", ".join(invalid)),
                )
            values["pinnedModules"] = deduped
        if "signalWebhookPort" in values and values["signalWebhookPort"] == self.config.port:
            raise ContractError(
                "invalid_input",
                t("Signal webhook port cannot match the main TALYX port ({port})", port=self.config.port),
            )
        if not (PROXY_SETTING_KEYS & values.keys()):
            return
        current = self._raw_proxy_settings()
        merged = {
            "mode": values["proxyMode"] if "proxyMode" in values else current["mode"],
            "protocol": values["proxyProtocol"] if "proxyProtocol" in values else current["protocol"],
            "host": values["proxyHost"] if "proxyHost" in values else current["host"],
            "port": values["proxyPort"] if "proxyPort" in values else current["port"],
            "username": values["proxyUsername"] if "proxyUsername" in values else current["username"],
            "password": self._proxy_password,
        }
        try:
            network.validate_proxy_policy(network.normalize_proxy_policy(merged))
        except network.NetworkConfigurationError as exc:
            raise ContractError("invalid_input", str(exc)) from exc

    def _apply_network_policy(self, *, broadcast: bool = True) -> None:
        payload = self.network_policy_payload()
        try:
            network.set_global_proxy_policy(payload)
        except network.NetworkConfigurationError as exc:
            log.warning("Global network proxy configuration invalid: %s", exc)
            network.set_global_proxy_policy_error(str(exc))
        network.retire_network_connections()
        if hasattr(self, "community"):
            self.community.invalidate_session()
        if broadcast:
            self.signals.notify_network_changed()
            encoded = wire.encode(payload)
            for process in self.supervisor.processes.values():
                if process.endpoint is not None:
                    process.endpoint.deliver({"t": "network_policy"}, encoded)

    def on_module_connected(self, process: ModuleProcess) -> None:
        if process.endpoint is not None:
            process.endpoint.deliver({"t": "network_policy"}, wire.encode(self.network_policy_payload()))

    def handle_power_resume(self) -> None:
        """After OS sleep/wake resume, invalidate cached routes and sockets in Host and running modules."""
        network_changes.bump_route_epoch()
        network.retire_network_connections()
        if hasattr(self, "community"):
            self.community.invalidate_session()
        self.signals.notify_network_changed()
        for process in self.supervisor.processes.values():
            if process.endpoint is not None:
                process.endpoint.deliver({"t": "power_resume"})

    async def read_proxy_settings(self) -> dict[str, Any]:
        cfg = self._raw_proxy_settings()
        return {**cfg, "passwordConfigured": bool(self._proxy_password)}

    async def configure_proxy(self, values: dict[str, Any]) -> dict[str, Any]:
        try:
            validated, next_password, has_password_update, raw = merge_proxy_inputs(
                self._raw_proxy_settings(),
                self._proxy_password,
                values,
                require_mode=True,
            )
        except network.NetworkConfigurationError as exc:
            raise ContractError("invalid_input", str(exc)) from exc
        patch = {
            "proxyMode": validated.mode,
            "proxyProtocol": validated.protocol,
            "proxyHost": validated.host if validated.mode == "custom" else raw["host"],
            "proxyPort": validated.port if validated.mode == "custom" else raw["port"],
            "proxyUsername": validated.username if validated.mode == "custom" else raw["username"],
        }
        # Validate every field against settings schema before touching credential storage.
        self.settings.validate_write("platform", GLOBAL, patch)
        if has_password_update:
            await asyncio.to_thread(self.secrets.write, "platform", PROXY_PASSWORD_SECRET, next_password)
            self._proxy_password = next_password
        await self.settings.write("platform", GLOBAL, patch)
        return await self.read_proxy_settings()

    async def test_proxy(self, values: dict[str, Any]) -> dict[str, Any]:
        return await probe_proxy_connectivity(
            self._raw_proxy_settings(),
            self._proxy_password,
            values,
            default_probes=PROXY_TEST_PROBES,
        )

    def settings_changed(self, module: str, workspace_id: str, keys: list[str]) -> None:
        # Module processes follow the setting themselves; a process started from now on starts in it.
        if module == "platform" and "language" in keys:
            i18n.set_language(self.language())
        if module == "platform" and "checkForUpdates" in keys and self.update_checks is not None and self.updates.enabled():
            asyncio.get_running_loop().create_task(self.updates.check())
        if module == "platform" and PROXY_SETTING_KEYS.intersection(keys):
            self._apply_network_policy(broadcast=True)

    # ── starting and stopping ────────────────────────────────────────────

    async def start(self) -> None:
        self.stall = stall.watch("host")
        await asyncio.to_thread(self.calls.sweep)
        await self.notifications.start()
        await self.signals.start()
        await self._start_signal_server()
        self.migration.cleanup_stale_dirs()
        self.catalog.recover_incomplete_operations()
        self.catalog.discover()
        self.mcp.refresh_instructions()
        for skipped, reason in self.catalog.skipped.items():
            log.warning("Module %s is not loaded: %s", skipped, reason.problem)
        await self.supervisor.listen()
        if self.migration.has_pending_import():
            await self.migration.finalize_pending_import()
        else:
            await self._start_configured_modules()
        if self.config.desktop:
            # Only the desktop app looks for a newer version by itself (the installed TALYX always runs as it).
            self.update_checks = asyncio.create_task(self.updates.run())
            self.module_update_checks = asyncio.create_task(self._startup_module_update_check())
        self.collector = memory.settle(lambda: bool(self.router.calls))

    async def _start_configured_modules(self) -> None:
        for item in self.catalog.modules.values():
            if item.enabled and (self.config.only is None or item.id in self.config.only):
                try:
                    self.catalog.check_dependencies(item.id, item.requires, require_enabled=self.config.only is None)
                except ContractError as exc:
                    process = ModuleProcess(self.supervisor, item.id, item.directory, item.package,
                                            item.manifest["entries"]["backend"], item.contract, item.python)
                    process.state, process.problem = "failed", exc.message
                    self.supervisor.add(process)
                    log.error("Module %s cannot start: %s", item.id, exc.message)
                    continue
                await self.start_module(item)

    async def start_module(self, item: catalog_module.Installed) -> ModuleProcess:
        if not item.manifest.get("entries", {}).get("backend"):
            return None
        if item.manifest.get("python", {}).get("requirements"):
            await self.prepare_environment(item)
        process = ModuleProcess(self.supervisor, item.id, item.directory, item.package,
                                item.manifest["entries"]["backend"], item.contract, item.python)
        self.supervisor.add(process)
        if item.environment_problem:
            process.state, process.problem = "failed", item.environment_problem
            return process
        await process.start()
        return process

    async def prepare_environment(self, item: catalog_module.Installed) -> None:
        """A module needing extra packages gets its own environment on top of TALYX's; when it cannot be built the
        module does not start and says what is missing (it never falls back to another environment)."""
        requirements = list(item.manifest["python"]["requirements"])
        python, problem = await module_lifecycle.ensure_environment_for(self, item.id, requirements)
        item.environment_problem = problem
        if problem is None:
            item.python = str(python)

    async def _startup_module_update_check(self) -> None:
        await asyncio.sleep(15.0)
        if not self.updates.enabled():
            return
        await self.check_module_updates(silent=True)

    async def close(self) -> None:
        self._closing = True
        memory.restore(getattr(self, "collector", None))
        for task in (self.update_checks, self.module_update_checks, self.updates.checking, self.updates.downloading):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self.staging.clear_all()
        self.migration.close()
        self.desktop_channel.close()
        self.router.end_streams("platform.", ContractError("unavailable", t("TALYX is closing")))
        await self.platform.close_tasks()
        await self.community.close()
        await self.stop_runtime_services()

    # ── where calls go and who may make them ─────────────────────────────

    def resolve(self, capability: str, caller: dict, kind: str) -> Route:
        owner, _, name = capability.partition(".")
        if owner == "platform":
            if kind != "call" and name in platform.module.events:
                return Route("platform", None, event=True)
            declared = platform.module.actions if kind == "call" else platform.module.streams
            if name not in declared:
                raise ContractError("unknown_capability", t("The platform has no {capability}", capability=capability))
            if kind == "call":
                self.check_callers(caller, capability, declared[name].callers)
            return Route("platform", self.platform)
        if ":" in name:
            point, implementer, rest = name.split(":", 2)
            if caller.get("module") != owner:
                raise ContractError("permission_denied", t("Only {owner} calls implementations of {owner}.{point}", owner=owner, point=point))
            return self._module_route(implementer)
        item = self.catalog.modules.get(owner)
        if item is None:
            raise ContractError("unknown_capability", t("No module {owner} is installed", owner=owner))
        contract = item.contract
        if kind == "call":
            if name not in contract["actions"]:
                raise ContractError("unknown_capability", t("{owner} has no action {name}", owner=owner, name=name))
            action = contract["actions"][name]
            self.check_callers(caller, capability, action.get("callers"))
            return self._module_route(owner, tuple(action["effects"]))
        if name in contract["events"]:
            return Route(owner, None, event=True)
        if name not in contract["streams"]:
            raise ContractError("unknown_capability", t("{owner} has no stream or event {name}", owner=owner, name=name))
        return self._module_route(owner)

    def _module_route(self, module_id: str, effects: tuple = ()) -> Route:
        item = self.catalog.modules.get(module_id)
        process = self.supervisor.processes.get(module_id)
        if item is None or not item.enabled or process is None:
            raise ContractError("unavailable", t("{module_id} is not enabled", module_id=module_id))
        if process.state == "failed":
            raise ContractError("unavailable", t("{module_id} could not start: {problem}", module_id=module_id, problem=process.problem))
        endpoint = process.endpoint if process.state == "ready" else None
        return Route(module_id, endpoint, effects)

    def authorize(self, caller: dict, capability: str, kind: str) -> None:
        owner = capability.split(".", 1)[0]
        if caller["origin"] == "module" and owner not in ("platform", caller["module"]):
            if kind == "sub":
                provider = self.catalog.modules.get(owner)
                name = capability.partition(".")[2]
                if provider is not None and provider.enabled and provider.contract["streams"].get(name, {}).get("trigger"):
                    return
            item = self.catalog.modules.get(caller["module"])
            if item is None or owner not in item.requires:
                raise ContractError("permission_denied", t("{module} does not list {owner} in its requires", module=caller['module'], owner=owner))

    @staticmethod
    def check_callers(caller: dict, capability: str, allowed) -> None:
        if allowed is not None and caller["origin"] not in allowed:
            raise ContractError("permission_denied", t("{capability} only accepts calls from {value}", capability=capability, value=', '.join(allowed)))

    def record(self, caller: dict, capability: str, body: bytes, call_id: str) -> None:
        self.calls.begin(caller, capability, body, call_id)
        call = self.router.calls[call_id] if call_id in self.router.calls else None
        previous = call.on_end if call else None

        def ended(_body, error):
            self.calls.end(call_id, error)
            if previous:
                previous(_body, error)

        if call is not None:
            call.on_end = ended

    def authorize_settings_write(self, caller: dict, module: str, workspace_id: str) -> None:
        """Enforce caller scope on settings writes/resets: non-user callers cannot write global settings or cross workspaces."""
        if caller["origin"] == "user":
            return
        if workspace_id == GLOBAL:
            raise ContractError("permission_denied", t("Only the user can change global settings"))
        if workspace_id != caller.get("workspaceId"):
            raise ContractError("permission_denied", t("Settings can only be changed in the calling workspace"))
        if caller["origin"] == "module":
            owner = caller.get("module")
            if module != owner:
                installed = self.catalog.modules.get(owner) if owner else None
                if installed is None or module not in installed.requires:
                    raise ContractError("permission_denied", t("{module} does not list {owner} in its requires",
                                                               module=owner or "module", owner=module))

    def check_workspace(self, workspace_id: str) -> None:
        if not self.workspaces.is_open(workspace_id):
            raise ContractError("permission_denied", t("Workspace {workspace_id} is not open", workspace_id=workspace_id))

    def calling_module(self, caller: dict) -> str:
        if caller["module"] is None:
            raise ContractError("permission_denied", t("This belongs to a module's backend"))
        return caller["module"]

    def module_backend(self, caller: dict) -> str:
        """The calling module, when the call comes from its own backend (not AI acting through it)."""
        if caller["origin"] != "module":
            raise ContractError("permission_denied", t("This is for the module's own backend only"))
        return caller["module"]

    # ── modules ──────────────────────────────────────────────────────────

    def _module_lock(self, module_id: str) -> asyncio.Lock:
        lock = self._module_locks.get(module_id)
        if lock is None:
            lock = self._module_locks[module_id] = asyncio.Lock()
        return lock

    def redact_log_text(self, module_id: str, text: str) -> str:
        return redact_text(text, self.secrets.known_values(module_id, "platform"))

    def contracts(self) -> list[tuple[str, dict]]:
        return [("platform", self.platform_contract)] + [(item.id, item.contract)
                                                          for item in self.catalog.modules.values() if item.enabled]

    def setting_declarations(self, module: str) -> tuple[dict, dict]:
        contract = self.platform_contract if module == "platform" else self.catalog.get(module).contract
        return contract["settings"], contract["$defs"]

    def module_state(self, item: catalog_module.Installed) -> dict:
        process = self.supervisor.processes.get(item.id)
        state = process.state if process else "stopped"
        problem = (process.problem if process else None) or item.environment_problem
        return {"id": item.id, "name": item.manifest["name"], "version": item.manifest["version"],
                "description": item.manifest.get("description", ""),
                "source": item.source, "enabled": item.enabled, "state": state, "problem": problem,
                "pid": process.endpoint.pid if process and process.endpoint else None}

    def modules_list(self) -> list[dict]:
        return ([self.module_state(item) for item in self.catalog.modules.values()]
                + [item.state() for item in self.catalog.skipped.values()])

    def definitions(self) -> list[dict]:
        return [{**self.module_state(item), "manifest": item.manifest, "contract": item.contract,
                 "digest": item.digest, "assetBase": f"/api/modules/{item.id}/files/{item.digest}/"}
                for item in self.catalog.modules.values()] + [
                {"id": "platform", "name": "TALYX", "version": "0.5.0", "description": "", "source": "official",
                 "enabled": True, "state": "ready", "problem": None, "pid": None, "digest": "platform",
                 "manifest": {"id": "platform", "name": "TALYX", "entries": {}, "locales": PLATFORM_LOCALES},
                 "contract": self.platform_contract, "assetBase": "/api/platform/files/"}]

    async def enable(self, module_id: str) -> dict:
        async with self._module_lock(module_id):
            item = self.catalog.get(module_id)
            self.catalog.check_dependencies(module_id, item.requires, require_enabled=True)
            if "ai" in item.manifest:
                guide = await asyncio.to_thread(read_guide, item.directory, item.manifest["ai"]["guide"])
                item.docs = await asyncio.to_thread(read_docs, item.directory, item.manifest["ai"].get("docs", []))
                item.guide = guide
            item.enabled = True
            self.catalog.disabled.discard(module_id)
            self.catalog.save_state()
            if module_id not in self.supervisor.processes or self.supervisor.processes[module_id].state == "stopped":
                await self.start_module(item)
            self.modules_changed()
            return self.module_state(item)

    async def disable(self, module_id: str) -> dict:
        async with self._module_lock(module_id):
            item = self.catalog.get(module_id)
            if item.source == "official":
                raise ContractError(
                    "permission_denied",
                    t("{module_id} comes with TALYX and cannot be disabled.", module_id=module_id),
                )
            dependents = self.catalog.dependents(module_id)
            if dependents:
                raise ContractError("conflict", t("{value} cannot work without {module_id}", value=', '.join(dependents), module_id=module_id))
            await self.stop_module(module_id, "disable")
            item.enabled = False
            self.catalog.disabled.add(module_id)
            self.catalog.save_state()
            await self.unpin_module(module_id)
            self.modules_changed()
            return self.module_state(item)

    async def stop_module(self, module_id: str, reason: str) -> None:
        # Workspace frames can hold unsaved documents in another module's embedded views too.
        windows = [(self.sessions[session], info["workspaceId"]) for session, info in self.workspaces.sessions.items()]
        try:
            async with asyncio.timeout(STOP_SECONDS):
                await asyncio.gather(*(self.internal.call(
                    {"origin": "module", "module": "platform", "workspaceId": workspace},
                    "platform.prepare_module_stop", {"id": module_id, "reason": reason}, endpoint=window)
                    for window, workspace in windows))
        except TimeoutError as exc:
            raise ContractError("unavailable", t("An open workspace did not finish preparing {module_id} to stop", module_id=module_id)) from exc
        process = self.supervisor.processes.pop(module_id, None)
        if process is not None:
            await process.stop()
            self.tasks.module_gone(module_id)

    def _is_packaged_install(self) -> bool:
        return (
            os.environ.get("TALYX_PACKAGED_INSTALL") == "1"
            or bool(os.environ.get("TALYX_RELEASE_LAUNCHER"))
            or not (self.config.platform_root / "web/node_modules").is_dir()
        )

    async def reload(self, module_id: str) -> dict:
        """Regenerate the contract from the code, then restart only this module; other modules keep running. The
        environment its manifest asks for now is prepared first, and the contract is generated in it: the code that
        declares the module imports what the module runs with. Packaged official modules skip contract regeneration
        and reload directly from shipped declarations."""
        async with self._module_lock(module_id):
            if failed := self.catalog.skipped.get(module_id):
                try:
                    fresh = self.catalog.load(failed.directory, failed.source)
                    self.catalog.register(fresh)
                except ContractError as exc:
                    failed.problem = exc.message
                    self.modules_changed()
                    raise
                if fresh.enabled:
                    await self.start_module(fresh)
                self.modules_changed()
                return self.module_state(fresh)
            item = self.catalog.get(module_id)
            staged = dataclasses.replace(item, manifest=catalog_module.read_manifest(item.directory), python=sys.executable,
                                         environment_problem=None)
            self.catalog.check_dependencies(module_id, staged.manifest.get("requires", {}), require_enabled=item.enabled)
            stopped_early = False
            skip_contract_gen = item.source == "official" and self._is_packaged_install()

            def _mark_stopped_early_failed(problem: str) -> None:
                if stopped_early and item.enabled:
                    backend_entry = item.manifest.get("entries", {}).get("backend")
                    if backend_entry:
                        failed_proc = ModuleProcess(
                            self.supervisor, item.id, item.directory, item.package, backend_entry, item.contract, staged.python
                        )
                        failed_proc.state, failed_proc.problem = "failed", problem
                        self.supervisor.add(failed_proc)
                    self.modules_changed()

            try:
                if staged.manifest.get("python", {}).get("requirements"):
                    # Stop the running process first so Windows releases any loaded .pyd/.dll locks before uv installs.
                    await self.stop_module(module_id, "reload")
                    stopped_early = True
                    staged.python = str(self.catalog.environment_python(staged))
                    await self.prepare_environment(staged)
                    if staged.environment_problem:
                        raise ContractError("invalid_module", staged.environment_problem)
                if not skip_contract_gen:
                    await module_lifecycle.run_contract_generator(
                        staged.python,
                        self.config.platform_root,
                        item.directory,
                        env=self._child_env(item),
                    )
                fresh = self.catalog.load(item.directory, item.source)
            except ContractError as exc:
                _mark_stopped_early_failed(exc.message)
                raise
            except asyncio.CancelledError:
                _mark_stopped_early_failed(t("Reload was cancelled"))
                raise
            except BaseException as exc:
                _mark_stopped_early_failed(str(exc) or type(exc).__name__)
                raise
            if not stopped_early:
                await self.stop_module(module_id, "reload")
            self.catalog.modules[module_id] = fresh
            if fresh.enabled:
                await self.start_module(fresh)
            self.modules_changed()
            return self.module_state(fresh)

    def _child_env(self, item: catalog_module.Installed) -> dict:
        root = self.config.platform_root
        return {**os.environ, "PYTHONPATH": os.pathsep.join([str(root), str(root / "sdk"),
                                                             str(item.directory.parents[item.package.count(".")])])}

    async def inspect_source(self, source: str) -> dict:
        return await module_lifecycle.inspect_source(self, source)

    async def install(self, path: str | None = None, *, staging_token: str | None = None, source_kind: str = "local") -> dict:
        return await module_lifecycle.install_module(self, path=path, staging_token=staging_token, source_kind=source_kind)

    async def upgrade(
        self,
        path: str | None = None,
        *,
        staging_token: str | None = None,
        source_kind: str = "local",
        allow_downgrade: bool = False,
        expected_id: str | None = None,
    ) -> dict:
        return await module_lifecycle.upgrade_module(
            self,
            path=path,
            staging_token=staging_token,
            source_kind=source_kind,
            allow_downgrade=allow_downgrade,
            expected_id=expected_id,
        )

    def module_sources_list(self) -> list[dict]:
        return module_lifecycle.list_module_sources(self)

    async def check_module_updates(self, module_id: str | None = None, *, silent: bool = False) -> dict:
        return await module_lifecycle.check_module_updates(self, module_id=module_id, silent=silent)

    async def generate_contract(self, path: str) -> dict:
        return await module_lifecycle.generate_contract_for_dir(self, Path(path))

    def module_logs(self, module_id: str, *, tail: int = 200, max_chars: int = 12_000) -> dict:
        return module_lifecycle.read_module_logs(self, module_id, tail=tail, max_chars=max_chars)

    def trust_state(self) -> dict:
        return {"thirdPartyWarningAccepted": self.catalog.third_party_warning_accepted}

    def accept_third_party_warning(self) -> dict:
        self.catalog.accept_third_party_warning()
        return self.trust_state()

    async def uninstall(self, module_id: str) -> None:
        async with self._module_lock(module_id):
            if failed := self.catalog.skipped.get(module_id):
                if failed.source != "installed":
                    raise ContractError("permission_denied", t("{name} comes with TALYX and cannot be uninstalled", name=failed.name))
                await asyncio.to_thread(catalog_module.remove_code, failed.directory, failed.name)
                del self.catalog.skipped[module_id]
                await self.unpin_module(failed.directory.name)
                if failed.directory.name != module_id:
                    await self.unpin_module(module_id)
                self.modules_changed()
                return
            item = self.catalog.get(module_id)
            if item.source != "installed":
                raise ContractError("permission_denied", t("{module_id} comes with TALYX and cannot be uninstalled", module_id=module_id))
            dependents = self.catalog.dependents(module_id)
            if dependents:
                raise ContractError("conflict", t("{value} cannot work without {module_id}", value=', '.join(dependents), module_id=module_id))
            await self.stop_module(module_id, "uninstall")
            try:
                await asyncio.to_thread(self.catalog.uninstall, module_id)
            except BaseException:
                self.modules_changed()
                raise
            self.module_sources.remove(module_id)
            await self.unpin_module(module_id)
            self.modules_changed()

    async def module_changes(self):
        queue: asyncio.Queue = asyncio.Queue()
        self.change_listeners.add(queue)
        try:
            while True:
                await queue.get()
                yield self.catalog_version
        finally:
            self.change_listeners.discard(queue)

    def modules_changed(self) -> None:
        self.catalog_version += 1
        self.mcp.refresh_instructions()
        for queue in self.change_listeners:
            queue.put_nowait(None)
        for process in self.supervisor.processes.values():
            if process.endpoint is None:
                continue
            for point in process.contract.get("extensionPoints", {}):
                full = f"{process.module_id}.{point}"
                process.endpoint.deliver({"t": "extensions_changed", "point": full},
                                         wire.encode(self.catalog.implementations(full)))

    def process_changed(self, process: ModuleProcess) -> None:
        """A module's state or its activities changed."""
        for queue in self.activity_listeners:
            queue.put_nowait(None)
        if process.state in ("ready", "failed", "stopped"):
            self.catalog_version += 1
            for queue in self.change_listeners:
                queue.put_nowait(None)
        if process.state == "starting" and process.endpoint is None:
            self.tasks.module_gone(process.module_id)
        if process.endpoint is None:
            for owner, future in self.asked.values():
                if owner is process and not future.done():
                    future.set_exception(ContractError("provider_restarted", t("{module_id} disconnected", module_id=process.module_id),
                                                       execution="unknown", effects="may_have_occurred"))

    def module_frame(self, process: ModuleProcess, envelope: dict, body: bytes) -> None:
        """Frames only the platform reads: task progress and end, answers to what the platform asked."""
        if envelope["t"] == "activity_progress":
            for queue in self.activity_listeners:
                queue.put_nowait(None)
        elif envelope["t"] == "done":
            asker, future = self.asked.get(envelope.get("id"), (None, None))
            if asker is process and not future.done():
                if "err" in envelope:
                    future.set_exception(ContractError.from_dict(envelope["err"]))
                else:
                    future.set_result(wire.decode(body) if body else None)
        elif envelope["t"] == "task_progress":
            self.tasks.progress(process.module_id, envelope["task"], wire.decode(body))
        else:
            self.tasks.end(process.module_id, envelope["task"], wire.decode(body) if body else None, envelope.get("err"))

    def cancel_task(self, module_id: str, task_id: str) -> None:
        if module_id == "platform":
            self.platform.cancel_task(task_id)
            return
        process = self.supervisor.processes.get(module_id)
        if process is not None and process.endpoint is not None:
            process.endpoint.deliver({"t": "cancel", "id": task_id})

    # ── workspaces ───────────────────────────────────────────────────────

    def activities(self, workspace_id: str) -> list[dict]:
        return [{"module": process.module_id, **{key: value for key, value in activity.items() if key != "workspaceId"}}
                for process in self.supervisor.processes.values()
                for activity in process.activities.values() if activity["workspaceId"] == workspace_id]

    async def activity_changes(self):
        queue: asyncio.Queue = asyncio.Queue()
        self.activity_listeners.add(queue)
        try:
            while True:
                yield {}  # Read current activities on every subscription, including a reconnected window's.
                await queue.get()
                while not queue.empty():
                    queue.get_nowait()
        finally:
            self.activity_listeners.discard(queue)

    async def _ask_module(self, process: ModuleProcess, envelope: dict, seconds: float, body: bytes = b""):
        """Ask a running module to perform one declared hook or stop its work, and await its reply."""
        if process.endpoint is None:
            raise ContractError("unavailable", t("{module_id} is not running", module_id=process.module_id))
        request_id = f"s{secrets.token_hex(6)}"
        future = asyncio.get_running_loop().create_future()
        self.asked[request_id] = (process, future)
        process.endpoint.deliver({**envelope, "id": request_id}, body)
        try:
            return await asyncio.wait_for(future, seconds)
        finally:
            self.asked.pop(request_id, None)

    async def _stop_in(self, process: ModuleProcess, envelope: dict, what: str) -> None:
        """Have a module stop work (it answers once its tasks and process trees ended). One that does not confirm
        in time is restarted, its process tree ending with it: nothing asked to stop keeps running."""
        if process.endpoint is None:
            return
        try:
            await self._ask_module(process, envelope, STOP_SECONDS)
        except (TimeoutError, ContractError):
            log.error("%s did not stop %s in %.0f s; restarting it (a bug to fix)", process.module_id, what,
                      STOP_SECONDS)
            exited, job = process.process, process.job
            await process.restart()
            if exited is not None:
                await exited.wait()
            if job is not None:
                await job.ended()

    async def stop_activities(self, workspace_id: str, chosen: list[tuple[str, str]]) -> None:
        """Stop some of a workspace's activities, each ``(module, id)`` as activity.list gave it, by the module
        running it (two modules may number their activities alike)."""
        self.workspaces.require(workspace_id)
        owners: dict[str, list[str]] = {}
        for activity in self.activities(workspace_id):
            if (activity["module"], activity["id"]) in chosen:
                owners.setdefault(activity["module"], []).append(activity["id"])
        await asyncio.gather(*(self._stop_in(self.supervisor.processes[module], {"t": "stop_activities", "ids": chosen},
                                             f"work of workspace {workspace_id}")
                               for module, chosen in owners.items()))

    def _workspace_deleters(self) -> list[ModuleProcess]:
        owners = []
        for module_id, item in self.catalog.modules.items():
            if item.contract.get("deleteWorkspace"):
                process = self.supervisor.processes.get(module_id)
                if process is None or process.state != "ready":
                    raise ContractError("unavailable", t("Start {name} to delete this workspace.", name=item.manifest['name']),
                                        {"module": module_id})
                owners.append(process)
        return owners

    async def deletion_preview(self, workspace_id: str) -> list[str]:
        if workspace_id not in self.workspaces.opened:
            await self.workspaces.saved_of(workspace_id)
        items = []
        for process in self._workspace_deleters():
            items.extend(await self._ask_module(process, {"t": "delete_workspace", "ws": workspace_id,
                                                         "preview": True}, COPY_SECONDS))
        return [*items, *await self.workspaces.folder_preview(workspace_id)]

    async def _stop_workspace_work(self, workspace_id: str) -> None:
        owners = {self.supervisor.processes[a["module"]] for a in self.activities(workspace_id)}
        await asyncio.gather(*(self._stop_in(process, {"t": "stop_workspace", "ws": workspace_id},
                                             f"the work of workspace {workspace_id}") for process in owners))

    async def delete_workspace_contents(self, workspace_id: str) -> None:
        owners = self._workspace_deleters()
        await self._stop_workspace_work(workspace_id)
        for process in owners:
            await self._ask_module(process, {"t": "delete_workspace", "ws": workspace_id, "preview": False},
                                   COPY_SECONDS)
        await self.settings.delete_workspace(workspace_id)

    async def close_workspace(self, workspace_id: str) -> None:
        """Stop everything running for the workspace, then close it: nothing keeps running for a closed workspace."""
        record = self.workspaces.require(workspace_id)
        self.workspaces.closing.add(workspace_id)
        try:
            if record["snapshotId"] is None:
                await self.delete_workspace_contents(workspace_id)
                await self.workspaces.discard_folder(workspace_id)
            else:
                await self._stop_workspace_work(workspace_id)
        except BaseException:
            self.workspaces.closing.discard(workspace_id)
            raise
        await self.workspaces.closed(workspace_id)
        subscribers = {
            sub.origin for sub in self.router.subscriptions.values()
            if sub.capability == "platform.workspace.changes" and isinstance(sub.origin, ModuleEndpoint)
        }
        if subscribers:
            await asyncio.gather(*(endpoint.flush() for endpoint in subscribers), return_exceptions=True)

    async def copy_workspace(self, workspace_id: str, name: str | None) -> dict:
        """Copy a saved workspace, open or not: its settings, its folder and what each module keeps for it go to a new
        workspace, saved with the same layout under a new name. The copy is not opened."""
        source = await self.workspaces.saved_of(workspace_id)
        for module_id in sorted(panel_modules(source["workspace"])):
            process = self.supervisor.processes.get(module_id)
            if process is None or process.state not in ("starting", "ready"):
                item = self.catalog.modules.get(module_id)
                name = item.manifest["name"] if item else module_id
                why = t("is not installed") if item is None else t("is turned off") if not item.enabled else \
                    t("could not start") if process is not None and process.state == "failed" else t("is not running")
                raise ContractError("unavailable", t("{name} {why}, so its panels' content cannot be copied with the workspace. Start {name}, then copy again.", name=name, why=why), {"module": module_id})
        return await finish_before_cancel(self._copy_contents(source, name))

    async def _copy_contents(self, source: dict, name: str | None) -> dict:
        workspace_id, copy_id = source["workspaceId"], uuid4().hex
        async with self.workspaces.reserve_copy(source, copy_id, name) as name:
            participants = [process for process in self.supervisor.processes.values()
                            if process.state in ("starting", "ready")]
            attempted = []
            try:
                await self.workspaces.copy_folder(workspace_id, copy_id, name)
                await self.settings.copy_workspace(workspace_id, copy_id)
                attempted = participants
                outcomes = await asyncio.gather(*(self._copy_in(process, workspace_id, copy_id)
                                                  for process in participants), return_exceptions=True)
                for outcome in outcomes:
                    if isinstance(outcome, BaseException):
                        raise outcome
                saved = await self.workspaces.save({"name": name, "workspace": source["workspace"],
                                                    "summary": source["summary"]}, copy_id)
                copy = {**saved, "name": name}
            except BaseException:
                try:
                    owners = [p for p in attempted if self.catalog.get(p.module_id).contract.get("deleteWorkspace")]
                    await asyncio.gather(*(self._ask_module(p, {"t": "delete_workspace", "ws": copy_id,
                                                                "preview": False}, COPY_SECONDS) for p in owners),
                                         return_exceptions=True)
                finally:
                    try:
                        await self.settings.delete_workspace(copy_id)
                    finally:
                        await self.workspaces.discard_folder(copy_id, rollback_copy=True)
                raise
        self.workspaces.publish({"kind": "copied", "workspaceId": copy_id, "sourceWorkspaceId": workspace_id})
        return copy

    async def _copy_in(self, process: ModuleProcess, source: str, copy: str) -> None:
        """A module copies what it keeps for the workspace; one still starting does so once it is ready."""
        try:
            await asyncio.wait_for(process.ready_event.wait(), COPY_SECONDS)
        except TimeoutError as exc:
            raise ContractError("unavailable", t("{module_id} is not running, so the workspace cannot be copied with its content", module_id=process.module_id)) from exc
        await self._ask_module(process, {"t": "copy_workspace", "from_ws": source, "ws": copy}, COPY_SECONDS)


    # ── the window ───────────────────────────────────────────────────────

    def register_shell(self, session: str) -> None:
        if session not in self.sessions:
            return
        if session in self.shell_sessions:
            self.shell_sessions.remove(session)
        self.shell_sessions.append(session)

    def unregister_shell(self, session: str) -> None:
        if session in self.shell_sessions:
            self.shell_sessions.remove(session)

    def live_shell_session(self) -> tuple[str, Endpoint] | None:
        for session in reversed(self.shell_sessions):
            endpoint = self.sessions.get(session)
            if endpoint is not None:
                return session, endpoint
        return None

    async def window_call(self, caller: dict, action: str, value, *, timeout: float = WINDOW_CALL_SECONDS) -> Any:
        """Run one of the window's own actions (panels, layout) in the window showing the caller's workspace."""
        workspace = caller.get("workspaceId")
        session = self.workspaces.window_of(workspace) if workspace else caller.get("session")
        endpoint = self.sessions.get(session) if session else None
        if endpoint is None:
            raise ContractError("ui_required", t("No window shows this workspace"))
        try:
            return await asyncio.wait_for(
                self.internal.call(caller, f"platform.{action}", value, endpoint=endpoint),
                timeout,
            )
        except TimeoutError as exc:
            raise ContractError("unavailable", t("The workspace window did not respond in time")) from exc

    async def focus_workspace(
        self,
        caller: dict,
        workspace_id: str,
        *,
        new_window: bool = False,
        timeout: float = FOCUS_WORKSPACE_SECONDS,
    ) -> dict:
        """Mount and bring an open workspace to the foreground via a live shell host window, then wait until its
        workspace frame registers via workspace.shown."""
        self.workspaces.require(workspace_id)
        shell = self.live_shell_session()
        if shell is None:
            raise ContractError("ui_required", t("No TALYX window is open"))
        _, endpoint = shell
        previous = self.workspaces.window_of(workspace_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        try:
            focus_result = await asyncio.wait_for(
                self.internal.call(
                    caller,
                    "platform.focus_workspace",
                    {"workspaceId": workspace_id, "newWindow": new_window},
                    endpoint=endpoint,
                ),
                timeout,
            )
        except TimeoutError as exc:
            raise ContractError("unavailable", t("The TALYX window did not respond in time")) from exc
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise ContractError("unavailable", t("Workspace window did not become ready in time"))
        detached = bool(focus_result.get("detached", True)) if isinstance(focus_result, dict) else True
        try:
            await self.workspaces.wait_shown(
                workspace_id,
                remaining,
                exclude_session=previous if (new_window and detached) else None,
            )
        except TimeoutError as exc:
            raise ContractError("unavailable", t("Workspace window did not become ready in time")) from exc
        return {"workspaceId": workspace_id, "hasWindow": True}

    async def open_workspace(self, caller: dict, args: dict, *, show: bool = True) -> dict:
        record = await self.workspaces.open(args)
        if show and self.live_shell_session() is not None:
            await self.focus_workspace(caller, record["workspaceId"], new_window=False)
            record = self.workspaces.open_record(record["workspaceId"])
        return record

    async def rename_workspace(self, caller: dict, args: dict) -> dict:
        clean_name = args["name"].strip()
        if not clean_name:
            raise ContractError("invalid_input", t("Workspace name cannot be empty"))
        snapshot_id = args.get("snapshotId")
        workspace_id = args.get("workspaceId")
        expected_revision = args.get("expectedRevision")
        if snapshot_id is not None:
            return await self.workspaces.rename_saved(
                snapshot_id,
                clean_name,
                expected_revision,
                workspace_id=workspace_id,
            )
        target_ws = workspace_id or caller.get("workspaceId")
        if not target_ws:
            raise ContractError("invalid_input", t("Specify a workspaceId or snapshotId to rename"))
        saved_snap = await self.workspaces.snapshot_id_of(target_ws)
        if saved_snap is not None:
            return await self.workspaces.rename_saved(
                saved_snap,
                clean_name,
                expected_revision,
                workspace_id=target_ws,
            )
        self.workspaces.require(target_ws)
        if expected_revision is not None:
            raise ContractError("conflict", t("This workspace has not been saved yet"))
        if self.workspaces.window_of(target_ws) is not None:
            await self.window_call({**caller, "workspaceId": target_ws}, "rename_workspace", {"name": clean_name})
        return await self.workspaces.rename_open(target_ws, clean_name)

    async def save_current_workspace(self, caller: dict, args: dict) -> dict:
        return await self.window_call(caller, "save_workspace", args, timeout=WINDOW_SAVE_SECONDS)

    async def capture_panel(self, caller: dict, args: dict) -> dict:
        if args.get("activate"):
            workspace_id = caller.get("workspaceId")
            if workspace_id and self.live_shell_session() is not None:
                await self.focus_workspace(caller, workspace_id, new_window=False)
        return await self.window_call(caller, "capture_panel", args)

    # ── data kept for modules ────────────────────────────────────────────

    def directories(self, module_id: str) -> dict:
        data = self.config.data_dir / "modules" / module_id
        user = self.config.user_dir / "module-files" / module_id
        data.mkdir(parents=True, exist_ok=True)
        user.mkdir(parents=True, exist_ok=True)
        environments = self.config.data_dir / "python-environments"
        environments.mkdir(parents=True, exist_ok=True)
        return {"dataDir": str(data), "userDir": str(user), "environmentsDir": str(environments),
                "modulesDir": str(self.catalog.installed_root)}

    async def secret(self, caller: dict, key: str) -> str | None:
        return await asyncio.to_thread(self.secrets.read, self.module_backend(caller), key)

    async def set_secret(self, caller: dict, key: str, value: str | None) -> None:
        """Keys are entered by the user in the module's own page, which hands them to its backend."""
        await asyncio.to_thread(self.secrets.write, self.module_backend(caller), key, value)

    async def secret_configured(self, caller: dict, key: str) -> bool:
        return await asyncio.to_thread(self.secrets.read, self.module_backend(caller), key) is not None


    def _navigation(self, module_id: str, caller: dict, navigation: dict | None) -> None:
        if navigation is not None and (not navigation["panel"].startswith(module_id + ".")
                                       or navigation["workspaceId"] != caller.get("workspaceId")):
            raise ContractError("permission_denied", t("A notification leads to the sender's own panel in its workspace"))

    async def send_notification(self, caller: dict, value: dict) -> dict:
        module_id = self.calling_module(caller)
        self._navigation(module_id, caller, value.get("navigation"))
        return await self.notifications.send(module_id, value)

    def module_display_name(self, module_id: str) -> str:
        if module_id == "platform":
            return "TALYX"
        item = self.catalog.modules.get(module_id)
        return item.manifest["name"] if item is not None else module_id

    def should_show_in_app_banner(self, workspace_id: str | None, module_id: str) -> bool:
        scope = workspace_id if (workspace_id and workspace_id != GLOBAL and self.workspaces.knows(workspace_id)) else GLOBAL
        master = self.settings.read("platform", scope, ["inAppNotifications"])["values"]["inAppNotifications"]["value"]
        if not master:
            return False
        global_modules = self.settings.read("platform", GLOBAL, ["inAppModules"])["values"]["inAppModules"]["value"]
        effective = dict(global_modules) if isinstance(global_modules, dict) else {}
        if scope != GLOBAL:
            ws_entry = self.settings.read("platform", scope, ["inAppModules"])["values"]["inAppModules"]
            if ws_entry["source"] == "workspace" and isinstance(ws_entry["value"], dict):
                effective.update(ws_entry["value"])
        return bool(effective.get(module_id, True))

    def _emit_toast_click(self, event: dict[str, Any]) -> None:
        for queue in list(self.click_listeners):
            queue.put_nowait(event)

    async def toast(self, caller: dict, value: dict) -> None:
        module_id = self.calling_module(caller)
        navigation = value.get("navigation")
        self._navigation(module_id, caller, navigation)
        workspace_id = caller.get("workspaceId") or (navigation["workspaceId"] if navigation else None)
        banner_delivered = False
        if self.banner_listeners and self.should_show_in_app_banner(workspace_id, module_id):
            banner = {
                "id": secrets.token_hex(8),
                "module": module_id,
                "moduleName": self.module_display_name(module_id),
                "workspaceId": workspace_id,
                "title": value["title"],
                "message": value["message"],
                "createdAt": datetime.now(UTC).isoformat(),
                "navigation": navigation,
            }
            for queue in list(self.banner_listeners):
                queue.put_nowait(banner)
            banner_delivered = True
        try:
            await self.toasts.show(
                value["title"],
                value["message"],
                navigation=navigation,
                silent=bool(value.get("silent", False)),
            )
        except ContractError as exc:
            if banner_delivered:
                log.warning("Desktop toast unavailable (%s); delivered via in-app banner", exc.message)
                return
            raise

    async def toast_clicks(self):
        queue: asyncio.Queue = asyncio.Queue()
        self.click_listeners.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self.click_listeners.discard(queue)

    async def banner_events(self):
        queue: asyncio.Queue = asyncio.Queue()
        self.banner_listeners.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self.banner_listeners.discard(queue)

__all__ = ["GLOBAL", "Host", "HostConfig"]
