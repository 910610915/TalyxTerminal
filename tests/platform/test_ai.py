"""Standard 10: one AI catalog of every public action with its effects; MCP shows the same; answers over 20,000
characters are errors; old call records are deleted."""

from __future__ import annotations

import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from talyx_sdk.errors import ContractError

from host.ai import annotations, tool_name, tool_schema
from host.records import CallLog
from tests.platform.harness import run, running


def test_the_catalog_is_every_public_action_with_its_effects_and_mcp_says_the_same(tmp_path):
    async def scenario():
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        async with running(tmp_path) as platform:
            workspace = await platform.workspace()
            index = await platform.call("platform.ai.catalog")
            assert len(json.dumps(index, ensure_ascii=False)) <= 20_000
            catalog = [tool for item in index["modules"] for tool in await platform.ai_tools(item["module"])]
            detail = await platform.call("platform.ai.catalog", {"action": "platform.tasks.get"})
            assert "state" in {f["name"] for f in detail["outputFields"]}
            assert all("outputFields" not in tool for tool in catalog)
            names = {tool["name"] for tool in catalog}
            for owner, contract in platform.host.contracts():
                for name, action in contract["actions"].items():
                    assert (f"{owner}.{name}" in names) == ("callers" not in action or "ai" in action["callers"])
            assert {"echo.echo", "consumer.bench", "late.ping", "platform.settings.read"} <= names
            assert {f"platform.modules.{action}" for action in ("install", "enable", "reload", "disable", "uninstall")} <= names
            assert "platform.notifications.test" in names
            assert all(tool["effects"] for tool in catalog)
            assert all(tool["input"]["type"] == "object" for tool in catalog)
            url = f"http://127.0.0.1:{platform.port}/mcp/workspaces/{workspace}"
            async with streamablehttp_client(url) as (read, write, _), ClientSession(read, write) as session:
                await session.initialize()
                listed = {tool.name: tool for tool in (await session.list_tools()).tools}
                answer = await session.call_tool("echo_whoami", {})
                refused = await session.call_tool("platform_notifications_configure", {})
                assert refused.isError and "permission_denied" in refused.content[0].text
                assert "platform_notifications_configure" not in listed
            for tool in catalog:
                mcp_tool = listed[tool_name(tool["name"])]
                assert mcp_tool.annotations.model_dump(exclude_none=True) == {
                    key: value for key, value in annotations(tool["effects"]).items()}
                assert mcp_tool.meta["talyx/effects"] == tool["effects"]
            assert '"origin":"ai"' in answer.content[0].text
            assert (await platform.call("platform.ai.calls", {"workspaceId": workspace}))[-1]["capability"] == \
                "echo.whoami"

    run(scenario())


def test_open_panel_catalog_follows_installed_panel_declarations(tmp_path):
    from host.app import Host, HostConfig
    from host.catalog import Installed

    host = Host(HostConfig(data_dir=tmp_path / "data", user_dir=tmp_path / "user"))
    def read():
        return host.ai.detail("platform.panels.open")["description"]

    assert "sample.desk" not in read()
    directory = tmp_path / "sample"
    directory.mkdir()
    host.catalog.register(Installed("sample", directory,
        {"name": "Sample", "panels": {"desk": {"title": "Desk", "description": "Explore custom data."},
                                      "hidden": {"title": "Internal", "visibility": "private"}}},
        {"actions": {}}, "installed", "1"))
    host.modules_changed()
    assert 'Desk: {"type": "sample.desk"} — Explore custom data.' in read()
    assert "sample.hidden" not in read()
    host.catalog.uninstall("sample")
    host.modules_changed()
    assert "sample.desk" not in read()


