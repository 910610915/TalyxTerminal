"""Chart's declarations: its public actions (typed by ``models``), its settings, what it implements for Developer,
the panel's private routes and streams, and copying a workspace. The contract is generated from this file."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field
from talyx_sdk import ContractError
from talyx_sdk.declare import Module
from talyx_sdk.i18n import t
from talyx_sdk.process import Call, Context

from . import (
    actions,
    authoring,
    changes,
    community_import,
    exports,
    migration,
    object_actions,
    profile_migration,
    research,
)
from . import models as m
from . import store as chart_store
from . import wire as w
from .app import ChartApp

module = Module("chart")
app: ChartApp | None = None   # the running Chart, set when the process starts
Answer = dict[str, Any]
_LOG = logging.getLogger(__name__)
_OPTIONAL_DEP_ERRORS = frozenset({"unknown_capability", "unavailable", "not_found", "source_disabled", "source_uninstalled"})
_developer_watch_names: set[str] = set()


async def _upgrade_v2_research_layers(ctx: Context) -> None:
    """Externalize v1 inline ResearchLayer payloads in chart.db into read-only sidecar files."""
    directories = await ctx.platform.storage()
    await asyncio.to_thread(research.migrate_v1_to_v2, Path(directories["dataDir"]))


async def _upgrade_v3_alert_fired_condition(ctx: Context) -> None:
    """Backfill legacy NULL AlertFired.condition rows in chart.db to ''."""
    directories = await ctx.platform.storage()
    await asyncio.to_thread(chart_store.migrate_v2_to_v3, Path(directories["dataDir"]))


module.data_format(3, {
    2: _upgrade_v2_research_layers,
    3: _upgrade_v3_alert_fired_condition,
})

module.on_migration(
    inspect_export=profile_migration.inspect_export,
    export_bundle=profile_migration.export_bundle,
    inspect_import=profile_migration.inspect_import,
    post_import=profile_migration.post_import,
    replace_paths=profile_migration.CHART_REPLACE_PATHS,
    extra_replace_paths=profile_migration.CHART_EXTRA_REPLACE_PATHS,
    preserve_paths=profile_migration.CHART_PRESERVE_PATHS,
)

module.setting("alertPopup", bool, True, title="Show popup", group="New alerts",
               description="Whether a new alert starts with a desktop popup; each alert can change it.")
module.setting("alertSound", bool, True, title="Play sound", group="New alerts",
               description="Whether a new alert starts with a sound; each alert can change it.")
module.setting("alertMobile", bool, True, title="Push via channels", group="New alerts",
               description="Whether a new alert pushes to notification channels when at least one channel is enabled; each alert can change it.")
module.setting("alertSoundId", Literal["default", "chime", "bell", "pulse", "ping"], "default",
               title="Alert sound", group="New alerts",
               description="Default sound played when an alert fires; each alert can pick a built-in or custom sound.",
               options={"default": "Default", "chime": "Chime", "bell": "Bell", "pulse": "Pulse", "ping": "Ping"})
module.setting("alertSoundDuration", Annotated[int, Field(ge=0, le=60)], 0,
               title="Sound duration (seconds)", group="New alerts",
               description="How long the alert sound plays (0 plays once; 1–60 loops for that many seconds).")
module.setting("alertSoundVolume", Annotated[int, Field(ge=0, le=100)], 80,
               title="Sound volume (%)", group="New alerts",
               description="Alert sound volume from 0 to 100 without changing the system volume.")
module.setting("wheelZoomSensitivity", Annotated[float, Field(ge=0.1, le=3.0)], 1.0,
               title="Wheel zoom sensitivity", group="Chart",
               description="How fast the mouse wheel zooms the chart: 1 is the standard speed, lower is slower. "
                           "Values are kept between 0.1 and 3.0.")

module.implement("developer.document_source", "indicator-docs", actions={"read": authoring.read, "write": authoring.write})
module.implement("developer.development_support", "indicators", actions={"invoke": authoring.invoke})


def _value(model) -> dict:
    """Chart's code reads requests as the JSON it was sent."""
    return model.model_dump(mode="json", by_alias=True, exclude_unset=True)


