"""Platform workspace management and saved-layout declarations."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Literal

import orjson
from pydantic import BaseModel, ConfigDict, Field, model_validator
from talyx_sdk.declare import Model

from .. import services as s
from ._common import Empty, Json, WorkspaceRef, module

# ── workspaces ───────────────────────────────────────────────────────────────

class OpenInput(Model):
    workspaceId: WorkspaceRef | None = None
    """An open workspace to show again, or a closed one to open again under its id."""
    snapshotId: str | None = None
    """A saved workspace: the workspace it is a saved state of opens again."""
    name: str | None = None
    presentation: Json = None
    """What the window keeps for the workspace while it is open (its unsaved layout)."""
    show: bool = True
    """When a TALYX window is running, mount and bring this workspace to the front (skipped silently in headless runs)."""


class OpenRecord(Model):
    workspaceId: str
    name: str | None
    snapshotId: str | None
    presentation: Json = None
    hasWindow: bool = False
    unsaved: bool | None = None


class FocusWorkspaceInput(Model):
    workspaceId: WorkspaceRef
    newWindow: bool = False
    """Open the workspace in a separate desktop window instead of focusing it in the current window."""


class FocusedWorkspace(Model):
    workspaceId: str
    hasWindow: bool


class SaveCurrentInput(Model):
    name: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    """Optional name to save under; omit to keep the current workspace's name."""


class RenameWorkspaceInput(Model):
    workspaceId: WorkspaceRef | None = None
    """An open or saved workspace's id; defaults to the calling workspace when snapshotId is also omitted."""
    snapshotId: str | None = None
    """A saved workspace's snapshotId to rename in place."""
    name: Annotated[str, Field(min_length=1, max_length=200)]
    expectedRevision: str | None = None
    """Optional saved revision to guard against concurrent edits."""


class RenamedWorkspace(Model):
    workspaceId: str
    snapshotId: str | None
    name: str
    revision: str | None
    savedAt: str | None


class WorkspaceInput(Model):
    workspaceId: WorkspaceRef


class ReorderWorkspacesInput(Model):
    workspaceIds: list[WorkspaceRef]
    """Open workspace IDs in their desired display order."""


class CopyInput(Model):
    workspaceId: WorkspaceRef
    name: Annotated[str, Field(min_length=1, max_length=200)] | None = None


class FolderOutput(Model):
    workspaceId: str
    path: str


class SetFolderInput(Model):
    workspaceId: WorkspaceRef
    path: str | None


class ActivityRef(Model):
    """One activity: its id is the module's own, so the module is part of who it is."""

    module: str
    id: str


class PanelTarget(Model):
    module: str
    panelType: str
    objectId: str


class Activity(ActivityRef):
    title: str
    origin: Literal["user", "ai", "module", "code"] = Field(description="Who asked for it")
    callId: str | None = None
    openTarget: PanelTarget | None = None
    progress: Json = None


class ActivityEnded(Model):
    workspaceId: str
    module: str
    activityId: str
    callId: str | None
    openTarget: PanelTarget | None
    result: Literal["completed", "failed", "stopped"]
    summary: Json = None


module.event("activity.ended", ActivityEnded, "Registered background work ended in its workspace.")


class ActivityStop(Model):
    workspaceId: WorkspaceRef
    activities: list[ActivityRef] = Field(min_length=1, description="Activities of activity.list")


class ActivityList(Model):
    workspaceId: str
    activities: list[Activity]


class WorkspaceChange(Model):
    """A workspace opened, closed, was copied, or had its saved state written or renamed."""

    kind: Literal["opened", "closed", "copied", "saved"]
    workspaceId: str
    sourceWorkspaceId: str | None = None
    snapshotId: str | None = None
    name: str | None = None
    revision: str | None = None
    savedAt: str | None = None


class Shown(Model):
    workspaceId: WorkspaceRef
    moduleInstances: dict[str, int]
    """How many panels of each module the window holds."""
    unsaved: bool | None = None
    """Whether the workspace currently has unsaved layout or panel changes."""


