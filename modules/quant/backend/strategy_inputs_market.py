"""Bar timeline, corporate actions, mark/index reference alignment, and causal FX helpers for strategy inputs."""
from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import date, timedelta
from typing import Any, cast

import numpy as np
import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import capabilities as CAP
from ..native.market_facts import instant_ms, released_indices
from ..native.strategy_engine.market_data import parse_etf_factor_branch
from ..native.strategy_engine.types import CorporateAction, FundingEvent, InstrumentSpec
from .allocation_prep import money


def fill_multical_bar_opens(
    bar_open_2d: np.ndarray,
    valid_ohlc: np.ndarray,
    open_ns: np.ndarray,
) -> None:
    """Fill invalid rows of ``bar_open_2d[:, s]`` monotonically from symbol ``s``'s own valid bars."""
    n_bars, n_syms = bar_open_2d.shape
    for s in range(n_syms):
        valid_idx = np.flatnonzero(valid_ohlc[:, s])
        if len(valid_idx) == 0:
            bar_open_2d[:, s] = np.maximum.accumulate(open_ns)
            continue
        col = bar_open_2d[:, s]
        first_v = int(valid_idx[0])
        if first_v > 0:
            col[:first_v] = col[first_v]
        last_open = int(col[first_v])
        for r in range(first_v + 1, n_bars):
            if valid_ohlc[r, s]:
                if int(col[r]) < last_open:
                    col[r] = last_open
                else:
                    last_open = int(col[r])
            else:
                col[r] = last_open


def build_bar_timeline(
    df: pd.DataFrame,
    specs: list[InstrumentSpec],
    clocks: dict[str, Any],
    info: dict[str, Any],
) -> dict[str, Any]:
    """Build single-calendar or multi-calendar monotonic bar timelines and optional 2D per-symbol timestamps."""
    n_syms = len(specs)
    unique_cals = list(dict.fromkeys(sp.calendar_id for sp in specs))
    is_multi_cal = len(unique_cals) > 1

    bar_open_2d: np.ndarray | None = None
    bar_close_2d: np.ndarray | None = None
    bar_known_2d: np.ndarray | None = None
    unique_times_ms = np.empty(0, dtype=np.int64)
    unique_close_ms = np.empty(0, dtype=np.int64)
    open_ns = np.empty(0, dtype=np.int64)
    close_ns = np.empty(0, dtype=np.int64)
    known_ns = np.empty(0, dtype=np.int64)
    calendar_sessions: dict[str, Any] = {}
    time_to_row: dict[int, int] = {}
    n_bars = 0

    if not is_multi_cal:
        df = df.sort_values(["openAt", "column"])
        timeline = cast(pd.DataFrame, df.groupby("openAt")[["closeAt", "knownAt"]].max())
        calendar_sessions = dict(clocks[specs[0].calendar_id]["sessions"])
        observed = set(df["sessionDate"]) if info["timeframe"] != "1d" else set()
        bounds = {
            a: b for day, (a, b) in calendar_sessions.items()
            if day not in observed and timeline.index[0] <= a <= timeline.index[-1]
        }
        if bounds:
            timeline = timeline.reindex(timeline.index.union(sorted(bounds)))
            timeline["closeAt"] = timeline["closeAt"].fillna(pd.Series(bounds))
            timeline["knownAt"] = timeline["knownAt"].fillna(timeline["closeAt"])
        timeline = timeline.sort_index()
        unique_times_ms = np.asarray(timeline.index, dtype=np.int64)
        n_bars = len(unique_times_ms)
        time_to_row = {int(t_ms): i for i, t_ms in enumerate(unique_times_ms.tolist())}
        open_ns = unique_times_ms * 1_000_000
        close_ns = np.asarray(timeline["closeAt"], dtype=np.int64) * 1_000_000
        known_ns = np.maximum(close_ns, np.asarray(timeline["knownAt"], dtype=np.int64) * 1_000_000)
        if np.any(close_ns <= open_ns):
            raise ContractError("conflict", t("A frozen bar has invalid trading times."))
        if np.any(known_ns[:-1] > open_ns[1:]):
            is_multi_cal = True

    if is_multi_cal:
        df = df.sort_values(["closeAt", "openAt", "column"])
        if bool((df["closeAt"] <= df["openAt"]).any()):
            raise ContractError("conflict", t("A frozen bar has invalid trading times."))
        timeline = cast(
            pd.DataFrame,
            df.groupby("closeAt", sort=True).agg(
                openAt=("openAt", "min"),
                knownAt=("knownAt", "max"),
            ),
        )
        unique_close_ms = np.asarray(timeline.index, dtype=np.int64)
        n_bars = len(unique_close_ms)
        time_to_row = {int(t_ms): i for i, t_ms in enumerate(unique_close_ms.tolist())}
        open_ns = np.asarray(timeline["openAt"], dtype=np.int64) * 1_000_000
        close_ns = unique_close_ms * 1_000_000
        known_ns = np.maximum(close_ns, np.asarray(timeline["knownAt"], dtype=np.int64) * 1_000_000)
        unique_times_ms = np.asarray(timeline["openAt"], dtype=np.int64)
        bar_open_2d = np.repeat(open_ns[:, None], n_syms, axis=1)
        bar_close_2d = np.repeat(close_ns[:, None], n_syms, axis=1)
        bar_known_2d = np.repeat(known_ns[:, None], n_syms, axis=1)
        calendar_sessions = {}
        for cal_id in unique_cals:
            if cal_id in clocks:
                calendar_sessions.update(clocks[cal_id].get("sessions") or {})

    return {
        "df": df,
        "is_multi_cal": is_multi_cal,
        "n_bars": n_bars,
        "unique_times_ms": unique_times_ms,
        "unique_close_ms": unique_close_ms,
        "open_ns": open_ns,
        "close_ns": close_ns,
        "known_ns": known_ns,
        "bar_open_2d": bar_open_2d,
        "bar_close_2d": bar_close_2d,
        "bar_known_2d": bar_known_2d,
        "calendar_sessions": calendar_sessions,
        "time_to_row": time_to_row,
    }