@module.changes
class ChartChanges:
    @staticmethod
    async def list(call_ids: list[str], run_id: str | None) -> list[dict]:
        return changes.listed(app.store, call_ids, run_id)

    @staticmethod
    async def revert(call_id: str, direction: str) -> None:
        changes.revert(app, call_id, direction)


@module.on_delete_workspace
async def delete_workspace(workspace_id: str, *, preview: bool) -> list[str]:
    return await app.delete_workspace(workspace_id, preview)


@module.stream(cursor=True, trigger=True)
async def alert_fired(params: m.AlertFilter, call: Call, cursor=None) -> AsyncIterator[m.AlertFired]:
    """One fact per actual alert firing in this workspace. Filter by alert or instrument. Times are epoch nanoseconds."""
    async for event in app.store.follow_firings(actions.workspace_of(call), params.alertId, params.instrumentId, cursor):
        yield event


@module.on_start
async def start(ctx: Context) -> None:
    global app
    directories = await ctx.platform.storage()
    app = ChartApp(
        ctx,
        Path(directories["dataDir"]),
        Path(directories["userDir"]) / "indicators",
        Path(directories["userDir"]) / "module-files" / "chart" / "sounds",
    )
    app.warm()  # the Pine worker pool and the catalog, before the frontend asks
    await migration.start_migration(app)
    # subscribed before the open workspaces are listed, so one opening in between is not missed
    changes = await ctx.subscribe("platform.workspace.changes")
    for workspace in await ctx.platform.open_workspaces():
        app.workspace_opened(workspace)
    app.watch_platform(changes, _follow_workspaces)
    app.watch_platform(await ctx.subscribe("platform.settings.changes"), _follow_settings)
    app.watch_platform(await ctx.subscribe("platform.modules.changes"), _follow_modules)
    await _subscribe_developer_events(ctx, app)


async def _subscribe_developer_events(ctx: Context, target_app: ChartApp) -> None:
    """Subscribe to optional Developer document/project events; silently degrade when Developer is absent."""
    target_app._indicator_fingerprint = target_app._indicator_dir_fingerprint()
    specs = (
        ("developer.document_changed", _follow_developer_documents),
        ("developer.projects_changed", _follow_developer_projects),
    )
    for event_name, handler in specs:
        if event_name in _developer_watch_names:
            continue
        try:
            sub = await ctx.subscribe(event_name)
        except ContractError as exc:
            if exc.code in _OPTIONAL_DEP_ERRORS:
                _LOG.debug("Optional Developer event %s unavailable (%s); falling back to manual/file checks", event_name, exc.code)
                continue
            raise
        _developer_watch_names.add(event_name)
        target_app.watch_platform(sub, lambda stream, h=handler, name=event_name: _run_developer_watch(stream, h, name, target_app))


async def _run_developer_watch(stream, handler, name: str, target_app: ChartApp) -> None:
    try:
        await handler(stream, target_app)
    except ContractError as exc:
        if exc.code in _OPTIONAL_DEP_ERRORS:
            _LOG.debug("Optional Developer event %s stopped (%s)", name, exc.code)
            return
        raise
    finally:
        _developer_watch_names.discard(name)


async def _follow_developer_documents(changes, target_app: ChartApp) -> None:
    """Hot-reload indicator catalog & open charts when Developer saves or deletes a user indicator."""
    async for change in changes:
        kind = change.get("kind") if isinstance(change, dict) else None
        ext = change.get("externalState") if isinstance(change, dict) else None
        if kind in ("saved", "resolved") or ext == "deleted":
            target_app.schedule_indicator_sync()


async def _follow_developer_projects(changes, target_app: ChartApp) -> None:
    """Refresh Chart's user indicator catalog when Developer project files change."""
    async for _change in changes:
        target_app.schedule_indicator_sync()


async def _follow_modules(changes) -> None:
    """Derived-value indicators, alerts, and optional Developer hooks react when modules change."""
    async for _change in changes:
        await app.modules_changed()
        if app is not None and getattr(app, "ctx", None) is not None:
            await _subscribe_developer_events(app.ctx, app)


