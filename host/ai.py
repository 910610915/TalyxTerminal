"""AI's way in: one tool catalog for AI clients inside TALYX and external ones (MCP), made from the contracts.

The catalog is every public action of every enabled module and of the platform, each with its effects. The
platform runs what AI calls and records the call; it refuses nothing by effect. Whether to ask the user first is
the AI client's own decision (its permission tier), which the effects let it make. One answer is at most
``ANSWER_LIMIT`` characters: a longer one is an error, never cut.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from datetime import UTC, datetime
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import quote, urlsplit

from talyx_sdk.errors import ContractError

ANSWER_LIMIT = 20_000
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_UNBOUND_IDLE_SECONDS = 300.0
_BOUND_IDLE_SECONDS = 86_400.0
_MCP_SELECT_WORKSPACE_TOOL = "platform_mcp_select_workspace"
_MCP_STATUS_TOOL = "platform_mcp_status"
_UNBOUND_ALLOWED_ACTIONS = frozenset({
    "platform.workspace.list_open",
    "platform.workspace.list",
    "platform.workspace.open",
    "platform.ai.catalog",
    "platform.ai.guide",
})


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _extract_client_info(raw_body: bytes) -> tuple[str | None, str | None]:
    if not raw_body:
        return None, None
    try:
        payload = json.loads(raw_body)
    except ValueError:
        return None, None
    messages = payload if isinstance(payload, list) else [payload]
    for msg in messages:
        if isinstance(msg, dict) and msg.get("method") == "initialize":
            params = msg.get("params")
            if isinstance(params, dict):
                info = params.get("clientInfo")
                if isinstance(info, dict):
                    name = info.get("name")
                    version = info.get("version")
                    clean_name = name.strip()[:80] if isinstance(name, str) and name.strip() else None
                    clean_version = version.strip()[:40] if isinstance(version, str) and version.strip() else None
                    return clean_name, clean_version
    return None, None


async def _read_and_replay(receive, limit: int = 4 * 1024 * 1024):
    """Read an ASGI HTTP request body once so we can inspect initialize clientInfo, then replay it downstream."""
    chunks: list[bytes] = []
    size = 0
    more = True
    while more:
        message = await receive()
        if message["type"] == "http.disconnect":
            replayed = False

            async def replay_disconnect():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return message
                return await receive()

            return b"", replay_disconnect
        chunk = message.get("body", b"")
        if chunk:
            size += len(chunk)
            if size > limit:
                prefix = b"".join(chunks) + chunk
                sent = False

                async def replay_overflow():
                    nonlocal sent
                    if not sent:
                        sent = True
                        return {"type": "http.request", "body": prefix, "more_body": message.get("more_body", False)}
                    return await receive()

                return b"", replay_overflow
            chunks.append(chunk)
        more = bool(message.get("more_body", False))
    full = b"".join(chunks)
    delivered = False

    async def replay():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": full, "more_body": False}
        return await receive()

    return full, replay


def _is_local_host_header(header: str) -> bool:
    raw = header.strip()
    if not raw or "@" in raw or "/" in raw or "\\" in raw:
        return False
    try:
        parsed = urlsplit(f"http://{raw}")
    except ValueError:
        return False
    if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        return False
    host = (parsed.hostname or "").lower()
    return host in _LOCAL_HOSTS


def _is_local_origin_header(origin: str) -> bool:
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in _LOCAL_HOSTS


def summary_paths(schema, definitions, seen=frozenset()):
    """Locate vocabulary Summary values without putting whole output schemas in the model's tool list."""
    if not isinstance(schema, dict):
        return
    if schema.get("x-talyx-vocabulary") == "https://talyx.local/vocab/v2#/$defs/Summary":
        yield ()
        return
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/") and ref not in seen:
        target = definitions.get(ref.removeprefix("#/$defs/"))
        if isinstance(target, dict):
            yield from summary_paths(target, definitions, seen | {ref})
    for kind in ("allOf", "anyOf", "oneOf"):
        for option in schema.get(kind, []):
            yield from summary_paths(option, definitions, seen)
    for key, child in schema.get("properties", {}).items():
        for path in summary_paths(child, definitions, seen):
            yield (key, *path)
    if isinstance(schema.get("additionalProperties"), dict):
        for path in summary_paths(schema["additionalProperties"], definitions, seen):
            yield ("*", *path)
    if isinstance(schema.get("items"), dict):
        for path in summary_paths(schema["items"], definitions, seen):
            yield ("*", *path)
    for item in schema.get("prefixItems", []):
        for path in summary_paths(item, definitions, seen):
            yield ("*", *path)


