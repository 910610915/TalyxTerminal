"""Platform settings and application update declarations."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Literal

from pydantic import Field
from talyx_sdk.declare import Model

from .. import services as s
from ._common import Empty, Json, WorkspaceOrGlobal, WorkspaceRef, module
from .panels import ProxyMode, ProxyProtocol

# ── settings ─────────────────────────────────────────────────────────────────

class SettingsRead(Model):
    module: str = Field(description='The module whose settings these are ("platform" for General)')
    keys: list[str] | None = None
    workspaceId: WorkspaceOrGlobal


class SettingValue(Model):
    value: Json
    source: Literal["default", "global", "workspace"]
    globalOnly: bool


class SettingsValues(Model):
    module: str
    workspaceId: str
    values: dict[str, SettingValue]


class SettingsWrite(Model):
    module: str
    workspaceId: WorkspaceOrGlobal
    values: dict[str, Json]


class SettingsReset(Model):
    module: str
    workspaceId: WorkspaceRef
    keys: list[str]


class SettingsChange(Model):
    module: str
    workspaceId: str
    keys: list[str]


# The platform's own settings: General in the settings window.
module.setting("autoSaveWorkspaces", bool, False, title="Auto-save workspaces", global_only=True, group="General",
               description="Automatically save changes in named workspaces after a brief pause.")
module.setting("language", Literal["en", "zh-CN"], "en", title="Language", global_only=True, group="Appearance",
               options={"en": "English", "zh-CN": "简体中文"},
               description="The language of TALYX's words. Windows reload to change it; unsaved work is kept.")
module.setting("themePreset", Literal["dark", "light"], "dark", title="Theme", group="Appearance",
               options={"dark": "Dark", "light": "Light"},
               description="Choose between dark and light surfaces across TALYX.")
module.setting("themeContrast", Annotated[int, Field(ge=0, le=100)], 50, title="Contrast", group="Appearance",
               description="Adjust surface and text contrast continuously from soft to sharp.")
module.setting("themeBackground", Annotated[str, Field(pattern=r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")] | None, None,
               title="Custom background", group="Appearance",
               description="Override the base background color; polarity and surface levels adapt automatically.")
module.setting("themeAccent", Annotated[str, Field(pattern=r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")] | None, None,
               title="Custom accent", group="Appearance",
               description="Override the focus and primary action accent color.")
module.setting("layoutScale", Annotated[int, Field(ge=80, le=150)], 100, title="Layout scale", global_only=True,
               group="Appearance",
               description="Scale the whole window's layout from 80% to 150%. 100% is the standard size.")
module.setting("checkForUpdates", bool, True, title="Tell me when a new version is out", global_only=True, group="Updates",
               description="The desktop app asks GitHub for the latest release when it starts and once a day. Nothing "
               "about you is sent.")
module.setting("upColor", Literal["green-up", "red-up"], "green-up", title="Up color", group="Appearance",
               description="Which color means up for prices, P&L, buy and sell, everywhere in TALYX.")
module.setting("launchOnLogin", bool, False, title="Start TALYX when you sign in", global_only=True, group="Desktop",
               description="Works in the TALYX desktop app.")
module.setting("keepAwakeWhileWatching", bool, False, title="Keep the computer awake while work is running",
               global_only=True, group="Desktop",
               description="Only while an open workspace has work running. The screen can still turn off. Works in the "
               "TALYX desktop app.")
module.setting("proxyMode", ProxyMode, "system", title="Proxy mode", global_only=True, group="Network",
               options={"system": "Follow system proxy", "custom": "Local proxy", "direct": "Direct"},
               description="Outbound network route for modules, notifications, and updates.")
module.setting("proxyProtocol", ProxyProtocol, "http", title="Protocol", global_only=True, group="Network",
               options={"http": "HTTP", "socks5": "SOCKS5"},
               description="Protocol spoken by the local forwarding proxy.")
module.setting("proxyHost", Annotated[str, Field(max_length=255)], "127.0.0.1", title="Host", global_only=True, group="Network",
               description="Local proxy host address, such as 127.0.0.1.")
module.setting("proxyPort", Annotated[int, Field(ge=1, le=65535)], 7890, title="Port", global_only=True, group="Network",
               description="Local proxy listening port, such as 7890.")
module.setting("proxyUsername", Annotated[str, Field(max_length=255)], "", title="Username", global_only=True, group="Network",
               description="Optional proxy authentication username.")
module.setting("inAppNotifications", bool, False, title="In-app notification banner", global_only=False, group="Notifications",
               description="Show module alerts and notifications as floating banners in the top-right corner of TALYX.")
module.setting("inAppModules", dict[str, bool], {}, title="Per-module in-app banners", global_only=False, group="Notifications",
               description="Choose which modules can show in-app notification banners.")
module.setting("signalWebhookPort", Annotated[int, Field(ge=1024, le=65535)], 8754,
               title="Webhook port", global_only=True, group="Signals",
               description="Dedicated local loopback port (127.0.0.1) for inbound external signal webhooks.")
module.setting("pinnedModules", Annotated[list[str], Field(max_length=10)] | None, None,
               title="Pinned modules", global_only=True, group="Community",
               description="Modules shown first in empty workspaces and the Add module menu (up to 10).")


@module.action("settings.read", effects=["read"], examples=[{"module": "platform", "workspaceId": "global", "keys": ["upColor"]}])
async def settings_read(input: SettingsRead, call) -> SettingsValues:
    """Settings as they apply in a workspace (its own value, else the global one, else the default), or the global
    ones with workspaceId "global"."""
    result = s.HOST.settings.read(input.module, input.workspaceId, input.keys)
    if input.module == "platform" and "pinnedModules" in result["values"]:
        entry = result["values"]["pinnedModules"]
        if isinstance(entry["value"], list):
            result = {
                **result,
                "values": {
                    **result["values"],
                    "pinnedModules": {**entry, "value": s.HOST.sanitize_pinned_modules(entry["value"])},
                },
            }
    return result


@module.action("settings.write", effects=["write"], examples=[{"module": "platform", "workspaceId": "global", "values": {"upColor": "green-up"}}])
async def settings_write(input: SettingsWrite, call) -> SettingsValues:
    """Set settings globally or for one workspace only. Global-only settings cannot be set for a workspace."""
    s.HOST.authorize_settings_write(call.caller, input.module, input.workspaceId)
    values = input.values
    if input.module == "platform" and input.workspaceId == "global" and "pinnedModules" in values:
        raw_pinned = values["pinnedModules"]
        if isinstance(raw_pinned, list) and all(isinstance(mid, str) for mid in raw_pinned):
            values = {**values, "pinnedModules": list(dict.fromkeys(raw_pinned))}
    result = await s.HOST.settings.write(input.module, input.workspaceId, values)
    if input.module == "platform" and input.workspaceId == "global" and "signalWebhookPort" in values:
        await s.HOST.rebind_signal_server()
    return result


@module.action("settings.reset", effects=["write"], examples=[{"module": "platform", "workspaceId": "research", "keys": ["upColor"]}])
async def settings_reset(input: SettingsReset, call) -> SettingsValues:
    """Make a workspace follow the global value again for these settings."""
    s.HOST.authorize_settings_write(call.caller, input.module, input.workspaceId)
    return await s.HOST.settings.reset(input.module, input.workspaceId, input.keys)


# ── updates ──────────────────────────────────────────────────────────────────

class Release(Model):
    version: str
    url: str = Field(description="The release page, with the installer")
    notes: str = Field(description="What changed, as the release says (Markdown)")
    publishedAt: str | None
    installer: bool = Field(description="Whether the release has an installer for this platform with a published SHA-256, so TALYX can download and install it itself")
    size: int | None = Field(description="How many bytes updating downloads: the update package (the program alone) when the "
                                         "dependencies installed here are the ones it was built for, else the full installer; null without one")
    installMode: Literal["in_app", "command", "manual"] = Field(
        description="How this release is installed on this platform: in_app (download and install inside TALYX), command (verified terminal command), or manual (open the release page)",
    )
    installCommand: str | None = Field(
        default=None,
        description="Verified terminal command to install or update this release when installMode is command, or null",
    )


class UpdateDownload(Model):
    version: str
    state: Literal["downloading", "ready", "failed"] = Field(description="ready: downloaded and its SHA-256 matches the release's")
    received: int = Field(description="Bytes downloaded so far")
    total: int | None = Field(description="The installer's size in bytes, or null when unknown")
    problem: str | None = Field(description="Why it failed (a checksum that does not match deletes the download), or null")
    path: str | None = Field(description="The checked installer on this machine, once ready")


class ReleaseNotes(Model):
    version: str = Field(description="This installation's version")
    notes: str = Field(description="What changed in it, as its release says (Markdown)")


class UpdateState(Model):
    current: str = Field(description="This installation's version")
    latest: Release | None = Field(description="A newer published version, or null when none is known")
    checkedAt: int | None = Field(description="When GitHub was last asked (ms), or null")
    problem: str | None = Field(description="Why the last check (or the last update's installer) failed, or null")
    download: UpdateDownload | None = Field(description="The newer version's installer being downloaded, or null")
    notes: ReleaseNotes | None = Field(description="This version's notes, until they have been seen once after it was installed; null otherwise")


@module.action("updates.read", effects=["read"], examples=[{}])
async def updates_read(input: Empty, call) -> UpdateState:
    """This installation's version and the newer published one, if the last check found one."""
    return s.HOST.updates.state