class WindowOf(Model):
    workspaceId: str
    name: str | None
    snapshotId: str | None
    sessionId: str | None
    """The window showing it, if one does."""
    moduleInstances: dict[str, int]


class Windows(Model):
    workspaces: list[WindowOf]


class TileSummary(Model):
    module: str
    x: Annotated[float, Field(ge=0, le=1)]
    y: Annotated[float, Field(ge=0, le=1)]
    w: Annotated[float, Field(gt=0, le=1)]
    h: Annotated[float, Field(gt=0, le=1)]


class LayoutSummary(Model):
    """Each panel's module and its place, as shares of the workspace: a saved workspace's thumbnail."""
    tiles: Annotated[list[TileSummary], Field(max_length=64)]


# The saved-workspace format the window writes and opens (web/src/workspace/types.ts). A save is refused for exactly
# what the window's restoreWorkspace (web/src/shell/workspacePersistence.ts) refuses to open, and for nothing else:
# each check here is one of its checks. The rest of the layout is the dock's own, kept as the window wrote it.
WORKSPACE_VERSION = 6
PANEL_STATE_BYTES = 512 * 1024   # the most one panel's state may hold (web/src/runtime/moduleState.ts)


class SavedPanel(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    kind: Annotated[str, Field(pattern=r"^module:", description="module:<module id>")]
    state: Json = Field(None, description="The module's own state for the panel (at most 512 KB as JSON)")


class DockLayout(BaseModel):
    """The window's dock arrangement (dockview's serialized layout): its grid, and an entry for each panel by id."""

    model_config = ConfigDict(extra="allow")
    grid: dict[str, Json]
    panels: dict[str, Json]


class WorkspaceState(BaseModel):
    """A workspace as the window saves it: the dock layout and the panels in it (the layout's panels are exactly
    these, by id)."""

    model_config = ConfigDict(extra="allow")
    version: Literal[WORKSPACE_VERSION]
    layout: DockLayout
    panels: list[SavedPanel]
    activePanelId: Json = Field(None, description="The active panel's id; naming no panel, none is active")

    @model_validator(mode="after")
    def window_opens_it(self):
        for panel in self.panels:
            if len(orjson.dumps(panel.state)) > PANEL_STATE_BYTES:
                raise ValueError(f"panel {panel.id}'s state is over {PANEL_STATE_BYTES // 1024} KB")
        if sorted(self.layout.panels) != sorted(panel.id for panel in self.panels):
            raise ValueError("layout.panels must have exactly one entry for each panel's id")
        return self


class SaveInput(Model):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    workspace: WorkspaceState
    """The window's layout and panel states (at most 4 MB)."""
    summary: LayoutSummary | None = None
    snapshotId: str | None = None
    """Save over this saved workspace (with the revision read); left out for the first save."""
    expectedRevision: str | None = None


class Saved(Model):
    snapshotId: str
    workspaceId: str
    name: str
    savedAt: str
    revision: str


class RollbackSaveInput(Model):
    snapshotId: str
    revision: str


class RollbackSaveOutput(Model):
    snapshotId: str | None
    revision: str | None
    savedAt: str | None
    name: str | None


class Copied(Saved):
    pass


class SnapshotId(Model):
    snapshotId: str


class DeleteInput(Model):
    snapshotId: str
    expectedRevision: str | None = None


class SavedInfo(Model):
    snapshotId: str
    workspaceId: str
    name: str
    savedAt: str
    revision: str
    summary: LayoutSummary | None


class SavedWorkspace(SavedInfo):
    workspace: dict[str, Json]


class SavedList(Model):
    saved: list[SavedInfo]
    unreadable: list[str]


@module.action("workspace.open", effects=["write"], examples=[{"name": "Research"}])
async def workspace_open(input: OpenInput, call) -> OpenRecord:
    """Open a workspace: a new one, one by its workspaceId, or a saved one by snapshotId; when a TALYX window is
    running and show is true, mounts and focuses it automatically."""
    payload = input.model_dump(exclude_unset=True)
    payload.pop("show", None)
    return await s.HOST.open_workspace(call.caller, payload, show=input.show)


@module.action("workspace.list_open", effects=["read"], examples=[{}])
async def workspace_list_open(input: Empty, call) -> list[OpenRecord]:
    """Open workspaces, most recently opened last, with window mount and unsaved status."""
    return s.HOST.workspaces.list_open()


@module.action("workspace.reorder", effects=["write"], callers=["user"])
async def workspace_reorder(input: ReorderWorkspacesInput, call) -> list[OpenRecord]:
    """Reorder open workspaces in the top bar; unlisted open workspaces keep their relative order at the end."""
    return await s.HOST.workspaces.reorder(list(input.workspaceIds))


@module.action("workspace.focus", effects=["write"], examples=[{"workspaceId": "research"}],
               errors=["ui_required", "target_gone", "unavailable"])
async def workspace_focus(input: FocusWorkspaceInput, call) -> FocusedWorkspace:
    """Mount and bring an open workspace to the foreground (or open it in a new desktop window) and wait until its
    workspace frame is ready for panel actions."""
    return await s.HOST.focus_workspace(call.caller, input.workspaceId, new_window=input.newWindow)


@module.action("workspace.register_shell", effects=["write"], callers=["user"])
async def workspace_register_shell(input: Empty, call) -> Empty:
    """(The shell host window) register this bridge session as a live top-level window that can mount workspaces."""
    s.HOST.register_shell(call.caller["session"])
    return {}


@module.action("workspace.save_current", effects=["write"], examples=[{}, {"name": "Research"}],
               errors=["ui_required", "conflict", "already_exists", "invalid_input", "too_large", "unavailable"])
async def workspace_save_current(input: SaveCurrentInput, call) -> Saved:
    """Save the calling workspace through its live window (flushing panel state and persisting module data) without
    passing raw Dockview layout JSON."""
    return await s.HOST.save_current_workspace(call.caller, input.model_dump(exclude_none=True))


@module.action("workspace.rename", effects=["write"], examples=[{"name": "Research v2"}, {"snapshotId": "saved-research", "name": "Research v2"}],
               errors=["not_found", "target_gone", "conflict", "already_exists", "invalid_input", "unavailable"])
async def workspace_rename(input: RenameWorkspaceInput, call) -> RenamedWorkspace:
    """Rename a saved workspace in place on disk or rename an open unsaved workspace in memory and its tab."""
    return await s.HOST.rename_workspace(call.caller, input.model_dump(exclude_none=True))


@module.action("workspace.close", effects=["write", "delete"], examples=[{"workspaceId": "research"}])
async def workspace_close(input: WorkspaceInput, call) -> Empty:
    """Close a workspace: everything running for it (listed by activity.list) is stopped first, for real. A workspace
    never saved is deleted as workspace.delete deletes one."""
    await s.HOST.close_workspace(input.workspaceId)
    return {}


@module.action("workspace.copy", effects=["write"], examples=[{"workspaceId": "research", "name": "Research copy"}])
async def workspace_copy(input: CopyInput, call) -> Copied:
    """Copy a saved workspace, open or not: the copy is saved with the same layout under the name given (or
    "<name> copy"), and each module copies what it keeps for the workspace. The copy gets its own copy of the folder
    TALYX made for the workspace; a folder the user bound is shared, not copied. The copy is not opened."""
    return await s.HOST.copy_workspace(input.workspaceId, input.name)


@module.action("workspace.folder", effects=["read"], examples=[{"workspaceId": "research"}])
async def workspace_folder(input: WorkspaceInput, call) -> FolderOutput:
    """The workspace's folder: its files, which modules read directly."""
    return await s.HOST.workspaces.folder(input.workspaceId)


@module.action("workspace.set_folder", effects=["write"], callers=["user"])
async def workspace_set_folder(input: SetFolderInput, call) -> FolderOutput:
    """Bind the workspace to an existing folder (the user's choice), or back to its own."""
    return await s.HOST.workspaces.set_folder(input.workspaceId, input.path)


@module.action("workspace.shown", effects=["write"], callers=["user"])
async def workspace_shown(input: Shown, call) -> Empty:
    """(The window) which open workspace this window shows and how many panels of each module it holds."""
    s.HOST.workspaces.show(call.caller["session"], input.workspaceId, input.moduleInstances, input.unsaved)
    return {}


@module.action("workspace.save", effects=["write"], examples=[{"name": "Research", "workspace": {
    "version": 6, "panels": [], "activePanelId": "",
    "layout": {"grid": {"root": {"type": "branch", "data": []}, "width": 1000, "height": 1000,
                        "orientation": "HORIZONTAL"}, "panels": {}}}}])
async def workspace_save(input: SaveInput, call) -> Saved:
    """Save the calling workspace's state (the window's layout and panels) under a name; a workspace has one saved
    state, saved over with snapshotId and the revision read. Saved from no workspace, it is a new workspace's."""
    return await s.HOST.workspaces.save(input.model_dump(exclude_unset=True), call.caller["workspaceId"])


@module.action("workspace.rollback_save", effects=["write"], callers=["user"],
               errors=["conflict", "not_found"])
async def workspace_rollback_save(input: RollbackSaveInput, call) -> RollbackSaveOutput:
    """Restore the prior workspace snapshot after a failed module save, or remove an unfinished first-save snapshot."""
    return await s.HOST.workspaces.rollback_save(input.snapshotId, input.revision)


@module.action("workspace.load", effects=["read"], examples=[{"snapshotId": "saved-research"}])
async def workspace_load(input: SnapshotId, call) -> SavedWorkspace:
    """A saved workspace's state."""
    return await s.HOST.workspaces.load(input.snapshotId)


@module.action("workspace.list", effects=["read"], examples=[{}])
async def workspace_list(input: Empty, call) -> SavedList:
    """Saved workspaces, most recently saved first."""
    return await s.HOST.workspaces.list_saved()


@module.action("workspace.delete_preview", effects=["read"], examples=[{"workspaceId": "research"}])
async def workspace_delete_preview(input: WorkspaceInput, call) -> list[str]:
    """List what deleting this workspace would remove: the modules' contents, then the folder TALYX made for it."""
    return await s.HOST.deletion_preview(input.workspaceId)


@module.action("workspace.delete", effects=["delete"], examples=[{"snapshotId": "saved-research"}])
async def workspace_delete(input: DeleteInput, call) -> Empty:
    """Delete a saved workspace (with the revision read, so a newer save is not lost).
    What the modules keep for it is deleted; the folder TALYX made for it goes to the system trash, one the user bound
    stays."""
    await s.HOST.workspaces.delete(input.snapshotId, input.expectedRevision, s.HOST.delete_workspace_contents)
    return {}


@module.stream("workspace.changes")
async def workspace_changes(params: Empty, call) -> AsyncIterator[WorkspaceChange]:
    """Workspaces opening, closing and being copied, from now on."""
    async for change in s.HOST.workspaces.changes():
        yield change


@module.stream("workspace.windows")
async def workspace_windows(params: Empty, call) -> AsyncIterator[Windows]:
    """Every open workspace with the window showing it: now, then again whenever that changes."""
    async for value in s.HOST.workspaces.windows():
        yield value


@module.action("activity.list", effects=["read"], examples=[{"workspaceId": "research"}])
async def activity_list(input: WorkspaceInput, call) -> ActivityList:
    """What runs for a workspace and would stop if it closed."""
    return {"workspaceId": input.workspaceId, "activities": s.HOST.activities(input.workspaceId)}


@module.stream("activity.changes")
async def activity_changes(params: Empty, call) -> AsyncIterator[Empty]:
    """Read activity.list on the first item, then again when work starts, ends or changes in a workspace."""
    async for change in s.HOST.activity_changes():
        yield change


@module.action("activity.stop", effects=["write"], examples=[{"workspaceId": "research", "activities": [{"module": "example", "id": "work-1"}]}])
async def activity_stop(input: ActivityStop, call) -> Empty:
    """Stop some of what runs for a workspace (for example everything AI asked for); each is ended for real."""
    await s.HOST.stop_activities(input.workspaceId, [(item.module, item.id) for item in input.activities])
    return {}
