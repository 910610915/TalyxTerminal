"""Shared constants, formatting, time/return helpers, Plotly relabelling, and atomic writer for strategy reports."""
from __future__ import annotations

import base64
import json
import math
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from .figures import num, reason_of
from .publish import safe

NS = 1_000_000
DAY_NS = 86_400_000_000_000
LOG_IN_WORK = 1000
BENCH_NONE = "No benchmark"
# Market stress periods a run is measured in when it covers them (UTC days, inclusive).
CRISES = {
    "stocks": (
        ("2018 Q4 sell-off", "2018-10-03", "2018-12-24"),
        ("COVID crash", "2020-02-19", "2020-03-23"),
        ("2022 rate hikes", "2022-01-03", "2022-10-12"),
        ("2023 regional banks", "2023-03-08", "2023-03-17"),
        ("Aug 2024 yen carry unwind", "2024-07-16", "2024-08-05"),
        ("2025 tariff shock", "2025-02-19", "2025-04-08"),
    ),
    "crypto": (
        ("COVID crash", "2020-03-08", "2020-03-13"),
        ("May 2021 crash", "2021-05-10", "2021-05-23"),
        ("LUNA collapse", "2022-05-05", "2022-05-18"),
        ("FTX collapse", "2022-11-06", "2022-11-21"),
        ("Aug 2024 unwind", "2024-08-01", "2024-08-05"),
        ("2025 tariff shock", "2025-01-21", "2025-04-08"),
        ("Oct 2025 deleveraging", "2025-10-06", "2025-11-21"),
    ),
}
ORDER_TYPES = {
    "MARKET": "Market",
    "LIMIT": "Limit",
    "STOP_MARKET": "Stop market",
    "STOP_LIMIT": "Stop limit",
    "MARKET_IF_TOUCHED": "Take profit",
    "LIMIT_IF_TOUCHED": "Take profit limit",
    "TRAILING_STOP_MARKET": "Trailing stop",
    "TRAILING_STOP_LIMIT": "Trailing stop limit",
    "MARKET_TO_LIMIT": "Market to limit",
}
REASONS = (
    ("INITIAL_MARGIN_EXCEEDS_FREE_BALANCE", "Not enough margin"),
    ("NOTIONAL_EXCEEDS_FREE_BALANCE", "Not enough balance"),
    ("exceeds free balance", "Not enough balance"),
)
STATUSES = {
    "FILLED": "Filled",
    "REJECTED": "Rejected",
    "CANCELED": "Canceled",
    "EXPIRED": "Expired",
    "PARTIALLY_FILLED": "Partly filled",
    "DENIED": "Rejected",
    "ACCEPTED": "Open",
    "INITIALIZED": "Open",
    "SUBMITTED": "Open",
    "TRIGGERED": "Triggered",
    "EMULATED": "Open",
    "RELEASED": "Open",
    "PENDING_UPDATE": "Open",
    "PENDING_CANCEL": "Open",
}
AT_END = "Unfilled at end"
# TALYX's own stop at each position's liquidation price, moved and replaced as the position changes: counted apart from the strategy's orders.
LIQUIDATION_STOP = "Liquidation stop"
ORDER_STATES = ("Filled", "Partly filled", "Rejected", "Canceled", "Expired", AT_END)

TRADE_COLUMNS = (
    "id",
    "instrument",
    "nativeInstrument",
    "side",
    "entry",
    "exit",
    "entryPrice",
    "exitPrice",
    "markPrice",
    "exitBy",
    "qty",
    "pnl",
    "nativeFunding",
    "ret",
    "fees",
    "spread",
    "impact",
    "funding",
    "mae",
    "mfe",
    "bars",
    "days",
)
EXTRA_COLUMNS = {
    "orders": ("id", "time", "filledAt", "instrument", "side", "type", "qty", "filled", "price", "status", "reason", "tags"),
    "fills": ("instrument", "time", "side", "price", "quantity"),
    "log": ("t", "instrument", "kind", "text"),
    "rebalances": ("at", "targets", "ranks", "values", "actual", "orders", "count", "unfilled", "skipped"),
    "decisions": ("t", "state", "reason"),
}


def order_status(status, at_end):
    """An order's state in the orders table: the engine's, except that one the run's end left unfilled (sent on its last bar, or still working
    when the data ran out) is "Unfilled at end", not refused by the venue or open."""
    shown = STATUSES.get(str(status).upper().replace(" ", "_"), str(status).title())
    return AT_END if at_end or shown in ("Open", "Triggered") else shown


def _is_liquidation_tag(tag):
    text = str(tag)
    return text == "exit:liquidation" or text.startswith("LIQUIDATION_")


def is_liquidation_stop(row):
    return any(_is_liquidation_tag(tag) for tag in row["tags"])


