"""Session bounds, causal signal alignment, tempSignal loading, and run risk-free/benchmark resolvers."""
from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native.market_facts import column_aliases, released_indices
from ..native.signal_values import align_signal_values
from ..native.strategy_engine.market_data import compute_session_ids
from ..native.strategy_engine.types import InstrumentSpec
from .strategy_inputs_market import align_symbol_benchmark_series


class SessionTimeBounds(dict[str, tuple[int, int]]):
    """Session open/close bounds ``{day_iso: (open_ns, close_ns)}`` with per-symbol maps for multi-timezone freezes."""

    def __init__(
        self,
        global_bounds: dict[str, tuple[int, int]],
        *,
        by_symbol: dict[str, dict[str, tuple[int, int]]] | None = None,
    ) -> None:
        super().__init__(global_bounds)
        self.by_symbol: dict[str, dict[str, tuple[int, int]]] = by_symbol or {}


def _symbol_session_bounds(sub_df: pd.DataFrame, tz: str, day_start: str) -> dict[str, tuple[int, int]]:
    if sub_df.empty:
        return {}
    frame = cast(pd.Series, sub_df.groupby("openAt", sort=True)["closeAt"].max())
    open_ns = np.asarray(frame.index, dtype=np.int64) * 1_000_000
    close_ns = np.asarray(frame, dtype=np.int64) * 1_000_000
    spec = InstrumentSpec(symbol="REF", timezone=tz, day_start=day_start)
    sess = compute_session_ids(open_ns, [spec])[:, 0]
    bounds: dict[str, tuple[int, int]] = {}
    for i, ord_val in enumerate(sess.tolist()):
        day_iso = date.fromordinal(int(ord_val)).isoformat()
        o_i = int(open_ns[i])
        c_i = int(close_ns[i])
        prev = bounds.get(day_iso)
        bounds[day_iso] = (o_i, c_i) if prev is None else (min(prev[0], o_i), max(prev[1], c_i))
    return bounds


def align_bar_signals(
    signals_frames: dict[str, pd.DataFrame] | None,
    instruments: list[dict[str, Any]],
    specs: list[InstrumentSpec],
    open_ns: np.ndarray,
    known_ns: np.ndarray,
) -> dict[str, dict[str, Any]]:
    """Build strictly causal ``MarketData.signals`` aligned onto bar ``known_ns``."""
    n_syms = len(specs)
    signals_dict: dict[str, dict[str, Any]] = {}
    for sig_name, sig_df in (signals_frames or {}).items():
        if sig_df is None or sig_df.empty:
            continue
        if "availableAt" not in sig_df.columns:
            raise ContractError("invalid_input", t("Signal snapshot '{name}' is missing required availableAt column.", name=sig_name))
        aliases = column_aliases(instruments, [sp.symbol for sp in specs])
        fields = sig_df.groupby("field") if "field" in sig_df.columns else [("value", sig_df)]
        values: dict[str, Any] = {}
        available: dict[str, Any] = {}
        for field, frame in fields:
            times = np.zeros((len(known_ns), n_syms), dtype=np.int64)
            values[str(field)] = align_signal_values(
                frame,
                known_ns,
                aliases,
                n_syms,
                first_open_ns=int(open_ns[0]),
                available_ns=times,
            )
            available[str(field)] = times
        signals_dict[sig_name] = {"times_ns": known_ns, "values": values, "available": available}
    return signals_dict