def output_fields(schema, definitions):
    """Summarise fields and units to two levels, including fields present in just one union branch."""
    found = {}

    def visit(node, path, depth, seen):
        ref = node.get("$ref")
        if ref and ref not in seen:
            target = definitions[ref.rsplit("/", 1)[1]]
            visit({**target, **{k: v for k,v in node.items() if k != "$ref"}}, path, depth, seen | {ref})
            return
        for key in ("anyOf", "oneOf", "allOf"):
            for branch in node.get(key, []):
                visit(branch, path, depth, seen)
        kind = node.get("type")
        if path and kind:
            item = found.setdefault(path, {"kinds": [], "unit": None})
            for t in kind if isinstance(kind, list) else [kind]:
                if t not in item["kinds"]:
                    item["kinds"].append(t)
            if node.get("x-unit"):
                item["unit"] = node["x-unit"]
        if depth < 2:
            for name, child in node.get("properties", {}).items():
                visit(child, f"{path}.{name}" if path else name, depth + 1, seen)
            if isinstance(node.get("items"), dict):
                visit(node["items"], path + "[]", depth, seen)

    visit(schema, "", 0, set())
    return [{"name": key, "type": "|".join(value["kinds"]), "unit": value["unit"]} for key, value in found.items()]


def tool_name(capability: str) -> str:
    return capability.replace(".", "_")


def capture_content(file: dict, data_dir: Path) -> str:
    folder = (data_dir / "platform" / "captures").resolve()
    path = Path(file["path"]).resolve()
    if path.parent != folder or path.suffix != ".png":
        raise ContractError("invalid_output", "The window returned an invalid capture reference")  # i18n: ignore (AI contract)
    return base64.b64encode(path.read_bytes()).decode("ascii")


def annotations(effects: list[str]) -> dict:
    """Effects as MCP's standard tool annotations."""
    return {"readOnlyHint": effects == ["read"], "destructiveHint": "delete" in effects or "funds" in effects,
            "idempotentHint": effects == ["read"], "openWorldHint": "external" in effects or "funds" in effects}


def tool_schema(schema: dict, definitions: dict) -> dict:
    """An action's input as a tool takes it: the object itself at the top (MCP wants ``type: object`` there) and only
    the shared definitions it refers to. With all of its module's definitions repeated in every tool, the catalog was
    19 MB (one module alone 14 MB): more than a frame carries, and far more than any client reads."""
    body = dict(schema)
    while "$ref" in body:
        reference = body.pop("$ref")
        body = {**definitions[reference.removeprefix("#/$defs/")], **body}
    # A union of input models: each branch is an object, and so is the input.
    body.setdefault("type", "object")
    used, stack = set(), [body]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            reference = item.get("$ref")
            if isinstance(reference, str) and reference.startswith("#/$defs/") and reference[8:] not in used:
                used.add(reference[8:])
                stack.append(definitions[reference[8:]])
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return {**body, "$defs": {name: definitions[name] for name in sorted(used)}} if used else body


