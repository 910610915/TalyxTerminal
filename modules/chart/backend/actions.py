"""Chart's public actions: what AI, other modules and running code call.

Each action calls the same backend function the Chart panel's private routes call; nothing here
keeps state of its own. Reads stay within 20,000 characters (``read_data`` within 18,000, as
Market's) and fail with ``too_large`` saying how many items fit instead of cutting the answer.
Times are ISO-8601 UTC.
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import ntpath
import shutil
import uuid
from bisect import bisect_left
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError
from talyx_sdk import ContractError
from talyx_sdk.atomic import write_text_atomic
from talyx_sdk.i18n import t

from vocabulary.python.types import FileRef

from . import authoring, exports, wire
from .charts import MAX_CHARTS_PER_WORKSPACE
from .derived import parse_derived_id
from .derived_native import (
    derived_catalog_entry,
    is_derived_indicator,
    parse_derived_ref,
)
from .document import COMMANDS, PRICE_PANE, Indicator, drawing_group
from .feeds import is_feed_historical
from .flows import PROJECTED
from .models import ResearchLayer
from .orderflow import NATIVE_OUTPUTS, is_native_builtin
from .pine import preflight
from .pine.indicators import ALERT_CONDITION

READ_LIMIT = 20_000
DATA_LIMIT = 18_000
READY_SECONDS = 60.0  # the asked rows of a read of bars alone from Market
COMPUTE_SECONDS = 120.0  # an indicator's first output on it


# ── shared helpers ──


def workspace_of(call_ctx) -> str:
    workspace = call_ctx.workspace_id
    if not workspace:
        raise ContractError("invalid_input", t("Chart's actions act in a workspace; this call names none"))
    return workspace


def iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def ms_of(text: str, field: str) -> int:
    """An ISO-8601 date or time (UTC unless it says otherwise) as epoch milliseconds."""
    try:
        moment = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError as error:
        raise ContractError("invalid_input", t("{field}: not an ISO-8601 date or time: {text}", field=field, text=text)) from error
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int(moment.timestamp() * 1000)


def ms_of_any(raw: str | int, field: str) -> int:
    """Accept an ISO-8601 string or UTC epoch milliseconds integer."""
    if isinstance(raw, bool):
        raise ContractError("invalid_input", t("{field}: expected an ISO-8601 date/time or epoch milliseconds", field=field))
    if isinstance(raw, int):
        if raw < 0:
            raise ContractError("invalid_input", t("{field}: timestamp must be non-negative", field=field))
        return raw
    return ms_of(str(raw), field)


def encode_cursor(value: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode()


def decode_cursor(text: str | None) -> dict:
    if not text:
        return {}
    try:
        return json.loads(base64.urlsafe_b64decode(text.encode()))
    except ValueError as error:
        raise ContractError("invalid_input", t("Unknown cursor")) from error


def characters(value) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def fitted(build, count: int, limit: int = READ_LIMIT) -> dict:
    """``build(count)`` when it fits in ``limit`` characters; otherwise ``too_large`` saying the
    largest count that does (asked again with that limit and the same cursor, it fits)."""
    answer = build(count)
    if characters(answer) <= limit:
        return answer
    low, high = 0, count
    while low < high:
        middle = (low + high + 1) // 2
        if characters(build(middle)) <= limit:
            low = middle
        else:
            high = middle - 1
    if low == 0:
        raise ContractError(
            "too_large",
            t("The answer is over {limit} characters even for a single item; narrow the request or paginate by character offset", limit=limit),
            {"limitCharacters": limit, "fits": 0},
            execution="failed",
        )
    raise ContractError("too_large", t("The answer is over {limit} characters; ask again with limit={low} (the same cursor continues from the same place)", limit=limit, low=low),
                        {"limitCharacters": limit, "fits": low}, execution="failed")


def _paginate_source(answer: dict, full_source: str, start_char: int, max_chars: int | None, limit: int = READ_LIMIT) -> dict:
    """Slice ``full_source`` from ``start_char`` so the full JSON response stays within ``limit`` characters."""
    total = len(full_source)
    offset = max(0, min(start_char, total))
    remaining = total - offset
    cap = remaining if max_chars is None else min(remaining, max_chars)

    def build_part(length: int) -> dict:
        end = offset + length
        next_char = end if end < total else None
        part = {
            **answer,
            "sourceCode": full_source[offset:end],
            "startChar": offset,
            "nextChar": next_char,
            "totalChars": total,
        }
        if next_char is not None:
            part["nextCursor"] = encode_cursor({"startChar": next_char})
        return part

    if cap == 0:
        part = build_part(0)
        if characters(part) <= limit:
            return part
        raise ContractError(
            "too_large",
            t("The indicator metadata alone exceeds {limit} characters", limit=limit),
            {"limitCharacters": limit, "fits": 0},
            execution="failed",
        )
    full_candidate = build_part(cap)
    if characters(full_candidate) <= limit:
        return full_candidate
    low, high = 0, cap
    while low < high:
        middle = (low + high + 1) // 2
        if characters(build_part(middle)) <= limit:
            low = middle
        else:
            high = middle - 1
    if low == 0:
        raise ContractError(
            "too_large",
            t("The indicator metadata exceeds {limit} characters; no room remains for sourceCode", limit=limit),
            {"limitCharacters": limit, "fits": 0},
            execution="failed",
        )
    return build_part(low)


async def _layout_sync_chart_ids(app, workspace: str, chart_id: str) -> list[str]:
    """Resolve peer chart ids sharing a mounted Chart panel layout with ``chart_id`` for layout-synced drawings."""
    try:
        listed = await app.ctx.call("platform.panels.list", {}, workspace=workspace)
    except (ContractError, KeyError, AttributeError):
        return []
    panels = listed.get("panels") if isinstance(listed, dict) else None
    if not isinstance(panels, list):
        return []
    peers: list[str] = []
    seen: set[str] = {chart_id}
    for panel in panels:
        if not isinstance(panel, dict) or panel.get("type") != "chart.main":
            continue
        view = panel.get("view")
        refs = view.get("refs") if isinstance(view, dict) else None
        charts = refs.get("charts") if isinstance(refs, dict) else None
        if not isinstance(charts, list) or chart_id not in charts:
            continue
        for peer_id in charts:
            if isinstance(peer_id, str) and peer_id and peer_id not in seen:
                seen.add(peer_id)
                peers.append(peer_id)
    return peers


def _document_has_synced_drawings(document) -> bool:
    return any(
        item.sync == "layout" and item.paneId == PRICE_PANE
        for group in document.drawings.values()
        for item in group
    )


def paged(items: list, value: dict, default: int, maximum: int, make) -> dict:
    """``make(page, nextCursor)`` for the page of ``items`` the request's cursor and limit name."""
    count = min(int(value.get("limit", default)), maximum)
    offset = int(decode_cursor(value.get("cursor")).get("offset", 0))

    def build(size: int) -> dict:
        end = offset + size
        return make(items[offset:end], encode_cursor({"offset": end}) if end < len(items) else None)
    return fitted(build, count)


