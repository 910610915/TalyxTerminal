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

import hashlib
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from talyx_sdk.i18n import t

from .chart_layers import instrument_for, resolve_chart_adjustment

INLINE_MARKER_LIMIT = 5_000
MARKER_PARQUET_ROW_GROUP_SIZE = 50_000
TWO_DAYS_MS = 2 * 86_400_000
TEN_DAYS_MS = 10 * 86_400_000
NINETY_DAYS_MS = 90 * 86_400_000


def _iso_or_ms_to_ms(val: Any, *, end_of_day: bool = False) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        iv = int(val)
        return iv // 1_000_000 if abs(iv) > 10**14 else iv
    text = str(val).strip()
    if not text or text.lower() == "latest":
        return None
    if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
        text = f"{text}T23:59:59Z" if end_of_day else f"{text}T00:00:00Z"
    ts = pd.Timestamp(text)
    ts = ts.tz_convert("UTC") if ts.tzinfo is not None else ts.tz_localize("UTC")
    return int(round(ts.timestamp() * 1000.0))


def _stream_window_ms(freeze_meta: dict[str, Any], run: dict[str, Any], instrument_id: str) -> tuple[int, int] | None:
    streams = freeze_meta.get("streams") or {}
    event_mode = str(freeze_meta.get("eventMode") or ((run.get("settings") or {}).get("run") or {}).get("eventMode") or "")
    for stream_key in (event_mode, "bars", "quotes", "trades"):
        parts = streams.get(stream_key)
        if not isinstance(parts, list) or not parts:
            continue
        inst_parts = [p for p in parts if p.get("instrumentId") == instrument_id] or parts
        starts = [int(p["startNs"]) // 1_000_000 for p in inst_parts if p.get("startNs")]
        ends = [int(p["endNs"]) // 1_000_000 for p in inst_parts if p.get("endNs")]
        if starts and ends:
            return min(starts), max(ends)
    return None


def _pair_window_ms(start_raw: Any, end_raw: Any) -> tuple[int, int] | None:
    start_ms = _iso_or_ms_to_ms(start_raw, end_of_day=False)
    end_ms = _iso_or_ms_to_ms(end_raw, end_of_day=True)
    if start_ms is not None and end_ms is not None and end_ms >= start_ms:
        return start_ms, end_ms
    return None


def _tested_window_ms(run: dict[str, Any], freeze_meta: dict[str, Any] | None, instrument_id: str) -> tuple[int | None, int | None]:
    """Resolve full tested window ``(start_ms, end_ms)`` from stream parts, freeze metadata, or run tested bounds."""
    if isinstance(freeze_meta, dict):
        from_streams = _stream_window_ms(freeze_meta, run, instrument_id)
        if from_streams is not None:
            return from_streams
        cov = freeze_meta.get("coverage") or {}
        from_cov = _pair_window_ms(cov.get("start") or freeze_meta.get("start"), cov.get("end") or freeze_meta.get("end"))
        if from_cov is not None:
            return from_cov
    tested = run.get("tested") or {}
    from_tested = _pair_window_ms(tested.get("start"), tested.get("end"))
    if from_tested is not None:
        return from_tested
    data_cfg = (run.get("settings") or {}).get("data") or {}
    from_data = _pair_window_ms(
        data_cfg.get("start") or data_cfg.get("since"),
        run.get("resolvedUntil") or data_cfg.get("end"),
    )
    return from_data if from_data is not None else (None, None)


def _ms_to_iso(ms_val: int) -> str:
    iv = int(ms_val)
    if abs(iv) > 10**14:
        iv //= 1_000_000
    return datetime.fromtimestamp(iv / 1000.0, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_freeze_multipliers(
    freeze_store: Any,
    freeze_id: str | None,
    instrument_id: str,
    run: dict[str, Any] | None = None,
) -> tuple[dict[int, int], dict[int, float], dict[int, float], float, float, int | None, int | None]:
    """Map execution opens to Market bar labels and adjustment factors (O(1) fast-path for unadjusted/tick freezes)."""
    if freeze_store is None or not freeze_id:
        first_ms, last_ms = _tested_window_ms(run or {}, None, instrument_id)
        return {}, {}, {}, 1.0, 1.0, first_ms, last_ms
    meta_row = freeze_store.get(freeze_id) if hasattr(freeze_store, "get") else None
    meta = (meta_row or {}).get("meta") if isinstance(meta_row, dict) else None
    if isinstance(meta, dict):
        has_bar_data = bool((meta.get("partitions") or []) or (meta.get("streams") or {}).get("bars"))
        if not has_bar_data:
            # Pure-tick freeze: skip reading bars and return the full tested time window.
            first_ms, last_ms = _tested_window_ms(run or {}, meta, instrument_id)
            return {}, {}, {}, 1.0, 1.0, first_ms, last_ms
        has_factors = bool((meta.get("factors") or {}).get(instrument_id))
        tf = str(meta.get("timeframe") or "")
        if not has_factors and tf != "1d":
            # Intraday / sub-minute unadjusted freeze: openAt == time and mp == mv == 1.0, avoid reading millions of rows.
            first_ms, last_ms = _tested_window_ms(run or {}, meta, instrument_id)
            if first_ms is not None and last_ms is not None:
                return {}, {}, {}, 1.0, 1.0, first_ms, last_ms
    df, _ = freeze_store.read_bars(freeze_id)
    if df.empty or "instrumentId" not in df.columns:
        first_ms, last_ms = _tested_window_ms(run or {}, meta, instrument_id)
        return {}, {}, {}, 1.0, 1.0, first_ms, last_ms
    sub = df[df["instrumentId"] == instrument_id]
    if sub.empty:
        first_ms, last_ms = _tested_window_ms(run or {}, meta, instrument_id)
        return {}, {}, {}, 1.0, 1.0, first_ms, last_ms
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


def _choose_display_timeframe(run: dict[str, Any], args: dict[str, Any], first_ms: int | None, last_ms: int | None) -> str:
    explicit = args.get("displayTimeframe")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    settings = run.get("settings") or {}
    data_cfg = settings.get("data") or {}
    run_cfg = settings.get("run") or {}
    raw_tf = str(data_cfg.get("timeframe") or "")
    event_mode = str(run_cfg.get("eventMode") or "bars")
    if event_mode in ("quotes", "trades") or raw_tf in ("quotes", "trades", ""):
        span_ms = (last_ms - first_ms) if (first_ms is not None and last_ms is not None and last_ms >= first_ms) else 0
        if 0 < span_ms <= TWO_DAYS_MS:
            return "1s"
        if TWO_DAYS_MS < span_ms <= TEN_DAYS_MS:
            return "5s"
        if TEN_DAYS_MS < span_ms <= NINETY_DAYS_MS:
            return "1m"
        return "5m" if span_ms > NINETY_DAYS_MS else "1m"
    return raw_tf


def _write_marker_parquet(
    fills_df: pd.DataFrame,
    labels: dict[int, int],
    target_path: Path,
) -> tuple[Path, int]:
    """Write a Chart-Option-A Parquet marker file (time, side, price, quantity[, positionId, label])."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if "barOpenTime" in fills_df.columns:
        raw_times = fills_df["barOpenTime"].where(fills_df["barOpenTime"].notna(), fills_df["time"])
    else:
        raw_times = fills_df["time"]
    times_arr = raw_times.to_numpy(dtype=np.int64)
    if labels:
        mapped_times = np.fromiter((labels.get(int(tv), int(tv)) for tv in times_arr), dtype=np.int64, count=len(times_arr))
    else:
        mapped_times = times_arr
    sides = fills_df["side"].astype(str).str.lower().to_list()
    prices = fills_df["price"].to_numpy(dtype=np.float64)
    qtys = fills_df["quantity"].to_numpy(dtype=np.float64)
    cols: dict[str, Any] = {
        "time": pa.array(mapped_times, type=pa.int64()),
        "side": pa.array(sides, type=pa.string()),
        "price": pa.array(prices, type=pa.float64()),
        "quantity": pa.array(qtys, type=pa.float64()),
    }
    if "positionId" in fills_df.columns:
        cols["positionId"] = pa.array(
            [None if pd.isna(v) else str(v) for v in fills_df["positionId"].tolist()],
            type=pa.string(),
        )
    elif "position_id" in fills_df.columns:
        cols["positionId"] = pa.array(
            [None if pd.isna(v) else str(v) for v in fills_df["position_id"].tolist()],
            type=pa.string(),
        )
    if "label" in fills_df.columns:
        cols["label"] = pa.array(
            [None if pd.isna(v) else str(v) for v in fills_df["label"].tolist()],
            type=pa.string(),
        )
    elif "tag" in fills_df.columns:
        cols["label"] = pa.array(
            [None if pd.isna(v) or not str(v) else str(v) for v in fills_df["tag"].tolist()],
            type=pa.string(),
        )
    pq.write_table(pa.table(cols), target_path, row_group_size=MARKER_PARQUET_ROW_GROUP_SIZE)
    return target_path, len(mapped_times)


async def build_strategy_chart_layer(run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
    """Build Chart ``layer_chart`` payload wrapped in ``RunChartSection`` (`data.layer`)."""
    inst = instrument_for(run, args.get("instrumentId"))
    asset_class = inst.get("assetClass") or run.get("assetClass")
    adjustment, normalized, note = resolve_chart_adjustment(args.get("chartAdjustment") or (run["settings"].get("data") or {}).get("adjustment"), asset_class)
    instrument_id = inst["instrumentId"]
    symbol = inst.get("displaySymbol") or inst.get("symbol") or instrument_id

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
        run=run,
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
    marker_file: dict[str, Any] | None = None
    marker_count: int | None = None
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
                if instrument_id and "instrumentId" in fills_df.columns:
                    fills_df = fills_df[fills_df["instrumentId"] == instrument_id]
                elif symbol and "symbol" in fills_df.columns:
                    fills_df = fills_df[fills_df["symbol"] == symbol]
                elif symbol and "instrument" in fills_df.columns:
                    fills_df = fills_df[fills_df["instrument"] == symbol]
                if not fills_df.empty:
                    if "time" in fills_df.columns:
                        fill_min = int(fills_df["time"].min())
                        fill_max = int(fills_df["time"].max())
                        first_ms = fill_min if first_ms is None else min(first_ms, fill_min)
                        last_ms = fill_max if last_ms is None else max(last_ms, fill_max)
                    if len(fills_df) > INLINE_MARKER_LIMIT or args.get("preferMarkerFile"):
                        # Chart Option A: deliver large marker sets via Parquet FileRef (0 JSON bloat)
                        safe_id = "".join(c if c.isalnum() else "_" for c in instrument_id)[:32]
                        marker_pq = run_dir / "tables" / f"markers-{safe_id}.parquet"
                        _write_marker_parquet(fills_df, labels, marker_pq)
                        ctx = getattr(services, "ctx", None) if services is not None else None
                        if ctx is not None and hasattr(ctx, "hand_over"):
                            marker_file = await ctx.hand_over(marker_pq, "markers.parquet", move=False)
                        else:
                            raw_b = marker_pq.read_bytes()
                            marker_file = {
                                "path": str(marker_pq),
                                "bytes": len(raw_b),
                                "sha256": hashlib.sha256(raw_b).hexdigest(),
                            }
                        marker_count = len(fills_df)
                        markers = []
                    else:
                        markers = []
                        for row in fills_df.to_dict("records"):
                            open_ms = int(row.get("barOpenTime") if pd.notna(row.get("barOpenTime")) else row["time"])
                            m_item: dict[str, Any] = {
                                "time": _ms_to_iso(labels.get(open_ms, open_ms)),
                                "side": str(row["side"]).lower(),
                                "price": float(row["price"]),
                                "quantity": float(row["quantity"]),
                            }
                            pos_id = row.get("positionId", row.get("position_id"))
                            if pos_id is not None and pd.notna(pos_id) and str(pos_id) not in ("", "0"):
                                m_item["positionId"] = str(pos_id)
                            lbl = row.get("label", row.get("tag"))
                            if lbl is not None and pd.notna(lbl) and str(lbl):
                                m_item["label"] = str(lbl)
                            markers.append(m_item)
                        marker_count = len(markers)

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

    timeframe = _choose_display_timeframe(run, args, first_ms, last_ms)
    layer: dict[str, Any] = {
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
    if marker_file is not None:
        layer["markerFile"] = marker_file
    if marker_count is not None:
        layer["markerCount"] = marker_count

    contributors = _build_chart_instruments(run, inst) if args.get("includeInstruments") else None
    attribution = stored_layer.get("attribution")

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


def _downsample_ohlcv(
    times_ms: np.ndarray,
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    vols: np.ndarray,
    max_bars: int,
) -> list[list[float | int]]:
    """Aggregate OHLCV into <= ``max_bars`` buckets preserving exact open, high, low, close, and summed volume."""
    n = len(times_ms)
    if n == 0:
        return []
    if n <= max_bars:
        return [
            [int(times_ms[i]), float(opens[i]), float(highs[i]), float(lows[i]), float(closes[i]), float(vols[i])]
            for i in range(n)
        ]
    edges = np.linspace(0, n, num=max_bars + 1, dtype=np.int64)
    out: list[list[float | int]] = []
    for k in range(max_bars):
        lo, hi = int(edges[k]), int(edges[k + 1])
        if hi <= lo:
            continue
        out.append([
            int(times_ms[lo]),
            float(opens[lo]),
            float(np.nanmax(highs[lo:hi])),
            float(np.nanmin(lows[lo:hi])),
            float(closes[hi - 1]),
            float(np.nansum(vols[lo:hi])),
        ])
    return out


def _build_chart_instruments(run: dict[str, Any], fallback_inst: dict[str, Any] | None) -> list[dict[str, Any]]:
    raw_insts = (run.get("symbols") or {}).get("instruments") or ([fallback_inst] if fallback_inst else [])
    return [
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


def _stream_bars_manifest_bounds(meta: dict[str, Any], iid: str) -> tuple[int, int | None, int | None]:
    parts = [
        p for p in ((meta.get("streams") or {}).get("bars") or ())
        if p.get("instrumentId") in (None, iid)
    ]
    if not parts:
        return 0, None, None
    total = sum(int(p.get("rows") or 0) for p in parts)
    starts = [int(p["startNs"]) // 1_000_000 for p in parts if p.get("startNs")]
    ends = [int(p["endNs"]) // 1_000_000 for p in parts if p.get("endNs")]
    return total, (min(starts) if starts else None), (max(ends) if ends else None)


def _load_partition_slice(
    root: Path,
    part_paths: list[Path],
    iid: str,
    adj_col: str | None,
    from_ms: int | None,
    to_ms: int | None,
) -> tuple[pd.DataFrame, int, int | None, int | None, float]:
    avail = set(pq.read_schema(part_paths[0]).names)
    wanted = ["time", "open", "high", "low", "close", "volume", "mp", "mv", "instrumentId"]
    cols = [col for col in wanted if col in avail]
    filters = [("instrumentId", "=", iid)] if "instrumentId" in avail else None
    tbl = pq.read_table(part_paths, columns=cols, filters=filters)
    if len(tbl) == 0:
        return pd.DataFrame(), 0, None, None, 1.0
    df = tbl.to_pandas().sort_values("time", kind="mergesort")
    t_all = df["time"].to_numpy(dtype=np.int64)
    first_ms, last_ms, total_bars = int(t_all[0]), int(t_all[-1]), len(t_all)
    lo_i = int(np.searchsorted(t_all, int(from_ms), side="left")) if from_ms is not None else 0
    hi_i = int(np.searchsorted(t_all, int(to_ms), side="right")) if to_ms is not None else total_bars
    end_factor = float(df[adj_col].iat[-1]) if (adj_col and adj_col in df.columns) else 1.0
    return df.iloc[lo_i:hi_i], total_bars, first_ms, last_ms, end_factor


def _slice_freeze_bars(
    freeze_store: Any,
    freeze_id: str | None,
    iid: str,
    adjustment: str,
    from_ms: int | None,
    to_ms: int | None,
    eff_max_bars: int,
) -> tuple[list[list[float | int]], int, int | None, int | None]:
    if freeze_store is None or not freeze_id:
        return [], 0, None, None
    row = freeze_store.get(freeze_id)
    if row is None or row["meta"].get("schemaVersion") not in (2, 3):
        return [], 0, None, None
    root = freeze_store.freeze_dir(freeze_id)
    adj_col = "mp" if adjustment == "split_dividend" else ("mv" if adjustment == "split" else None)
    part_paths = [
        root / part["file"]
        for part in (row["meta"].get("partitions") or [])
        if part.get("instrumentId") in (None, iid) and (root / part["file"]).is_file()
    ]
    if part_paths:
        sub, total_bars, first_ms, last_ms, end_factor = _load_partition_slice(root, part_paths, iid, adj_col, from_ms, to_ms)
    elif (row["meta"].get("streams") or {}).get("bars"):
        total_bars, first_ms, last_ms = _stream_bars_manifest_bounds(row["meta"], iid)
        sub, _ = freeze_store.read_stream_bars(freeze_id, iid, from_ms=from_ms, to_ms=to_ms)
        if not sub.empty:
            sub = sub.sort_values("time", kind="mergesort")
            first_ms = int(sub["time"].iat[0]) if first_ms is None else first_ms
            last_ms = int(sub["time"].iat[-1]) if last_ms is None else last_ms
            total_bars = len(sub) if total_bars <= 0 else total_bars
        end_factor = 1.0
    else:
        return [], 0, None, None

    if sub.empty:
        return [], total_bars, first_ms, last_ms
    o = sub["open"].to_numpy(dtype=np.float64)
    h = sub["high"].to_numpy(dtype=np.float64)
    l = sub["low"].to_numpy(dtype=np.float64)
    c = sub["close"].to_numpy(dtype=np.float64)
    v = sub["volume"].to_numpy(dtype=np.float64)
    if adj_col and adj_col in sub.columns and end_factor > 0:
        scale = sub[adj_col].to_numpy(dtype=np.float64) / end_factor
        o, h, l, c = o * scale, h * scale, l * scale, c * scale
    bars_rows = _downsample_ohlcv(sub["time"].to_numpy(dtype=np.int64), o, h, l, c, v, eff_max_bars)
    return bars_rows, total_bars, first_ms, last_ms


def _slice_run_markers(
    run_dir: Path | None,
    iid: str,
    from_ms: int | None,
    to_ms: int | None,
    eff_max_markers: int,
) -> tuple[list[dict[str, Any]], int, bool]:
    if run_dir is None:
        return [], 0, False
    fills_pq = run_dir / "tables" / "fills.parquet"
    if not fills_pq.is_file():
        return [], 0, False
    fills_df = pd.read_parquet(fills_pq)
    if not fills_df.empty and "instrumentId" in fills_df.columns:
        fills_df = fills_df[fills_df["instrumentId"] == iid]
    if fills_df.empty:
        return [], 0, False
    t_col = (
        fills_df["barOpenTime"].where(fills_df["barOpenTime"].notna(), fills_df["time"])
        if "barOpenTime" in fills_df.columns
        else fills_df["time"]
    )
    t_vals = t_col.to_numpy(dtype=np.int64)
    mask = np.ones(len(t_vals), dtype=bool)
    if from_ms is not None:
        mask &= t_vals >= int(from_ms)
    if to_ms is not None:
        mask &= t_vals <= int(to_ms)
    sliced = fills_df.loc[mask]
    total_markers = len(sliced)
    truncated = total_markers > eff_max_markers
    if truncated:
        idx = np.linspace(0, total_markers - 1, num=eff_max_markers, dtype=np.int64)
        sliced = sliced.iloc[idx]
    markers = []
    for r in sliced.to_dict("records"):
        item: dict[str, Any] = {
            "time": int(r.get("barOpenTime") if pd.notna(r.get("barOpenTime")) else r["time"]),
            "side": str(r["side"]).lower(),
            "price": float(r["price"]),
            "quantity": float(r["quantity"]),
        }
        pid = r.get("positionId") if "positionId" in r else r.get("position_id")
        if pid is not None and pd.notna(pid) and str(pid):
            item["positionId"] = str(pid)
        lbl = r.get("label") if "label" in r else r.get("tag")
        if lbl is not None and pd.notna(lbl) and str(lbl):
            item["label"] = str(lbl)
        markers.append(item)
    return markers, total_markers, truncated


def build_chart_viewport_slice(
    run: dict[str, Any],
    *,
    services: Any,
    instrument_id: str | None = None,
    cell: int | None = None,
    from_ms: int | None = None,
    to_ms: int | None = None,
    max_bars: int = 2000,
    max_markers: int = 2000,
    chart_adjustment: str | None = None,
) -> dict[str, Any]:
    """Fast viewport-sliced OHLCV + markers payload for embedded research charts (200k+ bars -> < 50 ms)."""
    inst = instrument_for(run, instrument_id)
    iid = inst["instrumentId"]
    adjustment, _, _ = resolve_chart_adjustment(
        chart_adjustment or ((run.get("settings") or {}).get("data") or {}).get("adjustment"),
        inst.get("assetClass") or run.get("assetClass"),
    )
    eff_max_bars = max(50, min(8_000, int(max_bars)))
    eff_max_markers = max(50, min(10_000, int(max_markers)))
    freeze_store = services.freeze_store if services is not None else None
    bars_rows, total_bars, first_ms, last_ms = _slice_freeze_bars(
        freeze_store, run.get("freezeId"), iid, adjustment, from_ms, to_ms, eff_max_bars
    )
    run_dir = services.run_store.run_dir(run["id"]) if services is not None and services.run_store is not None else None
    if run_dir is not None and cell is not None:
        run_dir = run_dir / "cells" / str(int(cell))
    markers, total_markers, truncated_markers = _slice_run_markers(run_dir, iid, from_ms, to_ms, eff_max_markers)
    return {
        "runId": run["id"],
        "instrumentId": iid,
        "timeframe": _choose_display_timeframe(run, {}, first_ms, last_ms),
        "adjustment": adjustment,
        "totalBars": total_bars,
        "returnedBars": len(bars_rows),
        "totalMarkers": total_markers,
        "truncatedMarkers": truncated_markers,
        "window": {"fromMs": first_ms, "toMs": last_ms},
        "bars": bars_rows,
        "markers": markers,
        "instruments": _build_chart_instruments(run, inst),
    }
