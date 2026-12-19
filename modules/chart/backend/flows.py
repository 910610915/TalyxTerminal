"""One chart's data flow to the frontend (``chart.chart`` stream; ).

The flow follows the chart's document: it reads the feed of the chart's series (projected
for Heikin Ashi and brick types, its own window once the user scrolled back), the chart's
indicator instances and comparisons, and puts every change on the stream in order. During a
replay (``replay.py``) the stream carries the replay's bars and indicator rows (``replay``
true) instead of the live ones; stopping sends the live state again. Indicators that read the
chart's visible range run on the range the chart last sent (``set_view``).
"""
from __future__ import annotations

import asyncio
import logging
import sys
from bisect import bisect_right

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import bars as wire_bars
from .charts import Charts, Entry
from .document import BRICK_TYPES, ChartDocument, drawing_group
from .feeds import ALL_COLUMNS, Feed, Hub, ProjectedFeed
from .feeds import empty as empty_columns
from .marketdata import now_ms
from .orderflow_alerts import timeframe_ms
from .pine import visible
from .pine.indicators import ALERT_CONDITION, Indicators
from .replay import Replay, ReplayFeed
from .signals import SignalHub, degraded_message
from .streams import Outbox
from .wire import MAX_WINDOW

PROJECTED = ("heikin_ashi", *BRICK_TYPES)
DEFAULT_VIEW = {"bars": 200}  # a chart opens on about its newest 200 bars; it sends its own range at once
VIEW_GRACE_SECONDS = 0.15     # wait briefly for the frontend's initial /charts/view before running visible-range indicators
LATE_SIGNAL_DEBOUNCE_SECONDS = 0.12
_STATUS_SEVERITY = {"deleted": 4, "not_found": 4, "disabled": 3, "error": 2, "reconnecting": 1}
LOG = logging.getLogger(__name__)


def same_series_attrs(a_series: dict | None, b_series: dict | None) -> bool:
    """Whether two Market series specs share adjustment, session scope, price basis, and import source."""
    if not a_series or not b_series:
        return False
    return (
        a_series.get("adjustment") == b_series.get("adjustment")
        and a_series.get("sessionScope") == b_series.get("sessionScope")
        and a_series.get("priceBasis") == b_series.get("priceBasis")
        and (a_series.get("importId") or None) == (b_series.get("importId") or None)
    )


def series_spec(document: ChartDocument) -> tuple:
    """What the chart's feed is: its series, projected chart type (if any) and projection."""
    projected = document.chartType in PROJECTED
    uses_projection = document.chartType in BRICK_TYPES
    return (document.series["seriesId"], document.chartType if projected else "standard",
            document.projection.model_dump_json() if uses_projection else None)


def bars_item(feed, op: str, start: int, end: int | None = None, replay: bool = False) -> dict:
    columns = feed.columns
    item = {"type": "bars", "op": op, "replay": replay,
            **{name: columns[name][start:end] for name in ("time", "closeTime", "open", "high", "low", "close",
                                                           "volume")}}
    if feed.projected:
        item["sourceTime"] = columns["sourceTime"][start:end]
    if op == "splice":
        item["start"] = start
    if op == "replace":
        item.update(priceFormat=feed.price_format, hasMoreBefore=feed.has_more_before,
                    hasMoreAfter=bool(getattr(feed, "has_more_after", False)),
                    limitReached=feed.limit_reached)
        if not feed.raw.whole.is_set():
            item["partial"] = True
        if feed.projected and feed.spec is not None:
            item["boxSize"] = feed.spec.box_size
    return item


