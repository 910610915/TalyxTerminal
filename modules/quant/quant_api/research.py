"""Research & parameter declaration submodule for ``talyx_quant`` (Wave 2 B2b).

Provides:
- Static AST-readable parameter declarations (``param``, ``choice``, ``pick``, ``table``)
- ``ResearchData`` (raw OHLCV, real ``turnover``, exact ``mp``/``mv`` multipliers, and real
  ``$vwap`` via ``formula.compute_real_vwap`` without fake ``(H+L+C)/3`` fallback)
- Pure-vectorized 47-operator ``ops`` namespace and ``alpha158`` (157 cols)
- ``allocate`` helper supporting free function ``weights(returns_window, prev_weights, ctx=None)``
"""
from __future__ import annotations

from collections import Counter
from contextvars import ContextVar
from typing import TYPE_CHECKING

import numpy as np

if __package__ and "." in __package__:
    from ..native.formula import compute_real_vwap, ops
else:
    from native.formula import compute_real_vwap, ops

if TYPE_CHECKING:
    from ..native.signal_engine.alpha158 import ALPHA158_NAMES

_overrides_var: ContextVar[dict | None] = ContextVar("talyx_quant_param_overrides", default=None)
_used_var: ContextVar[dict | None] = ContextVar("talyx_quant_param_used", default=None)


def _bind_parameters(overrides: dict | None) -> None:
    """Bind panel parameter overrides for a single run invocation (thread- & task-isolated via ContextVar)."""
    _overrides_var.set(dict(overrides or {}))
    _used_var.set({})


def _record_used(name: str, value) -> None:
    used = _used_var.get()
    if used is None:
        used = {}
        _used_var.set(used)
    used[name] = value


def used_parameters() -> dict:
    """Return a copy of parameter values recorded in the current ContextVar scope."""
    return dict(_used_var.get() or {})


def param(name, default, *, min=None, max=None, step=None, label=None, help=None, group=None, show_if=None, unit=None):
    """Declare a tunable scalar parameter with literal default and bounds."""
    if type(default) not in (int, float, bool, str):
        raise TypeError(f"Parameter {name!r} needs a number, bool or string literal default")
    overrides = _overrides_var.get() or {}
    value = overrides.get(name, default)
    if type(default) is bool:
        if type(value) is not bool:
            raise TypeError(f"Parameter {name!r} needs true or false")
    elif type(default) is str:
        if type(value) is not str:
            raise TypeError(f"Parameter {name!r} needs text")
    else:
        if type(value) is bool or not isinstance(value, (int, float)):
            raise TypeError(f"Parameter {name!r} needs a number")
        value = float(value) if type(default) is float else int(value)
        if value != overrides.get(name, default):
            raise ValueError(f"Parameter {name!r} needs a whole number")
        if min is not None and value < min or max is not None and value > max:
            raise ValueError(f"Parameter {name!r} must be between {min} and {max}")
    _record_used(name, value)
    return value


def choice(name, default, options, *, label=None, help=None, group=None, show_if=None):
    """Declare a fixed-option parameter."""
    values = [item[0] if isinstance(item, (list, tuple)) else item for item in options]
    overrides = _overrides_var.get() or {}
    value = overrides.get(name, default)
    if value not in values:
        raise ValueError(f"Setting {name!r} must be one of {', '.join(map(str, values))}")
    _record_used(name, value)
    return value


def pick(name, default=None, *, kinds=("signal",), multiple=False, label=None, help=None, group=None, show_if=None):
    """Declare a snapshot library pick (version-pinned only; single-track across all lines)."""
    overrides = _overrides_var.get() or {}
    value = overrides.get(name, default if default is not None else ([] if multiple else None))
    if multiple and not isinstance(value, list) or not multiple and value is not None and not isinstance(value, dict):
        raise TypeError(f"Setting {name!r} needs {'a list of picks' if multiple else 'one pick'}")
    _record_used(name, value)
    return value


def table(name, default, *, columns=None, label=None, help=None, group=None, show_if=None):
    """Declare a small fixed-column table parameter."""
    overrides = _overrides_var.get() or {}
    value = overrides.get(name, default)
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise TypeError(f"Setting {name!r} needs a list of rows")
    copied = [dict(row) for row in value]
    _record_used(name, copied)
    return copied


def _signal_engine():
    """Load the tabular signal stack only for methods that use it."""
    if __package__ and "." in __package__:
        from ..native import signal_engine
    else:
        from native import signal_engine
    return signal_engine


