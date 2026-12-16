"""Platform tasks, AI catalog/MCP, code-run, and UI place declarations."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Literal

from pydantic import Field
from talyx_sdk.declare import EffectBranches, FieldPath, Model

from ... import changes
from .. import services as s
from ._common import Empty, Json, WorkspaceRef, module
from .workspaces import PanelTarget

# ── tasks ────────────────────────────────────────────────────────────────────

class TaskStart(Model):
    action: str


class TaskId(Model):
    taskId: str


class Task(Model):
    taskId: str
    action: str
    module: str
    workspaceId: str | None
    state: Literal["running", "completed", "failed", "cancelled"]
    progress: Json = None
    result: Json = None
    error: dict[str, Json] | None = None


@module.action("tasks.start", effects=["write"], callers=["module"])
async def tasks_start(input: TaskStart, call) -> TaskId:
    """(Module SDKs) record a long task of one of the caller's task actions."""
    return s.HOST.tasks.start(call.caller, input.action)


@module.action("tasks.get", effects=["read"], examples=[{"taskId": "task-1"}])
async def tasks_get(input: TaskId, call) -> Task:
    """A long task's state, progress and, once finished, its result or error."""
    return s.HOST.tasks.get(input.taskId)


@module.action("tasks.cancel", effects=["write"], examples=[{"taskId": "task-1"}])
async def tasks_cancel(input: TaskId, call) -> Task:
    """Cancel a running long task."""
    return await s.HOST.tasks.cancel(input.taskId)


# ── AI ───────────────────────────────────────────────────────────────────────

class Tool(Model):
    name: str = Field(description="The capability name, module.action")
    description: str
    effects: list[str]
    task: bool
    input: dict[str, Json]
    examples: list[dict[str, Json]]
    errors: list[str]
    effectBranches: EffectBranches | None
    target: FieldPath | None = Field(description="Input field naming the object an action without effect branches acts on.")
    summaryPaths: list[list[str]] = Field(default_factory=list, description="Output paths to vocabulary Summary values; * selects array elements.")


class OutputField(Model):
    name: str
    type: str
    unit: str | None = None


class ActionDetail(Tool):
    outputFields: list[OutputField]


class CatalogQuery(Model):
    action: str | None = None
    module: str | None = None
    cursor: Annotated[int, Field(ge=0)] = 0


class GuideInfo(Model):
    name: str
    description: str


class DocInfo(Model):
    topic: str
    title: str = Field(description="What the document helps the reader write.")


class CatalogModule(GuideInfo):
    module: str
    actions: int
    guide: GuideInfo | None
    docs: list[DocInfo] = Field(description="Authoring docs: how to write code the module runs; read one with ai.guide "
                                            "{module, topic}.")


class ModulesPage(Model):
    modules: list[CatalogModule]
    version: int
    nextCursor: int | None


class ToolsPage(Model):
    tools: list[Tool]
    version: int
    nextCursor: int | None


class GuideQuery(Model):
    module: str
    topic: str | None = Field(None, description="One of the module's authoring docs (ai.catalog lists them); without "
                                                "it, the module's guide.")
    cursor: Annotated[int, Field(ge=0)] = 0


class GuidePage(Model):
    text: str
    nextCursor: int | None


class AICall(Model):
    workspaceId: WorkspaceRef
    action: str
    input: Json
    client: str = Field(description="Which AI client is calling (a module acting as AI client, or an external client's name)")
    conversation: str | None = None


class AICallResult(Model):
    callId: str
    result: Json


class CallsInput(Model):
    workspaceId: str | None = None
    limit: Annotated[int, Field(ge=1, le=200)] = 50


class CallRecord(Model):
    callId: str
    capability: str
    caller: dict[str, Json]
    startedAt: str
    endedAt: str | None
    ok: bool | None
    error: str | None
    summary: str


@module.action("ai.catalog", effects=["read"], examples=[{}, {"module": "platform"}])
async def ai_catalog(input: CatalogQuery, call) -> ModulesPage | ToolsPage | ActionDetail:
    """List modules with their AI guide summaries and authoring docs. Supply a module to read its AI actions, effects,
    inputs and examples.
    When nextCursor is present, pass it as cursor with the same module to continue."""
    if input.action is not None:
        return s.HOST.ai.detail(input.action, input.module)
    return s.HOST.ai.catalog(input.module, input.cursor)


@module.action("ai.guide", effects=["read"], examples=[{"module": "example"}, {"module": "example", "topic": "plugins"}],
               errors=["not_found", "unavailable"])
async def ai_guide(input: GuideQuery, call) -> GuidePage:
    """Read a module's Markdown guide, or with topic one of its authoring docs: how to write code the module runs
    (where the files go, the API, how to save and check them). ai.catalog lists each module's docs. Continue with
    nextCursor."""
    return s.HOST.ai.guide(input.module, input.topic, input.cursor)


@module.action("ai.call", effects=["write", "delete", "code", "external", "funds"], callers=["module"])
async def ai_call(input: AICall, call) -> AICallResult:
    """(An AI client inside TALYX) call an action as AI, in a workspace. The platform runs it and records the call; whether to ask the
    user first is the AI client's decision, from the action's effects."""
    return await s.HOST.ai.call(call.caller, input.model_dump())


class ExternalWorkspaceEndpoint(Model):
    workspaceId: str
    name: str | None
    url: str


class ExternalSession(Model):
    sessionId: str
    client: str
    clientVersion: str | None = None
    mode: Literal["unified", "locked"]
    workspaceId: str | None = None
    workspaceName: str | None = None
    workspaceOpen: bool
    connectedAt: str
    lastActiveAt: str