class IndicatorBinding:
    def __init__(self, flow: ChartFlow, indicator_id: str, ref: dict, params: dict, replay: bool = False):
        self.flow, self.id, self.ref, self.params, self.replay = flow, indicator_id, ref, params, replay
        self.instance = None
        self.feed = None
        self.digest: str | None = None
        self.view: dict | None = None  # the visible range it runs on, for a script that reads it
        self.reads_signals: bool = False
        self.signal_channels: list[str] = []
        self._signal_unsubs: list = []
        self._signal_debounce: asyncio.TimerHandle | None = None
        self._pending_full_signal_refresh: bool = False
        self._degraded_sent: str | None = None
        self._signals_since: int | None = None
        self._signals_until: int | None = None
        self._resolved_ids: dict[str, str | None] = {}
        self._replay_signal_cache: dict[str, list[dict]] | None = None
        self._replay_meta: dict[str, dict] | None = None

    def __call__(self, message: dict) -> None:
        if not self.replay and self.flow.replay is not None:
            return  # the replay's rows are on the stream; stopping it sends these again
        if not self.live():
            return
        if message["op"] == "error":
            item = {"type": "indicator_error", "instanceId": self.id, "code": message["code"],
                    "message": message["message"]}
            if message.get("line"):
                item["line"] = message["line"]
            self.flow.out.put(item)
            return
        item = {"type": "indicator", "instanceId": self.id, "op": message["op"], "replay": self.replay,
                "time": message["time"], "colors": message["colors"],
                "values": {key: value for key, value in message["values"].items()
                           if not key.startswith(ALERT_CONDITION)}}  # alertcondition values are for alerts
        for key in ("meta", "behindChart", "noScale", "drawings", "drawingChanges", "barIndexOffset"):
            if key in message:
                item[key] = message[key]
        self.flow.out.put(item)

    def live(self) -> bool:
        """Still the flow's binding, on the feed the stream shows: a result that comes after an unbind or a switch is
        another series'."""
        flow = self.flow
        bindings, feed = ((flow.replay_bindings, flow.replay.feed if flow.replay is not None else None) if self.replay
                          else (flow.bindings, flow.feed))
        return flow.current and bindings.get(self.id) is self and self.feed is feed

    def _effective_view(self, feed) -> dict:
        """Clamp visible-range right bound to the last revealed bar during replay so VRVP never peeks into future."""
        view = self.flow.view
        if not self.replay or feed is None or "right" not in view:
            return view
        times = feed.columns["time"]
        if not times:
            return DEFAULT_VIEW
        last_time = times[-1]
        left = view.get("left")
        right = view.get("right")
        if left is not None and left > last_time:
            return DEFAULT_VIEW
        clamped_right = min(right, last_time) if right is not None else last_time
        margin = {"rightMargin": view["rightMargin"]} if view.get("rightMargin") else {}
        return {"left": left if left is not None else times[0], "right": clamped_right, **margin}

    async def bind(self, feed) -> None:
        self.feed = feed
        indicators, params = self.flow.indicators, self.params
        definition = indicators.catalog.definition(self.ref)
        self.digest = definition.digest
        self.view = self._effective_view(feed) if indicators.catalog.reads_view(definition) else None
        if self.view is not None:
            params = {**params, visible.VIEW: self.view}
        self.reads_signals = indicators.catalog.reads_signals(definition)
        initial_signals = None
        try:
            if self.reads_signals:
                self.signal_channels = await indicators.catalog.signal_channels(self.ref, definition, self.params)
                times = feed.columns["time"]
                since_ms = times[0] if times else None
                self._signals_since = since_ms
                if self.flow.signals is not None and self.signal_channels:
                    if self.replay:
                        all_times = feed.raw.all["time"]
                        all_closes = feed.raw.all["closeTime"]
                        full_since = all_times[0] if all_times else since_ms
                        full_until = (
                            (all_closes[-1] - 1) if (all_closes and all_closes[-1] > all_times[-1]) else all_times[-1]
                        ) if all_times else feed.raw.at
                        full_snap = await self.flow.signals.prepare_snapshot(
                            self.signal_channels, full_since, full_until, update_feed_cache=False,
                        )
                        self._replay_signal_cache = {
                            ch: list(items) for ch, items in (full_snap.get("events") or {}).items()
                        }
                        self._replay_meta = {
                            "status": dict(full_snap.get("status") or {}),
                            "channelNames": dict(full_snap.get("channelNames") or {}),
                            "aliases": dict(full_snap.get("aliases") or {}),
                        }
                        initial_signals = self._slice_replay_snapshot(None, feed.raw.at)
                    else:
                        for ch in self.signal_channels:
                            self._signal_unsubs.append(
                                await self.flow.signals.subscribe_channel(
                                    ch, lambda ev, st, nm, ref=ch: self._on_signal_event(ref, ev, st, nm),
                                )
                            )
                            self._resolved_ids[ch] = self.flow.signals.resolve_channel_ref(ch)
                        is_hist = bool(
                            getattr(feed.raw, "has_more_after", False) or getattr(feed.raw, "_historical", False)
                        )
                        closes = feed.columns.get("closeTime") or ()
                        until_ms = (closes[-1] if closes else times[-1]) if (is_hist and times) else None
                        self._signals_until = until_ms
                        initial_signals = await self.flow.signals.prepare_snapshot(
                            self.signal_channels, since_ms, until_ms, update_feed_cache=not is_hist,
                        )
                else:
                    initial_signals = {"events": {}, "status": {}, "channelNames": {}, "aliases": {}}
            self.instance = await indicators.attach(
                feed, self.ref, params, self, definition=definition, signals=initial_signals,
            )
        except BaseException:
            self._cancel_signal_debounce()
            self._pending_full_signal_refresh = False
            self._resolved_ids.clear()
            self._replay_signal_cache = None
            self._replay_meta = None
            for unsub in self._signal_unsubs:
                unsub()
            self._signal_unsubs.clear()
            raise
        if self.reads_signals and not self.replay and self.signal_channels:
            self._emit_degraded_if_needed()

    def _slice_replay_snapshot(self, after_ms: int | None, until_ms: int) -> dict:
        cache = self._replay_signal_cache or {}
        meta = self._replay_meta or {"status": {}, "channelNames": {}, "aliases": {}}
        since_ms = self._signals_since
        events: dict[str, list[dict]] = {}
        for ch, items in cache.items():
            events[ch] = [
                ev for ev in items
                if (after_ms is None or ev["time"] > after_ms)
                and ev["time"] <= until_ms
                and (since_ms is None or ev["time"] >= since_ms)
            ]
        return {
            "events": events,
            "status": dict(meta.get("status") or {}),
            "channelNames": dict(meta.get("channelNames") or {}),
            "aliases": dict(meta.get("aliases") or {}),
        }

    def stage_replay_signals(
        self,
        prev_at: int,
        stepped_at: int,
        *,
        next_open: int | None = None,
    ) -> dict | None:
        """Push incremental replay signals in ``(prev_at, stepped_at]`` into the worker BEFORE stepping bars.

        Returns the full snapshot to trigger a post-step recompute when any newly revealed signal has
        ``time < next_open`` (off-hours / overnight / lunch / weekend gap signal attributing to an
        already-executed historical bar); otherwise returns ``None`` for zero-restart incremental stepping.
        """
        if (
            not self.reads_signals
            or not self.signal_channels
            or self.instance is None
            or not self.live()
            or self._replay_signal_cache is None
        ):
            return None
        delta = self._slice_replay_snapshot(prev_at, stepped_at)
        full = self._slice_replay_snapshot(None, stepped_at)
        has_new_events = any(bool(items) for items in delta["events"].values())
        if not has_new_events:
            self.instance.signals = full
            return None
        if next_open is not None and any(
            ev["time"] < next_open
            for items in delta["events"].values()
            for ev in items
        ):
            return full
        self.flow.indicators.engine.stage_signals(self.instance, delta, full_signals=full)
        return None

    async def extend_replay_signals(self, prev_end: int, new_end: int) -> None:
        """Append newly revealed replay-window signals in ``(prev_end, new_end]`` into the replay cache."""
        if not self.reads_signals or not self.signal_channels or self.flow.signals is None or not self.replay:
            return
        if new_end <= prev_end:
            return
        extra = await self.flow.signals.prepare_snapshot(
            self.signal_channels, prev_end + 1, new_end, update_feed_cache=False,
        )
        if self._replay_signal_cache is None:
            self._replay_signal_cache = {}
        for ch, items in (extra.get("events") or {}).items():
            bucket = self._replay_signal_cache.setdefault(ch, [])
            seen = {(ev.get("id"), ev.get("time")) for ev in bucket}
            for ev in items:
                key = (ev.get("id"), ev.get("time"))
                if key not in seen:
                    seen.add(key)
                    bucket.append(ev)

    def _worst_degraded_message(self) -> str | None:
        hub = self.flow.signals
        if hub is None or not self.signal_channels:
            return None
        worst_status: str | None = None
        worst_rank = 0
        for ch in self.signal_channels:
            st = hub.status_of(ch)
            rank = _STATUS_SEVERITY.get(st, 0)
            if rank > worst_rank:
                worst_rank = rank
                worst_status = st
        return degraded_message(worst_status) if worst_status is not None else None

    def _emit_degraded_if_needed(self) -> None:
        if not self.live() or self.replay:
            return
        if self.flow.replay is not None:
            return
        msg = self._worst_degraded_message()
        if msg == self._degraded_sent:
            return
        self._degraded_sent = msg
        if msg is not None:
            self.flow.out.put({
                "type": "indicator_error",
                "instanceId": self.id,
                "code": "signal_channel_degraded",
                "message": msg,
            })
        else:
            self.flow.out.put({
                "type": "indicator_error",
                "instanceId": self.id,
                "code": "signal_channel_ok",
                "message": "",
            })

    def _push_signal_update(self, event_time: int | None, *, delta: dict | None = None) -> None:
        self._signal_debounce = None
        if self._pending_full_signal_refresh:
            event_time = None
            delta = None
            self._pending_full_signal_refresh = False
        if not self.live() or self.instance is None or self.flow.signals is None:
            return
        times = self.feed.columns["time"] if self.feed is not None else []
        since_ms = times[0] if times else None
        snapshot = self.flow.signals.current_snapshot(self.signal_channels, since_ms, None)
        self.flow.indicators.engine.update_signals(
            self.instance, snapshot, event_time=event_time, delta=delta,
        )

    def _on_signal_event(self, ref: str, event: dict | None, status: str, _name: str) -> None:
        if not self.live() or self.instance is None or self.replay:
            return
        if self.feed is not None and getattr(self.feed.raw, "has_more_after", False):
            return
        prev_degraded = self._degraded_sent
        self._emit_degraded_if_needed()
        hub = self.flow.signals
        if event is None:
            prev_resolved = self._resolved_ids.get(ref)
            next_resolved = hub.resolve_channel_ref(ref) if hub is not None else None
            self._resolved_ids[ref] = next_resolved
            if next_resolved != prev_resolved:
                if next_resolved is not None:
                    self.flow.spawn(self.refresh_window_signals())
                else:
                    self._schedule_signal_debounce()
                return
            if prev_degraded is not None and self._degraded_sent is None:
                self.flow.spawn(self.refresh_window_signals())
                return
            # Propagate degraded status, renames, or record clears to SignalContext (coalesced).
            self._schedule_signal_debounce()
            return
        event_time = int(event["time"])
        forming = None if (self.feed is None or self.feed.projected) else self.feed.forming
        if forming is not None and event_time >= forming["time"]:
            if self._pending_full_signal_refresh:
                self._cancel_signal_debounce()
                self._push_signal_update(None)
            else:
                delta = hub.delta_snapshot(self.signal_channels, ref, event) if hub is not None else None
                self._push_signal_update(event_time, delta=delta)
        else:
            # Closed market (forming is None), projected chart, or historical late arrival:
            # coalesce bursts over a fixed 120ms window so 50 off-hours signals trigger 1 recompute.
            self._schedule_signal_debounce()

    def _cancel_signal_debounce(self) -> None:
        if self._signal_debounce is not None:
            self._signal_debounce.cancel()
            self._signal_debounce = None

    def _schedule_signal_debounce(self) -> None:
        self._pending_full_signal_refresh = True
        if self._signal_debounce is not None:
            return
        loop = asyncio.get_running_loop()
        self._signal_debounce = loop.call_later(
            LATE_SIGNAL_DEBOUNCE_SECONDS, self._push_signal_update, None,
        )

    async def reload_signals_for_retry(self) -> None:
        """Refresh window signals into ``instance.signals`` right before an explicit indicator retry."""
        if not self.reads_signals or not self.signal_channels or self.instance is None or self.flow.signals is None:
            return
        if not self.live() or self.feed is None:
            return
        times = self.feed.columns["time"]
        since_ms = times[0] if times else None
        self._signals_since = since_ms
        if self.replay:
            all_times = self.feed.raw.all["time"]
            all_closes = self.feed.raw.all["closeTime"]
            full_since = all_times[0] if all_times else since_ms
            full_until = (
                (all_closes[-1] - 1) if (all_closes and all_closes[-1] > all_times[-1]) else all_times[-1]
            ) if all_times else self.feed.raw.at
            full_snap = await self.flow.signals.prepare_snapshot(
                self.signal_channels, full_since, full_until, update_feed_cache=False,
            )
            self._replay_signal_cache = {
                ch: list(items) for ch, items in (full_snap.get("events") or {}).items()
            }
            self._replay_meta = {
                "status": dict(full_snap.get("status") or {}),
                "channelNames": dict(full_snap.get("channelNames") or {}),
                "aliases": dict(full_snap.get("aliases") or {}),
            }
            snapshot = self._slice_replay_snapshot(None, self.feed.raw.at)
        else:
            is_hist = bool(getattr(self.feed.raw, "has_more_after", False) or getattr(self.feed.raw, "_historical", False))
            closes = self.feed.columns.get("closeTime") or ()
            until_ms = (closes[-1] if closes else times[-1]) if (is_hist and times) else None
            self._signals_until = until_ms
            snapshot = await self.flow.signals.prepare_snapshot(
                self.signal_channels, since_ms, until_ms, update_feed_cache=not is_hist,
            )
        if self.live() and self.instance is not None:
            self._cancel_signal_debounce()
            self._pending_full_signal_refresh = False
            self.instance.signals = snapshot

    async def refresh_window_signals(self) -> None:
        """Reload historical signals after a backfill, channel recovery, or name rebind."""
        if not self.reads_signals or not self.signal_channels or self.instance is None or self.flow.signals is None:
            return
        if not self.live() or self.feed is None:
            return
        times = self.feed.columns["time"]
        closes = self.feed.columns.get("closeTime") or ()
        since_ms = times[0] if times else None
        is_hist = bool(getattr(self.feed.raw, "has_more_after", False) or getattr(self.feed.raw, "_historical", False))
        until_ms = self.feed.raw.at if self.replay else ((closes[-1] if closes else times[-1]) if (is_hist and times) else None)
        self._signals_since = since_ms
        self._signals_until = until_ms
        snapshot = await self.flow.signals.prepare_snapshot(
            self.signal_channels, since_ms, until_ms, update_feed_cache=not self.replay and not is_hist,
        )
        if self.live() and self.instance is not None:
            self._cancel_signal_debounce()
            self._pending_full_signal_refresh = False
            self.flow.indicators.engine.update_signals(self.instance, snapshot, event_time=None)

    def unbind(self) -> None:
        self._cancel_signal_debounce()
        self._pending_full_signal_refresh = False
        self._resolved_ids.clear()
        self._replay_signal_cache = None
        self._replay_meta = None
        for unsub in self._signal_unsubs:
            unsub()
        self._signal_unsubs.clear()
        self._degraded_sent = None
        if self.instance is not None:
            self.flow.indicators.detach(self.feed, self.instance, self)
            self.instance = None

    def resend(self) -> None:
        """The instance's current output again (after a replay), including any forming bar."""
        instance = self.instance
        if instance is None:
            return
        if instance.output is not None:
            self(instance.replace())
            forming = instance.output.get("forming")
            if forming is not None:
                self(forming)
        elif instance.error is not None:
            self(instance.error)
        if self.reads_signals and not self.replay and self.signal_channels:
            self._degraded_sent = None
            self._emit_degraded_if_needed()