def test_an_answer_over_twenty_thousand_characters_is_an_error_not_cut(tmp_path):
    async def scenario():
        async with running(tmp_path) as platform:
            workspace = await platform.workspace()
            caller = {"origin": "ai", "module": None, "workspaceId": workspace, "ai": {"client": "test"}}
            short = await platform.host.ai.invoke(caller, "echo.long_answer", {"rows": 19_000})
            assert len(short["text"]) == 19_000
            with pytest.raises(ContractError) as error:
                await platform.host.ai.invoke(caller, "echo_long_answer", {"rows": 25_000})
            assert error.value.code == "too_large" and error.value.execution == "failed"
            with pytest.raises(ContractError) as written:
                await platform.host.ai.invoke(caller, "echo.write_long_answer", {"rows": 25_000})
            assert written.value.execution == "unknown" and written.value.effects == "may_have_occurred"
            assert "25011 characters" in written.value.message and "before retrying" in written.value.message

    run(scenario())


def test_call_records_older_than_the_retention_are_deleted(tmp_path):
    log = CallLog(tmp_path / "calls", days=30)
    today = datetime.now(UTC)
    days = [(today - timedelta(days=age)).date().isoformat() for age in (31, 30, 1)]
    log._append([{"callId": day, "caller": {}, "startedAt": day + "T00:00:00Z"} for day in days])
    log.sweep(today)
    with closing(log._connect()) as db:
        assert [row[0] for row in db.execute("SELECT id FROM calls ORDER BY day")] == days[1:]


def test_effects_become_mcp_annotations():
    assert annotations(["read"]) == {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
                                     "openWorldHint": False}
    assert annotations(["write", "funds"])["destructiveHint"] is True
    assert annotations(["external"])["openWorldHint"] is True


def test_a_tool_takes_its_own_object_with_only_the_definitions_it_uses():
    definitions = {"Add": {"type": "object", "properties": {"symbol": {"$ref": "#/$defs/Symbol"}}},
                   "Symbol": {"type": "string"}, "Unused": {"type": "integer"}}
    assert tool_schema({"$ref": "#/$defs/Add", "title": "AddInput"}, definitions) == {
        "type": "object", "title": "AddInput", "properties": {"symbol": {"$ref": "#/$defs/Symbol"}},
        "$defs": {"Symbol": {"type": "string"}}}
    plain = {"type": "object", "properties": {"n": {"type": "integer"}}}
    assert tool_schema(plain, definitions) == plain
    union = tool_schema({"anyOf": [{"$ref": "#/$defs/Add"}, {"type": "object"}]}, definitions)
    assert union["type"] == "object" and set(union["$defs"]) == {"Add", "Symbol"}

def test_module_guide_body_limit_counts_characters(tmp_path):
    from talyx_sdk import ContractError

    from host.catalog import read_guide

    guide = tmp_path / "ABOUT.md"
    header = "---\nname: Example\ndescription: Example module\n---\n"
    guide.write_text(header + "字" * 2500, encoding="utf-8")
    assert len(read_guide(tmp_path, guide.name)["text"]) == 2500
    guide.write_text(header + "字" * 2501, encoding="utf-8")
    with pytest.raises(ContractError, match="2500"):
        read_guide(tmp_path, guide.name)


def test_enabling_module_rechecks_its_guide_before_changing_state(tmp_path):
    from tests.platform.harness import prepare

    async def scenario():
        root = prepare(tmp_path / "user" / "installed-modules", ("echo",))
        manifest = root / "echo" / "talyx.module.json"
        declaration = json.loads(manifest.read_text(encoding="utf-8"))
        declaration["ai"] = {"guide":"ABOUT.md"}
        manifest.write_text(json.dumps(declaration), encoding="utf-8")
        guide = root / "echo" / "ABOUT.md"
        header = "---\nname: Echo\ndescription: Echo module\n---\n"
        guide.write_text(header + "short", encoding="utf-8")
        async with running(tmp_path, test_modules=()) as platform:
            await platform.host.disable("echo")
            guide.write_text(header + "字" * 2501, encoding="utf-8")
            with pytest.raises(ContractError, match="2500"):
                await platform.host.enable("echo")
            assert not platform.host.catalog.get("echo").enabled
            guide.write_text(header + "字" * 2500, encoding="utf-8")
            await platform.host.enable("echo")
            assert platform.host.catalog.get("echo").enabled
    run(scenario())


