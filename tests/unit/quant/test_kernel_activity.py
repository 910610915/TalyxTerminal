"""Regression tests ensuring idle Quant notebook kernels release 'Quant work' workspace activity."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from talyx_sdk.process import _TASK_ACTIVITY

from modules.quant.backend.kernels import Kernels, KernelSession
from modules.quant.backend.runtime import ACTIVITY, WORKSPACE, Quant


class _FakeActivity:
    def __init__(self, workspace_id: str, title: str, **details):
        self.workspace_id = workspace_id
        self.title = title
        self.details = details
        self.tasks: set[asyncio.Task] = set()
        self.jobs: list = []
        self.finished = False

    def add_task(self, task: asyncio.Task) -> asyncio.Task:
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def add_job(self, job) -> None:
        self.jobs.append(job)

    def finish(self, outcome: str | None = None) -> None:
        self.finished = True


class _FakeSdk:
    def __init__(self):
        self.created: list[_FakeActivity] = []

    def activity(self, workspace_id: str, title: str, **details) -> _FakeActivity:
        act = _FakeActivity(workspace_id, title, **details)
        self.created.append(act)
        return act


def test_idle_kernel_holds_no_activity_and_cell_execution_releases_activity_on_idle(tmp_path: Path):
    """Idle IPython kernel reports zero 'Quant work' activities; cell execution holds activity only while busy."""

    async def scenario():
        sdk = _FakeSdk()
        dirs = {
            "dataDir": str(tmp_path / "data"),
            "userDir": str(tmp_path / "user"),
            "environmentsDir": str(tmp_path / "envs"),
        }
        quant = Quant(sdk, dirs)  # type: ignore[arg-type]
        records = SimpleNamespace(root=tmp_path / "records")
        records.root.mkdir(parents=True, exist_ok=True)
        common = SimpleNamespace(root=tmp_path / "common")
        common.root.mkdir(parents=True, exist_ok=True)
        kernels = Kernels(quant, records, common, packages=None)

        nb_dir = tmp_path / "nb"
        nb_dir.mkdir(parents=True, exist_ok=True)
        record = {"id": "nb-1", "name": "Research NB", "directory": str(nb_dir)}

        # Simulate a persistent kernel lifecycle launched via KernelSession.start()
        session = KernelSession(kernels, "ws-1", record)
        kernels.sessions[("ws-1", "nb-1")] = session

        # Verify launching kernel from inside an active _TASK_ACTIVITY clears both ACTIVITY and _TASK_ACTIVITY
        outer_task_activity = _FakeActivity("ws-1", "quant.run_cell")
        observed_in_kernel_loop: dict[str, object] = {}
        keep_idle = asyncio.Event()

        async def fake_run():
            observed_in_kernel_loop["activity"] = ACTIVITY.get()
            observed_in_kernel_loop["task_activity"] = _TASK_ACTIVITY.get()
            observed_in_kernel_loop["workspace"] = WORKSPACE.get()
            session.set_state("starting")
            session.ready.set()
            session.set_state("idle")
            await keep_idle.wait()

        session.run = fake_run  # type: ignore[method-assign]

        tok_task = _TASK_ACTIVITY.set(outer_task_activity)
        tok_ws = WORKSPACE.set("ws-1")
        try:
            session.start()
            await asyncio.wait_for(session.ready.wait(), 2.0)
        finally:
            _TASK_ACTIVITY.reset(tok_task)
            WORKSPACE.reset(tok_ws)

        # 1. Idle kernel MUST NOT have created any "Quant work" activity
        assert observed_in_kernel_loop == {"activity": None, "task_activity": None, "workspace": "ws-1"}
        assert session.state == "idle"
        assert sdk.created == []
        assert kernels.activities("ws-1") == []

        # 2. Executing a cell (UI WebSocket path, no _TASK_ACTIVITY) creates "Quant work" while busy
        class _FakeClient:
            def execute(self, code, **_kwargs):
                return "msg-1"

        session.client = _FakeClient()
        await session.execute("cell-1", "1 + 1")
        assert session.state == "busy"
        assert len(sdk.created) == 1
        assert sdk.created[0].title == "Quant work"
        assert sdk.created[0].finished is False
        assert len(kernels.activities("ws-1")) == 1

        # 3. When cell finishes and kernel returns to idle, "Quant work" activity is immediately released
        session.cells["msg-1"]["replied"] = True
        session.cells["msg-1"]["status"] = "ok"
        session.cells["msg-1"]["executionCount"] = 1
        session.cells["msg-1"]["idle"] = True
        session.settle("msg-1")

        assert session.state == "idle"
        assert sdk.created[0].finished is True
        assert kernels.activities("ws-1") == []

        # 4. Managed cell execution (task=True action with _TASK_ACTIVITY set) does NOT create a duplicate activity
        tok_task2 = _TASK_ACTIVITY.set(outer_task_activity)
        try:
            await session.execute("cell-2", "2 + 2", wait=True, version="v1")
            assert session.state == "busy"
            assert len(sdk.created) == 1  # No duplicate "Quant work" created
            session.finish("msg-1", "ok", 2)
            session.settle_managed(session.epoch, "msg-1")
            assert session.state == "idle"
        finally:
            _TASK_ACTIVITY.reset(tok_task2)

        # 5. Cancelling the UI cell activity interrupts a busy cell
        interrupted = False

        class _FakeInterruptEvent:
            def set(self):
                nonlocal interrupted
                interrupted = True

            def close(self):
                pass

        session.event = _FakeInterruptEvent()
        await session.execute("cell-3", "while True: pass")
        assert len(sdk.created) == 2
        cell_act = sdk.created[1]
        assert cell_act.finished is False
        for task in list(cell_act.tasks):
            task.cancel()
        await asyncio.gather(*list(cell_act.tasks), return_exceptions=True)
        assert interrupted is True

        # Clean up background fake_run task
        keep_idle.set()
        await session.stop()
        assert cell_act.finished is True

    asyncio.run(scenario())
