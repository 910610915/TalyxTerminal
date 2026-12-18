"""Notebook file round-trip, pip refusal, AI text formatting, kernel socket, and panel lifecycles."""
from __future__ import annotations

import asyncio
import json
import random
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from talyx_sdk import ContractError

from modules.quant.backend.kernels import Kernels, KernelSession, Panel
from modules.quant.backend.notebook_file import (
    OUTPUT_LIMIT,
    TOO_LARGE,
    new_cell,
    parse,
    serialize,
)
from modules.quant.backend.notebook_routes import (
    RUN_WAIT_SECONDS,
    NotebookServices,
    blocked_install,
    mount_notebooks,
    text_of,
)
from modules.quant.backend.packages import jsonc, requested_names


def test_a_notebook_round_trips_with_cell_ids_outputs_and_metadata():
    model = {
        "cells": [
            {
                **new_cell("code", "print(1)\nx = 2"),
                "executionCount": 3,
                "outputs": [
                    {"output_type": "stream", "name": "stdout", "text": "1\n"},
                    {
                        "output_type": "display_data",
                        "data": {"text/plain": "a\nb", "image/png": "AAAA", "application/json": {"k": 1}},
                        "metadata": {},
                    },
                ],
            },
            new_cell("markdown", "# Title"),
        ],
        "metadata": {"talyx": {"note": 1}},
    }
    text = serialize(model)
    raw = json.loads(text)
    assert raw["nbformat"] == 4
    assert raw["metadata"]["kernelspec"] == {"display_name": "Python 3.13", "language": "python", "name": "python3"}
    assert raw["cells"][0]["source"] == ["print(1)\n", "x = 2"]
    assert raw["cells"][0]["outputs"][1]["data"]["text/plain"] == ["a\n", "b"]
    assert parse(text) == {**model, "metadata": {"talyx": {"note": 1}}}


def test_an_output_over_two_megabytes_is_replaced_by_one_line_and_the_rest_is_kept():
    big = {"output_type": "stream", "name": "stdout", "text": "x" * (OUTPUT_LIMIT + 1)}
    small = {"output_type": "stream", "name": "stdout", "text": "ok\n"}
    saved = parse(serialize({"cells": [{**new_cell(), "outputs": [big, small]}], "metadata": {}}))
    assert [output["text"] for output in saved["cells"][0]["outputs"]] == [TOO_LARGE, "ok\n"]


def test_a_file_that_is_not_a_notebook_or_a_model_that_is_malformed_is_refused():
    with pytest.raises(ContractError) as error:
        parse("{not json")
    assert error.value.code == "invalid_input"
    with pytest.raises(ContractError):
        parse(json.dumps({"nbformat": 3, "cells": [], "metadata": {}}))
    with pytest.raises(ContractError):
        serialize({"cells": [new_cell(), {**new_cell(), "id": "dup"}, {**new_cell(), "id": "dup"}], "metadata": {}})
    with pytest.raises(ContractError):
        serialize({"cells": [{"id": "a", "type": "code", "source": 1, "outputs": []}]})


def test_vs_code_settings_and_requirements_parsing():
    assert jsonc('{\n // note\n "a": "x//y", /* b */ "c": [1, 2,],\n}') == {"a": "x//y", "c": [1, 2]}
    assert requested_names("# a comment\n\nta>=0.11  # indicators\npandas-ta\n") == ["ta>=0.11", "pandas-ta"]


def test_pip_in_a_cell_is_blocked_and_pointed_at_the_package_flow():
    for code in ("%pip install ta", "x = 1\n!pip install ta", "  !python -m pip install ta", "%%pip install ta", "!uv pip install ta", "%conda install x"):
        assert "Packages page" in blocked_install(code)
    for code in ("import pip", "print('%pip')", "x = 1  # !pip", "pipeline = 2"):
        assert blocked_install(code) is None


def test_outputs_become_text_an_ai_can_read():
    assert text_of({"output_type": "stream", "name": "stdout", "text": "hi"}) == {"type": "stream", "name": "stdout", "text": "hi"}
    error = text_of({"output_type": "error", "ename": "ValueError", "evalue": "bad", "traceback": ["\x1b[31mline\x1b[0m"]})
    assert error["traceback"] == ["line"]
    image = text_of({"output_type": "display_data", "data": {"image/png": "AAAA"}, "metadata": {}})
    assert image == {"type": "display_data", "mimeTypes": ["image/png"]}


class FakeSession:
    def __init__(self):
        self.panels, self.calls, self.object_id = {}, [], "nb"
        self.state = "idle"

    def attach(self, panel_id):
        panel = self.panels[panel_id] = Panel(panel_id)
        panel.queue.put_nowait({"type": "state", "state": "idle"})
        return panel

    def detach(self, panel_id):
        self.panels.pop(panel_id, None)

    def send(self, panel_id, message):
        self.panels[panel_id].queue.put_nowait(message)

    def interrupt(self):
        self.calls.append(("interrupt",))

    async def restart(self):
        self.calls.append(("restart",))

    async def ask(self, panel, kind, request, code, cursor):
        self.calls.append((kind, request, code, cursor))
        self.send(panel, {"type": kind + "_reply", "id": request, "matches": ["read_csv"]})

    async def execute(self, cell, code, allow_stdin=False):
        self.calls.append(("execute", cell, code, allow_stdin))
        self.send(next(iter(self.panels)), {"type": "accepted", "cell": cell, "msgId": "m1"})


