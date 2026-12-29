"""Platform panels, storage, secrets, files, changes, activity, view, and proxy declarations."""

from __future__ import annotations

import asyncio
from typing import Annotated, Literal

from pydantic import Field, model_validator
from talyx_sdk.declare import Model

from .. import services as s
from ._common import Empty, Json, module
from .workspaces import PanelTarget

# ── panels: the window's ─────────────────────────────────────────────────────

PanelDirection = Literal["left", "right", "top", "bottom", "within"]


class PanelPosition(Model):
    referencePanelId: Annotated[str, Field(min_length=1)] | None = None
    """Optional panel id to position relative to; omit with a side direction to dock along the outer workspace edge."""
    direction: PanelDirection


class PanelRect(Model):
    x: Annotated[float, Field(ge=0, le=1)]
    y: Annotated[float, Field(ge=0, le=1)]
    w: Annotated[float, Field(ge=0, le=1)]
    h: Annotated[float, Field(ge=0, le=1)]


class PanelOpen(Model):
    type: str = Field(description="module.panel")
    state: Json = None
    position: PanelPosition | None = None


class PanelOpenTarget(PanelTarget):
    position: PanelPosition | None = None
    reuse: bool = True
    """When true (default), reuse an existing panel showing this target; set false to open a new panel."""


class PanelId(Model):
    panelId: Annotated[str, Field(min_length=1)]


class PanelCloseInput(PanelId):
    force: bool = False
    """Close even if the panel reports unsaved changes (hard busy guards still refuse with conflict)."""


class PanelCaptureInput(PanelId):
    activate: bool = False
    """Bring the workspace window to the foreground and activate the panel tab before capturing."""


class PanelArrangeInput(Model):
    panelId: Annotated[str, Field(min_length=1)]
    op: Literal["move", "resize", "maximize", "restore"]
    referencePanelId: Annotated[str, Field(min_length=1)] | None = None
    """For op='move': target panel to dock relative to; omit with a side direction to dock along the outer edge."""
    direction: PanelDirection | None = None
    """For op='move': 'left'|'right'|'top'|'bottom'|'within'. For op='resize': optional split axis hint."""
    ratio: Annotated[float, Field(gt=0.05, lt=0.95)] | None = None
    """For op='resize': target share (0.05-0.95) of the parent split along its axis."""

    @model_validator(mode="after")
    def validate_op_fields(self):
        if self.op == "move":
            if self.direction is None:
                raise ValueError("direction is required when op is 'move'")
            if self.direction == "within" and self.referencePanelId is None:
                raise ValueError("referencePanelId is required when direction is 'within'")
        elif self.op == "resize" and self.ratio is None:
            raise ValueError("ratio is required when op is 'resize'")
        return self


class Panel(Model):
    panelId: str
    type: str
    """module.panel"""
    title: str
    active: bool
    visible: bool
    groupId: str
    rect: PanelRect | None = None
    """Normalized 0-1 bounding box of the panel's group inside the workspace dock."""
    maximized: bool
    view: Json = None
    """What the panel reports it shows (its module's own words), if it reports anything."""


class Panels(Model):
    panels: list[Panel]


class PanelCapture(Model):
    path: str
    bytes: int
    sha256: str


@module.action("panels.capture", effects=["read"], examples=[{"panelId": "panel-1"}],
               errors=["ui_required", "target_gone", "unavailable"])
async def panels_capture(input: PanelCaptureInput, call) -> PanelCapture:
    """Capture a laid-out panel in its desktop workspace window. Set activate=true to bring the workspace and panel
    tab to the front first. Returns a PNG file reference kept for 24 hours."""
    return await s.HOST.capture_panel(call.caller, input.model_dump(exclude_unset=True))


@module.action("panels.open", effects=["write"], examples=[{"type": "example.main"}],
               errors=["ui_required", "unknown_capability", "permission_denied", "target_gone", "unavailable"])
async def panels_open(input: PanelOpen, call) -> PanelId:
    """To open a module, call platform.panels.open with {"type": "module.panel"} using the exact type listed below.
    Optionally pass position {referencePanelId?, direction} to control dock placement.
    For a particular object, use platform.panels.open_target with module, panelType (the part after the dot)
    and the object's openTarget objectId."""
    return await s.HOST.window_call(call.caller, "open_panel", input.model_dump(exclude_unset=True))


@module.action("panels.open_target", effects=["write"], examples=[{"module": "example", "panelType": "main", "objectId": "item-1"}],
               errors=["ui_required", "invalid_input", "target_gone", "unavailable"])
async def panels_open_target(input: PanelOpenTarget, call) -> PanelId:
    """Open an object in its module's panel (an open target, such as one object of that module). Set reuse=false
    and/or position to open a fresh panel at a specific dock placement."""
    return await s.HOST.window_call(call.caller, "open_target", input.model_dump(exclude_unset=True))


@module.action("panels.activate", effects=["write"], examples=[{"panelId": "panel-1"}],
               errors=["ui_required", "target_gone", "unavailable"])
async def panels_activate(input: PanelId, call) -> Empty:
    """Bring a panel of the workspace's window to the front."""
    return await s.HOST.window_call(call.caller, "activate_panel", input.model_dump())


@module.action("panels.arrange", effects=["write"],
               examples=[
                   {"panelId": "panel-1", "op": "move", "referencePanelId": "panel-2", "direction": "right"},
                   {"panelId": "panel-1", "op": "resize", "ratio": 0.6},
                   {"panelId": "panel-1", "op": "maximize"},
                   {"panelId": "panel-1", "op": "restore"},
               ],
               errors=["ui_required", "target_gone", "invalid_input", "unavailable"])
