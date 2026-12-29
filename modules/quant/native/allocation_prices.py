"""Aligned pool closes, union/common calendars, cross-timezone W-FRI weekly covariance, and risk-free series.

Removes legacy ``pool.proxy`` / ``splice_proxy`` completely.
Supports:
- Pure symbols, pure strategies (immutable ``strategy_returns`` snapshots), or mixed pools
- Union trading-day equity accounting (closed markets earn 0%, reporting effective union annualization)
- Common trading-day rebalance & effective date scheduling with long-holiday deferral notices
- Cross-timezone automatic complete ``W-FRI`` weekly covariance (drops incomplete trailing week,
  verifies sample count, strictly zero lookahead) with explicit frequency & sample-week reporting
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from .allocation_calendar import close_stamps, primary_dates
from .allocation_holdings import is_perpetual_instrument
from .i18n import t
from .market_facts import released_indices


def money(code) -> str:
    """Normalize USD stablecoins to USD for cross-currency FX lookup."""
    text = str(code or "").strip().upper()
    return "USD" if text in ("USDT", "USDC", "BUSD") else text


def risk_free_per_bar(spec: dict | None, index: pd.DatetimeIndex, annual: float, *, decisions=None):
    """Per-bar risk-free rate series (or scalar 0.0 / fixed / None when ^IRX unavailable)."""
    if not spec or spec.get("basis") == "zero":
        return 0.0
    if spec.get("basis") == "fixed":
        return float(spec["pct"]) / 100.0 / float(annual)
    if spec.get("unavailable") or not spec.get("rows"):
        return None
    if decisions is None:
        raise ValueError(t("This historical freeze lacks the metadata required to rerun."))
    pos = released_indices([r[0] for r in spec["rows"]], decisions)
    pct = np.array([float(r[1]) for r in spec["rows"]])
    return pd.Series(np.where(pos >= 0, pct[pos], np.nan) / 100.0 / annual, index=index)


ALIGN_RULE = {"weekly": ("W-FRI", 52, 5), "monthly": ("M", 12, 21)}


def _calendar_family(cal: str | None) -> str:
    c = str(cal or "XNYS").strip().upper()
    if c in ("24_7", "CRYPTO", "UTC"):
        return "CRYPTO"
    if c in ("XSHG", "XSHE", "SSE", "SZSE", "CN", "SHANGHAI", "ASIA/SHANGHAI"):
        return "CN"
    if c in ("XHKG", "HKEX", "HK", "ASIA/HONG_KONG"):
        return "HK"
    if c in ("XTAI", "ROCO", "TWSE", "TPEX", "TW", "ASIA/TAIPEI"):
        return "TW"
    if c in ("XNYS", "XNAS", "NASDAQ", "NYSE", "US", "AMERICA/NEW_YORK"):
        return "US"
    if c in ("FX_24_5", "FX"):
        return "FX"
    return c


def is_cross_timezone_pool(calendars: dict[str, str] | list[str] | None, zones: dict[str, str] | None = None) -> bool:
    """True when pool spans distinct incompatible trading calendars/timezones (e.g. US + CN, US + Crypto)."""
    families: set[str] = set()
    if isinstance(calendars, dict):
        for val in calendars.values():
            if val:
                families.add(_calendar_family(val))
    elif isinstance(calendars, list):
        for val in calendars:
            if val:
                families.add(_calendar_family(val))
    if zones:
        for val in zones.values():
            if val:
                families.add(_calendar_family(val))
    return len(families) > 1


def session_dates(ordered, zones):
    """A sessionDate is already the exchange trading date, independent of UTC label placement."""
    dates = pd.to_datetime(ordered["label"], unit="ms", utc=True)
    session = dates.dt.tz_localize(None).dt.normalize()
    if "sessionDate" in ordered:
        explicit = ordered["sessionDate"].notna()
        session.loc[explicit] = pd.to_datetime(ordered.loc[explicit, "sessionDate"], format="%Y-%m-%d")
    else:
        explicit = pd.Series(False, index=ordered.index)
    for name, zone in (zones or {}).items():
        selected = (ordered["column"] == name) & ~explicit
        if selected.any():
            session.loc[selected] = dates.loc[selected].dt.tz_convert(zone).dt.tz_localize(None).dt.normalize()
    return session


def align_auxiliary(cutoff, part):
    """Value an auxiliary only when it was public, on the primary pool's trading days."""
    material = part.sort_values("label")
    pos = released_indices(material["knownAt"], cutoff)
    keep = pos >= 0
    observed = material.iloc[pos[keep]].reset_index(drop=True)
    dates = cutoff.index[keep]
    observed["sessionDate"] = dates.strftime("%Y-%m-%d")
    observed["label"] = dates.as_unit("ms").asi8
    return observed