def symbol_of(instrument: dict) -> str:
    """Market's text for an instrument: venue:symbol for exchange contracts, the code for stocks."""
    return instrument["symbol"] if instrument["identityVersion"] == 2 else \
        f"{instrument['venueId']}:{instrument['symbol']}"


async def resolve(app, symbol: str) -> dict:
    record, = await app.market.records([symbol])
    return record


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def indicator_ref(item: dict, catalog) -> dict:
    """``{source, id}`` of an indicator an action is asked to run."""
    name = item.get("name")
    if not name:
        raise ContractError("invalid_input", t("Indicator operand needs its name"))
    if item.get("source") == "derived":
        provider, key = parse_derived_ref({"source": "derived", "id": name})
        return {"source": "derived", "id": f"{provider}:{key}"}
    if not item.get("source") and isinstance(name, str) and parse_derived_id(name) is not None:
        return {"source": "derived", "id": name}
    for ref in catalog.refs():  # built-ins come first when the caller only gives a name
        if ref["id"] == name and (not item.get("source") or ref["source"] == item["source"]):
            return ref
    raise ContractError("not_found", t("No indicator {name} with that source; read_indicator lists them", name=name))


async def _describe_indicator(app, ref: dict, *, instrument_id: str | None = None) -> dict:
    """Describe built-in, user, or external derived indicator definitions."""
    if is_derived_indicator(ref):
        provider, key = parse_derived_ref(ref)
        items: list[dict] = []
        if instrument_id is not None:
            try:
                items = await app.market.derived_catalog(instrument_id=instrument_id, provider=provider)
            except ContractError:
                items = []
        match = next((item for item in items if item.get("provider") == provider and item.get("key") == key), None)
        if match is None:
            try:
                all_items = await app.market.derived_catalog(provider=provider)
            except ContractError:
                all_items = []
            match = next((item for item in all_items if item.get("provider") == provider and item.get("key") == key), None)
        if match is None:
            raise ContractError("not_found", t("No external data metric {name}", name=ref["id"]))
        return derived_catalog_entry(match)
    return await app.catalog.describe(ref)


def _with_derived_defaults(definition: dict, params: dict | None) -> dict:
    merged = _with_default_params(definition.get("inputs") or [], params)
    for field, meta_key in (("label", "title"), ("unit", "unit"), ("binding", "binding")):
        val = definition.get(meta_key)
        if field not in merged and isinstance(val, str) and val:
            merged[field] = val
    return merged


# ── read_chart ──


def drawing_view(drawing) -> dict:
    value = drawing.model_dump(mode="json", by_alias=True, exclude_defaults=True)
    value["points"] = [{"time": iso(point.time), "price": point.price} for point in drawing.points]
    value.setdefault("paneId", PRICE_PANE)
    return value


def chart_summary(app, entry, workspace: str | None = None) -> dict:
    document = entry.document
    series_id = document.series["seriesId"]
    feed = None
    if workspace is not None:
        open_flows = app.flows.get((workspace, entry.id))
        if open_flows and open_flows[-1].feed is not None:
            feed = open_flows[-1].feed.raw
    if feed is None:
        feed = app.hub.feeds.get(f"{series_id}@{entry.id}") or app.hub.feeds.get(series_id)
    status = feed.status if feed is not None else None
    return {"chartId": entry.id, "symbol": symbol_of(document.instrument),
            "instrumentId": document.instrument["instrumentId"], "timeframe": document.series["timeframe"],
            "priceBasis": document.series["priceBasis"], "adjustment": document.series["adjustment"],
            "chartType": document.chartType, "revision": entry.revision,
            "saved": app.charts.is_saved(entry),
            "status": None if status is None else {"state": status["state"], "problem": status["problem"]},
            "indicators": len(document.indicators), "drawings": len(document.drawings.get(drawing_group(document), [])),
            "comparisons": len(document.comparisons)}


async def read_chart(app, value: dict, call_ctx) -> dict:
    workspace = workspace_of(call_ctx)
    if value["view"] == "workspace":
        return {"alertDefaults": await app.read_alert_defaults(workspace), "health": app.health()}
    if value["view"] == "templates":
        if value.get("templateId"):
            return app.template(value["templateId"])
        items = [{key: item[key] for key in ("id", "name", "kind")} for item in app.templates()]
        return paged(items, value, 50, 200, lambda page, cursor: {"templates": page, "nextCursor": cursor})
    if value["view"] == "list":
        charts = [chart_summary(app, app.charts.entry(workspace, chart_id), workspace)
                  for chart_id in app.store.charts(workspace)]
        return fitted(lambda size: {"view": "list", "charts": charts}, len(charts))
    if value["view"] == "layer":
        if not value.get("chartId") or not value.get("layerId"):
            raise ContractError("invalid_input", t("view=layer needs chartId and layerId"))
        layer = await app.stored_layer(workspace, wire.LayerRead(chartId=value["chartId"], id=value["layerId"]))
        return await asyncio.to_thread(exports.research_snapshot, app.export_folder, layer, DATA_LIMIT)
    if not value.get("chartId"):
        raise ContractError("invalid_input", t("view=one needs chartId"))
    entry = app.charts.entry(workspace, value["chartId"])
    document = entry.document
    flows = app.flows.get((workspace, entry.id))
    flow = flows[-1] if flows else None
    active_bindings = (
        flow.replay_bindings if (flow is not None and flow.replay is not None)
        else (flow.bindings if flow is not None else {})
    )
    if flow is not None and flow.replay is not None:
        raw_replay = flow.replay.raw
        if raw_replay.forming is not None:
            replay_at_ms = raw_replay.forming["time"]
        elif raw_replay.columns["time"]:
            replay_at_ms = raw_replay.columns["time"][-1]
        else:
            replay_at_ms = raw_replay.at
        replay_state = {
            "active": True,
            "at": iso(replay_at_ms),
            "end": raw_replay.shown >= len(raw_replay.all["time"]) and raw_replay.forming is None and not getattr(raw_replay, "has_more_after", False),
        }
    else:
        replay_state = {"active": False, "at": None, "end": False}

    def _indicator_runtime(indicator_id: str) -> dict:
        binding = active_bindings.get(indicator_id)
        instance = binding.instance if binding is not None else None
        if instance is None:
            return {"error": None, "outputs": None}
        err = (
            {"code": instance.error["code"], "message": instance.error["message"], "line": instance.error.get("line")}
            if instance.error is not None
            else None
        )
        outs = (
            [key for key in instance.output["values"] if not key.startswith(ALERT_CONDITION)]
            if instance.output is not None
            else None
        )
        return {"error": err, "outputs": outs}

    head = {"view": "one", "chart": chart_summary(app, entry, workspace),
            "canUndo": bool(entry.undo), "canRedo": bool(entry.redo), "replay": replay_state,
            "display": document.display,
            "panes": [pane.model_dump(mode="json") for pane in document.panes],
            "indicators": [{"id": item.id, "name": item.definition.id, "source": item.definition.source,
                            "params": item.params, "paneId": item.paneId, "visible": item.visible,
                            "label": item.name, "styles": {k: v.model_dump() for k, v in item.styles.items()},
                            **_indicator_runtime(item.id)}
                           for item in document.indicators],
            "layers": [{"id": item.id, "label": item.label, "instrumentId": item.instrumentId,
                        "adjustment": item.adjustment, "visible": item.visible} for item in document.layers],
            "comparisons": [{"id": item.id, "symbol": symbol_of(item.instrument), "scale": item.scale,
                             "visible": item.visible} for item in document.comparisons]}
    return paged([drawing_view(item) for item in document.drawings.get(drawing_group(document), [])], value, 50, 200,
                 lambda page, cursor: {**head, "drawings": page, "nextCursor": cursor})