class AI:
    def __init__(self, host):
        self.host = host
        self._catalog: tuple[int, dict] | None = None

    def _entries(self) -> dict:
        """Index the declarations once per catalog change for internal clients and MCP."""
        version = self.host.catalog_version
        if self._catalog is None or self._catalog[0] != version:
            tools, modules, hidden = [], [], set()
            for owner, contract in self.host.contracts():
                start = len(tools)
                for name, spec in contract["actions"].items():
                    full_name = f"{owner}.{name}"
                    if "callers" in spec and "ai" not in spec["callers"]:
                        hidden.update((full_name, tool_name(full_name)))
                        continue
                    schema = tool_schema(spec["input"], contract["$defs"])
                    description = spec["description"]
                    if full_name == "platform.panels.open":
                        panels = [f'{panel["title"]}: {json.dumps({"type": f"{item.id}.{key}"}, ensure_ascii=False)}'
                                  f' — {panel.get("description") or item.manifest["name"]}'
                                  for item in self.host.catalog.modules.values() if item.enabled
                                  for key, panel in item.manifest.get("panels", {}).items()
                                  if panel.get("visibility") != "private"]
                        description += "\n" + "\n".join(panels)
                    tools.append({"name": full_name, "description": description,
                                  "effects": spec["effects"], "task": spec["task"], "input": schema,
                                  "examples": spec.get("examples", []), "errors": spec.get("errors", []),
                                  "effectBranches": spec.get("effectBranches"), "target": spec.get("target"),
                                  "summaryPaths": [list(path) for path in sorted(set(summary_paths(spec["output"], contract["$defs"])))]})
                item = self.host.catalog.modules.get(owner)
                guide = item.guide if item else None
                modules.append({"module": owner, "name": item.manifest["name"] if item else "TALYX",
                                "description": item.manifest.get("description", "") if item else "Workspace and platform services.",
                                "actions": len(tools) - start,
                                "guide": {key: guide[key] for key in ("name", "description")} if guide else None,
                                "docs": [{"topic": topic, "title": doc["title"]}
                                         for topic, doc in (item.docs if item else {}).items()]})
            names = [tool_name(tool["name"]) for tool in tools]
            if len(names) != len(set(names)):
                raise ContractError("internal", "Two actions map to the same AI tool name")  # i18n: ignore (AI contract)
            self._catalog = (version, {"tools": tools, "modules": modules, "hidden": hidden})
        return self._catalog[1]

    def catalog(self, module: str | None = None, cursor: int = 0) -> dict:
        entries = self._entries()
        if module is None:
            key, items = "modules", entries["modules"]
        else:
            key = "tools"
            items = [tool for tool in entries[key] if tool["name"].partition(".")[0] == module]
        page = {"version": self.host.catalog_version, key: [], "nextCursor": None}
        size = len(json.dumps(page, ensure_ascii=False)) + 32
        for index in range(cursor, len(items)):
            length = len(json.dumps(items[index], ensure_ascii=False, separators=(",", ":"))) + 1
            if size + length > ANSWER_LIMIT:
                if not page[key]:
                    raise ContractError("too_large", "A single declaration exceeds the AI catalog page size")  # i18n: ignore (AI contract)
                page["nextCursor"] = index
                break
            page[key].append(items[index])
            size += length
        return page

    def detail(self, action: str, module: str | None = None) -> dict:
        tool = self.find(action if not module or action.startswith(module + ".") else f"{module}.{action}")
        owner, name = tool["name"].split(".", 1)
        contract = dict(self.host.contracts())[owner]
        return {**tool, "outputFields": output_fields(contract["actions"][name]["output"], contract["$defs"])}

    def guide(self, module: str, topic: str | None, cursor: int) -> dict:
        """The module's guide, or with ``topic`` one of its authoring docs."""
        item = self.host.catalog.get(module)
        if not item.enabled or not item.guide:
            raise ContractError("unavailable", f"{module} has no enabled AI guide; read the module catalog")  # i18n: ignore (AI contract)
        if topic is None:
            text = item.guide["text"]
        elif topic in item.docs:
            text = item.docs[topic]["text"]
        else:
            raise ContractError("not_found", f"{module} has no doc {topic}; its docs are "  # i18n: ignore (AI contract)
                                             f"{', '.join(item.docs) or 'none'}")
        stop = min(len(text), cursor + ANSWER_LIMIT - 256)
        while len(json.dumps(text[cursor:stop], ensure_ascii=False)) > ANSWER_LIMIT - 256:
            stop = cursor + (stop - cursor) // 2
        return {"text": text[cursor:stop], "nextCursor": stop if stop < len(text) else None}

    def find(self, name: str) -> dict:
        entries = self._entries()
        if name in entries["hidden"]:
            raise ContractError("permission_denied", f"{name} does not accept AI calls")  # i18n: ignore (AI contract)
        for tool in entries["tools"]:
            if tool["name"] == name or tool_name(tool["name"]) == name:
                return tool
        raise ContractError("unknown_capability", f"No action {name}; read the catalog again")  # i18n: ignore (AI contract)

    async def call(self, caller: dict, value: dict) -> object:
        """An AI client inside TALYX calls an action as AI in one workspace."""
        if caller["origin"] != "module":
            raise ContractError("permission_denied", "ai.call is for an AI client module")  # i18n: ignore (AI contract)
        ai_caller = {"origin": "ai", "module": caller["module"], "workspaceId": value["workspaceId"],
                     "ai": {"client": value["client"], "conversation": value.get("conversation")}}
        call_id = self.host.router.next_id()
        try:
            result = await self.invoke(ai_caller, value["action"], value["input"], call_id=call_id)
        except ContractError as error:
            error.call_id = call_id
            raise
        return {"result": result, "callId": call_id}

    async def invoke(self, caller: dict, action: str, value, *, call_id: str | None = None) -> object:
        tool = self.find(action)
        if tool["name"] not in _UNBOUND_ALLOWED_ACTIONS or caller.get("workspaceId") is not None:
            self.host.workspaces.require(caller["workspaceId"])
        body = await self.host.internal.call_raw(caller, tool["name"], value, host_id=call_id)
        size = len(body.decode("utf-8"))
        if size > ANSWER_LIMIT:
            message = f"The answer has {size} characters; AI reads at most {ANSWER_LIMIT} at a time."
            if tool["effects"] != ["read"]:
                raise ContractError("too_large", f"The action executed, but its answer was too large to deliver. Read the result before retrying. {message}",  # i18n: ignore (AI contract)
                                    {"limit": ANSWER_LIMIT}, execution="unknown", effects="may_have_occurred")
            raise ContractError("too_large", f"{message} Ask for a smaller page.", {"limit": ANSWER_LIMIT}, execution="failed")  # i18n: ignore (AI contract)
        return json.loads(body)


