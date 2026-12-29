"""Alerts: what they watch, when they fire, and telling the user.

An alert watches one series, or every member of a watchlist on one timeframe, while its
workspace is open. Every watched series is one hub feed shared with charts; each (alert,
member) has a ``Rule`` fed with observations: the feed's bars for price and value operands,
or the indicator instances' rows when the alert uses indicators (they follow the bars).
State lives in memory and is written when it changes; a fire is written ("this bar fired")
before the notification goes out, so a restart never repeats it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from bisect import bisect_left, bisect_right
from collections.abc import Callable

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.identity import normalize_timeframe, series_id

from .alert_drawings import ALERT_TOOLS, CHANNEL_TOOLS, furthest, geometry, prices
from .alert_health import compute_outdated_map, diagnose_source, validate_latest_indicators
from .alert_placeholders import (
    PlaceholderContext,
    PlotValue,
    has_ticker_placeholder,
    render_template,
)
from .alert_rules import CHANNEL_OPS, MOVING_OPS, Rule, Values
from .alert_sound import DEFAULT_DURATION, DEFAULT_SOUND_ID, DEFAULT_VOLUME, SoundPlayer
from .charts import Charts
from .derived_native import is_derived_indicator
from .document import BRICK_TYPES
from .feeds import Feed, Hub
from .orderflow import supports_footprint_timeframe
from .pine.indicators import ALERT_CONDITION, Indicators, Pins
from .store import Store
from .timemap import TimeMap
from .watchlists import MAX_CHART_WATCHLIST_MEMBERS, Watchlists, member_count
from .wire import MAX_WINDOW

LOG = logging.getLogger(__name__)
KEEP_FIRED_MS = 90 * 24 * 3_600_000
MAX_INDICATOR_MEMBERS = 50
OP_WORDS = {"crossing": "Crossing", "crossing_up": "Crossing Up", "crossing_down": "Crossing Down",
            "greater": "Greater Than", "less": "Less Than", "entering_channel": "Entering Channel",
            "exiting_channel": "Exiting Channel", "inside_channel": "Inside Channel",
            "outside_channel": "Outside Channel", "moving_up": "Moving Up", "moving_down": "Moving Down",
            "moving_up_percent": "Moving Up %", "moving_down_percent": "Moving Down %", "triggered": "Triggered"}


def now_ms() -> int:
    return int(time.time() * 1000)


def tap_key(operand: dict) -> str:
    return json.dumps([operand["definition"], operand.get("params", {})], sort_keys=True)


def drawing_key(operand: dict) -> str:
    return f"{operand['chartId']}/{operand['drawingId']}"


def operands(condition: dict) -> list[dict]:
    return [condition[side] for side in ("left", "right", "right2") if condition.get(side)]


def price(bar: dict, field: str) -> float | None:
    if field == "hl2":
        return (bar["high"] + bar["low"]) / 2
    if field == "hlc3":
        return (bar["high"] + bar["low"] + bar["close"]) / 3
    if field == "ohlc4":
        return (bar["open"] + bar["high"] + bar["low"] + bar["close"]) / 4
    return bar[field]


def normalize_timeframe_in_spec(spec: dict) -> dict:
    """Normalize timeframe (e.g. ``1M`` -> ``1mo``) on the alert target before semantic checks."""
    target = spec["target"]
    if target["kind"] == "series":
        raw_tf = target["series"].get("timeframe")
        if not raw_tf:
            raise ContractError("invalid_input", t("The alert target needs a timeframe"))
        try:
            tf = normalize_timeframe(raw_tf)
        except ValueError as error:
            raise ContractError("invalid_input", str(error)) from None
        return {**spec, "target": {**target, "series": {**target["series"], "timeframe": tf}}}
    try:
        tf = normalize_timeframe(target["timeframe"])
    except ValueError as error:
        raise ContractError("invalid_input", str(error)) from None
    return {**spec, "target": {**target, "timeframe": tf}}


def recompute_series_id(spec: dict) -> dict:
    """Recompute canonical ``seriesId`` on series targets while preserving all series modifiers."""
    target = spec["target"]
    if target["kind"] != "series":
        return spec
    series = dict(target["series"])
    try:
        series["seriesId"] = series_id(series)
    except (KeyError, ValueError) as error:
        raise ContractError("invalid_input", str(error)) from None
    return {**spec, "target": {**target, "series": series}}


async def check_spec(spec: dict, watchlists: Watchlists, workspace: str) -> None:
    """What the wire model cannot say about a spec."""
    for condition in spec["conditions"]:
        op, kinds = condition["op"], [item["kind"] for item in operands(condition)]
        if (op == "triggered") != (kinds == ["alertcondition"]):
            raise ContractError("invalid_input", t("Triggered takes an alertcondition and nothing else; an alertcondition goes with Triggered"))
        if "drawing" in kinds and spec["target"]["kind"] == "watchlist":
            raise ContractError("invalid_input", t("A drawing belongs to one symbol; watchlist alerts use price and indicator conditions"))
        if op in MOVING_OPS:
            if condition["left"]["kind"] == "drawing":
                raise ContractError("invalid_input", t("{value} is not supported on a drawing", value=OP_WORDS[op]))
            if condition.get("amount") is None or condition.get("bars") is None or condition.get("right"):
                raise ContractError("invalid_input", t("{value} takes one operand, an amount and bars", value=OP_WORDS[op]))
        elif op in CHANNEL_OPS:
            channel = (condition.get("right") or {}).get("kind") == "drawing" and not condition.get("right2")
            if not (channel or condition.get("right") and condition.get("right2")):
                raise ContractError("invalid_input", t("{value} takes a channel drawing or the two bounds", value=OP_WORDS[op]))
        elif op != "triggered" and not condition.get("right"):
            raise ContractError("invalid_input", t("{value} takes two operands", value=OP_WORDS[op]))
        for operand in operands(condition):
            if operand["kind"] == "alertcondition" and is_derived_indicator(operand.get("definition")):
                raise ContractError("invalid_input", t("External data indicators do not define alert conditions"))
            if (
                operand["kind"] == "indicator"
                and is_derived_indicator(operand.get("definition"))
                and operand.get("output") != "value"
            ):
                raise ContractError(
                    "invalid_input",
                    t("Indicator {name} does not produce output '{output}'",
                      name=operand["definition"]["id"], output=operand.get("output")),
                )
    target = spec["target"]
    uses_footprint = any(
        (operand.get("definition") or {}).get("source") == "builtin"
        and (operand.get("definition") or {}).get("id") == "footprint"
        for condition in spec["conditions"]
        for operand in operands(condition)
    )
    if uses_footprint:
        tf = target["series"].get("timeframe") if target["kind"] == "series" else target.get("timeframe")
        if not supports_footprint_timeframe(tf):
            raise ContractError("invalid_input", t("Footprint alerts support intraday and daily timeframes only"))
    if target["kind"] == "series":
        if target["series"].get("adjustmentAnchor") == "earliest":
            raise ContractError("invalid_input", t("Back-adjusted prices change with corporate actions; price and indicator alerts are not offered on them"))
    else:
        listed = await watchlists.fetch(workspace, target["watchlistId"])
        count = member_count(listed)
        if count > MAX_CHART_WATCHLIST_MEMBERS:
            raise ContractError(
                "invalid_input",
                t("Chart supports watchlists up to {limit} symbols; this watchlist has {count}",
                  limit=MAX_CHART_WATCHLIST_MEMBERS, count=count),
            )
        uses_indicators = any(
            operand["kind"] in ("indicator", "alertcondition")
            for condition in spec["conditions"]
            for operand in operands(condition)
        )
        if uses_indicators and count > MAX_INDICATOR_MEMBERS:
            raise ContractError(
                "invalid_input",
                t("An alert with indicator conditions watches at most {MAX_INDICATOR_MEMBERS} symbols; this watchlist has {value}",
                  MAX_INDICATOR_MEMBERS=MAX_INDICATOR_MEMBERS, value=count),
            )


def operand_name(operand: dict | None) -> str:
    if operand is None:
        return ""
    if operand["kind"] == "value":
        return f"{operand['value']:g}"
    if operand["kind"] == "price":
        return operand["field"].capitalize()
    if operand["kind"] == "drawing":
        return "Drawing"
    if operand["kind"] == "alertcondition":
        return operand["condition"]
    if is_derived_indicator(operand.get("definition")):
        label = (operand.get("params") or {}).get("label")
        return str(label) if isinstance(label, str) and label else operand["definition"]["id"]
    return f"{operand['definition']['id']} {operand['output']}"


def default_message(spec: dict, symbol: str) -> str:
    name = operand_name
    parts = []
    for condition in spec["conditions"]:
        words = [name(condition["left"]), OP_WORDS[condition["op"]], name(condition.get("right")),
                 name(condition.get("right2"))]
        if condition["op"] in MOVING_OPS:
            words += [f"{condition['amount']:g}", f"in {condition['bars']} bars"]
        parts.append(" ".join(word for word in words if word))
    return f"{symbol}: " + ", ".join(parts)


class Tap:
    """An indicator instance's rows as an alert reads them: closed rows and the forming one."""

    def __init__(self, watching: Watching, operand: dict):
        self.watching, self.operand = watching, operand
        self.times: list[int] = []
        self.values: dict[str, list] = {}
        self.forming: tuple[int, dict] | None = None
        self.forming_seq: int | None = None
        self.forming_by_seq: dict[int, tuple[int, dict]] = {}
        self.instance = None
        self.definition = None  # the pinned code it runs
        self.ready = False
        self.restarting = False
        self.overlay = False
        self.meta_ids: set[str] | None = None
        self.plot_meta: list[dict] = []

    def _take_meta(self, message: dict) -> None:
        if "overlay" in message:
            self.overlay = bool(message["overlay"])
        if "meta" not in message:
            return
        meta = message["meta"]
        self.meta_ids = {item["id"] for item in meta if isinstance(item, dict) and "id" in item}
        self.plot_meta = [
            dict(item) for item in meta
            if isinstance(item, dict) and item.get("kind") == "plot" and "id" in item
        ]

    def __call__(self, message: dict) -> None:
        op = message["op"]
        if op == "error":
            self.ready = False
            code = message.get("code") or "unavailable"
            if code == "worker_restarted":
                self.restarting = True
                self.watching.alerts.source_changed_for(self.watching.alert_id)
                return
            self.restarting = False
            self.watching.on_indicator_error(
                code,
                message.get("message") or t("Indicator failed"),
                message.get("line"),
            )
            return
        if op == "replace":
            self.times = list(message["time"])
            self.values = {key: list(value) for key, value in message["values"].items()}
            self._take_meta(message)
            self.forming, self.forming_seq, self.ready, self.restarting = None, None, True, False
            self.forming_by_seq.clear()
            self.watching.rebase()
            self.watching.alerts.source_changed_for(self.watching.alert_id)
            return
        if not self.ready:
            return
        self._take_meta(message)
        if op == "update":
            entry = (message["time"][0], {key: value[0] for key, value in message["values"].items()})
            self.forming = entry
            self.forming_seq = message.get("seq")
            if self.forming_seq is not None:
                self.forming_by_seq[self.forming_seq] = entry
                if len(self.forming_by_seq) > 16:
                    del self.forming_by_seq[next(iter(self.forming_by_seq))]
            self.watching.observe(entry[0], False, seq=self.forming_seq)
            return
        incoming_times = message["time"]
        incoming_values = message["values"]
        prev_last_time = self.times[-1] if self.times else None
        all_keys = self.values.keys() | incoming_values.keys()
        new_closed_times: list[int] = []
        revised_historical = False
        for pos, bar_time in enumerate(incoming_times):
            if not self.times or bar_time > self.times[-1]:
                prev_len = len(self.times)
                self.times.append(bar_time)
                for key in all_keys:
                    col = self.values.setdefault(key, [None] * prev_len)
                    vals = incoming_values.get(key)
                    col.append(vals[pos] if vals is not None and pos < len(vals) else None)
                if prev_last_time is None or bar_time > prev_last_time:
                    new_closed_times.append(bar_time)
                continue
            revised_historical = True
            idx = bisect_left(self.times, bar_time)
            if idx < len(self.times) and self.times[idx] == bar_time:
                for key in all_keys:
                    col = self.values.setdefault(key, [None] * len(self.times))
                    vals = incoming_values.get(key)
                    col[idx] = vals[pos] if vals is not None and pos < len(vals) else None
            else:
                prev_len = len(self.times)
                self.times.insert(idx, bar_time)
                for key in all_keys:
                    col = self.values.setdefault(key, [None] * prev_len)
                    vals = incoming_values.get(key)
                    col.insert(idx, vals[pos] if vals is not None and pos < len(vals) else None)
        drop = len(self.times) - MAX_WINDOW
        if drop > 0:
            del self.times[:drop]
            for col in self.values.values():
                del col[:drop]
        if revised_historical:
            refresher = getattr(self.watching, "refresh_history_after_backfill", None)
            if refresher is not None:
                refresher(up_to_time=prev_last_time)
        if new_closed_times:
            self.forming, self.forming_seq = None, None
            self.forming_by_seq.clear()
            for bar_time in new_closed_times:
                self.watching.observe(bar_time, True)

    def seqs_for(self, bar_time: int) -> set[int]:
        """All forming sequences this tap has buffered for ``bar_time``."""
        seqs = {seq for seq, (ts, _vals) in self.forming_by_seq.items() if ts == bar_time}
        if self.forming is not None and self.forming[0] == bar_time and self.forming_seq is not None:
            seqs.add(self.forming_seq)
        return seqs

    def value(self, output: str, bar_time: int, closed: bool, seq: int | None = None) -> float | None | bool:
        """The output at this bar; False when this instance has no row aligned to ``(bar_time, seq)`` yet."""
        if closed:
            index = bisect_left(self.times, bar_time)
            if index >= len(self.times) or self.times[index] != bar_time:
                return False
            column = self.values.get(output)
            return column[index] if column is not None and index < len(column) else None
        if seq is not None:
            buffered = self.forming_by_seq.get(seq)
            if buffered is not None:
                return buffered[1].get(output) if buffered[0] == bar_time else False
            if self.forming_seq is not None:
                if self.forming_seq != seq or self.forming is None or self.forming[0] != bar_time:
                    return False
                return self.forming[1].get(output)
        if self.forming is None or self.forming[0] != bar_time:
            return False
        return self.forming[1].get(output)

    def plot_values(self, bar_time: int, closed: bool, seq: int | None = None) -> list[PlotValue]:
        """Ordered indicator plot values at ``(bar_time, closed, seq)`` for alert placeholders."""
        items = self.plot_meta
        if not items:
            keys = list(self.values.keys())
            if not keys and self.forming is not None:
                keys = list(self.forming[1].keys())
            items = [{"id": key, "title": key} for key in keys if not key.startswith(ALERT_CONDITION)]
        result: list[PlotValue] = []
        for item in items:
            plot_id = item["id"]
            raw = self.value(plot_id, bar_time, closed, seq)
            val = None if (raw is False or raw is None or isinstance(raw, bool)) else raw
            raw_prec = item.get("precision")
            precision = int(raw_prec) if isinstance(raw_prec, int) and not isinstance(raw_prec, bool) else None
            fmt = item.get("format") if isinstance(item.get("format"), str) else None
            raw_title = item.get("title")
            title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else plot_id.strip()
            plot_overlay = bool(item.get("overlay") or item.get("force_overlay") or self.overlay)
            result.append(PlotValue(id=plot_id, title=title, value=val, precision=precision, format=fmt, overlay=plot_overlay))
        return result