def test_output_field_projection_resolves_units_and_limits_depth():
    from host.ai import output_fields

    definitions = {"Rate": {"type": "number", "x-unit": "percent"}}
    schema = {"properties": {"costs": {"type": "object", "properties": {
        "feePct": {"$ref": "#/$defs/Rate"}, "source": {"type": "object", "properties": {"internal": {"type": "string"}}}}}}}
    fields = {item["name"]: item for item in output_fields(schema, definitions)}
    assert fields["costs.feePct"] == {"name": "costs.feePct", "type": "number", "unit": "percent"}
    assert set(fields) == {"costs", "costs.feePct", "costs.source"}


def test_authoring_docs_are_listed_in_the_catalog_and_read_by_topic(tmp_path):
    from tests.platform.harness import prepare

    async def scenario():
        root = prepare(tmp_path / "modules", ("echo",))
        manifest = root / "echo" / "talyx.module.json"
        declaration = json.loads(manifest.read_text(encoding="utf-8"))
        declaration["ai"] = {"guide": "ABOUT.md", "docs": [{"topic": "plugins", "title": "Write a plugin",
                                                           "file": "docs/plugins.md"}]}
        manifest.write_text(json.dumps(declaration), encoding="utf-8")
        (root / "echo" / "ABOUT.md").write_text("---\nname: Echo\ndescription: Echo module\n---\nshort", encoding="utf-8")
        (root / "echo" / "docs").mkdir()
        (root / "echo" / "docs" / "plugins.md").write_text("# Plugins\nHow to write one.", encoding="utf-8")
        async with running(tmp_path, ("echo",), official_root=root) as platform:
            index = await platform.call("platform.ai.catalog")
            echo = next(item for item in index["modules"] if item["module"] == "echo")
            assert echo["docs"] == [{"topic": "plugins", "title": "Write a plugin"}]
            doc = await platform.call("platform.ai.guide", {"module": "echo", "topic": "plugins"})
            assert doc["text"] == "# Plugins\nHow to write one."
            with pytest.raises(ContractError, match="plugins"):
                await platform.call("platform.ai.guide", {"module": "echo", "topic": "missing"})
    run(scenario())


def test_a_doc_outside_the_module_or_named_twice_is_refused(tmp_path):
    from host.catalog import read_docs

    (tmp_path / "a.md").write_text("A", encoding="utf-8")
    assert read_docs(tmp_path, [{"topic": "a", "title": "A", "file": "a.md"}]) == {"a": {"title": "A", "text": "A"}}
    with pytest.raises(ContractError, match="twice"):
        read_docs(tmp_path, [{"topic": "a", "title": "A", "file": "a.md"}] * 2)
    with pytest.raises(ContractError):
        read_docs(tmp_path, [{"topic": "b", "title": "B", "file": "../b.md"}])


def test_installed_module_with_broken_guide_is_listed_and_can_be_retried(tmp_path):
    from tests.platform.harness import prepare

    async def scenario():
        root = prepare(tmp_path / "official", ("echo",))
        manifest = root / "echo" / "talyx.module.json"
        data = json.loads(manifest.read_bytes())
        data["ai"] = {"guide": "GUIDE.md"}
        manifest.write_text(json.dumps(data))
        guide = root / "echo" / "GUIDE.md"
        header = "---\nname: Example\ndescription: Test module\n---\n"
        guide.write_text(header + "x" * 2501)
        async with running(tmp_path, official_root=root, wait=()) as platform:
            row, = await platform.call("platform.modules.list")
            assert row["state"] == "failed" and "2501 characters" in row["problem"]
            assert "echo" not in platform.host.supervisor.processes
            guide.write_text(header + "Working")
            await platform.call("platform.modules.reload", {"id": row["id"]})
            await platform.ready("echo")
            row, = await platform.call("platform.modules.list")
            assert row["state"] == "ready" and row["problem"] is None
    run(scenario())