def adjusted_bar_close(ordered: pd.DataFrame) -> pd.Series:
    """Compute split+dividend adjusted close from raw ``close`` and exact float64 ``mp`` multiplier when present."""
    close_s = pd.Series(pd.to_numeric(ordered["close"], errors="coerce"), index=ordered.index, dtype=float)
    if ordered.empty or "mp" not in ordered.columns:
        return close_s
    col_keys = ordered["column"].astype(str)
    mp_s = pd.Series(pd.to_numeric(ordered["mp"], errors="coerce"), index=ordered.index, dtype=float)
    mp_ff = mp_s.groupby(col_keys).ffill().fillna(1.0)
    anchor = mp_ff.groupby(col_keys).transform("last")
    scale = np.where(np.isfinite(anchor) & (anchor > 0.0), mp_ff / anchor, 1.0)
    return pd.Series(close_s.to_numpy(dtype=float) * scale, index=ordered.index, dtype=float)


def complete_weekly_returns(
    union_closes: pd.DataFrame,
    traded_mask: pd.DataFrame | None = None,
    *,
    as_of: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Compute complete ``W-FRI`` weekly close-to-close returns with strictly zero lookahead.

    - Truncates strictly at ``<= as_of`` when provided.
    - Drops any incomplete trailing week whose last observed date precedes that week's Friday.
    """
    _ = traded_mask
    closes = union_closes.loc[:as_of] if as_of is not None else union_closes
    if closes.empty:
        return pd.DataFrame(columns=closes.columns, dtype=float)
    idx: Any = pd.DatetimeIndex(closes.index)
    idx_naive = idx.tz_convert("UTC").tz_localize(None) if idx.tz is not None else idx
    periods = idx_naive.to_period("W-FRI")
    weekly = closes.groupby(periods).last()
    last_dates = pd.Series(idx_naive, index=idx_naive).groupby(periods).max()

    # Drop incomplete trailing week whenever the last observed bar is strictly before Friday.
    if len(weekly) >= 1:
        tail_period = weekly.index[-1]
        tail_last_obs = last_dates.iloc[-1]
        tail_friday = tail_period.end_time.normalize()
        if tail_last_obs < tail_friday:
            weekly = weekly.iloc[:-1]
            last_dates = last_dates.iloc[:-1]

    weekly.index = pd.DatetimeIndex(last_dates.to_numpy(), name=closes.index.name)
    if len(weekly) < 2:
        return pd.DataFrame(columns=closes.columns, dtype=float)
    # Forward-fill across single-market holiday weeks inside active life, then pct_change.
    rets = weekly / weekly.ffill().shift(1) - 1.0
    return rets.iloc[1:]


def complete_monthly_returns(
    union_closes: pd.DataFrame,
    *,
    as_of: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Compute complete calendar-month close-to-close returns with strictly zero lookahead.

    Truncates strictly at ``<= as_of`` when provided and drops an incomplete trailing month
    whose last observed bar precedes that month's final weekday.
    """
    closes = union_closes.loc[:as_of] if as_of is not None else union_closes
    if closes.empty:
        return pd.DataFrame(columns=closes.columns, dtype=float)
    idx: Any = pd.DatetimeIndex(closes.index)
    idx_naive = idx.tz_convert("UTC").tz_localize(None) if idx.tz is not None else idx
    periods = idx_naive.to_period("M")
    monthly = closes.groupby(periods).last()
    last_dates = pd.Series(idx_naive, index=idx_naive).groupby(periods).max()

    if len(monthly) >= 1:
        tail_period = monthly.index[-1]
        tail_last_obs = last_dates.iloc[-1]
        tail_end = tail_period.end_time.normalize()
        last_bday = tail_end - pd.Timedelta(days=max(0, tail_end.weekday() - 4))
        if tail_last_obs < last_bday:
            monthly = monthly.iloc[:-1]
            last_dates = last_dates.iloc[:-1]

    monthly.index = pd.DatetimeIndex(last_dates.to_numpy(), name=closes.index.name)
    if len(monthly) < 2:
        return pd.DataFrame(columns=closes.columns, dtype=float)
    rets = monthly / monthly.ffill().shift(1) - 1.0
    return rets.iloc[1:]


def aligned_lookback(settings: dict[str, Any], *, cov_freq: str | None = None) -> int:
    """Convert trading-day lookback to observation count for the effective covariance frequency."""
    lookback = int(settings.get("lookback", 252))
    freq = cov_freq or (settings.get("align") or "common")
    if freq == "weekly":
        return lookback // 5
    if freq == "monthly":
        return lookback // 21
    return lookback


def _utc_day_end_ms(dates: pd.DatetimeIndex) -> np.ndarray:
    """UTC end-of-day timestamp in ms for each normalized date (d + 1 day)."""
    naive = dates.tz_convert("UTC").tz_localize(None) if dates.tz is not None else dates
    return (naive.normalize() + pd.Timedelta(days=1)).as_unit("ms").asi8


def aggregate_daily_funding(
    close_dates: pd.DatetimeIndex,
    columns: list[str],
    funding_events: dict[str, list[dict[str, Any]]] | None,
    *,
    perp_columns: list[str] | set[str] | tuple[str, ...] = (),
    close_ms_by_col: dict[str, pd.Series] | None = None,
    fallback_close_ms: pd.Series | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """Aggregate perpetual funding settlements strictly inside ``(prev_bar_close_ms, cur_bar_close_ms]``.

    Returns ``(funding_rates, missing_perps)`` where ``funding_rates`` is indexed by ``close_dates[1:]``
    with ``0.0`` for non-perpetuals and days without settlements.
    Positive rate means long pays (``-rate``) and short receives (``+rate``).
    """
    ret_index = close_dates[1:]
    out = pd.DataFrame(0.0, index=ret_index, columns=list(columns), dtype=np.float64)
    perp_list = [col for col in columns if col in set(perp_columns)]
    if not perp_list or len(close_dates) < 2:
        return out, []

    default_close = _utc_day_end_ms(close_dates)
    fb_arr = None
    if fallback_close_ms is not None:
        fb_aligned = pd.to_numeric(fallback_close_ms.reindex(close_dates), errors="coerce").to_numpy(dtype=np.float64)
        fb_arr = np.where(np.isfinite(fb_aligned), fb_aligned, default_close.astype(np.float64)).astype(np.int64)

    missing_perps: list[str] = []
    for col in perp_list:
        raw_rows = funding_events.get(col) if isinstance(funding_events, dict) else None
        if funding_events is None or not raw_rows:
            missing_perps.append(col)
            continue

        pairs: list[tuple[int, float]] = []
        for ev in raw_rows:
            if not isinstance(ev, dict):
                continue
            raw_t = ev.get("time")
            raw_r = ev.get("rate")
            if raw_t is None or raw_r is None:
                continue
            r_val = float(raw_r)
            if not np.isfinite(r_val):
                continue
            pairs.append((int(raw_t), r_val))
        if not pairs:
            missing_perps.append(col)
            continue
        pairs.sort(key=lambda item: item[0])
        ev_times = np.array([item[0] for item in pairs], dtype=np.int64)
        ev_rates = np.array([item[1] for item in pairs], dtype=np.float64)
        prefix = np.concatenate(([0.0], np.cumsum(ev_rates)))

        base_ms = fb_arr if fb_arr is not None else default_close
        col_timing = (close_ms_by_col or {}).get(col)
        if col_timing is not None:
            aligned = pd.to_numeric(col_timing.reindex(close_dates), errors="coerce").to_numpy(dtype=np.float64)
            col_ms = np.where(np.isfinite(aligned), aligned, base_ms.astype(np.float64)).astype(np.int64)
        else:
            col_ms = base_ms.copy()
        col_ms = np.maximum.accumulate(col_ms)

        prev_ms = col_ms[:-1]
        cur_ms = col_ms[1:]
        lo_idx = np.searchsorted(ev_times, prev_ms, side="right")
        hi_idx = np.maximum(lo_idx, np.searchsorted(ev_times, cur_ms, side="right"))
        out[col] = prefix[hi_idx] - prefix[lo_idx]

    return out, missing_perps


def build_pool_panel(
    bars: pd.DataFrame,
    pool: list[str],
    settings: dict[str, Any] | None = None,
    *,
    zones: dict[str, str] | None = None,
    calendars: dict[str, str] | None = None,
    strategy_returns: dict[str, pd.Series] | None = None,
    strategy_known=None,
    sessions=None,
    membership=None,
    until=None,
    funding_events: dict[str, list[dict[str, Any]]] | None = None,
    instruments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build unified Allocation price & return panel supporting:
    - Pure symbols, pure strategies, or mixed pools
    - Union trading-day returns for equity accounting (0% on single-market holidays)
    - Traded-day mask for common-trading-day rebalancing & holiday deferral
    - Automatic ``W-FRI`` weekly covariance for cross-timezone pools (zero lookahead)
    - Explicit FX conversion without legacy ``proxy`` splicing
    """
    settings = settings or {}
    base = money(settings.get("currency") or "USD")
    closes_parts: dict[str, pd.Series] = {}
    timing = {}
    anchors = {}
    members = {}
    known = dict(strategy_known or {})
    amount_parts: dict[str, pd.Series] = {}

    if bars is not None and not bars.empty:
        ordered = bars.sort_values("label")
        session = session_dates(ordered, zones)
        col_str = ordered["column"].astype(str)
        adj_close = adjusted_bar_close(ordered)
        if pd.MultiIndex.from_arrays([session, col_str]).has_duplicates:
            raise ValueError("Expected a unique daily close for each instrument.")
        pivoted = adj_close.groupby([session, col_str]).last().unstack("column")
        for col, frame in ordered.groupby(col_str):
            if col not in pool:
                continue
            dates = session.loc[frame.index]
            def by_day(values):
                return pd.Series(values.to_numpy(), index=dates)
            if "closeAt" in frame:
                timing[col] = by_day(frame["closeAt"])
            if "knownAt" in frame:
                known[col] = by_day(frame["knownAt"])
            if "isMember" in frame:
                members[col] = by_day(frame["isMember"])
            if "mp" in frame:
                anchors[col] = by_day(frame["mp"]).ffill().fillna(1)
        for col in pivoted.columns:
            closes_parts[str(col)] = pivoted[col].astype(float)

        has_turnover = "turnover" in ordered.columns
        has_volume = "volume" in ordered.columns
        if has_turnover or has_volume:
            raw_c = pd.to_numeric(ordered["close"], errors="coerce").astype(float)
            raw_v = pd.to_numeric(ordered["volume"], errors="coerce").astype(float) if has_volume else pd.Series(np.nan, index=ordered.index)
            fallback_amt = (raw_c * raw_v).where((raw_c > 0.0) & (raw_v > 0.0))
            if has_turnover:
                raw_t = pd.to_numeric(ordered["turnover"], errors="coerce").astype(float)
                bar_amt = raw_t.where(raw_t.notna() & (raw_t > 0.0), fallback_amt)
            else:
                bar_amt = fallback_amt
            piv_amt = bar_amt.groupby([session, col_str]).last().unstack("column")
            for col in piv_amt.columns:
                if piv_amt[col].notna().any():
                    amount_parts[str(col)] = piv_amt[col].astype(float)

    # Inject immutable strategy_returns snapshot curves as compounded equity index (starting at 1.0).
    for name, ret_s in (strategy_returns or {}).items():
        s = pd.Series(ret_s, dtype=float).sort_index()
        if not np.isfinite(s).all() or (s < -1).any():
            raise ValueError("Expected finite daily strategy returns of at least -100%.")
        if s.index.tz is not None:
            s.index = s.index.tz_convert("UTC").tz_localize(None).normalize()
        else:
            s.index = pd.DatetimeIndex(s.index).normalize()
        if s.index.has_duplicates or name in closes_parts:
            raise ValueError("Each strategy needs one observation per day and a unique identity.")
        eq = (1.0 + s).cumprod()
        closes_parts[str(name)] = eq

    if not closes_parts:
        raise ValueError("No market bars or strategy return snapshots were available for the pool.")

    all_closes = pd.DataFrame(closes_parts).sort_index()
    requested_pool = list(pool) if pool else list(all_closes.columns)
    present_pool = [name for name in requested_pool if name in all_closes.columns and all_closes[name].notna().any()]
    missing_pool = [{"asset": name, "reason": "no_data"} for name in requested_pool if name not in present_pool]
    if not present_pool:
        raise ValueError("None of the requested pool assets have price data.")

    # FX conversion into base currency (no proxy splicing).
    fx_columns = settings.get("fxColumns")
    if fx_columns is None:
        fx_columns = {}
        for row in settings.get("pool") or []:
            ticker = row.get("ticker")
            code = money(row.get("currency") or row.get("quote"))
            if ticker in present_pool and code and code != base:
                code_alts = [code, "CNY"] if code == "CNH" else ([code, "CNH"] if code == "CNY" else [code])
                base_alts = [base, "CNY"] if base == "CNH" else ([base, "CNH"] if base == "CNY" else [base])
                found_rate = None
                for c_alt in code_alts:
                    for b_alt in base_alts:
                        if c_alt == b_alt:
                            continue
                        for invert, pair in ((False, (c_alt, b_alt)), (True, (b_alt, c_alt))):
                            candidates = (
                                f"FX:{pair[0]}_{pair[1]}",
                                f"{pair[0]}{pair[1]}=X",
                                f"{pair[0]}{pair[1]}",
                                f"{pair[0]}/{pair[1]}",
                            )
                            found = next((text for text in candidates if text in all_closes.columns), None)
                            if found:
                                found_rate = {"column": found, "invert": invert}
                                break
                        if found_rate:
                            break
                    if found_rate:
                        break
                if found_rate:
                    fx_columns[ticker] = found_rate
    for row in settings.get("pool") or []:
        ticker = row.get("ticker")
        code = money(row.get("currency") or row.get("quote"))
        if ticker in present_pool and code and code != base:
            rate = (fx_columns or {}).get(ticker)
            if not rate or rate.get("column") not in all_closes.columns or all_closes[rate["column"]].dropna().empty:
                raise ValueError(f"Missing FX rate for {ticker} ({code} to {base})")

    # Keep original tradability and active-life bounds. FX moves revalue live positions on local
    # holidays, but never manufacture phantom FX returns after an asset's final traded bar.
    primary = all_closes[present_pool].copy()
    traded = primary.notna()
    calendars = {name: calendars[name] for name in present_pool} if calendars else {}
    union_days = primary_dates(primary.dropna(how="all").index, calendars, sessions)
    all_amounts = pd.DataFrame(amount_parts).reindex(all_closes.index) if amount_parts else None
    for name, rate in (fx_columns or {}).items():
        if name in present_pool and rate["column"] in all_closes.columns:
            raw_series = all_closes[name]
            last_valid = raw_series.last_valid_index()
            factor = all_closes[rate["column"]].ffill()
            fx_mult = 1.0 / factor if rate.get("invert") else factor
            if (raw_series.notna() & (~np.isfinite(fx_mult) | (fx_mult <= 0))).any():
                raise ValueError(f"Missing FX rate for {name} ({rate['column']})")
            converted = raw_series.ffill() * fx_mult
            all_closes[name] = converted.where(all_closes.index <= last_valid) if last_valid is not None else converted
            if all_amounts is not None and name in all_amounts.columns:
                all_amounts[name] = all_amounts[name] * fx_mult

    raw_pool_closes = primary.reindex(union_days)
    pool_closes = all_closes[present_pool].reindex(union_days)
    first = {name: raw_pool_closes[name].first_valid_index() for name in present_pool}
    last = {name: raw_pool_closes[name].last_valid_index() for name in present_pool}
    start = min(first.values())
    earliest = min(first.values())
    cut_short = [
        f"{name} starts {first[name]:%b %Y}; {sum(1 for other in present_pool if first[other] < first[name])} assets lose {(first[name] - earliest).days / 365.25:.1f} years"
        for name in present_pool
        if (first[name] - earliest).days > 365
    ]

    sliced = pool_closes.loc[start:until].copy()
    if len(sliced) < 2:
        raise ValueError("No return data in this date range.")
    traded_mask = traded.reindex(sliced.index, fill_value=False)
    union_ff = sliced.ffill()
    union_returns = union_ff.pct_change(fill_method=None).iloc[1:]
    union_traded = traded_mask.reindex(union_returns.index)
    for name in strategy_returns or {}:
        # Normalize the first return index level. A late initial observation must
        # not alter the scale of the price history passed to a weight function.
        if name in union_ff and not pd.isna(union_ff[name].iat[0]):
            union_ff[name] = union_ff[name] / union_ff[name].iat[0]
    dates = union_returns.index

    # Identify perpetual swap assets in the pool and apply strictly causal funding total return when enabled.
    inst_by_col: dict[str, dict[str, Any]] = {}
    for inst in instruments or ():
        if isinstance(inst, dict):
            for k in (inst.get("column"), inst.get("instrumentId"), inst.get("symbol"), inst.get("displaySymbol")):
                if k:
                    inst_by_col[str(k)] = inst
    row_by_col: dict[str, dict[str, Any]] = {}
    for row in settings.get("pool") or ():
        if isinstance(row, dict) and row.get("ticker"):
            row_by_col[str(row["ticker"])] = row
    strat_set = set((strategy_returns or {}).keys())
    perpetual_assets = [
        col
        for col in present_pool
        if col not in strat_set
        and is_perpetual_instrument(col, inst_by_col.get(col) or row_by_col.get(col))
    ]
    include_funding = bool(settings.get("include_funding", True))
    funding_rates: pd.DataFrame | None = None
    missing_funding: list[str] = []
    if include_funding and perpetual_assets:
        all_close_stamps = close_stamps(sliced.index, calendars, sessions, timing)
        funding_rates, missing_funding = aggregate_daily_funding(
            sliced.index,
            present_pool,
            funding_events,
            perp_columns=perpetual_assets,
            close_ms_by_col=timing,
            fallback_close_ms=all_close_stamps,
        )
        for col in perpetual_assets:
            active_mask = union_returns[col].notna()
            last_col = last.get(col)
            if last_col is not None:
                active_mask = active_mask & (union_returns.index <= last_col)
            f_col = funding_rates[col].where(active_mask, 0.0)
            funding_rates[col] = f_col
            if float(np.abs(f_col.to_numpy(dtype=np.float64)).sum()) > 0.0:
                total_r = union_returns[col] - f_col
                union_returns[col] = total_r
                # Keep union_ff as a causal total-return price index so weekly/monthly
                # covariance windows reflect funding carry identically to daily returns.
                fv = union_ff[col].first_valid_index()
                if fv is not None:
                    p0 = float(union_ff.loc[fv, col])
                    rebuilt = pd.Series(np.nan, index=sliced.index, dtype=np.float64)
                    after = sliced.index >= fv
                    after_idx = sliced.index[after]
                    if len(after_idx) > 0:
                        step_r = total_r.reindex(after_idx[1:]).fillna(0.0).to_numpy(dtype=np.float64)
                        levels = np.empty(len(after_idx), dtype=np.float64)
                        levels[0] = p0
                        if len(step_r):
                            levels[1:] = p0 * np.cumprod(1.0 + step_r)
                        rebuilt.loc[after_idx] = levels
                    union_ff[col] = rebuilt

    decisions = close_stamps(dates, calendars, sessions, timing)
    if (known or membership) and (decisions is None or decisions.isna().any()):
        raise ValueError(t("This historical freeze lacks the metadata required to rerun."))
    known_at = pd.DataFrame(known).reindex(index=dates, columns=present_pool) if known else None
    member = pd.DataFrame(True, index=dates, columns=present_pool)
    for name, mask in members.items():
        member[name] = mask.reindex(dates, method="ffill").eq(True)
    if membership:
        selected = membership(decisions.to_numpy())
        for name, mask in selected.items():
            member[name] &= mask
    # Adjusted prices are re-anchored to this decision's price units when passed to code.
    factors = pd.DataFrame(1.0, index=sliced.index, columns=present_pool)
    for name, mp in anchors.items():
        factors[name] = mp.reindex(sliced.index).ffill() / mp.iloc[-1]

    # Determine effective covariance frequency.
    cross_tz = is_cross_timezone_pool(calendars)
    align_req = (settings.get("align") or "auto").strip().lower()
    if align_req == "auto":
        cov_freq = "weekly" if cross_tz else "daily"
    elif align_req == "weekly":
        cov_freq = "weekly"
    elif align_req == "monthly":
        cov_freq = "monthly"
    else:
        cov_freq = "daily"

    union_annual = 365.0 if any(_calendar_family(c) == "CRYPTO" for c in (calendars or {}).values()) else 252.0
    union_amount = (
        all_amounts.reindex(index=union_returns.index, columns=present_pool)
        if all_amounts is not None
        else None
    )
    active_mask = pd.DataFrame(
        {
            col: (
                union_returns[col].notna() & (dates <= last[col])
                if last.get(col) is not None
                else pd.Series(False, index=dates, dtype=bool)
            )
            for col in present_pool
        },
        index=dates,
    )

    return {
        "unionReturns": union_returns,
        "unionCloses": union_ff,
        "activeMask": active_mask,
        "decisions": decisions,
        "knownAt": known_at,
        "member": member,
        "factors": factors,
        "unionAmount": union_amount,
        "tradedMask": union_traded,
        "covFreq": cov_freq,
        "covAnnual": 52.0 if cov_freq == "weekly" else (12.0 if cov_freq == "monthly" else union_annual),
        "unionAnnual": union_annual,
        "crossTimezone": cross_tz,
        "used": present_pool,
        "dropped": missing_pool,
        "first": first,
        "last": last,
        "ended": {},
        "cutShort": cut_short,
        "start": start,
        "calendars": dict(calendars or {}),
        "fundingRates": funding_rates,
        "missingFunding": missing_funding,
        "perpetualAssets": perpetual_assets,
    }