class Watching:
    """One alert on one series (a watchlist alert has one per member)."""

    def __init__(self, alerts: Alerts, alert: dict, member: dict, watch: SeriesWatch, fired_bar: int | None,
                 fired_at: int | None, shapes: dict[str, dict]):
        self.alerts, self.alert_id, self.member, self.watch = alerts, alert["id"], member, watch
        self.shapes = shapes  # the alert's copies of its drawings, by "chartId/drawingId"
        self.conditions = alert["conditions"]
        self.rule = Rule([{key: item.get(key) for key in ("op", "amount", "bars")} for item in self.conditions],
                         alert["frequency"], fired_bar=fired_bar, fired_at=fired_at)
        self.taps: dict[str, Tap] = {}
        self._pending_closed: list[int] = []
        self._last_forming_bar: int | None = None
        self._last_forming_seq: int | None = None
        self._last_fire_ctx: tuple[bool, int | None] = (True, None)
        for condition in self.conditions:
            for operand in operands(condition):
                if operand["kind"] in ("indicator", "alertcondition") and tap_key(operand) not in self.taps:
                    self.taps[tap_key(operand)] = Tap(self, operand)

    def operand_value(self, operand: dict, bar: dict | None, bar_time: int, closed: bool, seq: int | None = None):
        kind = operand["kind"]
        if kind == "value":
            return operand["value"]
        if kind == "price":
            return price(bar, operand["field"]) if bar is not None else False
        if kind == "drawing":
            return prices(self.shapes[drawing_key(operand)], self.watch.timemap(), bar_time)
        if kind == "alertcondition":
            return self.taps[tap_key(operand)].value(ALERT_CONDITION + operand["condition"], bar_time, closed, seq)
        return self.taps[tap_key(operand)].value(operand["output"], bar_time, closed, seq)

    def values(self, bar_time: int, closed: bool, seq: int | None = None) -> list[Values] | None:
        """Every condition's operands at this bar; None while one has no value there yet."""
        bar = self.watch.bar(bar_time, closed, seq=seq)
        values = []
        for condition in self.conditions:
            found = [self.operand_value(condition[side], bar, bar_time, closed, seq) if condition.get(side) else None
                     for side in ("left", "right", "right2")]
            if any(value is False for value in found):
                return None
            if isinstance(found[1], list):  # a drawing: a line's price, or a channel's two bounds
                found[1:] = found[1] if len(found[1]) == 2 else [found[1][0], found[2]]
            found = [value[0] if isinstance(value, list) else value for value in found]
            values.append(Values(*found))
        return values

    def furthest(self) -> int | None:
        return max((furthest(shape) for shape in self.shapes.values()), default=None)

    def observe(self, bar_time: int, closed: bool, seq: int | None = None) -> None:
        if any(not tap.ready for tap in self.taps.values()):
            return
        if not closed and self.taps:
            if seq is None:
                sequenced = [tap for tap in self.taps.values() if tap.forming_seq is not None or tap.forming_by_seq]
                if sequenced:
                    common = set.intersection(*(tap.seqs_for(bar_time) for tap in sequenced))
                    if not common:
                        return
                    seq = max(common)
            if seq is not None and self._last_forming_bar == bar_time and self._last_forming_seq is not None and seq < self._last_forming_seq:
                return
        values = self.values(bar_time, closed, seq=seq)
        if values is None:
            if closed and self.taps and self.watch.bar(bar_time, True) is None:
                if bar_time not in self._pending_closed:
                    self._pending_closed.append(bar_time)
                    if len(self._pending_closed) > 16:
                        del self._pending_closed[:-16]
            return  # an operand's row for this bar comes next
        if closed:
            if bar_time in self._pending_closed:
                self._pending_closed.remove(bar_time)
            if self._last_forming_bar is not None and bar_time >= self._last_forming_bar:
                self._last_forming_bar = None
                self._last_forming_seq = None
        elif seq is not None:
            self._last_forming_bar = bar_time
            self._last_forming_seq = seq
        if self.rule.observe(bar_time, closed, values, self.watch.feed.realtime, now_ms()):
            self._last_fire_ctx = (closed, seq)
            self.alerts.fire(self, bar_time, values[0].left)

    def from_bars(self) -> bool:
        return not self.taps

    def on_indicator_error(self, code: str, message: str, line: int | None = None) -> None:
        self.alerts.schedule_indicator_failed(self.alert_id, code, message, line, watching=self)

    def _closed_lefts(self, up_to_time: int | None = None) -> list[list[float | None]]:
        lefts: list[list[float | None]] = []
        for condition in self.conditions:
            left = condition["left"]
            if condition["op"] not in MOVING_OPS:
                lefts.append([])
            elif left["kind"] == "price":
                columns = self.watch.feed.columns
                col_times = columns["time"]
                end = bisect_right(col_times, up_to_time) if up_to_time is not None else len(col_times)
                lefts.append([price({name: columns[name][index] for name in ("open", "high", "low", "close", "volume")},
                                    left["field"]) for index in range(end)])
            elif left["kind"] == "indicator":
                tap = self.taps[tap_key(left)]
                col = tap.values.get(left["output"], [])
                end = bisect_right(tap.times, up_to_time) if up_to_time is not None else len(col)
                lefts.append(col[:end])
            elif left["kind"] == "value":
                lefts.append([left["value"]])
            else:
                lefts.append([])
        return lefts

    def refresh_history_after_backfill(self, up_to_time: int | None = None) -> None:
        """Silently refresh moving windows and closed baseline after a historical backfill revision."""
        if any(not tap.ready for tap in self.taps.values()):
            return
        target_time = up_to_time
        if target_time is None:
            times = self.watch.feed.columns["time"]
            target_time = times[-1] if times else None
        last_closed = self.values(target_time, True) if target_time is not None else None
        self.rule.refresh_history(self._closed_lefts(up_to_time=target_time), last_closed)

    def rebase(self) -> None:
        if any(not tap.ready for tap in self.taps.values()):
            return
        self._pending_closed.clear()
        self._last_forming_bar = None
        self._last_forming_seq = None
        times = self.watch.feed.columns["time"]
        candidates: list[int] = []
        if times:
            candidates.append(times[-1])
        for tap in self.taps.values():
            if tap.times:
                candidates.append(tap.times[-1])
        baseline_time = min(candidates) if candidates else None
        last_closed = self.values(baseline_time, True) if baseline_time is not None else None
        self.rule.rebase(
            self._closed_lefts(up_to_time=baseline_time if last_closed is not None else None),
            last_closed,
            last_closed_time=baseline_time if last_closed is not None else None,
        )


