"""Merged instruments: Market answers an old instrument id with a redirect; when a
workspace opens or after configuration import, every id its charts, research layers, drawings and
alerts keep is replaced by the new one in one pass. A derived change: chart documents change in
their current and saved revision alike (nothing shows as unsaved)."""
from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from talyx_sdk import ContractError

from vocabulary.identity import series_id

LOG = logging.getLogger(__name__)


def moved_series(series: dict, instrument_id: str) -> dict:
    series = {**series, "instrumentId": instrument_id}
    return {**series, "seriesId": series_id({key: value for key, value in series.items() if key != "seriesId"})}


def collect_document_ids(document: dict) -> set[str]:
    """Collect every instrumentId referenced by a chart document (main, comparisons, drawings, layers)."""
    ids: set[str] = set()
    if not isinstance(document, dict):
        return ids
    for holder in (document, *(document.get("comparisons") or ())):
        if not isinstance(holder, dict):
            continue
        inst = holder.get("instrument")
        if isinstance(inst, dict) and isinstance(inst.get("instrumentId"), str) and inst["instrumentId"]:
            ids.add(inst["instrumentId"])
        ser = holder.get("series")
        if isinstance(ser, dict) and isinstance(ser.get("instrumentId"), str) and ser["instrumentId"]:
            ids.add(ser["instrumentId"])
    drawings = document.get("drawings")
    if isinstance(drawings, dict):
        for key in drawings:
            head = key.partition(":")[0]
            if head:
                ids.add(head)
    layers = document.get("layers")
    if isinstance(layers, list):
        for layer in layers:
            if isinstance(layer, dict) and isinstance(layer.get("instrumentId"), str) and layer["instrumentId"]:
                ids.add(layer["instrumentId"])
    return ids


def move_document(document: dict, moved: dict[str, str], records: dict[str, dict]) -> bool:
    changed = False
    for holder in (document, *(document.get("comparisons") or ())):
        if not isinstance(holder, dict):
            continue
        inst = holder.get("instrument")
        ser = holder.get("series")
        old = (inst.get("instrumentId") if isinstance(inst, dict) else None) or (
            ser.get("instrumentId") if isinstance(ser, dict) else None
        )
        if old in moved:
            new_id = moved[old]
            holder["instrument"] = records[new_id]
            if isinstance(ser, dict):
                holder["series"] = moved_series(ser, new_id)
            changed = True
    drawings = document.get("drawings")
    if isinstance(drawings, dict):
        for key in list(drawings):
            old, sep, rest = key.partition(":")
            if old in moved:
                new_key = f"{moved[old]}:{rest}" if sep else moved[old]
                target = drawings.setdefault(new_key, [])
                existing = {item["id"] for item in target}
                target.extend(item for item in drawings.pop(key) if item["id"] not in existing)
                changed = True
    layers = document.get("layers")
    if isinstance(layers, list):
        for layer in layers:
            if not isinstance(layer, dict):
                continue
            old = layer.get("instrumentId")
            if old in moved:
                new_id = moved[old]
                layer["instrumentId"] = new_id
                display_symbol = records[new_id].get("displaySymbol")
                if "symbol" in layer and display_symbol:
                    layer["symbol"] = display_symbol
                changed = True
    return changed


def _redirect_maps(matches: list[dict[str, Any]]) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    moved: dict[str, str] = {}
    records: dict[str, dict[str, Any]] = {}
    for item in matches:
        if item.get("status") != "redirect":
            continue
        inst = item.get("instrument")
        if not isinstance(inst, dict):
            continue
        new_id = inst.get("instrumentId")
        prev_id = item.get("previousId") or item.get("symbol")
        if isinstance(prev_id, str) and isinstance(new_id, str) and prev_id and new_id and prev_id != new_id:
            moved[prev_id] = new_id
            records[new_id] = inst
    return moved, records


def _rewrite_fired_bars(bars: dict[str, Any], moved: dict[str, str]) -> dict[str, Any]:
    rewritten: dict[str, Any] = {}
    for key, value in bars.items():
        new_key = moved.get(key, key)
        if new_key in rewritten and isinstance(rewritten[new_key], int | float) and isinstance(value, int | float):
            rewritten[new_key] = max(rewritten[new_key], value)
        else:
            rewritten[new_key] = value
    return rewritten


