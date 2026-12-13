"""Quant undo/redo changes, workspace copy/adopt, and paginated AI directory reads on the new 25 contracts."""
from __future__ import annotations

import json

from tests.platform.harness import real_modules, route, run, window_state


def test_public_quant_change_undo_redo_and_workspace_copy_adopt(tmp_path):
    async def scenario():
        async with real_modules(tmp_path, "quant", "developer") as platform:
            ws = await platform.workspace("Research")
            other = await platform.workspace("Other")
            caller = {"origin": "module", "module": "agent", "workspaceId": ws}

            async def ai(name, value, workspace=ws):
                return await platform.call(
                    "platform.ai.call",
                    {
                        "workspaceId": workspace,
                        "client": "study",
                        "conversation": "notes",
                        "action": name,
                        "input": value,
                    },
                    caller={**caller, "workspaceId": workspace},
                )

            created = await ai("quant.create_object", {"kind": "signal", "name": "Value forecast"})
            key = created["result"]["objectId"]
            assert [i["name"] for i in (await ai("quant.list_objects", {"scope": "all"}))["result"]["items"]] == [
                "Value forecast"
            ]
            assert not (await ai("quant.list_objects", {}, other))["result"]["items"]
            assert (await ai("quant.list_objects", {"scope": "all"}, other))["result"]["items"][0]["objectId"] == key
            assert (await ai("quant.read_object", {"objectId": key}, other))["result"]["objectId"] == key

            await ai("quant.update_object", {"objectId": key, "folder": "Shared"}, other)
            converted = await ai("quant.update_object", {"objectId": key, "writeAsCode": True})
            assert converted["result"]["mode"] == "code"

            for direction, expected_mode in (("undo", "formula"), ("redo", "code")):
                await ai("platform.changes.revert", {"callId": converted["callId"], "direction": direction})
                detail = (await ai("quant.read_object", {"objectId": key}))["result"]
                assert detail["mode"] == expected_mode

            await platform.call(
                "platform.workspace.save",
                {
                    "name": "Research",
                    "workspace": window_state(
                        {"id": "q1", "kind": "module:quant", "state": {"objectId": key}}
                    ),
                },
                workspace=ws,
            )
            copied = await platform.call("platform.workspace.copy", {"workspaceId": ws})
            copy_ws = copied["workspaceId"]
            await platform.call("platform.workspace.open", {"snapshotId": copied["snapshotId"]})
            adopted = await route(platform, "quant", "POST", "/workspace/adopt", copy_ws, {"objectId": key})
            new_id = adopted["objectId"]
            assert key != new_id

            await ai("quant.update_object", {"objectId": new_id, "name": "Copy only"}, copy_ws)
            assert (await ai("quant.read_object", {"objectId": key}))["result"]["name"] == "Value forecast"
            assert any(
                "Copy only" in row
                for row in await platform.call("platform.workspace.delete_preview", {"workspaceId": copy_ws})
            )
            await platform.call(
                "platform.workspace.delete",
                {"snapshotId": copied["snapshotId"], "expectedRevision": copied["revision"]},
            )

            specimen = await ai("quant.create_object", {"kind": "signal", "name": "Temporary signal"})
            old_id = specimen["result"]["objectId"]
            await ai("platform.changes.revert", {"callId": specimen["callId"], "direction": "undo"})
            assert not any(
                row["name"] == "Temporary signal"
                for row in (await ai("quant.list_objects", {}))["result"]["items"]
            )
            await ai("platform.changes.revert", {"callId": specimen["callId"], "direction": "redo"})
            visible = (await ai("quant.list_objects", {}))["result"]["items"]
            restored = [row for row in visible if row["name"] == "Temporary signal"]
            assert len(restored) == 1 and restored[0]["objectId"] != old_id

    run(scenario())


def test_ai_reads_every_item_in_a_large_quant_directory_across_pages(tmp_path):
    async def scenario():
        async with real_modules(tmp_path, "quant") as platform:
            ws = await platform.workspace("Research")
            for index in range(50):
                await platform.call(
                    "quant.create_object",
                    {"kind": "signal", "name": f"Signal {index} · " + "动量" * 25},
                    workspace=ws,
                )
            args, names = {}, []
            while True:
                page = await platform.call(
                    "platform.ai.call",
                    {
                        "workspaceId": ws,
                        "client": "study",
                        "conversation": "directory",
                        "action": "quant.list_objects",
                        "input": args,
                    },
                    caller={"origin": "module", "module": "agent", "workspaceId": ws},
                )
                result = page["result"]
                assert len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) <= 18000
                names.extend(item["objectId"] for item in result["items"])
                if result["nextCursor"] is None:
                    break
                args["cursor"] = result["nextCursor"]
            assert len(set(names)) == 50

    run(scenario())