def populate_bar_arrays(
    df: pd.DataFrame,
    sym_to_idx: dict[str, int],
    tl: dict[str, Any],
    n_syms: int,
) -> dict[str, Any]:
    """Scatter DataFrame bar columns into contiguous 2D float64/int64 arrays."""
    n_bars: int = tl["n_bars"]
    is_multi_cal: bool = tl["is_multi_cal"]
    bar_open_2d: np.ndarray | None = tl["bar_open_2d"]
    bar_close_2d: np.ndarray | None = tl["bar_close_2d"]
    bar_known_2d: np.ndarray | None = tl["bar_known_2d"]

    ro = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    rh = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    rl = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    rc = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    rv = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    rt = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    mp = np.ones((n_bars, n_syms), dtype=np.float64)
    mv = np.ones((n_bars, n_syms), dtype=np.float64)

    has_turnover = "turnover" in df.columns
    has_buy_vol = "buyVolume" in df.columns
    has_sell_vol = "sellVolume" in df.columns
    has_delta = "delta" in df.columns
    has_spread = "spread" in df.columns
    buy_vol = np.full((n_bars, n_syms), np.nan, dtype=np.float64) if has_buy_vol else None
    sell_vol = np.full((n_bars, n_syms), np.nan, dtype=np.float64) if has_sell_vol else None
    delta_arr = np.full((n_bars, n_syms), np.nan, dtype=np.float64) if (has_delta or (has_buy_vol and has_sell_vol)) else None
    spread_arr = np.full((n_bars, n_syms), np.nan, dtype=np.float64) if has_spread else None

    s_idx = np.fromiter((sym_to_idx[c] for c in df["column"]), dtype=np.intp, count=len(df))
    open_ms_col = df["openAt"].to_numpy(dtype=np.int64, copy=False)
    close_ms_col = df["closeAt"].to_numpy(dtype=np.int64, copy=False)
    r_idx = (
        np.searchsorted(tl["unique_close_ms"], close_ms_col)
        if is_multi_cal
        else np.searchsorted(tl["unique_times_ms"], open_ms_col)
    )

    ro[r_idx, s_idx] = df["open"].to_numpy(dtype=np.float64, copy=False)
    rh[r_idx, s_idx] = df["high"].to_numpy(dtype=np.float64, copy=False)
    rl[r_idx, s_idx] = df["low"].to_numpy(dtype=np.float64, copy=False)
    rc[r_idx, s_idx] = df["close"].to_numpy(dtype=np.float64, copy=False)
    rv[r_idx, s_idx] = df["volume"].to_numpy(dtype=np.float64, copy=False)

    if has_turnover:
        tv = df["turnover"].to_numpy(dtype=np.float64, copy=False)
        m_tv = np.isfinite(tv)
        if np.any(m_tv):
            rt[r_idx[m_tv], s_idx[m_tv]] = tv[m_tv]
    if buy_vol is not None:
        bv = df["buyVolume"].to_numpy(dtype=np.float64, copy=False)
        m_bv = np.isfinite(bv)
        if np.any(m_bv):
            buy_vol[r_idx[m_bv], s_idx[m_bv]] = bv[m_bv]
    if sell_vol is not None:
        sv = df["sellVolume"].to_numpy(dtype=np.float64, copy=False)
        m_sv = np.isfinite(sv)
        if np.any(m_sv):
            sell_vol[r_idx[m_sv], s_idx[m_sv]] = sv[m_sv]
    if has_delta and delta_arr is not None:
        dv = df["delta"].to_numpy(dtype=np.float64, copy=False)
        m_dv = np.isfinite(dv)
        if np.any(m_dv):
            delta_arr[r_idx[m_dv], s_idx[m_dv]] = dv[m_dv]
    elif delta_arr is not None and buy_vol is not None and sell_vol is not None:
        m_bs = np.isfinite(buy_vol) & np.isfinite(sell_vol)
        delta_arr[m_bs] = buy_vol[m_bs] - sell_vol[m_bs]
    if spread_arr is not None:
        spv = df["spread"].to_numpy(dtype=np.float64, copy=False)
        m_sp = np.isfinite(spv)
        if np.any(m_sp):
            spread_arr[r_idx[m_sp], s_idx[m_sp]] = spv[m_sp]

    mp_raw = df["mp"].to_numpy(dtype=np.float64, copy=False)
    mp[r_idx, s_idx] = np.where(np.isfinite(mp_raw) & (mp_raw > 0.0), mp_raw, 1.0)
    mv_raw = df["mv"].to_numpy(dtype=np.float64, copy=False)
    mv[r_idx, s_idx] = np.where(np.isfinite(mv_raw) & (mv_raw > 0.0), mv_raw, 1.0)

    if bar_open_2d is not None and bar_close_2d is not None and bar_known_2d is not None:
        known_ms_col = df["knownAt"].to_numpy(dtype=np.int64, copy=False)
        bar_open_2d[r_idx, s_idx] = open_ms_col * 1_000_000
        bar_close_2d[r_idx, s_idx] = close_ms_col * 1_000_000
        bar_known_2d[r_idx, s_idx] = np.maximum(close_ms_col, known_ms_col) * 1_000_000

    valid_ohlc = np.isfinite(rc) & (rc > 0.0) & np.isfinite(ro) & (ro > 0.0)
    if is_multi_cal and bar_open_2d is not None:
        fill_multical_bar_opens(bar_open_2d, valid_ohlc, tl["open_ns"])

    return {
        "ro": ro, "rh": rh, "rl": rl, "rc": rc, "rv": rv, "rt": rt,
        "mp": mp, "mv": mv, "buy_vol": buy_vol, "sell_vol": sell_vol,
        "delta": delta_arr, "spread": spread_arr, "valid_ohlc": valid_ohlc,
    }


