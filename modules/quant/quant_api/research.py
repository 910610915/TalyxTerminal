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
            names = [instruments[col].get("displaySymbol") or col if col in instruments else col for col in pivoted.columns]
            counts = Counter(names)
            shown = [name if counts[name] == 1 else col for name, col in zip(names, pivoted.columns, strict=True)]
            pivoted.attrs["instruments"] = {
                name: instruments[col]["instrumentId"]
                for name, col in zip(shown, pivoted.columns, strict=True)
                if col in instruments
            }
            pivoted.attrs["column_map"] = {
                name: col
                for name, col in zip(shown, pivoted.columns, strict=True)
            }
            pivoted.columns = pd.Index(shown, name="asset")
        return pivoted

    def _instruments_by_column(self, frame) -> dict[str, dict]:
        """Resolve each rendered column name (including readable collision fallbacks) to its instrument metadata."""
        instruments = [item for item in self.info.get("instruments", []) if isinstance(item, dict)]
        by_raw_col = {item["column"]: item for item in instruments if item.get("column")}
        by_iid = {item["instrumentId"]: item for item in instruments if item.get("instrumentId")}
        attrs = getattr(frame, "attrs", None)
        col_map = attrs.get("column_map") if isinstance(attrs, dict) else None
        iid_map = attrs.get("instruments") if isinstance(attrs, dict) else None
        resolved: dict[str, dict] = {}
        for col in frame.columns:
            raw_col = col_map.get(col) if isinstance(col_map, dict) else None
            if raw_col is not None and raw_col in by_raw_col:
                resolved[col] = by_raw_col[raw_col]
                continue
            iid = iid_map.get(col) if isinstance(iid_map, dict) else None
            if iid is not None and iid in by_iid:
                resolved[col] = by_iid[iid]
                continue
            if col in by_raw_col:
                resolved[col] = by_raw_col[col]
        return resolved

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
    def buy_volume(self):
        if "buy_volume" not in self._wide:
            if self.bars is not None and "buyVolume" in self.bars.columns:
                self._wide["buy_volume"] = self._pivot_raw("buyVolume")
            else:
                self._wide["buy_volume"] = self.raw_close * np.nan
        return self._wide["buy_volume"]

    @property
    def sell_volume(self):
        if "sell_volume" not in self._wide:
            if self.bars is not None and "sellVolume" in self.bars.columns:
                self._wide["sell_volume"] = self._pivot_raw("sellVolume")
            else:
                self._wide["sell_volume"] = self.raw_close * np.nan
        return self._wide["sell_volume"]

    @property
    def delta(self):
        if "delta" not in self._wide:
            if self.bars is not None and "delta" in self.bars.columns:
                self._wide["delta"] = self._pivot_raw("delta")
            elif self.bars is not None and "buyVolume" in self.bars.columns and "sellVolume" in self.bars.columns:
                self._wide["delta"] = self.buy_volume - self.sell_volume
            else:
                self._wide["delta"] = self.raw_close * np.nan
        return self._wide["delta"]

    @property
    def spread(self):
        if "spread" not in self._wide:
            if self.bars is not None and "spread" in self.bars.columns:
                self._wide["spread"] = self._pivot_raw("spread")
            else:
                self._wide["spread"] = self.raw_close * np.nan
        return self._wide["spread"]

    def extra(self, name: str):
        """Return a frozen auxiliary payload (e.g. open_interest, long_short_account_ratio, derived_value, margin)."""
        return self._extras.get(name)

    def _aligned_extras(self) -> dict[str, np.ndarray]:
        if "__aligned_extras__" in self._wide:
            return self._wide["__aligned_extras__"]
        ref = self.raw_close
        close_ms = self._close_times_ms(ref.index)
        if close_ms is None:
            close_ms = ref.index.as_unit("ns").asi8 // 1_000_000
        open_ms: np.ndarray | None = None
        bar_opens_ms: np.ndarray | None = None
        bar_closes_ms: np.ndarray | None = None
        if self.bars is not None:
            open_col = "openAt" if "openAt" in self.bars.columns else ("time" if "time" in self.bars.columns else None)
            if open_col is not None:
                bo_df = self._pivot_raw(open_col).reindex_like(ref)
                labels_ms = ref.index.as_unit("ns").asi8 // 1_000_000
                bo_arr = np.where(
                    bo_df.notna().to_numpy(),
                    np.nan_to_num(bo_df.to_numpy(dtype=np.float64), nan=0.0).astype(np.int64),
                    labels_ms[:, None],
                )
                bar_opens_ms = bo_arr
                open_ms = bo_arr.min(axis=1)
            if "closeAt" in self.bars.columns:
                bc_df = self._pivot_raw("closeAt").reindex_like(ref)
                bar_closes_ms = np.where(
                    bc_df.notna().to_numpy(),
                    np.nan_to_num(bc_df.to_numpy(dtype=np.float64), nan=0.0).astype(np.int64),
                    close_ms[:, None],
                )
        col_map = ref.attrs.get("column_map") if isinstance(getattr(ref, "attrs", None), dict) else None
        raw_cols = [col_map.get(c, c) if isinstance(col_map, dict) else c for c in ref.columns]
        eff_extras = dict(self._extras)
        if "__table__:liquidations" in self._extras:
            eff_extras["liquidations"] = self._extras["__table__:liquidations"]
        aligned = _signal_engine().align_extras_to_grid(
            eff_extras,
            close_times=close_ms,
            columns=raw_cols,
            info=self.info,
            open_times=open_ms,
            bar_opens=bar_opens_ms,
            bar_closes=bar_closes_ms,
            valid_mask=np.isfinite(ref.to_numpy(dtype=np.float64)),
        )
        self._wide["__aligned_extras__"] = aligned["fields"]
        return aligned["fields"]

    def _aligned_field_frame(self, key: str):
        import pandas as pd

        cache_key = f"extra_df:{key}"
        if cache_key in self._wide:
            return self._wide[cache_key]
        ref = self.raw_close
        fields = self._aligned_extras()
        arr = fields.get(key)
        if arr is None:
            arr = np.full(ref.shape, np.nan, dtype=np.float64)
        frame = pd.DataFrame(arr, index=ref.index, columns=ref.columns)
        frame.index.name, frame.columns.name = "date", "asset"
        self._wide[cache_key] = frame
        return frame

    def derived(self, provider: str, key: str):
        """Return causally aligned wide DataFrame for a frozen ``derived.<provider>.<key>`` series."""
        fields = self._aligned_extras()
        direct = f"derived.{provider}.{key}"
        if direct in fields:
            return self._aligned_field_frame(direct)
        alt = f"derived.{provider}:{key}"
        if alt in fields:
            return self._aligned_field_frame(alt)
        raw_derived = self._extras.get("derived_value")
        by_alias = raw_derived.get("byInstrument") if isinstance(raw_derived, dict) else None
        if isinstance(by_alias, dict):
            for alias, spec in by_alias.items():
                if isinstance(spec, dict) and spec.get("provider") == provider and spec.get("key") == key:
                    fk = f"derived.{alias}"
                    if fk in fields:
                        return self._aligned_field_frame(fk)
        return self._aligned_field_frame(direct)

    @property
    def funding_rate(self): return self._aligned_field_frame("funding_rate")
    @property
    def mark_open(self): return self._aligned_field_frame("mark_open")
    @property
    def mark_high(self): return self._aligned_field_frame("mark_high")
    @property
    def mark_low(self): return self._aligned_field_frame("mark_low")
    @property
    def mark_close(self): return self._aligned_field_frame("mark_close")
    @property
    def index_open(self): return self._aligned_field_frame("index_open")
    @property
    def index_high(self): return self._aligned_field_frame("index_high")
    @property
    def index_low(self): return self._aligned_field_frame("index_low")
    @property
    def index_close(self): return self._aligned_field_frame("index_close")
    @property
    def premium(self): return self._aligned_field_frame("premium")
    @property
    def premium_open(self): return self._aligned_field_frame("premium_open")
    @property
    def premium_high(self): return self._aligned_field_frame("premium_high")
    @property
    def premium_low(self): return self._aligned_field_frame("premium_low")
    @property
    def premium_close(self): return self._aligned_field_frame("premium_close")
    @property
    def open_interest(self): return self._aligned_field_frame("open_interest")
    @property
    def open_interest_value(self): return self._aligned_field_frame("open_interest_value")
    @property
    def taker_volume(self): return self._aligned_field_frame("taker_volume")
    @property
    def long_short_account_ratio(self): return self._aligned_field_frame("long_short_account_ratio")
    @property
    def long_account_ratio(self): return self._aligned_field_frame("long_account_ratio")
    @property
    def short_account_ratio(self): return self._aligned_field_frame("short_account_ratio")
    @property
    def top_trader_account_ratio(self): return self._aligned_field_frame("top_trader_account_ratio")
    @property
    def top_trader_long_account(self): return self._aligned_field_frame("top_trader_long_account")
    @property
    def top_trader_short_account(self): return self._aligned_field_frame("top_trader_short_account")
    @property
    def top_trader_position_ratio(self): return self._aligned_field_frame("top_trader_position_ratio")
    @property
    def top_trader_long_position(self): return self._aligned_field_frame("top_trader_long_position")
    @property
    def top_trader_short_position(self): return self._aligned_field_frame("top_trader_short_position")
    @property
    def liq_long(self): return self._aligned_field_frame("liq_long")
    @property
    def liq_short(self): return self._aligned_field_frame("liq_short")
    @property
    def liq_total(self): return self._aligned_field_frame("liq_total")
    @property
    def liq_net(self): return self._aligned_field_frame("liq_net")
    @property
    def liq_count(self): return self._aligned_field_frame("liq_count")
    @property
    def is_st(self): return self._aligned_field_frame("is_st")
    @property
    def margin_balance(self): return self._aligned_field_frame("margin_balance")
    @property
    def margin_buy(self): return self._aligned_field_frame("margin_buy")
    @property
    def margin_net_buy(self): return self._aligned_field_frame("margin_net_buy")
    @property
    def short_balance(self): return self._aligned_field_frame("short_balance")
    @property
    def margin_total(self): return self._aligned_field_frame("margin_total")

    @property
    def amount(self):
        if "amount" not in self._wide:
            t_val = self.turnover
            fallback = self.raw_close * self.raw_volume
            local_amount = t_val.where(t_val.notna() & (t_val > 0), fallback)
            self._wide["amount"] = local_amount * self._fx_frame()
        return self._wide["amount"]

    @property
    def vwap(self):
        """Real turnover-based VWAP in adjusted coordinates; strictly NaN when real turnover is absent, degenerate, or out of [low, high]."""
        if "vwap" not in self._wide:
            import pandas as pd

            raw_t = self.turnover
            cols = list(raw_t.columns)
            inst_by_col = self._instruments_by_column(raw_t)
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
        col_map = ref.attrs.get("column_map") if isinstance(getattr(ref, "attrs", None), dict) else None
        raw_cols = [col_map.get(c, c) if isinstance(col_map, dict) else c for c in ref.columns]
        parsed = _signal_engine().parse_industry_extra(
            found,
            ref.index,
            raw_cols,
            self.info,
            close_times=self._close_times_ms(ref.index),
        )
        if parsed is None:
            raise RuntimeError("These data settings have no industry extra loaded.")
        parsed.columns = ref.columns
        parsed.index.name, parsed.columns.name = "date", "asset"
        self._wide["industry"] = parsed
        return parsed

    @property
    def shares(self):
        if "shares" in self._wide:
            return self._wide["shares"]
        import pandas as pd

        found = self._extras.get("__table__:shares")
        if found is None:
            found = self._extras.get("shares")
        if found is None:
            raise RuntimeError("These data settings have no shares extra loaded.")
        if isinstance(found, pd.DataFrame) and "instrumentId" in found.columns and "shares" in found.columns:
            import pyarrow as pa

            found = pa.Table.from_pandas(found, preserve_index=False)
        ref = self.raw_close
        col_map = ref.attrs.get("column_map") if isinstance(getattr(ref, "attrs", None), dict) else None
        raw_cols = [col_map.get(c, c) if isinstance(col_map, dict) else c for c in ref.columns]
        arr = _signal_engine().parse_shares_extra(
            found,
            ref.index,
            raw_cols,
            self.info,
            close_times=self._close_times_ms(ref.index),
            ca_extra=self._extras.get("corporate_actions"),
        )
        if arr is None:
            raise RuntimeError("These data settings have no shares extra loaded.")
        df = pd.DataFrame(arr, index=ref.index, columns=ref.columns)
        df.index.name, df.columns.name = "date", "asset"
        self._wide["shares"] = df
        return df

    @property
    def fundamentals(self) -> dict:
        """Aligned PIT wide DataFrames for all 37 canonical metrics (+ declared raw aliases) when ``extras=['financials']``."""
        if "fundamentals" in self._wide:
            return self._wide["fundamentals"]
        import pandas as pd

        fin_tbl = self._extras.get("__table__:financials")
        if fin_tbl is None:
            fin_raw = self._extras.get("financials")
            if fin_raw is None:
                return {}
            if hasattr(fin_raw, "column_names") and hasattr(fin_raw, "to_pydict"):
                fin_tbl = fin_raw
            elif isinstance(fin_raw, pd.DataFrame):
                import pyarrow as pa

                fin_tbl = pa.Table.from_pandas(fin_raw, preserve_index=False)
            else:
                return {}

        if __package__ and "." in __package__:
            from ..native.fundamentals import align_fundamentals_panel, build_fundamentals_dataset
        else:
            from native.fundamentals import align_fundamentals_panel, build_fundamentals_dataset

        ref = self.raw_close
        close_ms = self._close_times_ms(ref.index)
        if close_ms is None:
            close_ms = ref.index.as_unit("ns").asi8 // 1_000_000
        if self.bars is not None and "closeAt" in self.bars.columns:
            bar_closes_df = self._pivot_raw("closeAt").reindex_like(ref)
            bar_closes_ms = np.where(
                bar_closes_df.notna().to_numpy(),
                np.nan_to_num(bar_closes_df.to_numpy(dtype=np.float64), nan=0.0).astype(np.int64),
                close_ms[:, None],
            )
        else:
            bar_closes_ms = np.broadcast_to(close_ms[:, None], ref.shape)

        shares_extra = self._extras.get("__table__:shares")
        if shares_extra is None:
            sh_raw = self._extras.get("shares")
            if isinstance(sh_raw, pd.DataFrame) and "instrumentId" in sh_raw.columns and "shares" in sh_raw.columns:
                import pyarrow as pa

                shares_extra = pa.Table.from_pandas(sh_raw, preserve_index=False)
            else:
                shares_extra = sh_raw

        ca_extra = self._extras.get("corporate_actions")
        fx_extra = self._extras.get("fx")
        ds = build_fundamentals_dataset(
            financials_table=fin_tbl,
            info=self.info,
            shares_extra=shares_extra,
            ca_extra=ca_extra if isinstance(ca_extra, dict) else None,
            fx_extra=fx_extra if isinstance(fx_extra, dict) else None,
        )
        col_map = ref.attrs.get("column_map") if isinstance(getattr(ref, "attrs", None), dict) else None
        raw_cols = [col_map.get(c, c) if isinstance(col_map, dict) else c for c in ref.columns]
        grids, _meta = align_fundamentals_panel(
            ds,
            columns=raw_cols,
            bar_closes_ms=bar_closes_ms,
            close_times_ms=close_ms,
            raw_close=ref.to_numpy(dtype=np.float64),
        )
        out: dict[str, pd.DataFrame] = {}
        for name, arr in grids.items():
            frame = pd.DataFrame(arr, index=ref.index, columns=ref.columns)
            frame.index.name, frame.columns.name = "date", "asset"
            out[name] = frame
        self._wide["fundamentals"] = out
        return out

    def _fx_frame(self):
        """Causal per-column FX multiplier converting instrument currency -> USD on multi-currency pools."""
        if "fx_mult" in self._wide:
            return self._wide["fx_mult"]
        import pandas as pd

        ref = self.raw_close
        fx_df = pd.DataFrame(1.0, index=ref.index, columns=ref.columns, dtype=float)
        if isinstance(getattr(ref, "attrs", None), dict) and "column_map" in ref.attrs:
            fx_df.attrs["column_map"] = dict(ref.attrs["column_map"])
        inst_by_col = self._instruments_by_column(ref)
        distinct_ccys = {
            str((inst_by_col.get(col) or {}).get("currency") or (inst_by_col.get(col) or {}).get("quote") or "").strip().upper()
            for col in ref.columns
        } - {""}
        fx_extra = self._extras.get("fx")
        if len(distinct_ccys) > 1 and fx_extra and isinstance(fx_extra, dict):
            by_inst = fx_extra.get("byInstrument") or fx_extra
            close_ms = self._close_times_ms(ref.index)
            if close_ms is None:
                close_ms = ref.index.as_unit("ns").asi8 // 1_000_000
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
                if leg is None and code in ("CNH", "CNY"):
                    leg = by_inst.get("FX:CNY_USD" if code == "CNH" else "FX:CNH_USD")
                if not leg or not leg.get("rows"):
                    fx_df[col] = np.nan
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
            fallback = self.amount.rolling(30, min_periods=10).mean()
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
        fitter = lambda window, previous, ctx=None: W.fit_custom(window, estimator, previous=previous, settings=settings, benchmark=ctx.benchmark_window if ctx is not None else None)  # noqa: E731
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
