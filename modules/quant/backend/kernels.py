"""Notebook kernels: one Python 3.13 ipykernel per workspace and notebook, shared by every panel.

Design invariants (design.md 一.4, 六.3; contracts.md #19/#20):
- Single Python 3.13 environment: uses host ``.venv`` by default, or the isolated ``ctx.environments``
  overlay when extra packages are installed (dual-kernel switching and deep-env selector removed).
- Zero ``ipywidgets`` comm capture/forwarding (Plotly, matplotlib, HTML tables, Markdown, JSON,
  plain text, and interactive stdin preserved).
- Per-run private staging directory ``<dataDir>/run-staging/<run_id>/`` injected into the kernel
  via ``TALYX_RUN_STAGING_DIR`` and removed when the kernel stops or restarts.
- Clean workspace teardown via ``close_workspace(workspace_id)`` within <= 5 s.
"""
from __future__ import annotations

import asyncio
import contextlib
import shutil
import time
from pathlib import Path
from queue import Empty
from typing import Any
from uuid import uuid4

from jupyter_client import write_connection_file
from jupyter_client.asynchronous.client import AsyncKernelClient
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import research_process
from .materials import plain
from .notebook_kernel_protocol import (
    PANEL_QUEUE,
    PREVIEW,
    PROCESS_FREE,
    READY_SECONDS,
    STATES,
    InterruptEvent,
    Panel,
    data_output,
    display_id,
    error_output,
    parse_table_reply,
    parse_variables_reply,
    start_accepts_activity_kwargs,
    stream_output,
)
from .project_paths import MODULE
from .runtime import current_task_activity

LAUNCH = MODULE / "native" / "kernel_launch.py"

__all__ = [
    "InterruptEvent",
    "KernelSession",
    "Kernels",
    "LAUNCH",
    "PANEL_QUEUE",
    "PREVIEW",
    "PROCESS_FREE",
    "Panel",
    "READY_SECONDS",
    "STATES",
    "data_output",
    "display_id",
    "error_output",
    "stream_output",
]