def _resolve_ca_bar_index(
    act: dict[str, Any],
    ex_ord: int,
    sess_col: np.ndarray,
    valid_idx: np.ndarray,
    valid_sess: np.ndarray,
    close_ns: np.ndarray,
    n_bars: int,
    *,
    is_multi_cal: bool,
) -> int:
    if is_multi_cal and len(valid_idx):
        v_pos = int(np.searchsorted(valid_sess, ex_ord, side="left"))
        pos = int(valid_idx[v_pos]) if v_pos < len(valid_idx) else n_bars
    else:
        pos = int(np.searchsorted(sess_col, ex_ord, side="left"))
    known_at = act.get("knownAt")
    if known_at is not None:
        known_ms = instant_ms(known_at)
        if known_ms is not None:
            pos = max(pos, int(np.searchsorted(close_ns, known_ms * 1_000_000, side="left")))
            if is_multi_cal and len(valid_idx) and pos < n_bars:
                v_after = int(np.searchsorted(valid_idx, pos, side="left"))
                pos = int(valid_idx[v_after]) if v_after < len(valid_idx) else n_bars
    return pos


def _prev_valid_close(rc_col: np.ndarray, pos: int) -> float:
    for k in range(pos - 1, -1, -1):
        cand = float(rc_col[k])
        if math.isfinite(cand) and cand > 0.0:
            return cand
    return 0.0


