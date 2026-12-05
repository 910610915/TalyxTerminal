"""Cross-currency FX pair resolution, USD 2-leg triangulation, rate loading, and auxiliary FX instrument builder."""
from __future__ import annotations

import math
from decimal import Decimal
from pathlib import Path

import numpy as np


def find_fx_pair(from_currency: str, to_currency: str, available_symbols: set[str] | dict[str, object]) -> tuple[str, bool] | None:
    """Find a direct (`FROMTO`) or inverse (`TOFROM`) conversion pair among same-server symbols.

    Returns `(symbol_name, invert)` where `invert=False` means multiply by pair price and `invert=True` means divide.
    Returns `None` if neither direct nor inverse exists.
    """
    src = (from_currency or "").strip().upper()
    dst = (to_currency or "").strip().upper()
    if not src or not dst or src == dst:
        return ("", False)
    direct = f"{src}{dst}"
    inverse = f"{dst}{src}"
    # Exact match first, then match symbols with common broker suffixes (e.g. EURUSD.m, EURUSDm)
    if direct in available_symbols:
        return (direct, False)
    if inverse in available_symbols:
        return (inverse, True)
    for sym in available_symbols:
        clean = sym.split(".")[0].upper()
        if clean == direct:
            return (sym, False)
    for sym in available_symbols:
        clean = sym.split(".")[0].upper()
        if clean == inverse:
            return (sym, True)
    return None


def fx_rate(from_currency: str, to_currency: str, rates: dict[str, float]) -> float:
    """Conversion factor multiplying an amount in `from_currency` to produce `to_currency`.

    `rates` maps pair symbols (e.g. `"EURUSD": 1.10`, `"USDJPY": 150.0`) to their current rate.
    Falls back to 2-leg triangulation through `USD` when no direct or inverse pair exists.
    Raises `ValueError` if no conversion pair is available.
    """
    src = (from_currency or "").strip().upper()
    dst = (to_currency or "").strip().upper()
    if not src or not dst or src == dst:
        return 1.0
    found = find_fx_pair(src, dst, rates)
    if found is not None:
        sym, invert = found
        px = float(rates[sym])
        if px <= 0 or not math.isfinite(px):
            raise ValueError(f"Invalid FX rate {px} for {sym} ({src} -> {dst})")
        return (1.0 / px) if invert else px
    if src != "USD" and dst != "USD":
        leg1 = find_fx_pair(src, "USD", rates)
        leg2 = find_fx_pair("USD", dst, rates)
        if leg1 is not None and leg2 is not None:
            p1, p2 = float(rates[leg1[0]]), float(rates[leg2[0]])
            if p1 > 0 and math.isfinite(p1) and p2 > 0 and math.isfinite(p2):
                r1 = (1.0 / p1) if leg1[1] else p1
                r2 = (1.0 / p2) if leg2[1] else p2
                return r1 * r2
    raise ValueError(f"Missing cross-currency conversion pair for {src} to {dst}")


def fx_convert(amount: float, from_currency: str, to_currency: str, rates: dict[str, float]) -> float:
    """Convert `amount` from `from_currency` to `to_currency` using same-server cross pairs."""
    if amount == 0.0:
        return 0.0
    return float(amount) * fx_rate(from_currency, to_currency, rates)


def parse_fx_pair_currencies(symbol: str, pairs_meta: list[dict] | None = None) -> tuple[str, str] | None:
    """Extract `(base_ccy, quote_ccy)` for an FX conversion symbol (e.g. `EURUSD`, `GBPUSD.m`, `EUR/USD`)."""
    if pairs_meta:
        for entry in pairs_meta:
            if entry.get("symbol") == symbol and entry.get("base") and entry.get("quote"):
                return str(entry["base"]).upper(), str(entry["quote"]).upper()
    clean = (symbol or "").strip().upper().split(".")[0]
    if "/" in clean:
        parts = clean.split("/", 1)
        if len(parts[0]) == 3 and len(parts[1]) == 3 and parts[0].isalpha() and parts[1].isalpha():
            return parts[0], parts[1]
    letters = "".join(ch for ch in clean if ch.isalpha())
    if len(letters) >= 6:
        base, quote = letters[:3], letters[3:6]
        if base != quote:
            return base, quote
    return None


def build_fx_instrument(base_ccy: str, quote_ccy: str, venue_name: str, *, symbol: str | None = None):
    """Build an auxiliary Nautilus `Cfd` instrument used solely to supply live FX exchange rates to `cache.get_xrate`."""
    from nautilus_trader.model import (
        AssetClass,
        Cfd,
        Currency,
        InstrumentId,
        Price,
        Quantity,
        Symbol,
    )

    b = base_ccy.strip().upper()
    q = quote_ccy.strip().upper()
    raw = (symbol or f"{b}{q}").strip()
    iid = InstrumentId.from_str(f"{b}{q}__FX.{venue_name}")
    return Cfd(
        instrument_id=iid,
        raw_symbol=Symbol(raw),
        asset_class=AssetClass.FX,
        quote_currency=Currency.from_str(q),
        base_currency=Currency.from_str(b),
        price_precision=5,
        size_precision=0,
        price_increment=Price.from_str("0.00001"),
        size_increment=Quantity.from_str("1"),
        lot_size=Quantity.from_str("100000"),
        min_quantity=Quantity.from_str("1"),
        max_quantity=Quantity.from_str("10000000"),
        margin_init=Decimal("0.01"),
        margin_maint=Decimal("0.01"),
        ts_event=0,
        ts_init=0,
    )


def load_fx_rates(raw_fx: dict | None) -> tuple[dict[str, tuple[np.ndarray, np.ndarray]], dict[str, float], list[dict]]:
    """Load FX rate time series, static fallback rates, and pair metadata from an invocation `fxRates` payload."""
    import pandas as pd

    fx_series: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    static_fx: dict[str, float] = {}
    pairs_meta: list[dict] = []
    if not isinstance(raw_fx, dict):
        return fx_series, static_fx, pairs_meta
    pairs_meta = list(raw_fx.get("pairs") or [])
    fx_path = raw_fx.get("path")
    if isinstance(fx_path, str) and Path(fx_path).is_file():
        fx_df = pd.read_parquet(fx_path)
        for sym, grp in fx_df.groupby("symbol", sort=False):
            grp = grp.sort_values("ts_ns", kind="stable")
            t_arr = grp["ts_ns"].astype("int64").to_numpy()
            r_arr = grp["rate"].astype(float).to_numpy()
            if len(t_arr):
                fx_series[str(sym)] = (t_arr, r_arr)
                if float(r_arr[0]) > 0:
                    static_fx[str(sym)] = float(r_arr[0])
    for bucket in (raw_fx.get("first") or {}, raw_fx.get("latest") or {}):
        if isinstance(bucket, dict):
            for k, v in bucket.items():
                if isinstance(v, (int, float)) and float(v) > 0:
                    static_fx.setdefault(str(k), float(v))
    for k, v in raw_fx.items():
        if k not in ("path", "first", "latest", "pairs") and isinstance(v, (int, float)) and float(v) > 0:
            static_fx[str(k)] = float(v)
    return fx_series, static_fx, pairs_meta