# ── read_data ──


async def first_output(app, feed, ref: dict, params: dict) -> dict:
    """The indicator's output over the feed's window (shared with a chart or alert computing the same)."""
    done = asyncio.get_running_loop().create_future()

    def listener(message: dict) -> None:
        if not done.done() and (
            message["op"] == "replace"
            or (message["op"] == "error" and message.get("code") != "worker_restarted")
        ):
            done.set_result(message)
    initial_signals = None
    isolated = False
    definition = app.catalog.definition(ref)
    if app.catalog.reads_signals(definition):
        signals_hub = getattr(app, "signals", None)
        if signals_hub is not None:
            channel_ids = await app.catalog.signal_channels(ref, definition, params)
            times = feed.columns["time"]
            closes = feed.columns.get("closeTime") or ()
            since_ms = times[0] if times else None
            if getattr(feed.raw, "replay", False):
                until_ms = getattr(feed.raw, "at", None)
            elif is_feed_historical(feed.raw):
                until_ms = (closes[-1] if closes else times[-1]) if times else None
            else:
                until_ms = None
            initial_signals = await signals_hub.prepare_snapshot(
                channel_ids, since_ms, until_ms, update_feed_cache=False,
            )
        else:
            initial_signals = {"events": {}, "status": {}, "channelNames": {}, "aliases": {}}
        share = (feed.key, definition, json.dumps(params, sort_keys=True))
        existing = app.engine.instances.get(share)
        if (
            existing is not None
            and existing.output is not None
            and existing.error is None
            and existing.signals == initial_signals
        ):
            return existing.replace()
        isolated = True
    instance = await app.indicators.attach(
        feed, ref, params, listener, definition=definition, signals=initial_signals, isolated=isolated,
    )
    try:
        return await asyncio.wait_for(asyncio.shield(done), COMPUTE_SECONDS)
    except TimeoutError:
        return {"op": "error", "code": "timeout", "message": t("No output within {COMPUTE_SECONDS} seconds", COMPUTE_SECONDS=f'{COMPUTE_SECONDS:.0f}'), "line": None}
    finally:
        app.indicators.detach(feed, instance, listener)


async def window_of(app, instrument: dict, series: dict, chart_type: str, projection: dict | None, latest_rows=None,
                    chart_window=None):
    """Raw recent reads finish as soon as the requested page arrives. A read with indicators waits for the whole window,
    the one the chart computes on, for as long as Market fills it: Market ends a fill (done, partial, or failed with its
    problem, raised here), so a cold series of 10,000 bars answers late but with the chart's values, not early with
    others."""
    acquiring = app.hub.acquire(instrument, series, chart_type=chart_type, projection=projection,
                                whole=latest_rows is None, latest_rows=latest_rows, window_of=chart_window)
    if latest_rows is None:
        return await acquiring
    try:
        return await asyncio.wait_for(acquiring, READY_SECONDS)
    except TimeoutError:
        raise ContractError("unavailable", t("Market sent no bars for this series within {READY_SECONDS} seconds", READY_SECONDS=f'{READY_SECONDS:.0f}'), execution="failed") from None


def indicator_failure(error: ContractError) -> dict:
    return {"op": "error", "code": error.code, "message": error.message, "line": None}