def test_ai_tests_a_configured_channel_and_reads_the_receipt(tmp_path):
    from unittest.mock import AsyncMock

    from tests.unit.test_notification_channels import configure

    async def scenario():
        async with running(tmp_path, test_modules=()) as platform:
            service = platform.host.notifications
            channel, = await configure(service, "telegram")
            sender = AsyncMock(return_value=(200, {"ok": True, "result": {"message_id": 9}}))
            service.sender = sender
            caller = {"origin": "ai", "module": None, "workspaceId": await platform.workspace(), "ai": {"client": "test"}}
            receipt = await platform.host.ai.invoke(caller, "platform.notifications.test", {"channelId": channel["id"]})
            sender.assert_awaited_once()
            assert receipt["deliveries"][0]["status"] == "sent"
    run(scenario())


@pytest.mark.parametrize("file", ["talyx.module.json", "public/contract.json"])
def test_unreadable_declarations_can_be_retried_without_restarting_other_modules(tmp_path, file):
    from tests.platform.harness import prepare

    async def scenario():
        root = prepare(tmp_path / "official", ("late", "echo"))
        path = root / "late" / file
        original = path.read_bytes()
        path.write_bytes(b"[]")
        async with running(tmp_path, official_root=root, wait=("echo",)) as platform:
            echo = platform.process("echo")
            row, = [item for item in await platform.call("platform.modules.list") if item["state"] == "failed"]
            assert "must be an object" in row["problem"]
            with pytest.raises(ContractError):
                await platform.call("platform.modules.reload", {"id": row["id"]})
            path.write_bytes(original)
            fresh = await platform.call("platform.modules.reload", {"id": row["id"]})
            await platform.ready("late")
            assert fresh["id"] == "late" and platform.process("echo") is echo
            assert not platform.host.catalog.skipped
    run(scenario())


def test_ai_connection_endpoint_returns_workspace_url_and_validates_session_and_workspace(tmp_path):
    import httpx
    from websockets.asyncio.client import connect

    async def scenario():
        async with running(tmp_path, test_modules=()) as platform:
            base = f"http://127.0.0.1:{platform.port}"
            ws1 = await platform.workspace("Alpha")
            ws2 = await platform.workspace("Beta")
            async with httpx.AsyncClient(base_url=base, trust_env=False) as client:
                no_session = await client.get("/api/platform/ai/connection")
                assert no_session.status_code == 403
                assert no_session.json()["error"]["code"] == "permission_denied"

                async with connect(
                    f"ws://127.0.0.1:{platform.port}/ws/bridge",
                    additional_headers={"Origin": base},
                ) as ws:
                    welcome_head, _, _ = (await ws.recv()).partition(b"\n")
                    session_id = json.loads(welcome_head)["session"]

                    no_ws = await client.get("/api/platform/ai/connection", headers={"x-talyx-session": session_id})
                    assert no_ws.status_code == 404
                    assert no_ws.json()["error"]["code"] == "target_gone"

                    bad_ws = await client.get(
                        "/api/platform/ai/connection",
                        headers={"x-talyx-session": session_id, "x-talyx-workspace": "missing-ws"},
                    )
                    assert bad_ws.status_code == 404
                    assert bad_ws.json()["error"]["code"] == "target_gone"

                    await platform.call(
                        "platform.workspace.shown",
                        {"workspaceId": ws1, "moduleInstances": {}},
                        caller={"origin": "user", "module": None, "workspaceId": ws1, "session": session_id},
                    )
                    shown = await client.get("/api/platform/ai/connection", headers={"x-talyx-session": session_id})
                    assert shown.status_code == 200
                    assert shown.json() == {"url": f"{base}/mcp/workspaces/{ws1}"}

                    explicit = await client.get(
                        "/api/platform/ai/connection",
                        headers={"x-talyx-session": session_id, "x-talyx-workspace": ws2},
                    )
                    assert explicit.status_code == 200
                    assert explicit.json() == {"url": f"{base}/mcp/workspaces/{ws2}"}

    run(scenario())