def order_counts(rows):
    """How many orders the orders table has in each state, the states it has only: TALYX's liquidation stops under their own name, every other
    order by its state. The one count of rejected orders (the Trades key number's and the Orders section's)."""
    counts = {}
    for row in rows:
        name = LIQUIDATION_STOP if is_liquidation_stop(row) else row["status"]
        counts[name] = counts.get(name, 0) + 1
    order = {name: at for at, name in enumerate((*ORDER_STATES, LIQUIDATION_STOP))}
    return dict(sorted(counts.items(), key=lambda item: order.get(item[0], len(order))))


def day_of_ns(values):
    """The UTC day a bar or an event belongs to: the day it ended in, where a bar that ends exactly at midnight ends the day before (so a 24/7 market's
    last hourly bar of Nov 6 is Nov 6's close, not Nov 7's)."""
    return pd.to_datetime(np.asarray(values, dtype="int64") - 1, unit="ns", utc=True).normalize()


def figures_in(value):
    """Every Plotly figure inside a section tree."""
    if isinstance(value, dict):
        if "data" in value and "layout" in value:
            yield value
            return
        for item in value.values():
            yield from figures_in(item)
    elif isinstance(value, list):
        for item in value:
            yield from figures_in(item)


def day(stamp_ms):
    """A date as the page writes it in a gap: "Jan 3" within one year, with the year when it is not this one's."""
    stamp = pd.Timestamp(stamp_ms, unit="ms", tz="UTC")
    return f"{stamp:%b} {stamp.day}, {stamp:%Y}"


def money(value):
    """A float from a Nautilus money value ("12.5 USDT", Money, a list of them summed), 0 for none."""
    if value is None or value is pd.NA or isinstance(value, float) and math.isnan(value):
        return 0.0
    if isinstance(value, (list, tuple)):
        return sum(money(item) for item in value)
    if hasattr(value, "as_double"):
        return float(value.as_double())
    text = str(value).strip()
    if text.startswith("["):
        return sum(money(part) for part in text.strip("[]").split(",") if part.strip())
    try:
        return float(text.split()[0]) if text else 0.0
    except ValueError:
        return 0.0


def clock_ns(value):
    """Native nanoseconds from an int, decimal text or a pandas timestamp; None for missing."""
    if value is None or value is pd.NaT or isinstance(value, float) and math.isnan(value):
        return None
    if isinstance(value, (int, np.integer)):
        return int(value) or None
    text = str(value)
    if text.isdigit():
        return int(text) or None
    try:
        return int(pd.Timestamp(value).value)
    except (TypeError, ValueError):
        return None


def ms(ns):
    return None if ns is None else int(ns) // NS


def day_ms(stamp):
    return int(pd.Timestamp(stamp).value // NS)


def series_points(series, digits=6):
    return [[day_ms(at), num(value, digits)] for at, value in series.items()]


def stat_of(statistic, returns, *extra):
    """A registered statistic's row values: {"value"}, or {"value": None, "why"} when it cannot be computed on these returns (left out,
    not zero, and the row says why)."""
    try:
        value = statistic.calculate_from_returns_with_benchmark(returns, *extra) if extra else statistic.calculate_from_returns(returns)
    except Exception as error:  # noqa: BLE001 - Nautilus raises what it likes; the row names it
        return {"value": None, "why": reason_of(error)}
    return {"value": num(value)}


def as_native(series):
    """{native ns: return} as Nautilus statistics take them."""
    return {int(pd.Timestamp(at).value): float(value) for at, value in series.items() if np.isfinite(value)}


def drawdown_of(equity):
    return equity / equity.cummax(skipna=False) - 1


def scored_stats(work):
    """The numbers a run is read by everywhere (Work, Results, the run list, the Agent): a held-out validation's are its held-out end's."""
    part = (work.get("heldOut") or {}).get("heldOut")
    return {key: value for key, value in part.items() if key not in ("beta", "from", "to")} if part else work["stats"]


def traded_value(fills):
    """The value bought and sold, in the price currency: |quantity × price| of every fill."""
    return float(sum(item["notional"] for item in fills))


def compounded_total(returns):
    return float(np.prod(1 + returns.to_numpy()) - 1) if len(returns) else 0.0


def _plain(value):
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, (np.integer, np.floating)):
        return value.item()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def label_native(fig, key, roles):
    """A Nautilus Plotly figure as plain JSON that says what each line is: colours, the template and the title go; `roles` is one
    (role, key) per trace in order (extra traces keep the last role)."""
    data = fig.to_plotly_json() if hasattr(fig, "to_plotly_json") else fig
    data = json.loads(json.dumps(data, default=_plain))
    traces = []
    for number, item in enumerate(data.get("data", [])):
        role, trace_key = roles[min(number, len(roles) - 1)]
        for drop in ("line", "marker", "fillcolor", "colorscale", "colorbar", "zmid", "reversescale", "showscale"):
            if drop in ("line", "marker") and isinstance(item.get(drop), dict):
                item[drop] = {name: value for name, value in item[drop].items() if "color" not in name}
                if not item[drop]:
                    item.pop(drop)
            elif drop not in ("line", "marker"):
                item.pop(drop, None)
        item["meta"] = {"role": role, "key": trace_key}
        traces.append(item)
    layout = {name: value for name, value in data.get("layout", {}).items() if name not in ("template", "title", "colorway", "paper_bgcolor", "plot_bgcolor", "font")}
    layout["meta"] = {"key": key}
    layout.setdefault("showlegend", False)
    layout["margin"] = {"l": 8, "r": 52, "t": 12, "b": 26}
    return {"data": traces, "layout": layout}