async def apply_all(
    store,
    fetch_matches: Callable[[list[str]], Awaitable[list[dict[str, Any]]]],
    *,
    alerts=None,
    charts=None,
    workspace: str | None = None,
) -> int:
    """Resolve redirected instrument IDs across one workspace or ALL workspaces in ``chart.db`` and recompute ``seriesId``."""
    ws_clause = " WHERE workspace = ?" if workspace is not None else ""
    ws_params: tuple[Any, ...] = (workspace,) if workspace is not None else ()
    chart_rows = store.db.execute(
        f"SELECT id, workspace, document, saved_document FROM charts{ws_clause}",
        ws_params,
    ).fetchall()
    parsed_charts: list[tuple[str, dict, dict | None]] = []
    ids: set[str] = set()
    for chart_id, _workspace, raw_doc, raw_saved in chart_rows:
        doc = json.loads(raw_doc)
        saved_doc = json.loads(raw_saved) if raw_saved else None
        parsed_charts.append((chart_id, doc, saved_doc))
        ids.update(collect_document_ids(doc))
        if saved_doc is not None:
            ids.update(collect_document_ids(saved_doc))

    obj_clause = " AND workspace = ?" if workspace is not None else ""
    alert_rows = store.db.execute(
        f"SELECT id, workspace, record FROM objects WHERE kind = 'alert'{obj_clause}",
        ws_params,
    ).fetchall()
    parsed_alerts: list[tuple[str, str | None, dict]] = []
    for alert_id, ws, raw_record in alert_rows:
        wrapper = json.loads(raw_record)
        alert = wrapper.get("value") if isinstance(wrapper, dict) else None
        if not isinstance(alert, dict):
            continue
        parsed_alerts.append((alert_id, ws, alert))
        target = alert.get("target")
        if isinstance(target, dict) and target.get("kind") == "series":
            inst = target.get("instrument")
            if isinstance(inst, dict) and isinstance(inst.get("instrumentId"), str) and inst["instrumentId"]:
                ids.add(inst["instrumentId"])
            ser = target.get("series")
            if isinstance(ser, dict) and isinstance(ser.get("instrumentId"), str) and ser["instrumentId"]:
                ids.add(ser["instrumentId"])

    fired_rows = store.db.execute(
        f"SELECT id, workspace, record FROM objects WHERE kind = 'alert_fired_bar'{obj_clause}",
        ws_params,
    ).fetchall()
    parsed_fired: list[tuple[str, str | None, dict]] = []
    for obj_id, ws, raw_record in fired_rows:
        fired = json.loads(raw_record)
        if isinstance(fired, dict) and isinstance(fired.get("bars"), dict):
            parsed_fired.append((obj_id, ws, fired))
            ids.update(k for k in fired["bars"] if isinstance(k, str) and k)

    if not ids:
        return 0

    matches = await fetch_matches(sorted(ids))
    moved, records = _redirect_maps(matches)
    if not moved:
        return 0

    rewritten = 0
    for chart_id, doc, saved_doc in parsed_charts:
        changed_doc = move_document(doc, moved, records)
        changed_saved = move_document(saved_doc, moved, records) if saved_doc is not None else False
        if changed_doc or changed_saved:
            store.rewrite_chart(chart_id, doc, saved_doc)
            if charts is not None:
                charts.entries.pop(chart_id, None)
            rewritten += 1

    for alert_id, ws, alert in parsed_alerts:
        target = alert.get("target")
        if not isinstance(target, dict) or target.get("kind") != "series":
            continue
        inst = target.get("instrument")
        ser = target.get("series")
        old = (inst.get("instrumentId") if isinstance(inst, dict) else None) or (
            ser.get("instrumentId") if isinstance(ser, dict) else None
        )
        if old not in moved:
            continue
        new_id = moved[old]
        updated_target = {
            **target,
            "instrument": records[new_id],
            "series": moved_series(ser, new_id) if isinstance(ser, dict) else ser,
        }
        updated_alert = {
            **alert,
            "revision": int(alert.get("revision", 1)) + 1,
            "target": updated_target,
        }
        if alerts is not None and ws is not None and (
            ws in alerts.loaded or alert_id in alerts.records
        ):
            alerts.put(ws, updated_alert)
        else:
            store.put_object("alert", {"id": alert_id, "value": updated_alert}, ws)
        rewritten += 1

    for _obj_id, ws, fired in parsed_fired:
        if any(key in moved for key in fired["bars"]):
            fired["bars"] = _rewrite_fired_bars(fired["bars"], moved)
            store.put_object("alert_fired_bar", fired, ws)
            rewritten += 1

    return rewritten


async def apply(workspace: str, app) -> None:
    app.alerts.load(workspace)
    try:
        await apply_all(
            app.store,
            app.market.matches,
            alerts=app.alerts,
            charts=app.charts,
            workspace=workspace,
        )
    except ContractError as error:  # the next opening tries again; nothing is lost meanwhile
        LOG.warning("Could not check merged instruments of workspace %s: %s", workspace, error.message)