@module.action("updates.check", effects=["external"], examples=[{}])
async def updates_check(input: Empty, call) -> UpdateState:
    """Ask GitHub for the latest published version now."""
    return await s.HOST.updates.check()


@module.action("updates.open", effects=["external"], examples=[{}])
async def updates_open(input: Empty, call) -> Empty:
    """Open the newer version's release page (with its installer) in the default browser."""
    s.HOST.updates.open_download()
    return {}


@module.action("updates.download", effects=["external", "write"], examples=[{}])
async def updates_download(input: Empty, call) -> UpdateState:
    """Download the newer version's installer and check its SHA-256 against the release's; returns at once, the progress
    follows on updates.changes. The desktop installs it when the user asks (it quits, installs and opens again)."""
    return await s.HOST.updates.download()


@module.action("updates.notes_seen", effects=["write"], examples=[{}])
async def updates_notes_seen(input: Empty, call) -> UpdateState:
    """This version's notes have been read: they are not shown again."""
    return s.HOST.updates.notes_seen()


@module.stream("updates.changes")
async def updates_changes(params: Empty, call) -> AsyncIterator[UpdateState]:
    """The update state now, then after each check, download step and change."""
    async for state in s.HOST.updates.changes():
        yield state


@module.stream("settings.changes")
async def settings_changes(params: Empty, call) -> AsyncIterator[SettingsChange]:
    """Settings that changed (a global change is reported once with workspaceId "global")."""
    async for change in s.HOST.settings.changes():
        yield change