async def read_data(app, value: dict, call_ctx) -> dict:
    workspace = workspace_of(call_ctx)
    if value.get("chartId"):
        document = app.charts.entry(workspace, value["chartId"]).document
        instrument, series, chart_type = document.instrument, document.series, document.chartType
        projection = document.projection.model_dump() if chart_type in PROJECTED else None
        wanted = [(item.id, item.definition.model_dump(), item.params) for item in document.indicators]
    else:
        if not value.get("symbol") or not value.get("timeframe"):
            raise ContractError("invalid_input", t("Give chartId, or symbol and timeframe"))
        instrument = await resolve(app, value["symbol"])
        series = app.market.default_series(instrument, value["timeframe"])
        chart_type, projection = "candles", None
        wanted = []
        for index, item in enumerate(value.get("indicators", [])):
            ref = indicator_ref(item, app.catalog)
            wanted.append((item.get("id") or f"{item['name']}{index + 1}", ref, item.get("params", {})))
    outputs = {}
    for indicator_id, ref, params in wanted:
        try:
            visible = app.catalog.reads_view(app.catalog.definition(ref), params)
        except ContractError as error:
            outputs[indicator_id] = (ref, params, indicator_failure(error))
            continue
        if visible:
            if value.get("chartId"):
                continue  # a reading has no visible range
            raise ContractError("unsupported", t("{id} reads the chart's visible range, so it runs on charts only", id=ref['id']))
        outputs[indicator_id] = (ref, params, None)
    needs_history = any(message is None for _, _, message in outputs.values())
    limit = min(int(value.get("limit", 100)), 500)
    # Bars alone go out as soon as the window holds the asked rows. Indicators are computed on the whole window, as the
    # chart computes them: on fewer bars a long one (an EMA 200) gives other values than the chart shows. Paging back
    # with a cursor reads the whole window; brick types count bricks, not bars.
    recent = limit if not needs_history and chart_type not in PROJECTED and not value.get("cursor") else None
    flows = app.flows.get((workspace, value.get("chartId")))
    flow = flows[-1] if flows and flows[-1].current else None
    replay = flow.replay if flow else None
    if flow is not None and flow.extended and chart_type in PROJECTED and value.get("chartId"):
        projection = flow._effective_projection(document)
    feed = replay.feed if replay else await window_of(app, instrument, series, chart_type, projection, recent,
                                                      flow.chart_id if flow and flow.extended else None)
    try:
        for indicator_id, (ref, params, message) in outputs.items():
            if message is None:
                try:
                    message = await first_output(app, feed, ref, params)
                except ContractError as error:  # a definition can disappear while waiting for the window
                    message = indicator_failure(error)
                outputs[indicator_id] = (ref, params, message)
        columns = {name: list(feed.columns[name]) for name in ("time", "open", "high", "low", "close", "volume")}
        status, forming, more = feed.status, feed.forming, feed.has_more_before
        has_more_after = bool(getattr(feed, "has_more_after", False))
    finally:
        if replay is None:
            await app.hub.release(feed)
    times = columns["time"]
    described = []
    for indicator_id, (ref, params, message) in outputs.items():
        about = {"id": indicator_id, "name": ref["id"], "source": ref["source"], "params": params}
        if message["op"] == "error":
            about["error"] = {"code": message["code"], "message": message["message"], "line": message["line"]}
        else:
            index = {time: position for position, time in enumerate(message["time"])}
            titles = {meta["id"]: meta.get("title") for meta in message["meta"] if "id" in meta}
            about["outputs"] = {}
            for output, values in message["values"].items():
                if output.startswith(ALERT_CONDITION):
                    continue
                name = f"{indicator_id}.{output}"
                columns[name] = [values[index[time]] if time in index else None for time in times]
                about["outputs"][name] = titles.get(output) or output
        described.append(about)
    chosen = ["time", *[name for name in columns if name != "time"]]
    if value.get("columns"):
        unknown = [name for name in value["columns"] if name not in columns]
        if unknown:
            raise ContractError("invalid_input", t("Unknown columns {unknown}; this read has {chosen}", unknown=unknown, chosen=chosen))
        chosen = ["time", *[name for name in value["columns"] if name != "time"]]
    before = decode_cursor(value.get("cursor")).get("before")
    end = bisect_left(times, ms_of(before, "cursor")) if before else len(times)
    head = {"symbol": symbol_of(instrument), "instrumentId": instrument["instrumentId"],
            "timeframe": series["timeframe"], "chartId": value.get("chartId"), "chartType": chart_type,
            "status": None if status is None else {"state": status["state"], "problem": status["problem"]},
            "columns": chosen,
            "forming": None if forming is None else {**forming, "time": iso(forming["time"]),
                                                     "closeTime": iso(forming["closeTime"])},
            "window": {
                "bars": len(times),
                "first": iso(times[0]) if times else None,
                "last": iso(times[-1]) if times else None,
                "marketHasOlder": more,
                "hasMoreAfter": has_more_after,
            },
            "indicators": described}

    def build(size: int) -> dict:
        start = max(0, end - size)
        return {**head, "rows": [[iso(times[i]), *[columns[name][i] for name in chosen[1:]]] for i in range(start, end)],
                "nextCursor": encode_cursor({"before": iso(times[start])}) if start > 0 else None}
    return fitted(build, limit, DATA_LIMIT)


# ── write_chart ──


def _with_default_params(inputs: list[dict], params: dict | None) -> dict:
    """Fill scalar indicator input defaults so AI-added indicators persist explicit parameters."""
    merged = dict(params or {})
    for item in inputs:
        key = item.get("id")
        default = item.get("default")
        if not key or key in merged or default is None:
            continue
        if isinstance(default, bool):
            merged[key] = default
        elif isinstance(default, (int, float)):
            if math.isfinite(default):
                merged[key] = default
        elif isinstance(default, str):
            merged[key] = default
    return merged