def build_tick_signals(
    signals_frames: dict[str, pd.DataFrame] | None,
    instruments: list[dict[str, Any]],
    specs: list[InstrumentSpec],
) -> dict[str, dict[str, Any]]:
    """Build strictly causal ``MarketData.signals`` tables for pure-tick runs (D-05)."""
    if not signals_frames or not specs:
        return {}
    n_syms = len(specs)
    aliases = column_aliases(instruments, [sp.symbol for sp in specs])
    out: dict[str, dict[str, Any]] = {}
    for sig_name, sig_df in signals_frames.items():
        if sig_df is None or sig_df.empty:
            continue
        if "availableAt" not in sig_df.columns:
            raise ContractError(
                "invalid_input",
                t("Signal snapshot '{name}' is missing required availableAt column.", name=sig_name),
            )
        avail_series = pd.to_datetime(sig_df["availableAt"], utc=True, errors="coerce").dropna()
        if avail_series.empty:
            continue
        times_ns = np.unique(avail_series.dt.as_unit("ns").astype("int64").to_numpy(dtype=np.int64, copy=False))
        times_ns.sort()
        fields = sig_df.groupby("field") if "field" in sig_df.columns else [("value", sig_df)]
        values: dict[str, Any] = {}
        available: dict[str, Any] = {}
        for field, frame in fields:
            avail_arr = np.zeros((len(times_ns), n_syms), dtype=np.int64)
            values[str(field)] = align_signal_values(
                frame, times_ns, aliases, n_syms, first_open_ns=int(times_ns[0]), available_ns=avail_arr
            )
            available[str(field)] = avail_arr
        out[sig_name] = {"times_ns": times_ns, "values": values, "available": available}
    return out


def _merge_session_bounds(
    bounds_list: list[dict[str, tuple[int, int]]],
    *,
    is_multi_tz: bool,
) -> dict[str, tuple[int, int]]:
    merged: dict[str, tuple[int, int]] = {}
    for inst_bounds in bounds_list:
        for day_iso, (o_i, c_i) in inst_bounds.items():
            prev = merged.get(day_iso)
            if prev is None:
                merged[day_iso] = (o_i, c_i)
            elif is_multi_tz:
                merged[day_iso] = (max(prev[0], o_i), max(prev[1], c_i))
            else:
                merged[day_iso] = (min(prev[0], o_i), max(prev[1], c_i))
    return merged


def _register_symbol_bounds(
    by_symbol: dict[str, dict[str, tuple[int, int]]],
    inst: dict[str, Any],
    inst_bounds: dict[str, tuple[int, int]],
) -> None:
    for alias in (inst.get("column"), inst.get("instrumentId"), inst.get("symbol"), inst.get("displaySymbol")):
        if isinstance(alias, str) and alias:
            by_symbol[alias] = inst_bounds


def _calendar_session_bounds_from_info(
    instruments: list[dict[str, Any]],
    clocks: dict[str, Any],
) -> SessionTimeBounds:
    by_symbol: dict[str, dict[str, tuple[int, int]]] = {}
    per_inst: list[dict[str, tuple[int, int]]] = []
    tz_set = {str(inst.get("timezone") or "UTC") for inst in instruments}
    for inst in instruments:
        sessions = (clocks.get(inst.get("calendarId") or "") or {}).get("sessions") or {}
        inst_bounds = {
            str(day)[:10]: (int(bounds[0]) * 1_000_000, int(bounds[1]) * 1_000_000)
            for day, bounds in sessions.items()
            if isinstance(bounds, (list, tuple)) and len(bounds) >= 2
        }
        per_inst.append(inst_bounds)
        _register_symbol_bounds(by_symbol, inst, inst_bounds)
    return SessionTimeBounds(_merge_session_bounds(per_inst, is_multi_tz=len(tz_set) > 1), by_symbol=by_symbol)


