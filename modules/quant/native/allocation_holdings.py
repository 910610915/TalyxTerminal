"""Close-to-close returns on signed holdings, drifting until the next trade."""

from typing import Any

import numpy as np
import pandas as pd

from .i18n import t

_PERP_SETTLE_SUFFIXES: tuple[str, ...] = (":USDT", ":USD", ":USDC", ":BUSD", ":BTC", ":ETH")
_PERP_MARKERS: tuple[str, ...] = ("-SWAP", "_SWAP", "-PERP", "_PERP", ".PERP", "_SWAP_")


def is_perpetual_instrument(symbol: str, meta: dict | None = None) -> bool:
    """Return True when ``meta`` or ``symbol`` identifies a perpetual swap contract."""
    if isinstance(meta, dict):
        mt = str(meta.get("marketType") or "").strip().lower()
        if mt:
            return mt in ("swap", "perpetual", "perp")
        ac = str(meta.get("assetClass") or "").strip().lower()
        if ac == "crypto_perp":
            return True
    upper = str(symbol or "").strip().upper()
    if not upper:
        return False
    if "/" in upper and any(upper.endswith(sfx) for sfx in _PERP_SETTLE_SUFFIXES):
        return True
    body = upper.split(":", 1)[1] if ":" in upper and "/" not in upper.split(":", 1)[0] else upper
    if any(marker in body for marker in _PERP_MARKERS):
        return True
    return body.endswith(("SWAP", "PERP")) and ("-" in body or "_" in body or ":" in body)


def borrow_eligible_mask(assets, settings: dict | None = None, instruments=None) -> np.ndarray:
    """Per-asset mask: True for regular equities/ETFs/spot, False for perpetual swaps and strategy streams."""
    pool_rows = (settings or {}).get("pool") or []
    row_by_key: dict[str, dict] = {}
    for row in pool_rows:
        if not isinstance(row, dict):
            continue
        for key in (row.get("ticker"), row.get("versionId"), row.get("strategyObjectId"), row.get("instrumentId")):
            if key:
                row_by_key[str(key)] = row

    inst_by_key: dict[str, dict] = {}
    if isinstance(instruments, dict):
        for key, inst in instruments.items():
            if isinstance(inst, dict):
                inst_by_key[str(key)] = inst
    elif isinstance(instruments, (list, tuple)):
        for inst in instruments:
            if not isinstance(inst, dict):
                continue
            for key in (inst.get("column"), inst.get("instrumentId"), inst.get("symbol"), inst.get("displaySymbol")):
                if key:
                    inst_by_key[str(key)] = inst

    mask = np.ones(len(assets), dtype=np.float64)
    for i, asset in enumerate(assets):
        key = str(asset)
        row = row_by_key.get(key)
        if row is not None and (
            row.get("versionId")
            or row.get("strategyObjectId")
            or row.get("kind") in ("strategy_returns", "workspace_strategy")
            or (row.get("group") or "") == "Strategies"
        ):
            mask[i] = 0.0
            continue
        inst = inst_by_key.get(key)
        if inst is None and row is not None and row.get("instrumentId"):
            inst = inst_by_key.get(str(row["instrumentId"]))
        meta = inst if inst is not None else row
        if is_perpetual_instrument(key, meta):
            mask[i] = 0.0
    return mask


def _elapsed_year_fractions(index, length: int, annual: float = 252.0) -> np.ndarray:
    """Exact per-bar elapsed calendar-day fractions (days / 365.0), falling back to 1 / annual."""
    if length <= 0:
        return np.empty(0, dtype=np.float64)
    if isinstance(index, pd.DatetimeIndex) and len(index) == length:
        ts = index.tz_convert("UTC").tz_localize(None) if index.tz is not None else index
        ns = ts.as_unit("ns").asi8
        days = np.empty(length, dtype=np.float64)
        if length > 1:
            diffs = np.maximum(0.0, (ns[1:] - ns[:-1]).astype(np.float64) / 86_400_000_000_000.0)
            days[1:] = diffs
            pos_diffs = diffs[diffs > 0.0]
            days[0] = float(np.median(pos_diffs)) if len(pos_diffs) else 1.0
        else:
            days[0] = 1.0
        return days / 365.0
    step = 1.0 / float(annual) if annual and np.isfinite(annual) and annual > 0 else 1.0 / 252.0
    return np.full(length, step, dtype=np.float64)