class ExternalStatus(Model):
    port: int
    unifiedUrl: str
    jsonConfig: str
    stdioCommand: str
    stdioArgs: list[str]
    stdioJsonConfig: str
    workspaces: list[ExternalWorkspaceEndpoint]
    sessions: list[ExternalSession]


class ExternalDisconnectInput(Model):
    sessionId: Annotated[str, Field(min_length=1, max_length=200)]


class ExternalDisconnectOutput(Model):
    sessionId: str
    disconnected: bool


@module.action("ai.calls", effects=["read"], examples=[{"limit": 10}])
async def ai_calls(input: CallsInput, call) -> list[CallRecord]:
    """Recent recorded calls by AI and running code."""
    return s.HOST.calls.recent(input.workspaceId, input.limit)


@module.action("ai.external_status", effects=["read"], callers=["user"])
async def ai_external_status(input: Empty, call) -> ExternalStatus:
    """External MCP connection addresses, setup snippets, and active sessions."""
    return await s.HOST.mcp.external_status()


@module.action("ai.external_disconnect", effects=["write"], callers=["user"])
async def ai_external_disconnect(input: ExternalDisconnectInput, call) -> ExternalDisconnectOutput:
    """Terminate an active external MCP session immediately."""
    disconnected = await s.HOST.mcp.disconnect_session(input.sessionId)
    return {"sessionId": input.sessionId, "disconnected": disconnected}


class ChangeCalls(Model):
    callIds: list[str]


class ChangeRun(Model):
    runId: str


class Change(Model):
    callId: str
    objectId: str
    label: str
    openTarget: PanelTarget | None
    kind: Literal["created", "updated", "deleted"]


class RevertChange(Model):
    callId: str
    direction: Literal["undo", "redo"]


@module.action("changes.list", effects=["read"], examples=[{"callIds": ["example-call"]}],
               errors=["not_found", "permission_denied", "unavailable"])
async def changes_list(input: ChangeCalls | ChangeRun, call) -> list[Change]:
    """List objects changed by your recorded calls or a code run in this workspace and conversation."""
    if isinstance(input, ChangeRun):
        return await changes.list_changes(s.HOST, call.caller, [], input.runId)
    return await changes.list_changes(s.HOST, call.caller, input.callIds, None)


@module.action("changes.revert", effects=["write", "delete"],
               examples=[{"callId": "example-call", "direction": "undo"}],
               errors=["not_found", "permission_denied", "unavailable"])
async def changes_revert(input: RevertChange, call) -> Empty:
    """Restore the objects changed by one of your calls to their state before the call (undo) or after it (redo)."""
    await changes.revert(s.HOST, call.caller, input.callId, input.direction)
    return {}


# ── runs: code started by a module ───────────────────────────────────────────

class RunStart(Model):
    workspaceId: str | None
    context: Json = None
    conversation: str | None = Field(None, description="The AI conversation this code acts for: its changes can be "
                                                     "listed and undone from that conversation")


class RunToken(Model):
    runId: str
    token: str
    url: str = Field(description="Where the process sends its calls (TALYX_CALL_URL)")


class RunId(Model):
    runId: str


@module.action("runs.start", effects=["write"], callers=["module"])
async def runs_start(input: RunStart, call) -> RunToken:
    """A token for one run of code this module starts: the run's calls are recorded as code from this module and
    workspace, and the context reaches the handlers it calls unchanged."""
    return s.HOST.runs.start(call.caller, input.workspaceId, input.context, input.conversation)


@module.action("runs.calls", effects=["read"], callers=["module"])
async def runs_calls(input: RunId, call) -> list[CallRecord]:
    """The calls one run made (its starter only)."""
    return await s.HOST.runs.calls(call.caller, input.runId)


@module.action("runs.end", effects=["write"], callers=["module"])
async def runs_end(input: RunId, call) -> Empty:
    """The run is over: its token stops working."""
    s.HOST.runs.end(call.caller, input.runId)
    return {}


class ModulesChanged(Model):
    version: int


@module.stream("modules.changes")
async def modules_changes(params: Empty, call) -> AsyncIterator[ModulesChanged]:
    """Modules being installed, enabled, disabled, started, restarted or failing; read modules.definitions again."""
    async for version in s.HOST.module_changes():
        yield {"version": version}


# ── places in the window other modules put things (descriptor only) ─────────
# A module's items keep its manifest's order; the item's id is the manifest entry's.

class SettingsSection(Model):
    title: Annotated[str, Field(min_length=1)]
    view: Annotated[str, Field(min_length=1)]
    """The module's own view (its name in the manifest's views) drawn as the section."""
    workspace: bool = False
    """Also show this section in This workspace and pass the selected scope to the view."""


class StatusItem(Model):
    title: Annotated[str, Field(min_length=1)]
    icon: Annotated[str, Field(min_length=1)]
    action: str | None = None
    """The module's window action run when it is clicked."""


class NotificationSection(Model):
    title: Annotated[str, Field(min_length=1)]
    view: Annotated[str, Field(min_length=1)]
    """The module's own view (its name in the manifest's views)."""


module.extension_point("settings_section", description="A section of the settings window drawn by a module's view.",
                       descriptor=SettingsSection)
module.extension_point("status_item", description="An item in the window's status bar.", descriptor=StatusItem)
module.extension_point("notification_section", description="A module's section of the notification settings.",
                       descriptor=NotificationSection)