def __getattr__(name: str):
    if name == "ALPHA158_NAMES":
        return _signal_engine().ALPHA158_NAMES
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class ResearchData:
    """Frozen bar panel with raw OHLCV, exact adjustment multipliers (``mp``/``mv``), and real ``turnover``/``vwap``."""

    readable = False

    def __init__(self, bars, info: dict, extras: dict | None = None, *, adjustment: str = "split_dividend"):
        self.bars = bars
        self.info = info
        self.adjustment = adjustment
        self._wide: dict = {}
        self._extras = dict(extras or {})
        self._library: dict = {}

    @staticmethod
    def _named(frame):
        frame.index.name, frame.columns.name = "date", "asset"
        return frame

    def _pivot_raw(self, column: str):
        import pandas as pd

        if self.bars is None or column not in self.bars.columns:
            raise RuntimeError(f"Frozen bars do not contain column {column!r}.")
        pivoted = self.bars.pivot(index="label", columns="column", values=column).sort_index()
        if "isMember" in self.bars.columns:
            member = self.bars.pivot(index="label", columns="column", values="isMember").reindex_like(pivoted)
            pivoted = pivoted.where(member.astype("boolean").fillna(False).astype(bool))
        pivoted.index = pd.DatetimeIndex(pd.to_datetime(pivoted.index, unit="ms", utc=True), name="date")
        pivoted.columns.name = "asset"
        if self.readable:
            instruments = {item["column"]: item for item in self.info.get("instruments", [])}
            names = [instruments[col]["displaySymbol"] if col in instruments else col for col in pivoted.columns]
            counts = Counter(names)
            shown = [name if counts[name] == 1 else col for name, col in zip(names, pivoted.columns, strict=True)]
            pivoted.attrs["instruments"] = {
                name: instruments[col]["instrumentId"]
                for name, col in zip(shown, pivoted.columns, strict=True)
                if col in instruments
            }
            pivoted.columns = pd.Index(shown, name="asset")
        return pivoted

    def _multiplier_price(self):
        if "mp" in self._wide:
            return self._wide["mp"]
        if self.bars is not None and "mp" in self.bars.columns:
            mp = self._pivot_raw("mp")
        else:
            raw_c = self._pivot_raw("close")
            mp = raw_c * 0.0 + 1.0
        self._wide["mp"] = mp
        return mp

    def _multiplier_volume(self):
        if "mv" in self._wide:
            return self._wide["mv"]
        if self.bars is not None and "mv" in self.bars.columns:
            mv = self._pivot_raw("mv")
        else:
            raw_v = self._pivot_raw("volume")
            mv = raw_v * 0.0 + 1.0
        self._wide["mv"] = mv
        return mv

    def _price_field(self, field: str):
        key = f"adj:{self.adjustment}:{field}"
        if key not in self._wide:
            raw = self._pivot_raw(field)
            if self.adjustment == "raw":
                self._wide[key] = raw
            elif self.adjustment == "split":
                mv = self._multiplier_volume()
                anchor = mv.ffill().iloc[-1].replace(0.0, np.nan).fillna(1.0)
                self._wide[key] = raw * (mv / anchor)
            else:
                mp = self._multiplier_price()
                anchor = mp.ffill().iloc[-1].replace(0.0, np.nan).fillna(1.0)
                self._wide[key] = raw * (mp / anchor)
        return self._wide[key]

    @property
    def raw_open(self): return self._pivot_raw("open")
    @property
    def raw_high(self): return self._pivot_raw("high")
    @property
    def raw_low(self): return self._pivot_raw("low")
    @property
    def raw_close(self): return self._pivot_raw("close")
    @property
    def raw_volume(self): return self._pivot_raw("volume")

    @property
    def open(self): return self._price_field("open")
    @property
    def high(self): return self._price_field("high")
    @property
    def low(self): return self._price_field("low")
    @property
    def close(self): return self._price_field("close")

    @property
    def volume(self):
        key = f"adj:{self.adjustment}:volume"
        if key not in self._wide:
            raw = self._pivot_raw("volume")
            if self.adjustment == "raw":
                self._wide[key] = raw
            else:
                mv = self._multiplier_volume()
                anchor = mv.ffill().iloc[-1].replace(0.0, np.nan).fillna(1.0)
                self._wide[key] = raw / (mv / anchor)
        return self._wide[key]

    @property
    def turnover(self):
        if "turnover" not in self._wide:
            if self.bars is not None and "turnover" in self.bars.columns:
                self._wide["turnover"] = self._pivot_raw("turnover")
            else:
                self._wide["turnover"] = self.raw_close * np.nan
        return self._wide["turnover"]

    @property
    def amount(self):
        if "amount" not in self._wide:
            t_val = self.turnover
            fallback = self.raw_close * self.raw_volume
            self._wide["amount"] = t_val.where(t_val.notna() & (t_val > 0), fallback)
        return self._wide["amount"]

    @property
    def vwap(self):
        """Real turnover-based VWAP in adjusted coordinates; strictly NaN when real turnover is absent, degenerate, or out of [low, high]."""
        if "vwap" not in self._wide:
            import pandas as pd

            raw_t = self.turnover
            cols = list(raw_t.columns)
            inst_by_col = {
                (item.get("displaySymbol") if self.readable else item.get("column")) or item.get("column"): item
                for item in self.info.get("instruments", [])
            }
            sources = [str((inst_by_col.get(c) or {}).get("source") or "") for c in cols]
            venues = [str((inst_by_col.get(c) or {}).get("venueId") or "") for c in cols]
            aclasses = [str((inst_by_col.get(c) or {}).get("assetClass") or "") for c in cols]
            arr = compute_real_vwap(
                raw_t.to_numpy(dtype=np.float64),
                self.raw_volume.to_numpy(dtype=np.float64),
                self.raw_close.to_numpy(dtype=np.float64),
                self.raw_low.to_numpy(dtype=np.float64),
                self.raw_high.to_numpy(dtype=np.float64),
                self.close.to_numpy(dtype=np.float64),
                source_names=sources,
                venue_ids=venues,
                asset_classes=aclasses,
            )
            self._wide["vwap"] = pd.DataFrame(arr, index=raw_t.index, columns=raw_t.columns)
        return self._wide["vwap"]

    def _close_times_ms(self, dates) -> np.ndarray | None:
        if self.bars is not None and ("closeAt" in self.bars.columns or "knownAt" in self.bars.columns):
            col_name = "closeAt" if "closeAt" in self.bars.columns else "knownAt"
            labels = dates.as_unit("ns").asi8 // 1_000_000
            at = self.bars.groupby("label")[col_name].max().reindex(labels)
            if at.notna().all():
                return at.to_numpy(dtype=np.int64)
        return None

    @property
    def industry(self):
        if "industry" in self._wide:
            return self._wide["industry"]
        found = self._extras.get("industry")
        if found is None:
            raise RuntimeError("These data settings have no industry extra loaded.")
        ref = self.raw_close
        parsed = _signal_engine().parse_industry_extra(
            found,
            ref.index,
            list(ref.columns),
            self.info,
            close_times=self._close_times_ms(ref.index),
        )
        if parsed is None:
            raise RuntimeError("These data settings have no industry extra loaded.")
        parsed.index.name, parsed.columns.name = "date", "asset"
        self._wide["industry"] = parsed
        return parsed

    @property
    def shares(self):
        if "shares" in self._wide:
            return self._wide["shares"]
        import pandas as pd

        found = self._extras.get("shares")
        if found is None:
            raise RuntimeError("These data settings have no shares extra loaded.")
        ref = self.raw_close
        arr = _signal_engine().parse_shares_extra(
            found,
            ref.index,
            list(ref.columns),
            self.info,
            close_times=self._close_times_ms(ref.index),
        )
        if arr is None:
            raise RuntimeError("These data settings have no shares extra loaded.")
        df = pd.DataFrame(arr, index=ref.index, columns=ref.columns)
        df.index.name, df.columns.name = "date", "asset"
        self._wide["shares"] = df
        return df

    def _fx_frame(self):
        """Causal per-column FX multiplier converting instrument currency -> USD when fx extra is present."""
        if "fx_mult" in self._wide:
            return self._wide["fx_mult"]
        import pandas as pd

        ref = self.raw_close
        fx_df = pd.DataFrame(1.0, index=ref.index, columns=ref.columns, dtype=float)
        fx_extra = self._extras.get("fx")
        if fx_extra and isinstance(fx_extra, dict):
            by_inst = fx_extra.get("byInstrument") or fx_extra
            close_ms = self._close_times_ms(ref.index)
            if close_ms is None:
                close_ms = ref.index.as_unit("ns").asi8 // 1_000_000
            inst_by_col = {
                (item.get("displaySymbol") if self.readable else item.get("column")) or item.get("column"): item
                for item in self.info.get("instruments", [])
            }
            if __package__ and "." in __package__:
                from ..native.market_facts import released_indices
            else:
                from native.market_facts import released_indices
            for col in ref.columns:
                inst = inst_by_col.get(col) or {}
                code = str(inst.get("currency") or inst.get("quote") or "USD").strip().upper()
                if code in ("", "USD", "USDT", "USDC", "BUSD"):
                    continue
                leg = by_inst.get(f"FX:{code}_USD")
                if not leg or not leg.get("rows"):
                    continue
                rows = leg["rows"]
                pos = released_indices([r["knownAt"] for r in rows], close_ms)
                quote = np.asarray([r["close"] for r in rows], dtype=float)[np.maximum(pos, 0)]
                mult = np.where(pos < 0, np.nan, (1.0 / quote) if leg.get("invert") else quote)
                fx_df[col] = mult
        self._wide["fx_mult"] = fx_df
        return fx_df

    @property
    def size(self):
        if "size" not in self._wide:
            fx = self._fx_frame()
            fallback = (self.amount * fx).rolling(30, min_periods=10).mean()
            if self._extras.get("shares") is not None:
                try:
                    shares_df = self.shares
                except RuntimeError:
                    shares_df = None
                if shares_df is not None:
                    mcap = self.raw_close * shares_df.reindex_like(self.raw_close) * fx
                    self._wide["size"] = mcap.where(mcap.notna(), fallback)
                else:
                    self._wide["size"] = fallback
            else:
                self._wide["size"] = fallback
        return self._wide["size"]

    @property
    def timeframe(self): return self.info["timeframe"]
    @property
    def annualization(self): return self.info["annualization"]
    @property
    def instruments(self): return self.info.get("instruments", [])