async def edit_commands(app, document, changes: list[dict]) -> tuple[list[dict], dict]:
    commands, added = [], {"indicators": [], "drawings": [], "comparisons": []}
    indicators = {item.id: item.definition.id for item in document.indicators}
    drawings = {item.id for item in document.drawings.get(drawing_group(document), [])}
    comparisons = {item.id for item in document.comparisons}
    for change in changes:
        kind = change["kind"]
        if kind == "selection":
            command = {"type": "selection.set", **{key: change[key] for key in
                                                   ("timeframe", "priceBasis", "adjustment", "adjustmentAnchor")
                                                   if key in change}}
            if "symbol" in change:
                command["instrumentId"] = (await resolve(app, change["symbol"]))["instrumentId"]
            commands.append(command)
        elif kind == "chart_type":
            if not change.get("chartType"):
                raise ContractError("invalid_input", t("kind=chart_type needs chartType"))
            commands.append({"type": "chart_type.set", "chartType": change["chartType"],
                             **({"projection": change["projection"]} if "projection" in change else {})})
        elif kind == "indicator":
            patch = {key: change[key] for key in ("params", "visible", "styles") if key in change}
            if "label" in change:
                patch["name"] = change["label"]
            if "paneId" in change:
                patch["paneId"] = change["paneId"]
            if change.get("id") in indicators:
                if "name" in change and change["name"] != indicators[change["id"]]:
                    raise ContractError("invalid_input", t("Indicator {id} is {id2}; add a new one for another indicator", id=change['id'], id2=indicators[change['id']]))
                commands.append({"type": "indicator.update", "id": change["id"], "patch": patch})
                continue
            if "name" not in change:
                raise ContractError("invalid_input", t("A new indicator needs its name"))
            ref = indicator_ref(change, app.catalog)
            indicator_id = change.get("id") or new_id("indicator")
            definition = await _describe_indicator(app, ref, instrument_id=document.instrument["instrumentId"])
            patch["params"] = (
                _with_derived_defaults(definition, patch.get("params"))
                if is_derived_indicator(ref)
                else _with_default_params(definition.get("inputs") or [], patch.get("params"))
            )
            if "paneId" not in patch:
                patch["paneId"] = PRICE_PANE if definition["overlay"] else f"pane-{indicator_id}"
            commands.append({"type": "indicator.add", "value": {"id": indicator_id, "definition": ref, **patch}})
            indicators[indicator_id] = ref["id"]
            added["indicators"].append(indicator_id)
        elif kind == "layer":
            if "layer" not in change or change["layer"] is None:
                raise ContractError("invalid_input", t("kind=layer needs a research layer"))
            raw_layer = change["layer"]
            if isinstance(raw_layer, dict) and "path" in raw_layer:
                loaded = await app.research_file(FileRef.model_validate(raw_layer))
                raw_layer = loaded.model_dump(mode="json", by_alias=True)
            commands.append({"type": "layer.set", "layer": raw_layer})
        elif kind == "drawing":
            fields = {key: change[key] for key in ("text", "style", "settings", "visibility", "locked", "visible", "paneId", "sync")
                      if key in change}
            if "label" in change:
                fields["name"] = change["label"]
            if "points" in change:
                fields["points"] = [{"time": ms_of(point["time"], "points.time"), "price": point["price"]}
                                    for point in change["points"]]
            if change.get("id") in drawings:
                commands.append({"type": "drawing.update", "id": change["id"], "patch": fields})
                continue
            if "tool" not in change:
                raise ContractError("invalid_input", t("A new drawing needs its tool and points"))
            drawing_id = change.get("id") or new_id("d")
            commands.append({"type": "drawing.add", "value": {"id": drawing_id, "tool": change["tool"], **fields}})
            drawings.add(drawing_id)
            added["drawings"].append(drawing_id)
        else:  # comparison
            fields = {key: change[key] for key in ("scale", "color") if key in change}
            if change.get("id") in comparisons:
                commands.append({"type": "comparison.update", "id": change["id"], **fields,
                                 **({"visible": change["visible"]} if "visible" in change else {})})
                continue
            if "symbol" not in change:
                raise ContractError("invalid_input", t("A new comparison needs its symbol"))
            comparison_id = change.get("id") or new_id("c")
            commands.append({"type": "comparison.add", "id": comparison_id,
                             "instrumentId": (await resolve(app, change["symbol"]))["instrumentId"], **fields})
            comparisons.add(comparison_id)
            added["comparisons"].append(comparison_id)
    return commands, added


async def write_chart(app, value: dict, call_ctx) -> dict:
    workspace = workspace_of(call_ctx)
    operation = value["operation"]
    if operation["op"] == "create":
        if operation.get("copyOf") and any(
            key in operation
            for key in ("symbol", "timeframe", "chartType", "priceBasis", "adjustment", "importId", "indicators", "layers")
        ):
            raise ContractError("invalid_input", t("Give copyOf alone to copy a chart"))
        record = await resolve(app, operation["symbol"]) if operation.get("symbol") else None
        indicators = []
        for item in operation.get("indicators", []):
            ref = indicator_ref(item, app.catalog)
            definition = await _describe_indicator(app, ref, instrument_id=record["instrumentId"] if record else None)
            identity = new_id("indicator")
            merged_params = (
                _with_derived_defaults(definition, item.get("params"))
                if is_derived_indicator(ref)
                else _with_default_params(definition.get("inputs") or [], item.get("params"))
            )
            try:
                indicators.append(Indicator(
                    id=identity,
                    definition=ref,
                    params=merged_params,
                    paneId=PRICE_PANE if definition["overlay"] else f"pane-{identity}",
                ))
            except ValidationError as error:
                raise ContractError("invalid_input", str(error)) from error
        layers = [await app.research_file(FileRef.model_validate(item)) if "path" in item
                  else ResearchLayer.model_validate(item) for item in operation.get("layers", [])]
        if len({layer.id for layer in layers}) != len(layers):
            raise ContractError("invalid_input", t("Research layer ids must be unique on a chart"))
        instrument = layers[0].instrumentId if layers else record["instrumentId"] if record else None
        timeframe = layers[0].timeframe if layers else operation.get("timeframe")
        updating_existing = False
        if layers and not operation.get("copyOf"):
            layer_ids = {layer.id for layer in layers}
            updating_existing = any(
                any(item.id in layer_ids for item in app.charts.entry(workspace, cid).document.layers)
                for cid in app.charts.store.charts(workspace)
            )
        if not updating_existing:
            active_ids = set(app.charts.store.charts(workspace, saved_only=True)) | {
                cid for cid, listeners in app.charts.listeners.items()
                if listeners and cid in app.charts.entries and app.charts.entries[cid].workspace == workspace
            }
            if len(active_ids) >= MAX_CHARTS_PER_WORKSPACE:
                raise ContractError(
                    "invalid_input",
                    t("A workspace can hold at most {limit} charts", limit=MAX_CHARTS_PER_WORKSPACE),
                )
        state = await app.charts.create(
            workspace, instrument, timeframe,
            operation.get("importId"), operation.get("copyOf"),
            indicators=indicators if "indicators" in operation or layers else None,
            layers=layers,
            price_basis=operation.get("priceBasis"),
            chart_type=operation.get("chartType"),
            adjustment=operation.get("adjustment"),
        )
        return {"chartId": state["chartId"], "revision": state["revision"],
                **({"layerIds": [item["id"] for item in state["document"]["layers"]]} if layers else {}),
                "openTarget": {"module": "chart", "panelType": "main", "objectId": "chart:" + state["chartId"]}}
    if operation["op"] == "delete":
        deleted = await app.delete_chart(workspace, operation["chartId"])
        return {"chartId": deleted["chartId"], "revision": deleted["revision"], "deleted": True}
    if operation["op"] in ("undo", "redo"):
        entry = app.charts.entry(workspace, operation["chartId"])
        back = operation["op"] == "undo"
        stack = entry.undo if back else entry.redo
        needs_sync = _document_has_synced_drawings(entry.document) or (
            bool(stack) and _document_has_synced_drawings(stack[-1])
        )
        sync_chart_ids = await _layout_sync_chart_ids(app, workspace, entry.id) if needs_sync else []
        state = app.charts.step(workspace, entry.id, back=back, sync_chart_ids=sync_chart_ids)
        return {"chartId": state["chartId"], "revision": state["revision"],
                "canUndo": state["canUndo"], "canRedo": state["canRedo"]}
    entry = app.charts.entry(workspace, operation["chartId"])
    if operation["baseRevision"] != entry.revision:
        raise ContractError("conflict", t("The chart changed since that revision; read it again"),
                            {"revision": entry.revision})
    if "commands" in operation:
        if any(key in operation for key in ("changes", "indicators", "drawings", "comparisons", "layers")):
            raise ContractError("invalid_input", t("Give commands as the entire edit"))
        commands, added = operation["commands"], None
    elif operation["op"] == "edit":
        if not operation.get("changes"):
            raise ContractError("invalid_input", t("Give changes or commands"))
        commands, added = await edit_commands(app, entry.document, operation["changes"])
    else:
        added = None
        commands = [{"type": f"{kind}.delete", "id": item_id}
                    for kind, key in (("indicator", "indicators"), ("drawing", "drawings"),
                                      ("comparison", "comparisons"), ("layer", "layers"))
                    for item_id in operation.get(key, [])]
        if not commands:
            raise ContractError("invalid_input", t("Name the indicators, drawings, comparisons or layers to remove"))
    try:
        parsed = COMMANDS.validate_python(commands)
    except ValidationError as error:
        raise ContractError("invalid_input", "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}" for item in error.errors()[:5])) from None
    if operation["op"] == "edit" and any(command.type.endswith(".delete")
            or command.type in ("drawings.replace", "indicators.replace")
            or command.type == "drawing.bulk" and command.remove for command in parsed):
        raise ContractError("invalid_input", t("Use op=remove for commands that delete or replace a group"))
    touches_drawings = any(command.type.startswith("drawing") for command in parsed)
    sync_chart_ids = await _layout_sync_chart_ids(app, workspace, entry.id) if touches_drawings else []
    state = await app.charts.commit(
        workspace, entry.id, operation["baseRevision"], parsed, sync_chart_ids=sync_chart_ids,
    )
    return {"chartId": entry.id, "revision": state["revision"], "added": added}


