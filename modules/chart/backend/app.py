"""Chart's backend, composed: one object per workspace-independent service."""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import time
import uuid
from pathlib import Path

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import avwap, bars, exports, redirects, research
from .alert_sound import (
    DEFAULT_DURATION,
    DEFAULT_SOUND_ID,
    DEFAULT_VOLUME,
    SoundLibrary,
    SoundPlayer,
)
from .alerting import Alerts, Notifier
from .charts import Charts
from .feeds import Hub
from .flows import ChartFlow, same_series_attrs
from .marketdata import Market
from .orderflow_alerts import timeframe_ms
from .pine.engine import PineEngine
from .pine.indicators import Catalog, Indicators, Pins
from .signals import SignalHub
from .store import Store
from .watchlists import Watchlists
from .wire import AlertDefaults
from .workspace import Workspaces


class ChartApp:
    def __init__(self, ctx, data: Path, user_indicators: Path, user_sounds: Path | None = None):
        self.ctx = ctx
        self.data_dir = data
        self.defaults: dict[str, dict] = {}   # workspace → what its new alerts start with (Chart's settings)
        self.store = Store(data / "chart.db")
        self.layer_store = research.LayerStore(data / "research_layers")
        self.export_folder = data / "exports"
        self.module_data = data.parent.resolve()
        self.market = Market(ctx)
        self.hub = Hub(self.market)
        self.engine = PineEngine(data / "logs")
        self.signals = SignalHub(ctx)
        self.catalog = Catalog(self.engine, user_indicators)
        self.indicators = Indicators(self.engine, self.catalog, self.hub)
        self.workspaces = Workspaces(self.snapshot)
        self.charts = Charts(
            self.store,
            self.market,
            self.workspaces.publish,
            layer_store=self.layer_store,
            module_data=self.module_data,
        )
        self.watchlists = Watchlists(self.market)
        sounds_dir = user_sounds if user_sounds is not None else (user_indicators.parent / "module-files" / "chart" / "sounds")
        self.sound_library = SoundLibrary(sounds_dir)
        self.sound_player = SoundPlayer(self.sound_library)
        pins = Pins(self.catalog, data / "pinned_code")
        self.alerts = Alerts(self.store, self.hub, self.indicators, pins,
                             self.watchlists, self.charts,
                             self.workspaces.publish, Notifier(ctx, sound_player=self.sound_player),
                             defaults_of=lambda ws: self.defaults.get(ws, AlertDefaults().model_dump()))
        self.flows: dict[tuple[str, str], list[ChartFlow]] = {}
        self.avwap_cache = avwap.AvwapPrefixCache()
        self._export_downloads: dict[str, tuple[str, Path, str, str, float]] = {}
        self._ui_acks: dict[str, dict] = {}
        self._indicator_fingerprint: tuple[tuple[str, int, int], ...] | None = None
        self._indicator_sync_timer: asyncio.TimerHandle | None = None
        self.opening: dict[str, asyncio.Task] = {}
        self.platform_watches = []
        self.warming: asyncio.Task | None = None
        self.migration_task: asyncio.Task | None = None
        self.sent_health: dict | None = None
        self.engine.health_listeners.append(lambda _health: self.health_changed())
        self.store.failure_listeners.append(self.health_changed)
        self.prune_unreferenced_layers()

    def prune_unreferenced_layers(self) -> int:
        """Prune orphaned research-layer sidecar files not referenced by any surviving chart."""
        return self.charts.prune_unreferenced_layers()

    def warm(self) -> None:
        async def warming():
            await self.engine.warm()
            await self.catalog.entries()
        self.warming = asyncio.ensure_future(warming())

    def snapshot(self, workspace: str) -> dict:
        return {"alerts": self.alerts.all(workspace), "templates": self.templates(),
                "alertDefaults": self.defaults.get(workspace, AlertDefaults().model_dump()), "health": self.health()}

    def health(self) -> dict:
        pine = self.engine.health()
        return {"pine": {"state": pine["state"], "reason": pine["reason"]},
                "alertStore": {"state": "failing" if self.store.failure else "ok", "reason": self.store.failure}}

    def health_changed(self) -> None:
        health = self.health()
        if health != self.sent_health:
            self.sent_health = health
            self.workspaces.publish_all({"type": "health", **health})

    def workspace_stream(self, workspace: str):
        return self.workspaces.subscribe(workspace)

    async def has_active_notification_channels(self) -> bool:
        channels = await self.ctx.call("platform.notifications.channels", {})
        return any(bool(ch.get("enabled")) and bool(ch.get("configured")) for ch in channels)

    async def read_alert_defaults(self, workspace: str) -> dict:
        keys = ["alertPopup", "alertSound", "alertMobile", "alertSoundId", "alertSoundDuration", "alertSoundVolume"]
        values = (await self.ctx.call("platform.settings.read", {"module": "chart", "keys": keys,
                                                                 "workspaceId": workspace}))["values"]
        alert_mobile = bool(values.get("alertMobile", {}).get("value", True))
        mobile = alert_mobile and await self.has_active_notification_channels()
        self.defaults[workspace] = {
            "toast": values.get("alertPopup", {}).get("value", True),
            "sound": values.get("alertSound", {}).get("value", True),
            "mobile": mobile,
            "soundId": values.get("alertSoundId", {}).get("value", DEFAULT_SOUND_ID),
            "soundDuration": values.get("alertSoundDuration", {}).get("value", DEFAULT_DURATION),
            "soundVolume": values.get("alertSoundVolume", {}).get("value", DEFAULT_VOLUME),
        }
        return self.defaults[workspace]

    async def effective_alert_channels(self, workspace: str) -> dict:
        defaults = await self.read_alert_defaults(workspace)
        return {
            "toast": defaults["toast"],
            "sound": defaults["sound"],
            "mobile": defaults["mobile"],
        }

    async def alert_defaults_changed(self, workspace: str) -> None:
        """A global change reaches every open workspace that follows it."""
        for each in list(self.defaults) if workspace == "global" else [workspace]:
            if each in self.defaults:
                self.workspaces.publish(each, {"type": "alert_defaults", "value": await self.read_alert_defaults(each)})

    def copy_workspace(self, source: str, copy: str) -> None:
        """The copy gets its own saved charts (never unsaved orphans or dirty edits). Its panels still name the
        original charts; ``/charts/adopt`` tells them which copies are theirs. Watchlists and saved screens are
        copied by Market."""
        copies = {}
        for chart_id in self.store.charts(source, saved_only=True):
            copied = "chart-" + uuid.uuid4().hex[:12]
            if not self.store.copy_chart(chart_id, copied, copy):
                continue
            copies[chart_id] = copied
            self.store.put_object("chart_copy", {"id": f"{copy}:{chart_id}", "chart": copied}, copy)
        for record in self.store.objects("chart_copy", source):
            named = record["id"].removeprefix(f"{source}:")
            if record["chart"] in copies and named not in copies:
                self.store.put_object("chart_copy", {"id": f"{copy}:{named}", "chart": copies[record["chart"]]}, copy)

    async def adopt(self, workspace, body):
        """Which charts of this workspace stand for the charts its panels name (a copied workspace's panels name the
        original's)."""
        mapping = {}
        for chart_id in body.chartIds:
            record = self.store.object("chart_copy", f"{workspace}:{chart_id}")
            mapping[chart_id] = record["chart"] if record else chart_id
        return {"charts": mapping}

    async def delete_workspace(self, workspace, preview):
        charts = self.store.charts(workspace)
        alerts = [row["value"] for row in self.store.objects("alert", workspace)]
        if preview:
            return [*(f"Chart · {self.store.chart(key)['document']['instrument']['displaySymbol']}" for key in charts),
                    *(f"Alert · {value.get('name') or 'Alert'}" for value in alerts)]
        self.alerts.workspace_closed(workspace)
        self.watchlists.workspace_closed(workspace)
        pending = self.opening.pop(workspace, None)
        if pending:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        for value in alerts:
            self.alerts.records.pop(value["id"], None)
        self.alerts.loaded.discard(workspace)
        self.defaults.pop(workspace, None)
        for key in charts:
            self.charts.entries.pop(key, None)
        with self.store.transaction():
            for table in ("charts", "objects", "fired", "changes"):
                self.store.write(f"DELETE FROM {table} WHERE workspace=?", (workspace,))
        await self.charts.prune_unreferenced_layers_async()
        return []

    def flow(self, workspace: str, chart_id: str) -> ChartFlow:
        flows = self.flows.get((workspace, chart_id))
        if not flows:
            raise ContractError("unavailable", t("Open chart {chart_id} with platform.panels.open_target first", chart_id=chart_id))
        return flows[-1]

    async def chart_stream(self, workspace: str, chart_id: str):
        flow = ChartFlow(self.charts, self.hub, self.indicators, workspace, chart_id, signals=self.signals)
        flow.start()
        self.flows.setdefault((workspace, chart_id), []).append(flow)

        async def items():
            try:
                async for item in flow.out:
                    yield item
            finally:
                flows = self.flows.get((workspace, chart_id))
                if flows and flow in flows:
                    flows.remove(flow)
                self._fail_ui_acks(workspace, flow=flow)
                await flow.close()
        return items()

    # ── route handlers: (workspace, body model) → response ──

    async def open_chart(self, workspace, body):
        return self.charts.state(self.charts.entry(workspace, body.chartId))

    async def stored_layer(self, workspace, body):
        doc = self.charts.entry(workspace, body.chartId).document
        for layer in doc.layers:
            if layer.id == body.id:
                data = await asyncio.to_thread(self.layer_store.read, layer.digest)
                has_marker_file = self.layer_store.markers_path_for(layer.digest).is_file()
                if has_marker_file:
                    marker_count = data.get("markerCount")
                    if marker_count is None:
                        marker_count = len(data.get("markers") or ())
                    return {**data, "digest": layer.digest, "hasMarkerFile": True, "markerCount": marker_count}
                return data
        raise ContractError("not_found", t("No layer {id} on this chart", id=body.id))

    async def slice_layer_markers(self, workspace, body):
        """Unified viewport marker slicing for persisted chart layers (chartId + digest) or embedded FileRefs."""
        if body.chartId and body.digest:
            doc = self.charts.entry(workspace, body.chartId).document
            if not any(layer.digest == body.digest for layer in doc.layers):
                raise ContractError("not_found", t("No research layer with digest {digest} on this chart", digest=body.digest))
            return await asyncio.to_thread(
                self.layer_store.slice_markers,
                body.digest,
                start_ms=body.start,
                end_ms=body.end,
                limit=body.limit,
            )
        if body.markerFile is not None:
            path = await asyncio.to_thread(research.resolve_marker_file, body.markerFile, self.module_data)
            return await asyncio.to_thread(
                research.slice_marker_parquet,
                path,
                start_ms=body.start,
                end_ms=body.end,
                limit=body.limit,
            )
        raise ContractError("invalid_input", t("Provide chartId and digest, or markerFile"))

    async def research_file(self, ref):
        return await asyncio.to_thread(research.load_reference, ref, self.module_data)

    async def file_layer(self, workspace, body):
        layer = await self.research_file(body)
        research.check_layer(layer)
        payload = layer.model_dump(mode="json", by_alias=True)
        if layer.markerFile is not None:
            path = await asyncio.to_thread(research.resolve_marker_file, layer.markerFile, self.module_data)
            if payload.get("markerCount") is None:
                import pyarrow.parquet as pq
                payload["markerCount"] = int(await asyncio.to_thread(lambda: pq.ParquetFile(path).metadata.num_rows))
            payload["hasMarkerFile"] = True
        return payload

    async def layer_history(self, workspace, body):
        instrument, _ = await self.market.instrument(body.instrumentId)
        series = self.market.default_series(instrument, body.timeframe, adjustment=body.adjustment)
        columns = await research.history(self.market, instrument, series, research.milliseconds(body.window.start),
                                         research.milliseconds(body.window.to))
        return {"bars": columns, "zone": await self.market.timezone(instrument["calendarId"]),
                "priceFormat": bars.price_format(await self.market.price_increment(instrument),
                                                [str(value) for value in columns["close"][-500:]])}

    async def create_chart(self, workspace, body):
        return await self.charts.create(workspace, body.instrumentId, body.timeframe, body.importId, body.copyOf,
                                        price_basis=body.priceBasis)

    async def commit(self, workspace, body):
        return await self.charts.commit(
            workspace, body.chartId, body.baseRevision, body.commands, sync_chart_ids=body.syncChartIds,
        )

    async def undo(self, workspace, body):
        return self.charts.step(workspace, body.chartId, back=True, sync_chart_ids=getattr(body, "syncChartIds", ()))

    async def redo(self, workspace, body):
        return self.charts.step(workspace, body.chartId, back=False, sync_chart_ids=getattr(body, "syncChartIds", ()))

    async def save(self, workspace, body):
        self.charts.save(workspace, [item.model_dump() for item in body.charts])
        return {}

    async def backfill(self, workspace, body):
        self.charts.entry(workspace, body.chartId)
        return await self.flow(workspace, body.chartId).backfill(
            body.to, body.bars, direction=body.direction, end=body.end,
        )

    async def jump_latest(self, workspace, body):
        self.charts.entry(workspace, body.chartId)
        return await self.flow(workspace, body.chartId).jump_latest()

    async def avwap_prefix(self, workspace, body):
        entry = self.charts.entry(workspace, body.chartId)
        flow = self.flow(workspace, body.chartId)
        feed = flow.shown
        if not flow.current or feed is None or not feed.ready.is_set():
            raise ContractError("unavailable", t("The chart has no bars yet"))
        raw = feed.raw
        doc = flow.document or entry.document
        return await avwap.compute_avwap_prefix(
            self.market,
            raw.instrument,
            raw.series,
            body.anchorTime,
            body.windowStart,
            chart_type=doc.chartType,
            revision_hint=int(getattr(raw, "revision", 0)),
            cache=self.avwap_cache,
        )

    async def set_view(self, workspace, body):
        self.charts.entry(workspace, body.chartId)
        margin = {"rightMargin": body.rightMargin} if body.rightMargin else {}
        if body.bars is not None and body.left is None and body.right is None:
            view = {"bars": body.bars, **margin}
        elif body.bars is None and body.left is not None and body.right is not None and body.left <= body.right:
            view = {"left": body.left, "right": body.right, **margin}
        else:
            raise ContractError("invalid_input", t("Give left and right (left first), or bars"))
        self.flow(workspace, body.chartId).set_view(view)
        return {}

    def _fail_ui_acks(self, workspace: str, *, flow: ChartFlow | None = None) -> None:
        if self._indicator_sync_timer is not None:
            self._indicator_sync_timer.cancel()
            self._indicator_sync_timer = None
        for pending in list(self._ui_acks.values()):
            if pending["workspace"] != workspace:
                continue
            if flow is not None and pending.get("flow") is not flow:
                continue
            if not pending["future"].done():
                pending["future"].set_exception(
                    ContractError("ui_required", t("Chart panel closed before completing the command"))
                )

    async def ack_ui_command(self, workspace, body):
        pending = self._ui_acks.get(body.requestId)
        if pending is None or pending["workspace"] != workspace or pending["future"].done():
            return {}
        if body.ignored:
            pending["ignored"] += 1
            if pending["ignored"] >= pending["expected"]:
                code = body.errorCode or "not_found"
                msg = body.errorMessage or t("No matching Chart panel is open in this workspace")
                pending["future"].set_exception(ContractError(code, msg))
            return {}
        if body.ok:
            pending["future"].set_result(body.result or {})
        else:
            code = body.errorCode or "unavailable"
            msg = body.errorMessage or t("Chart panel could not complete the command")
            pending["future"].set_exception(ContractError(code, msg))
        return {}

    async def send_panel_command(self, workspace: str, command: dict, timeout: float = 10.0) -> dict:
        outboxes = self.workspaces.outboxes.get(workspace) or []
        if not outboxes:
            raise ContractError("ui_required", t("Open a Chart panel in this workspace first"))
        request_id = "ui-" + uuid.uuid4().hex[:12]
        future = asyncio.get_running_loop().create_future()
        self._ui_acks[request_id] = {"future": future, "expected": len(outboxes), "ignored": 0, "workspace": workspace}
        try:
            self.workspaces.publish(workspace, {"type": "panel_command", "requestId": request_id, "command": command})
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            raise ContractError(
                "unavailable",
                t("Chart panel did not respond within {seconds} seconds", seconds=f"{timeout:.0f}"),
            ) from None
        finally:
            self._ui_acks.pop(request_id, None)

    async def send_chart_navigation(self, workspace: str, chart_id: str, command: dict, timeout: float = 10.0) -> dict:
        self.charts.entry(workspace, chart_id)
        flows = self.flows.get((workspace, chart_id))
        if not flows:
            raise ContractError("ui_required", t("Open chart {chart_id} with platform.panels.open_target first", chart_id=chart_id))
        flow = flows[-1]
        request_id = "nav-" + uuid.uuid4().hex[:12]
        future = asyncio.get_running_loop().create_future()
        self._ui_acks[request_id] = {"future": future, "expected": 1, "ignored": 0, "workspace": workspace, "flow": flow}
        try:
            flow.out.put({"type": "navigate", "requestId": request_id, **command})
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            raise ContractError(
                "unavailable",
                t("Chart view did not respond within {seconds} seconds", seconds=f"{timeout:.0f}"),
            ) from None
        finally:
            self._ui_acks.pop(request_id, None)

    async def delete_chart(self, workspace: str, chart_id: str) -> dict:
        deleted = self.charts.delete(workspace, chart_id, prune=False)
        for flow in list(self.flows.pop((workspace, chart_id), ())):
            self._fail_ui_acks(workspace, flow=flow)
            await flow.close()
        await self.charts.prune_unreferenced_layers_async()
        return deleted

    async def refresh_chart(self, workspace, body):
        self.charts.entry(workspace, body.chartId)
        await self.flow(workspace, body.chartId).refresh(force=bool(getattr(body, "force", False)))
        return {}

    async def retry_indicator(self, workspace, body):
        self.charts.entry(workspace, body.chartId)
        await self.flow(workspace, body.chartId).retry_indicator(body.instanceId)
        return {}

    def _peer_flows(self, workspace: str, primary_id: str, sync_ids: list[str] | tuple[str, ...]) -> list[ChartFlow]:
        peers: list[ChartFlow] = []
        seen: set[str] = {primary_id}
        for cid in sync_ids:
            if not cid or cid in seen:
                continue
            seen.add(cid)
            open_flows = self.flows.get((workspace, cid))
            if open_flows:
                peers.append(open_flows[-1])
        return peers

    @staticmethod
    def _flow_tf_ms(flow: ChartFlow) -> int:
        doc = flow.document or flow.latest_document
        tf = doc.series.get("timeframe") if doc is not None else None
        return timeframe_ms(tf) or (10**12)

    @staticmethod
    def _pick_sub_source(target: ChartFlow, pool: list) -> object | None:
        doc = target.document or target.latest_document
        if doc is None:
            return None
        target_inst = doc.instrument.get("instrumentId")
        target_tf = timeframe_ms(doc.series.get("timeframe"))
        if not target_inst or target_tf is None:
            return None
        best = None
        best_tf: int | None = None
        for raw in pool:
            if raw is None or raw.instrument.get("instrumentId") != target_inst:
                continue
            if not same_series_attrs(doc.series, raw.series):
                continue
            tf = timeframe_ms(raw.series.get("timeframe"))
            if tf is not None and tf < target_tf and (best_tf is None or tf < best_tf):
                best = raw
                best_tf = tf
        return best

    async def start_replay(self, workspace, body):
        self.charts.entry(workspace, body.chartId)
        primary = self.flow(workspace, body.chartId)
        primary_raw = await primary.start_replay(body.at)
        clock_ms = primary_raw.at
        peers = self._peer_flows(workspace, body.chartId, getattr(body, "syncChartIds", ()))
        peers.sort(key=self._flow_tf_ms)
        started_raws = [primary_raw]
        warnings: list[str] = []
        for peer in peers:
            sub_source = self._pick_sub_source(peer, started_raws)
            try:
                peer_raw = await peer.start_replay(clock_ms, clock_ms=clock_ms, sub_source=sub_source)
                started_raws.append(peer_raw)
            except ContractError as exc:
                logging.getLogger("talyx.chart").warning("Skipped synced replay peer %s: %s", peer.chart_id, exc.message)
                doc = peer.document or peer.latest_document
                if doc is not None:
                    sym = doc.instrument.get("displaySymbol") or doc.instrument.get("symbol") or peer.chart_id
                    tf = doc.series.get("timeframe") or ""
                    label = f"{sym} ({tf})" if tf else sym
                else:
                    label = peer.chart_id
                warnings.append(t("Synced chart {label} could not start replay: {reason}", label=label, reason=exc.message))
        return {"warnings": warnings}

    async def step_replay(self, workspace, body):
        self.charts.entry(workspace, body.chartId)
        primary = self.flow(workspace, body.chartId)
        await primary.step_replay(body.bars)
        if primary.replay is None:
            return {}
        clock_ms = primary.replay.raw.at
        peers = self._peer_flows(workspace, body.chartId, getattr(body, "syncChartIds", ()))
        peers.sort(key=self._flow_tf_ms)
        active_raws = [primary.replay.raw] + [p.replay.raw for p in peers if p.replay is not None]
        for peer in peers:
            if peer.replay is None:
                continue
            sub_source = self._pick_sub_source(peer, active_raws)
            await peer.advance_replay_to(clock_ms, sub_source=sub_source)
        return {}

    async def stop_replay(self, workspace, body):
        self.charts.entry(workspace, body.chartId)
        await self.flow(workspace, body.chartId).stop_replay()
        for peer in self._peer_flows(workspace, body.chartId, getattr(body, "syncChartIds", ())):
            if peer.replay is not None:
                await peer.stop_replay()
        return {}

    async def export_chart(self, workspace, body):
        self.charts.entry(workspace, body.chartId)
        flow = self.flow(workspace, body.chartId)
        bar_columns, indicator_snaps = exports.snapshot(flow)
        export_name = exports.filename(flow, body.format)

        def _build() -> dict:
            columns = exports.assemble_table(bar_columns, indicator_snaps)
            return exports.hand_over(self.export_folder, export_name, body.format, columns)

        result = await asyncio.to_thread(_build)
        now = time.time()
        cutoff = now - 86_400
        for stale_id in [k for k, v in self._export_downloads.items() if v[4] < cutoff]:
            self._export_downloads.pop(stale_id, None)
        while len(self._export_downloads) >= 256:
            oldest_id = min(self._export_downloads, key=lambda k: self._export_downloads[k][4])
            self._export_downloads.pop(oldest_id, None)
        download_id = uuid.uuid4().hex
        self._export_downloads[download_id] = (
            workspace,
            Path(result["file"]["path"]),
            result["mediaType"],
            result["filename"],
            now,
        )
        return {**result, "downloadId": download_id}

    def export_download(self, workspace: str, download_id: str) -> tuple[Path, str, str]:
        entry = self._export_downloads.get(download_id)
        if entry is None:
            raise ContractError("not_found", t("Export download not found or expired"))
        owner, path, media_type, fname, created = entry
        if owner != workspace:
            raise ContractError("not_found", t("Export download not found or expired"))
        if time.time() - created > 86_400:
            self._export_downloads.pop(download_id, None)
            raise ContractError("not_found", t("Export download not found or expired"))
        if not path.is_file():
            self._export_downloads.pop(download_id, None)
            raise ContractError("not_found", t("Export file is no longer available"))
        return path, media_type, fname

    def templates(self) -> list[dict]:
        """Indicator, chart-settings and drawing templates: global, every workspace sees them."""
        return sorted((record["value"] for record in self.store.objects("template")), key=lambda item: item["name"])

    def template(self, template_id: str) -> dict:
        record = self.store.object("template", template_id)
        if record is None:
            raise ContractError("not_found", t("No template {template_id}", template_id=template_id))
        return record["value"]

    async def save_template(self, workspace, body):
        if body.templateId is not None and self.store.object("template", body.templateId) is None:
            raise ContractError("not_found", t("No template {templateId}", templateId=body.templateId))
        value = {"id": body.templateId or "tp-" + uuid.uuid4().hex[:12], "kind": body.kind, "name": body.name,
                 "content": body.content}
        self.store.put_object("template", {"id": value["id"], "value": value}, None)
        self.workspaces.publish_all({"type": "template", "value": value})
        return value

    async def delete_template(self, workspace, body):
        if self.store.object("template", body.templateId) is None:
            raise ContractError("not_found", t("No template {templateId}", templateId=body.templateId))
        self.store.delete_object("template", body.templateId)
        self.workspaces.publish_all({"type": "template_removed", "id": body.templateId})
        return {}

    async def create_alert(self, workspace, body):
        return await self.alerts.create(workspace, body.spec.model_dump())

    async def update_alert(self, workspace, body):
        return await self.alerts.update(workspace, body.alertId, body.revision, body.spec.model_dump())

    async def update_alert_latest(self, workspace, body):
        return await self.alerts.update_to_latest(workspace, body.alertId, body.revision)

    async def check_alert_health(self, workspace, body):
        await self.alerts.check_health_async(workspace)
        return {}

    async def list_sounds(self, workspace, body):
        return {"sounds": await asyncio.to_thread(self.sound_library.list)}

    async def upload_sound(self, workspace, body):
        try:
            raw = base64.b64decode(body.data, validate=True)
        except (ValueError, binascii.Error):
            raise ContractError("invalid_input", t("Invalid audio upload payload")) from None
        return await asyncio.to_thread(self.sound_library.upload, body.name, raw)

    async def delete_sound(self, workspace, body):
        await asyncio.to_thread(self.sound_library.delete, body.soundId)
        return {}

    async def preview_sound(self, workspace, body):
        self.sound_player.play(
            body.soundId,
            volume=body.volume / 100.0,
            duration=float(body.duration),
            fallback_default=False,
        )
        return {}

    async def stop_sound(self, workspace, body):
        self.sound_player.stop()
        return {}

    async def set_alert_state(self, workspace, body):
        return self.alerts.set_state(workspace, body.alertId, body.revision, body.state)

    async def pause_all_alerts(self, workspace, body):
        return self.alerts.pause_all(workspace)

    async def restart_inactive_alerts(self, workspace, body):
        return self.alerts.restart_inactive(workspace)

    async def delete_alert(self, workspace, body):
        self.alerts.delete(workspace, body.alertId)
        return {}

    async def delete_inactive_alerts(self, workspace, body):
        return self.alerts.delete_inactive(workspace)

    async def alert_log(self, workspace, body):
        return self.alerts.log(workspace, body.alertId, body.before, body.limit)

    async def clear_alert_log(self, workspace, body):
        return self.alerts.clear_log(workspace, body.id)

    def _indicator_dir_fingerprint(self) -> tuple[tuple[str, int, int], ...]:
        """Lightweight mtime/size snapshot of user indicator files for Developer sync and fallback detection."""
        root = self.catalog.user_dir
        if not root.is_dir():
            return ()
        items: list[tuple[str, int, int]] = []
        try:
            for entry in root.iterdir():
                if entry.is_file() and entry.suffix.lower() == ".py":
                    st = entry.stat()
                    items.append((entry.name, st.st_mtime_ns, st.st_size))
                elif entry.is_dir():
                    main = entry / "main.py"
                    if main.is_file():
                        st = main.stat()
                        items.append((f"{entry.name}/main.py", st.st_mtime_ns, st.st_size))
        except OSError:
            return ()
        items.sort()
        return tuple(items)

    def sync_user_indicators_if_changed(self, *, force: bool = False) -> bool:
        """Reload catalog and open charts when user indicator files on disk changed (or ``force``)."""
        current = self._indicator_dir_fingerprint()
        if not force and self._indicator_fingerprint is not None and current == self._indicator_fingerprint:
            return False
        self._indicator_fingerprint = current
        self.notify_indicators_changed()
        return True

    def schedule_indicator_sync(self, *, force: bool = False, delay: float = 0.08) -> None:
        """Debounced indicator reload triggered by Developer save/project events."""
        if self._indicator_sync_timer is not None:
            self._indicator_sync_timer.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.sync_user_indicators_if_changed(force=force)
            return

        def _run() -> None:
            self._indicator_sync_timer = None
            self.sync_user_indicators_if_changed(force=force)

        self._indicator_sync_timer = loop.call_later(delay, _run)

    async def catalog_entries(self, workspace, body):
        self._indicator_fingerprint = self._indicator_dir_fingerprint()
        return {"folder": str(self.catalog.user_dir.resolve()), "entries": await self.catalog.entries()}

    def notify_indicators_changed(self) -> None:
        """Broadcast catalog refresh, evict stale warm user indicator caches, hot-reload open charts, and refresh alert outdated flags."""
        self._indicator_fingerprint = self._indicator_dir_fingerprint()
        self.indicators.evict_warm_user_indicators()
        self.workspaces.publish_all({"type": "catalog"})
        for flows in list(self.flows.values()):
            for flow in list(flows):
                flow.reload_indicators()
        self.alerts.check_health()

    async def reload_indicators(self, workspace, body):
        self.notify_indicators_changed()
        return {}

    async def modules_changed(self) -> None:
        """Re-evaluate active native derived-value streams when modules change."""
        await self.indicators.derived.on_modules_changed()

    def handlers(self) -> dict:
        return {"/layers/history": self.layer_history, "/layers/stored": self.stored_layer,
                "/layers/file": self.file_layer, "/layers/markers": self.slice_layer_markers,
                "/charts/open": self.open_chart, "/charts/adopt": self.adopt, "/charts/create": self.create_chart, "/charts/commit": self.commit,
                "/charts/undo": self.undo, "/charts/redo": self.redo, "/charts/save": self.save,
                "/charts/backfill": self.backfill, "/charts/jump-latest": self.jump_latest,
                "/charts/avwap-prefix": self.avwap_prefix, "/charts/view": self.set_view,
                "/charts/refresh": self.refresh_chart,
                "/charts/retry-indicator": self.retry_indicator, "/charts/export": self.export_chart,
                "/panel/ack": self.ack_ui_command,
                "/replay/start": self.start_replay, "/replay/step": self.step_replay, "/replay/stop": self.stop_replay,
                "/indicators/catalog": self.catalog_entries, "/indicators/reload": self.reload_indicators,
                "/alerts/create": self.create_alert, "/alerts/update": self.update_alert,
                "/alerts/update-latest": self.update_alert_latest, "/alerts/check-health": self.check_alert_health,
                "/alerts/state": self.set_alert_state, "/alerts/pause-all": self.pause_all_alerts,
                "/alerts/restart-inactive": self.restart_inactive_alerts, "/alerts/delete": self.delete_alert,
                "/alerts/delete-inactive": self.delete_inactive_alerts, "/alerts/log": self.alert_log,
                "/alerts/log/clear": self.clear_alert_log,
                "/sounds/list": self.list_sounds, "/sounds/upload": self.upload_sound,
                "/sounds/delete": self.delete_sound, "/sounds/preview": self.preview_sound, "/sounds/stop": self.stop_sound,
                "/templates/save": self.save_template, "/templates/delete": self.delete_template}

    def workspace_opened(self, workspace: str) -> None:
        """Alerts follow after merged instruments are replaced (alerts made meanwhile follow at once). Closing the
        workspace ends the opening; one that ends anyway after the close starts nothing."""
        prev = self.opening.pop(workspace, None)
        if prev is not None:
            prev.cancel()
        self.alerts.open.add(workspace)
        self.watchlists.workspace_opened(workspace)

        async def opened():
            try:
                previous = self.defaults.get(workspace, AlertDefaults().model_dump())
                try:
                    loaded = await self.read_alert_defaults(workspace)
                    if loaded != previous:
                        self.workspaces.publish(workspace, {"type": "alert_defaults", "value": loaded})
                except Exception as error:  # noqa: BLE001 -- settings read errors must never block workspace alerts
                    logging.getLogger("talyx.chart").warning("Could not read alert defaults for %s: %s", workspace, error)
                await redirects.apply(workspace, self)
                if self.opening.get(workspace) is task:
                    self.alerts.workspace_opened(workspace)
            finally:
                if self.opening.get(workspace) is task:
                    del self.opening[workspace]
        task = asyncio.ensure_future(opened())
        self.opening[workspace] = task

    def workspace_closed(self, workspace: str) -> None:
        self._fail_ui_acks(workspace)
        opening = self.opening.pop(workspace, None)
        if opening is not None:
            opening.cancel()
        for key in [k for k in self.flows if k[0] == workspace]:
            for flow in list(self.flows.pop(key, [])):
                flow.out.end()
        self.defaults.pop(workspace, None)
        self.alerts.workspace_closed(workspace)
        self.watchlists.workspace_closed(workspace)
        self.charts.workspace_closed(workspace)
        if not self.flows:
            self.indicators.flush_warm()
            self.hub.schedule_flush_warm()

    def watch_platform(self, changes, follow) -> None:
        task = asyncio.create_task(follow(changes), name=changes.name)
        self.platform_watches.append((changes, task))
        task.add_done_callback(self._watch_ended)

    @staticmethod
    def _watch_ended(task: asyncio.Task) -> None:
        if task.cancelled() or (error := task.exception()) is None:
            return
        if isinstance(error, ContractError) and (error.code, error.message) == ("unavailable", "TALYX is closing"):
            return
        logging.getLogger("talyx.chart").error("%s subscription failed", task.get_name(), exc_info=error)

    async def close(self) -> None:
        if self._indicator_sync_timer is not None:
            self._indicator_sync_timer.cancel()
            self._indicator_sync_timer = None
        for pending in list(self._ui_acks.values()):
            if not pending["future"].done():
                pending["future"].cancel()
        self._ui_acks.clear()
        for _, task in self.platform_watches:
            task.cancel()
        for changes, task in self.platform_watches:
            await asyncio.gather(task, return_exceptions=True)  # the callback reports unexpected failures
            await changes.close()
        self.platform_watches.clear()
        for task in self.opening.values():
            task.cancel()
        if self.warming is not None:
            self.warming.cancel()
        if self.migration_task is not None and not self.migration_task.done():
            self.migration_task.cancel()
            await asyncio.gather(self.migration_task, return_exceptions=True)
        await self.alerts.close()
        self.indicators.flush_warm()
        await self.indicators.derivatives.aclose()
        await self.indicators.derived.close()
        await self.signals.close()
        self.sound_player.close()
        await self.watchlists.close()
        await self.hub.close()
        await self.engine.close()
        self.store.close()