def _year_frac_array(year_frac, index, length: int, annual: float = 252.0) -> np.ndarray:
    if year_frac is None:
        return _elapsed_year_fractions(index, length, annual=annual)
    if np.isscalar(year_frac):
        val = float(year_frac)
        return np.full(length, max(0.0, val) if np.isfinite(val) else 0.0, dtype=np.float64)
    arr = np.asarray(year_frac, dtype=np.float64)
    return np.where(np.isfinite(arr) & (arr > 0.0), arr, 0.0)


def _cash_rate_array(cash_rate, index, length: int) -> np.ndarray:
    if cash_rate is None:
        return np.zeros(length, dtype=np.float64)
    if isinstance(cash_rate, pd.Series):
        arr = cash_rate.reindex(index).to_numpy(dtype=np.float64) if index is not None else cash_rate.to_numpy(dtype=np.float64)
        return np.where(np.isfinite(arr), arr, 0.0)
    if np.isscalar(cash_rate):
        val = float(cash_rate)
        return np.full(length, val if np.isfinite(val) else 0.0, dtype=np.float64)
    arr = np.asarray(cash_rate, dtype=np.float64)
    return np.where(np.isfinite(arr), arr, 0.0)


def hold_period(
    weights,
    returns,
    cash_rate: Any = 0.0,
    *,
    borrow_pct: float = 0.0,
    margin_interest_pct: float = 0.0,
    borrow_eligible=None,
    year_frac=None,
    annual: float = 252.0,
    return_borrow: bool = False,
    return_margin: bool = False,
) -> tuple[Any, ...]:
    """Opening weights per bar, gross returns (including idle-cash interest, short borrow fee, and margin interest), and closing weights."""
    held = np.asarray(weights, dtype=float).copy()
    idx = returns.index if isinstance(returns, pd.DataFrame) else None
    rows = np.nan_to_num(np.asarray(returns, dtype=float))
    rf = _cash_rate_array(cash_rate, idx, len(rows))
    rate_ann = max(0.0, float(borrow_pct or 0.0)) / 100.0
    margin_ann = max(0.0, float(margin_interest_pct or 0.0)) / 100.0
    eligible = (
        np.ones(held.shape, dtype=np.float64)
        if borrow_eligible is None
        else np.asarray(borrow_eligible, dtype=np.float64)
    )
    yf = _year_frac_array(year_frac, idx, len(rows), annual=annual) if (rate_ann > 0.0 or margin_ann > 0.0) else None
    opening = np.empty_like(rows)
    gross = np.empty(len(rows))
    borrow = np.zeros(len(rows), dtype=np.float64)
    margin = np.zeros(len(rows), dtype=np.float64)
    for i, row in enumerate(rows):
        opening[i] = held
        long_sum = float(np.maximum(held, 0.0).sum())
        idle_cash_w = max(0.0, 1.0 - long_sum)
        if rate_ann > 0.0 and yf is not None:
            short_notional = float(np.sum(np.maximum(-held, 0.0) * eligible))
            b_fee = short_notional * rate_ann * float(yf[i])
        else:
            b_fee = 0.0
        if margin_ann > 0.0 and yf is not None:
            cash_long_sum = float(np.sum(np.maximum(held, 0.0) * eligible))
            m_fee = max(0.0, cash_long_sum - 1.0) * margin_ann * float(yf[i])
        else:
            m_fee = 0.0
        borrow[i] = b_fee
        margin[i] = m_fee
        gross[i] = float(held @ row) + idle_cash_w * float(rf[i]) - b_fee - m_fee
        if 1 + gross[i] != 0:
            held = held * (1 + row) / (1 + gross[i])
    if return_borrow and return_margin:
        return opening, gross, held, borrow, margin
    if return_margin:
        return opening, gross, held, margin
    if return_borrow:
        return opening, gross, held, borrow
    return opening, gross, held