def test_the_kernel_socket_carries_the_panels_operations_and_reports_what_the_host_refuses(tmp_path):
    from fastapi import APIRouter, FastAPI
    from starlette.testclient import TestClient

    session = FakeSession()
    services = NotebookServices.__new__(NotebookServices)
    services.ctx = SimpleNamespace(handlers={}, developer=AsyncMock(return_value=None))
    services.panel_tasks = set()

    async def execute(obj, cell_id, panel):
        assert panel["sessionId"] == "epoch"
        await session.execute(cell_id, panel["code"], allow_stdin=True)

    async def control(object_id, msg):
        if msg["op"] == "interrupt":
            assert msg["executionId"] == "m1" and msg["sessionId"] == "epoch"
            session.interrupt()
        elif msg["op"] == "restart":
            await session.restart()

    services.run_cell, services.control = execute, control
    services.files = None
    services.kernels = SimpleNamespace(ensure=lambda record: session, status=lambda object_id: {}, find=lambda object_id: session)
    services.packages = None
    services.store = SimpleNamespace(get=lambda object_id: {"id": object_id, "kind": "notebook", "directory": str(tmp_path)})
    router = APIRouter()
    mount_notebooks(router, services)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app).websocket_connect("/notebooks/nb/kernel/socket?panel=p1") as socket:
        assert socket.receive_json() == {"type": "state", "state": "idle"}
        socket.send_json({"op": "execute", "cell": "c1", "code": "print(1)", "sessionId": "epoch"})
        assert socket.receive_json() == {"type": "accepted", "cell": "c1", "msgId": "m1"}
        socket.send_json({"op": "execute", "cell": "c2", "code": "%pip install ta"})
        blocked = socket.receive_json()
        assert blocked["type"] == "error" and blocked["code"] == "pip_blocked" and blocked["cell"] == "c2" and "Packages page" in blocked["message"]
        socket.send_json({"op": "complete", "id": 4, "code": "pd.read_c", "cursor": 9})
        assert socket.receive_json() == {"type": "complete_reply", "id": 4, "matches": ["read_csv"]}
        socket.send_json({"op": "interrupt", "sessionId": "epoch", "executionId": "m1"})
        socket.send_json({"op": "restart"})
        socket.send_json({"op": "nonsense"})
        error = socket.receive_json()
        assert error["type"] == "error" and error["op"] == "nonsense" and error["code"] == "invalid_input"
        socket.send_text("not json")
        assert socket.receive_json()["op"] == "message"
    assert [call[0] for call in session.calls] == ["execute", "complete", "interrupt", "restart"]


def test_every_panel_hears_when_another_joins_or_leaves_and_a_preparing_kernel_is_never_stale():
    session = KernelSession(SimpleNamespace(), "w1", {"id": "n1", "name": "Notebook", "directory": "."})
    first = session.attach("p1")
    first.queue.get_nowait()
    session.attach("p2")
    assert first.queue.get_nowait()["panels"] == 2
    session.detach("p2")
    assert first.queue.get_nowait()["panels"] == 1

    session.environment = {"mode": "overlay", "lockDigest": "old-lock"}
    manager = Kernels.__new__(Kernels)
    manager.sessions = {("w1", "n1"): session}
    assert manager.stale("new-lock") == []  # preparing is never stale
    session.state = "idle"
    assert manager.stale("new-lock") == [{"objectId": "n1", "name": "Notebook", "workspaceId": "w1"}]
    assert manager.stale("old-lock") == []


def test_a_kernel_outlives_the_call_that_started_it_and_is_reused(tmp_path, monkeypatch):
    async def scenario():
        sdk = Mock()

        def start(coroutine, *, activity=None):
            assert activity is None
            return asyncio.create_task(coroutine)

        ctx = SimpleNamespace(sdk=sdk, workspace=lambda: "w1", start=start)
        manager = Kernels(ctx, SimpleNamespace(root=tmp_path), None, SimpleNamespace())
        release = asyncio.Event()
        monkeypatch.setattr(KernelSession, "run", lambda self: release.wait())
        record = {"id": "n1", "name": "Notebook", "directory": str(tmp_path)}
        session = manager.ensure(record)
        assert manager.ensure(record) is session
        sdk.activity.assert_not_called()
        assert manager.activities("w1") == []
        session.state = "busy"
        assert [item["id"] for item in manager.activities("w1")] == ["notebook:n1"]
        release.set()
        await session.task

    asyncio.run(scenario())