async def write_template(app, op, call_ctx) -> dict:
    workspace = workspace_of(call_ctx)
    if op.op == "delete":
        return await app.delete_template(workspace, wire.TemplateId(templateId=op.templateId))
    document = app.charts.entry(workspace, op.chartId).document
    template = app.template(op.templateId) if op.templateId else None
    kind = op.kind if op.op == "save" else template["kind"]
    if kind == "drawing":
        group = document.drawings.get(drawing_group(document), [])
        drawing = next((item for item in group if item.id == op.drawingId), None)
        if drawing is None:
            raise ContractError("not_found", t("Give the id of a drawing on this chart"))
    if op.op == "save":
        if kind == "chart":
            content = {key: document.display[key] for key in ("appearance", "precision", "scales", "statusLine", "alertLine", "footprint", "events",
                                                            "tradeMarkers", "keepCenterOnTimeframe")
                       if key in document.display}
        elif kind == "drawing":
            content = {"tool": drawing.tool, "settings": drawing.settings, "style": drawing.style.model_dump(mode="json")}
        else:
            content = {"indicators": [item.model_dump(mode="json") for item in document.indicators],
                       "panes": [pane.model_dump() for pane in document.panes if pane.id != PRICE_PANE]}
        return await app.save_template(workspace, wire.TemplateSave(templateId=op.templateId, name=op.name, kind=kind,
                                                                    content=content))
    content = template["content"]
    if kind == "chart":
        command = {"type": "display.update", "patch": content}
    elif kind == "drawing":
        if drawing.tool != content["tool"]:
            raise ContractError("invalid_input", t("This template is for {tool}", tool=content['tool']))
        command = {"type": "drawing.update", "id": drawing.id,
                   "patch": {"style": content["style"], "settings": content["settings"]}}
    else:
        price = next(pane.model_dump() for pane in document.panes if pane.id == PRICE_PANE)
        command = {"type": "indicators.replace", "indicators": content["indicators"], "panes": [price, *content["panes"]]}
    sync_chart_ids = (
        await _layout_sync_chart_ids(app, workspace, op.chartId)
        if kind == "drawing" and drawing.sync == "layout"
        else []
    )
    state = await app.charts.commit(
        workspace, op.chartId, op.baseRevision, COMMANDS.validate_python([command]), sync_chart_ids=sync_chart_ids,
    )
    return {"chartId": op.chartId, "revision": state["revision"]}


# ── manage_panel, navigate_chart, retry_indicator ──


async def manage_panel(app, value: dict, call_ctx) -> dict:
    workspace = workspace_of(call_ctx)
    if value.get("charts") is not None:
        if len(set(value["charts"])) != len(value["charts"]):
            raise ContractError("invalid_input", t("Charts list must not contain duplicate chart ids"))
        for chart_id in value["charts"]:
            app.charts.entry(workspace, chart_id)
    return await app.send_panel_command(workspace, value)


async def navigate_chart(app, value: dict, call_ctx) -> dict:
    workspace = workspace_of(call_ctx)
    chart_id = value["chartId"]
    op = value["op"]
    command: dict = {"op": op}
    if op == "goto_time":
        if value.get("at") is None:
            raise ContractError("invalid_input", t("goto_time requires at"))
        command["at"] = ms_of_any(value["at"], "at")
    elif op == "goto_range":
        if value.get("from") is None:
            raise ContractError("invalid_input", t("goto_range requires from"))
        start = ms_of_any(value["from"], "from")
        command["from"] = start
        if value.get("to") is not None:
            end = ms_of_any(value["to"], "to")
            if end < start:
                raise ContractError("invalid_input", t("to must be at or after from"))
            command["to"] = end
    elif op == "set_auto_scale":
        if value.get("autoScale") is None:
            raise ContractError("invalid_input", t("set_auto_scale requires autoScale"))
        command["autoScale"] = bool(value["autoScale"])
    ack = await app.send_chart_navigation(workspace, chart_id, command)
    return {
        "chartId": chart_id,
        "op": op,
        "from": iso(ack.get("from")),
        "to": iso(ack.get("to")),
        "autoScale": bool(ack.get("autoScale", True)),
        "backfilling": bool(ack.get("backfilling", False)),
    }


async def retry_indicator(app, value: dict, call_ctx) -> dict:
    workspace = workspace_of(call_ctx)
    await app.retry_indicator(
        workspace,
        wire.ChartIndicatorRetry(chartId=value["chartId"], instanceId=value.get("instanceId")),
    )
    return {"chartId": value["chartId"], "instanceId": value.get("instanceId")}


# ── read_indicator, write_indicator ──