def groups_of(settings):
    """asset -> group from the pool rows."""
    return {row["ticker"]: row.get("group") or "Other" for row in settings.get("pool", [])}


def cost_bps(settings, asset):
    """Per-group trading fee in bps (Strategies defaults to 0.0 bps; spot/ETF groups keep their configured bps)."""
    group = groups_of(settings).get(asset, "Other")
    table = {row["group"]: float(row.get("bps", 0)) for row in settings.get("costs") or []}
    if group in table:
        return table[group]
    if group == "Strategies":
        return 0.0
    return table.get("Other", 0.0)


def trade_cost(target, previous, rates):
    """One-way cost, as a share of equity, at this rebalance close."""
    before = 0.0 if previous is None else previous
    return float(np.abs(np.asarray(target) - before) @ np.asarray(rates))


def _project_box_simplex(
    t_vec: np.ndarray,
    lo: np.ndarray,
    hi: np.ndarray,
    required: float,
    tol: float,
) -> np.ndarray | None:
    """Exact L2 projection of ``t_vec`` onto ``{w : lo <= w <= hi, sum(w) == required}``."""
    if len(t_vec) == 0:
        return np.empty(0, dtype=float) if abs(required) <= tol else None
    if np.any(lo > hi + tol):
        return None
    lo = np.minimum(lo, hi)
    lo_sum = float(lo.sum())
    hi_sum = float(hi.sum())
    if lo_sum > required + tol or hi_sum < required - tol:
        return None
    if lo_sum >= required - 1e-15:
        return lo.copy()
    if hi_sum <= required + 1e-15:
        return hi.copy()
    pts = np.unique(np.concatenate((lo - t_vec, hi - t_vec)))
    lo_i, hi_i = 0, len(pts) - 1
    while hi_i - lo_i > 1:
        mid = (lo_i + hi_i) // 2
        if float(np.clip(t_vec + pts[mid], lo, hi).sum()) < required:
            lo_i = mid
        else:
            hi_i = mid
    l0, l1 = float(pts[lo_i]), float(pts[hi_i])
    s0 = float(np.clip(t_vec + l0, lo, hi).sum())
    if abs(s0 - required) <= 1e-15:
        lam = l0
    else:
        mid_val = t_vec + 0.5 * (l0 + l1)
        free = int(((mid_val > lo) & (mid_val < hi)).sum())
        lam = l0 + (required - s0) / free if free > 0 else l0
    return np.clip(t_vec + lam, lo, hi)


def _project_constrained_active(
    t_vec: np.ndarray,
    *,
    required: float,
    rem_long: float,
    rem_short: float,
    lo_val: float,
    hi_val: float,
    group_cons: list[tuple[list[int], float | None, float | None]],
) -> np.ndarray | None:
    """Exact L2 projection of active weights onto net, long/short cap, box, and group constraints."""
    import cvxpy as cp

    n = len(t_vec)
    w = cp.Variable(n)
    wp = cp.Variable(n, nonneg=True)
    wm = cp.Variable(n, nonneg=True)
    cons = [
        w == wp - wm,
        cp.sum(w) == required,
        cp.sum(wp) <= rem_long,
        cp.sum(wm) <= rem_short,
        w >= lo_val,
        w <= hi_val,
    ]
    for idx_g, g_min, g_max in group_cons:
        if g_max is not None:
            cons.append(cp.sum(w[idx_g]) <= g_max)
        if g_min is not None:
            cons.append(cp.sum(w[idx_g]) >= g_min)
    prob = cp.Problem(cp.Minimize(cp.sum_squares(w - t_vec)), cons)
    solvers = [
        (cp.CLARABEL, {}),
        (cp.OSQP, {"eps_abs": 1e-9, "eps_rel": 1e-9, "max_iter": 50_000}),
    ]
    for solver, kwargs in solvers:
        try:
            prob.solve(solver=solver, **kwargs)
        except cp.error.SolverError:
            continue
        if prob.status in ("optimal", "optimal_inaccurate") and w.value is not None and np.isfinite(w.value).all():
            return np.asarray(w.value, dtype=float)
        if prob.status in ("infeasible", "infeasible_inaccurate"):
            return None
    return None


