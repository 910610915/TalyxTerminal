"""Sparse O(1)-amortized runtime cursor & read-only Strategy view (``ctx.fundamentals``)."""
from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Callable
from typing import Any

from .catalog import (
    DYNAMIC_DEPENDENCIES,
    DYNAMIC_VALUATION_METRICS,
    DYNAMIC_VALUATION_SET,
    RAW_FIN_FIELD_PREFIX,
    RAW_FIN_NAME_PREFIX,
    STANDARD_FINANCIAL_METRICS,
    STANDARD_STORED_METRICS,
    STANDARD_STORED_SET,
)
from .dataset import FundamentalsDataset, SymbolFundamentals
from .math import (
    EffectiveSharesSchedule,
    FactRow,
    PitFactSchedule,
    TrailingDivSchedule,
    compile_effective_shares_schedule,
    compile_pit_fact_schedule,
    compile_trailing_div_schedule,
    eval_dynamic_metric,
    lookup_pit_fact,
    trailing_split_adjusted_dividends,
)

_NAN = math.nan


class FundamentalsCursor:
    """Lightweight sparse O(1)-amortized PIT cursor for Strategy ``ctx.fundamentals``.

    Reuses the single compiled PIT schedules and ``eval_dynamic_metric`` from ``math.py`` so
    cursor, bar-view, and panel alignment share one mathematical definition.
    """

    __slots__ = (
        "_dataset",
        "_fact_schedules",
        "_shares_schedules",
        "_div_schedules",
        "_sym_cache",
        "_stale_hits",
    )

    def __init__(self, dataset: FundamentalsDataset | None) -> None:
        self._dataset = dataset
        self._fact_schedules: dict[tuple[str, str], PitFactSchedule] = {}
        self._shares_schedules: dict[str, EffectiveSharesSchedule] = {}
        self._div_schedules: dict[str, TrailingDivSchedule | None] = {}
        self._sym_cache: dict[str, SymbolFundamentals | None] = {}
        self._stale_hits: int = 0

    @property
    def dataset(self) -> FundamentalsDataset | None:
        return self._dataset

    @property
    def stale_decayed_count(self) -> int:
        return self._stale_hits

    def _resolve_sym(self, symbol: str) -> SymbolFundamentals | None:
        sym_rec = self._sym_cache.get(symbol)
        if sym_rec is not None or symbol in self._sym_cache:
            return sym_rec
        ds = self._dataset
        if ds is None:
            return None
        iid = ds.resolve_id(symbol)
        sym_rec = ds.by_id.get(iid) if iid is not None else None
        self._sym_cache[symbol] = sym_rec
        return sym_rec

    def _fact_schedule(
        self,
        iid: str,
        cache_key: str,
        rows: tuple[FactRow, ...],
        cadence: str,
    ) -> PitFactSchedule:
        key = (iid, cache_key)
        sched = self._fact_schedules.get(key)
        if sched is None:
            sched = compile_pit_fact_schedule(rows, cadence)
            self._fact_schedules[key] = sched
        return sched

    def _select_fact(
        self,
        iid: str,
        cache_key: str,
        rows: tuple[FactRow, ...],
        cadence: str,
        cutoff_ns: int,
        *,
        count_stale: bool = True,
    ) -> float:
        if not rows:
            return _NAN
        sched = self._fact_schedule(iid, cache_key, rows, cadence)
        val, is_stale_hit = lookup_pit_fact(sched, cutoff_ns)
        if is_stale_hit and count_stale:
            self._stale_hits += 1
        return val

    def _shares_schedule(self, sym_rec: SymbolFundamentals) -> EffectiveSharesSchedule:
        iid = sym_rec.instrument_id
        sched = self._shares_schedules.get(iid)
        if sched is None:
            sched = compile_effective_shares_schedule(
                sym_rec.shares,
                sym_rec.splits,
                tz_name=sym_rec.timezone,
                reporting_cadence=sym_rec.reporting_cadence,
            )
            self._shares_schedules[iid] = sched
        return sched

    def _effective_shares(self, sym_rec: SymbolFundamentals, cutoff_ns: int) -> float:
        sched = self._shares_schedule(sym_rec)
        if not sched.starts_ns:
            return _NAN
        pos = bisect_right(sched.starts_ns, cutoff_ns) - 1
        return sched.eff_shares[pos] if pos >= 0 else _NAN

    def _div_schedule(self, sym_rec: SymbolFundamentals) -> TrailingDivSchedule | None:
        iid = sym_rec.instrument_id
        if iid not in self._div_schedules:
            self._div_schedules[iid] = compile_trailing_div_schedule(
                sym_rec.dividends,
                sym_rec.splits,
                trade_currency=sym_rec.trade_currency,
                tz_name=sym_rec.timezone,
            )
        return self._div_schedules[iid]

    def _trailing_divs(self, sym_rec: SymbolFundamentals, cutoff_ns: int) -> tuple[float, bool]:
        sched = self._div_schedule(sym_rec)
        if sched is not None:
            if not sched.starts_ns:
                return _NAN, False
            pos = bisect_right(sched.starts_ns, cutoff_ns) - 1
            if pos < 0:
                return _NAN, False
            return sched.div_sums[pos], sched.has_actions[pos]
        ds = self._dataset
        assert ds is not None
        return trailing_split_adjusted_dividends(
            cutoff_ns,
            sym_rec.dividends,
            sym_rec.splits,
            trade_currency=sym_rec.trade_currency,
            fx_lookup=ds.fx_rate,
            tz_name=sym_rec.timezone,
        )

    def _dynamic_one(
        self,
        sym_rec: SymbolFundamentals,
        metric: str,
        cutoff_ns: int,
        raw_close: float,
        *,
        count_stale: bool = True,
    ) -> float:
        """Compute a single dynamic valuation metric using ``eval_dynamic_metric``."""
        if not (math.isfinite(raw_close) and raw_close > 0.0):
            return _NAN
        ds = self._dataset
        assert ds is not None

        div_sum = _NAN
        has_actions = False
        if metric == "dividend_yield":
            div_sum, has_actions = self._trailing_divs(sym_rec, cutoff_ns)
            if has_actions or sym_rec.adr_guard:
                return eval_dynamic_metric(
                    metric,
                    raw_close=raw_close,
                    eff_shares=_NAN,
                    fx_rep_to_trade=1.0,
                    div_sum=div_sum,
                    has_actions=has_actions,
                    adr_guard=sym_rec.adr_guard,
                )

        if sym_rec.adr_guard:
            return _NAN

        eff_sh = self._effective_shares(sym_rec, cutoff_ns)
        if not (math.isfinite(eff_sh) and eff_sh > 0.0):
            return _NAN
        if metric == "market_cap":
            return eval_dynamic_metric(metric, raw_close=raw_close, eff_shares=eff_sh, fx_rep_to_trade=1.0)

        fx = (
            1.0
            if sym_rec.reporting_currency == sym_rec.trade_currency
            else ds.fx_rate(sym_rec.reporting_currency, sym_rec.trade_currency, cutoff_ns)
        )
        deps: dict[str, float] = {}
        iid = sym_rec.instrument_id
        for dep in DYNAMIC_DEPENDENCIES.get(metric, ()):
            rows = sym_rec.facts_by_metric.get(dep)
            if rows:
                deps[dep] = self._select_fact(
                    iid, dep, rows, sym_rec.reporting_cadence, cutoff_ns, count_stale=count_stale
                )
        return eval_dynamic_metric(
            metric,
            raw_close=raw_close,
            eff_shares=eff_sh,
            fx_rep_to_trade=fx,
            dep_values=deps,
            div_sum=div_sum,
            has_actions=has_actions,
            adr_guard=sym_rec.adr_guard,
        )

    def get(self, symbol: str, metric: str, cutoff_ns: int, raw_close: float) -> float:
        sym_rec = self._resolve_sym(symbol)
        if sym_rec is None:
            return _NAN
        name = metric[1:] if metric.startswith("$") else metric
        if name in STANDARD_STORED_SET:
            rows = sym_rec.facts_by_metric.get(name)
            if not rows:
                return _NAN
            return self._select_fact(sym_rec.instrument_id, name, rows, sym_rec.reporting_cadence, cutoff_ns)
        if name in DYNAMIC_VALUATION_SET:
            return self._dynamic_one(sym_rec, name, cutoff_ns, raw_close)
        if name.startswith(RAW_FIN_NAME_PREFIX):
            return self.raw(symbol, name[len(RAW_FIN_NAME_PREFIX):], cutoff_ns)
        return _NAN

    def raw(self, symbol: str, alias: str, cutoff_ns: int) -> float:
        sym_rec = self._resolve_sym(symbol)
        if sym_rec is None:
            return _NAN
        key = alias
        if key.startswith(RAW_FIN_FIELD_PREFIX):
            key = key[len(RAW_FIN_FIELD_PREFIX):]
        elif key.startswith(RAW_FIN_NAME_PREFIX):
            key = key[len(RAW_FIN_NAME_PREFIX):]
        rows = sym_rec.raw_facts_by_alias.get(key)
        if not rows:
            return _NAN
        return self._select_fact(
            sym_rec.instrument_id,
            f"raw:{key}",
            rows,
            sym_rec.reporting_cadence,
            cutoff_ns,
            count_stale=False,
        )

    def snapshot(self, symbol: str, cutoff_ns: int, raw_close: float) -> dict[str, float]:
        out: dict[str, float] = {m: _NAN for m in STANDARD_FINANCIAL_METRICS}
        sym_rec = self._resolve_sym(symbol)
        if sym_rec is None:
            return out
        iid = sym_rec.instrument_id
        for m in STANDARD_STORED_METRICS:
            rows = sym_rec.facts_by_metric.get(m)
            if rows:
                out[m] = self._select_fact(iid, m, rows, sym_rec.reporting_cadence, cutoff_ns)
        for dm in DYNAMIC_VALUATION_METRICS:
            out[dm] = self._dynamic_one(sym_rec, dm, cutoff_ns, raw_close, count_stale=False)
        return out