def _known_indicator_outputs(app, ref: dict, definition) -> list[str]:
    if is_native_builtin(ref):
        return list(NATIVE_OUTPUTS.get(ref["id"], ()))
    if is_derived_indicator(ref):
        return ["value"]
    for instance in app.engine.instances.values():
        if instance.definition.digest == definition.digest and instance.output is not None:
            return [key for key in instance.output["values"] if not key.startswith(ALERT_CONDITION)]
    return preflight.extract_outputs(definition.path)


async def read_indicator(app, value: dict, call_ctx) -> dict:
    if value["view"] == "list":
        wanted_source = value.get("source")
        entries = [] if wanted_source == "derived" else list(await app.catalog.entries())
        if wanted_source in (None, "derived"):
            market = getattr(app, "market", None)
            if market is not None:
                try:
                    derived_items = await market.derived_catalog()
                except ContractError:
                    derived_items = []
                entries.extend(derived_catalog_entry(item) for item in derived_items)
        query = value.get("query", "").lower()
        listed = [{"name": item["id"], "source": item["source"], "title": item["title"],
                   "shortTitle": item["shortTitle"], "category": item["category"], "overlay": item["overlay"],
                   **({"unit": item["unit"]} if item.get("unit") else {}),
                   **({"binding": item["binding"]} if item.get("binding") else {}),
                   **({"provider": item["provider"]} if item.get("provider") else {}),
                   **({"sourceName": item["sourceName"]} if item.get("sourceName") else {}),
                   **({"error": item["error"]} if item.get("error") else {})}
                  for item in entries
                  if not (item["source"] == "builtin" and item["id"] == "cumulative_volume_delta")
                  and (not query or query in item["title"].lower() or query in item["shortTitle"].lower()
                       or query in item["id"].lower()
                       or query in str(item.get("sourceName") or "").lower())
                  and (not value.get("category") or item["category"].lower() == value["category"].lower())
                  and (not wanted_source or item["source"] == wanted_source)]
        return paged(listed, value, 100, 300,
                     lambda page, cursor: {"view": "list", "indicators": page, "nextCursor": cursor})
    if "name" not in value:
        raise ContractError("invalid_input", t("view=one needs the indicator's name"))
    ref = indicator_ref(value, app.catalog)
    definition = app.catalog.definition(ref)
    entry = await _describe_indicator(app, ref)
    answer = {"view": "one", "name": entry["id"], "source": entry["source"], "title": entry["title"],
              "shortTitle": entry["shortTitle"], "description": entry["description"], "category": entry["category"],
              "overlay": entry["overlay"], "visibleRange": bool(entry.get("visibleRange", False)),
              "readsSignals": bool(entry.get("readsSignals", False)),
              "inputs": entry["inputs"], "outputs": _known_indicator_outputs(app, ref, definition),
              "alertConditions": entry["alertConditions"], "digest": entry["digest"],
              "error": entry["error"], "line": entry["line"]}
    if is_derived_indicator(ref):
        for extra in ("provider", "sourceId", "sourceName", "key", "unit", "binding",
                      "defaultStyle", "periods", "defaultTimeframe", "live"):
            if extra in entry:
                answer[extra] = entry[extra]
    if ref["source"] == "user":  # its code, to read before changing it with write_indicator
        answer["uri"] = definition.path.as_uri()
    if value.get("includeSource") or value.get("file"):
        req_file = value.get("file")
        if is_derived_indicator(ref):
            raise ContractError("unsupported", t("External data indicators have no editable Pine source"))
        if is_native_builtin(ref):
            default_name = f"{ref['id']}.py"
            if req_file and req_file != default_name:
                raise ContractError("not_found", t("No file {file} in indicator {name}", file=req_file, name=ref["id"]))
            answer["file"] = default_name
            answer["files"] = [default_name]
            full_source = authoring._native_doc(ref["id"])
        elif definition.root is not None:
            from .pine.symbols import SKIP_PROJECT_DIRS, iter_project_py_files

            root_resolved = definition.root.resolve()
            files = sorted(
                item.relative_to(root_resolved).as_posix()
                for item in iter_project_py_files(root_resolved)
            )
            chosen = req_file or "main.py"
            target = (root_resolved / chosen).resolve()
            if not target.is_relative_to(root_resolved):
                raise ContractError("invalid_input", t("File must be inside the indicator folder"))
            rel_parts = target.relative_to(root_resolved).parts
            if not target.is_file() or target.suffix != ".py" or any(part.lower() in SKIP_PROJECT_DIRS for part in rel_parts[:-1]):
                raise ContractError("not_found", t("No file {file} in indicator {name}", file=chosen, name=ref["id"]))
            answer["file"] = target.relative_to(root_resolved).as_posix()
            answer["files"] = files
            full_source = await asyncio.to_thread(target.read_text, encoding="utf-8")
        else:
            default_name = definition.path.name
            if req_file and req_file != default_name:
                raise ContractError("not_found", t("No file {file} in indicator {name}", file=req_file, name=ref["id"]))
            answer["file"] = default_name
            answer["files"] = [default_name]
            full_source = await asyncio.to_thread(definition.path.read_text, encoding="utf-8")
        if value.get("startChar") is not None:
            offset = int(value["startChar"])
        elif value.get("cursor"):
            raw_offset = decode_cursor(value["cursor"]).get("startChar", 0)
            if not isinstance(raw_offset, int) or isinstance(raw_offset, bool) or raw_offset < 0:
                raise ContractError("invalid_input", t("Unknown cursor"))
            offset = raw_offset
        else:
            offset = 0
        return _paginate_source(answer, full_source, offset, value.get("maxChars"))
    return fitted(lambda size: answer, 1)


async def save_document(ctx, project_id: str, path: Path, content: str, *, create: bool) -> None:
    """Write a file the way Chart's editor does: through Developer's shared document, so an editor showing it follows.
    Unsaved edits in an editor are not overwritten."""
    document = await ctx.call("developer.documents.open", {"source": {"kind": "file", "uri": path.as_uri(),
                                                                      "projectId": project_id}})
    if create and path.exists():
        raise ContractError("conflict", t("{name} already exists; update it", name=path.name))
    if not create and not path.is_file():
        raise ContractError("not_found", t("No file {name} in the indicators folder; create it", name=path.name))
    if document["dirty"] or document["conflict"]:
        raise ContractError("conflict", t("{name} has unsaved edits in an editor; save or discard them first", name=path.name))
    edited = await ctx.call("developer.documents.edit", {"documentId": document["documentId"],
                                                         "expectedVersion": document["version"], "content": content})
    saved = await ctx.call("developer.documents.save", {"documentId": edited["documentId"],
                                                        "expectedVersion": edited["version"]})
    if saved["status"] not in ("saved", "clean"):
        raise ContractError("conflict", t("{name} was not saved: {value}", name=path.name, value=saved['message'] or saved['status']))