class PortfolioBook:
    """Carry one drifted book. A decision can revalue it without reading settlement data."""

    def __init__(
        self,
        returns,
        rates,
        initial=None,
        cash_rate: Any = 0.0,
        *,
        borrow_pct: float = 0.0,
        margin_interest_pct: float = 0.0,
        borrow_eligible=None,
        funding_rates: pd.DataFrame | None = None,
        annual: float = 252.0,
    ):
        self.returns = returns
        self.rates = rates
        self.cash_rate = cash_rate
        self.annual = float(annual)
        self.borrow_pct = max(0.0, float(borrow_pct or 0.0))
        self.margin_interest_pct = max(0.0, float(margin_interest_pct or 0.0))
        self.borrow_eligible = (
            np.ones(len(returns.columns), dtype=np.float64)
            if borrow_eligible is None
            else np.asarray(borrow_eligible, dtype=np.float64)
        )
        self._cash_arr = _cash_rate_array(cash_rate, returns.index, len(returns))
        self._year_frac = _elapsed_year_fractions(returns.index, len(returns), annual=self.annual)
        self.funding_rates = funding_rates
        self._funding_arr = (
            np.nan_to_num(
                funding_rates.reindex(index=returns.index, columns=returns.columns).to_numpy(dtype=np.float64)
            )
            if funding_rates is not None
            else None
        )
        self.weights = pd.Series(initial, index=returns.columns, dtype=float) if initial is not None else None
        self.initial = self.weights
        self.orders = []
        self.last = -1
        self.start = 0 if initial is not None else len(returns)
        self.opening = np.zeros(returns.shape)
        self.gross = np.zeros(len(returns))
        self.cost = np.zeros(len(returns))
        self.borrow_cost = np.zeros(len(returns), dtype=np.float64)
        self.margin_interest = np.zeros(len(returns), dtype=np.float64)
        self.funding_pnl = np.zeros(len(returns), dtype=np.float64)

    def has_position(self, name):
        return self.weights is not None and abs(self.weights[name]) > 1e-12

    def visible(self, visible):
        if self.weights is None:
            return None
        book = self._visible_book(visible)
        span = slice(book.last + 1, len(visible))
        _, _, held = hold_period(
            book.weights,
            visible.iloc[book.last + 1:],
            cash_rate=self._cash_arr[span],
            borrow_pct=self.borrow_pct,
            margin_interest_pct=self.margin_interest_pct,
            borrow_eligible=self.borrow_eligible,
            year_frac=self._year_frac[span],
            annual=self.annual,
        )
        return pd.Series(held, index=self.returns.columns)

    def _visible_book(self, visible):
        """Replay past trades only when a revision is still unknown across a rebalance."""
        if self.last < 0 or not visible.iloc[:self.last + 1].isna().any().any():
            return self
        if not (visible.iloc[:self.last + 1].isna() & self.returns.iloc[:self.last + 1].notna()).any().any():
            return self
        vis_funding = (
            self.funding_rates.reindex(index=visible.index, columns=visible.columns)
            if self.funding_rates is not None
            else None
        )
        book = PortfolioBook(
            visible,
            self.rates,
            self.initial,
            cash_rate=self._cash_arr[:len(visible)],
            borrow_pct=self.borrow_pct,
            margin_interest_pct=self.margin_interest_pct,
            borrow_eligible=self.borrow_eligible,
            funding_rates=vis_funding,
            annual=self.annual,
        )
        for pos, target, locked, settings, active in self.orders:
            book.trade(pos, target, locked, settings, active)
        return book

    def visible_returns(self, visible, active):
        """Use equal weights for warm-up, then the actual comparator with its own transaction costs."""
        history = visible[active].mean(axis=1)
        if self.weights is None:
            return history
        book = self._visible_book(visible)
        span = slice(self.last + 1, len(visible))
        _, recent, _ = hold_period(
            book.weights,
            visible.iloc[self.last + 1:],
            cash_rate=self._cash_arr[span],
            borrow_pct=self.borrow_pct,
            margin_interest_pct=self.margin_interest_pct,
            borrow_eligible=self.borrow_eligible,
            year_frac=self._year_frac[span],
            annual=self.annual,
        )
        values = book.gross[self.start:len(visible)].copy()
        values[self.last - self.start + 1:] = recent
        fees = book.cost[self.start:len(visible)]
        history.iloc[self.start:] = values - (1 + values) * fees
        return history

    def _settle(self, pos):
        if self.weights is None:
            return None
        span = slice(self.last + 1, pos + 1)
        self.opening[span], self.gross[span], held, self.borrow_cost[span], self.margin_interest[span] = hold_period(
            self.weights,
            self.returns.iloc[span],
            cash_rate=self._cash_arr[span],
            borrow_pct=self.borrow_pct,
            margin_interest_pct=self.margin_interest_pct,
            borrow_eligible=self.borrow_eligible,
            year_frac=self._year_frac[span],
            annual=self.annual,
            return_borrow=True,
            return_margin=True,
        )
        if self._funding_arr is not None:
            self.funding_pnl[span] = -np.sum(self.opening[span] * self._funding_arr[span], axis=1)
        if np.any(self.gross[span] <= -1):
            raise ValueError(t("The portfolio has exhausted its capital."))
        return pd.Series(held, index=self.returns.columns)

    def trade(self, pos, target, locked, settings, active):
        from .allocation_limits import EPS, _is_set, check_target

        previous = self._settle(pos)
        self.start = min(pos, self.start)
        weights = target.copy()
        if len(locked):
            # A locked position cannot be bought or sold to restore its decision-day share.
            locked_prev = (
                pd.Series(0.0, index=locked, dtype=float)
                if previous is None
                else previous.loc[locked]
            )
            weights.loc[locked] = locked_prev
            if not np.allclose(locked_prev.to_numpy(dtype=float), target.loc[locked].to_numpy(dtype=float), atol=1e-12, rtol=0.0):
                net_target = float(target.sum())
                required = net_target - float(locked_prev.sum())
                long_cap = float(settings["long_cap"]) / 100.0 if _is_set(settings.get("long_cap")) else 1.0
                short_cap = float(settings["short_cap"]) / 100.0 if _is_set(settings.get("short_cap")) else 0.0
                rem_long = long_cap - float(locked_prev.clip(lower=0.0).sum())
                rem_short = short_cap - float((-locked_prev).clip(lower=0.0).sum())
                if rem_long < -EPS or rem_short < -EPS:
                    raise ValueError(t("No feasible allocation with the locked positions."))
                rem_long = max(0.0, rem_long)
                rem_short = max(0.0, rem_short)
                active_list = list(active)
                n_act = len(active_list)
                if n_act == 0:
                    if abs(required) > EPS:
                        raise ValueError(t("No feasible allocation with the locked positions."))
                else:
                    t_vec = target.loc[active_list].to_numpy(dtype=float)
                    min_w = float(settings["min_weight"]) / 100.0 if _is_set(settings.get("min_weight")) else -rem_short
                    max_w = float(settings["max_weight"]) / 100.0 if _is_set(settings.get("max_weight")) else rem_long
                    lo_val = max(-rem_short, min_w)
                    hi_val = min(rem_long, max_w)
                    if lo_val > hi_val + EPS:
                        raise ValueError(t("No feasible allocation with the locked positions."))
                    lo_val = min(lo_val, hi_val)
                    groups = groups_of(settings)
                    group_cons: list[tuple[list[int], float | None, float | None]] = []
                    for row in settings.get("group_limits") or []:
                        grp = row["group"]
                        used_g = sum(float(locked_prev[a]) for a in locked if groups.get(a) == grp)
                        idx_g = [k for k, a in enumerate(active_list) if groups.get(a) == grp]
                        g_min = float(row["min"]) / 100.0 - used_g if _is_set(row.get("min")) else None
                        g_max = float(row["max"]) / 100.0 - used_g if _is_set(row.get("max")) else None
                        if not idx_g:
                            if (g_min is not None and g_min > EPS) or (g_max is not None and g_max < -EPS):
                                raise ValueError(t("No feasible allocation with the locked positions."))
                            continue
                        group_cons.append((idx_g, g_min, g_max))
                    if rem_short <= 1e-12 and not group_cons:
                        if required < -EPS or required > rem_long + EPS:
                            raise ValueError(t("No feasible allocation with the locked positions."))
                        proj = _project_box_simplex(
                            t_vec,
                            np.full(n_act, max(0.0, lo_val), dtype=float),
                            np.full(n_act, hi_val, dtype=float),
                            required,
                            EPS,
                        )
                        if proj is None:
                            raise ValueError(t("No feasible allocation with the locked positions."))
                        weights.loc[active_list] = proj
                    else:
                        proj = _project_constrained_active(
                            t_vec,
                            required=required,
                            rem_long=rem_long,
                            rem_short=rem_short,
                            lo_val=lo_val,
                            hi_val=hi_val,
                            group_cons=group_cons,
                        )
                        if proj is None:
                            raise ValueError(t("No feasible allocation with the locked positions."))
                        weights.loc[active_list] = proj
            check_target(weights, settings, active, None)
        change = weights if previous is None else weights - previous
        fee = trade_cost(weights, previous, self.rates)
        if fee >= 1:
            raise ValueError(t("Trading fees exceed portfolio capital."))
        self.cost[pos] = fee
        self.orders.append((pos, target, locked, settings, active))
        self.weights, self.last = weights, pos
        return {"weights": weights, "drifted": previous, "turnover": float(change.abs().sum() / 2),
                "buys": float(change.clip(lower=0).sum()), "sales": float(-change.clip(upper=0).sum()), "cost": fee}

    def finish(self):
        self._settle(len(self.returns) - 1)
        dates = self.returns.index[self.start:]
        gross = pd.Series(self.gross[self.start:], index=dates)
        fees = pd.Series(self.cost[self.start:], index=dates)
        borrow = pd.Series(self.borrow_cost[self.start:], index=dates)
        margin = pd.Series(self.margin_interest[self.start:], index=dates)
        funding = pd.Series(self.funding_pnl[self.start:], index=dates)
        return {
            "gross": gross,
            "costsSeries": fees,
            "borrowCost": borrow,
            "marginInterest": margin,
            "fundingPnl": funding,
            "daily": gross - (1 + gross) * fees,
            "held": pd.DataFrame(self.opening[self.start:], index=dates, columns=self.returns.columns),
        }