class ComparisonBinding:
    """A comparison symbol's closes at the main bars' times (the last bar opened at or before)."""

    def __init__(self, flow: ChartFlow, comparison: dict):
        self.flow, self.id, self.comparison = flow, comparison["id"], comparison
        self.feed: Feed | None = None
        self._window_columns: dict | None = None
        self._window_range: tuple[int, int] | None = None
        self._sync_task: asyncio.Task | None = None

    def values(self, times: list[int], closes: list[int] | None = None) -> list[float | None]:
        own = self._window_columns if self._window_columns is not None else self.feed.columns
        own_times = own["time"]
        own_closes = own.get("closeTime") or ()
        replay = self.flow.replay
        if replay is None:
            result = []
            for time in times:
                index = bisect_right(own_times, time) - 1
                result.append(own["close"][index] if index >= 0 else None)
            return result
        cutoff = replay.raw.at
        result = []
        for idx, time in enumerate(times):
            bar_close = closes[idx] if closes is not None and idx < len(closes) else time
            bar_end = (bar_close - 1) if bar_close > time else time
            limit = min(bar_end, cutoff)
            index = bisect_right(own_times, time) - 1
            while index >= 0:
                comp_open = own_times[index]
                comp_close = own_closes[index] if index < len(own_closes) else comp_open
                comp_end = (comp_close - 1) if comp_close > comp_open else comp_open
                if comp_end <= limit:
                    break
                index -= 1
            result.append(own["close"][index] if index >= 0 else None)
        return result

    def forming_value(self, time: int, close_time: int | None = None) -> float | None:
        if self.flow.replay is not None:
            return self.values([time], [close_time] if close_time is not None else None)[0]
        forming = self.feed.forming
        if forming is not None and forming["time"] <= time:
            return forming["close"]
        return self.values([time])[0]

    def replace(self) -> None:
        if not self.flow.current or self.feed is None or not self.feed.ready.is_set() or not self.flow.shown.ready.is_set():
            return
        main = self.flow.shown.columns
        self.flow.out.put({"type": "comparison", "comparisonId": self.id, "op": "replace", "time": main["time"],
                           "value": self.values(main["time"], main.get("closeTime")), "priceFormat": self.feed.price_format})

    def main_appended(self, start: int) -> None:
        if not self.flow.current or self.feed is None or not self.feed.ready.is_set():
            return
        main = self.flow.shown.columns
        times = main["time"][start:]
        closes = main["closeTime"][start:] if "closeTime" in main else None
        self.flow.out.put({"type": "comparison", "comparisonId": self.id, "op": "append", "time": times,
                           "value": self.values(times, closes)})

    def latest(self, *, allow_replay: bool = False) -> None:
        if not self.flow.current or (self.flow.replay is not None and not allow_replay):
            return
        main = self.flow.shown
        forming = None if main.projected else main.forming
        if forming is not None:
            time = forming["time"]
            close_time = forming.get("closeTime")
        elif main.columns["time"]:
            time = main.columns["time"][-1]
            close_time = main.columns["closeTime"][-1] if main.columns.get("closeTime") else None
        else:
            return
        if self.feed is not None and self.feed.ready.is_set():
            self.flow.out.put({"type": "comparison", "comparisonId": self.id, "op": "update", "time": [time],
                               "value": [self.forming_value(time, close_time)]})

    # listener on the comparison's own feed
    def on_replaced(self, feed) -> None:
        self.replace()
        replay = self.flow.replay
        if replay is not None and not replay.feed.projected and replay.raw.forming is not None:
            self.latest(allow_replay=True)
        self.schedule_sync_window()

    def _main_is_historical(self) -> bool:
        feed = self.flow.feed
        if feed is None:
            return False
        raw = feed.raw
        return bool(getattr(raw, "has_more_after", False) or getattr(raw, "_historical", False))

    def on_appended(self, feed, count: int) -> None:
        replay = self.flow.replay
        if replay is not None:
            if count <= 0 or not feed.columns["time"]:
                return
            first_new_open = feed.columns["time"][-count]
            if first_new_open > replay.raw.at:
                return
        elif self._main_is_historical():
            return
        self.replace()

    def on_forming(self, feed) -> None:
        if self.flow.replay is None and not self._main_is_historical():
            self.latest()

    def on_spliced(self, feed, start: int) -> None:
        pass

    def on_status(self, feed) -> None:
        pass

    def on_format(self, feed) -> None:
        self.replace()

    def schedule_sync_window(self) -> None:
        if self.flow._closed or self.feed is None:
            return
        if self._sync_task is not None and not self._sync_task.done():
            self._sync_task.cancel()
        self._sync_task = self.flow.spawn(self.sync_window())

    async def sync_window(self) -> None:
        """Read bounded historical comparison bars when the chart window extends before the shared
        live comparison feed or sits on a historical/replay slice, never mutating the shared feed."""
        if self.flow._closed or self.feed is None or not self.feed.ready.is_set():
            return
        main = self.flow.shown
        if main is None or not main.ready.is_set():
            return
        replay = self.flow.replay
        if replay is not None:
            src_times = replay.raw.all["time"]
            src_closes = replay.raw.all.get("closeTime") or ()
        else:
            src_times = main.columns["time"]
            src_closes = main.columns.get("closeTime") or ()
        if not src_times:
            return
        w_start = src_times[0]
        w_end = src_closes[-1] if src_closes else src_times[-1]
        is_hist = bool(getattr(main.raw, "has_more_after", False) or getattr(main.raw, "_historical", False))
        live_times = self.feed.columns["time"]
        live_closes = self.feed.columns.get("closeTime") or ()
        live_end = live_closes[-1] if live_closes else (live_times[-1] if live_times else None)
        live_covers = (
            bool(live_times)
            and live_times[0] <= w_start
            and (not is_hist)
            and (replay is None or (live_end is not None and live_end >= w_end))
        )
        if live_covers:
            if self._window_columns is not None:
                self._window_columns = None
                self._window_range = None
                self.replace()
            return
        if self._window_range == (w_start, w_end):
            return
        collected = empty_columns()
        before = w_end + 1
        has_more = True
        failed = False
        while len(collected["time"]) < MAX_WINDOW and has_more:
            if collected["time"] and collected["time"][0] <= w_start:
                break
            limit = min(10_000, MAX_WINDOW - len(collected["time"]))
            try:
                page = await self.flow.hub.market.older(
                    self.comparison["instrument"], self.comparison["series"], before, limit,
                )
            except ContractError:
                failed = True
                break
            batch = await asyncio.to_thread(wire_bars.columns, page["columns"])
            if not batch["time"]:
                break
            for name in ALL_COLUMNS:
                collected[name][:0] = batch[name]
            before = batch["time"][0]
            has_more = bool(page.get("hasMoreBefore", False))
        if self.flow._closed or self.feed is None:
            return
        if collected["time"]:
            self._window_columns = collected
            self._window_range = (w_start, w_end)
            self.replace()
        elif not failed and (not live_times or live_times[0] > w_end):
            self._window_columns = collected
            self._window_range = (w_start, w_end)
            self.replace()
        elif not failed and self._window_columns is not None:
            self._window_columns = None
            self._window_range = None
            self.replace()

    async def bind(self) -> None:
        self.feed = await self.flow.hub.acquire(self.comparison["instrument"], self.comparison["series"])
        self.feed.listeners.append(self)
        self.replace()
        self.schedule_sync_window()

    async def unbind(self) -> None:
        if self._sync_task is not None and not self._sync_task.done():
            self._sync_task.cancel()
        self._sync_task = None
        self._window_columns = None
        self._window_range = None
        if self.feed is not None:
            self.feed.listeners.remove(self)
            await self.flow.hub.release(self.feed)
            self.feed = None