@contextmanager
def plain_templates():
    """Nautilus' tearsheet figures name Plotly's white and dark templates, which Plotly builds on first use (a third of a second) and copies
    into every figure, and `label_native` drops them again: while the tearsheet draws, the two names stand for empty templates."""
    import plotly.graph_objects as go
    import plotly.io as pio

    kept = {name: pio.templates._templates.get(name) for name in ("plotly_white", "plotly_dark")}
    for name in kept:
        pio.templates[name] = go.layout.Template()
    try:
        yield
    finally:
        pio.templates._templates.update(kept)


def native_bdata(fig):
    """Plotly 6 packs arrays as base64 `bdata`; the display reads plain lists. Decode them in place."""
    def walk(value):
        if isinstance(value, dict):
            if "bdata" in value and "dtype" in value:
                array = np.frombuffer(base64.b64decode(value["bdata"]), dtype=np.dtype(value["dtype"]))
                if "shape" in value:
                    array = array.reshape([int(part) for part in str(value["shape"]).split(",")])
                return [None if isinstance(item, float) and not math.isfinite(item) else item for item in array.tolist()] if array.ndim == 1 else [
                    [None if isinstance(cell, float) and not math.isfinite(cell) else cell for cell in row] for row in array.tolist()]
            return {key: walk(item) for key, item in value.items()}
        if isinstance(value, list):
            return [walk(item) for item in value]
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value

    return walk(fig)


def price_text(value):
    """A fill price as the log reads it: two decimals from 1 up, four significant digits below (518.48, 0.06123), not the fill's full float."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{number:,.2f}" if abs(number) >= 1 else f"{number:.4g}"


def quantity_text(value):
    """A quantity without a float's tail: 9 shares, not 9.0; a fraction keeps up to six significant digits."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{number:,.0f}" if number == int(number) else f"{number:.6g}"


def whole_bins(values, most=30):
    """Bins for whole counts (bars held): each a whole number of counts wide and centred on whole numbers where one count wide, with the axis
    ticked at whole numbers (it read 4.2, 4.4 between 4 and 5 bars)."""
    if not values:
        return np.linspace(0, 1, 2), {}
    low, high = int(min(values)), int(max(values))
    width = max(1, math.ceil((high - low + 1) / most))
    edges = low - 0.5 + width * np.arange(math.ceil((high - low + 1) / width) + 1)
    step = next(step for step in (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10_000, math.inf) if (high - low) / step <= 10)
    return edges, ({"tick0": 0, "dtick": step} if step != math.inf else {"tickformat": "d"})


def write_light(output, work, trades):
    """The light report's two files: the key numbers with the equity, and every trade."""
    write(output, work, None, trades)


def write(output, work, results, trades, extra=None):
    output.mkdir(parents=True, exist_ok=True)
    folder = output / "strategy"
    with TemporaryDirectory(dir=output) as temporary:
        staged = Path(temporary) / "strategy"
        staged.mkdir()
        trades_frame = pd.DataFrame(trades) if trades else pd.DataFrame(columns=TRADE_COLUMNS)
        trades_frame.to_parquet(staged / "trades.parquet", index=False)
        for name, rows in (extra or {}).items():
            frame = pd.DataFrame(rows) if rows else pd.DataFrame(columns=EXTRA_COLUMNS.get(name, ()))
            for column in frame.columns[frame.dtypes == object]:
                frame[column] = frame[column].map(lambda value: json.dumps(value) if isinstance(value, (list, dict)) else value)
            frame.to_parquet(staged / f"{name}.parquet", index=False)
        for name, value in (("results", results), ("work", work)):
            if value is not None:
                (staged / f"{name}.json").write_text(json.dumps(safe(value), ensure_ascii=False, allow_nan=False, separators=(",", ":")), encoding="utf-8")
        if not folder.exists():
            staged.rename(folder)
        else:
            # Re-collecting a report replaces closed files, with Work visible last.
            for path in sorted(staged.iterdir(), key=lambda path: path.name == "work.json"):
                path.replace(folder / path.name)
    return folder