class SeriesWatch:
    """A watched series: one hub feed, the alerts on it."""

    def __init__(self, alerts: Alerts, feed: Feed):
        self.alerts, self.feed = alerts, feed
        self.watchings: list[Watching] = []
        self.future: tuple[list[int], list[int]] = ([], [])  # Market's bar times past the window (drawings)
        self.covered: int | None = None
        self.forming_by_seq: dict[int, dict] = {}
        feed.listeners.append(self)

    async def ensure_future(self, until: int | None) -> None:
        """Bar times up to ``until`` past the last closed bar, from Market's calendar."""
        if until is None:
            return
        if not await self.feed.wait_ready():
            return
        if self.future[0] and self.future[0][-1] >= until:
            return
        closes = self.feed.columns["closeTime"]
        start = closes[-1] if closes else now_ms()
        if until < start:
            return
        opens, ends, self.covered = await self.alerts.hub.market.bar_times(
            self.feed.instrument, self.feed.series, start, until + 1)
        self.future = (opens, ends)

    def timemap(self) -> TimeMap:
        columns = self.feed.columns
        last = columns["time"][-1] if columns["time"] else -1
        opens, ends = self.future
        keep = [index for index, time in enumerate(opens) if time > last]
        future, future_close = [opens[index] for index in keep], [ends[index] for index in keep]
        forming = self.feed.forming
        if forming is not None and forming["time"] > last and (not future or future[0] != forming["time"]):
            future, future_close = [forming["time"], *future], [forming["closeTime"], *future_close]
        return TimeMap(columns["time"], columns["closeTime"], future, future_close, self.covered)

    def bar(self, bar_time: int, closed: bool, seq: int | None = None) -> dict | None:
        if not closed:
            if seq is not None:
                if seq in self.forming_by_seq:
                    snapshot = self.forming_by_seq[seq]
                    return snapshot if snapshot["time"] == bar_time else None
                if getattr(self.feed, "forming_seq", 0) not in (0, seq):
                    return None
            forming = self.feed.forming
            return forming if forming is not None and forming["time"] == bar_time else None
        times = self.feed.columns["time"]
        index = bisect_left(times, bar_time)
        if index == len(times) or times[index] != bar_time:
            return None
        return {name: self.feed.columns[name][index] for name in ("time", "open", "high", "low", "close", "volume")}

    def on_replaced(self, feed) -> None:
        self.forming_by_seq.clear()
        if feed.forming is not None and getattr(feed, "forming_seq", 0):
            self.forming_by_seq[feed.forming_seq] = dict(feed.forming)
        for watching in list(self.watchings):
            if watching.from_bars():
                watching.rebase()

    def on_appended(self, feed, count: int) -> None:
        times = feed.columns["time"][-count:]
        if times:
            last_closed = times[-1]
            for stale_seq in [s for s, snap in self.forming_by_seq.items() if snap["time"] <= last_closed]:
                self.forming_by_seq.pop(stale_seq, None)
        for watching in list(self.watchings):
            if watching.from_bars():
                for bar_time in times:
                    watching.observe(bar_time, True)
            elif watching._pending_closed:
                for bar_time in times:
                    if bar_time in watching._pending_closed:
                        watching.observe(bar_time, True)

    def on_forming(self, feed) -> None:
        if feed.forming is not None:
            seq = getattr(feed, "forming_seq", 0)
            if seq:
                self.forming_by_seq[seq] = dict(feed.forming)
                if len(self.forming_by_seq) > 16:
                    del self.forming_by_seq[next(iter(self.forming_by_seq))]
            for watching in list(self.watchings):
                if watching.from_bars():
                    watching.observe(feed.forming["time"], False, seq=seq or None)

    def on_spliced(self, feed, start: int) -> None:
        pass

    def on_format(self, feed) -> None:
        pass

    def on_status(self, feed) -> None:
        self.alerts.source_changed(self)

    def close(self) -> None:
        self.feed.listeners.remove(self)