def _build_corporate_action(
    act: dict[str, Any],
    *,
    s: int,
    symbol: str,
    ex_date: str,
    ex_ord: int,
    ex_ns: int,
    rc_col: np.ndarray,
    pos: int,
) -> CorporateAction:
    is_factor_only = bool(act.get("factorOnly")) or (
        act.get("dividendFactor") is not None and act.get("ratio") is None and act.get("cashDividend") is None
    )
    if is_factor_only:
        ca = parse_etf_factor_branch(
            symbol_idx=s,
            symbol=symbol,
            ex_date=ex_date,
            ex_time_ns=ex_ns,
            dividend_factor=float(act["dividendFactor"]),
            prev_raw_close=_prev_valid_close(rc_col, pos),
        )
        ca.ex_session_id = ex_ord
        return ca
    return CorporateAction(
        symbol_idx=s,
        ex_date=ex_date,
        ex_session_id=ex_ord,
        ex_time_ns=ex_ns,
        split_ratio=float(act.get("ratio") or act.get("splitRatio") or 1.0),
        cash_dividend=float(act.get("cashDividend") or act.get("dividend") or 0.0),
        dividend_factor=float(act.get("dividendFactor") or 1.0),
    )


def align_corporate_actions(
    specs: list[InstrumentSpec],
    corporate_actions_payload: dict[str, list[dict[str, Any]]] | None,
    session_ids: np.ndarray,
    valid_ohlc: np.ndarray,
    open_ns: np.ndarray,
    close_ns: np.ndarray,
    rc: np.ndarray,
    *,
    is_multi_cal: bool,
    bar_open_2d: np.ndarray | None,
) -> list[list[CorporateAction]]:
    """Map corporate action ex-dates & ``knownAt`` onto monotonic per-symbol trading bars."""
    n_bars, n_syms = rc.shape
    payload = corporate_actions_payload or {}
    ca_by_sym: list[list[CorporateAction]] = [[] for _ in range(n_syms)]
    for s, spec in enumerate(specs):
        raw_acts = payload.get(spec.instrument_id) or payload.get(spec.symbol) or []
        sess_col = session_ids[:, s]
        valid_idx = np.flatnonzero(valid_ohlc[:, s])
        valid_sess = sess_col[valid_idx] if len(valid_idx) else np.empty(0, dtype=np.int32)
        for act in raw_acts:
            ex_date = str(act.get("exDate") or act.get("date") or "")[:10]
            if not ex_date:
                continue
            pos = _resolve_ca_bar_index(
                act,
                date.fromisoformat(ex_date).toordinal(),
                sess_col,
                valid_idx,
                valid_sess,
                close_ns,
                n_bars,
                is_multi_cal=is_multi_cal,
            )
            if pos >= n_bars:
                continue
            ex_ns = int(bar_open_2d[pos, s] if is_multi_cal and bar_open_2d is not None else open_ns[pos])
            ca_by_sym[s].append(
                _build_corporate_action(
                    act,
                    s=s,
                    symbol=spec.symbol,
                    ex_date=ex_date,
                    ex_ord=int(sess_col[pos]),
                    ex_ns=ex_ns,
                    rc_col=rc[:, s],
                    pos=pos,
                )
            )
    return ca_by_sym


def align_funding_events(
    specs: list[InstrumentSpec],
    funding_payload: dict[str, list[dict[str, Any]]] | None,
) -> list[list[FundingEvent]]:
    """Convert raw funding payload entries into typed ``FundingEvent`` lists per symbol."""
    fe_by_sym: list[list[FundingEvent]] = [[] for _ in range(len(specs))]
    for s, spec in enumerate(specs):
        raw_fe = (funding_payload or {}).get(spec.instrument_id) or (funding_payload or {}).get(spec.symbol) or []
        for ev in raw_fe:
            t_ns = int(ev["time"]) * 1_000_000
            mk = float(ev["mark"]) if ev.get("mark") is not None and pd.notna(ev["mark"]) else float("nan")
            fe_by_sym[s].append(FundingEvent(symbol_idx=s, time_ns=t_ns, rate=float(ev["rate"]), mark_price=mk))
    return fe_by_sym


