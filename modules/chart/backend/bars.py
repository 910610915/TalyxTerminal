"""Market's bar columns in Chart's wire units, and the price format of a series."""
from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation

FIELDS = ("time", "closeTime", "open", "high", "low", "close", "volume")
ORDERFLOW_FIELDS = ("buyVolume", "sellVolume", "delta")
ALL_FIELDS = (*FIELDS, *ORDERFLOW_FIELDS)


def _opt_float(value) -> float | None:
    if value is None:
        return None
    val = float(value)
    return val if val == val else None


def _opt_column(market: dict, name: str, count: int) -> list[float | None]:
    raw = market.get(name)
    if raw is None:
        return [None] * count
    return [_opt_float(value) for value in raw]


def columns(market: dict) -> dict:
    """Market BarColumns (ns and decimal strings) as millisecond integers and floats."""
    times = [int(value) // 1_000_000 for value in market["time"]]
    count = len(times)
    raw_buy = market.get("buyVolume")
    raw_sell = market.get("sellVolume")
    raw_delta = market.get("delta")
    buy_vol = [None] * count if raw_buy is None else [_opt_float(value) for value in raw_buy]
    sell_vol = [None] * count if raw_sell is None else [_opt_float(value) for value in raw_sell]
    if raw_delta is not None:
        delta = [_opt_float(value) for value in raw_delta]
    elif raw_buy is None or raw_sell is None:
        delta = [None] * count
    else:
        delta = [
            None if (b is None or s is None) else b - s
            for b, s in zip(buy_vol, sell_vol, strict=True)
        ]
    return {
        "time": times,
        "closeTime": [int(value) // 1_000_000 for value in market["closeTime"]],
        **{name: [float(value) for value in market[name]] for name in ("open", "high", "low", "close")},
        "volume": [_opt_float(value) for value in market["volume"]],
        "buyVolume": buy_vol,
        "sellVolume": sell_vol,
        "delta": delta,
    }


def row(market: dict) -> dict:
    """One Market bar row (a session ``update``) in wire units."""
    raw_buy = market.get("buyVolume")
    raw_sell = market.get("sellVolume")
    raw_delta = market.get("delta")
    buy_vol = None if raw_buy is None else _opt_float(raw_buy)
    sell_vol = None if raw_sell is None else _opt_float(raw_sell)
    delta = (None if (buy_vol is None or sell_vol is None) else buy_vol - sell_vol) if raw_delta is None else _opt_float(raw_delta)
    raw_vol = market.get("volume")
    return {
        "time": int(market["time"]) // 1_000_000,
        "closeTime": int(market["closeTime"]) // 1_000_000,
        "open": float(market["open"]),
        "high": float(market["high"]),
        "low": float(market["low"]),
        "close": float(market["close"]),
        "volume": None if raw_vol is None else _opt_float(raw_vol),
        "buyVolume": buy_vol,
        "sellVolume": sell_vol,
        "delta": delta,
    }


def decimals(value: str | float | int, *, sanitize: bool = False) -> int:
    """Decimal places in a decimal string or number, handling scientific notation (e.g. ``1e-05``).

    When ``sanitize`` is True, finite non-zero values are normalized through 12 significant digits
    first so IEEE-754 float64 tail noise (``513.8389999999999`` -> ``513.839``) does not inflate
    precision while small-price crypto (``0.0000001234`` -> 10 decimals) stays intact.
    """
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return 0
    if not dec.is_finite():
        return 0
    if dec == 0:
        return 0
    if sanitize:
        f = float(dec)
        norm = Decimal(f"{f:.12g}").normalize() if (f != 0.0 and math.isfinite(f)) else dec.normalize()
    else:
        norm = dec.normalize()
    exp = norm.as_tuple().exponent
    return -exp if isinstance(exp, int) and exp < 0 else 0


def price_format(increment: str | float | None, prices: list[str | float]) -> dict:
    """Market's price increment when it has one (adjusted prices too); otherwise the most
    decimals the data shows."""
    if increment is not None:
        places = decimals(increment)
        return {"precision": places, "minMove": float(increment)}
    places = max((decimals(value, sanitize=True) for value in prices), default=2)
    return {"precision": places, "minMove": 10 ** -places}