def test_unified_mcp_requires_workspace_binding_tracks_client_info_and_supports_disconnect(tmp_path):
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from mcp.types import Implementation

    async def scenario():
        async with running(tmp_path, test_modules=("echo",)) as platform:
            base = f"http://127.0.0.1:{platform.port}"
            url = f"{base}/mcp"
            client_info = Implementation(name="claude-code", version="1.4.0")
            async with streamablehttp_client(url) as (read, write, get_session_id), ClientSession(
                read, write, client_info=client_info
            ) as session:
                await session.initialize()
                mcp_sid = get_session_id()
                assert mcp_sid

                listed = {tool.name for tool in (await session.list_tools()).tools}
                assert "platform_mcp_select_workspace" in listed
                assert "platform_mcp_status" in listed
                assert "platform_ai_external_status" not in listed
                assert "platform_ai_external_disconnect" not in listed

                # 0 open workspaces -> business tools are blocked with workspace_required
                blocked0 = await session.call_tool("echo_whoami", {})
                assert blocked0.isError
                err0 = json.loads(blocked0.content[0].text)["error"]
                assert err0["code"] == "workspace_required"
                assert err0["details"]["openWorkspaces"] == []

                # Unbound-allowed platform tools still work (including opening a workspace without auto-binding)
                open_list = await session.call_tool("platform_workspace_list_open", {})
                assert not open_list.isError and json.loads(open_list.content[0].text) == []
                catalog_res = await session.call_tool("platform_ai_catalog", {})
                assert not catalog_res.isError
                opened_unbound = await session.call_tool("platform_workspace_open", {"name": "Alpha"})
                assert not opened_unbound.isError
                ws1 = json.loads(opened_unbound.content[0].text)["workspaceId"]

                # 1 open workspace -> STILL blocked until explicitly bound via platform_mcp_select_workspace
                blocked1 = await session.call_tool("echo_whoami", {})
                assert blocked1.isError
                err1 = json.loads(blocked1.content[0].text)["error"]
                assert err1["code"] == "workspace_required"
                assert [w["workspaceId"] for w in err1["details"]["openWorkspaces"]] == [ws1]

                # Multiple open workspaces -> STILL blocked and lists all
                ws2 = await platform.workspace("Beta")
                blocked2 = await session.call_tool("echo_whoami", {})
                assert blocked2.isError
                err2 = json.loads(blocked2.content[0].text)["error"]
                assert err2["code"] == "workspace_required"
                assert {w["workspaceId"] for w in err2["details"]["openWorkspaces"]} == {ws1, ws2}

                # platform.ai.external_status reports live session metadata and dynamic endpoints
                ext = await platform.call("platform.ai.external_status")
                assert ext["port"] == platform.port
                assert ext["unifiedUrl"] == url
                assert "claudeCodeCommand" not in ext
                assert "codexCommand" not in ext
                assert url in ext["jsonConfig"]
                assert "host.mcp_bridge" in ext["stdioArgs"]
                assert len(ext["sessions"]) == 1
                s0 = ext["sessions"][0]
                assert s0["sessionId"] == mcp_sid
                assert s0["client"] == "claude-code"
                assert s0["clientVersion"] == "1.4.0"
                assert s0["mode"] == "unified"
                assert s0["workspaceId"] is None and s0["workspaceOpen"] is False

                # Bind to ws1 -> business tools succeed and record real client name
                selected1 = await session.call_tool("platform_mcp_select_workspace", {"workspaceId": ws1})
                assert not selected1.isError
                assert json.loads(selected1.content[0].text)["workspaceId"] == ws1

                whoami1 = await session.call_tool("echo_whoami", {})
                assert not whoami1.isError
                who1 = json.loads(whoami1.content[0].text)
                assert who1["workspaceId"] == ws1
                assert who1["ai"]["client"] == "claude-code"

                # Top-level anyOf tool works over real MCP call_tool
                recent = await platform.call("platform.ai.calls", {"workspaceId": ws1})
                echo_call = next(item for item in reversed(recent) if item["capability"] == "echo.whoami")
                assert echo_call["caller"]["ai"]["client"] == "claude-code"
                anyof_res = await session.call_tool("platform_changes_list", {"callIds": [echo_call["callId"]]})
                assert not anyof_res.isError
                assert json.loads(anyof_res.content[0].text) == []

                # Switch to ws2
                selected2 = await session.call_tool("platform_mcp_select_workspace", {"workspaceId": ws2})
                assert not selected2.isError
                whoami2 = await session.call_tool("echo_whoami", {})
                assert not whoami2.isError
                assert json.loads(whoami2.content[0].text)["workspaceId"] == ws2

                # Close ws2 -> next business call fails with target_gone and lists remaining open workspaces
                await platform.call("platform.workspace.close", {"workspaceId": ws2})
                gone = await session.call_tool("echo_whoami", {})
                assert gone.isError
                gone_err = json.loads(gone.content[0].text)["error"]
                assert gone_err["code"] == "target_gone"
                assert [w["workspaceId"] for w in gone_err["details"]["openWorkspaces"]] == [ws1]

                # Recovery works: list open workspaces still succeeds, then re-bind ws1
                listed_open = await session.call_tool("platform_workspace_list_open", {})
                assert not listed_open.isError
                rebound = await session.call_tool("platform_mcp_select_workspace", {"workspaceId": ws1})
                assert not rebound.isError
                whoami3 = await session.call_tool("echo_whoami", {})
                assert not whoami3.isError and json.loads(whoami3.content[0].text)["workspaceId"] == ws1

                # Disconnect via platform.ai.external_disconnect revokes the session immediately
                disc = await platform.call("platform.ai.external_disconnect", {"sessionId": mcp_sid})
                assert disc == {"sessionId": mcp_sid, "disconnected": True}
                assert (await platform.call("platform.ai.external_status"))["sessions"] == []

                async with httpx.AsyncClient(base_url=base, trust_env=False) as http:
                    rejected = await http.post(
                        "/mcp",
                        headers={
                            "Content-Type": "application/json",
                            "Accept": "application/json, text/event-stream",
                            "Mcp-Session-Id": mcp_sid,
                        },
                        json={"jsonrpc": "2.0", "id": 99, "method": "tools/list", "params": {}},
                    )
                    assert rejected.status_code == 404

    run(scenario())