def _as_timestamps(index):
    """Turn a DatetimeIndex or int64 ms index into UTC Timestamps for calendar month-end detection."""
    if isinstance(index, pd.DatetimeIndex):
        return index
    return pd.to_datetime(index, unit="ms", utc=True)


def composite_benchmark_from_closes(closes, weights):
    """Unified composite benchmark on aligned close levels: calendar month-end close weight reset, intra-month natural drift, zero transaction cost.

    `closes`: DataFrame indexed by observation dates (DatetimeIndex or int64 ms), columns include all keys in `weights`.
    `weights`: {column: weight} (percent or fraction; normalized to sum to 1).
    Returns `(daily, opening)` indexed by `closes.index[1:]`:
    - `daily`: Series of benchmark returns (NaN before all constituents have a valid close).
    - `opening`: DataFrame of opening drifted weights for each day (columns = constituents, NaN before start).
    """
    if not weights or closes is None or len(closes) < 2:
        return None, None
    cols = list(weights)
    out_index = closes.index[1:]
    empty_daily = pd.Series(np.nan, index=out_index, dtype=float)
    empty_opening = pd.DataFrame(np.nan, index=out_index, columns=cols, dtype=float)
    if any(col not in closes.columns for col in cols):
        return empty_daily, empty_opening
    raw_w = np.array([float(weights[col]) for col in cols], dtype=float)
    total_w = float(raw_w.sum())
    if not np.isfinite(total_w) or abs(total_w) <= 1e-12:
        return empty_daily, empty_opening
    target = raw_w / total_w
    levels = closes[cols].astype(float)
    valid = levels.notna().all(axis=1).to_numpy()
    if not valid.any():
        return empty_daily, empty_opening
    start_pos = int(np.argmax(valid))
    if start_pos >= len(levels) - 1:
        return empty_daily, empty_opening
    prices = levels.iloc[start_pos:].ffill().to_numpy(dtype=float)
    ts = _as_timestamps(closes.index)
    n_days = len(closes)
    daily_vals = np.full(n_days - 1, np.nan, dtype=float)
    opening_vals = np.full((n_days - 1, len(cols)), np.nan, dtype=float)
    held = target.copy()
    for step in range(1, len(prices)):
        pos = start_pos + step
        prev_p = prices[step - 1]
        curr_p = prices[step]
        r = np.where(prev_p > 0.0, curr_p / prev_p - 1.0, 0.0)
        r = np.where(np.isfinite(r), r, 0.0)
        opening_vals[pos - 1] = held
        port_r = float(held @ r)
        daily_vals[pos - 1] = port_r
        if 1.0 + port_r != 0.0:
            held = held * (1.0 + r) / (1.0 + port_r)
        # Calendar month-end close reset (zero transaction cost): if the next observation is in a new calendar month, reset at this close.
        if pos == n_days - 1 or (ts[pos + 1].year, ts[pos + 1].month) != (ts[pos].year, ts[pos].month):
            held = target.copy()
    return pd.Series(daily_vals, index=out_index, dtype=float), pd.DataFrame(opening_vals, index=out_index, columns=cols, dtype=float)