async def _follow_workspaces(changes) -> None:
    """Alerts watch while their workspace is open; a closed workspace's charts go back to their saved revisions."""
    async for change in changes:
        if change["kind"] == "opened":
            app.workspace_opened(change["workspaceId"])
        elif change["kind"] == "closed":
            app.workspace_closed(change["workspaceId"])


async def _follow_settings(changes) -> None:
    """New alerts start from the settings of their workspace; the panels hear when they change."""
    async for change in changes:
        if change["module"] == "chart":
            await app.alert_defaults_changed(change["workspaceId"])


@module.on_copy_workspace
async def copy_workspace(source: str, copy: str) -> None:
    """A copied workspace gets its own copies of the charts and watchlists (alerts, screens stay with the original)."""
    app.copy_workspace(source, copy)


@module.private_routes
def routes(ctx: Context):
    """The Chart panel's own requests (``wire.ROUTES``) and its two streams over WebSockets: one chart's, and the
    workspace's alerts, watchlists, screens, templates and health."""
    from .routes import router
    return router(app)


# ── public actions: what AI, other modules and running code call; the panel does the same through its routes ──

@module.action(effects=["read"], errors=["not_found", "invalid_input", "too_large"],
               examples=[{"view": "list"}])
async def read_chart(input: m.ReadChartInput, call: Call) -> Answer:
    """Read the workspace's charts: what the user sees. view=list: every chart (chartId, symbol, timeframe, chart
    type, revision, saved, Market's data status while it is open, how many indicators, drawings and comparisons).
    view=one: one chart's panes, canUndo, canRedo, replay state, indicators (id, name, params, pane, live error and
    outputs), comparisons and drawings shown now (tool, points with ISO-8601 UTC times and prices, text), 50 drawings
    per page (nextCursor). Bars and indicator values come from read_data; change a chart with write_chart at its
    revision. view=layer with chartId and layerId returns the saved research layer or its JSON FileRef.
    view=workspace reads alert defaults and engine/storage health.
    view=templates lists global templates, or reads one including content by templateId."""
    return await actions.read_chart(app, _value(input), call)


@module.action(effects=["read"], errors=["not_found", "invalid_input", "too_large", "unavailable"],
               examples=[{"symbol": "okx:BTC/USDT", "timeframe": "1h", "indicators": [{"name": "rsi", "params": {"period": 14}}], "limit": 50}])
async def read_data(input: m.ReadDataInput, call: Call) -> Answer:
    """Bars and indicator values, as columns: of a chart (chartId: its series and every indicator on it, the values
    it shows), or of a symbol and timeframe with indicators computed without a chart (indicators: [{name,
    params, source?}], names from read_indicator, including source="derived" with "<provider>:<key>" metrics). Rows are closed bars, oldest first, the latest `limit` (default 100, max
    500) of the window Chart computes on (the latest 10,000 bars, the same window charts and alerts use, so the values
    are the chart's; for a series Market has not stored yet, a read with indicators answers once Market has filled
    that window, which can take a minute or more, and bars alone as soon as the asked rows are in); nextCursor pages
    back through the whole window. Columns: time (bar open, ISO-8601 UTC), open, high, low, close, volume, then
    <indicatorId>.<output> (null where the indicator has no value); `columns` picks some. indicators[].outputs names
    each output column; an indicator that cannot compute says why in its error and the others still come. status is
    Market's state of the series (connecting, live, delayed, history_only, market_closed, recovering, failed);
    forming is the bar still open. An answer over 18,000 characters fails with too_large and how many rows fit.
    Example: {"symbol":"okx:BTC/USDT","timeframe":"1h","indicators":[{"name":"rsi","params":{"period":14}}],
    "limit":50}."""
    return await actions.read_data(app, _value(input), call)


@module.action(effects={"path": "operation.op", "branches": {
    "create": {"effects": ["write"]},
    "edit": {"effects": ["write"], "target": "operation.chartId"},
    "remove": {"effects": ["delete"], "target": "operation.chartId"},
    "delete": {"effects": ["delete"], "target": "operation.chartId"},
    "undo": {"effects": ["write"], "target": "operation.chartId"},
    "redo": {"effects": ["write"], "target": "operation.chartId"},
}}, errors=["not_found", "invalid_input", "conflict", "too_large"],
               examples=[{"operation": {"op": "create", "symbol": "AAPL", "timeframe": "1d", "indicators": [{"name": "sma", "params": {"period": 200}}, {"name": "rsi", "params": {"period": 14}}]}},
                         {"operation": {"op": "edit", "chartId": "chart-1a2b", "baseRevision": 7, "changes": [{"kind": "indicator", "name": "ema", "params": {"period": 50}}]}}])
