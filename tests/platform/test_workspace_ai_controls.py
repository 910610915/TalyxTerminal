"""Platform workspace and panel AI controls: save_current, rename, focus, open(show), list_open status, arrange,
close(force), capture(activate), and timeout/headless boundaries."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable

import pytest
import websockets
from talyx_sdk.errors import ContractError

from host import app as host_app
from tests.platform.harness import run, running, window_state


class FakeWindow:
    """A bridge window client whose handlers can answer synchronously or asynchronously for Host downlink calls."""

    def __init__(self, socket, handlers: dict[str, Callable[[dict, dict], Awaitable[object] | object]] | None = None):
        self.socket = socket
        self.handlers = handlers or {}
        self.asked: list[tuple[str, dict, dict]] = []
        self.ids = 0
        self.pending: dict[str, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def start(self) -> dict:
        welcome = await self.socket.recv()
        self._reader = asyncio.create_task(self._read())
        return json.loads(welcome.partition(b"\n")[0])

    async def stop(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _read(self) -> None:
        async for message in self.socket:
            head, _, body = message.partition(b"\n")
            envelope = json.loads(head)
            if envelope["t"] == "call":
                cap = envelope["cap"]
                payload = json.loads(body) if body else {}
                caller = envelope["from"]
                self.asked.append((cap, payload, caller))
                self.spawn(self._reply(envelope["id"], cap, payload, caller))
                continue
            future = self.pending.pop(envelope.get("id"), None)
            if future is not None and not future.done():
                if envelope["t"] == "result":
                    future.set_result(json.loads(body) if body else None)
                else:
                    future.set_exception(ContractError.from_dict(envelope["err"]))

    async def _reply(self, request_id: str, cap: str, payload: dict, caller: dict) -> None:
        handler = self.handlers.get(cap)
        if handler is None:
            err = ContractError("unknown_capability", f"No handler for {cap}").to_dict()
            await self.socket.send(json.dumps({"t": "error", "id": request_id, "err": err}).encode() + b"\n")
            return
        try:
            result = handler(payload, caller)
            if asyncio.iscoroutine(result):
                result = await result
            await self.socket.send(
                json.dumps({"t": "result", "id": request_id}).encode() + b"\n" + json.dumps(result).encode()
            )
        except ContractError as exc:
            await self.socket.send(
                json.dumps({"t": "error", "id": request_id, "err": exc.to_dict()}).encode() + b"\n"
            )

    async def call(self, capability: str, value: dict, **extra):
        self.ids += 1
        request_id = f"w{self.ids}"
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        await self.socket.send(
            json.dumps({"t": "call", "id": request_id, "cap": capability, **extra}).encode()
            + b"\n"
            + json.dumps(value).encode()
        )
        return await future


def test_workspace_save_current_and_timeout_and_ui_required(tmp_path, monkeypatch):
    async def scenario():
        async with running(tmp_path, test_modules=()) as platform:
            ws = await platform.workspace("Alpha")
            ai = {"origin": "ai", "module": None, "workspaceId": ws, "ai": {"client": "test"}}

            # No window showing ws -> ui_required
            with pytest.raises(ContractError) as missing:
                await platform.call("platform.workspace.save_current", {}, caller=ai)
            assert missing.value.code == "ui_required"

            origin = platform.host.config.ui_url.rstrip("/")
            async with websockets.connect(f"ws://127.0.0.1:{platform.port}/ws/bridge", origin=origin) as socket:
                def handle_save(payload, _caller):
                    return {
                        "snapshotId": "a" * 32,
                        "workspaceId": ws,
                        "name": payload.get("name") or "Alpha",
                        "savedAt": "2026-01-01T00:00:00Z",
                        "revision": "b" * 64,
                    }

                win = FakeWindow(socket, {"platform.save_workspace": handle_save})
                await win.start()
                await win.call("platform.workspace.shown", {"workspaceId": ws, "moduleInstances": {}, "unsaved": True})

                # Without explicit name -> window uses current workspace name
                saved1 = await platform.call("platform.workspace.save_current", {}, caller=ai)
                assert saved1["name"] == "Alpha" and saved1["workspaceId"] == ws
                assert win.asked[-1][0] == "platform.save_workspace" and win.asked[-1][1] == {}

                # With explicit name -> forwarded to window
                saved2 = await platform.call("platform.workspace.save_current", {"name": "Beta"}, caller=ai)
                assert saved2["name"] == "Beta"
                assert win.asked[-1][1] == {"name": "Beta"}

                # Hanging window hits timeout cleanly -> unavailable
                monkeypatch.setattr(host_app, "WINDOW_SAVE_SECONDS", 0.05)

                async def hang(_payload, _caller):
                    await asyncio.sleep(5)
                    return {}

                win.handlers["platform.save_workspace"] = hang
                with pytest.raises(ContractError) as timed_out:
                    await platform.call("platform.workspace.save_current", {}, caller=ai)
                assert timed_out.value.code == "unavailable"
                await win.stop()

    run(scenario())


def test_workspace_rename_saved_in_place_and_unsaved_open_and_conflicts(tmp_path):
    async def scenario():
        async with running(tmp_path, test_modules=()) as platform:
            # 1. Saved workspace (open, then closed): renamed in place on Host and broadcasts `saved` event.
            ws_saved = await platform.workspace("Research")
            first = await platform.call(
                "platform.workspace.save",
                {"name": "Research", "workspace": window_state()},
                workspace=ws_saved,
            )
            assert first["name"] == "Research"

            changes = platform.host.workspaces.changes()
            next_event = asyncio.ensure_future(anext(changes))
            await asyncio.sleep(0)

            renamed = await platform.call(
                "platform.workspace.rename",
                {"snapshotId": first["snapshotId"], "expectedRevision": first["revision"], "name": "Research v2"},
                workspace=ws_saved,
            )
            assert renamed["workspaceId"] == ws_saved
            assert renamed["snapshotId"] == first["snapshotId"]
            assert renamed["name"] == "Research v2"
            assert renamed["revision"] != first["revision"]
            event = await asyncio.wait_for(next_event, 2.0)
            assert event["kind"] == "saved" and event["name"] == "Research v2" and event["revision"] == renamed["revision"]

            # Stale expectedRevision -> conflict
            with pytest.raises(ContractError) as stale:
                await platform.call(
                    "platform.workspace.rename",
                    {"snapshotId": first["snapshotId"], "expectedRevision": first["revision"], "name": "Research v3"},
                    workspace=ws_saved,
                )
            assert stale.value.code == "conflict"

            # Closed saved workspace renamed by workspaceId still broadcasts `saved`
            await platform.call("platform.workspace.close", {"workspaceId": ws_saved})
            # Drain closed event
            assert (await asyncio.wait_for(anext(changes), 2.0))["kind"] == "closed"
            closed_event = asyncio.ensure_future(anext(changes))
            await asyncio.sleep(0)
            renamed_closed = await platform.call(
                "platform.workspace.rename",
                {"workspaceId": ws_saved, "name": "Research Archived"},
            )
            assert renamed_closed["name"] == "Research Archived"
            ev_closed = await asyncio.wait_for(closed_event, 2.0)
            assert ev_closed["kind"] == "saved" and ev_closed["name"] == "Research Archived"
            assert (await platform.call("platform.workspace.load", {"snapshotId": first["snapshotId"]}))["name"] == "Research Archived"

            # 2. Unsaved open workspace with a live window -> calls window_call rename_workspace and updates Host index.
            ws_unsaved = await platform.workspace("Draft")
            origin = platform.host.config.ui_url.rstrip("/")
            async with websockets.connect(f"ws://127.0.0.1:{platform.port}/ws/bridge", origin=origin) as socket:
                win = FakeWindow(socket, {"platform.rename_workspace": lambda payload, _c: {"workspaceId": ws_unsaved, "name": payload["name"]}})
                await win.start()
                await win.call("platform.workspace.shown", {"workspaceId": ws_unsaved, "moduleInstances": {}, "unsaved": True})
                ai = {"origin": "ai", "module": None, "workspaceId": ws_unsaved, "ai": {"client": "test"}}

                # expectedRevision on unsaved workspace -> conflict
                with pytest.raises(ContractError) as unsaved_rev:
                    await platform.call("platform.workspace.rename", {"name": "Draft 2", "expectedRevision": "0" * 64}, caller=ai)
                assert unsaved_rev.value.code == "conflict"

                res = await platform.call("platform.workspace.rename", {"name": "  Draft 2  "}, caller=ai)
                assert res == {
                    "workspaceId": ws_unsaved,
                    "snapshotId": None,
                    "name": "Draft 2",
                    "revision": None,
                    "savedAt": None,
                }
                assert win.asked[-1][0] == "platform.rename_workspace" and win.asked[-1][1] == {"name": "Draft 2"}
                open_row = next(item for item in await platform.call("platform.workspace.list_open") if item["workspaceId"] == ws_unsaved)
                assert open_row["name"] == "Draft 2"
                await win.stop()

            # 3. Unsaved open workspace without a window (headless) -> updates Host index directly.
            ws_headless = await platform.workspace("Headless")
            res_headless = await platform.call("platform.workspace.rename", {"workspaceId": ws_headless, "name": "Headless Renamed"})
            assert res_headless["name"] == "Headless Renamed"
            open_headless = next(item for item in await platform.call("platform.workspace.list_open") if item["workspaceId"] == ws_headless)
            assert open_headless["name"] == "Headless Renamed"

    run(scenario())


def test_workspace_focus_and_open_show_with_shell_and_headless_and_timeout(tmp_path, monkeypatch):
    async def scenario():
        async with running(tmp_path, test_modules=()) as platform:
            origin = platform.host.config.ui_url.rstrip("/")

            # Headless (no shell session registered): workspace.open(show=True) silently skips mounting; focus -> ui_required.
            opened_headless = await platform.call("platform.workspace.open", {"name": "Headless"})
            assert opened_headless["hasWindow"] is False and opened_headless["unsaved"] is None
            with pytest.raises(ContractError) as no_shell:
                await platform.call("platform.workspace.focus", {"workspaceId": opened_headless["workspaceId"]})
            assert no_shell.value.code == "ui_required"

            # Connect a shell host window and a workspace frame client.
            async with (
                websockets.connect(f"ws://127.0.0.1:{platform.port}/ws/bridge", origin=origin) as shell_sock,
                websockets.connect(f"ws://127.0.0.1:{platform.port}/ws/bridge", origin=origin) as frame_sock,
                websockets.connect(f"ws://127.0.0.1:{platform.port}/ws/bridge", origin=origin) as frame2_sock,
            ):
                frame_win = FakeWindow(frame_sock, {
                    "platform.list_panels": lambda _p, _c: {"panels": []},
                })
                frame2_win = FakeWindow(frame2_sock, {
                    "platform.list_panels": lambda _p, _c: {"panels": []},
                })
                await frame_win.start()
                await frame2_win.start()

                mounted_events: list[tuple[str, bool]] = []

                async def handle_focus(payload, _caller):
                    ws_id = payload["workspaceId"]
                    new_win = bool(payload.get("newWindow"))
                    mounted_events.append((ws_id, new_win))
                    target_frame = frame2_win if new_win else frame_win
                    # Simulate async iframe mount registering workspace.shown right after focus_workspace.
                    shell_win.spawn(
                        target_frame.call("platform.workspace.shown", {"workspaceId": ws_id, "moduleInstances": {}, "unsaved": False})
                    )
                    return {}

                shell_win = FakeWindow(shell_sock, {"platform.focus_workspace": handle_focus})
                await shell_win.start()
                await shell_win.call("platform.workspace.register_shell", {})

                # workspace.open with default show=True auto-mounts and waits for workspace.shown!
                live_opened = await platform.call("platform.workspace.open", {"name": "Live"})
                ws_live = live_opened["workspaceId"]
                assert live_opened["hasWindow"] is True and live_opened["unsaved"] is False
                assert mounted_events[-1] == (ws_live, False)
                # Immediate panels.list succeeds without ui_required!
                assert await platform.call("platform.panels.list", {}, workspace=ws_live) == {"panels": []}

                # workspace.open with show=False skips auto-mount.
                bg_opened = await platform.call("platform.workspace.open", {"name": "Background", "show": False})
                assert bg_opened["hasWindow"] is False
                assert len(mounted_events) == 1

                # workspace.focus with newWindow=True waits for a NEW session (frame2_win) to register shown.
                focused_new = await platform.call("platform.workspace.focus", {"workspaceId": ws_live, "newWindow": True})
                assert focused_new == {"workspaceId": ws_live, "hasWindow": True}
                assert mounted_events[-1] == (ws_live, True)

                # list_open reports hasWindow + unsaved (from shown or presentation fallback)
                pres_ws = await platform.call(
                    "platform.workspace.open",
                    {"name": "WithPres", "show": False, "presentation": {"changes": 4, "savedChanges": 1}},
                )
                listed = {row["workspaceId"]: row for row in await platform.call("platform.workspace.list_open")}
                assert listed[ws_live]["hasWindow"] is True and listed[ws_live]["unsaved"] is False
                assert listed[bg_opened["workspaceId"]]["hasWindow"] is False and listed[bg_opened["workspaceId"]]["unsaved"] is None
                assert listed[pres_ws["workspaceId"]]["hasWindow"] is False and listed[pres_ws["workspaceId"]]["unsaved"] is True

                # Timeout when iframe never registers workspace.shown -> unavailable
                monkeypatch.setattr(host_app, "FOCUS_WORKSPACE_SECONDS", 0.08)
                shell_win.handlers["platform.focus_workspace"] = lambda _p, _c: {}
                with pytest.raises(ContractError) as ready_timeout:
                    await platform.call("platform.workspace.focus", {"workspaceId": bg_opened["workspaceId"]})
                assert ready_timeout.value.code == "unavailable"

                await shell_win.stop()
                await frame_win.stop()
                await frame2_win.stop()

    run(scenario())


def test_panels_position_arrange_force_close_and_capture_activate(tmp_path):
    async def scenario():
        async with running(tmp_path, test_modules=()) as platform:
            origin = platform.host.config.ui_url.rstrip("/")
            ws = await platform.workspace("Panels")
            ai = {"origin": "ai", "module": None, "workspaceId": ws, "ai": {"client": "test"}}

            async with (
                websockets.connect(f"ws://127.0.0.1:{platform.port}/ws/bridge", origin=origin) as shell_sock,
                websockets.connect(f"ws://127.0.0.1:{platform.port}/ws/bridge", origin=origin) as frame_sock,
            ):
                focus_log: list[str] = []
                shell_win = FakeWindow(shell_sock, {
                    "platform.focus_workspace": lambda payload, _c: (focus_log.append(payload["workspaceId"]) or {}),
                })
                await shell_win.start()
                await shell_win.call("platform.workspace.register_shell", {})

                panel_view = {
                    "panelId": "p1",
                    "type": "echo.main",
                    "title": "Echo",
                    "active": True,
                    "visible": True,
                    "groupId": "g-1",
                    "rect": {"x": 0.0, "y": 0.0, "w": 0.6, "h": 1.0},
                    "maximized": False,
                    "view": None,
                }
                frame_win = FakeWindow(frame_sock, {
                    "platform.open_panel": lambda _p, _c: {"panelId": "p2"},
                    "platform.open_target": lambda _p, _c: {"panelId": "p3"},
                    "platform.arrange_panel": lambda _p, _c: panel_view,
                    "platform.close_panel": lambda _p, _c: {},
                    "platform.capture_panel": lambda _p, _c: {"path": str(tmp_path / "p1.png"), "bytes": 100, "sha256": "0" * 64},
                })
                await frame_win.start()
                await frame_win.call("platform.workspace.shown", {"workspaceId": ws, "moduleInstances": {"echo": 1}, "unsaved": False})

                # panels.open with position
                opened = await platform.call(
                    "platform.panels.open",
                    {"type": "echo.main", "position": {"referencePanelId": "p1", "direction": "right"}},
                    caller=ai,
                )
                assert opened == {"panelId": "p2"}
                assert frame_win.asked[-1][1] == {"type": "echo.main", "position": {"referencePanelId": "p1", "direction": "right"}}

                # panels.open_target with reuse=False & position
                opened_target = await platform.call(
                    "platform.panels.open_target",
                    {
                        "module": "echo",
                        "panelType": "main",
                        "objectId": "obj-1",
                        "reuse": False,
                        "position": {"direction": "bottom"},
                    },
                    caller=ai,
                )
                assert opened_target == {"panelId": "p3"}
                assert frame_win.asked[-1][1] == {
                    "module": "echo",
                    "panelType": "main",
                    "objectId": "obj-1",
                    "reuse": False,
                    "position": {"direction": "bottom"},
                }

                # panels.arrange valid ops
                arranged = await platform.call("platform.panels.arrange", {"panelId": "p1", "op": "resize", "ratio": 0.6}, caller=ai)
                assert arranged == panel_view
                assert frame_win.asked[-1][1] == {"panelId": "p1", "op": "resize", "ratio": 0.6}

                # panels.arrange validation errors
                for bad in (
                    {"panelId": "p1", "op": "move"},
                    {"panelId": "p1", "op": "move", "direction": "within"},
                    {"panelId": "p1", "op": "resize"},
                    {"panelId": "p1", "op": "resize", "ratio": 0.99},
                ):
                    with pytest.raises(ContractError) as exc:
                        await platform.call("platform.panels.arrange", bad, caller=ai)
                    assert exc.value.code == "invalid_input"

                # panels.close with force=True
                await platform.call("platform.panels.close", {"panelId": "p1", "force": True}, caller=ai)
                assert frame_win.asked[-1][1] == {"panelId": "p1", "force": True}

                # panels.capture with activate=True focuses workspace via shell host first, then forwards activate=True
                captured = await platform.call("platform.panels.capture", {"panelId": "p1", "activate": True}, caller=ai)
                assert captured["bytes"] == 100
                assert focus_log == [ws]
                assert frame_win.asked[-1][0] == "platform.capture_panel"
                assert frame_win.asked[-1][1] == {"panelId": "p1", "activate": True}

                await shell_win.stop()
                await frame_win.stop()

    run(scenario())


def test_rollback_first_save_restores_open_name_and_rename_syncs_presentation(tmp_path):
    async def scenario():
        async with running(tmp_path, test_modules=()) as platform:
            # First-save rollback must restore the open workspace's original name and presentation.
            opened = await platform.call(
                "platform.workspace.open",
                {
                    "name": "Original Draft",
                    "show": False,
                    "presentation": {
                        "name": "Original Draft",
                        "snapshotId": None,
                        "snapshotRevision": None,
                        "changes": 2,
                        "savedChanges": 0,
                    },
                },
            )
            ws_id = opened["workspaceId"]
            saved = await platform.call(
                "platform.workspace.save",
                {"name": "Renamed On Save", "workspace": window_state()},
                workspace=ws_id,
            )
            rolled = await platform.call(
                "platform.workspace.rollback_save",
                {"snapshotId": saved["snapshotId"], "revision": saved["revision"]},
                workspace=ws_id,
            )
            assert rolled["name"] == "Original Draft"
            open_row = next(r for r in await platform.call("platform.workspace.list_open") if r["workspaceId"] == ws_id)
            assert open_row["name"] == "Original Draft"
            assert open_row["snapshotId"] is None
            assert open_row["presentation"]["name"] == "Original Draft"
            assert open_row["presentation"]["snapshotId"] is None

            # Saving and then renaming while open without a live frame must sync presentation metadata.
            saved2 = await platform.call(
                "platform.workspace.save",
                {"name": "Saved Name", "workspace": window_state()},
                workspace=ws_id,
            )
            renamed = await platform.call(
                "platform.workspace.rename",
                {"workspaceId": ws_id, "name": "Synced Name"},
            )
            row2 = next(r for r in await platform.call("platform.workspace.list_open") if r["workspaceId"] == ws_id)
            assert row2["name"] == "Synced Name"
            assert row2["presentation"]["name"] == "Synced Name"
            assert row2["presentation"]["snapshotRevision"] == renamed["revision"]
            assert row2["presentation"]["snapshotId"] == saved2["snapshotId"]

    run(scenario())