def test_locked_mcp_endpoint_refuses_switching_and_cross_endpoint_session_reuse(tmp_path):
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from mcp.types import Implementation

    async def scenario():
        async with running(tmp_path, test_modules=("echo",)) as platform:
            base = f"http://127.0.0.1:{platform.port}"
            ws1 = await platform.workspace("One")
            ws2 = await platform.workspace("Two")
            url = f"{base}/mcp/workspaces/{ws1}"
            async with streamablehttp_client(url) as (read, write, get_session_id), ClientSession(
                read, write, client_info=Implementation(name="codex", version="0.2.0")
            ) as session:
                await session.initialize()
                mcp_sid = get_session_id()
                assert mcp_sid
                listed = {tool.name for tool in (await session.list_tools()).tools}
                assert "platform_mcp_status" in listed
                assert "platform_mcp_select_workspace" not in listed

                refused = await session.call_tool("platform_mcp_select_workspace", {"workspaceId": ws2})
                assert refused.isError
                assert json.loads(refused.content[0].text)["error"]["code"] == "permission_denied"

                async with httpx.AsyncClient(base_url=base, trust_env=False) as http:
                    cross_ws = await http.post(
                        f"/mcp/workspaces/{ws2}",
                        headers={
                            "Content-Type": "application/json",
                            "Accept": "application/json, text/event-stream",
                            "Mcp-Session-Id": mcp_sid,
                        },
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                    )
                    assert cross_ws.status_code == 403
                    assert cross_ws.json()["error"]["code"] == "permission_denied"

                    cross_unified = await http.post(
                        "/mcp",
                        headers={
                            "Content-Type": "application/json",
                            "Accept": "application/json, text/event-stream",
                            "Mcp-Session-Id": mcp_sid,
                        },
                        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                    )
                    assert cross_unified.status_code == 403

                    # Closing ws1 blocks POST with 404, but DELETE still cleans up the locked session.
                    await platform.call("platform.workspace.close", {"workspaceId": ws1})
                    post_closed = await http.post(
                        f"/mcp/workspaces/{ws1}",
                        headers={
                            "Content-Type": "application/json",
                            "Accept": "application/json, text/event-stream",
                            "Mcp-Session-Id": mcp_sid,
                        },
                        json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                    )
                    assert post_closed.status_code == 404
                    del_closed = await http.delete(
                        f"/mcp/workspaces/{ws1}",
                        headers={"Mcp-Session-Id": mcp_sid},
                    )
                    assert del_closed.status_code < 400
                    assert (await platform.call("platform.ai.external_status"))["sessions"] == []

    run(scenario())