def session_time_bounds_from_freeze(freeze_store: Any, freeze_id: str) -> SessionTimeBounds:
    """Build per-symbol and global ``{exchange_day_iso: (session_open_ns, session_close_ns)}`` from a frozen dataset."""
    df, info = freeze_store.read_bars(freeze_id)
    instruments = info.get("instruments") or []
    if not instruments:
        return SessionTimeBounds({})
    if df.empty:
        return _calendar_session_bounds_from_info(instruments, info.get("calendars") or {})

    by_symbol: dict[str, dict[str, tuple[int, int]]] = {}
    per_inst_bounds: list[dict[str, tuple[int, int]]] = []
    timezones: set[str] = set()
    has_iid_col = "instrumentId" in df.columns
    has_col_col = "column" in df.columns
    for inst in instruments:
        tz = str(inst.get("timezone") or "UTC")
        day_start = str(inst.get("dayStart") or "00:00")
        timezones.add(tz)
        iid = inst.get("instrumentId")
        col = inst.get("column")
        sub = df[df["instrumentId"] == iid] if (has_iid_col and iid) else (df[df["column"] == col] if (has_col_col and col) else df)
        inst_bounds = _symbol_session_bounds(sub, tz, day_start)
        per_inst_bounds.append(inst_bounds)
        _register_symbol_bounds(by_symbol, inst, inst_bounds)

    return SessionTimeBounds(
        _merge_session_bounds(per_inst_bounds, is_multi_tz=len(timezones) > 1),
        by_symbol=by_symbol,
    )


def _resolve_temp_signal_path(temp_sig: dict[str, Any], allowed_roots: list[Path] | None) -> Path:
    if not allowed_roots:
        raise ContractError("permission_denied", t("Temporary signal path requires an allowed workspace or staging directory."))
    raw_path_str = temp_sig.get("path")
    if not isinstance(raw_path_str, str) or not raw_path_str.strip():
        raise ContractError("invalid_input", t("Temporary signal path must be a non-empty file path."))
    resolved_roots = [Path(r).resolve() for r in allowed_roots if r is not None]
    if not resolved_roots:
        raise ContractError("permission_denied", t("Temporary signal path requires an allowed workspace or staging directory."))
    raw_path = Path(raw_path_str)
    candidate = raw_path.resolve(strict=False)
    if not any(candidate.is_relative_to(root) and candidate != root for root in resolved_roots):
        raise ContractError("permission_denied", t("Temporary signal file must reside inside the workspace or staging directory."))
    try:
        target = raw_path.resolve(strict=True)
    except OSError as exc:
        raise ContractError("not_found", t("Temporary signal file was not found.")) from exc
    if not any(target.is_relative_to(root) and target != root for root in resolved_roots):
        raise ContractError("permission_denied", t("Temporary signal file must reside inside the workspace or staging directory."))
    if not target.is_file():
        raise ContractError("invalid_input", t("Temporary signal path must be a regular file."))
    if target.suffix.lower() not in (".csv", ".parquet"):
        raise ContractError("invalid_input", t("Only .csv and .parquet files are supported for tempSignal."))
    return target


def _assign_signal_available_at(
    df: pd.DataFrame,
    timing: Any,
    session_times: dict[str, tuple[int, int]] | None,
) -> pd.DataFrame:
    if timing not in ("openAt", "closeAt"):
        raise ContractError("invalid_input", t("timingRule must be 'closeAt' or 'openAt'."))
    df = df.copy()
    date_strs = df["date"].astype("string").str.slice(0, 10)
    side = 1 if timing == "closeAt" else 0
    by_sym = getattr(session_times, "by_symbol", None)
    sym_col = next((c for c in ("symbol", "instrumentId", "column") if c in df.columns), None)
    if isinstance(by_sym, dict) and by_sym and sym_col is not None:
        avail_ns: list[int] = []
        for sym_val, d in zip(df[sym_col].astype("string").tolist(), date_strs.tolist(), strict=True):
            sym_map = by_sym.get(str(sym_val)) if sym_val is not None else None
            if sym_map is not None and d in sym_map:
                avail_ns.append(sym_map[d][side])
            elif session_times and d in session_times:
                avail_ns.append(session_times[d][side])
            else:
                raise ContractError("invalid_input", t("Temporary signal dates require matching trading sessions."))
        df["availableAt"] = pd.to_datetime(avail_ns, unit="ns", utc=True)
        return df
    if not session_times or not bool(date_strs.isin(session_times).all()):
        raise ContractError("invalid_input", t("Temporary signal dates require matching trading sessions."))
    df["availableAt"] = pd.to_datetime([session_times[str(d)][side] for d in date_strs.tolist()], unit="ns", utc=True)
    return df