async def panels_arrange(input: PanelArrangeInput, call) -> Panel:
    """Rearrange a panel in the workspace dock: move relative to another panel or workspace edge, resize its split
    ratio, or maximize/restore its group."""
    return await s.HOST.window_call(call.caller, "arrange_panel", input.model_dump(exclude_none=True))


@module.action("panels.close", effects=["write"], errors=["ui_required", "conflict", "target_gone", "unavailable"], examples=[{"panelId": "panel-1"}])
async def panels_close(input: PanelCloseInput, call) -> Empty:
    """Close a panel in the workspace window. A busy panel refuses with conflict; a panel with unsaved changes
    refuses with conflict unless force is true."""
    return await s.HOST.window_call(call.caller, "close_panel", input.model_dump(exclude_unset=True))


@module.action("panels.list", effects=["read"], examples=[{}], errors=["ui_required", "unavailable"])
async def panels_list(input: Empty, call) -> Panels:
    """Panels in the workspace's window, with title, dock group/rect, maximized state, and what each reports it shows."""
    return await s.HOST.window_call(call.caller, "list_panels", {})



# ── data the platform keeps for modules ──────────────────────────────────────

class Directories(Model):
    dataDir: str = Field(description="The module's own data directory")
    userDir: str = Field(description="The module's folder among the user's files")
    environmentsDir: str = Field(description="The Python environments every module shares (the SDK's uv tool keeps "
                                 "them there, with who holds each)")
    modulesDir: str = Field(description="Where the modules the user installs or writes live; a module folder made "
                            "here is installed where it is")


class SecretKey(Model):
    key: Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,120}$")]


class SecretValue(Model):
    value: str | None


class SecretWrite(Model):
    key: Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,120}$")]
    value: Annotated[str, Field(max_length=2500)] | None


class Configured(Model):
    configured: bool


@module.action("storage.directories", effects=["read"], callers=["module"])
async def storage_directories(input: Empty, call) -> Directories:
    """The calling module's data directory and user folder."""
    return s.HOST.directories(s.HOST.calling_module(call.caller))


@module.action("secrets.get", effects=["read"], callers=["module"])
async def secrets_get(input: SecretKey, call) -> SecretValue:
    """One of the calling module's secrets. Backends only: windows and AI learn whether one is configured."""
    return {"value": await s.HOST.secret(call.caller, input.key)}


@module.action("secrets.set", effects=["write"], callers=["module"])
async def secrets_set(input: SecretWrite, call) -> Empty:
    """Store (or with null, delete) one of the calling module's secrets."""
    await s.HOST.set_secret(call.caller, input.key, input.value)
    return {}


@module.action("secrets.configured", effects=["read"], callers=["module"])
async def secrets_configured(input: SecretKey, call) -> Configured:
    """Whether one of the calling module's secrets is set."""
    return {"configured": await s.HOST.secret_configured(call.caller, input.key)}


@module.action("network.pac_problem", effects=["read"], examples=[{}])
async def network_pac_problem(input: Empty, call) -> bool:
    """Whether an observed proxy script error still affects a requested destination."""
    from talyx_sdk.network import has_unsupported_pac
    return await asyncio.to_thread(has_unsupported_pac)


ProxyMode = Literal["system", "custom", "direct"]
ProxyProtocol = Literal["http", "socks5"]


class ProxySettingsView(Model):
    mode: ProxyMode
    protocol: ProxyProtocol
    host: str
    port: int
    username: str
    passwordConfigured: bool


class ProxyConfigureInput(Model):
    mode: ProxyMode
    protocol: ProxyProtocol | None = None
    host: Annotated[str, Field(max_length=255)] | None = None
    port: Annotated[int, Field(ge=1, le=65535)] | None = None
    username: Annotated[str, Field(max_length=255)] | None = None
    password: Annotated[str, Field(max_length=2500)] | None = None
    clearPassword: bool = False


class ProxyTestInput(Model):
    url: Annotated[str, Field(max_length=500)] | None = None
    mode: ProxyMode | None = None
    protocol: ProxyProtocol | None = None
    host: Annotated[str, Field(max_length=255)] | None = None
    port: Annotated[int, Field(ge=1, le=65535)] | None = None
    username: Annotated[str, Field(max_length=255)] | None = None
    password: Annotated[str, Field(max_length=2500)] | None = None
    clearPassword: bool = False


class ProxyTestResult(Model):
    ok: bool
    mode: ProxyMode
    route: str | None = None
    latencyMs: int | None = None
    status: int | None = None
    errorCode: Literal["proxy_unreachable", "proxy_auth_failed", "timeout", "config_error", "network_error"] | None = None
    message: str


@module.action("network.proxy_read", effects=["read"], examples=[{}])
async def network_proxy_read(input: Empty, call) -> ProxySettingsView:
    """Read the platform's global outbound network proxy settings (never returns the stored password)."""
    return await s.HOST.read_proxy_settings()


@module.action("network.proxy_configure", effects=["write"], callers=["user"])
async def network_proxy_configure(input: ProxyConfigureInput, call) -> ProxySettingsView:
    """Save the platform's global outbound proxy settings, store optional password in the system credential store,
    and immediately apply the new route across the Host and all running modules."""
    return await s.HOST.configure_proxy(input.model_dump(exclude_unset=True))


@module.action("network.test_proxy", effects=["external"], callers=["user"])
async def network_test_proxy(input: ProxyTestInput, call) -> ProxyTestResult:
    """Test outbound connectivity through the active (or provided) proxy route without falling back to direct."""
    return await s.HOST.test_proxy(input.model_dump(exclude_unset=True))