async def write_chart(input: m.WriteChartInput, call: Call) -> m.ChartChangeResult:
    """op=create makes a new chart {symbol, timeframe, chartType?, priceBasis?, adjustment?, indicators [{name, params, source?}]}
    (oscillators and external derived metrics get their own pane; external metrics use source="derived" and name="<provider>:<key>") and returns chartId, revision and openTarget; show it with platform.panels.open_target.
    op=edit applies changes at baseRevision (adding or changing selection, chart_type, indicator, drawing, comparison, layer); edits/removals/undo/redo on sync="layout" drawings automatically mirror to peer charts in the same layout.
    op=remove deletes indicators, drawings, comparisons or layers by id at baseRevision.
    op=delete deletes a chart document and closes its slot in mounted panels.
    op=undo / op=redo steps a chart's undo stack. Create also accepts layers:[ResearchLayer|FileRef], importId or copyOf alone.
    For panel edits pass commands instead of changes (see editing guide)."""
    with changes.recording(call):
        return await actions.write_chart(app, _value(input), call)


@module.action(effects=["write"], errors=["not_found", "invalid_input", "ui_required", "unavailable"],
               examples=[{"arrangement": "2h", "sync": {"symbol": True, "crosshair": True}}])
async def manage_panel(input: m.ManagePanelInput, call: Call) -> m.PanelLayoutState:
    """Manage a mounted Chart panel's multi-chart grid, slot charts, active chart, layout sync switches, chart locks,
    DOM ladder and right rail panel. Omit panelId to target the workspace's open Chart panel. Returns the updated layout."""
    return await actions.manage_panel(app, _value(input), call)


@module.action(effects=["write"], target="chartId", errors=["not_found", "invalid_input", "ui_required", "unavailable"],
               examples=[{"chartId": "chart-1a2b", "op": "goto_time", "at": "2026-01-15T12:00:00Z"}])
async def navigate_chart(input: m.NavigateChartInput, call: Call) -> m.NavigateChartResult:
    """Navigate an open chart's viewport: goto_time {at} centers on a timestamp (ISO-8601 or epoch ms), goto_range
    {from, to?} zooms a time range, jump_latest anchors to the newest bar, reset_view resets spacing and auto-scale,
    and set_auto_scale {autoScale} toggles price auto-scale. Returns the resulting visible range."""
    return await actions.navigate_chart(app, _value(input), call)


@module.action(effects=["write"], target="chartId", errors=["not_found", "invalid_input", "unavailable"],
               examples=[{"chartId": "chart-1a2b"}])
async def retry_indicator(input: m.RetryIndicatorInput, call: Call) -> m.RetryIndicatorResult:
    """Recompute one indicator instance (instanceId) or all indicators on an open chart."""
    return await actions.retry_indicator(app, _value(input), call)


@module.action(effects=["write"], errors=["not_found", "unavailable", "invalid_input"],
               examples=[{"chartId": "chart-1a2b", "bars": 500}])
async def backfill_chart(input: m.BackfillChart, call: Call) -> w.BackfillResult:
    """Extend an open chart's historical window by bars or back to an ISO date (one required). Read the added
    history with read_data or export_chart. Returns loaded, reachedStart and limitReached."""
    if (input.to is None) == (input.bars is None):
        raise ContractError("invalid_input", t("Give exactly one of to and bars"))
    body = w.Backfill(
        chartId=input.chartId,
        bars=input.bars,
        to=actions.ms_of(input.to, "to") if input.to is not None else None,
        direction=input.direction,
    )
    return await app.backfill(actions.workspace_of(call), body)


@module.action(effects=["write"], errors=["not_found", "unavailable", "invalid_input", "conflict"],
               examples=[{"operation": {"op": "start", "chartId": "chart-1a2b", "at": "2026-11-16"}}])