def test_read_and_replay_preserves_http_disconnect():
    from host.ai import _read_and_replay

    async def scenario():
        events = iter([{"type": "http.disconnect"}])

        async def receive():
            return next(events)

        raw, replay = await _read_and_replay(receive)
        assert raw == b""
        assert await replay() == {"type": "http.disconnect"}

    run(scenario())


def test_mcp_instructions_include_workspace_rules_and_enabled_module_guides_and_docs(tmp_path):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    from tests.platform.harness import prepare

    async def scenario():
        root = prepare(tmp_path / "user" / "installed-modules", ("echo",))
        manifest = root / "echo" / "talyx.module.json"
        declaration = json.loads(manifest.read_text(encoding="utf-8"))
        declaration["ai"] = {
            "guide": "ABOUT.md",
            "docs": [{"topic": "indicators", "title": "Write indicators", "file": "docs/indicators.md"}],
        }
        manifest.write_text(json.dumps(declaration), encoding="utf-8")
        (root / "echo" / "ABOUT.md").write_text("---\nname: Echo\ndescription: Echo tools for diagnostics\n---\nBody", encoding="utf-8")
        (root / "echo" / "docs").mkdir()
        (root / "echo" / "docs" / "indicators.md").write_text("# Indicators\nGuide text", encoding="utf-8")

        async with running(tmp_path, test_modules=()) as platform:
            url = f"http://127.0.0.1:{platform.port}/mcp"
            async with streamablehttp_client(url) as (read, write, _), ClientSession(read, write) as session:
                init = await session.initialize()
                instructions = init.instructions or ""
                assert "platform_mcp_select_workspace" in instructions
                assert "platform_ai_guide" in instructions
                assert "echo" in instructions
                assert "Echo tools for diagnostics" in instructions
                assert "indicators (Write indicators)" in instructions

            await platform.host.disable("echo")
            async with streamablehttp_client(url) as (read, write, _), ClientSession(read, write) as session:
                init_after = await session.initialize()
                assert "Echo tools for diagnostics" not in (init_after.instructions or "")

    run(scenario())


def test_stale_unbound_mcp_sessions_are_pruned_while_recent_bound_sessions_stay(tmp_path):
    import httpx

    async def scenario():
        async with running(tmp_path) as platform:
            ws = await platform.workspace()
            headers = {"Accept": "application/json, text/event-stream"}
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{platform.port}", headers=headers) as http:
                r1 = await http.post("/mcp", json={
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "Probe", "version": "1.0"}},
                })
                stale_sid = r1.headers["mcp-session-id"]
                r2 = await http.post("/mcp", json={
                    "jsonrpc": "2.0", "id": 2, "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "Live", "version": "1.0"}},
                })
                bound_sid = r2.headers["mcp-session-id"]
                await http.post("/mcp", headers={"Mcp-Session-Id": bound_sid}, json={
                    "jsonrpc": "2.0", "method": "notifications/initialized",
                })
                await http.post("/mcp", headers={"Mcp-Session-Id": bound_sid}, json={
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "platform_mcp_select_workspace", "arguments": {"workspaceId": ws}},
                })

                # Age both by 10 minutes: unbound (5 min TTL) should expire; bound (24 h TTL) stays active.
                ten_min_ago = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
                platform.host.mcp.sessions[stale_sid]["lastActiveAt"] = ten_min_ago
                platform.host.mcp.sessions[bound_sid]["lastActiveAt"] = ten_min_ago

                status = await platform.call("platform.ai.external_status")
                assert [item["sessionId"] for item in status["sessions"]] == [bound_sid]
                stale_follow = await http.post("/mcp", headers={"Mcp-Session-Id": stale_sid}, json={
                    "jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {},
                })
                assert stale_follow.status_code == 404

    run(scenario())