class MCP:
    """Streamable HTTP MCP at ``/mcp`` (session-bound workspace) and ``/mcp/workspaces/<workspaceId>`` (locked)."""

    def __init__(self, ai: AI):
        from mcp import types
        from mcp.server.lowlevel import Server
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

        self.ai, self.types = ai, types
        self.server = Server("TALYX", version="0.5.0", instructions=self._base_instructions())
        self.manager = StreamableHTTPSessionManager(self.server, json_response=True)
        self.sessions: dict[str, dict] = {}
        self._register()

    @staticmethod
    def _base_instructions() -> str:
        return "\n".join([
            "You are connected to TALYX over MCP. Tools are TALYX's platform and enabled modules' public actions; "
            "each declares its effects in _meta['talyx/effects'] (read, write, delete, code, external, funds).",
            "",
            "Workspace rules:",
            "- On /mcp (unified mode), every new session starts without a bound workspace. Before calling workspace "
            "tools, inspect available workspaces with platform_mcp_status (or platform_workspace_list_open / "
            "platform_workspace_list), ask the user to confirm which workspace to work in — even when only one "
            "workspace is open — and bind it with platform_mcp_select_workspace (opening a saved or new workspace with "
            "platform_workspace_open first if needed).",
            "- Ask the user before switching to a different workspace with platform_mcp_select_workspace.",
            "- On /mcp/workspaces/<workspaceId>, the session is locked to that workspace and cannot switch.",
            "",
            "Module guides and authoring docs:",
            "- Use platform_ai_catalog to inspect module actions and schemas, and call platform_ai_guide "
            '({"module": "<id>"} for a module guide, or {"module": "<id>", "topic": "<topic>"} for an authoring doc) '
            "BEFORE writing indicators, strategies, factors, models, notebooks, or modules so you follow TALYX's APIs.",
        ])

    def build_instructions(self) -> str:
        lines = [self._base_instructions()]
        modules = [item for item in self.ai._entries()["modules"] if item["module"] != "platform"]
        if modules:
            lines.append("")
            lines.append("Enabled modules:")
            for item in modules:
                summary = (item["guide"]["description"] if item["guide"] else item["description"]) or item["name"]
                entry = f"- {item['module']} ({item['name']}): {summary}"
                extras = []
                if item["guide"]:
                    extras.append("guide available")
                if item["docs"]:
                    topics = ", ".join(f"{doc['topic']} ({doc['title']})" for doc in item["docs"])
                    extras.append(f"docs: {topics}")
                if extras:
                    entry += f" [{'; '.join(extras)}]"
                lines.append(entry)
        return "\n".join(lines)

    def refresh_instructions(self) -> None:
        self.server.instructions = self.build_instructions()

    def _expired_session_ids(self, now: datetime | None = None) -> list[str]:
        current = now or datetime.now(UTC)
        expired: list[str] = []
        for session_id, record in self.sessions.items():
            limit = _UNBOUND_IDLE_SECONDS if record["workspaceId"] is None else _BOUND_IDLE_SECONDS
            try:
                last_active = datetime.fromisoformat(record["lastActiveAt"])
            except ValueError:
                expired.append(session_id)
                continue
            if (current - last_active).total_seconds() >= limit:
                expired.append(session_id)
        return expired

    def _prune_sessions(self) -> None:
        instances = getattr(self.manager, "_server_instances", None)
        if not isinstance(instances, dict):
            return
        for session_id in list(self.sessions):
            transport = instances.get(session_id)
            if transport is None or getattr(transport, "is_terminated", False):
                self.sessions.pop(session_id, None)

    async def _prune_stale_sessions(self) -> None:
        self._prune_sessions()
        instances = getattr(self.manager, "_server_instances", None)
        for session_id in self._expired_session_ids():
            self.sessions.pop(session_id, None)
            transport = instances.get(session_id) if isinstance(instances, dict) else None
            if transport is not None:
                await self.manager._discard_session(session_id, transport)

    def _session_caller(self, record: dict) -> dict:
        return {
            "origin": "ai",
            "module": None,
            "workspaceId": record["workspaceId"],
            "ai": {"client": record["client"], "conversation": record["sessionId"]},
        }

    def _scope_session(self) -> tuple[dict, dict | None]:
        request = self.server.request_context.request
        return request.scope["talyx.caller"], request.scope.get("talyx.mcp_session")

    async def _workspace_choices(self) -> dict:
        open_list = [
            {
                "workspaceId": item["workspaceId"],
                "name": item["name"],
                "snapshotId": item["snapshotId"],
                "hasWindow": item["hasWindow"],
                "unsaved": item["unsaved"],
            }
            for item in self.ai.host.workspaces.list_open()
        ]
        saved_payload = await self.ai.host.workspaces.list_saved()
        saved_list = [
            {"snapshotId": item["snapshotId"], "workspaceId": item["workspaceId"], "name": item["name"]}
            for item in saved_payload["saved"]
        ]
        return {"openWorkspaces": open_list, "savedWorkspaces": saved_list}

    def _mcp_control_tools(self, mode: str) -> list:
        types = self.types
        status_tool = types.Tool(
            name=_MCP_STATUS_TOOL,
            description="Inspect this MCP session's workspace binding and list currently open and saved TALYX workspaces.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
            annotations=types.ToolAnnotations(**annotations(["read"])),
            _meta={"talyx/effects": ["read"]},
        )
        if mode == "locked":
            return [status_tool]
        select_tool = types.Tool(
            name=_MCP_SELECT_WORKSPACE_TOOL,
            description=(
                "Bind this unified MCP session to an open TALYX workspace. Always confirm with the user before "
                "binding or switching workspaces (even when only one workspace is open)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "workspaceId": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 200,
                        "description": "ID of an open workspace to bind this MCP session to.",
                    },
                },
                "required": ["workspaceId"],
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(**annotations(["write"])),
            _meta={"talyx/effects": ["write"]},
        )
        return [status_tool, select_tool]

    async def _handle_status(self, session_record: dict | None, caller: dict) -> dict:
        choices = await self._workspace_choices()
        ws_id = session_record["workspaceId"] if session_record is not None else caller.get("workspaceId")
        open_map = {item["workspaceId"]: item for item in choices["openWorkspaces"]}
        return {
            "sessionId": session_record["sessionId"] if session_record is not None else caller.get("ai", {}).get("conversation"),
            "mode": session_record["mode"] if session_record is not None else "locked",
            "workspaceId": ws_id,
            "workspaceName": open_map[ws_id]["name"] if ws_id in open_map else None,
            "workspaceOpen": bool(ws_id and ws_id in open_map),
            **choices,
        }

    async def _handle_select_workspace(self, session_record: dict | None, arguments) -> dict:
        if session_record is None or session_record["mode"] == "locked":
            bound = session_record["workspaceId"] if session_record is not None else None
            raise ContractError(
                "permission_denied",
                "This MCP session is locked to a single workspace and cannot switch workspaces. Connect to /mcp instead.",  # i18n: ignore (AI contract)
                {"workspaceId": bound},
            )
        if not isinstance(arguments, dict):
            raise ContractError("invalid_input", "Arguments must be an object with workspaceId")  # i18n: ignore (AI contract)
        workspace_id = arguments.get("workspaceId")
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise ContractError("invalid_input", "workspaceId must be a non-empty string")  # i18n: ignore (AI contract)
        workspace_id = workspace_id.strip()
        if not self.ai.host.workspaces.is_open(workspace_id):
            raise ContractError(
                "target_gone",
                f"Workspace {workspace_id} is not open. Open it with platform_workspace_open first or choose an open workspace.",  # i18n: ignore (AI contract)
                {"workspaceId": workspace_id, **await self._workspace_choices()},
            )
        record = self.ai.host.workspaces.require(workspace_id)
        session_record["workspaceId"] = workspace_id
        session_record["lastActiveAt"] = _now_iso()
        return {
            "workspaceId": workspace_id,
            "name": record["name"],
            "mode": session_record["mode"],
        }

    async def disconnect_session(self, session_id: str) -> bool:
        self._prune_sessions()
        removed = self.sessions.pop(session_id, None)
        instances = getattr(self.manager, "_server_instances", None)
        transport = instances.get(session_id) if isinstance(instances, dict) else None
        if transport is not None:
            await self.manager._discard_session(session_id, transport)
        return removed is not None or transport is not None

    async def external_status(self) -> dict:
        await self._prune_stale_sessions()
        host = self.ai.host
        port = host.config.port
        unified_url = f"http://127.0.0.1:{port}/mcp"
        json_config = json.dumps(
            {"mcpServers": {"talyx": {"type": "http", "url": unified_url}}},
            indent=2,
            ensure_ascii=False,
        )
        stdio_command = sys.executable
        stdio_args = ["-B", "-m", "host.mcp_bridge", "--data-dir", str(host.config.data_dir)]
        stdio_json_config = json.dumps(
            {"mcpServers": {"talyx": {"command": stdio_command, "args": stdio_args}}},
            indent=2,
            ensure_ascii=False,
        )
        open_workspaces = host.workspaces.list_open()
        ws_names = {item["workspaceId"]: item["name"] for item in open_workspaces}
        workspaces = [
            {
                "workspaceId": item["workspaceId"],
                "name": item["name"],
                "url": f"http://127.0.0.1:{port}/mcp/workspaces/{quote(item['workspaceId'], safe='')}",
            }
            for item in open_workspaces
        ]
        sessions = []
        for item in sorted(self.sessions.values(), key=lambda s: s["lastActiveAt"], reverse=True):
            ws_id = item["workspaceId"]
            ws_open = bool(ws_id is not None and ws_id in ws_names)
            sessions.append({
                "sessionId": item["sessionId"],
                "client": item["client"],
                "clientVersion": item["clientVersion"],
                "mode": item["mode"],
                "workspaceId": ws_id,
                "workspaceName": ws_names.get(ws_id) if ws_open else None,
                "workspaceOpen": ws_open,
                "connectedAt": item["connectedAt"],
                "lastActiveAt": item["lastActiveAt"],
            })
        return {
            "port": port,
            "unifiedUrl": unified_url,
            "jsonConfig": json_config,
            "stdioCommand": stdio_command,
            "stdioArgs": stdio_args,
            "stdioJsonConfig": stdio_json_config,
            "workspaces": workspaces,
            "sessions": sessions,
        }

    def _register(self):
        types = self.types

        @self.server.list_tools()
        async def list_tools():
            _, session_record = self._scope_session()
            mode = session_record["mode"] if session_record is not None else "locked"
            tools = [types.Tool(name=tool_name(tool["name"]), description=tool["description"],
                                inputSchema=tool["input"], annotations=types.ToolAnnotations(**annotations(
                                    tool["effects"])), _meta={"talyx/effects": tool["effects"]})
                     for tool in self.ai._entries()["tools"]]
            return [*self._mcp_control_tools(mode), *tools]

        @self.server.call_tool(validate_input=False)
        async def call_tool(name, arguments):
            caller, session_record = self._scope_session()
            if session_record is not None:
                session_record["lastActiveAt"] = _now_iso()
            args = {} if arguments is None else arguments
            try:
                invoked_tool_name: str | None = None
                if name == _MCP_STATUS_TOOL:
                    value = await self._handle_status(session_record, caller)
                elif name == _MCP_SELECT_WORKSPACE_TOOL:
                    value = await self._handle_select_workspace(session_record, args)
                else:
                    tool = self.ai.find(name)
                    invoked_tool_name = tool["name"]
                    ws_id = session_record["workspaceId"] if session_record is not None else caller.get("workspaceId")
                    if invoked_tool_name not in _UNBOUND_ALLOWED_ACTIONS:
                        if ws_id is None:
                            raise ContractError(  # i18n: ignore (AI contract)
                                "workspace_required",
                                "No workspace is bound to this MCP session yet. Ask the user which workspace to use (even if only one is open) and call platform_mcp_select_workspace first.",  # i18n: ignore (AI contract)
                                await self._workspace_choices(),
                            )
                        if not self.ai.host.workspaces.is_open(ws_id):
                            if session_record is not None and session_record["mode"] == "locked":
                                raise ContractError(  # i18n: ignore (AI contract)
                                    "target_gone",
                                    f"Workspace {ws_id} is no longer open.",  # i18n: ignore (AI contract)
                                    {"workspaceId": ws_id},
                                )
                            raise ContractError(  # i18n: ignore (AI contract)
                                "target_gone",
                                f"Bound workspace {ws_id} is no longer open. Ask the user whether to reopen it or switch workspaces, then call platform_mcp_select_workspace.",  # i18n: ignore (AI contract)
                                {"workspaceId": ws_id, **await self._workspace_choices()},
                            )
                        invoke_caller = {**caller, "workspaceId": ws_id}
                    else:
                        effective_ws = ws_id if (ws_id and self.ai.host.workspaces.is_open(ws_id)) else None
                        invoke_caller = {**caller, "workspaceId": effective_ws}
                    value = await self.ai.invoke(invoke_caller, invoked_tool_name, args)
                if invoked_tool_name == "platform.panels.capture":
                    data = await asyncio.to_thread(capture_content, value, self.ai.host.config.data_dir)
                    return types.CallToolResult(content=[types.ImageContent(type="image", mimeType="image/png", data=data)])
                return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(
                    value, ensure_ascii=False, separators=(",", ":")))], isError=False)
            except ContractError as error:
                return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(
                    {"error": error.to_dict()}, ensure_ascii=False))], isError=True)

    async def __call__(self, scope, receive, send):
        from starlette.requests import Request
        from starlette.responses import JSONResponse

        request = Request(scope, receive)
        host_header = request.headers.get("host")
        if not host_header or not _is_local_host_header(host_header):
            error = ContractError("permission_denied", "MCP only accepts localhost Host headers")  # i18n: ignore (AI contract)
            await JSONResponse({"error": error.to_dict()}, status_code=403)(scope, receive, send)
            return
        origin_header = request.headers.get("origin")
        if origin_header is not None and not _is_local_origin_header(origin_header):
            error = ContractError("permission_denied", "MCP refuses cross-site Origin requests")  # i18n: ignore (AI contract)
            await JSONResponse({"error": error.to_dict()}, status_code=403)(scope, receive, send)
            return
        sec_fetch_site = request.headers.get("sec-fetch-site")
        if sec_fetch_site is not None and sec_fetch_site.strip().lower() not in {"none", "same-origin", "same-site"}:
            error = ContractError("permission_denied", "MCP refuses cross-site requests")  # i18n: ignore (AI contract)
            await JSONResponse({"error": error.to_dict()}, status_code=403)(scope, receive, send)
            return
        try:
            is_loopback = bool(request.client and ip_address(request.client.host).is_loopback)
        except ValueError:
            is_loopback = False
        if not is_loopback:
            error = ContractError("permission_denied", "MCP only accepts this machine")  # i18n: ignore (AI contract)
            await JSONResponse({"error": error.to_dict()}, status_code=403)(scope, receive, send)
            return

        workspace_param = (scope.get("path_params") or {}).get("workspace_id")
        session_id = request.headers.get("mcp-session-id")
        session_record: dict | None = self.sessions.get(session_id) if session_id else None
        is_locked_delete = (
            request.method == "DELETE"
            and session_record is not None
            and session_record["mode"] == "locked"
            and session_record["workspaceId"] == workspace_param
        )
        if workspace_param is not None and not is_locked_delete and not self.ai.host.workspaces.is_open(workspace_param):
            error = ContractError("target_gone", f"Workspace {workspace_param} is not open")  # i18n: ignore (AI contract)
            await JSONResponse({"error": error.to_dict()}, status_code=404)(scope, receive, send)
            return

        client_name: str | None = None
        client_version: str | None = None
        forward_receive = receive

        if session_id:
            if session_record is not None:
                if session_record["mode"] == "locked" and workspace_param != session_record["workspaceId"]:
                    error = ContractError("permission_denied", "This MCP session is locked to a different workspace")  # i18n: ignore (AI contract)
                    await JSONResponse({"error": error.to_dict()}, status_code=403)(scope, receive, send)
                    return
                if session_record["mode"] == "unified" and workspace_param is not None:
                    error = ContractError("permission_denied", "Use /mcp for this unified MCP session")  # i18n: ignore (AI contract)
                    await JSONResponse({"error": error.to_dict()}, status_code=403)(scope, receive, send)
                    return
                session_record["lastActiveAt"] = _now_iso()
                caller = self._session_caller(session_record)
            else:
                fallback_name = (request.headers.get("user-agent") or "MCP client")[:80]
                caller = {"origin": "ai", "module": None, "workspaceId": workspace_param,
                          "ai": {"client": fallback_name, "conversation": session_id}}
        else:
            self.refresh_instructions()
            if request.method == "POST":
                raw_body, forward_receive = await _read_and_replay(receive)
                client_name, client_version = _extract_client_info(raw_body)
            resolved_name = client_name or (request.headers.get("user-agent") or "MCP client")[:80] or "MCP client"
            caller = {"origin": "ai", "module": None, "workspaceId": workspace_param,
                      "ai": {"client": resolved_name, "conversation": None}}

        response_status: int | None = None
        created_session_id: str | None = None
        registered_session = False

        async def capture_send(message):
            nonlocal response_status, created_session_id, registered_session
            if message["type"] == "http.response.start":
                response_status = message.get("status")
                for key, value in message.get("headers", []):
                    if key.lower() == b"mcp-session-id":
                        created_session_id = value.decode("latin-1")
                        break
                if not session_id and created_session_id and response_status is not None and response_status < 400:
                    # Register BEFORE sending response headers so fast follow-up requests never race ahead of self.sessions.
                    self._prune_sessions()
                    now = _now_iso()
                    resolved_name = client_name or (request.headers.get("user-agent") or "MCP client")[:80] or "MCP client"
                    self.sessions[created_session_id] = {
                        "sessionId": created_session_id,
                        "client": resolved_name,
                        "clientVersion": client_version,
                        "mode": "locked" if workspace_param is not None else "unified",
                        "workspaceId": workspace_param,
                        "connectedAt": now,
                        "lastActiveAt": now,
                    }
                    registered_session = True
            await send(message)

        try:
            await self.manager.handle_request(
                {**scope, "talyx.caller": caller, "talyx.mcp_session": session_record},
                forward_receive,
                capture_send,
            )
        finally:
            if registered_session and created_session_id:
                instances = getattr(self.manager, "_server_instances", None)
                if isinstance(instances, dict) and created_session_id not in instances:
                    self.sessions.pop(created_session_id, None)
            elif session_id and (request.method == "DELETE" or response_status == 404):
                self.sessions.pop(session_id, None)