class KernelSession:
    workspace_id: str | None = None
    _work_activity: Any = None
    _work_done: asyncio.Event | None = None

    def __init__(self, manager: Any, workspace_id: str, record: dict[str, Any]) -> None:
        self.manager = manager
        self.workspace_id = workspace_id
        self.object_id = record["id"]
        self.name = record["name"]
        self.directory = Path(record["directory"])
        self.record = record
        self.panels: dict[str, Panel] = {}
        self.cells: dict[str, dict[str, Any]] = {}
        self.execution = asyncio.Lock()
        self.children: set[asyncio.Task[Any]] = set()
        self.state = "preparing"
        self.message: str | None = None
        self.since = int(time.time() * 1000)
        self.epoch: str | None = None
        self.environment: dict[str, Any] | None = None
        self.client: AsyncKernelClient | None = None
        self.event: InterruptEvent | None = None
        self.ready = asyncio.Event()
        self.failed: ContractError | None = None
        self.task: asyncio.Task[Any] | None = None
        self._init_channel_state()

    def _init_channel_state(self) -> None:
        self.token_id: str | None = None
        self.requests: dict[str, tuple[str, Any]] = {}
        self.inputs: dict[str, dict[str, Any]] = {}
        self.variables: list[dict[str, Any]] = []
        self.loaded: list[dict[str, Any]] = []
        self.variable_queries: set[str] = set()
        self.table_queries: dict[str, tuple[Any, str]] = {}
        self.memory: int | None = None
        self.started_at: int | None = None
        self.lease: Any = None
        self.preparation: str | None = None
        self.ml_extras_packages: set[str] = set()
        self.staging_dir: Path | None = None
        self.stopping = False
        self.restarting = False
        self._work_activity = None
        self._work_done = None

    # ── views ─────────────────────────────────────────────────────────────────

    def view(self):
        running = [
            {"cell": item["cell"], "msgId": msg_id, "executionId": msg_id, "taskId": item["taskId"],
             "startedAt": item["startedAt"], "preview": item["preview"]}
            for msg_id, item in self.cells.items()
        ]
        return {
            "objectId": self.object_id,
            "sessionId": self.epoch,
            "state": self.state,
            "message": self.message,
            "busy": bool(running),
            "running": running,
            "panels": len(self.panels),
            "environment": self.environment,
            "since": self.since,
        }

    def broadcast(self, message):
        if "msgId" in message and message["msgId"] in self.cells and self.cells[message["msgId"]].get("waiter") is not None:
            item = self.cells[message["msgId"]]
            message = {**message, "sessionId": self.epoch, "savedByAction": True,
                       "panelId": item["panelId"], "version": item["version"]}
        for panel in list(self.panels.values()):
            try:
                panel.queue.put_nowait(message)
            except asyncio.QueueFull:
                panel.dropped = True
                self.panels.pop(panel.id, None)
                while not panel.queue.empty():
                    panel.queue.get_nowait()
                panel.queue.put_nowait(None)

    def send(self, panel_id, message):
        if panel_id in self.panels:
            self.panels[panel_id].queue.put_nowait(message)

    def _start_work_activity(self) -> None:
        if self._work_activity is not None or not self.workspace_id:
            return
        if current_task_activity() is not None:
            return
        ctx = getattr(getattr(self, "manager", None), "ctx", None)
        sdk = getattr(ctx, "sdk", None)
        if sdk is None or not hasattr(sdk, "activity"):
            return
        activity = sdk.activity(
            self.workspace_id,
            t("Quant work"),
            open_target={"module": "quant", "panelType": "workspace", "objectId": "object:" + self.object_id},
        )
        done = asyncio.Event()
        self._work_activity = activity
        self._work_done = done

        async def _guard_execution() -> None:
            await done.wait()

        def _on_guard_done(task: asyncio.Task) -> None:
            if task.cancelled() and self.event is not None and self.state == "busy":
                self.event.set()

        guard = asyncio.create_task(_guard_execution())
        guard.add_done_callback(_on_guard_done)
        activity.add_task(guard)

    def _finish_work_activity(self) -> None:
        activity, self._work_activity = self._work_activity, None
        done, self._work_done = self._work_done, None
        if done is not None:
            done.set()
        if activity is not None:
            activity.finish()

    def set_state(self, state, message=None):
        if state != self.state:
            self.since = int(time.time() * 1000)
            if state in {"restarting", "stopped", "dead"}:
                self.reset_snapshot()
        self.state, self.message = state, message
        if state == "busy":
            self._start_work_activity()
        else:
            self._finish_work_activity()
        self.broadcast({"type": "state", **self.view()})

    def attach(self, panel_id):
        panel = Panel(panel_id)
        self.panels[panel_id] = panel
        self.broadcast({"type": "state", **self.view()})
        if self.variables:
            panel.queue.put_nowait(self.variables_message())
        for cell_id, pending in self.inputs.items():
            panel.queue.put_nowait({"type": "input_request", "cellId": cell_id, "prompt": pending["prompt"], "password": pending["password"]})
        return panel

    def detach(self, panel_id):
        self.panels.pop(panel_id, None)
        if not self.panels and self.state == "stopped":
            self.manager.sessions.pop((self.workspace_id, self.object_id), None)
        self.broadcast({"type": "state", **self.view()})

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def start(self):
        """Run the kernel's lifecycle in the workspace background; restarting begins a fresh process."""
        self.failed, self.stopping = None, False
        self.ready = asyncio.Event()
        self.epoch = uuid4().hex
        ml_extras = getattr(self.manager, "ml_extras", None)
        self.ml_extras_packages = set(ml_extras.installed_package_ids()) if ml_extras is not None else set()
        self.set_state("preparing")
        ctx = self.manager.ctx
        coro = self.run()
        try:
            if start_accepts_activity_kwargs(ctx.start):
                self.task = ctx.start(coro, workspace=self.workspace_id, report_activity=False)
            else:
                self.task = ctx.start(coro)
        except BaseException:
            coro.close()
            raise

    async def run(self):
        try:
            while True:
                self.restarting = False
                await self.launch()
                await self.serve()
                if not self.restarting:
                    break
                self.epoch = uuid4().hex
                ml_extras = getattr(self.manager, "ml_extras", None)
                self.ml_extras_packages = set(ml_extras.installed_package_ids()) if ml_extras is not None else set()
                self.set_state("restarting")
        except asyncio.CancelledError:
            if not self.restarting:
                self.set_state("stopped")
            raise
        except ContractError as error:
            self.failed = error
            self.set_state("dead", error.message)
        except (OSError, RuntimeError, ValueError) as error:
            self.failed = ContractError("unavailable", str(error))
            self.set_state("dead", str(error))
        finally:
            if not self.restarting:
                self.ready.set()
            await self.close_process()
            await self.release_environment()

    async def launch(self):
        ctx = self.manager.ctx
        self.set_state("preparing")

        environment = self.manager.packages.active_environment()
        ml_extras = getattr(self.manager, "ml_extras", None)
        extras_paths = ml_extras.installed_site_packages() if ml_extras is not None else []
        extras_packages = ml_extras.installed_package_ids() if ml_extras is not None else []
        self.ml_extras_packages = set(extras_packages)
        prep_id = environment.get("preparationId")
        self.environment = {
            "mode": environment.get("mode", "host"),
            "preparationId": prep_id,
            "lockDigest": environment.get("lockDigest"),
            "pythonVersion": environment["pythonVersion"],
            "interpreterPath": environment["interpreterPath"],
            "environmentPath": environment.get("environmentPath"),
            "mlExtrasPackages": list(extras_packages),
        }
        epoch = self.epoch or uuid4().hex
        self.epoch = epoch
        if prep_id is not None:
            ctx.environments.hold(prep_id, "qkernel:" + epoch)
            self.preparation = prep_id
        else:
            self.preparation = None

        self.set_state("starting")
        directory = self.manager.root / epoch
        directory.mkdir(parents=True, exist_ok=True)
        connection, _ = write_connection_file(
            str(directory / "kernel.json"),
            ip="127.0.0.1",
            key=uuid4().hex.encode("ascii"),
        )
        self.event = InterruptEvent()
        support = research_process.write_support(directory)
        env = research_process.environment(ml_extras_paths=extras_paths)
        for name in PROCESS_FREE:
            env.pop(name, None)
        env.update(IPYTHONDIR=str(self.manager.root / "ipython"), MATPLOTLIBRC=str(MODULE / "native" / "notebook.matplotlibrc"))
        argv = [
            environment["interpreterPath"],
            "-B",
            str(LAUNCH),
            "-f",
            connection,
        ]
        if self.event.name:
            argv.extend(["--interrupt-event", self.event.name])
        argv.extend([
            "--path",
            str(support),
            "--path",
            str(MODULE),
            "--path",
            str(self.directory),
            "--path",
            str(self.manager.common.root),
        ])
        launch = {
            "submission_key": "qkernel-" + epoch,
            "argv": argv,
            "cwd": str(self.directory),
            "env": env,
            "stdout_path": str(directory / "stdout.log"),
            "stderr_path": str(directory / "stderr.log"),
            "staging": True,
            "channel": {"directory": str(directory / "channel"), "context": {"objectId": self.object_id, "kind": "notebook"}},
            "activity": "notebook:" + self.object_id,
        }
        launching = asyncio.create_task(ctx.processes.start(launch))
        try:
            self.lease = plain(await asyncio.shield(launching))
        except asyncio.CancelledError:
            self.lease = plain(await launching)
            raise

        proc_entry = ctx.processes.running[self.lease]
        self.event.attach_pid(proc_entry.process.pid)
        run_id = proc_entry.run["runId"]
        self.token_id = run_id
        self.staging_dir = ctx.data_dir / "run-staging" / run_id
        self.client = AsyncKernelClient(connection_file=connection)
        self.client.load_connection_file()
        self.client.start_channels(shell=True, iopub=True, stdin=True, hb=False, control=False)
        try:
            async with asyncio.timeout(READY_SECONDS):
                waiting = asyncio.create_task(self.wait_ready())
                exited = asyncio.create_task(self.exit(self.lease))
                try:
                    done, _ = await asyncio.wait({waiting, exited}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in (waiting, exited):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(waiting, exited, return_exceptions=True)
                if exited in done:
                    raise ContractError("unavailable", t("The kernel stopped while it was starting."), {"stderr": self.stderr_tail(directory)})
                waiting.result()
        except TimeoutError as error:
            raise ContractError("unavailable", t("The kernel did not answer within three minutes."), {"stderr": self.stderr_tail(directory)}) from error

        self.ready.set()
        self.set_state("idle")

    async def wait_ready(self) -> None:
        """Ask until the kernel answers, then drain startup iopub chatter."""
        client = self.client
        if client is None:
            raise ContractError("kernel_dead", t("The kernel is not running. Restart it to continue."))
        while True:
            client.kernel_info()
            try:
                message = await client.get_shell_msg(timeout=1)
            except Empty:
                continue
            if message["msg_type"] == "kernel_info_reply":
                break
        with contextlib.suppress(Empty):
            while True:
                await client.get_iopub_msg(timeout=0.3)

    @staticmethod
    def stderr_tail(directory):
        log = Path(directory) / "stderr.log"
        return log.read_text(encoding="utf-8", errors="replace")[-3000:] if log.is_file() else ""

    async def exit(self, lease):
        """Return when the kernel's process has ended (shielding shared ``proc.done`` from watcher cancellation)."""
        processes = self.manager.ctx.processes
        running_map = getattr(processes, "running", None)
        if isinstance(running_map, dict):
            proc = running_map.get(lease)
            if proc is None:
                return
            await asyncio.shield(proc.done)
            return
        if hasattr(processes, "status"):
            while True:
                try:
                    if not plain(await processes.status(lease))["running"]:
                        return
                except ContractError as error:
                    if error.code != "target_gone":
                        raise
                    return
                await asyncio.sleep(0.2)

    async def serve(self):
        """Relay kernel messages until the process exits, interrupting any in-flight cells."""
        pumps = [asyncio.create_task(self.iopub()), asyncio.create_task(self.shell()), asyncio.create_task(self.stdin())]
        exited = asyncio.create_task(self.exit(self.lease))
        try:
            done, _ = await asyncio.wait({exited, *pumps}, return_when=asyncio.FIRST_COMPLETED)
            if exited not in done:
                for task in done:
                    task.result()
                raise ContractError("unavailable", t("The connection to the kernel closed."))
            exited.result()
        finally:
            all_tasks: list[asyncio.Task[Any]] = [*pumps, exited]
            for task in all_tasks:
                task.cancel()
            await asyncio.gather(*all_tasks, return_exceptions=True)
            await self.close_process()
            await self.release_environment()
            for msg_id in list(self.cells):
                self.finish(msg_id, "interrupted", None, ended=True)
            self.close_inputs()
            if not (self.stopping or self.restarting):
                self.set_state("dead", t("The kernel stopped unexpectedly. Restart it to continue. Variables are lost."))

    async def cancel_children(self):
        tasks = list(self.children)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def close_process(self):
        self._finish_work_activity()
        self.token_id = None
        await self.cancel_children()
        for target, _ in self.table_queries.values():
            if isinstance(target, asyncio.Future) and not target.done():
                target.set_exception(ContractError("unavailable", t("The notebook kernel stopped during the variable read.")))
        self.table_queries.clear()
        self.requests.clear()
        if self.client is not None:
            self.client.stop_channels()
            self.client = None
        if self.lease is not None:
            lease, self.lease = self.lease, None
            with contextlib.suppress(ContractError):
                await self.manager.ctx.processes.cancel(lease)
        if self.event is not None:
            self.event.close()
            self.event = None
        if self.staging_dir is not None:
            staging, self.staging_dir = self.staging_dir, None
            if staging.exists():
                shutil.rmtree(staging)
        self.ml_extras_packages = set()

    async def release_environment(self) -> None:
        if self.preparation is not None:
            self.manager.ctx.environments.release(self.preparation, "qkernel:" + (self.epoch or ""))
            self.preparation = None

    # ── messages from the kernel ──────────────────────────────────────────────

    async def iopub(self) -> None:
        while self.client is not None:
            try:
                message = await self.client.get_iopub_msg(timeout=0.5)
            except Empty:
                continue
            self.heard(message)

    def heard(self, message):
        """Handle one message from the kernel's iopub channel (ipywidgets comms are ignored)."""
        parent = message["parent_header"]["msg_id"] if message.get("parent_header") else None
        kind = message["msg_type"]
        content = message["content"]
        if kind in {"comm_open", "comm_msg", "comm_close"}:
            return
        if not isinstance(parent, str):
            return
        cell = self.cells.get(parent)
        if cell is None:
            return
        number = cell["cell"]
        if kind == "status":
            if content["execution_state"] == "idle":
                cell["idle"] = True
                self.settle(parent)
        elif kind == "execute_input":
            cell["started"] = True
            if cell["interruptRequested"] and self.event is not None:
                self.event.set()
            self.broadcast({"type": "input", "cell": number, "msgId": parent, "executionCount": content["execution_count"]})
        elif kind == "stream":
            self.output(parent, stream_output(content))
        elif kind in {"display_data", "execute_result"}:
            self.output(parent, data_output(kind, content), display_id(content))
        elif kind == "update_display_data":
            key = content["transient"]["display_id"]
            output = data_output("display_data", content)
            for index in cell.get("displayIds", {}).get(key, []):
                cell["outputs"][index] = output
            self.broadcast({"type": "output_update", "cell": number, "msgId": parent, "displayId": key, "output": output})
        elif kind == "error":
            self.output(parent, error_output(content))
        elif kind == "clear_output":
            cell["clearPending"] = content["wait"]
            if not cell["clearPending"]:
                cell["outputs"].clear()
                cell.pop("displayIds", None)
            self.broadcast({"type": "clear_output", "cell": number, "msgId": parent, "wait": content["wait"]})

    async def stdin(self) -> None:
        """Relay ``input()`` prompts to panels; first panel reply wins."""
        while self.client is not None:
            client = self.client
            try:
                if getattr(client, "stdin_channel", None) is not None:
                    message = await client.get_stdin_msg(timeout=0.5)
                else:
                    message = await client.get_stdin_msg()
            except Empty:
                continue
            if message["msg_type"] != "input_request":
                continue
            parent = message["parent_header"]["msg_id"] if message.get("parent_header") else None
            if not isinstance(parent, str):
                continue
            cell = self.cells.get(parent)
            if cell is None:
                continue
            content = message["content"]
            self.inputs[cell["cell"]] = {"msgId": parent, "prompt": content["prompt"], "password": bool(content["password"])}
            self.broadcast({"type": "input_request", "cellId": cell["cell"], "prompt": content["prompt"], "password": bool(content["password"])})

    def input_reply(self, cell_id, value):
        """Deliver the first panel's stdin reply back to the kernel."""
        pending = self.inputs.pop(cell_id, None)
        if pending is None or self.client is None:
            return False
        self.client.input(value)
        text = pending["prompt"] + ("········" if pending["password"] else value)
        cell = self.cells.get(pending["msgId"])
        if cell is not None:
            self.output(pending["msgId"], {"output_type": "stream", "name": "stdin", "text": text + "\n"})
        self.broadcast({"type": "input_done", "cellId": cell_id, "text": text})
        return True

    def close_inputs(self, cell_id=None):
        """Dismiss open stdin prompts on interrupt, restart, or completion."""
        for key in [cell_id] if cell_id is not None else list(self.inputs):
            if self.inputs.pop(key, None) is not None:
                self.broadcast({"type": "input_done", "cellId": key, "text": ""})

    def output(self, msg_id, output, display_id=None):
        cell = self.cells[msg_id]
        if cell.pop("clearPending", False):
            cell["outputs"].clear()
            cell.pop("displayIds", None)
        if display_id is not None:
            cell.setdefault("displayIds", {}).setdefault(display_id, []).append(len(cell["outputs"]))
        cell["outputs"].append(output)
        self.broadcast({"type": "output", "cell": cell["cell"], "msgId": msg_id, "output": output, **({"displayId": display_id} if display_id else {})})

    async def shell(self) -> None:
        while self.client is not None:
            try:
                # Bounded poll recovers from Windows Proactor/Tornado edge-triggered ZMQ_FD lost wakeups
                # when a concurrent send on the shell DEALER socket drains the mailbox while POLLIN is set.
                message = await self.client.get_shell_msg(timeout=0.25)
            except Empty:
                continue
            parent, kind, content = message["parent_header"]["msg_id"], message["msg_type"], message["content"]
            if kind == "execute_reply" and parent in self.cells:
                self.cells[parent].update(replied=True, status=content["status"], executionCount=content["execution_count"])
                self.settle(parent)
            elif kind == "execute_reply" and parent in self.table_queries:
                self.read_table(parent, content)
            elif kind == "execute_reply" and parent in self.variable_queries:
                self.variable_queries.discard(parent)
                self.read_variables(content)
            elif kind in {"complete_reply", "inspect_reply"} and parent in self.requests:
                panel, request = self.requests.pop(parent)
                self.send(panel, {"type": kind, "id": request, **content})

    def ask_variables(self):
        if self.client is None or self.restarting or self.state == "dead":
            return
        self.variable_queries.add(
            self.client.execute("", silent=True, store_history=False, allow_stdin=False, user_expressions={"v": "__talyx_vars__()"})
        )

    def read_variables(self, content: dict[str, Any]) -> None:
        found = parse_variables_reply(content)
        if found is None:
            return
        self.variables, self.loaded = found["variables"], found["loaded"]
        self.memory, self.started_at = found.get("memory"), found.get("startedAt")
        self.broadcast(self.variables_message())

    def reset_snapshot(self):
        self.variables, self.loaded, self.memory, self.started_at = [], [], None, None
        self.variable_queries.clear()
        self.broadcast(self.variables_message())

    def variables_message(self):
        return {"type": "variables", "sessionId": self.epoch, "variables": self.variables,
                "loaded": self.loaded, "memory": self.memory, "startedAt": self.started_at}

    def ask_table(self, panel, name, offset=0, limit=500):
        if self.client is None:
            return None
        msg_id = self.client.execute(
            "",
            silent=True,
            store_history=False,
            allow_stdin=False,
            user_expressions={"v": f"__talyx_table__({name!r}, {offset!r}, {limit!r})"},
        )
        self.table_queries[msg_id] = (panel, name)
        return msg_id

    async def variable_table(self, name, offset, limit):
        await self.running_client()
        result = asyncio.get_running_loop().create_future()
        msg_id = self.ask_table(result, name, offset, limit)
        try:
            return await result
        finally:
            if msg_id is not None:
                self.table_queries.pop(msg_id, None)

    def read_table(self, msg_id: str, content: dict[str, Any]) -> None:
        panel, name = self.table_queries.pop(msg_id)
        table = parse_table_reply(content)
        if isinstance(panel, asyncio.Future):
            if not panel.done():
                panel.set_result(table)
        else:
            self.send(panel, {"type": "variable_table", "name": name, "table": table})

    def settle(self, msg_id):
        cell = self.cells[msg_id]
        if cell["replied"] and cell["idle"]:
            self.finish(msg_id, cell["status"], cell["executionCount"])

    def finish(self, msg_id, status, execution_count, ended=False):
        cell = self.cells[msg_id]
        self.close_inputs(cell["cell"])
        if not cell["managed"]:
            self.broadcast({"type": "reply", "cell": cell["cell"], "msgId": msg_id, "status": status, "executionCount": execution_count})
        del self.cells[msg_id]
        if not cell["managed"] and not ended and not self.cells and self.state == "busy":
            self.set_state("idle")
        if not ended:
            self.ask_variables()
        if cell["waiter"] is not None and not cell["waiter"].done():
            cell["waiter"].set_result({"status": status, "executionCount": execution_count, "outputs": cell["outputs"]})

    def settle_managed(self, epoch, msg_id):
        """Release 'busy' when a managed run_cell exits early, fails, or is double-cancelled."""
        if epoch != self.epoch or self.stopping or self.restarting:
            return
        cell = self.cells.get(msg_id)
        if cell is not None:
            cell["managed"] = False
            return
        if not self.cells and self.state == "busy":
            self.set_state("idle")

    # ── panel / action operations ─────────────────────────────────────────────

    async def running_client(self):
        await self.ready.wait()
        if self.failed is not None:
            raise self.failed
        if self.client is None or self.state in {"dead", "stopped"}:
            raise ContractError("kernel_dead", t("The kernel is not running. Restart it to continue."), {"state": self.state})
        return self.client

    async def execute_managed(
        self,
        cell_id: str,
        code: str,
        *,
        allow_stdin: bool = False,
        task_id: str | None = None,
        panel_id: str | None = None,
        version: int,
    ) -> tuple[str, asyncio.Future[dict[str, Any]]]:
        """Execute a cell under managed baseline/save tracking and return ``(msg_id, waiter_future)``."""
        client = await self.running_client()
        msg_id = client.execute(code, allow_stdin=allow_stdin, stop_on_error=True)
        waiter: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.cells[msg_id] = {
            "cell": cell_id,
            "managed": True,
            "started": False,
            "interruptRequested": False,
            "taskId": task_id,
            "version": version,
            "panelId": panel_id,
            "startedAt": int(time.time() * 1000),
            "preview": code[:PREVIEW],
            "replied": False,
            "idle": False,
            "outputs": [],
            "waiter": waiter,
            "status": None,
            "executionCount": None,
        }
        self.broadcast({"type": "accepted", "cell": cell_id, "msgId": msg_id, "source": code})
        self.set_state("busy")
        return msg_id, waiter

    async def execute(self, cell_id, code, *, wait=False, allow_stdin=False, task_id=None, panel_id=None, version=None):
        if version is not None:
            return await self.execute_managed(
                cell_id, code, allow_stdin=allow_stdin, task_id=task_id, panel_id=panel_id, version=version
            )
        client = await self.running_client()
        msg_id = client.execute(code, allow_stdin=allow_stdin, stop_on_error=True)
        waiter = asyncio.get_running_loop().create_future() if wait else None
        self.cells[msg_id] = {
            "cell": cell_id,
            "managed": False,
            "started": False,
            "interruptRequested": False,
            "taskId": task_id,
            "version": None,
            "panelId": panel_id,
            "startedAt": int(time.time() * 1000),
            "preview": code[:PREVIEW],
            "replied": False,
            "idle": False,
            "outputs": [],
            "waiter": waiter,
            "status": None,
            "executionCount": None,
        }
        self.broadcast({"type": "accepted", "cell": cell_id, "msgId": msg_id, "source": code})
        self.set_state("busy")
        return waiter if wait else msg_id

    async def ask(self, panel, kind, request, code, cursor):
        client = await self.running_client()
        msg_id = client.complete(code, cursor) if kind == "complete" else client.inspect(code, cursor, detail_level=0)
        self.requests[msg_id] = (panel, request)

    def interrupt(self, epoch, execution_id):
        if (self.event is None or self.state != "busy" or epoch != self.epoch
                or execution_id not in self.cells or self.cells[execution_id]["replied"]
                or self.cells[execution_id]["idle"]):
            raise ContractError("conflict", t("This execution is no longer running."))
        cell = self.cells[execution_id]
        if not cell["interruptRequested"]:
            cell["interruptRequested"] = True
            if cell["started"]:
                self.event.set()
            self.close_inputs()
        return cell["waiter"]

    async def restart(self):
        if self.task is None or self.task.done():
            self.start()
            return
        if self.state in {"preparing", "starting", "restarting"}:
            self.restarting = True
            self.ready.clear()
            self.set_state("restarting")
            self.close_inputs()
            task = self.task
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.restarting = False
            self.start()
            return
        self.restarting = True
        self.ready.clear()
        self.set_state("restarting")
        self.close_inputs()
        with contextlib.suppress(ContractError):
            await self.manager.ctx.processes.cancel(self.lease)

    async def stop(self, *, keep_panels=False):
        self.stopping = True
        task = self.task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self.state != "stopped":
            self.set_state("stopped")
        if not keep_panels or not self.panels:
            self.manager.sessions.pop((self.workspace_id, self.object_id), None)


class Kernels:
    def __init__(self, ctx, records, common, packages, ml_extras=None):
        self.ctx, self.common, self.packages, self.ml_extras = ctx, common, packages, ml_extras
        self.root = records.root / "kernels"
        self.root.mkdir(parents=True, exist_ok=True)
        self.sessions: dict[tuple[str, str], KernelSession] = {}
        if packages is not None:
            packages.kernels = self

    @contextlib.contextmanager
    def child(self, call):
        """Track nested public tasks by the Host-issued kernel run token."""
        run = call.caller.run
        if not call.task_id or not run:
            yield
            return
        session = next((s for s in self.sessions.values() if s.token_id == run["id"]), None)
        if session is None:
            yield
            return
        task = asyncio.current_task()
        if task is None:
            yield
            return
        session.children.add(task)
        try:
            yield
        finally:
            session.children.discard(task)

    def key(self, object_id):
        return self.ctx.workspace(), object_id

    def find(self, object_id):
        return self.sessions.get(self.key(object_id))

    def session(self, object_id):
        session = self.find(object_id)
        if session is None:
            raise ContractError("not_found", t("This notebook has no kernel in this workspace. Open it in a panel to start one."))
        return session

    def ensure(self, record):
        """Return the notebook's Python 3.13 kernel in this workspace, starting it if needed."""
        workspace, object_id = self.key(record["id"])
        if workspace is None:
            raise ContractError("invalid_input", t("A notebook's kernel belongs to a workspace."))
        session = self.sessions.get((workspace, object_id))
        if session is None:
            session = self.sessions[(workspace, object_id)] = KernelSession(self, workspace, record)
            session.start()
        return session

    def status(self, object_id):
        session = self.find(object_id)
        if session is not None:
            return session.view()
        return {
            "objectId": object_id,
            "sessionId": None,
            "state": "stopped",
            "message": None,
            "busy": False,
            "running": [],
            "panels": 0,
            "environment": None,
        }

    def stale(self, lock_digest):
        """Kernels running an overlay older than ``lock_digest`` that need restart to pick up new packages."""
        return [
            {"objectId": item.object_id, "name": item.name, "workspaceId": item.workspace_id}
            for item in self.sessions.values()
            if item.state not in {"dead", "preparing", "stopped"}
            and item.environment is not None
            and item.environment.get("lockDigest") != lock_digest
        ]

    # ── workspace lifecycle ───────────────────────────────────────────────────

    def activities(self, workspace_id):
        return [
            {
                "id": "notebook:" + session.object_id,
                "kind": "calculation",
                "title": "Notebook kernel · " + session.name,
                "target": {"panel": "quant.workspace", "objectId": "object:" + session.object_id},
            }
            for (workspace, _), session in self.sessions.items()
            if workspace == workspace_id and (session.state == "busy" or bool(session.cells))
        ]

    async def stop_activity(self, workspace_id, activity_id, reason):
        session = self.sessions.get((workspace_id, activity_id.removeprefix("notebook:")))
        if session is not None:
            await session.stop()

    async def close_workspace(self, workspace_id: str) -> None:
        targets = [session for (workspace, _), session in list(self.sessions.items()) if workspace == workspace_id]
        await asyncio.gather(*(session.stop() for session in targets))

    async def close(self):
        for session in list(self.sessions.values()):
            await session.stop()