class Notifier:
    """The platform's notifications, per channel of an alert."""

    def __init__(self, ctx, sound_player: SoundPlayer | None = None):
        self.ctx = ctx
        self.sound_player = sound_player

    async def deliver(
        self,
        channels: dict,
        title: str,
        body: str,
        notification_id: str,
        workspace: str | None = None,
        navigation: dict | None = None,
    ) -> dict[str, str]:
        delivered = {}
        toast_payload: dict = {"title": title, "message": body, "silent": True}
        if navigation is not None:
            toast_payload["navigation"] = navigation
        call_kwargs = {"workspace": workspace} if workspace is not None else {}
        for channel, send in (("toast", lambda: self.ctx.call("platform.notifications.toast", toast_payload, **call_kwargs)),
                              ("sound", lambda: self.sound(channels)),
                              ("mobile", lambda: self.mobile(title, body, notification_id, workspace=workspace, navigation=navigation))):
            if channels.get(channel):
                try:
                    await send()
                    delivered[channel] = "sent"
                except asyncio.CancelledError:
                    raise
                except Exception as error:  # noqa: BLE001 -- isolate per-channel delivery/audio/IO errors
                    LOG.warning("Alert notification by %s failed: %s", channel, error)
                    delivered[channel] = "failed"
        return delivered

    async def sound(self, channels: dict | None = None) -> None:
        """Start local alert audio asynchronously (non-blocking so mobile delivery is never delayed)."""
        if self.sound_player is None:
            return
        cfg = channels or {}
        sound_id = cfg.get("soundId") or DEFAULT_SOUND_ID
        volume_pct = cfg.get("soundVolume")
        volume = DEFAULT_VOLUME if volume_pct is None else int(volume_pct)
        duration = cfg.get("soundDuration")
        dur = DEFAULT_DURATION if duration is None else int(duration)
        self.sound_player.play(sound_id, volume=volume / 100.0, duration=float(dur))

    def close(self) -> None:
        if self.sound_player is not None:
            self.sound_player.close()

    async def mobile(
        self,
        title: str,
        body: str,
        notification_id: str,
        *,
        workspace: str | None = None,
        navigation: dict | None = None,
    ) -> None:
        channels = [item["id"] for item in await self.ctx.call("platform.notifications.channels", {})
                    if item["enabled"] and item["configured"]]
        if not channels:
            raise RuntimeError("No enabled notification channel is configured")
        payload: dict = {
            "notificationId": notification_id,
            "channelIds": channels,
            "title": title,
            "body": body,
        }
        if navigation is not None:
            payload["navigation"] = navigation
        call_kwargs = {"workspace": workspace} if workspace is not None else {}
        await self.ctx.call("platform.notifications.send", payload, **call_kwargs)

    async def read_delivery(self, notification_id: str) -> dict:
        return await self.ctx.call("platform.notifications.read_delivery", {"notificationId": notification_id})


MOBILE_DELIVERY_POLL_DELAYS = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 12.0, 12.0)
TERMINAL_DELIVERY_STATUSES = frozenset({"sent", "failed", "unknown", "cancelled"})


HEALTH_CHECK_INTERVAL_S = 30.0