def load_temp_signal_frame(
    temp_sig: dict[str, Any],
    *,
    allowed_roots: list[Path] | None = None,
    session_times: dict[str, tuple[int, int]] | None = None,
) -> pd.DataFrame:
    """Read a notebook ``tempSignal`` CSV/Parquet file inside ``allowed_roots`` and normalize ``availableAt``."""
    target = _resolve_temp_signal_path(temp_sig, allowed_roots)
    df = pd.read_parquet(target) if target.suffix.lower() == ".parquet" else pd.read_csv(target)
    avail_col = temp_sig.get("availableAtCol") or "availableAt"
    if avail_col in df.columns:
        return df.rename(columns={avail_col: "availableAt"}) if avail_col != "availableAt" else df
    if "date" in df.columns:
        return _assign_signal_available_at(df, temp_sig.get("timingRule"), session_times)
    raise ContractError("invalid_input", t("tempSignal file requires an availableAt or date column."))


async def resolve_risk_free_for_run(
    store: Any,
    rf_spec: dict[str, Any],
    md: Any,
    annualization: int,
    freeze_id: str,
) -> tuple[float | np.ndarray, dict[str, Any]]:
    """Align only rate observations known by the actual session close."""
    basis = rf_spec["basis"]
    if basis == "zero":
        return 0.0, {"basis": "zero", "label": t("zero")}
    if basis == "fixed":
        pct = float(rf_spec["pct"])
        return pct / 100.0 / annualization, {"basis": "fixed", "pct": pct, "label": t("{pct}% fixed", pct=f"{pct:g}")}
    material = await asyncio.to_thread(store.read_extra, freeze_id, "riskFree")
    if material is None:
        raise ContractError("no_data", t("The freeze has no Treasury bill rates."))
    rows = material["byInstrument"]["^IRX"]["rows"]
    ends = md.session_ends
    pos = released_indices([r["knownAt"] for r in rows], md.close_times_ns[ends] // 1_000_000)
    if np.any(pos < 0):
        raise ContractError("no_data", t("No Treasury bill rate was known at the first close."))
    values = np.array([r["close"] for r in rows])[pos] / 100.0 / annualization
    return values, {"basis": "irx", "label": t("USD 13-week T-bill (^IRX)"), "observations": len(rows)}


async def resolve_benchmark_for_run(
    store: Any,
    bench_spec: dict[str, Any],
    md: Any,
    freeze_id: str,
    *,
    account_currency: str | None = None,
) -> tuple[pd.Series | None, str | None, str]:
    """No Market reads during replay. Absence only suppresses the selected comparison."""
    mode = bench_spec["kind"]
    if mode == "none":
        return None, t("No benchmark"), "none"
    if mode != "symbol":
        return None, None, mode
    symbol = bench_spec["symbol"]
    sessions = md.daily_day_ids
    ends = md.session_ends
    end_indices = np.flatnonzero(ends)
    if len(end_indices) == 0:
        return None, symbol, mode
    close_ms = md.close_times_ns[end_indices] // 1_000_000
    days = [date.fromordinal(int(o)) for o in sessions[end_indices]]
    first_sid = int(sessions[int(end_indices[0])])
    day0_bars = np.flatnonzero(sessions == first_sid)
    first_open_ms = int(md.open_times_ns[int(day0_bars[0])]) // 1_000_000 if len(day0_bars) else None
    eff_acct_ccy = account_currency or (md.specs[0].currency if getattr(md, "specs", None) else None)
    series = await asyncio.to_thread(
        align_symbol_benchmark_series,
        store,
        freeze_id,
        symbol,
        close_ms,
        days,
        account_currency=eff_acct_ccy,
        first_open_ms=first_open_ms,
    )
    return series, symbol, mode