async def _save_indicator_file(ctx, folder: Path, path: Path, content: str, *, create: bool) -> None:
    """Save through Developer when enabled, falling back to an atomic disk write when Developer is absent."""
    if path.parent.exists() and not path.parent.is_dir():
        raise ContractError("conflict", t("{name} already exists as a file", name=path.parent.name))
    if create and path.exists():
        raise ContractError("conflict", t("{name} already exists; update it", name=path.name))
    if not create and not path.is_file():
        raise ContractError("not_found", t("No file {name} in the indicators folder; create it", name=path.name))
    project = None
    try:
        project = await ctx.call("developer.projects.open", {"directory": str(folder.resolve()), "name": "Indicators"})
    except ContractError as error:
        if error.code not in ("not_found", "unavailable", "unknown_capability", "unknown_action", "module_unavailable"):
            raise
    except KeyError:
        project = None
    if project is not None:
        await save_document(ctx, project["projectId"], path, content, create=create)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(write_text_atomic, path, content, encoding="utf-8")


async def _check_unsaved_indicator_documents(ctx, target: Path) -> None:
    """Block deleting an indicator when Developer holds an unsaved or conflicted buffer for it."""
    cursor: str | None = None
    target_uri = target.resolve().as_uri()
    while True:
        payload: dict = {"rootUris": [target_uri]}
        if cursor is not None:
            payload["cursor"] = cursor
        try:
            listed = await ctx.call("developer.documents.list", payload)
        except ContractError as error:
            if error.code in ("not_found", "unavailable", "unknown_capability", "unknown_action", "module_unavailable"):
                return
            raise
        except KeyError:
            return
        if not isinstance(listed, dict):
            return
        for doc in listed.get("documents") or ():
            if isinstance(doc, dict) and (doc.get("dirty") or doc.get("conflict")):
                raise ContractError(
                    "conflict",
                    t("{name} has unsaved edits in an editor; save or discard them first", name=target.name),
                )
        next_cursor = listed.get("nextCursor")
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor


async def write_indicator(app, value: dict, call_ctx) -> dict:
    operation = value["operation"]
    if operation["op"] == "reload":
        app.notify_indicators_changed()
        return {"name": None, "file": None, "check": None, "reloaded": True}
    name, folder = operation["name"], app.catalog.user_dir
    root = folder.resolve()
    if not name or "\\" in name or Path(name).is_absolute():
        raise ContractError("invalid_input", t("Choose an indicator file inside the indicators folder"))
    if any(part in {"", ".", ".."} or ntpath.isreserved(part) for part in name.split("/")):
        raise ContractError("invalid_input", t("Use a file or folder name valid on Windows"))
    raw_path = folder / name
    path = raw_path.resolve()
    if path == root or not path.is_relative_to(root):
        raise ContractError("invalid_input", t("Choose an indicator file inside the indicators folder"))
    if operation["op"] == "delete":
        is_junction = getattr(raw_path, "is_junction", None)
        if raw_path.is_symlink() or (is_junction and is_junction()):
            raise ContractError("invalid_input", t("Choose an indicator file inside the indicators folder"))
        if path.parent != root or not (path.is_dir() or (path.is_file() and path.suffix == ".py")):
            raise ContractError("not_found", t("No indicator {name} with that source; read_indicator lists them", name=name))
        await _check_unsaved_indicator_documents(app.ctx, path)
        await asyncio.to_thread(shutil.rmtree if path.is_dir() else Path.unlink, path)
        app.notify_indicators_changed()
        return {"name": name, "file": None, "check": None}
    if "/" in name and path.name != "main.py" and not (path.parent / "main.py").is_file():
        raise ContractError("invalid_input", t("Create {name}/main.py before its helper files", name=path.parent.name))
    await _save_indicator_file(app.ctx, folder, path, operation["content"], create=operation["op"] == "create")
    ref = {"source": "user", "id": name.partition("/")[0]}  # a file, or its folder
    definition = app.catalog.definition(ref)
    ast_report = await asyncio.to_thread(preflight.check_ast, definition.path, definition.root)
    entry = await app.catalog.describe(ref)
    error_msg = entry["error"]
    error_line = entry["line"]
    outputs = list(ast_report.outputs)
    all_na: list[str] = []
    smoke_summary: dict | None
    if error_msg:
        smoke_summary = {"status": "skipped", "reason": "Load failed"}
    elif ast_report.error:
        error_msg = ast_report.error
        error_line = ast_report.line
        smoke_summary = {"status": "skipped", "reason": "Static AST check failed"}
    else:
        smoke_reply = await app.engine.smoke(definition)
        if "ok" in smoke_reply:
            ok = smoke_reply["ok"]
            if ok.get("skipped"):
                smoke_summary = {"status": "skipped", "reason": ok.get("reason") or "Uses request.security / request.security_lower_tf"}
            else:
                outputs = list(ok["outputs"])
                all_na = list(ok["allNaOutputs"])
                smoke_summary = {"status": "ok", "bars": ok["bars"], "drawings": ok["drawings"]}
        else:
            error_msg = smoke_reply["error"]
            error_line = smoke_reply.get("line")
            smoke_summary = {
                "status": "timeout" if smoke_reply.get("timeout") else "error",
                "error": error_msg,
                "line": error_line,
                **({"file": smoke_reply["errorFile"]} if smoke_reply.get("errorFile") else {}),
            }
    app.notify_indicators_changed()
    check = {
        **{key: entry[key] for key in ("title", "shortTitle", "overlay", "inputs", "alertConditions")},
        "error": error_msg,
        "line": error_line,
        "warnings": list(ast_report.warnings),
        "outputs": outputs,
        "allNaOutputs": all_na,
        "smokeRun": smoke_summary,
    }
    return {"name": entry["id"], "file": name, "check": check}


def handlers(app) -> dict:
    """Action name → handler(value as JSON, call), for the declarations in ``entry``."""
    from . import object_actions

    def bind(function):
        async def handler(value, call_ctx):
            return await function(app, value, call_ctx)
        return handler
    return {name: bind(function) for name, function in (
        ("read_chart", read_chart), ("read_data", read_data), ("write_chart", write_chart),
        ("manage_panel", manage_panel), ("navigate_chart", navigate_chart), ("retry_indicator", retry_indicator),
        ("read_indicator", read_indicator), ("write_indicator", write_indicator), *object_actions.ACTIONS)}