def alpha158(data: ResearchData, *, only: list[str] | None = None) -> dict:
    """Compute the 157-column Alpha158 feature set as DataFrames on ``ResearchData``."""
    import pandas as pd

    o = data.open
    raw = _signal_engine().compute_alpha158(
        o.to_numpy(dtype=np.float64),
        data.high.to_numpy(dtype=np.float64),
        data.low.to_numpy(dtype=np.float64),
        data.close.to_numpy(dtype=np.float64),
        data.volume.to_numpy(dtype=np.float64),
        only=only,
    )
    return {name: pd.DataFrame(arr, index=o.index, columns=o.columns) for name, arr in raw.items()}


def allocate(settings: dict, returns=None, *, weights_fn=None, estimator=None, benchmark=None, risk_free=None):
    """Run an allocation backtest using standard settings, a free ``weights(returns_window, prev_weights, ctx=None)`` function, or a skfolio estimator."""
    if __package__ and "." in __package__:
        from ..native import allocation_work as W
    else:
        from native import allocation_work as W

    if returns is None:
        raise ValueError("Pass a returns DataFrame to allocate(settings, returns=...).")
    if weights_fn is not None and estimator is not None:
        raise ValueError("Choose either a weights function or a custom estimator.")
    if risk_free is None:
        basis = settings.get("risk_free", "zero")
        if basis == "tbill":
            raise ValueError("Provide the risk-free series for these returns.")
        rate = float(settings.get("risk_free_pct", 4)) if basis == "fixed" else 0.
        risk_free = rate / 100 / float(settings.get("annualization", 252))
    if settings.get("benchmark") and benchmark is None:
        raise ValueError("Pass the selected benchmark as a daily return series.")
    fitter = None
    if weights_fn is not None:
        fitter = lambda window, previous, ctx=None: W.fit_free_function(window, weights_fn, previous=previous, ctx=ctx, settings=settings)  # noqa: E731
    elif estimator is not None:
        fitter = lambda window, previous, ctx=None: W.fit_custom(window, estimator, previous=previous, settings=settings, benchmark=ctx.benchmark_window)  # noqa: E731
    align = settings.get("align")
    freq = align if align in ("weekly", "monthly") else "daily"
    return W.backtest(returns, settings, benchmark=benchmark, fitter=fitter, risk_free=risk_free, cov_freq=freq)


__all__ = [
    "ALPHA158_NAMES",
    "ResearchData",
    "_bind_parameters",
    "allocate",
    "alpha158",
    "choice",
    "compute_real_vwap",
    "ops",
    "param",
    "pick",
    "table",
]
