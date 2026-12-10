"""Unit tests for the local stdio <-> Streamable HTTP MCP bridge (host.mcp_bridge)."""

from __future__ import annotations

import io
import json

import httpx

from host.mcp_bridge import (
    NOT_RUNNING_MESSAGE,
    SESSION_ENDED_MESSAGE,
    STARTING_MESSAGE,
    HostStartingError,
    MCPStdioBridge,
)


def test_bridge_returns_readable_error_when_talyx_not_running(tmp_path):
    bridge = MCPStdioBridge(tmp_path, discover=lambda _root: None)
    try:
        replies = bridge.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert len(replies) == 1
        assert replies[0]["id"] == 1
        assert replies[0]["error"]["message"] == NOT_RUNNING_MESSAGE

        # Notifications without an id emit nothing.
        assert bridge.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) == []
    finally:
        bridge.close()


def test_bridge_reports_starting_state_clearly(tmp_path):
    def starting(_root):
        raise HostStartingError(STARTING_MESSAGE)

    bridge = MCPStdioBridge(tmp_path, discover=starting)
    try:
        replies = bridge.handle_message({"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {}})
        assert replies == [{"jsonrpc": "2.0", "id": "init", "error": {"code": -32000, "message": STARTING_MESSAGE}}]
    finally:
        bridge.close()


def test_bridge_discovers_dynamic_port_forwards_requests_and_deletes_on_close(tmp_path):
    seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), request.headers.get("mcp-session-id")))
        if request.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "initialize":
            return httpx.Response(
                200,
                headers={"mcp-session-id": "sess-1", "content-type": "application/json"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"serverInfo": {"name": "TALYX"}}},
            )
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if body["method"] == "tools/list":
            sse = 'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"tools":[]}}\n\n'
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)
        raise AssertionError(f"unexpected request {body}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    bridge = MCPStdioBridge(tmp_path, discover=lambda _root: (4321, 19123), client=client)
    try:
        init_replies = bridge.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init_replies == [{"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "TALYX"}}}]
        assert bridge.session_id == "sess-1"

        notif_replies = bridge.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert notif_replies == []

        list_replies = bridge.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert list_replies == [{"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}]
    finally:
        bridge.close()
        client.close()

    assert seen == [
        ("POST", "http://127.0.0.1:19123/mcp", None),
        ("POST", "http://127.0.0.1:19123/mcp", "sess-1"),
        ("POST", "http://127.0.0.1:19123/mcp", "sess-1"),
        ("DELETE", "http://127.0.0.1:19123/mcp", "sess-1"),
    ]


def test_bridge_recovers_automatically_after_host_restarts_on_new_port(tmp_path):
    current = {"instance": (100, 19001)}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(request.content.decode("utf-8"))
        if request.url.port == 19001:
            if body["method"] == "initialize":
                return httpx.Response(
                    200,
                    headers={"mcp-session-id": "old-sess", "content-type": "application/json"},
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}},
                )
            # Simulate old Host stopped after restart onto new port.
            raise httpx.ConnectError("connection refused", request=request)
        if request.url.port == 19002:
            if body["method"] == "initialize":
                return httpx.Response(
                    200,
                    headers={"mcp-session-id": "new-sess", "content-type": "application/json"},
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}},
                )
            if body["method"] == "notifications/initialized":
                return httpx.Response(202)
            assert request.headers.get("mcp-session-id") == "new-sess"
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"recovered": True}},
            )
        raise AssertionError(f"unexpected port {request.url.port}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    bridge = MCPStdioBridge(tmp_path, discover=lambda _root: current["instance"], client=client)
    try:
        bridge.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "codex"}}})
        assert bridge.session_id == "old-sess"

        current["instance"] = (200, 19002)
        replies = bridge.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert replies == [{"jsonrpc": "2.0", "id": 2, "result": {"recovered": True}}]
        assert bridge.port == 19002
        assert bridge.session_id == "new-sess"
    finally:
        bridge.close()
        client.close()