async def replay_chart(input: m.ReplayInput, call: Call) -> Answer:
    """Control bar replay on an open chart. Start at an ISO date/time, step by 1 to 1000 bars, or stop to return
    to live data. Returns active, current bar time (UTC epoch milliseconds) and end of window."""
    workspace, op = actions.workspace_of(call), input.operation
    flow = app.flow(workspace, op.chartId)
    if op.op == "start":
        await flow.start_replay(actions.ms_of(op.at, "at"))
    elif op.op == "step":
        await flow.step_replay(op.bars)
    else:
        await flow.stop_replay()
    return flow.replay_item()


@module.action(effects=["read"], errors=["not_found", "unavailable"],
               examples=[{"chartId": "chart-1a2b", "format": "parquet"}])
async def export_chart(input: w.ExportChart, call: Call) -> m.ExportedChart:
    """Export all closed bars and computed indicator columns of the open chart window to CSV, JSON or Parquet.
    Returns filename, mediaType, rows and file {path, sha256, bytes}. Chart keeps the file for 24 hours."""
    flow = app.flow(actions.workspace_of(call), input.chartId)
    columns = exports.table(flow)
    return await asyncio.to_thread(exports.hand_over, app.export_folder, exports.filename(flow, input.format),
                                   input.format, columns)


@module.action(effects={"path": "operation.op", "branches": {
    "save": {"effects": ["write"], "target": "operation.templateId"},
    "apply": {"effects": ["write"], "target": "operation.chartId"},
    "delete": {"effects": ["delete"], "target": "operation.templateId"},
}}, errors=["not_found", "invalid_input", "conflict"],
               examples=[{"operation": {"op": "save", "chartId": "chart-1a2b", "name": "Trend", "kind": "indicators"}}])
async def write_template(input: m.WriteTemplate, call: Call) -> Answer:
    """Save a global template from a chart, apply one at the chart's baseRevision, or delete by templateId.
    kind=indicators saves indicators and panes, chart saves appearance, drawing saves the selected tool's style
    and settings (drawingId required to save or apply). Read ids and content with read_chart view=templates."""
    with changes.recording(call):
        return await actions.write_template(app, input.operation, call)


@module.action(effects=["read"], errors=["not_found", "invalid_input", "too_large"],
               examples=[{"view": "one", "name": "rsi"}])
async def read_indicator(input: m.ReadIndicatorInput, call: Call) -> Answer:
    """The indicator library. view=list: built-in, user, and external derived indicators (name, source, title, shortTitle, category,
    overlay), filter by query, category or source ("builtin", "user", "derived"), 100 per page. view=one: description, visibleRange, inputs, outputs,
    alertConditions, load error/line, and user file uri. Pass includeSource=true (and optional file for multi-file
    folders) to read sourceCode and list folder files; long files paginate within 20,000 characters via startChar/nextChar (and nextCursor)."""
    return await actions.read_indicator(app, _value(input), call)


@module.action(effects={"path": "operation.op", "branches": {
    "create": {"effects": ["write", "code"]},
    "update": {"effects": ["write", "code"], "target": "operation.name"},
    "delete": {"effects": ["delete"], "target": "operation.name"},
    "reload": {"effects": ["write"]},
}}, errors=["not_found", "invalid_input", "conflict"],
               examples=[{"operation": {"op": "create", "name": "distance.py", "content": "\"\"\"@pyne\"\"\"\nfrom pynecore.lib import close, plot, script, ta\n\n@script.indicator(\"Distance from MA\", overlay=False)\ndef main():\n    plot(close - ta.sma(close, 50), \"Distance\")\n"}}])
async def write_indicator(input: m.WriteIndicatorInput, call: Call) -> m.IndicatorWritten:
    """Save a user indicator and run static AST pre-check + load check + 260-bar synthetic smoke run (guide:
    platform.ai.guide {module:"chart", topic:"indicators"}). op=create writes a new file, op=update replaces a file,
    op=delete removes an indicator, op=reload hot-reloads the catalog and open charts. Works even without Developer.
    Returns check with title, overlay, inputs, outputs, allNaOutputs, warnings, smokeRun, and error/line."""
    return await actions.write_indicator(app, _value(input), call)