class FundamentalsView:
    """Read-only strategy surface exposed on ``ctx.fundamentals``."""

    __slots__ = (
        "_cursor",
        "_cutoff_fn",
        "_close_fn",
        "_engine",
        "_eng_cache",
        "_sym_idx_map",
        "_raw_close_arr",
        "_known_times_arr",
        "_raw_close_lists",
        "_fast",
        "_bar_stale_hits",
        "_counted_stale_keys",
        "get",
    )

    def __init__(
        self,
        cursor: FundamentalsCursor,
        cutoff_fn: Callable[[], int] | None = None,
        close_fn: Callable[[str], float] | None = None,
        *,
        engine: Any = None,
    ) -> None:
        self._cursor = cursor
        self._cutoff_fn = cutoff_fn
        self._close_fn = close_fn
        self._engine = engine
        self._eng_cache = getattr(engine, "_cache", None) if engine is not None else None
        self._sym_idx_map: dict[str, int] = dict(engine.symbol_to_idx) if engine is not None else {}
        data = getattr(engine, "data", None) if engine is not None else None
        self._raw_close_arr = data.raw_close if data is not None else None
        kt = (
            (data.known_times_ns if data.known_times_ns is not None else data.close_times_ns)
            if data is not None
            else None
        )
        self._known_times_arr = kt
        self._raw_close_lists: dict[int, list[float]] = {}
        self._fast: dict[str, dict[str, list[float]]] = {}
        self._bar_stale_hits: int = 0
        self._counted_stale_keys: set[tuple[str, str]] = set()
        if self._eng_cache is not None and self._known_times_arr is not None:
            self.get = self._make_bar_getter()
        else:
            self.get = self._get_generic

    @property
    def stale_decayed_count(self) -> int:
        return self._bar_stale_hits + self._cursor.stale_decayed_count

    def _now_ns(self) -> int:
        ec = self._eng_cache
        if ec is not None:
            ns = ec.cached_ns
            if ns is not None:
                return ns
            bar = ec.cached_bar
            kt = self._known_times_arr
            if bar is not None and kt is not None:
                ns = int(kt.item(bar))
                ec.cached_ns = ns
                return ns
        if self._engine is not None:
            return int(self._engine.event_ns)
        return self._cutoff_fn() if self._cutoff_fn is not None else 0

    def _raw_close_col(self, s_idx: int) -> list[float] | None:
        col = self._raw_close_lists.get(s_idx)
        if col is not None:
            return col
        arr = self._raw_close_arr
        if arr is None:
            return None
        col = arr[:, s_idx].tolist()
        self._raw_close_lists[s_idx] = col
        return col

    def _raw_close(self, symbol: str) -> float:
        eng = self._engine
        if eng is not None:
            s_idx = self._sym_idx_map.get(symbol)
            if s_idx is None:
                return _NAN
            if self._raw_close_arr is not None:
                ec = self._eng_cache
                bar = ec.cached_vis if (ec is not None and ec.cached_vis is not None) else eng.visible_bar
                if bar >= 0:
                    col = self._raw_close_col(s_idx)
                    if col is not None:
                        return col[bar]
                return _NAN
            return float(eng.event_price(s_idx))
        return self._close_fn(symbol) if self._close_fn is not None else _NAN

    def _materialize_fact_col(
        self,
        iid: str,
        cache_key: str,
        rows: tuple[FactRow, ...],
        kt_arr: Any,
        cadence: str,
        *,
        count_stale: bool = True,
        as_array: bool = False,
    ) -> Any:
        import numpy as np

        n_bars = int(kt_arr.shape[0])
        out: Any = np.full(n_bars, np.nan, dtype=np.float64) if as_array else [_NAN] * n_bars
        sched = self._cursor._fact_schedule(iid, cache_key, rows, cadence)
        if not sched.starts_ns or n_bars == 0:
            return out

        starts_arr = np.asarray(sched.starts_ns, dtype=np.int64)
        stales_arr = np.asarray(sched.stale_ns, dtype=np.int64)
        seg_starts = kt_arr.searchsorted(starts_arr, side="left")
        stale_ends = kt_arr.searchsorted(stales_arr, side="right")
        vals = sched.vals
        n_seg = len(vals)
        stale_hits = 0
        for seg_i in range(n_seg):
            b0 = int(seg_starts[seg_i])
            if b0 >= n_bars:
                break
            b1 = int(seg_starts[seg_i + 1]) if (seg_i + 1) < n_seg else n_bars
            if b1 <= b0:
                continue
            bv = int(stale_ends[seg_i])
            if bv > b1:
                bv = b1
            val = vals[seg_i]
            if bv > b0 and math.isfinite(val):
                if as_array:
                    out[b0:bv] = val
                else:
                    out[b0:bv] = [val] * (bv - b0)
                stale_hits += b1 - bv
            else:
                stale_hits += b1 - b0

        if count_stale and stale_hits > 0:
            skey = (iid, cache_key)
            if skey not in self._counted_stale_keys:
                self._counted_stale_keys.add(skey)
                self._bar_stale_hits += stale_hits
        return out

    def _build_bar_column(self, symbol: str, metric: str) -> list[float]:
        """Lazily build one strictly causal ``list[float]`` of length ``n_bars`` for ``(symbol, metric)``."""
        kt_arr = self._known_times_arr
        assert kt_arr is not None
        n_bars = int(kt_arr.shape[0])
        if n_bars == 0:
            return []
        cur = self._cursor
        if cur._dataset is None:
            return [_NAN] * n_bars
        sym_rec = cur._resolve_sym(symbol)
        if sym_rec is None:
            return [_NAN] * n_bars

        name = metric[1:] if metric.startswith("$") else metric
        if name.startswith(RAW_FIN_NAME_PREFIX):
            alias = name[len(RAW_FIN_NAME_PREFIX):]
            rows = sym_rec.raw_facts_by_alias.get(alias)
            if not rows:
                return [_NAN] * n_bars
            return self._materialize_fact_col(
                sym_rec.instrument_id, f"raw:{alias}", rows, kt_arr, sym_rec.reporting_cadence, count_stale=False
            )

        if name in STANDARD_STORED_SET:
            rows = sym_rec.facts_by_metric.get(name)
            if not rows:
                return [_NAN] * n_bars
            return self._materialize_fact_col(
                sym_rec.instrument_id, name, rows, kt_arr, sym_rec.reporting_cadence, count_stale=True
            )

        if name not in DYNAMIC_VALUATION_SET:
            return [_NAN] * n_bars

        s_idx = self._sym_idx_map.get(symbol)
        if s_idx is None or self._raw_close_arr is None:
            return [_NAN] * n_bars

        # Vectorized evaluation reusing panel's exact numpy dynamic valuation kernel (zero list<->array roundtrips).
        from .panel import eval_symbol_dynamic_vector

        px_arr = self._raw_close_arr[:, s_idx]
        deps_needed = DYNAMIC_DEPENDENCIES.get(name, ())
        dep_vecs: dict[str, Any] = {}
        for dep in deps_needed:
            rows = sym_rec.facts_by_metric.get(dep)
            if rows:
                dep_vecs[dep] = self._materialize_fact_col(
                    sym_rec.instrument_id,
                    dep,
                    rows,
                    kt_arr,
                    sym_rec.reporting_cadence,
                    count_stale=True,
                    as_array=True,
                )
        vec = eval_symbol_dynamic_vector(
            cur._dataset,
            sym_rec,
            name,
            kt_arr,
            px_arr,
            dep_vecs,
            shares_sched=(cur._shares_schedule(sym_rec) if (name != "dividend_yield" or not sym_rec.dividends) else None),
            div_sched=(cur._div_schedule(sym_rec) if name == "dividend_yield" else None),
        )
        return vec.tolist()

    def _make_bar_getter(self) -> Callable[[str, str], float]:
        ec = self._eng_cache
        cols = self._fast
        assert ec is not None
        build_col = self._build_bar_column
        get_generic = self._get_generic
        nan = _NAN

        def _get_bar(symbol: str, metric: str) -> float:
            try:
                return cols[symbol][metric][ec.cached_vis]
            except (KeyError, TypeError):
                bar = ec.cached_vis
                if bar is None:
                    return get_generic(symbol, metric)
                col = build_col(symbol, metric)
                col.append(nan)
                sym_map = cols.get(symbol)
                if sym_map is None:
                    cols[symbol] = {metric: col}
                else:
                    sym_map[metric] = col
                return col[bar]

        return _get_bar

    def _get_generic(self, symbol: str, metric: str) -> float:
        """Return the point-in-time value for one of the 37 canonical metrics (tick / standalone mode)."""
        cur = self._cursor
        if cur._dataset is None:
            return _NAN
        cutoff_ns = self._now_ns()
        name = metric[1:] if metric.startswith("$") else metric
        if name in STANDARD_STORED_SET:
            sym_rec = cur._resolve_sym(symbol)
            if sym_rec is None:
                return _NAN
            rows = sym_rec.facts_by_metric.get(name)
            if not rows:
                return _NAN
            return cur._select_fact(sym_rec.instrument_id, name, rows, sym_rec.reporting_cadence, cutoff_ns)
        if name in DYNAMIC_VALUATION_SET:
            sym_rec = cur._resolve_sym(symbol)
            if sym_rec is None:
                return _NAN
            return cur._dynamic_one(sym_rec, name, cutoff_ns, self._raw_close(symbol))
        if name.startswith(RAW_FIN_NAME_PREFIX):
            return cur.raw(symbol, name[len(RAW_FIN_NAME_PREFIX):], cutoff_ns)
        return _NAN

    def raw(self, symbol: str, alias: str) -> float:
        """Return the point-in-time value for a declared ``rawFinancials`` alias (or ``math.nan``)."""
        if self._cursor._dataset is None:
            return _NAN
        return self._cursor.raw(symbol, alias, self._now_ns())

    def snapshot(self, symbol: str) -> dict[str, float]:
        """Return a dict mapping all 37 canonical fundamental metrics to their current PIT values."""
        if self._cursor._dataset is None:
            return {m: _NAN for m in STANDARD_FINANCIAL_METRICS}
        return self._cursor.snapshot(symbol, self._now_ns(), self._raw_close(symbol))