def test_bridge_does_not_bypass_explicit_disconnect_on_same_host(tmp_path):
    current = {"instance": (100, 19001)}
    seen: list[tuple[int | None, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(request.content.decode("utf-8"))
        seen.append((request.url.port, body["method"], request.headers.get("mcp-session-id")))
        if request.url.port == 19001:
            if body["method"] == "initialize":
                return httpx.Response(
                    200,
                    headers={"mcp-session-id": "sess-1", "content-type": "application/json"},
                    json={"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}},
                )
            return httpx.Response(404, text="Session not found")
        if body["method"] == "initialize":
            return httpx.Response(
                200,
                headers={"mcp-session-id": "sess-2", "content-type": "application/json"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}},
            )
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"jsonrpc": "2.0", "id": body["id"], "result": {"restarted": True}},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    bridge = MCPStdioBridge(tmp_path, discover=lambda _root: current["instance"], client=client)
    try:
        bridge.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        replies = bridge.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert replies == [{"jsonrpc": "2.0", "id": 2, "error": {"code": -32000, "message": SESSION_ENDED_MESSAGE}}]
        assert bridge.session_id is None

        # A follow-up request on the same disconnected Host must not send a sessionless POST.
        count_before = len(seen)
        again = bridge.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
        assert again == [{"jsonrpc": "2.0", "id": 3, "error": {"code": -32000, "message": SESSION_ENDED_MESSAGE}}]
        assert len(seen) == count_before

        # Once the Host restarts onto a new instance, the bridge recovers automatically.
        current["instance"] = (200, 19002)
        recovered = bridge.handle_message({"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}})
        assert recovered == [{"jsonrpc": "2.0", "id": 4, "result": {"restarted": True}}]
        assert bridge.session_id == "sess-2"
    finally:
        bridge.close()
        client.close()


def test_bridge_preserves_session_across_transient_keepalive_drop(tmp_path):
    init_calls = 0
    tool_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal init_calls, tool_attempts
        if request.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "initialize":
            init_calls += 1
            return httpx.Response(
                200,
                headers={"mcp-session-id": "sess-keep", "content-type": "application/json"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}},
            )
        tool_attempts += 1
        assert request.headers.get("mcp-session-id") == "sess-keep"
        if tool_attempts == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response", request=request)
        sse_bytes = 'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"workspace":"工作区"}}\n\n'.encode()
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_bytes)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    bridge = MCPStdioBridge(tmp_path, discover=lambda _root: (100, 19001), client=client)
    try:
        bridge.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        replies = bridge.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {}})
        assert replies == [{"jsonrpc": "2.0", "id": 2, "result": {"workspace": "工作区"}}]
        assert init_calls == 1
        assert bridge.session_id == "sess-keep"
    finally:
        bridge.close()
        client.close()


def test_bridge_serve_handles_utf8_bom_invalid_json_and_broken_pipe(tmp_path):
    bridge = MCPStdioBridge(tmp_path, workspace_id="ws-1", discover=lambda _root: None)
    stdin = io.BytesIO(
        b"\xef\xbb\xbfnot-json\n"
        + json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "工作区"}}, ensure_ascii=False).encode("utf-8")
        + b"\n"
    )
    stdout = io.BytesIO()
    try:
        bridge.serve(stdin, stdout)
    finally:
        bridge.close()

    lines = [json.loads(line) for line in stdout.getvalue().decode("utf-8").splitlines()]
    assert lines[0]["error"]["code"] == -32700
    assert lines[1]["id"] == 7
    assert lines[1]["error"]["message"] == NOT_RUNNING_MESSAGE

    class BrokenStdout(io.BytesIO):
        def write(self, _b):
            raise BrokenPipeError

    bridge2 = MCPStdioBridge(tmp_path, discover=lambda _root: None)
    try:
        bridge2.serve(io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'), BrokenStdout())
    finally:
        bridge2.close()
