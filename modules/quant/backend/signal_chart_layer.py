"""Unified Signal chart layer projection (Wave 2 B2b).

Projects a Signal run's per-instrument signal series and cross-sectional rank/quantile markers
into Chart's ``layer_chart`` format, always using ``resolve_chart_adjustment`` from
``chart_layers.py`` so non-stock instruments emit explicit ``adjustment: "raw"`` and
normalization markers.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pandas as pd
from talyx_sdk.i18n import t

from .chart_layers import instrument_for, resolve_chart_adjustment


def _to_iso_utc(val: Any, *, end_of_day: bool = False) -> str:
    if isinstance(val, pd.Timestamp):
        ts = val.tz_convert("UTC") if val.tzinfo is not None else val.tz_localize("UTC")
        return ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(val).strip()
    if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
        return f"{text}T23:59:59Z" if end_of_day else f"{text}T00:00:00Z"
    ts = pd.Timestamp(text)
    ts = ts.tz_convert("UTC") if ts.tzinfo is not None else ts.tz_localize("UTC")
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_instrument_signal_series(run_dir, instrument_id: str, symbol: str) -> list[dict[str, Any]]:
    """Read an instrument's time-series signal values from ``tables/values.parquet``."""
    values_path = run_dir / "tables" / "values.parquet"
    if not values_path.is_file():
        return []
    frame = pd.read_parquet(values_path)
    if frame.empty:
        return []
    mask = pd.Series(False, index=frame.index)
    if "instrument" in frame.columns and instrument_id:
        mask |= frame["instrument"].astype(str) == str(instrument_id)
    elif "symbol" in frame.columns and symbol:
        mask |= frame["symbol"].astype(str) == str(symbol)
    time_col = "barOpenAt" if "barOpenAt" in frame.columns else "availableAt"
    sub = frame[mask].sort_values(time_col) if time_col in frame.columns else frame[mask]
    if "value" not in sub.columns or time_col not in sub.columns:
        return []
    points = []
    for dt, val in zip(sub[time_col].tolist(), sub["value"].tolist(), strict=True):
        if dt is not None and val is not None and pd.notna(val):
            points.append({"time": _to_iso_utc(dt), "value": float(val)})
    return points


async def build_signal_chart_layer(run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
    """Build Chart ``layer_chart`` payload wrapped in ``RunChartSection`` (`data.layer`)."""
    instruments = (run.get("symbols") or {}).get("instruments") or []
    inst = instrument_for(run, args.get("instrumentId"))
    asset_class = inst.get("assetClass") or run.get("assetClass")
    adjustment, normalized, note = resolve_chart_adjustment(args.get("chartAdjustment") or (run["settings"].get("data") or {}).get("adjustment"), asset_class)
    instrument_id = inst["instrumentId"]
    symbol = inst.get("displaySymbol") or inst.get("column") or instrument_id
    timeframe = ((run.get("settings") or {}).get("data") or {}).get("timeframe") or "1d"

    stored_layer = run.get("chartLayer") or {}
    series: list[dict[str, Any]] = []
    panes: list[dict[str, Any]] = []
    for p in stored_layer.get("panes") or []:
        p_key = p.get("key") or p.get("id")
        if p_key:
            panes.append({"key": str(p_key), "title": str(p.get("title") or p_key), "position": p.get("position") or "below"})
    for idx, s in enumerate(stored_layer.get("series") or []):
        s_key = s.get("key") or s.get("id") or f"series_{idx}"
        series.append({
            "key": str(s_key),
            "name": str(s.get("name") or s_key),
            "pane": str(s.get("pane") or "price"),
            "style": str(s.get("style") or "line"),
            "role": str(s.get("role") or "data"),
            "points": [{"time": _to_iso_utc(pt["time"]), "value": pt["value"]} for pt in (s.get("points") or [])],
        })

    if not series and services is not None and services.run_store is not None and (instrument_id or symbol):
        run_dir = services.run_store.run_dir(run["id"])
        pts = await asyncio.to_thread(_load_instrument_signal_series, run_dir, instrument_id, symbol)
        if pts:
            pane_key = "signal_score"
            if not any(p["key"] == pane_key for p in panes):
                panes.append({"key": pane_key, "title": t("Signal"), "position": "below"})
            series.append({
                "key": f"signal:{run['id']}:{symbol}",
                "name": run.get("name") or "Signal",
                "pane": pane_key,
                "style": "line",
                "role": "data",
                "points": pts,
            })

    raw_window = stored_layer.get("window")
    if isinstance(raw_window, dict) and raw_window.get("from") and raw_window.get("to"):
        window = {"from": _to_iso_utc(raw_window["from"]), "to": _to_iso_utc(raw_window["to"], end_of_day=True)}
    elif series and series[0]["points"]:
        window = {"from": series[0]["points"][0]["time"], "to": series[0]["points"][-1]["time"]}
    else:
        data_cfg = (run.get("settings") or {}).get("data") or {}
        raw_start = data_cfg.get("start") or data_cfg.get("since") or "1970-01-01T00:00:00Z"
        raw_end = run.get("resolvedUntil") or raw_start
        window = {"from": _to_iso_utc(raw_start), "to": _to_iso_utc(raw_end, end_of_day=True)}

    markers = [
        {
            "time": _to_iso_utc(m["time"]),
            "side": str(m["side"]).lower(),
            "price": float(m["price"]),
            "quantity": float(m["quantity"]),
        }
        for m in (stored_layer.get("markers") or [])
    ]
    layer = {
        "id": f"quant:run:{run['id']}:{instrument_id}:{adjustment}",
        "label": f"{run.get('name', 'Signal')} #{run.get('number', 1)}",
        "instrumentId": instrument_id,
        "timeframe": timeframe,
        "adjustment": adjustment,
        "window": window,
        "panes": panes,
        "series": series,
        "markers": markers,
    }
    contributors = None
    if args.get("includeInstruments"):
        contributors = [
            {
                "instrumentId": item.get("instrumentId") or "",
                "symbol": item.get("displaySymbol") or item.get("instrumentId") or "",
                "key": item.get("column") or item.get("instrumentId") or "",
                "sector": item.get("sector") or "Other",
                "pnl": float(item.get("pnl") or 0.0),
                "trades": int(item.get("trades") or 0),
                "weight": item.get("weight"),
            }
            for item in instruments
        ]

    data: dict[str, Any] = {
        "instrumentId": instrument_id,
        "adjustment": adjustment,
        "adjustmentNormalized": normalized,
        "adjustmentNote": note,
        "layer": layer,
        "window": window,
        "truncated": bool(stored_layer.get("truncated", False)),
        "instruments": contributors,
        "attribution": stored_layer.get("attribution"),
    }
    return {"runId": run["id"], "part": "chartLayer", "data": data}