class ChartFlow:
    _view_grace: asyncio.Task | None = None
    _pinned_box_size: float | None = None

    def __init__(self, charts: Charts, hub: Hub, indicators: Indicators, workspace: str, chart_id: str, *,
                 signals: SignalHub | None = None):
        self.charts, self.hub, self.indicators, self.signals = charts, hub, indicators, signals
        self.workspace, self.chart_id = workspace, chart_id
        self.out = Outbox()
        self.feed: Feed | ProjectedFeed | None = None
        self.feed_spec: tuple | None = None
        # The spec and revision of the newest series change on the stream. Its document goes out at once and its feed
        # follows, so until the feed is switched for that revision, what the old feed sends stays off the stream.
        self.wanted_spec: tuple | None = None
        self.wanted_revision: int = 0
        self.feed_revision: int = 0
        self.replaced_sent: bool = False
        self.latest_document: ChartDocument | None = None
        self.latest_revision: int = 0
        self.reload_requested: bool = False
        self.extended = False
        self._pinned_box_size: float | None = None
        self.bindings: dict[str, IndicatorBinding] = {}
        self.comparisons: dict[str, ComparisonBinding] = {}
        self.lock = asyncio.Lock()
        self.unlisten = None
        self.document: ChartDocument | None = None
        self._closed = False
        self._tasks: set[asyncio.Task] = set()
        self.following: asyncio.Task | None = None
        self._acquire_task: asyncio.Task | None = None
        self.replay: Replay | None = None
        self.replay_bindings: dict[str, IndicatorBinding] = {}
        self._pending_replay: tuple[str, int, ReplayFeed | None] | None = None
        self._instrument_switched: bool = False
        self.view: dict = DEFAULT_VIEW
        self._view_received: bool = False
        self._view_grace: asyncio.Task | None = None
        self.viewing: asyncio.Task | None = None
        self.failure: str | None = None  # why the document's bars did not open (its chart type, Market), while they have not

    @property
    def current(self) -> bool:
        return (self.feed is not None
                and self.feed_spec == self.wanted_spec
                and self.feed_revision == self.wanted_revision)

    @property
    def shown(self):
        """The feed whose bars are on the stream: the replay's while replaying."""
        return self.replay.feed if self.replay is not None else self.feed

    def start(self) -> None:
        """The document goes out at once; bars, indicators and comparisons follow as they arrive."""
        entry = self.charts.entry(self.workspace, self.chart_id)
        self.latest_document = entry.document
        self.latest_revision = entry.revision
        self.wanted_spec = series_spec(entry.document)
        self.wanted_revision = entry.revision
        self.replaced_sent = False
        self.out.put(self.document_item(entry))
        self.out.put(self.replay_item())
        self.unlisten = self.charts.listen(self.chart_id, self.document_changed)
        self.schedule_follow()

    def document_item(self, entry: Entry) -> dict:
        return {"type": "document", "revision": entry.revision,
                "document": entry.document.for_view(),
                "drawingGroup": drawing_group(entry.document), "canUndo": bool(entry.undo),
                "canRedo": bool(entry.redo)}

    def document_changed(self, entry: Entry, previous: ChartDocument) -> None:
        spec = series_spec(entry.document)
        if entry.document.instrument.get("instrumentId") != previous.instrument.get("instrumentId"):
            self._pending_replay = None
            self._instrument_switched = True
        if spec != self.wanted_spec:
            self.wanted_spec = spec
            self.wanted_revision = entry.revision
            self.replaced_sent = False
            if self._acquire_task is not None and not self._acquire_task.done():
                self._acquire_task.cancel()
        self.latest_document = entry.document
        self.latest_revision = entry.revision
        self.out.put(self.document_item(entry))
        self.schedule_follow()

    def reload_indicators(self) -> None:
        """Re-check user indicator code digests and rebind any changed indicator instances."""
        if self.latest_document is not None and not self._closed:
            self.reload_requested = True
            self.schedule_follow()

    def schedule_follow(self) -> None:
        """One coalescing follower task tracks the newest document instead of piling up stale switches on the lock."""
        if not self._closed and (self.following is None or self.following.done()):
            self.following = self.spawn(self.follow_latest())

    def spawn(self, work) -> asyncio.Task:
        """Following runs beside the stream; a failure shows as the series' ``failed`` status."""
        async def run():
            try:
                await work
            except ContractError as error:
                self.failed(error.code, error.message)
            except Exception as error:  # noqa: BLE001 -- the reader must hear why nothing comes
                LOG.exception("Chart %s could not follow its document", self.chart_id)
                self.failed("unavailable", str(error))
        task = asyncio.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(lambda done: (self._tasks.discard(done), work.close()))
        return task

    def failed(self, code: str, message: str) -> None:
        if self.feed is None:
            self.failure = message
        self.out.put({"type": "status", "state": "failed", "since": now_ms(), "problem": {"code": code, "message": message}})

    def no_feed(self) -> ContractError:
        """Scrolling back or replaying a chart whose bars are not open: why they are not, when they failed."""
        if self.failure is not None:
            return ContractError("unavailable", t("The chart's bars did not open: {reason}", reason=self.failure))
        return ContractError("unavailable", t("The chart's bars are still opening"))

    # ── following the document ──

    async def follow_latest(self) -> None:
        while not self._closed:
            document = self.latest_document
            revision = self.latest_revision
            wanted_revision = self.wanted_revision
            self.reload_requested = False
            if document is None:
                return
            try:
                async with self.lock:
                    if self._closed:
                        return
                    prev_document = self.document
                    self.document = document
                    inst_switched = self._instrument_switched
                    self._instrument_switched = False
                    spec = series_spec(document)
                    inst_id = document.instrument.get("instrumentId")
                    if spec != self.feed_spec:
                        if (
                            not inst_switched
                            and self.replay is not None
                            and prev_document is not None
                            and prev_document.instrument.get("instrumentId") == inst_id
                        ):
                            self._pending_replay = (inst_id, self.replay.raw.at, self.replay.raw)
                            self.end_replay(announce=False, preserve_pending=True)
                        elif not inst_switched and self._pending_replay is not None and self._pending_replay[0] == inst_id:
                            pass  # keep pending replay across superseded switches on the same instrument
                        else:
                            self.end_replay(announce=True)  # another instrument ends the replay
                        pending = self._pending_replay
                        self._pinned_box_size = None
                        if spec[0] != (self.feed_spec or (None,))[0]:
                            self.extended = False  # a new series starts from the shared window
                        if not await self.switch_feed(document, spec, wanted_revision, suppress_emit=pending is not None):
                            if self._pending_replay is not None and (
                                self._instrument_switched
                                or self.latest_document is None
                                or self.latest_document.instrument.get("instrumentId") != self._pending_replay[0]
                            ):
                                self._pending_replay = None
                                self.out.put(self.replay_item())
                            continue
                        if self._pending_replay is not None:
                            _, saved_replay_at, saved_sub_raw = self._pending_replay
                            self._pending_replay = None
                            await self._restore_replay_after_switch(document, saved_replay_at, saved_sub_raw)
                    elif self.feed_revision != wanted_revision:
                        # A -> B -> A coalesced before leaving A: the frontend reset on the new revision,
                        # so re-emit the window (preserving same-instrument replay), indicator and comparison snapshots.
                        self.feed_revision = wanted_revision
                        if inst_switched:
                            self.end_replay(announce=True)
                        if self.replay is not None:
                            self._emit_replay_snapshot(self.replay)
                            for binding in self.replay_bindings.values():
                                binding.resend()
                        elif not inst_switched and self._pending_replay is not None and self._pending_replay[0] == inst_id:
                            _, saved_replay_at, saved_sub_raw = self._pending_replay
                            self._pending_replay = None
                            await self._restore_replay_after_switch(document, saved_replay_at, saved_sub_raw)
                        else:
                            self._pending_replay = None
                            self.replaced_sent = False
                            if self.current and self.feed is not None:
                                await self.feed.raw.retry()
                            if self.current and self.feed is not None and self.feed.ready.is_set() and not self.replaced_sent:
                                self.on_replaced(self.feed)
                                for binding in self.bindings.values():
                                    binding.resend()
                            if self.current and self.feed is not None and self.feed.status is not None:
                                self.on_status(self.feed)
                    # Only attach indicators once the feed has its first replace so ChartFlow.lock never blocks
                    # on feed.ready.wait(); on_replaced schedules follow_latest() as soon as the feed is ready.
                    if self.feed is not None and self.feed.ready.is_set() and self.current:
                        await self.follow_indicators(document)
                    if self.replay is not None:
                        await self.follow_indicators(document, replay=True)
                    await self.follow_comparisons(document)
            except ContractError as error:
                if self.latest_revision == revision:
                    if self._pending_replay is not None:
                        self._pending_replay = None
                        self.out.put(self.replay_item())
                    self.failed(error.code, error.message)
                    return
            except Exception as error:  # noqa: BLE001 -- the reader must hear why nothing comes
                if self.latest_revision == revision:
                    LOG.exception("Chart %s could not follow its document", self.chart_id)
                    if self._pending_replay is not None:
                        self._pending_replay = None
                        self.out.put(self.replay_item())
                    self.failed("unavailable", str(error))
                    return
            if self.latest_revision == revision and not self.reload_requested:
                return

    def _stash_pending_replay_if_superseded(
        self,
        document: ChartDocument,
        saved_at: int,
        saved_sub_raw: ReplayFeed | None,
    ) -> None:
        inst_id = document.instrument.get("instrumentId")
        latest_inst = self.latest_document.instrument.get("instrumentId") if self.latest_document is not None else None
        if not self._instrument_switched and inst_id and latest_inst == inst_id:
            self._pending_replay = (inst_id, saved_at, saved_sub_raw)
        else:
            self.out.put(self.replay_item())

    def _emit_replay_snapshot(self, replay: Replay) -> None:
        """Emit bars, replay state, forming bar (when non-projected), and aligned comparisons in safe frontend order."""
        self.replaced_sent = True
        self.out.put(bars_item(replay.feed, "replace", 0, replay=True))
        self.out.put(self.replay_item())
        if not replay.feed.projected and replay.raw.forming is not None:
            self.out.put({"type": "update", "replay": True, "bar": replay.raw.forming})
        for binding in self.comparisons.values():
            binding.replace()
            if not replay.feed.projected and replay.raw.forming is not None:
                binding.latest(allow_replay=True)

    def _effective_projection(self, document: ChartDocument) -> dict | None:
        if document.chartType not in PROJECTED:
            return None
        proj = document.projection.model_dump()
        if (
            self._pinned_box_size is not None
            and proj.get("boxSize") is None
            and document.chartType in BRICK_TYPES
        ):
            proj["boxSize"] = self._pinned_box_size
        return proj

    def _pin_box_size_if_needed(self) -> None:
        """Freeze auto-resolved brick box size before switching a brick chart to a private sliding feed."""
        if (
            self._pinned_box_size is None
            and self.feed is not None
            and getattr(self.feed, "projected", False)
            and getattr(self.feed, "spec", None) is not None
            and self.document is not None
            and getattr(self.document, "chartType", None) in BRICK_TYPES
            and self.document.projection.boxSize is None
        ):
            self._pinned_box_size = self.feed.spec.box_size

    async def _restore_replay_after_switch(
        self,
        document: ChartDocument,
        saved_at: int,
        saved_sub_raw: ReplayFeed | None,
    ) -> None:
        """Keep replay active across timeframe / adjustment / chartType switches on the same instrument,
        jumping directly to ``saved_at`` when it lies outside the live window."""
        if self.feed is None or not self.current:
            self._stash_pending_replay_if_superseded(document, saved_at, saved_sub_raw)
            return
        base = self.feed.raw
        try:
            await base.wait_whole(latest_rows=1)
        except ContractError:
            if not self.current or self.feed is None or self.feed.raw is not base:
                self._stash_pending_replay_if_superseded(document, saved_at, saved_sub_raw)
                return
            self.out.put(self.replay_item())
            if self.feed.status is not None:
                self.on_status(self.feed)
            return
        if not self.current or self.feed is None or self.feed.raw is not base:
            self._stash_pending_replay_if_superseded(document, saved_at, saved_sub_raw)
            return
        out_of_window = (
            not base.columns["time"]
            or saved_at < base.columns["time"][0]
            or (getattr(base, "has_more_after", False) and saved_at > base.columns["time"][-1])
        )
        if out_of_window and (base.has_more_before or getattr(base, "has_more_after", False)):
            self._pin_box_size_if_needed()
            if not self.extended:
                self.extended = True
                if await self.switch_feed(
                    document, self.feed_spec, self.feed_revision, suppress_emit=True, skip_subscribe=True,
                ) and self.current and self.feed is not None:
                    base = self.feed.raw
                else:
                    self._stash_pending_replay_if_superseded(document, saved_at, saved_sub_raw)
                    return
            if not self.current or self.feed is None or self.feed.raw is not base:
                self._stash_pending_replay_if_superseded(document, saved_at, saved_sub_raw)
                return
            try:
                await base.jump_to(saved_at)
            except ContractError as exc:
                LOG.debug("Could not jump %s to replay time %d: %s", base.key, saved_at, exc.message)
        if not self.current or self.feed is None or self.feed.raw is not base:
            self._stash_pending_replay_if_superseded(document, saved_at, saved_sub_raw)
            return
        if not base.columns["time"] or saved_at < base.columns["time"][0]:
            self.out.put(self.replay_item())
            if self.feed.ready.is_set() and not self.replaced_sent:
                self.on_replaced(self.feed)
            if self.feed.status is not None:
                self.on_status(self.feed)
            return
        sub_source: ReplayFeed | None = None
        if saved_sub_raw is not None and same_series_attrs(base.series, saved_sub_raw.series):
            prev_tf_ms = timeframe_ms(saved_sub_raw.series.get("timeframe"))
            next_tf_ms = timeframe_ms(base.series.get("timeframe"))
            if prev_tf_ms is not None and next_tf_ms is not None and prev_tf_ms < next_tf_ms:
                sub_source = saved_sub_raw
        replay = Replay(
            base,
            saved_at,
            document.chartType,
            self._effective_projection(document),
            clock_ms=saved_at,
            sub_source=sub_source,
        )
        await replay.open()
        replay.feed.listeners.append(ReplayListener(self))
        self.replay = replay
        self._emit_replay_snapshot(replay)
        for comp in self.comparisons.values():
            comp.schedule_sync_window()

    async def switch_feed(
        self,
        document: ChartDocument,
        spec: tuple,
        wanted_revision: int,
        *,
        suppress_emit: bool = False,
        skip_subscribe: bool = False,
    ) -> bool:
        """The old feed is let go of whether or not the new one opens: a failed switch leaves no feed,
        and the next document switches from none. It is released after the new one is held, which
        may share its raw feed. Returns False when superseded by a newer spec while acquiring."""
        old, self.feed, self.feed_spec, self.feed_revision = self.feed, None, None, 0
        self.replaced_sent = False
        for binding in self.bindings.values():
            binding.unbind()
        self.bindings.clear()
        if old is not None:
            old.listeners.remove(self)
        acquire_task = asyncio.create_task(self.hub.acquire(
            document.instrument, document.series, window_of=self.chart_id if self.extended else None,
            chart_type=document.chartType,
            projection=self._effective_projection(document),
            skip_subscribe=skip_subscribe))
        self._acquire_task = acquire_task
        new_feed: Feed | ProjectedFeed | None = None
        superseded = False
        try:
            if self.wanted_spec != spec and not acquire_task.done():
                acquire_task.cancel()
            new_feed = await acquire_task
        except asyncio.CancelledError:
            current_task = asyncio.current_task()
            outer_cancelling = self._closed or (current_task is not None and current_task.cancelling() > 0)
            if not acquire_task.done():
                acquire_task.cancel()
                try:
                    new_feed = await acquire_task
                except BaseException:
                    new_feed = None
            elif not acquire_task.cancelled() and acquire_task.exception() is None:
                new_feed = acquire_task.result()
            if new_feed is not None:
                await self.hub.release(new_feed)
                new_feed = None
            if outer_cancelling:
                raise
            superseded = True
        finally:
            if self._acquire_task is acquire_task:
                self._acquire_task = None
            if old is not None:
                await self.hub.release(old)
        if superseded or self._closed or self.wanted_spec != spec:
            if new_feed is not None:
                await self.hub.release(new_feed)
            return False
        self.feed = new_feed
        self.feed_spec, self.feed_revision, self.failure = spec, wanted_revision, None
        self.feed.listeners.append(self)
        if self.current and not skip_subscribe:
            base = self.feed.raw
            await base.retry()  # opening a chart on a failed series is the user's retry
        if self.current and not suppress_emit and self.feed.ready.is_set() and not self.replaced_sent:
            self.on_replaced(self.feed)
        if self.current and not suppress_emit and self.feed.status is not None:
            self.on_status(self.feed)
        return True

    def _current_digest(self, ref: dict) -> str | None:
        try:
            return self.indicators.catalog.definition(ref).digest
        except ContractError:
            return None

    async def follow_indicators(self, document: ChartDocument, replay: bool = False) -> None:
        bindings, feed = (self.replay_bindings, self.replay.feed) if replay else (self.bindings, self.feed)
        wanted = {item.id: (item.definition.model_dump(), item.params) for item in document.indicators}
        for indicator_id in [
            key for key, binding in bindings.items()
            if wanted.get(key) != (binding.ref, binding.params)
            or (binding.ref.get("source") == "user" and binding.digest != self._current_digest(binding.ref))
        ]:
            bindings.pop(indicator_id).unbind()
        for indicator_id, (ref, params) in wanted.items():
            if indicator_id not in bindings:
                if not replay and not self._view_received:
                    try:
                        defn = self.indicators.catalog.definition(ref)
                    except ContractError:
                        defn = None
                    if defn is not None and self.indicators.catalog.reads_view(defn):
                        self._schedule_view_grace()
                        continue
                binding = bindings[indicator_id] = IndicatorBinding(self, indicator_id, ref, params, replay)
                try:
                    await binding.bind(feed)
                    err = getattr(binding.instance, "error", None)
                    if err is not None and err.get("code") not in (
                        "worker_restarted", "symbol_not_covered", "source_disabled", "source_uninstalled"
                    ):
                        await self.indicators.retry(feed, binding.instance)
                except ContractError as error:  # a definition that is gone fails only itself
                    self.out.put({"type": "indicator_error", "instanceId": indicator_id, "code": error.code,
                                  "message": error.message})

    async def retry_indicator(self, instance_id: str | None = None) -> None:
        """Recompute one indicator (or all indicators when ``instance_id`` is None) on this chart."""
        async with self.lock:
            if self._closed or self.document is None:
                raise self.no_feed()
            targets = [item for item in self.document.indicators if instance_id is None or item.id == instance_id]
            if instance_id is not None and not targets:
                raise ContractError("not_found", t("No indicator {id} on this chart", id=instance_id))
            replay = self.replay is not None
            feed = self.replay.feed if replay else self.feed
            bindings = self.replay_bindings if replay else self.bindings
            if feed is None:
                raise self.no_feed()
            if not feed.ready.is_set() or (not replay and not feed.raw.columns["time"] and feed.raw.fill_problem is not None):
                if not replay:
                    await feed.raw.retry()
                return
            for item in targets:
                binding = bindings.get(item.id)
                ref = item.definition.model_dump()
                current_digest = self._current_digest(ref)
                same = (
                    binding is not None
                    and binding.instance is not None
                    and binding.feed is feed
                    and binding.ref == ref
                    and binding.params == item.params
                    and (ref.get("source") != "user" or binding.digest == current_digest)
                )
                if same:
                    if binding.reads_signals and binding.signal_channels and self.signals is not None:
                        await binding.reload_signals_for_retry()
                    await self.indicators.retry(feed, binding.instance)
                    if binding.reads_signals and not replay and binding.signal_channels:
                        binding._degraded_sent = None
                        binding._emit_degraded_if_needed()
                    continue
                if binding is not None:
                    bindings.pop(item.id, None)
                    binding.unbind()
                fresh = bindings[item.id] = IndicatorBinding(self, item.id, ref, item.params, replay)
                try:
                    await fresh.bind(feed)
                    err = getattr(fresh.instance, "error", None)
                    if err is not None and err.get("code") not in (
                        "worker_restarted", "symbol_not_covered", "source_disabled", "source_uninstalled"
                    ):
                        await self.indicators.retry(feed, fresh.instance)
                except ContractError as error:
                    self.out.put({"type": "indicator_error", "instanceId": item.id, "code": error.code,
                                  "message": error.message})

    def _schedule_view_grace(self) -> None:
        if self._view_grace is not None and not self._view_grace.done():
            return

        async def fallback():
            await asyncio.sleep(VIEW_GRACE_SECONDS)
            if not self._closed and not self._view_received:
                self._view_received = True
                self.reload_requested = True
                self.schedule_follow()

        self._view_grace = self.spawn(fallback())

    async def follow_comparisons(self, document: ChartDocument) -> None:
        wanted = {item.id: item.model_dump() for item in document.comparisons}
        for comparison_id in [key for key, binding in self.comparisons.items()
                              if key not in wanted or wanted[key]["series"] != binding.comparison["series"]]:
            await self.comparisons.pop(comparison_id).unbind()
        for comparison_id, comparison in wanted.items():
            if comparison_id not in self.comparisons:
                binding = ComparisonBinding(self, comparison)
                await binding.bind()
                self.comparisons[comparison_id] = binding

    # ── replay ──

    async def start_replay(
        self,
        at: int,
        *,
        clock_ms: int | None = None,
        sub_source: ReplayFeed | None = None,
    ) -> ReplayFeed:
        async with self.lock:
            if not self.current:
                raise self.no_feed()
            base = self.feed.raw
            await base.wait_whole(latest_rows=1)
            if not base.columns["time"]:
                raise ContractError("unavailable", t("There are no closed bars to replay"))
            target_time = clock_ms if clock_ms is not None else at
            out_of_window = (
                target_time < base.columns["time"][0]
                or (getattr(base, "has_more_after", False) and target_time > base.columns["time"][-1])
            )
            if out_of_window and (base.has_more_before or getattr(base, "has_more_after", False)):
                self._pin_box_size_if_needed()
                if not self.extended:
                    self.extended = True
                    switched = await self.switch_feed(
                        self.document, self.feed_spec, self.feed_revision, suppress_emit=True, skip_subscribe=True,
                    )
                    if not switched or not self.current or self.feed is None:
                        raise self.no_feed()
                    base = self.feed.raw
                await base.jump_to(target_time)
            if not base.columns["time"] or target_time < base.columns["time"][0]:
                raise ContractError("invalid_input", t("Backfill the chart to the replay date first"))
            self.end_replay()
            document = self.document
            replay = Replay(
                base,
                at,
                document.chartType,
                self._effective_projection(document),
                clock_ms=clock_ms,
                sub_source=sub_source,
            )
            await replay.open()
            replay.feed.listeners.append(ReplayListener(self))
            self.replay = replay
            self._emit_replay_snapshot(replay)
            await self.follow_indicators(document, replay=True)
            for comp in self.comparisons.values():
                comp.schedule_sync_window()
            return replay.raw

    async def _maybe_extend_replay_future(self, min_remaining: int) -> None:
        """Auto-extend replay forward when stepping near the end of the loaded historical buffer,
        advancing signal, derived, and comparison caches in lockstep."""
        if self.replay is None:
            return
        raw = self.replay.raw
        if not getattr(raw, "has_more_after", False) or not raw.all["time"]:
            return
        remaining = len(raw.all["time"]) - raw.shown
        threshold = max(min_remaining, 500)
        if remaining > threshold:
            return
        prev_end = (raw.all["closeTime"][-1] if raw.all.get("closeTime") else raw.all["time"][-1])
        batch_size = max(10_000, min_remaining + 1_000)
        newer_cols, has_more_after = await raw.base._fetch_forward(raw.all["time"][-1], batch_size)
        added = raw.append_future(newer_cols, has_more_after)
        if added > 0:
            new_end = (raw.all["closeTime"][-1] if raw.all.get("closeTime") else raw.all["time"][-1])
            for binding in list(self.replay_bindings.values()):
                if binding.reads_signals:
                    await binding.extend_replay_signals(prev_end, new_end)
                if binding.instance is not None and hasattr(binding.instance, "ensure_replay_range"):
                    await binding.instance.ensure_replay_range(new_end)
            for comp in self.comparisons.values():
                await comp.sync_window()

    async def step_replay(self, count: int) -> None:
        async with self.lock:
            if self.replay is None:
                raise ContractError("conflict", t("The chart is not replaying"))
            await self._maybe_extend_replay_future(count)
            prev_at = self.replay.raw.at
            next_open = self.replay.raw.peek_next_open()
            stepped_at = self.replay.raw.peek_step_at(count)
            recompute_after_step: list[tuple[IndicatorBinding, dict]] = []
            if stepped_at is not None and stepped_at > prev_at:
                for binding in list(self.replay_bindings.values()):
                    if binding.reads_signals:
                        deferred_full = binding.stage_replay_signals(prev_at, stepped_at, next_open=next_open)
                        if deferred_full is not None:
                            recompute_after_step.append((binding, deferred_full))
            self.replay.raw.step(count)
            for binding, full_snap in recompute_after_step:
                if binding.live() and binding.instance is not None:
                    self.indicators.engine.update_signals(binding.instance, full_snap, event_time=None)
            self.out.put(self.replay_item())

    async def advance_replay_to(self, clock_ms: int, *, sub_source: ReplayFeed | None = None) -> None:
        """Advance a synced follower pane to the layout replay clock ``clock_ms``."""
        async with self.lock:
            if self.replay is None:
                return
            while (
                getattr(self.replay.raw, "has_more_after", False)
                and self.replay.raw.all["time"]
                and self.replay.raw.all["time"][-1] < clock_ms
            ):
                prev_len = len(self.replay.raw.all["time"])
                await self._maybe_extend_replay_future(10_000)
                if len(self.replay.raw.all["time"]) == prev_len:
                    break
            await self._maybe_extend_replay_future(500)
            prev_at = self.replay.raw.at
            next_open = self.replay.raw.peek_next_open()
            recompute_after_step: list[tuple[IndicatorBinding, dict]] = []
            if clock_ms > prev_at:
                for binding in list(self.replay_bindings.values()):
                    if binding.reads_signals:
                        deferred_full = binding.stage_replay_signals(prev_at, clock_ms, next_open=next_open)
                        if deferred_full is not None:
                            recompute_after_step.append((binding, deferred_full))
            self.replay.raw.advance_to(clock_ms, sub_source=sub_source)
            for binding, full_snap in recompute_after_step:
                if binding.live() and binding.instance is not None:
                    self.indicators.engine.update_signals(binding.instance, full_snap, event_time=None)
            self.out.put(self.replay_item())

    async def stop_replay(self) -> None:
        async with self.lock:
            self._pending_replay = None
            if self.replay is not None:
                self.end_replay(announce=True)
                if self.feed is not None and self.feed.ready.is_set():
                    self.on_replaced(self.feed)
                for binding in self.bindings.values():
                    binding.resend()
                if self.feed is not None and self.feed.status is not None:
                    self.on_status(self.feed)

    def end_replay(self, announce: bool = False, *, preserve_pending: bool = False) -> None:
        if not preserve_pending:
            self._pending_replay = None
        for binding in self.replay_bindings.values():
            binding.unbind()
        self.replay_bindings.clear()
        if self.replay is not None:
            self.replay.close()
            self.replay = None
            if announce:
                self.out.put(self.replay_item())

    def replay_item(self) -> dict:
        if self.replay is None:
            return {"type": "replay", "active": False, "at": None, "end": False}
        raw = self.replay.raw
        if raw.forming is not None:
            last_at = raw.forming["time"]
        elif raw.columns["time"]:
            last_at = raw.columns["time"][-1]
        else:
            last_at = raw.at
        return {"type": "replay", "active": True, "at": last_at,
                "end": raw.shown >= len(raw.all["time"]) and raw.forming is None and not getattr(raw, "has_more_after", False)}

    async def refresh(self) -> bool:
        """Throttled active refresh on the chart's live feed (no-op during replay)."""
        async with self.lock:
            if self._closed or not self.current or self.feed is None or self.replay is not None:
                return False
            return await self.feed.raw.retry(force=True)

    # ── scrolling back ──

    def set_view(self, view: dict) -> None:
        """The chart's visible range: ``{"left", "right"}`` bar times, or ``{"bars"}``, the newest bars.
        The indicators that read it start again on it; while the chart is dragged only the newest range
        runs (an instance on an older one is stopped when the next starts)."""
        first_view = not self._view_received
        self._view_received = True
        if self._view_grace is not None and not self._view_grace.done():
            self._view_grace.cancel()
        self.view = view
        if first_view:
            self.reload_requested = True
            self.schedule_follow()
        if self.viewing is None or self.viewing.done():
            self.viewing = self.spawn(self.follow_view())

    async def follow_view(self) -> None:
        async with self.lock:
            while True:
                view = self.view
                for binding in [*self.bindings.values(), *self.replay_bindings.values()]:
                    wanted_view = binding._effective_view(binding.feed)
                    if binding.view is not None and binding.view != wanted_view and binding.instance is not None:
                        binding.unbind()
                        try:
                            await binding.bind(binding.feed)
                        except ContractError as error:
                            self.out.put({"type": "indicator_error", "instanceId": binding.id, "code": error.code,
                                          "message": error.message})
                if self.view == view:
                    return

    async def backfill(self, to: int | None, bars: int | None, *,
                       direction: str = "backward", end: int | None = None) -> dict:
        pinned: list = []
        try:
            async with self.lock:
                if self._closed or not self.current or self.feed is None:
                    raise self.no_feed()
                base = self.feed.raw
                revision = self.feed_revision
                spec = self.feed_spec
                base.users += 1
                pinned.append(base)
            # Wait for the initial window outside self.lock so symbol switches and updates never block on I/O.
            await base.wait_whole(latest_rows=1)
            need_jump = False
            was_extended = False
            in_replay = False
            async with self.lock:
                if (self._closed or not self.current or self.feed is None
                        or self.feed.raw is not base or self.feed_revision != revision or self.feed_spec != spec):
                    raise self.no_feed()
                series_dict = getattr(base, "series", None) or {}
                tf_ms = timeframe_ms(series_dict.get("timeframe")) or 60_000
                jump_dist = tf_ms * 10_000
                has_more_after = bool(getattr(base, "has_more_after", False))
                in_replay = getattr(self, "replay", None) is not None
                if direction == "forward":
                    if not has_more_after:
                        return {
                            "loaded": 0, "reachedStart": not base.has_more_before,
                            "limitReached": False, "hasMoreAfter": False, "reattached": False,
                        }
                else:
                    if to is not None and base.columns["time"]:
                        first_t, last_t = base.columns["time"][0], base.columns["time"][-1]
                        if first_t <= to <= last_t:
                            return {
                                "loaded": 0, "reachedStart": not base.has_more_before,
                                "limitReached": False, "hasMoreAfter": has_more_after, "reattached": False,
                            }
                        if not in_replay:
                            if to < first_t - jump_dist:
                                need_jump = True
                            elif has_more_after and to > last_t + jump_dist:
                                need_jump = True
                    if not need_jump and not base.has_more_before and not (
                        to is not None and has_more_after and to > (base.columns["time"][-1] if base.columns["time"] else -1)
                    ):
                        return {
                            "loaded": 0, "reachedStart": True,
                            "limitReached": False, "hasMoreAfter": has_more_after, "reattached": False,
                        }
                was_extended = self.extended
                if not self.extended:
                    self._pin_box_size_if_needed()
                    self.extended = True
                    if in_replay or need_jump:
                        switched = await self.switch_feed(
                            self.document,
                            self.feed_spec,
                            self.feed_revision,
                            suppress_emit=True,
                            skip_subscribe=need_jump,
                        )
                    else:
                        switched = await self.switch_feed(self.document, self.feed_spec, self.feed_revision)
                    if not switched or not self.current:
                        raise self.no_feed()
                    if not need_jump and self.feed is not None and self.feed.ready.is_set() and self.current:
                        await self.follow_indicators(self.document)
                extended_base = self.feed.raw
                revision = self.feed_revision
                spec = self.feed_spec
                if extended_base is not base:
                    extended_base.users += 1
                    pinned.append(extended_base)
            # Perform network/disk backfill outside self.lock, then re-verify generation before returning.
            if need_jump and to is not None:
                try:
                    result = await extended_base.jump_to(to, end_ms=end)
                except BaseException:
                    if not was_extended and not extended_base.columns["time"]:
                        await self._restore_shared_feed_after_failed_jump(extended_base, revision, spec)
                    raise
                if not result["loaded"] and not was_extended and not extended_base.columns["time"]:
                    await self._restore_shared_feed_after_failed_jump(extended_base, revision, spec)
                    return result
            else:
                await extended_base.wait_whole(latest_rows=1)
                if in_replay:
                    result = await extended_base.backfill(to=to, bars=bars, direction=direction, end=end, slide=False)
                elif direction == "backward" and end is None:
                    result = await extended_base.backfill(to=to, bars=bars)
                else:
                    result = await extended_base.backfill(to=to, bars=bars, direction=direction, end=end)
            async with self.lock:
                if (self._closed or not self.current or self.feed is None
                        or self.feed.raw is not extended_base or self.feed_revision != revision or self.feed_spec != spec):
                    raise self.no_feed()
                if need_jump and self.feed is not None and self.feed.ready.is_set() and self.current:
                    await self.follow_indicators(self.document)
                if getattr(self, "replay", None) is not None and result["loaded"] > 0:
                    self.replay.raw.base = extended_base
                    added = self.replay.raw.prepend_history(extended_base.columns)
                    if added > 0:
                        for binding in self.comparisons.values():
                            binding.replace()
                            binding.schedule_sync_window()
                        for binding in list(getattr(self, "replay_bindings", {}).values()):
                            if binding.reads_signals:
                                self.spawn(binding.refresh_window_signals())
                return result
        finally:
            cancelled = False
            first_error: BaseException | None = None
            for feed in pinned:
                task = asyncio.ensure_future(self.hub.release(feed))
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        cancelled = True
                    except Exception as exc:
                        LOG.warning("Failed to release pinned feed %s during backfill cleanup: %s", getattr(feed, "key", feed), exc)
                        if first_error is None:
                            first_error = exc
                        break
                else:
                    if not task.cancelled():
                        exc = task.exception()
                        if exc is not None:
                            LOG.warning("Failed to release pinned feed %s during backfill cleanup: %s", getattr(feed, "key", feed), exc)
                            if first_error is None:
                                first_error = exc
            if cancelled:
                raise asyncio.CancelledError
            if first_error is not None and sys.exc_info()[0] is None:
                raise first_error

    async def _restore_shared_feed_after_failed_jump(self, failed_base: Feed, revision: int, spec: tuple) -> None:
        """If an initial one-step ``jump_to`` fails or yields zero bars on a fresh unsubscribed private
        feed, switch cleanly back to the shared live feed instead of leaving the chart blank."""
        async with self.lock:
            if (
                self._closed
                or not self.current
                or self.feed is None
                or self.feed.raw is not failed_base
                or self.feed_revision != revision
                or self.feed_spec != spec
            ):
                return
            self.extended = False
            self._pinned_box_size = None
            try:
                switched = await self.switch_feed(self.document, self.feed_spec, self.feed_revision)
                if switched and self.current and self.feed is not None and self.feed.ready.is_set():
                    await self.follow_indicators(self.document)
            except Exception:  # noqa: BLE001 -- preserve original jump_to error for the caller
                LOG.warning("Failed to restore shared feed for chart %s after failed jump_to", self.chart_id)

    async def jump_latest(self) -> dict:
        """Switch cleanly back to the shared live 10k feed (user clicked 'Jump to latest')."""
        async with self.lock:
            if self._closed or not self.current or self.feed is None:
                raise self.no_feed()
            if not self.extended and not getattr(self.feed.raw, "has_more_after", False):
                return {"switched": False, "rows": len(self.feed.columns["time"])}
            self.extended = False
            self._pinned_box_size = None
            switched = await self.switch_feed(self.document, self.feed_spec, self.feed_revision)
            if not switched or not self.current or self.feed is None:
                raise self.no_feed()
            if self.feed.ready.is_set():
                await self.follow_indicators(self.document)
            for comp in self.comparisons.values():
                comp.schedule_sync_window()
            return {"switched": True, "rows": len(self.feed.columns["time"])}

    # ── feed events ──

    def on_replaced(self, feed) -> None:
        if self.replay is not None or not self.current:
            return
        self.replaced_sent = True
        self.out.put(bars_item(feed, "replace", 0))
        for binding in self.comparisons.values():
            binding.replace()
            binding.schedule_sync_window()
        self.on_forming(feed)  # the window's forming bar goes out before rows computed from it
        if (self.latest_document is not None and not self._closed
                and any(item.id not in self.bindings for item in self.latest_document.indicators)):
            self.reload_requested = True
            self.schedule_follow()
        times = feed.columns["time"]
        closes = feed.columns.get("closeTime") or ()
        first_time = times[0] if times else None
        is_hist = bool(getattr(feed.raw, "has_more_after", False) or getattr(feed.raw, "_historical", False))
        last_until = (closes[-1] if closes else times[-1]) if (is_hist and times) else None
        if first_time is not None and not self._closed:
            for binding in list(self.bindings.values()):
                if binding.reads_signals and (
                    binding._signals_since is None
                    or first_time < binding._signals_since
                    or binding._signals_until != last_until
                ):
                    self.spawn(binding.refresh_window_signals())

    def on_appended(self, feed, count: int) -> None:
        if self.replay is not None or not self.current or not self.replaced_sent:
            return
        start = len(feed.columns["time"]) - count
        self.out.put(bars_item(feed, "append", start))
        for binding in self.comparisons.values():
            binding.main_appended(start)

    def on_spliced(self, feed, start: int) -> None:
        if self.replay is None and self.current and self.replaced_sent:
            self.out.put(bars_item(feed, "splice", start))
            for binding in self.comparisons.values():
                binding.replace()

    def on_forming(self, feed) -> None:
        if self.replay is None and self.current and self.replaced_sent and not feed.projected and feed.forming is not None:
            self.out.put({"type": "update", "replay": False, "bar": feed.forming})
            for binding in self.comparisons.values():
                binding.latest()

    def on_status(self, feed) -> None:
        if self.current and self.replay is None:
            self.out.put(feed.status)

    def on_format(self, feed) -> None:
        if self.current:
            self.out.put({"type": "price_format", "priceFormat": feed.price_format})

    async def close(self) -> None:
        self._closed = True
        tasks = [task for task in (*self._tasks, self.viewing, self._acquire_task, self._view_grace) if task is not None and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        async with self.lock:
            if self.unlisten is not None:
                unlisten, self.unlisten = self.unlisten, None
                unlisten()
            self.end_replay()
            for binding in self.bindings.values():
                binding.unbind()
            for binding in self.comparisons.values():
                await binding.unbind()
            if self.feed is not None:
                feed = self.feed
                self.feed = None
                if self in feed.listeners:
                    feed.listeners.remove(self)
                await self.hub.release(feed)


class ReplayListener:
    """The replay feed's bars on the stream, marked as replay."""

    def __init__(self, flow: ChartFlow):
        self.flow = flow

    def on_replaced(self, feed) -> None:
        if self.flow.current:
            self.flow.out.put(bars_item(feed, "replace", 0, replay=True))
            if not feed.projected and feed.raw.forming is not None:
                self.flow.out.put({"type": "update", "replay": True, "bar": feed.raw.forming})
                for binding in self.flow.comparisons.values():
                    binding.latest(allow_replay=True)

    def on_appended(self, feed, count: int) -> None:
        if not self.flow.current:
            return
        start = len(feed.columns["time"]) - count
        self.flow.out.put(bars_item(feed, "append", start, replay=True))
        for binding in self.flow.comparisons.values():
            binding.main_appended(start)

    def on_spliced(self, feed, start: int) -> None:
        if self.flow.current:
            self.flow.out.put(bars_item(feed, "splice", start, replay=True))
            for binding in self.flow.comparisons.values():
                binding.replace()

    def on_forming(self, feed) -> None:
        if self.flow.current and not feed.projected and feed.forming is not None:
            self.flow.out.put({"type": "update", "replay": True, "bar": feed.forming})
            for binding in self.flow.comparisons.values():
                binding.latest(allow_replay=True)

    def on_status(self, feed) -> None:
        pass

    def on_format(self, feed) -> None:
        pass