def align_reference_ohlc(
    basis: str,
    *,
    freeze_store: Any,
    freeze_id: str,
    eff_run: dict[str, Any],
    specs: list[InstrumentSpec],
    sym_to_idx: dict[str, int],
    df: pd.DataFrame,
    bars: dict[str, Any],
    tl: dict[str, Any],
    info: dict[str, Any],
    data_extras: Iterable[str] | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None:
    """Align perp mark/index/premium OHLC reference series onto bar timestamps (with causal sub-minute step alignment)."""
    has_perp = any(sp.market == "CRYPTO_PERP" for sp in specs)
    required_by_engine = eff_run["exchange"]["stopTrigger"] == basis or (
        has_perp and basis == "mark" and eff_run["exchange"]["liquidation"]
    )
    requested_in_info = basis in (info.get("extras") or {})
    explicitly_requested = (
        requested_in_info
        or basis in (eff_run.get("extras") or ())
        or basis in (data_extras or ())
    )
    if not (required_by_engine or explicitly_requested):
        return None
    if not has_perp and not required_by_engine:
        return None
    payload = freeze_store.read_extra(freeze_id, basis)
    if payload is None:
        if required_by_engine or has_perp:
            raise ContractError("no_data", t("The freeze lacks {basis} prices.", basis=basis))
        return None

    ro, rh, rl, rc = bars["ro"], bars["rh"], bars["rl"], bars["rc"]
    n_bars: int = tl["n_bars"]
    is_multi_cal: bool = tl["is_multi_cal"]
    bar_open_2d: np.ndarray | None = tl["bar_open_2d"]
    bar_close_2d: np.ndarray | None = tl["bar_close_2d"]
    open_ns: np.ndarray = tl["open_ns"]
    close_ns: np.ndarray = tl["close_ns"]
    time_to_row: dict[int, int] = tl["time_to_row"]
    is_sub_minute = str(info.get("timeframe") or "") in CAP.SUB_MINUTE_TIMEFRAMES

    arrays = (
        np.full_like(rc, np.nan),
        np.full_like(rc, np.nan),
        np.full_like(rc, np.nan),
        np.full_like(rc, np.nan),
    )
    for spec in specs:
        s = sym_to_idx[spec.symbol]
        if spec.market != "CRYPTO_PERP":
            if basis != "premium":
                for array, src in zip(arrays, (ro, rh, rl, rc), strict=True):
                    array[:, s] = src[:, s]
            continue
        items = (payload.get("byInstrument") or {}).get(spec.instrument_id, ())
        if not items:
            continue
        if is_sub_minute:
            ordered = sorted(items, key=lambda it: int(it["time"]))
            ref_open_ms = np.array([int(it["time"]) for it in ordered], dtype=np.int64)
            if len(ordered) >= 2:
                diffs = np.diff(ref_open_ms)
                pos_diffs = diffs[diffs > 0]
                inferred_step = int(np.min(pos_diffs)) if pos_diffs.size else 60_000
            else:
                inferred_step = 60_000
            ref_close_ms = np.array(
                [int(it["closeTime"]) if it.get("closeTime") is not None else int(it["time"]) + inferred_step for it in ordered],
                dtype=np.int64,
            )
            ref_open_v = np.array([float(it["open"]) for it in ordered], dtype=np.float64)
            ref_close_v = np.array([float(it["close"]) for it in ordered], dtype=np.float64)
            bar_open_ms_vec = (bar_open_2d[:, s] if bar_open_2d is not None else open_ns) // 1_000_000
            bar_close_ms_vec = (bar_close_2d[:, s] if bar_close_2d is not None else close_ns) // 1_000_000
            closed_idx = np.searchsorted(ref_close_ms, bar_close_ms_vec, side="right") - 1
            aligned = np.full(n_bars, np.nan, dtype=np.float64)
            has_closed = closed_idx >= 0
            if np.any(has_closed):
                aligned[has_closed] = ref_close_v[closed_idx[has_closed]]
            early_mask = (~has_closed) & (bar_open_ms_vec >= ref_open_ms[0])
            if np.any(early_mask):
                aligned[early_mask] = ref_open_v[0]
            for array in arrays:
                array[:, s] = aligned
        else:
            tmp = df[df["column"] == spec.symbol]
            key_col = "closeAt" if is_multi_cal else "openAt"
            matches = dict(
                zip(
                    np.asarray(tmp["time"], dtype=np.int64),
                    np.asarray(tmp[key_col], dtype=np.int64),
                    strict=True,
                )
            )
            for item in items:
                if item["time"] in matches:
                    r = time_to_row[int(matches[item["time"]])]
                    for array, field in zip(arrays, ("open", "high", "low", "close"), strict=True):
                        array[r, s] = float(item[field])
    for s, spec in enumerate(specs):
        if spec.market != "CRYPTO_PERP":
            continue
        valid_s = np.isfinite(rc[:, s])
        if basis == "premium":
            if any((~np.isfinite(x[valid_s, s])).any() for x in arrays):
                raise ContractError("no_data", t("The {basis} prices do not cover all trading bars.", basis=basis))
        else:
            if any((~np.isfinite(x[valid_s, s]) | (x[valid_s, s] <= 0)).any() for x in arrays):
                raise ContractError("no_data", t("The {basis} prices do not cover all trading bars.", basis=basis))
    return arrays


def build_fx_rate_matrices(
    *,
    freeze_store: Any,
    freeze_id: str,
    eff_run: dict[str, Any],
    specs: list[InstrumentSpec],
    ro: np.ndarray,
    rc: np.ndarray,
    open_ns: np.ndarray,
    bar_open_2d: np.ndarray | None,
) -> tuple[np.ndarray | None, np.ndarray | None, np.ndarray | None]:
    """Build causal account FX, tax FX, and MT5 CFD margin FX conversion matrices."""
    n_bars, n_syms = rc.shape
    acct_ccy = money(eff_run["currency"])
    need_fx = any(money(sp.currency) != acct_ccy for sp in specs)
    need_tax_fx = any(sp.tax_currency and money(sp.tax_currency) != money(sp.currency) for sp in specs)
    need_margin_fx = any(
        sp.market == "MT5_CFD"
        and sp.cfd_currency_margin
        and money(sp.cfd_currency_margin) != money(sp.currency)
        for sp in specs
    )
    if not (need_fx or need_tax_fx or need_margin_fx):
        return None, None, None

    fx_extra = freeze_store.read_extra(freeze_id, "fx")
    fx_by_pair = (fx_extra or {}).get("byInstrument") or {}
    open_ms_vec = open_ns // 1_000_000

    def _usd_per_unit(code_raw: str, *, required_mask: np.ndarray | None = None) -> np.ndarray:
        code = money(code_raw)
        if not code or code == "USD":
            return np.ones(n_bars, dtype=np.float64)
        codes_to_try = [code]
        if code == "CNH":
            codes_to_try.append("CNY")
        elif code == "CNY":
            codes_to_try.append("CNH")
        for cand in codes_to_try:
            entry = fx_by_pair.get(f"FX:{cand}_USD")
            if entry and entry.get("rows"):
                rows = entry["rows"]
                known_arr = np.array([int(r["knownAt"]) for r in rows], dtype=np.int64)
                closes_arr = np.array([float(r["close"]) for r in rows], dtype=np.float64)
                pos = released_indices(known_arr, open_ms_vec)
                if required_mask is not None and ((pos < 0) & required_mask).any():
                    raise ContractError(
                        "no_data",
                        t("No exchange rate is available before the first trading bar for {code} and {base}.", code=code, base=acct_ccy),
                    )
                raw_rate = np.where(pos >= 0, closes_arr[np.maximum(pos, 0)], np.nan)
                return (1.0 / raw_rate) if entry.get("invert") else raw_rate
        for cand in codes_to_try:
            for idx_s, sp_s in enumerate(specs):
                if sp_s.market == "FX":
                    pair_s = sp_s.symbol.split(":")[-1].replace("/", "").replace("_", "").replace("-", "").upper()
                    if pair_s not in (f"{cand}USD", f"USD{cand}"):
                        continue
                    prev_close = pd.Series(rc[:, idx_s]).shift(1).ffill().to_numpy(dtype=np.float64)
                    open_ok = np.isfinite(ro[:, idx_s]) & (ro[:, idx_s] > 0)
                    if bar_open_2d is not None:
                        open_ok &= (bar_open_2d[:, idx_s] > 0) & (bar_open_2d[:, idx_s] <= open_ns)
                    series = np.where(open_ok, ro[:, idx_s], prev_close)
                    need = required_mask if required_mask is not None else np.ones(n_bars, dtype=np.bool_)
                    if np.all(np.isfinite(series[need]) & (series[need] > 0)):
                        return series if pair_s == f"{cand}USD" else (1.0 / series)
        raise ContractError("no_data", t("No exchange rate is available for {code} and {base}.", code=code, base=acct_ccy))

    valid_any = np.any(np.isfinite(rc) & (rc > 0), axis=1) if n_syms > 0 else np.zeros(n_bars, dtype=np.bool_)
    usd_per_base = _usd_per_unit(acct_ccy, required_mask=valid_any if acct_ccy != "USD" else None)
    fx_rates_arr = np.ones((n_bars, n_syms), dtype=np.float64)
    for s, sp in enumerate(specs):
        if money(sp.currency) != acct_ccy:
            sym_valid = np.isfinite(rc[:, s]) & (rc[:, s] > 0)
            fx_rates_arr[:, s] = _usd_per_unit(sp.currency, required_mask=sym_valid) / usd_per_base

    tax_fx_rates_arr: np.ndarray | None = None
    if need_tax_fx:
        tax_fx_rates_arr = fx_rates_arr.copy()
        for s, sp in enumerate(specs):
            if sp.tax_currency and money(sp.tax_currency) != money(sp.currency):
                sym_valid = np.isfinite(rc[:, s]) & (rc[:, s] > 0)
                tax_fx_rates_arr[:, s] = _usd_per_unit(sp.tax_currency, required_mask=sym_valid) / usd_per_base

    margin_fx_rates_arr: np.ndarray | None = None
    if need_margin_fx:
        margin_fx_rates_arr = fx_rates_arr.copy()
        for s, sp in enumerate(specs):
            if sp.market != "MT5_CFD" or not sp.cfd_currency_margin:
                continue
            m_ccy = money(sp.cfd_currency_margin)
            if m_ccy == acct_ccy:
                margin_fx_rates_arr[:, s] = 1.0
            elif m_ccy != money(sp.currency):
                sym_valid = np.isfinite(rc[:, s]) & (rc[:, s] > 0)
                try:
                    margin_fx_rates_arr[:, s] = _usd_per_unit(m_ccy, required_mask=sym_valid) / usd_per_base
                except ContractError:
                    if sp.cfd_currency_base and m_ccy == money(sp.cfd_currency_base):
                        prev_c = pd.Series(rc[:, s]).shift(1).ffill().to_numpy(dtype=np.float64)
                        open_ok = np.isfinite(ro[:, s]) & (ro[:, s] > 0)
                        px_causal = np.where(open_ok, ro[:, s], prev_c)
                        margin_fx_rates_arr[:, s] = px_causal * fx_rates_arr[:, s]
                    else:
                        raise

    return fx_rates_arr, tax_fx_rates_arr, margin_fx_rates_arr


def _causal_usd_per_unit_at_ms(
    fx_by_pair: dict[str, Any],
    code_raw: str,
    eval_ms: np.ndarray,
) -> np.ndarray | None:
    """Resolve causal USD-per-unit FX rate series at ``eval_ms`` from frozen ``fx`` extra."""
    code = money(code_raw)
    if not code or code == "USD":
        return np.ones(len(eval_ms), dtype=np.float64)
    codes_to_try = [code]
    if code == "CNH":
        codes_to_try.append("CNY")
    elif code == "CNY":
        codes_to_try.append("CNH")
    for cand in codes_to_try:
        entry = fx_by_pair.get(f"FX:{cand}_USD")
        rows = entry.get("rows") if isinstance(entry, dict) else None
        if not rows:
            continue
        known_arr = np.array([int(r["knownAt"]) for r in rows], dtype=np.int64)
        closes_arr = np.array([float(r["close"]) for r in rows], dtype=np.float64)
        pos = released_indices(known_arr, eval_ms)
        if np.any(pos < 0):
            return None
        raw = closes_arr[pos]
        if np.any(~np.isfinite(raw) | (raw <= 0.0)):
            return None
        return (1.0 / raw) if entry.get("invert") else raw
    return None


def align_symbol_benchmark_series(
    freeze_store: Any,
    freeze_id: str | None,
    symbol: str,
    close_ms: np.ndarray,
    days: list[date],
    *,
    account_currency: str | None = None,
    first_open_ms: int | None = None,
) -> pd.Series | None:
    """Shared Bar/Tick helper aligning a frozen symbol benchmark onto ``days``.

    - Preserves the most recent closed benchmark price strictly before day 0 (prepended at
      ``days[0] - 1 day``) so downstream report builders compute a true day-0 return
      ``close[0] / prev_close - 1`` instead of forcing day-0 return to ``0.0``.
    - Causally converts benchmark prices into ``account_currency`` via frozen ``fx`` extra
      whenever the benchmark's currency differs from the strategy account currency.
    """
    if freeze_store is None or not freeze_id or not symbol or len(close_ms) == 0 or len(days) != len(close_ms):
        return None
    material = freeze_store.read_extra(freeze_id, "benchmark")
    by_inst = material.get("byInstrument") if isinstance(material, dict) else None
    data = (by_inst or {}).get(symbol)
    if not isinstance(data, dict):
        return None
    rows = data.get("rows") or []
    if not rows:
        return None

    known_arr = np.array([int(r["knownAt"]) for r in rows], dtype=np.int64)
    closes_arr = np.array([float(r["close"]) for r in rows], dtype=np.float64)
    close_ms_i64 = np.asarray(close_ms, dtype=np.int64)
    pos = released_indices(known_arr, close_ms_i64)
    if np.any(pos < 0):
        return None

    prior_pos: int | None = None
    prior_eval_ms: int | None = None
    pos0 = int(pos[0])
    p0 = (
        int(released_indices(known_arr, np.array([int(first_open_ms)], dtype=np.int64))[0])
        if first_open_ms is not None
        else -1
    )
    if 0 <= p0 < pos0:
        prior_pos = p0
        prior_eval_ms = int(known_arr[p0])
    elif pos0 > 0:
        prior_pos = pos0 - 1
        prior_eval_ms = int(known_arr[prior_pos])
    elif p0 >= 0:
        prior_pos = p0
        prior_eval_ms = int(known_arr[p0])

    if prior_pos is not None and prior_eval_ms is not None:
        prices = np.concatenate(([closes_arr[prior_pos]], closes_arr[pos])).astype(np.float64, copy=False)
        eval_ms = np.concatenate(([prior_eval_ms], close_ms_i64)).astype(np.int64, copy=False)
        out_days = [days[0] - timedelta(days=1), *days]
    else:
        prices = closes_arr[pos].astype(np.float64, copy=False)
        eval_ms = close_ms_i64
        out_days = list(days)

    bench_inst = data.get("instrument") if isinstance(data.get("instrument"), dict) else {}
    bench_ccy = money(bench_inst.get("currency") or bench_inst.get("quote"))
    acct_ccy = money(account_currency)
    if bench_ccy and acct_ccy and bench_ccy != acct_ccy:
        fx_extra = freeze_store.read_extra(freeze_id, "fx")
        fx_by_pair = (fx_extra or {}).get("byInstrument") if isinstance(fx_extra, dict) else None
        if not isinstance(fx_by_pair, dict) or not fx_by_pair:
            return None
        u_bench = _causal_usd_per_unit_at_ms(fx_by_pair, bench_ccy, eval_ms)
        u_acct = _causal_usd_per_unit_at_ms(fx_by_pair, acct_ccy, eval_ms)
        if u_bench is None or u_acct is None:
            return None
        prices = prices * (u_bench / u_acct)

    if np.any(~np.isfinite(prices) | (prices <= 0.0)):
        return None
    return pd.Series(prices, index=pd.to_datetime(out_days, utc=True))


def align_session_price_limits(
    specs: list[InstrumentSpec],
    terms_by_id: dict[str, dict[str, Any]] | None,
    session_ids: np.ndarray,
    n_bars: int,
) -> tuple[np.ndarray | None, np.ndarray | None]:
    """Align per-session raw lower/upper price limit arrays from Market terms."""
    if not terms_by_id:
        return None, None
    n_syms = len(specs)
    lower_lim: np.ndarray | None = None
    upper_lim: np.ndarray | None = None
    for s, spec in enumerate(specs):
        limit_rows = ((terms_by_id.get(spec.instrument_id) or {}).get("stock") or {}).get("sessions") or []
        if not limit_rows:
            continue
        if lower_lim is None or upper_lim is None:
            lower_lim = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
            upper_lim = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
        by_ord = {
            date.fromisoformat(str(row["sessionDate"])[:10]).toordinal(): row
            for row in limit_rows if row.get("sessionDate")
        }
        for r in range(n_bars):
            sr = by_ord.get(int(session_ids[r, s]))
            if sr:
                if sr.get("rawLower") is not None:
                    lower_lim[r, s] = float(sr["rawLower"])
                if sr.get("rawUpper") is not None:
                    upper_lim[r, s] = float(sr["rawUpper"])
    return lower_lim, upper_lim