def composite_benchmark(bars, weights, days, zones=None, fx_columns=None):
    """Unified composite benchmark from long-format frozen bars on the pool's `days` (close dates):
    converts non-base benchmark constituents using `fx_columns`, forward-fills closes across holidays, then runs
    `composite_benchmark_from_closes` (calendar month-end close reset, intra-month drift, zero cost).
    Does not fail when a constituent starts after `days[0]`; returns `(daily, opening)` with NaN before the common start.
    """
    if not weights:
        return None, None
    cols = list(weights)
    fx_needed = {rate["column"] for name, rate in (fx_columns or {}).items() if name in weights and rate and rate.get("column")}
    wanted = set(cols) | fx_needed
    ordered = bars[bars["column"].isin(list(wanted))].sort_values("label")
    if ordered.empty:
        out_index = days[1:]
        return pd.Series(np.nan, index=out_index, dtype=float), pd.DataFrame(np.nan, index=out_index, columns=cols, dtype=float)
    from .allocation_prices import adjusted_bar_close, session_dates

    session = session_dates(ordered, zones)
    col_str = ordered["column"].astype(str)
    adj_close = adjusted_bar_close(ordered)
    closes = adj_close.groupby([session, col_str]).last().unstack("column")
    levels = closes.reindex(closes.index.union(days)).ffill().reindex(days)
    for name in cols:
        rate = (fx_columns or {}).get(name)
        if rate and name in levels.columns:
            if rate["column"] not in levels:
                raise ValueError(f"Missing FX rate for {name}")
            factor = levels[rate["column"]]
            if (levels[name].notna() & (~np.isfinite(factor) | (factor <= 0))).any():
                raise ValueError(f"Missing FX rate for {name}")
            levels[name] = levels[name] * (1.0 / factor if rate.get("invert") else factor)
    return composite_benchmark_from_closes(levels, weights)
