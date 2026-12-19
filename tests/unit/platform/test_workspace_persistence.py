"""Workspace persistence tests: autoSaveWorkspaces global-only setting, two-phase save rollback,
and workspace close event delivery barrier with module endpoint flush."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from talyx_sdk.errors import ContractError

from host.app import Host, HostConfig
from host.secrets import MemorySecrets
from host.supervisor import ModuleEndpoint
from host.workspaces import Workspaces


def _valid_workspace_payload(panel_id: str = "p1", title: str = "Panel 1") -> dict:
    return {
        "version": 6,
        "layout": {
            "grid": {
                "root": {"type": "branch", "data": []},
                "width": 1000,
                "height": 1000,
                "orientation": "HORIZONTAL",
            },
            "panels": {panel_id: {"id": panel_id, "contentComponent": "module", "title": title}},
        },
        "panels": [{"id": panel_id, "kind": "module:demo", "state": {"x": 1}}],
        "activePanelId": panel_id,
    }


@pytest.mark.slow
def test_auto_save_workspaces_global_only_setting(tmp_path):
    """autoSaveWorkspaces is declared under General, defaults to False, and rejects workspace overrides."""

    async def scenario():
        host = Host(
            HostConfig(
                data_dir=tmp_path / "data",
                user_dir=tmp_path / "user",
                official_root=tmp_path / "modules",
                secrets_store=MemorySecrets(),
                only=set(),
            )
        )
        spec = host.platform_contract["settings"]["autoSaveWorkspaces"]
        assert spec["globalOnly"] is True
        assert spec["group"] == "General"
        assert spec["default"] is False

        initial = host.settings.read("platform", "global", ["autoSaveWorkspaces"])
        assert initial["values"]["autoSaveWorkspaces"]["value"] is False

        updated = await host.settings.write("platform", "global", {"autoSaveWorkspaces": True})
        assert updated["values"]["autoSaveWorkspaces"]["value"] is True

        opened = await host.workspaces.open({"name": "Desk"})
        with pytest.raises(ContractError) as exc:
            await host.settings.write("platform", opened["workspaceId"], {"autoSaveWorkspaces": False})
        assert exc.value.code == "permission_denied"

    asyncio.run(scenario())


def test_two_phase_workspace_save_rollback_overwrite_and_first_save(tmp_path):
    """Rollback restores the exact prior snapshot on overwrite failure and removes only the snapshot on first-save failure."""

    async def scenario():
        ws = Workspaces(tmp_path / "platform", tmp_path / "workspaces", (tmp_path / "private",))

        change_events: list[dict] = []

        async def collect_changes():
            async for ev in ws.changes():
                change_events.append(ev)
                if len(change_events) >= 3:
                    break

        collector = asyncio.create_task(collect_changes())
        await asyncio.sleep(0)

        opened_new = await ws.open({"name": "Scratch"})
        wid_new = opened_new["workspaceId"]
        folder = Path((await ws.folder(wid_new))["path"])
        (folder / "notes.txt").write_text("keep-me", encoding="utf-8")

        first = await ws.save({"name": "Scratch", "workspace": _valid_workspace_payload("p1", "V1")}, wid_new)
        snap_path = ws.snapshots / f"{first['snapshotId']}.json"
        assert snap_path.is_file()
        assert ws.opened[wid_new]["snapshotId"] == first["snapshotId"]

        rolled = await ws.rollback_save(first["snapshotId"], first["revision"])
        assert rolled["snapshotId"] is None
        assert rolled["revision"] is None
        assert not snap_path.exists()
        assert ws.opened[wid_new]["snapshotId"] is None
        assert (folder / "notes.txt").read_text(encoding="utf-8") == "keep-me"
        await asyncio.wait_for(collector, timeout=2.0)
        assert change_events[-1] == {
            "kind": "saved",
            "workspaceId": wid_new,
            "snapshotId": None,
            "name": "Scratch",
            "revision": None,
            "savedAt": None,
        }

        v1 = await ws.save({"name": "Desk", "workspace": _valid_workspace_payload("p1", "V1")}, wid_new)
        v1_disk = await ws.load(v1["snapshotId"])
        v2 = await ws.save(
            {
                "name": "Desk Renamed",
                "workspace": _valid_workspace_payload("p2", "V2"),
                "snapshotId": v1["snapshotId"],
                "expectedRevision": v1["revision"],
            },
            wid_new,
        )
        assert (await ws.load(v1["snapshotId"]))["revision"] == v2["revision"]

        restored = await ws.rollback_save(v2["snapshotId"], v2["revision"])
        assert restored == {
            "snapshotId": v1["snapshotId"],
            "revision": v1["revision"],
            "savedAt": v1["savedAt"],
            "name": "Desk",
        }
        after_disk = await ws.load(v1["snapshotId"])
        assert after_disk == v1_disk
        assert ws.opened[wid_new]["name"] == "Desk"

        v3 = await ws.save(
            {
                "name": "Desk V3",
                "workspace": _valid_workspace_payload("p3", "V3"),
                "snapshotId": v1["snapshotId"],
                "expectedRevision": v1["revision"],
            },
            wid_new,
        )
        v4 = await ws.save(
            {
                "name": "Desk V4",
                "workspace": _valid_workspace_payload("p4", "V4"),
                "snapshotId": v1["snapshotId"],
                "expectedRevision": v3["revision"],
            },
            wid_new,
        )
        with pytest.raises(ContractError) as exc:
            await ws.rollback_save(v3["snapshotId"], v3["revision"])
        assert exc.value.code == "conflict"
        assert (await ws.load(v1["snapshotId"]))["revision"] == v4["revision"]

    asyncio.run(scenario())


@pytest.mark.slow
def test_close_workspace_delivers_closed_event_and_flushes_module_endpoints(tmp_path):
    """close_workspace waits for workspace.changes subscribers to receive 'closed' and drains module writers."""

    async def scenario():
        host = Host(
            HostConfig(
                data_dir=tmp_path / "data",
                user_dir=tmp_path / "user",
                official_root=tmp_path / "modules",
                secrets_store=MemorySecrets(),
                only=set(),
            )
        )
        opened = await host.workspaces.open({"name": "SavedOne"})
        wid = opened["workspaceId"]
        await host.workspaces.save({"name": "SavedOne", "workspace": _valid_workspace_payload()}, wid)

        received: list[dict] = []

        async def consume():
            async for item in host.workspaces.changes():
                received.append(item)
                if item.get("kind") == "closed":
                    break

        consumer = asyncio.create_task(consume())
        await asyncio.sleep(0)

        flushed = False

        class _FakeWriter:
            def is_closing(self):
                return False

            def write(self, _data: bytes):
                pass

            async def drain(self):
                nonlocal flushed
                flushed = True

        fake_proc = SimpleNamespace(module_id="demo")
        endpoint = ModuleEndpoint(fake_proc, _FakeWriter(), pid=1234)
        host.router.subscriptions["sub-1"] = SimpleNamespace(
            origin=endpoint,
            origin_id="o1",
            provider=host.platform,
            capability="platform.workspace.changes",
            caller={"origin": "module", "module": "demo"},
            event=False,
        )

        await host.close_workspace(wid)
        assert any(ev.get("kind") == "closed" and ev.get("workspaceId") == wid for ev in received)
        assert flushed is True
        await asyncio.wait_for(consumer, timeout=2.0)

    asyncio.run(scenario())


def test_workspace_reorder_persists_preserves_unlisted_and_notifies_windows(tmp_path):
    """Reordering open workspaces updates order, preserves unlisted open items, persists across reload,
    and notifies workspace.windows subscribers via publish(None)."""

    async def scenario():
        host = Host(
            HostConfig(
                data_dir=tmp_path / "data",
                user_dir=tmp_path / "user",
                official_root=tmp_path / "modules",
                secrets_store=MemorySecrets(),
                only=set(),
            )
        )
        ws1 = await host.workspaces.open({"name": "Alpha"})
        ws2 = await host.workspaces.open({"name": "Beta"})
        ws3 = await host.workspaces.open({"name": "Gamma"})
        id1, id2, id3 = ws1["workspaceId"], ws2["workspaceId"], ws3["workspaceId"]

        snapshots: list[list[str]] = []

        async def watch_windows():
            async for item in host.workspaces.windows():
                snapshots.append([entry["workspaceId"] for entry in item["workspaces"]])
                if len(snapshots) >= 2:
                    break

        watcher = asyncio.create_task(watch_windows())
        await asyncio.sleep(0)
        assert snapshots == [[id1, id2, id3]]

        # Reorder via public platform.workspace.reorder (omit id2 and include duplicate/unknown to verify safety)
        caller = {"origin": "user", "module": None, "workspaceId": None}
        reordered = await host.internal.call(
            caller,
            "platform.workspace.reorder",
            {"workspaceIds": [id3, id1, id3, "nonexistent-ws"]},
        )
        assert [item["workspaceId"] for item in reordered] == [id3, id1, id2]

        # Multi-window stream receives updated order
        await asyncio.wait_for(watcher, timeout=2.0)
        assert snapshots[-1] == [id3, id1, id2]

        # Reloading Workspaces from disk preserves the persisted order
        reloaded = Workspaces(
            host.config.data_dir / "platform",
            host.config.user_dir / "workspaces",
            (host.config.data_dir,),
        )
        assert [item["workspaceId"] for item in reloaded.list_open()] == [id3, id1, id2]

    asyncio.run(scenario())
