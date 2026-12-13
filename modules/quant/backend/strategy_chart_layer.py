"""Strategy chart layer builder.

Key invariants:
- Delegates ``chartAdjustment`` normalization to ``chart_layers.resolve_chart_adjustment``:
  stocks default to ``"split_dividend"`` (matching Chart ``matchesLayer``); non-stocks
  default to ``"raw"`` and normalize explicit non-raw values with explicit ``adjustmentNormalized`` + note.
- Uses exact ``bar_open_time`` recorded directly by ``ClockEngine`` (no ``prices.parquet`` reverse lookup).
- Preserves real unadjusted fill prices in ``marker.price``.
- Scales ``ctx.plot(pane="price")`` Y-coordinates by ``M_P(t) / M_P(T)`` (for ``split_dividend``)
  or ``M_V(t) / M_V(T)`` (for ``split``) so indicator lines align cleanly with forward-adjusted Chart candles.
"""
from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from talyx_sdk.i18n import t

from .chart_layers import instrument_for, resolve_chart_adjustment


def _ms_to_iso(ms_val: int) -> str:
    return datetime.fromtimestamp(int(ms_val) / 1000.0, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_freeze_multipliers(
    freeze_store: Any,
    freeze_id: str | None,
    instrument_id: str,
) -> tuple[dict[int, int], dict[int, float], dict[int, float], float, float, int | None, int | None]:
    """Map execution opens to Market bar labels and adjustment factors."""
    if freeze_store is None or not freeze_id:
        return {}, {}, {}, 1.0, 1.0, None, None
    df, _ = freeze_store.read_bars(freeze_id)
    sub = df[df["instrumentId"] == instrument_id]
    if sub.empty:
        return {}, {}, {}, 1.0, 1.0, None, None
    sub = sub.sort_values("time")
    times = sub["openAt"].to_numpy(dtype=np.int64).tolist()
    mps = sub["mp"].to_numpy(dtype=np.float64).tolist()
    mvs = sub["mv"].to_numpy(dtype=np.float64).tolist()
    mp_map = dict(zip(times, mps, strict=True))
    mv_map = dict(zip(times, mvs, strict=True))
    labels = dict(zip(times, sub["time"].to_numpy(dtype=np.int64).tolist(), strict=True))
    return labels, mp_map, mv_map, float(mps[-1]), float(mvs[-1]), labels[times[0]], labels[times[-1]]


def _scale_price_plot(
    plot: dict[str, Any],
    labels: dict[int, int],
    adjustment: str,
    mp_map: dict[int, float],
    mv_map: dict[int, float],
    mp_end: float,
    mv_end: float,
) -> list[dict[str, Any]]:
    """Project ``ctx.plot`` points onto Chart coordinates (scaling ``pane='price'`` by ``M_P(t)/M_P(T)``)."""
    pane = plot.get("pane", "price")
    times_ms = plot.get("t") or []
    values = plot.get("values") or []
    points: list[dict[str, Any]] = []
    for t_ms, raw_val in zip(times_ms, values, strict=False):
        if raw_val is None or not math.isfinite(float(raw_val)):
            continue
        val = float(raw_val)
        if pane == "price" and adjustment == "split_dividend" and mp_map and mp_end > 0.0:
            mp_t = mp_map.get(int(t_ms))
            if mp_t is not None and mp_t > 0.0:
                val = val * (mp_t / mp_end)
        elif pane == "price" and adjustment == "split" and mv_map and mv_end > 0.0:
            mv_t = mv_map.get(int(t_ms))
            if mv_t is not None and mv_t > 0.0:
                val = val * (mv_t / mv_end)
        points.append({"time": _ms_to_iso(labels.get(int(t_ms), int(t_ms))), "value": round(val, 8)})
    return points


def _to_iso_utc(val: Any, *, end_of_day: bool = False) -> str:
    if isinstance(val, (int, float)):
        return _ms_to_iso(int(val))
    text = str(val).strip()
    if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
        return f"{text}T23:59:59Z" if end_of_day else f"{text}T00:00:00Z"
    ts = pd.Timestamp(text)
    ts = ts.tz_convert("UTC") if ts.tzinfo is not None else ts.tz_localize("UTC")
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


async def build_strategy_chart_layer(run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
    """Build Chart ``layer_chart`` payload wrapped in ``RunChartSection`` (`data.layer`)."""
    inst = instrument_for(run, args.get("instrumentId"))
    asset_class = inst.get("assetClass") or run.get("assetClass")
    adjustment, normalized, note = resolve_chart_adjustment(args.get("chartAdjustment") or (run["settings"].get("data") or {}).get("adjustment"), asset_class)
    instrument_id = inst["instrumentId"]
    symbol = inst.get("displaySymbol") or inst.get("symbol") or instrument_id
    timeframe = ((run.get("settings") or {}).get("data") or {}).get("timeframe") or "1d"

    run_store = services.run_store if services is not None else None
    freeze_store = services.freeze_store if services is not None else None
    run_dir = run_store.run_dir(run["id"]) if run_store is not None else (
        Path(run["directory"]) if run.get("directory") else None
    )
    cell = args.get("cell")
    if run_dir is not None and cell is not None:
        run_dir = run_dir / "cells" / str(int(cell))

    labels, mp_map, mv_map, mp_end, mv_end, first_ms, last_ms = _load_freeze_multipliers(
        freeze_store,
        run.get("freezeId"),
        instrument_id,
    )

    stored_layer = run.get("chartLayer") or {}
    markers: list[dict[str, Any]] = [
        {
            "time": _to_iso_utc(m["time"]),
            "side": str(m["side"]).lower(),
            "price": float(m["price"]),
            "quantity": float(m["quantity"]),
        }
        for m in (stored_layer.get("markers") or [])
    ]
    panes_list: list[dict[str, Any]] = [
        {
            "key": str(p.get("key") or p.get("id")),
            "title": str(p.get("title") or p.get("key") or p.get("id")),
            "position": str(p.get("position") or "below"),
        }
        for p in (stored_layer.get("panes") or [])
        if p.get("key") or p.get("id")
    ]
    series_list: list[dict[str, Any]] = [
        {
            "key": str(s.get("key") or s.get("id") or f"series_{idx}"),
            "name": str(s.get("name") or s.get("key") or f"series_{idx}"),
            "pane": str(s.get("pane") or "price"),
            "style": str(s.get("style") or "line"),
            "role": str(s.get("role") or "data"),
            "points": [{"time": _to_iso_utc(pt["time"]), "value": pt["value"]} for pt in (s.get("points") or [])],
        }
        for idx, s in enumerate(stored_layer.get("series") or [])
    ]

    # Read exact bar_open_time fills & plots from persisted run artifacts when available
    if run_dir is not None:
        fills_pq = run_dir / "tables" / "fills.parquet"
        if fills_pq.is_file():
            fills_df = pd.read_parquet(fills_pq)
            if not fills_df.empty:
                if instrument_id or symbol:
                    mask = fills_df["instrumentId"] == instrument_id
                    fills_df = fills_df[mask]
                markers = []
                for row in fills_df.to_dict("records"):
                    # Keep REAL fill price in marker.price and exact bar_open_time in marker.time!
                    open_ms = int(row.get("barOpenTime") if pd.notna(row.get("barOpenTime")) else row["time"])
                    markers.append({
                        "time": _ms_to_iso(labels.get(open_ms, open_ms)),
                        "side": str(row["side"]).lower(),
                        "price": float(row["price"]),
                        "quantity": float(row["quantity"]),
                    })

        report_path = run_dir / "report.json"
        if cell is not None and not report_path.is_file():
            from talyx_sdk import ContractError
            raise ContractError("unavailable", t("Expand this cell before opening its chart."))
        if report_path.is_file():
            report_doc = json.loads(report_path.read_text(encoding="utf-8"))
            work = report_doc.get("work") or {}
            raw_plots = work.get("plots") or []
            if raw_plots:
                series_list = []
                own_panes: list[str] = []
                for idx, p in enumerate(raw_plots):
                    p_inst = p.get("instrument")
                    if p_inst is not None and symbol and p_inst not in (symbol, instrument_id):
                        continue
                    pts = _scale_price_plot(p, labels, adjustment, mp_map, mv_map, mp_end, mv_end)
                    raw_pane = str(p.get("pane") or "price")
                    if raw_pane == "own":
                        pane_key = f"pane_{p['name']}"
                        if p["name"] not in own_panes:
                            own_panes.append(p["name"])
                    else:
                        pane_key = raw_pane
                    style = str(p.get("style") or "line")
                    if style not in ("line", "step", "area"):
                        style = "line"
                    series_list.append({
                        "key": f"plot:{idx}:{p['name']}",
                        "name": str(p["name"]),
                        "pane": pane_key,
                        "style": style,
                        "role": "data",
                        "points": pts,
                    })
                panes_list = [{"key": f"pane_{name}", "title": name, "position": "below"} for name in own_panes]

            # Include Strategy Equity (+ Benchmark) pane above candlesticks for chart.layer_chart Work view.
            raw_equity = work.get("equity") or []
            eq_points = [
                {"time": _ms_to_iso(labels.get(int(pt[0]), int(pt[0]))), "value": round(float(pt[1]), 4)}
                for pt in raw_equity
                if isinstance(pt, (list, tuple)) and len(pt) >= 2 and pt[1] is not None and math.isfinite(float(pt[1]))
            ]
            if eq_points and not any(p["key"] == "equity" for p in panes_list):
                panes_list = [{"key": "equity", "title": t("Equity"), "position": "above"}, *panes_list]
                eq_series: list[dict[str, Any]] = [
                    {
                        "key": "equity",
                        "name": t("Equity"),
                        "pane": "equity",
                        "style": "line",
                        "role": "main",
                        "points": eq_points,
                    }
                ]
                raw_bench = work.get("benchmark") or []
                bench_points = [
                    {"time": _ms_to_iso(labels.get(int(pt[0]), int(pt[0]))), "value": round(float(pt[1]), 4)}
                    for pt in raw_bench
                    if isinstance(pt, (list, tuple)) and len(pt) >= 2 and pt[1] is not None and math.isfinite(float(pt[1]))
                ]
                if bench_points:
                    eq_series.append({
                        "key": "benchmark",
                        "name": str(work.get("benchmarkLabel") or "Benchmark"),
                        "pane": "equity",
                        "style": "line",
                        "role": "benchmark",
                        "points": bench_points,
                    })
                series_list = [*eq_series, *series_list]

    if first_ms is not None and last_ms is not None:
        window = {"from": _ms_to_iso(first_ms), "to": _ms_to_iso(last_ms)}
    else:
        raw_window = stored_layer.get("window")
        if isinstance(raw_window, dict) and raw_window.get("from") and raw_window.get("to"):
            window = {"from": _to_iso_utc(raw_window["from"]), "to": _to_iso_utc(raw_window["to"], end_of_day=True)}
        else:
            data_cfg = (run.get("settings") or {}).get("data") or {}
            raw_start = data_cfg.get("start") or data_cfg.get("since") or "1970-01-01T00:00:00Z"
            raw_end = run.get("resolvedUntil") or raw_start
            window = {"from": _to_iso_utc(raw_start), "to": _to_iso_utc(raw_end, end_of_day=True)}

    layer = {
        "id": f"quant:run:{run['id']}:{cell}:{instrument_id}:{adjustment}",
        "label": f"{run.get('name', 'Strategy')} #{run.get('number', 1)}",
        "instrumentId": instrument_id,
        "timeframe": timeframe,
        "adjustment": adjustment,
        "window": window,
        "panes": panes_list,
        "series": series_list,
        "markers": markers,
    }

    contributors = None
    attribution = stored_layer.get("attribution")
    if args.get("includeInstruments"):
        raw_insts = (run.get("symbols") or {}).get("instruments") or ([inst] if inst else [])
        contributors = [
            {
                "instrumentId": item.get("instrumentId") or "",
                "symbol": item.get("displaySymbol") or item.get("symbol") or item.get("instrumentId") or "",
                "key": item.get("column") or item.get("symbol") or item.get("instrumentId") or "",
                "sector": item.get("sector") or "Unknown",
                "pnl": float(item.get("pnl") or 0.0),
                "trades": int(item.get("trades") or 0),
                "weight": item.get("weight"),
            }
            for item in raw_insts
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
        "attribution": attribution,
    }
    return {"runId": run["id"], "part": "chartLayer", "data": data}
