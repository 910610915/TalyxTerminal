"""Alert title and message placeholder substitution (TradingView-compatible syntax).

Supported placeholders (rendered on both alert name/title and message body):
  - General: ``{{ticker}}``, ``{{exchange}}``, ``{{interval}}``, ``{{time}}``, ``{{timenow}}``
  - Bar OHLCV: ``{{open}}``, ``{{high}}``, ``{{low}}``, ``{{close}}``, ``{{volume}}``
  - Currency: ``{{syminfo.currency}}``, ``{{syminfo.basecurrency}}``
  - Indicator plots: ``{{plot("Title")}}``, ``{{plot_0}}``, ``{{plot_1}}``, ...

Known placeholders with no available value (including ``{{plot(...)}}`` on price-only alerts)
render as the empty string ``""``. Unrecognized ``{{...}}`` tokens are kept verbatim.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from talyx_sdk.i18n import t

_PLACEHOLDER_RE = re.compile(r"\{\{([^{}]+)\}\}")
_PLOT_INDEX_RE = re.compile(r"^plot_(\d+)$")
_PLOT_DOUBLE_QUOTED_RE = re.compile(r'^plot\(\s*"((?:[^"\\]|\\.)*)"\s*\)$')
_PLOT_SINGLE_QUOTED_RE = re.compile(r"^plot\(\s*'((?:[^'\\]|\\.)*)'\s*\)$")
_UNESCAPE_RE = re.compile(r"\\(.)")


@dataclass(frozen=True, slots=True)
class PlotValue:
    """One indicator plot output value at the alert's triggering observation."""

    id: str
    title: str
    value: float | None
    precision: int | None = None
    format: str | None = None
    overlay: bool = False


@dataclass(frozen=True, slots=True)
class PlaceholderContext:
    """All data available when rendering placeholders for one alert firing."""

    instrument: dict[str, Any]
    interval: str
    bar_time: int
    fired_at: int
    bar: dict[str, Any] | None
    price_precision: int = 2
    plots: tuple[PlotValue, ...] = ()


_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)


def format_utc_iso(ms: int | None) -> str:
    """Format an epoch-millisecond timestamp as UTC ISO-8601 (``YYYY-MM-DDTHH:MM:SSZ``)."""
    if ms is None:
        return ""
    return (_EPOCH_UTC + timedelta(milliseconds=ms)).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_exchange(instrument: dict[str, Any]) -> str:
    """Exchange display name: prefer ``venueName``, else ``venueId`` (MT5 displays broker server name)."""
    venue_name = instrument.get("venueName")
    if isinstance(venue_name, str) and venue_name.strip():
        text = venue_name.strip()
    else:
        venue_id = instrument.get("venueId")
        if not isinstance(venue_id, str):
            return ""
        text = venue_id.strip()
    if text.lower().startswith("mt5:"):
        return text[4:].strip()
    return text


def format_fixed(value: float | int | None, precision: int) -> str:
    """Format a finite number to ``precision`` decimal places without float tail artifacts."""
    if value is None or isinstance(value, bool):
        return ""
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(numeric):
        return ""
    places = max(0, int(precision))
    try:
        dec = Decimal(str(numeric))
        quant = Decimal(1) if places == 0 else Decimal(10) ** -places
        rounded = dec.quantize(quant, rounding=ROUND_HALF_UP)
        if rounded == 0:
            rounded = Decimal(0).quantize(quant)
        return format(rounded, "f")
    except (InvalidOperation, ValueError):
        return f"{numeric:.{places}f}"


def format_clean_number(value: float | int | None) -> str:
    """Format a finite number cleanly without scientific notation, trailing ``.0``, or float tails."""
    if value is None or isinstance(value, bool):
        return ""
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(numeric):
        return ""
    if numeric == 0.0:
        return "0"
    try:
        if numeric.is_integer() and abs(numeric) < 1e16:
            return str(int(numeric))
        text = format(Decimal(f"{numeric:.12g}"), "f")
    except (InvalidOperation, ValueError):
        return str(numeric)
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _format_plot(plot: PlotValue, price_precision: int) -> str:
    if plot.value is None or isinstance(plot.value, bool):
        return ""
    if plot.precision is not None:
        return format_fixed(plot.value, plot.precision)
    if plot.format == "price" or plot.overlay:
        return format_fixed(plot.value, price_precision)
    return format_clean_number(plot.value)


def _match_plot_title(token: str) -> str | None:
    match = _PLOT_DOUBLE_QUOTED_RE.match(token) or _PLOT_SINGLE_QUOTED_RE.match(token)
    if match is None:
        return None
    return _UNESCAPE_RE.sub(r"\1", match.group(1))


def _lookup_plot_by_title(plots: tuple[PlotValue, ...], title: str) -> PlotValue | None:
    if not title or not title.strip():
        return None
    for plot in plots:
        if plot.title == title:
            return plot
    for plot in plots:
        if plot.id == title:
            return plot
    for plot in plots:
        if plot.title and t(plot.title) == title:
            return plot
    return None


def has_ticker_placeholder(template: str | None) -> bool:
    """Whether ``template`` explicitly references ``{{ticker}}``."""
    return bool(template) and "{{ticker}}" in template


def render_template(template: str, ctx: PlaceholderContext) -> str:
    """Substitute all known ``{{...}}`` placeholders in ``template`` using ``ctx``."""
    if not template or "{{" not in template:
        return template

    instrument = ctx.instrument
    bar = ctx.bar
    ticker = str(instrument.get("displaySymbol") or instrument.get("symbol") or "")
    exchange = resolve_exchange(instrument)
    currency = str(instrument.get("quote") or instrument.get("currency") or "")
    base_currency = str(instrument.get("base") or "")

    static_values: dict[str, str] = {
        "ticker": ticker,
        "exchange": exchange,
        "interval": ctx.interval or "",
        "time": format_utc_iso(ctx.bar_time),
        "timenow": format_utc_iso(ctx.fired_at),
        "open": format_fixed(bar.get("open"), ctx.price_precision) if bar else "",
        "high": format_fixed(bar.get("high"), ctx.price_precision) if bar else "",
        "low": format_fixed(bar.get("low"), ctx.price_precision) if bar else "",
        "close": format_fixed(bar.get("close"), ctx.price_precision) if bar else "",
        "volume": format_clean_number(bar.get("volume")) if bar else "",
        "syminfo.currency": currency,
        "syminfo.basecurrency": base_currency,
    }

    def replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token in static_values:
            return static_values[token]
        idx_match = _PLOT_INDEX_RE.match(token)
        if idx_match is not None:
            index = int(idx_match.group(1))
            if 0 <= index < len(ctx.plots):
                return _format_plot(ctx.plots[index], ctx.price_precision)
            return ""
        plot_title = _match_plot_title(token)
        if plot_title is not None:
            found = _lookup_plot_by_title(ctx.plots, plot_title)
            return _format_plot(found, ctx.price_precision) if found is not None else ""
        return match.group(0)

    return _PLACEHOLDER_RE.sub(replace, template)