class Alerts:
    def __init__(self, store: Store, hub: Hub, indicators: Indicators, pins: Pins, watchlists: Watchlists,
                 charts: Charts, publish: Callable[[str, dict], None], notifier: Notifier, *,
                 defaults_of: Callable[[str], dict] | None = None,
                 health_interval: float = HEALTH_CHECK_INTERVAL_S):
        self.store, self.hub, self.indicators, self.watchlists = store, hub, indicators, watchlists
        self.pins = pins
        self.charts = charts
        charts.changed.append(self.chart_changed)
        self.publish, self.notifier = publish, notifier
        self.defaults_of = defaults_of
        self.health_interval = health_interval
        self.open: set[str] = set()
        self.records: dict[str, tuple[str, dict]] = {}  # alert id → (workspace, alert), loaded lazily per workspace
        self.loaded: set[str] = set()
        self.watches: dict[str, SeriesWatch] = {}
        self.running: dict[str, list[Watching]] = {}
        self.starting: dict[str, asyncio.Task] = {}
        self.expiry: dict[str, asyncio.TimerHandle] = {}
        self.sending: set[asyncio.Task] = set()
        self.tracking: set[asyncio.Task] = set()
        self._bg_tasks: set[asyncio.Task] = set()
        self._health_task: asyncio.Task | None = None
        self._pending_meta: dict[str, tuple[dict, dict]] = {}
        self._watchlist_failures: dict[str, dict[str, str]] = {}
        watchlists.changed.append(self.watchlist_changed)
        if hasattr(watchlists, "snapshot_received"):
            watchlists.snapshot_received.append(self.reconcile_watchlists)
        store.prune_fired(now_ms() - KEEP_FIRED_MS)

    # ── records ──

    def load(self, workspace: str) -> None:
        if workspace not in self.loaded:
            for record in self.store.objects("alert", workspace):
                value = record["value"]
                if value.get("updatedAt") is None and "createdAt" in value:
                    value = {**value, "updatedAt": value["createdAt"]}
                self.records[record["id"]] = (workspace, value)
            self.loaded.add(workspace)

    def all(self, workspace: str) -> list[dict]:
        self.load(workspace)
        return [alert for owner, alert in self.records.values() if owner == workspace]

    def get(self, workspace: str, alert_id: str) -> dict:
        self.load(workspace)
        owner, alert = self.records.get(alert_id, (None, None))
        if owner != workspace:
            raise ContractError("not_found", t("No alert {alert_id} in this workspace", alert_id=alert_id))
        return alert

    def put(self, workspace: str, alert: dict) -> dict:
        self.records[alert["id"]] = (workspace, alert)
        self.store.put_object("alert", {"id": alert["id"], "value": alert}, workspace)
        self.publish(workspace, {"type": "alert", "value": alert})
        return alert

    def retry_saves(self, workspace: str) -> None:
        """Chart's health item's Retry: write the workspace's alerts as Chart holds them again (a failed write left them
        only in memory), and watch the active ones a failed save left unwatched."""
        self.load(workspace)
        alerts = [alert for owner, alert in self.records.values() if owner == workspace]
        with self.store.transaction():
            self.store.write("DELETE FROM objects WHERE 0", ())  # goes through even with no alerts: clears the item
            for alert in alerts:
                aid = alert["id"]
                if aid in self._pending_meta:
                    shapes, pins = self._pending_meta[aid]
                    self.store.put_object("alert_drawings", {"id": aid, "shapes": shapes}, workspace)
                    self.store.put_object("alert_pins", {"id": aid, "pins": pins}, workspace)
                self.store.put_object("alert", {"id": aid, "value": alert}, workspace)
        for alert in alerts:
            self._pending_meta.pop(alert["id"], None)
            self.publish(workspace, {"type": "alert", "value": alert})
            self.follow(workspace, alert)

    def checked_revision(self, workspace: str, alert_id: str, revision: int) -> dict:
        alert = self.get(workspace, alert_id)
        if revision != alert["revision"]:
            raise ContractError("conflict", t("The alert changed meanwhile"), {"revision": alert["revision"]})
        return alert

    # ── routes ──

    async def create(self, workspace: str, spec: dict) -> dict:
        spec = normalize_timeframe_in_spec(spec)
        await check_spec(spec, self.watchlists, workspace)
        await validate_latest_indicators(self.pins.catalog, spec["conditions"])
        spec = recompute_series_id(spec)
        shapes = self.capture(workspace, spec)
        pins = self.pin(spec)
        self.load(workspace)
        alert_id = "al-" + uuid.uuid4().hex[:12]
        ts = now_ms()
        alert = {**spec, "id": alert_id, "revision": 1, "state": "active",
                 "reason": None, "source": None, "outdated": False, "createdAt": ts,
                 "updatedAt": ts, "lastFiredAt": None, "fireCount": 0}
        self.records[alert_id] = (workspace, alert)
        self._pending_meta[alert_id] = (shapes, pins)
        with self.store.transaction():
            self.store.put_object("alert_drawings", {"id": alert_id, "shapes": shapes}, workspace)
            self.store.put_object("alert_pins", {"id": alert_id, "pins": pins}, workspace)
            self.store.put_object("alert", {"id": alert_id, "value": alert}, workspace)
        self._pending_meta.pop(alert_id, None)
        self.publish(workspace, {"type": "alert", "value": alert})
        self.follow(workspace, alert)
        return self.records[alert_id][1]

    async def update(self, workspace: str, alert_id: str, revision: int, spec: dict) -> dict:
        self.checked_revision(workspace, alert_id, revision)
        spec = normalize_timeframe_in_spec(spec)
        await check_spec(spec, self.watchlists, workspace)
        await validate_latest_indicators(self.pins.catalog, spec["conditions"])
        spec = recompute_series_id(spec)
        current = self.checked_revision(workspace, alert_id, revision)
        shapes = self.capture(workspace, spec)
        pins = self.pin(spec)
        self.stop(alert_id)
        alert = {**current, **spec, "revision": revision + 1, "state": "active", "reason": None,
                 "source": None, "outdated": False, "updatedAt": now_ms()}
        self.records[alert_id] = (workspace, alert)
        self._pending_meta[alert_id] = (shapes, pins)
        with self.store.transaction():
            self.store.delete_object("alert_fired_bar", alert_id)
            self.store.put_object("alert_drawings", {"id": alert_id, "shapes": shapes}, workspace)
            self.store.put_object("alert_pins", {"id": alert_id, "pins": pins}, workspace)
            self.store.put_object("alert", {"id": alert_id, "value": alert}, workspace)
        self._pending_meta.pop(alert_id, None)
        self.publish(workspace, {"type": "alert", "value": alert})
        self.follow(workspace, alert)
        return self.records[alert_id][1]

    async def update_to_latest(self, workspace: str, alert_id: str, revision: int) -> dict:
        """Validate latest on-disk indicator scripts first, then atomically re-pin and restart."""
        current = self.checked_revision(workspace, alert_id, revision)
        await validate_latest_indicators(self.pins.catalog, current["conditions"])
        current = self.checked_revision(workspace, alert_id, revision)
        pins = self.pin(current)
        self.stop(alert_id)
        reason = current.get("reason")
        if reason and reason.get("code") in ("script_error", "missing_data", "not_found"):
            reason = None
        alert = {**current, "revision": revision + 1, "outdated": False,
                 "reason": reason, "source": None, "updatedAt": now_ms()}
        with self.store.transaction():
            self.store.put_object("alert_pins", {"id": alert_id, "pins": pins}, workspace)
            self.store.put_object("alert", {"id": alert_id, "value": alert}, workspace)
        self.records[alert_id] = (workspace, alert)
        self.publish(workspace, {"type": "alert", "value": alert})
        if alert["state"] == "active":
            self.follow(workspace, alert)
        return self.records[alert_id][1]

    def set_state(self, workspace: str, alert_id: str, revision: int, state: str) -> dict:
        current = self.checked_revision(workspace, alert_id, revision)
        if state == "active":
            expires_at = current.get("expiresAt")
            if current["state"] == "expired" or (expires_at is not None and expires_at <= now_ms()):
                raise ContractError(
                    "invalid_input",
                    t("This alert has expired; edit its expiration date to restart it"),
                )
            if (
                current["target"]["kind"] == "watchlist"
                and (current.get("reason") or {}).get("code") == "watchlist_deleted"
                and not any(item["id"] == current["target"]["watchlistId"] for item in self.watchlists.all(workspace))
            ):
                raise ContractError(
                    "invalid_input",
                    t("The watchlist was deleted"),
                )
            stored = self.store.object("alert_drawings", alert_id) or {"shapes": {}}
            needed = [drawing_key(operand) for condition in current["conditions"]
                      for operand in operands(condition) if operand["kind"] == "drawing"]
            if (current.get("reason") or {}).get("code") == "drawing_deleted" or any(
                key not in stored.get("shapes", {}) for key in needed
            ):
                raise ContractError(
                    "invalid_input",
                    t("The drawing was deleted; edit the alert to pick another"),
                )
        self.stop(alert_id)
        updated = {**current, "revision": revision + 1, "state": state, "reason": None, "source": None}
        if state == "active":
            with self.store.transaction():
                self.store.delete_object("alert_fired_bar", alert_id)
                self.store.put_object("alert", {"id": alert_id, "value": updated}, workspace)
            self.records[alert_id] = (workspace, updated)
            self.publish(workspace, {"type": "alert", "value": updated})
            alert = updated
        else:
            alert = self.put(workspace, updated)
        self.follow(workspace, alert, retry=state == "active")
        return self.records[alert_id][1]

    def pause_all(self, workspace: str) -> dict:
        paused = 0
        for alert in self.all(workspace):
            if alert["state"] != "active":
                continue
            self.set_state(workspace, alert["id"], alert["revision"], "paused")
            paused += 1
        return {"paused": paused}

    def restart_inactive(self, workspace: str) -> dict:
        restarted = 0
        skipped_expired = 0
        failed = 0
        for alert in self.all(workspace):
            if alert["state"] == "active":
                continue
            expires_at = alert.get("expiresAt")
            if alert["state"] == "expired" or (expires_at is not None and expires_at <= now_ms()):
                skipped_expired += 1
                continue
            try:
                self.set_state(workspace, alert["id"], alert["revision"], "active")
                restarted += 1
            except ContractError:
                failed += 1
        return {"restarted": restarted, "skippedExpired": skipped_expired, "failed": failed}

    def delete_inactive(self, workspace: str) -> dict:
        deleted = 0
        for alert in self.all(workspace):
            if alert["state"] == "active":
                continue
            self.delete(workspace, alert["id"])
            deleted += 1
        return {"deleted": deleted}

    def delete(self, workspace: str, alert_id: str) -> None:
        self.get(workspace, alert_id)
        self.stop(alert_id)
        del self.records[alert_id]
        with self.store.transaction():
            self.store.delete_object("alert", alert_id)
            self.store.delete_object("alert_fired_bar", alert_id)
            self.store.delete_object("alert_drawings", alert_id)
            self.store.delete_object("alert_pins", alert_id)
        self.publish(workspace, {"type": "alert_removed", "id": alert_id})

    @staticmethod
    def _alert_timeframe(alert: dict) -> str | None:
        target = alert["target"]
        return target["series"].get("timeframe") if target["kind"] == "series" else target.get("timeframe")

    def _enrich_fired(self, workspace: str, event: dict) -> dict:
        if "alertName" in event and "timeframe" in event:
            return event
        self.load(workspace)
        entry = self.records.get(event["alertId"])
        if entry is None or entry[0] != workspace:
            return {
                **event,
                "alertName": event.get("alertName"),
                "timeframe": event.get("timeframe"),
            }
        alert = entry[1]
        return {
            **event,
            "alertName": event["alertName"] if "alertName" in event else (alert.get("name") or None),
            "timeframe": event["timeframe"] if "timeframe" in event else self._alert_timeframe(alert),
        }

    def log(self, workspace: str, alert_id: str | None, before: int | None, limit: int) -> dict:
        events = [self._enrich_fired(workspace, event) for event in self.store.fired(workspace, alert_id, before, limit)]
        return {"events": events, "next": events[-1]["at"] if len(events) == limit else None}

    def clear_log(self, workspace: str, firing_id: str | None = None) -> dict:
        cleared = self.store.clear_fired(workspace, firing_id)
        if cleared > 0 or firing_id is None:
            self.publish(workspace, {"type": "fired_cleared", "id": firing_id})
        return {"cleared": cleared}

    # ── watching while the workspace is open ──

    def workspace_opened(self, workspace: str) -> None:
        self.open.add(workspace)
        self._ensure_health_loop()
        self.reconcile_watchlists(workspace)
        for alert in self.all(workspace):
            self.follow(workspace, alert)

    def reconcile_watchlists(self, workspace: str | None = None) -> None:
        """Pause active watchlist alerts whose global watchlist was deleted while the workspace was closed."""
        if not getattr(self.watchlists, "snapshot_ready", False):
            return
        targets = [workspace] if workspace is not None else list(self.open)
        present = {item["id"] for item in self.watchlists.all()}
        for ws in targets:
            for alert in self.all(ws):
                if alert["target"]["kind"] == "watchlist" and alert["state"] == "active":
                    if alert["target"]["watchlistId"] not in present:
                        self.stop(alert["id"])
                        self.pause(ws, alert["id"], "watchlist_deleted", t("The watchlist was deleted"))

    def _ensure_health_loop(self) -> None:
        if self.health_interval <= 0:
            return
        if self._health_task is None or self._health_task.done():
            try:
                self._health_task = asyncio.create_task(self._health_loop(), name="chart-alert-health")
            except RuntimeError:
                pass

    async def _health_loop(self) -> None:
        while True:
            await asyncio.sleep(self.health_interval)
            try:
                await self.check_health_async()
            except Exception:  # noqa: BLE001 -- periodic check must never crash background task
                LOG.exception("Periodic alert health check failed")

    def _collect_health_items(self, workspace: str | None = None) -> list[tuple[str, str, dict, dict[str, str]]]:
        targets = [workspace] if workspace is not None else list(self.open)
        items: list[tuple[str, str, dict, dict[str, str]]] = []
        for ws in targets:
            for alert in list(self.all(ws)):
                alert_id = alert["id"]
                stored_pins = (self.store.object("alert_pins", alert_id) or {}).get("pins", {})
                items.append((ws, alert_id, alert, stored_pins))
        return items

    def _apply_health_results(self, items: list[tuple[str, str, dict, dict[str, str]]], outdated_map: dict[str, bool]) -> None:
        for ws, alert_id, _snap, _pins in items:
            entry = self.records.get(alert_id)
            if entry is None:
                continue
            latest = entry[1]
            if alert_id in outdated_map and outdated_map[alert_id] != latest.get("outdated", False):
                self.put(ws, {**latest, "outdated": outdated_map[alert_id]})
                latest = self.records[alert_id][1]
            if latest["state"] == "active" and alert_id in self.running:
                self.source_changed_for(alert_id)

    def check_health(self, workspace: str | None = None) -> None:
        """Refresh ``outdated`` digests against disk and re-evaluate live feed & indicator health."""
        items = self._collect_health_items(workspace)
        outdated_map = compute_outdated_map(self.pins, [(aid, al, sp) for _, aid, al, sp in items], tap_key)
        self._apply_health_results(items, outdated_map)

    async def check_health_async(self, workspace: str | None = None) -> None:
        """Non-blocking version of ``check_health`` that offloads disk SHA-256 hashing off the event loop."""
        items = self._collect_health_items(workspace)
        if not items:
            return
        outdated_map = await asyncio.to_thread(
            compute_outdated_map, self.pins, [(aid, al, sp) for _, aid, al, sp in items], tap_key
        )
        self._apply_health_results(items, outdated_map)

    def workspace_closed(self, workspace: str) -> None:
        self.open.discard(workspace)
        for alert in self.all(workspace):
            self.stop(alert["id"])

    def follow(self, workspace: str, alert: dict, retry: bool = False) -> None:
        if workspace not in self.open or alert["state"] != "active" or alert["id"] in self.running \
                or alert["id"] in self.starting:
            return
        if alert["expiresAt"] is not None:
            left = alert["expiresAt"] - now_ms()
            if left <= 0:
                self.put(workspace, {**alert, "state": "expired", "revision": alert["revision"] + 1})
                return
            self.expiry[alert["id"]] = asyncio.get_running_loop().call_later(
                left / 1000, self.expire, workspace, alert["id"])
        self.starting[alert["id"]] = asyncio.ensure_future(self.start(workspace, alert, retry))

    async def members(self, workspace: str, alert: dict) -> list[tuple[dict, dict]]:
        target = alert["target"]
        if target["kind"] == "series":
            return [(target["instrument"], target["series"])]
        listed = await self.watchlists.fetch(workspace, target["watchlistId"])
        instruments = [member["instrument"] for section in listed["sections"] for member in section["members"]]
        if len(instruments) > MAX_CHART_WATCHLIST_MEMBERS:
            raise ContractError(
                "invalid_input",
                t("Chart supports watchlists up to {limit} symbols; this watchlist has {count}",
                  limit=MAX_CHART_WATCHLIST_MEMBERS, count=len(instruments)),
            )
        uses_indicators = any(operand["kind"] in ("indicator", "alertcondition") for condition in alert["conditions"]
                              for operand in operands(condition))
        if uses_indicators and len(instruments) > MAX_INDICATOR_MEMBERS:
            raise ContractError("invalid_input", t("An alert with indicator conditions watches at most {MAX_INDICATOR_MEMBERS} symbols; this watchlist has {value}", MAX_INDICATOR_MEMBERS=MAX_INDICATOR_MEMBERS, value=len(instruments)))
        return [(instrument, self.hub.market.default_series(instrument, target["timeframe"]))
                for instrument in instruments]

    async def start(self, workspace: str, alert: dict, retry: bool) -> None:
        """Watch every member not watched yet and stop watching those that left (a watchlist
        alert follows its list without starting over)."""
        alert_id = alert["id"]
        watchings = self.running.setdefault(alert_id, [])
        fired_bars = (self.store.object("alert_fired_bar", alert_id) or {}).get("bars", {})
        fired_ats = self.store.last_fired(alert_id)  # once per minute counts from the last fire, across reopening
        shapes = self.store.object("alert_drawings", alert_id)["shapes"]
        created_watches: list[tuple[str, SeriesWatch]] = []
        start_done = False
        try:
            is_watchlist = alert["target"]["kind"] == "watchlist"
            members = await self.members(workspace, alert)
            wanted = {instrument["instrumentId"] for instrument, _series in members}
            for watching in [item for item in watchings if item.member["instrumentId"] not in wanted]:
                self.drop(watching)
            watched = {watching.member["instrumentId"] for watching in watchings}
            to_add = [(inst, ser) for inst, ser in members if inst["instrumentId"] not in watched]
            if is_watchlist:
                if not watchings:
                    self._watchlist_failures.pop(alert_id, None)
                elif alert_id in self._watchlist_failures:
                    wanted_syms = {
                        inst.get("displaySymbol") or inst["instrumentId"]
                        for inst, _ser in members
                    }
                    retrying_syms = {
                        inst.get("displaySymbol") or inst["instrumentId"]
                        for inst, _ser in to_add
                    }
                    kept = {
                        sym: msg
                        for sym, msg in self._watchlist_failures[alert_id].items()
                        if sym in wanted_syms and sym not in retrying_syms
                    }
                    if kept:
                        self._watchlist_failures[alert_id] = kept
                    else:
                        self._watchlist_failures.pop(alert_id, None)
            failures: dict[str, str] = {}
            first_error: Exception | None = None
            sem = asyncio.Semaphore(8)

            async def acquire_one(inst: dict, ser: dict):
                async with sem:
                    sid = ser["seriesId"]
                    watch = self.watches.get(sid)
                    if watch is not None:
                        return inst, watch
                    feed = await self.hub.acquire(inst, ser)
                    if start_done:
                        self._track(self.hub.release(feed))
                        raise asyncio.CancelledError
                    watch = self.watches.get(sid)
                    if watch is None:
                        watch = self.watches[sid] = SeriesWatch(self, feed)
                        created_watches.append((sid, watch))
                    else:
                        self._track(self.hub.release(feed))
                    return inst, watch

            acquired: list[tuple[dict, SeriesWatch]] = []
            if to_add:
                acq_tasks = [asyncio.create_task(acquire_one(inst, ser)) for inst, ser in to_add]
                try:
                    results = await asyncio.gather(*acq_tasks, return_exceptions=True)
                except BaseException:
                    for pending in acq_tasks:
                        if not pending.done():
                            pending.cancel()
                    raise
                for (inst, _ser), result in zip(to_add, results, strict=True):
                    if isinstance(result, BaseException):
                        if isinstance(result, asyncio.CancelledError) or not isinstance(result, Exception):
                            raise result
                        if not is_watchlist:
                            raise result
                        first_error = first_error or result
                        failures[inst.get("displaySymbol") or inst["instrumentId"]] = str(result) or t("That didn't go through")
                    else:
                        acquired.append(result)

            added = []
            for instrument, watch in acquired:
                watching = Watching(self, alert, instrument, watch, fired_bars.get(instrument["instrumentId"]),
                                    fired_ats.get(instrument["instrumentId"]), shapes)
                watch.watchings.append(watching)
                watchings.append(watching)
                if retry:
                    try:
                        await watch.feed.retry()
                    except Exception as error:  # noqa: BLE001 -- isolate per-member retry failure on watchlists
                        if not is_watchlist:
                            raise
                        first_error = first_error or error
                        sym = instrument.get("displaySymbol") or instrument["instrumentId"]
                        failures[sym] = str(error) or t("That didn't go through")
                        self.drop(watching)
                        continue
                added.append(watching)
                if watching.from_bars() and watch.feed.ready.is_set():
                    watching.rebase()  # otherwise the feed's replace does it
            pins = self.store.object("alert_pins", alert_id)["pins"]
            unattached = [(watching, key, tap) for watching in watchings
                          for key, tap in watching.taps.items() if tap.instance is None]
            codes = {key: self.pins.definition(tap.operand["definition"], pins[key])
                     for _watching, key, tap in unattached}
            for _watching, key, tap in unattached:
                tap.definition = codes[key][0]
            outdated = any(changed for _definition, changed in codes.values())
            if codes and outdated != self.records[alert_id][1]["outdated"]:
                self.put(workspace, {**self.records[alert_id][1], "outdated": outdated})
            task_entries: list[tuple[Watching, asyncio.Task]] = [
                *((watching, asyncio.create_task(self.attach(tap))) for watching, _key, tap in unattached),
                *((watching, asyncio.create_task(watching.watch.ensure_future(watching.furthest())))
                  for watching in added if watching.shapes),
            ]
            if task_entries:
                tasks = [t_obj for _w, t_obj in task_entries]
                if not is_watchlist:
                    try:
                        await asyncio.gather(*tasks)
                    except BaseException:
                        for pending in tasks:
                            if not pending.done():
                                pending.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        raise
                else:
                    try:
                        results = await asyncio.gather(*tasks, return_exceptions=True)
                    except BaseException:
                        for pending in tasks:
                            if not pending.done():
                                pending.cancel()
                        raise
                    failed_watchings: set[Watching] = set()
                    for (watching, _task), result in zip(task_entries, results, strict=True):
                        if isinstance(result, BaseException):
                            if isinstance(result, asyncio.CancelledError) or not isinstance(result, Exception):
                                raise result
                            first_error = first_error or result
                            failed_watchings.add(watching)
                            sym = watching.member.get("displaySymbol") or watching.member["instrumentId"]
                            failures[sym] = str(result) or t("That didn't go through")
                    for watching in failed_watchings:
                        if watching in watchings:
                            self.drop(watching)
            if is_watchlist:
                merged_failures = {**(self._watchlist_failures.get(alert_id) or {}), **failures}
                if merged_failures:
                    self._watchlist_failures[alert_id] = merged_failures
                    if not watchings and first_error is not None:
                        raise first_error
                else:
                    self._watchlist_failures.pop(alert_id, None)
            else:
                self._watchlist_failures.pop(alert_id, None)
            self.source_changed_for(alert_id)
        except asyncio.CancelledError:
            raise
        except ContractError as error:
            self.stop(alert_id)
            if alert["target"]["kind"] == "watchlist" and error.code == "not_found":
                self.pause(workspace, alert_id, "watchlist_deleted", t("The watchlist was deleted"))
            else:
                self.pause(workspace, alert_id, error.code, error.message)
        except Exception as error:  # noqa: BLE001 -- unexpected failures must pause the alert cleanly
            LOG.exception("Alert %s failed to start", alert_id)
            self.stop(alert_id)
            self.pause(workspace, alert_id, "unavailable", str(error) or t("That didn't go through"))
        finally:
            start_done = True
            for sid, watch in created_watches:
                if not watch.watchings and self.watches.get(sid) is watch:
                    watch.close()
                    del self.watches[sid]
                    self._track(self.hub.release(watch.feed))
            if self.starting.get(alert_id) is asyncio.current_task():
                self.starting.pop(alert_id, None)

    async def attach(self, tap: Tap) -> None:
        """The instance starts once Market's window is whole (an indicator on its newest page alone
        could cross on values its full history does not have); its replace sets the baseline. The
        members' windows are waited for side by side."""
        await tap.watching.watch.feed.raw.wait_whole()
        tap.instance = await self.indicators.attach(tap.watching.watch.feed, tap.operand["definition"],
                                                       tap.operand["params"], tap, tap.definition)

    def stop(self, alert_id: str) -> None:
        task = self.starting.pop(alert_id, None)
        if task is not None:
            task.cancel()
        handle = self.expiry.pop(alert_id, None)
        if handle is not None:
            handle.cancel()
        self._watchlist_failures.pop(alert_id, None)
        for watching in list(self.running.pop(alert_id, [])):
            self.drop(watching)

    def drop(self, watching: Watching) -> None:
        for tap in watching.taps.values():
            if tap.instance is not None:
                self.indicators.detach(watching.watch.feed, tap.instance, tap)
        running = self.running.get(watching.alert_id)
        if running is not None and watching in running:
            running.remove(watching)
        watch = watching.watch
        watch.watchings.remove(watching)
        if not watch.watchings:
            watch.close()
            del self.watches[watch.feed.series["seriesId"]]
            self._track(self.hub.release(watch.feed))

    def _track(self, coro) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def pause(self, workspace: str, alert_id: str, code: str, message: str, line: int | None = None) -> None:
        alert = self.records[alert_id][1]
        reason = {"code": code, "message": message, **({"line": line} if line is not None else {})}
        self.put(workspace, {**alert, "state": "paused", "revision": alert["revision"] + 1,
                             "reason": reason, "source": None})

    def schedule_indicator_failed(
        self,
        alert_id: str,
        code: str,
        message: str,
        line: int | None = None,
        watching: Watching | None = None,
    ) -> None:
        try:
            asyncio.get_running_loop().call_soon(self.indicator_failed, alert_id, code, message, line, watching)
        except RuntimeError:
            self.indicator_failed(alert_id, code, message, line, watching)

    def indicator_failed(
        self,
        alert_id: str,
        code: str,
        message: str,
        line: int | None = None,
        watching: Watching | None = None,
    ) -> None:
        entry = self.records.get(alert_id)
        if entry is None:
            return
        workspace, alert = entry
        if alert["state"] != "active":
            return
        if (
            alert["target"]["kind"] == "watchlist"
            and watching is not None
            and code not in ("script_error", "source_disabled", "source_uninstalled")
        ):
            running = self.running.get(alert_id, [])
            if watching in running and len(running) > 1:
                self.drop(watching)
                sym = watching.member.get("displaySymbol") or watching.member["instrumentId"]
                self._watchlist_failures.setdefault(alert_id, {})[sym] = message
                self.source_changed_for(alert_id)
                return
        self.stop(alert_id)
        self.pause(workspace, alert_id, code, message, line)

    def expire(self, workspace: str, alert_id: str) -> None:
        self.stop(alert_id)
        alert = self.records[alert_id][1]
        self.put(workspace, {**alert, "state": "expired", "revision": alert["revision"] + 1, "source": None})

    def watchlist_changed(self, workspace: str | None, watchlist_id: str) -> None:
        """Global watchlist members came or went (or the list is gone): every open workspace's alerts follow at once."""
        targets = list(self.open) if workspace is None else list(self.open | {workspace})
        exists = any(item["id"] == watchlist_id for item in self.watchlists.all())
        for ws in targets:
            for alert in self.all(ws):
                if alert["target"]["kind"] == "watchlist" and alert["target"]["watchlistId"] == watchlist_id \
                        and alert["state"] == "active":
                    if not exists:
                        self.stop(alert["id"])
                        self.pause(ws, alert["id"], "watchlist_deleted", t("The watchlist was deleted"))
                    elif alert["id"] in self.running or alert["id"] in self.starting:
                        prev = self.starting.pop(alert["id"], None)
                        if prev is not None:
                            prev.cancel()

                        async def _restart(prev_task=prev, target_ws=ws, current_alert=alert):
                            if prev_task is not None:
                                await asyncio.gather(prev_task, return_exceptions=True)
                            if self.starting.get(current_alert["id"]) is asyncio.current_task():
                                await self.start(target_ws, current_alert, False)

                        self.starting[alert["id"]] = asyncio.ensure_future(_restart())

    def pin(self, spec: dict) -> dict[str, str]:
        """The digest of every indicator the conditions use; its code is kept."""
        return {tap_key(operand): self.pins.pin(operand["definition"], operand.get("params")) for condition in spec["conditions"]
                for operand in operands(condition) if operand["kind"] in ("indicator", "alertcondition")}

    # ── drawings ──

    def capture(self, workspace: str, spec: dict) -> dict[str, dict]:
        """Copies of the drawings the conditions use, by "chartId/drawingId"."""
        shapes = {}
        target = spec["target"]
        for condition in spec["conditions"]:
            for side in ("left", "right", "right2"):
                operand = condition.get(side)
                if not operand or operand["kind"] != "drawing":
                    continue
                document = self.charts.entry(workspace, operand["chartId"]).document
                found_group: str | None = None
                drawing = None
                for grp, items in document.drawings.items():
                    hit = next((item for item in items if item.id == operand["drawingId"]), None)
                    if hit is not None:
                        found_group, drawing = grp, hit
                        break
                if drawing is None or found_group is None:
                    raise ContractError("not_found", t("No drawing {drawingId} on chart {chartId}", drawingId=operand['drawingId'], chartId=operand['chartId']))
                if any(found_group.endswith(f":{bt}") for bt in BRICK_TYPES):
                    raise ContractError("invalid_input", t("Drawing alerts are not offered on brick chart types"))
                if target["kind"] == "series":
                    target_inst = target["instrument"].get("instrumentId")
                    target_basis = target["series"].get("priceBasis")
                    if target_inst and target_basis:
                        if found_group != f"{target_inst}:{target_basis}":
                            if not found_group.startswith(f"{target_inst}:"):
                                raise ContractError("invalid_input", t("The drawing belongs to a different symbol than the alert"))
                            raise ContractError("invalid_input", t("The drawing belongs to a different price basis than the alert"))
                    elif target_inst and not found_group.startswith(f"{target_inst}:"):
                        raise ContractError("invalid_input", t("The drawing belongs to a different symbol than the alert"))
                if drawing.tool not in ALERT_TOOLS:
                    raise ContractError("invalid_input", t("Alerts are not offered on a {tool} drawing", tool=drawing.tool))
                channel = condition["op"] in CHANNEL_OPS and side == "right" and not condition.get("right2")
                if channel != (drawing.tool in CHANNEL_TOOLS):
                    raise ContractError(
                        "invalid_input",
                        t("Channel conditions take a channel drawing; other conditions take a line")
                        if channel
                        else t("A channel drawing goes with channel conditions"),
                    )
                shapes[drawing_key(operand)] = geometry(drawing.model_dump(by_alias=True))
        return shapes

    def chart_changed(self, workspace, chart_id, document) -> None:
        """A drawing an alert uses moved: the alert's copy follows in the same commit; it is gone
        (deleted, undone, the workspace not saved): the alert pauses and says so."""
        drawings = {item.id: item for items in document.drawings.values() for item in items} if document else {}
        for alert in self.all(workspace):
            stored = self.store.object("alert_drawings", alert["id"])
            if not stored:
                continue
            keys = [key for key in stored["shapes"] if key.startswith(chart_id + "/")]
            if not keys:
                continue
            missing = [key for key in keys if key.split("/", 1)[1] not in drawings]
            if missing:
                for key in missing:
                    stored["shapes"].pop(key, None)
                self.store.put_object("alert_drawings", stored, workspace)
                if alert["state"] == "active":
                    self.stop(alert["id"])
                    self.pause(workspace, alert["id"], "drawing_deleted", t("The drawing was deleted"))
                elif alert["state"] == "paused" and (alert.get("reason") or {}).get("code") != "drawing_deleted":
                    self.pause(workspace, alert["id"], "drawing_deleted", t("The drawing was deleted"))
                continue
            for key in keys:
                stored["shapes"][key] = geometry(drawings[key.split("/", 1)[1]].model_dump(by_alias=True))
            self.store.put_object("alert_drawings", stored, workspace)
            for watching in self.running.get(alert["id"], []):
                watching.shapes.update(stored["shapes"])
                self._track(watching.watch.ensure_future(watching.furthest()))

    # ── Market's state of the watched series ──

    def source_changed(self, watch: SeriesWatch) -> None:
        for alert_id in {watching.alert_id for watching in watch.watchings}:
            self.source_changed_for(alert_id)

    def source_changed_for(self, alert_id: str) -> None:
        """Evaluate feed & indicator runtime health for an active alert; failed pauses it."""
        entry = self.records.get(alert_id)
        if entry is None:
            return
        workspace, alert = entry
        if alert["state"] != "active":
            return
        action, info = diagnose_source(
            alert,
            self.running.get(alert_id, []),
            tap_key,
            failed_members=self._watchlist_failures.get(alert_id),
        )
        if action == "pause" and info is not None:
            self.stop(alert_id)
            self.pause(workspace, alert_id, info["code"], info["message"])
            return
        if info != alert.get("source"):
            self.put(workspace, {**alert, "source": info})

    # ── firing ──

    def fire(self, watching: Watching, bar_time: int, value: float | None) -> None:
        workspace, alert = self.records[watching.alert_id]
        member = watching.member
        fired_at = now_ms()
        stored = self.store.object("alert_fired_bar", alert["id"]) or {"id": alert["id"], "bars": {}}
        stored["bars"][member["instrumentId"]] = bar_time
        symbol = member["displaySymbol"]
        timeframe = self._alert_timeframe(alert)
        closed, seq = watching._last_fire_ctx
        bar = watching.watch.bar(bar_time, closed, seq=seq)
        if bar is None and not closed:
            bar = watching.watch.bar(bar_time, True)
        plots: list[PlotValue] = []
        for tap in watching.taps.values():
            plots.extend(tap.plot_values(bar_time, closed, seq=seq))
        price_format = watching.watch.feed.price_format or {}
        raw_prec = price_format.get("precision", 2)
        price_precision = int(raw_prec) if isinstance(raw_prec, int) and not isinstance(raw_prec, bool) else 2
        pctx = PlaceholderContext(
            instrument=member,
            interval=timeframe or "",
            bar_time=bar_time,
            fired_at=fired_at,
            bar=bar,
            price_precision=price_precision,
            plots=tuple(plots),
        )
        raw_name = alert.get("name")
        rendered_name = render_template(raw_name, pctx) if raw_name else None
        raw_message = alert.get("message") or ""
        if raw_message:
            rendered_message = render_template(raw_message, pctx)
            if alert["target"]["kind"] == "watchlist" and not has_ticker_placeholder(raw_message):
                message = f"{symbol}: {rendered_message}"
            else:
                message = rendered_message
        else:
            message = default_message(alert, symbol)
        event = {"id": "fi-" + uuid.uuid4().hex[:12], "alertId": alert["id"],
                 "alertName": rendered_name or None, "timeframe": timeframe,
                 "at": fired_at, "barTime": bar_time,
                 "instrumentId": member["instrumentId"], "symbol": symbol, "message": message, "value": value,
                 "delivered": {}}
        once = alert["frequency"] == "once"
        alert = {**alert, "lastFiredAt": fired_at, "fireCount": alert["fireCount"] + 1,
                 **({"state": "triggered", "revision": alert["revision"] + 1} if once else {})}
        # The event, deduplication marker and count describe the same firing.
        with self.store.transaction():
            self.store.put_object("alert_fired_bar", stored, workspace)
            self.store.add_fired(workspace, event, default_message(alert, symbol))
            self.store.put_object("alert", {"id": alert["id"], "value": alert}, workspace)
        self.records[alert["id"]] = (workspace, alert)
        self.publish(workspace, {"type": "alert", "value": alert})
        self.publish(workspace, {"type": "fired", "event": event})
        if once:
            self.stop(alert["id"])
        task = asyncio.ensure_future(self.notify(workspace, alert, event))
        self.sending.add(task)
        task.add_done_callback(self.sending.discard)

    def _chart_instrument_id(self, workspace: str, chart_id: str) -> str | None:
        entry = self.charts.entries.get(chart_id)
        if entry is not None:
            return entry.document.instrument.get("instrumentId") if entry.workspace == workspace else None
        stored = self.store.chart(chart_id)
        if stored is not None and stored["workspace"] == workspace:
            return stored["document"]["instrument"].get("instrumentId")
        return None

    def _navigation_for(self, workspace: str, alert: dict, event: dict) -> dict | None:
        target = alert.get("target")
        if not target:
            return None
        instrument_id = event["instrumentId"]
        object_id: str | None = None
        if target["kind"] == "series":
            chart_id = target.get("chartId")
            if chart_id and self._chart_instrument_id(workspace, chart_id) == instrument_id:
                object_id = f"chart:{chart_id}"
            else:
                series = target["series"]
                object_id = f"instrument:{instrument_id}/{series['timeframe']}"
                price_basis = series.get("priceBasis")
                if price_basis and price_basis != "last":
                    object_id += f";basis={price_basis}"
                import_id = series.get("importId")
                if import_id:
                    object_id += f";import={import_id}"
        elif target["kind"] == "watchlist":
            object_id = f"instrument:{instrument_id}/{target['timeframe']}"
        if object_id is None:
            return None
        return {"workspaceId": workspace, "panel": "chart.main", "state": {"objectId": object_id}}

    async def notify(self, workspace: str, alert: dict, event: dict) -> None:
        raw_title = event["alertName"] if "alertName" in event else alert.get("name")
        title = raw_title or t("Alert on {symbol}", symbol=event["symbol"])
        channels = dict(alert["channels"])
        if self.defaults_of is not None:
            defaults = self.defaults_of(workspace)
            for key in ("soundId", "soundDuration", "soundVolume"):
                if channels.get(key) is None and defaults.get(key) is not None:
                    channels[key] = defaults[key]
        navigation = self._navigation_for(workspace, alert, event)
        event["delivered"] = await self.notifier.deliver(
            channels, title, event["message"], event["id"], workspace, navigation,
        )
        if self.store.update_fired(event) > 0:
            self.publish(workspace, {"type": "fired", "event": event})
        if event["delivered"].get("mobile") == "sent" and getattr(self.notifier, "read_delivery", None) is not None:
            task = asyncio.create_task(self._track_mobile_delivery(workspace, dict(event)))
            self.tracking.add(task)
            task.add_done_callback(self.tracking.discard)

    async def _track_mobile_delivery(self, workspace: str, event: dict) -> None:
        reader = getattr(self.notifier, "read_delivery", None)
        if reader is None:
            return
        for delay in MOBILE_DELIVERY_POLL_DELAYS:
            await asyncio.sleep(delay)
            try:
                result = await reader(event["id"])
            except asyncio.CancelledError:
                raise
            except Exception:
                return
            deliveries = result.get("deliveries") if isinstance(result, dict) else None
            if not isinstance(deliveries, list) or not deliveries:
                return
            statuses = [item.get("status") for item in deliveries if isinstance(item, dict)]
            if not statuses:
                return
            if all(status in TERMINAL_DELIVERY_STATUSES for status in statuses):
                if any(status == "failed" for status in statuses):
                    updated = {**event, "delivered": {**event["delivered"], "mobile": "failed"}}
                    if self.store.update_fired(updated) > 0:
                        self.publish(workspace, {"type": "fired", "event": updated})
                return

    async def close(self) -> None:
        if self._health_task is not None and not self._health_task.done():
            self._health_task.cancel()
            await asyncio.gather(self._health_task, return_exceptions=True)
            self._health_task = None
        close_notifier = getattr(self.notifier, "close", None)
        if close_notifier is not None:
            close_notifier()
        for alert_id in list(self.running) + list(self.starting):
            self.stop(alert_id)
        if self.tracking:
            for task in list(self.tracking):
                task.cancel()
            await asyncio.gather(*list(self.tracking), return_exceptions=True)
        if self.sending:
            await asyncio.gather(*list(self.sending), return_exceptions=True)