def test_closing_the_panel_does_not_stop_the_cell_it_finishes_and_its_outputs_are_kept():
    async def scenario():
        session = KernelSession.__new__(KernelSession)
        session.panels = {"p1": object()}
        session.state = "busy"
        session.broadcast = lambda message: None
        session.view = lambda: {}
        waiter = asyncio.get_running_loop().create_future()
        session.cells = {"m1": {"cell": "c1", "waiter": waiter, "outputs": [], "status": None}}
        session.detach("p1")
        assert session.panels == {} and "m1" in session.cells and not waiter.cancelled()

    asyncio.run(scenario())


def test_random_panel_and_cell_lifecycles_never_lose_a_cell_or_a_waiter():
    async def one(seed):
        rng = random.Random(seed)
        session = KernelSession.__new__(KernelSession)
        session.panels, session.cells, session.inputs, session.state, session.message, session.epoch = {}, {}, {}, "idle", None, "e"
        session.environment, session.manager, session.object_id = None, SimpleNamespace(), "nb"
        session.ask_variables = lambda: None
        session.failed, session.stopping, session.variables, session.since = None, False, [], 0
        counter = iter(range(10**6))

        class Client:
            def execute(self, code, **_):
                return f"m{next(counter)}"

        client = Client()

        async def running_client():
            return client

        session.running_client = running_client
        heard, waiters = {}, []
        for step in range(40):
            action = rng.choice(["attach", "detach", "execute", "execute", "finish"])
            if action == "attach":
                name = f"p{rng.randrange(4)}"
                if name not in session.panels:
                    session.attach(name)
            elif action == "detach" and session.panels:
                name = rng.choice(sorted(session.panels))
                session.detach(name)
            elif action == "execute":
                cell = f"c{step}"
                waiter = await session.execute(cell, "1", wait=rng.random() < 0.5)
                if not isinstance(waiter, str):
                    waiters.append(waiter)
                for name in session.panels:
                    heard.setdefault(cell, {})[name] = {"accepted": 0, "reply": 0}
            elif action == "finish" and session.cells:
                msg_id = rng.choice(sorted(session.cells))
                session.cells[msg_id].update(replied=True, idle=True, status="ok", executionCount=step)
                session.settle(msg_id)
            for panel_id, panel in session.panels.items():
                while not panel.queue.empty():
                    message = panel.queue.get_nowait()
                    if message.get("type") in {"accepted", "reply"} and message["cell"] in heard and panel_id in heard[message["cell"]]:
                        heard[message["cell"]][panel_id][message["type"]] += 1
            assert session.view()["busy"] == bool(session.cells)
        for msg_id in sorted(session.cells):
            session.cells[msg_id].update(replied=True, idle=True, status="ok", executionCount=0)
            session.settle(msg_id)
        assert session.cells == {} and session.state == "idle" and all(waiter.done() for waiter in waiters)
        for panels in heard.values():
            for counts in panels.values():
                assert counts["accepted"] <= 1 and counts["reply"] <= 1

    for seed in range(25):
        asyncio.run(one(seed))


@pytest.mark.parametrize("value", [["A", "B"], [100, 101]])
def test_imported_notebook_preserves_editable_ids_attachments_and_json(value):
    from modules.quant.backend.ai_views import notebook_text

    attached = {"cash.svg": {"image/svg+xml": "<svg/>"}}
    raw = {
        "nbformat": 4,
        "nbformat_minor": 4,
        "cells": [
            {"cell_type": "markdown", "source": "![cash](attachment:cash.svg)", "attachments": attached},
            {
                "cell_type": "code",
                "id": "cell-0",
                "source": "prices",
                "outputs": [{"output_type": "display_data", "data": {"application/json": value}}],
            },
        ],
    }
    text = json.dumps(raw)
    model = parse(text)
    identity = model["cells"][0]["id"]
    assert identity != "cell-0" and identity == parse(text)["cells"][0]["id"]
    assert f"markdown cell {identity}" in notebook_text(text)
    saved = json.loads(serialize(model))["cells"]
    assert saved[0]["attachments"] == attached and saved[0]["id"] == identity
    assert saved[1]["outputs"][0]["data"]["application/json"] == value
    assert RUN_WAIT_SECONDS == 120


@pytest.mark.parametrize("state", ["stopped", "dead", "restarting"])
def test_kernel_teardown_invalidates_variable_snapshot_and_queries(state):
    session = KernelSession(SimpleNamespace(), "w", {"id": "nb", "name": "Scratch", "directory": "."})
    session.epoch = "session-a"
    session.state = "idle"
    panel = session.attach("p1")
    panel.queue.get_nowait()
    session.variables = [{"name": "x"}]
    session.loaded = [{"name": "bars"}]
    session.started_at, session.memory = 1720000000000, 125000000
    session.variable_queries.add("query")
    session.set_state(state)
    cleared = panel.queue.get_nowait()
    assert cleared == {"type": "variables", "sessionId": "session-a", "variables": [], "loaded": [],
                       "startedAt": None, "memory": None}
    assert session.variables_message() == cleared and not session.variable_queries
    assert panel.queue.get_nowait()["state"] == state