@module.action(effects=["read"], errors=["not_found", "invalid_input", "too_large"],
               examples=[{"view": "log", "limit": 20}])
async def read_alert(input: m.ReadAlertInput, call: Call) -> Answer:
    """The workspace's alerts. view=list (20 per page, filter by state active, paused, triggered, expired) and
    view=one: target (a chart's series, a symbol and timeframe, or every member of a watchlist on a timeframe),
    conditions, frequency, state and why, Market's state of the series, outdated (an indicator changed since), last
    fired. view=log: triggers newest first (time, bar, symbol, message, value, delivery), optionally of one alertId;
    90 days are kept. Example: {"view":"log","limit":20}."""
    return await object_actions.read_alert(app, _value(input), call)


@module.action(effects={"path": "operation.op", "branches": {
    "create": {"effects": ["write"]},
    "update": {"effects": ["write"], "target": "operation.alertId"},
    "update_latest": {"effects": ["write"], "target": "operation.alertId"},
    "pause": {"effects": ["write"], "target": "operation.alertId"},
    "resume": {"effects": ["write"], "target": "operation.alertId"},
    "delete": {"effects": ["delete"], "target": "operation.alertId"},
    "clear_log": {"effects": ["delete"]},
}}, errors=["not_found", "invalid_input", "conflict"],
               examples=[{"operation": {"op": "create", "target": {"symbol": "okx:BTC/USDT", "timeframe": "1h"}, "conditions": [{"left": {"kind": "price"}, "op": "crossing_up", "right": {"kind": "value", "value": 100000}}]}},
                         {"operation": {"op": "update", "alertId": "<alertId>", "revision": 2, "frequency": "once_per_bar_close"}}])
async def write_alert(input: m.WriteAlertInput, call: Call) -> Answer:
    """Create and manage alerts. They watch while the workspace is open, on realtime bars only. op=create {target,
    conditions, frequency, expiresAt, message, name, channels}: target {chartId} (that chart's series), {symbol,
    timeframe} or {watchlistId, timeframe}; up to 5 conditions that must all hold: {left, op, right} with operands
    price, indicator (builtin, user, or external source="derived" with name="<provider>:<key>" and output="value"), drawing (a chart's drawing; not on watchlists), value; channel ops take a
    channel drawing or right and right2; moving ops take left, amount and bars; triggered takes an alertcondition.
    frequency once (default), once_per_bar, once_per_bar_close, once_per_minute. op=update at its revision merges:
    the fields given replace, null clears an optional one, the rest stay; op=update_latest switches an outdated alert
    to the latest on-disk indicator versions; op=pause, op=resume (also retries a failed one) at its revision;
    op=delete; op=clear_log clears the workspace alert log (or one firingId)."""
    with changes.recording(call):
        return await object_actions.write_alert(app, _value(input), call)


@module.action(effects=["write"],
               examples=[{}])
async def restart_indicators(input: m.RestartIndicatorsInput, call: Call) -> m.RestartIndicatorsInput:
    """Start Chart's indicator processes anew; the indicators on charts and alerts start again (the health
    status item's Restart)."""
    if app is None:
        raise ContractError("unavailable", t("Chart is starting"))
    app.engine.restart_pool()
    return {}


@module.action(effects=["write"], callers=["user"], examples=[{}])
async def retry_alert_save(input: w.Empty, call: Call) -> w.Empty:
    """Retry pending alert saves from the storage status item."""
    app.alerts.retry_saves(actions.workspace_of(call))
    return {}


@module.action(effects=["read"], callers=["user"], errors=["invalid_input"])
async def check_community_conflict(input: m.CommunityCheckConflictInput, call: Call) -> m.CommunityCheckConflictOutput:
    """Check whether importing a community indicator conflicts with an existing local user indicator or unsaved edits."""
    return await community_import.check_community_conflict(app, _value(input))


@module.action(effects=["write"], callers=["user"], errors=["invalid_input", "conflict"])
async def import_community(input: m.CommunityImportInput, call: Call) -> m.CommunityImportOutput:
    """Import a verified community indicator into the local My indicators directory without executing smoke runs."""
    return await community_import.import_community(app, _value(input))
