"""Native derived-value indicators (``source: "derived"``, ``id: "<provider>:<key>"``).

Mirrors ``orderflow.py`` (``NativeOrderFlowManager``): runs directly in Chart's backend
without entering a PyneCore worker subprocess, subscribes to Market's ``derived_value``
session stream, aligns points onto the chart's bar timeline via strict no-lookahead
backward step-hold (``point.time <= bar.closeTime``), backfills earlier points on
left-scroll via ``market.read_series``, and emits the exact same message protocol as
Pine worker instances so panes, legend, templates, exports, ``read_data``, and
``Alerts`` work identically.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.identity import normalize_timeframe
from vocabulary.instruments import (
    MarketInstrument,
    derived_value_instrument,
    derived_value_series,
)

from .derived import parse_derived_id
from .feeds import Feed, ProjectedFeed
from .marketdata import Market
from .pine.engine import Definition
from .pine.symbols import color_param
from .wire import DEFAULT_WINDOW, MAX_WINDOW

LOG = logging.getLogger(__name__)
_SELF_PATH = Path(__file__).resolve()

VALID_STYLES = frozenset({"line", "histogram", "area"})
DEFAULT_COLOR = "#2962FFFF"
MAX_DERIVED_POINTS = 200_000
MAX_BACKFILL_PAGES = 10
STARTING_RETRY_DELAYS = (0.1, 0.25, 0.5, 1.0, 1.5, 2.0)

__all__ = [
    "DerivedAvailability",
    "NativeDerivedInstance",
    "NativeDerivedManager",
    "align_forming_point",
    "align_points_to_bars",
    "derived_catalog_entry",
    "derived_definition",
    "diagnose_derived_availability",
    "is_derived_indicator",
    "parse_derived_ref",
]


@dataclass(frozen=True, slots=True)
class DerivedAvailability:
    status: Literal["available", "starting", "unavailable"]
    item: dict[str, Any] | None = None
    code: str | None = None
    message: str | None = None
    module_sig: tuple[str, str | None, int | None] | None = None


def is_derived_indicator(ref: dict) -> bool:
    return isinstance(ref, dict) and ref.get("source") == "derived"


def parse_derived_ref(ref: dict) -> tuple[str, str]:
    raw_id = ref.get("id") if isinstance(ref, dict) else None
    parsed = parse_derived_id(raw_id) if isinstance(raw_id, str) else None
    if parsed is None:
        raise ContractError("invalid_input", t("Derived indicator id must be '<provider>:<key>'"))
    return parsed


def derived_definition(ref: dict) -> Definition:
    provider, key = parse_derived_ref(ref)
    return Definition(digest=f"derived:{provider}:{key}", path=_SELF_PATH)


def derived_catalog_entry(item: dict[str, Any]) -> dict[str, Any]:
    """Project one Market ``DerivedCatalogItem`` into Chart's indicator catalog entry shape."""
    provider = str(item["provider"])
    key = str(item["key"])
    label = str(item.get("label") or key)
    default_style = item.get("defaultStyle") if item.get("defaultStyle") in VALID_STYLES else "line"
    periods = [str(p) for p in (item.get("periods") or ()) if isinstance(p, str) and p]
    default_tf = item.get("defaultTimeframe") or (periods[0] if periods else None)
    inputs: list[dict[str, Any]] = [
        {
            "id": "style",
            "title": t("Style"),
            "type": "enum",
            "default": default_style,
            "options": ["line", "histogram", "area"],
        },
    ]
    if periods:
        inputs.append({
            "id": "timeframe",
            "title": t("Timeframe"),
            "type": "enum",
            "default": default_tf,
            "options": periods,
        })
    return {
        "source": "derived",
        "id": f"{provider}:{key}",
        "title": label,
        "shortTitle": label,
        "description": str(item.get("description") or ""),
        "category": t("External Data"),
        "overlay": False,
        "digest": f"derived:{provider}:{key}",
        "inputs": inputs,
        "alertConditions": [],
        "visibleRange": False,
        "error": None,
        "line": None,
        "provider": provider,
        "sourceId": str(item.get("sourceId") or provider),
        "sourceName": str(item.get("sourceName") or provider),
        "key": key,
        "unit": item.get("unit"),
        "binding": item.get("binding") or "instrument",
        "defaultStyle": default_style,
        "periods": periods,
        "defaultTimeframe": default_tf,
        "live": item.get("live") or "none",
    }


def _safe_color(value: object, fallback: str = DEFAULT_COLOR) -> str:
    if isinstance(value, str) and value.strip():
        try:
            return color_param(value)
        except ValueError:
            return fallback
    return fallback


def _bar_ref_time(bar_open: int, bar_close: int | None) -> int:
    if bar_close is not None and bar_close >= bar_open:
        return bar_close
    return bar_open


def align_points_to_bars(
    bar_opens: list[int],
    bar_closes: list[int],
    point_times: list[int],
    point_values: list[float],
) -> list[float | None]:
    """Strict no-lookahead backward step-hold: for each bar, pick the latest point with
    ``point.time <= bar.closeTime`` (falling back to ``bar.time`` when ``closeTime`` is absent).
    Returns ``None`` for bars strictly earlier than the first known point.
    """
    if not bar_opens:
        return []
    if not point_times:
        return [None] * len(bar_opens)
    n_closes = len(bar_closes)
    result: list[float | None] = []
    for i, bar_open in enumerate(bar_opens):
        ref = _bar_ref_time(bar_open, bar_closes[i] if i < n_closes else None)
        idx = bisect_right(point_times, ref) - 1
        result.append(point_values[idx] if idx >= 0 else None)
    return result


def align_forming_point(
    bar_open: int,
    bar_close: int | None,
    point_times: list[int],
    point_values: list[float],
    live_obs: tuple[int, float] | None,
    *,
    allow_live: bool = True,
) -> float | None:
    """Align the forming bar with stored points and (outside replay) the newest live observation."""
    ref = _bar_ref_time(bar_open, bar_close)
    idx = bisect_right(point_times, ref) - 1
    stored_t = point_times[idx] if idx >= 0 else None
    stored_v = point_values[idx] if idx >= 0 else None
    if allow_live and live_obs is not None and live_obs[0] <= ref:
        if stored_t is None or live_obs[0] >= stored_t:
            return live_obs[1]
    return stored_v


def _parse_points(columns: dict | None) -> tuple[list[int], list[float]]:
    if not isinstance(columns, dict):
        return [], []
    raw_times = columns.get("time") or ()
    raw_values = columns.get("value") or ()
    if not raw_times or not raw_values:
        return [], []
    times: list[int] = []
    values: list[float] = []
    for raw_t, raw_v in zip(raw_times, raw_values, strict=False):
        if raw_t is None or raw_v is None:
            continue
        try:
            ms = int(raw_t) // 1_000_000
            val = float(raw_v)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val):
            continue
        if times and ms == times[-1]:
            values[-1] = val
        elif not times or ms > times[-1]:
            times.append(ms)
            values.append(val)
    return times, values


def _module_providing_source(definitions: list[dict], provider: str) -> dict | None:
    """Find the installed module whose manifest declares ``provider`` in ``market.data_source``."""
    fallback: dict | None = None
    for mod in definitions:
        if not isinstance(mod, dict):
            continue
        manifest = mod.get("manifest")
        provides = manifest.get("provides") if isinstance(manifest, dict) else None
        sources = provides.get("market.data_source") if isinstance(provides, dict) else None
        if isinstance(sources, list):
            for impl in sources:
                desc = impl.get("descriptor") if isinstance(impl, dict) else None
                sids = desc.get("sourceIds") if isinstance(desc, dict) else None
                if isinstance(sids, list) and provider in sids:
                    return mod
        if mod.get("id") == provider:
            fallback = mod
    return fallback


def _module_sig(mod: dict | None) -> tuple[str, str | None, int | None] | None:
    if mod is None:
        return None
    return (str(mod.get("id") or ""), mod.get("digest"), mod.get("pid"))


async def diagnose_derived_availability(
    market: Market,
    instrument: dict,
    provider: str,
    key: str,
) -> DerivedAvailability:
    """Classify a derived metric for ``instrument`` as available, starting, or unavailable
    with an explicit reason code (``symbol_not_covered``, ``source_disabled``, or ``source_uninstalled``).
    """
    definitions: list[dict] | None = None
    mod: dict | None = None
    try:
        raw_defs = await market.ctx.call("platform.modules.definitions", {})
        if isinstance(raw_defs, list):
            definitions = raw_defs
            mod = _module_providing_source(definitions, provider)
    except ContractError:
        definitions = None
    sig = _module_sig(mod)

    def _unavail(code: str, msg: str) -> DerivedAvailability:
        return DerivedAvailability("unavailable", code=code, message=msg, module_sig=sig)

    # 1. Exact instrument lookup in Market's derived catalog (covers instrument, asset, and global tiers).
    try:
        inst_items = await market.derived_catalog(instrument_id=instrument["instrumentId"], provider=provider)
    except ContractError:
        inst_items = []
    for item in inst_items:
        if item.get("provider") == provider and item.get("key") == key:
            return DerivedAvailability("available", item=item, module_sig=sig)

    # 2. Unfiltered provider lookup: if the metric exists on an active provider, the symbol is simply not covered.
    try:
        provider_items = await market.derived_catalog(provider=provider)
    except ContractError:
        provider_items = []
    if any(item.get("provider") == provider and item.get("key") == key for item in provider_items):
        return _unavail("symbol_not_covered", t("No data for this symbol"))

    # 3. Inspect installed module state (disabled / starting / failed).
    if mod is not None:
        if not mod.get("enabled") or mod.get("state") in ("stopped", "failed"):
            return _unavail("source_disabled", t("Provider module disabled"))
        if mod.get("state") == "starting":
            return DerivedAvailability("starting", code="worker_restarted", message=t("Provider module is starting…"), module_sig=sig)

    # 4. Inspect Market's own source table (handles Market-level disabled/off/not_configured sources).
    source_entry: dict | None = None
    try:
        for src in await market.sources_list():
            ref = src.get("source") if isinstance(src, dict) else None
            if isinstance(ref, dict) and ref.get("sourceId") == provider:
                source_entry = src
                break
    except ContractError:
        source_entry = None

    if source_entry is not None:
        if not source_entry.get("enabled") or source_entry.get("state") == "off":
            return _unavail("source_disabled", t("Provider module disabled"))
        if source_entry.get("state") == "not_configured":
            problem = source_entry.get("problem") or {}
            return _unavail("source_disabled", problem.get("message") or t("Provider source is not configured"))
        return _unavail("symbol_not_covered", t("No data for this symbol"))

    # 5. If the module is installed, enabled, and ready, Market may still be initializing the extension source.
    if mod is not None and mod.get("enabled") and mod.get("state") == "ready":
        return DerivedAvailability("starting", code="worker_restarted", message=t("Provider module is starting…"), module_sig=sig)

    return _unavail("source_uninstalled", t("Provider module not installed"))


class NativeDerivedInstance:
    """One shared ``derived_value`` computation attached to a Chart ``Feed`` (or ``ProjectedFeed``)."""

    def __init__(
        self,
        manager: NativeDerivedManager,
        key: tuple,
        feed: Feed | ProjectedFeed,
        ref: dict,
        params: dict,
    ):
        self.manager = manager
        self.market = manager.market
        self.share_key = key
        self.feed = feed
        self.raw: Feed = feed.raw
        self.ref = dict(ref)
        self.provider, self.metric_key = parse_derived_ref(ref)
        self.params = dict(params)
        self.listeners: list[Callable[[dict], None]] = []
        self.output: dict | None = None
        self.error: dict | None = None
        self._catalog_item: dict[str, Any] | None = None
        self._module_sig: tuple[str, str | None, int | None] | None = None
        self._sub_instrument: dict | None = None
        self._sub_series: dict | None = None
        self._stored_times: list[int] = []
        self._stored_values: list[float] = []
        self._live_obs: tuple[int, float] | None = None
        self._has_more_before = False
        self._stream_ready = False
        self._closed = False
        self._generation = 0
        self._subscription = None
        self._stream_task: asyncio.Task | None = None
        self._backfill_task: asyncio.Task | None = None
        self._backfill_target: int | None = None
        self._close_tasks: set[asyncio.Task] = set()
        self._is_historical_mode = False
        self._loaded_end_ms: int | None = None
        self.feed.listeners.append(self)

    @property
    def _is_replay(self) -> bool:
        return bool(getattr(self.raw, "replay", False))

    @property
    def _wants_bounded(self) -> bool:
        return bool(
            getattr(self.raw, "has_more_after", False)
            or getattr(self.raw, "_historical", False)
            or self._is_replay
        )

    def _window_bounds(self) -> tuple[int | None, int | None]:
        times = self.feed.columns.get("time") or ()
        if not times:
            return None, None
        closes = self.feed.columns.get("closeTime") or ()
        end_ms = _bar_ref_time(times[-1], closes[-1] if len(closes) == len(times) else None)
        return times[0], end_ms

    def start(self) -> None:
        if self._closed:
            return
        self._generation += 1
        gen = self._generation
        self._stream_task = asyncio.create_task(
            self._open_and_run(gen),
            name=f"derived:{self.provider}:{self.metric_key}:{self.feed.key}",
        )

    def restart(self) -> None:
        """Clear error state and reopen the Market derived_value stream."""
        if self._closed:
            return
        self.error = None
        self._stream_ready = False
        self._stored_times = []
        self._stored_values = []
        self._live_obs = None
        self._has_more_before = False
        self._cancel_tasks()
        self.start()

    def _cancel_tasks(self) -> None:
        self._generation += 1
        if self._backfill_task is not None and not self._backfill_task.done():
            self._backfill_task.cancel()
        self._backfill_task = None
        self._backfill_target = None
        if self._stream_task is not None and not self._stream_task.done():
            self._stream_task.cancel()
        self._stream_task = None

    async def _close_subscription(self) -> None:
        sub, self._subscription = self._subscription, None
        if sub is not None:
            try:
                await sub.close()
            except (ContractError, OSError) as exc:
                LOG.debug("Closing derived subscription %s:%s failed: %s", self.provider, self.metric_key, exc)

    def replace(self) -> dict:
        out = self.output
        assert out is not None
        return {
            "op": "replace",
            "meta": out["meta"],
            "behindChart": out["behindChart"],
            "noScale": out["noScale"],
            "time": list(out["time"]),
            "values": {k: list(v) for k, v in out["values"].items()},
            "colors": {k: list(v) for k, v in out["colors"].items()},
        }

    def _meta(self) -> list[dict]:
        item = self._catalog_item or {}
        label = str(self.params.get("label") or item.get("label") or self.metric_key)
        raw_style = str(self.params.get("style") or item.get("defaultStyle") or "line")
        style = raw_style if raw_style in VALID_STYLES else "line"
        color = _safe_color(self.params.get("color"), DEFAULT_COLOR)
        return [{
            "id": "value",
            "kind": "plot",
            "title": label,
            "style": style,
            "color": color,
            "linewidth": 2,
        }]

    def _broadcast(self, message: dict) -> None:
        if self._closed:
            return
        if message["op"] == "error":
            if message.get("code") == "worker_restarted":
                # Transient restart notice: preserve last output until reconnect completes.
                self.error = message
            else:
                self.output, self.error = None, message
        elif message["op"] == "replace":
            self.output = {
                "meta": message["meta"],
                "behindChart": message["behindChart"],
                "noScale": message["noScale"],
                "time": list(message["time"]),
                "values": {k: list(v) for k, v in message["values"].items()},
                "colors": {k: list(v) for k, v in message["colors"].items()},
                "forming": None,
            }
            self.error = None
        elif self.output is not None:
            if message["op"] == "update":
                self.output["forming"] = message
            elif message["op"] == "append":
                self._merge_output_append(message["time"], message["values"].get("value") or ())
        for listener in list(self.listeners):
            listener(message)

    def _merge_output_append(self, in_times: list[int], in_vals: list[float | None] | tuple) -> None:
        assert self.output is not None
        self.output["forming"] = None
        out_times = self.output["time"]
        out_vals = self.output["values"].setdefault("value", [None] * len(out_times))
        for pos, bar_time in enumerate(in_times):
            val = in_vals[pos] if pos < len(in_vals) else None
            if not out_times or bar_time > out_times[-1]:
                out_times.append(bar_time)
                out_vals.append(val)
                continue
            idx = bisect_left(out_times, bar_time)
            if idx < len(out_times) and out_times[idx] == bar_time:
                out_vals[idx] = val
            else:
                out_times.insert(idx, bar_time)
                out_vals.insert(idx, val)
        drop = len(out_times) - MAX_WINDOW
        if drop > 0:
            del out_times[:drop]
            del out_vals[:drop]

    def _emit_error(self, code: str, message: str) -> None:
        if (
            self.error is not None
            and self.error.get("code") == code
            and self.error.get("message") == message
            and (code == "worker_restarted" or self.output is None)
        ):
            return
        self._broadcast({"op": "error", "code": code, "message": message, "line": None})

    def _resolve_timeframe(self, item: dict[str, Any]) -> str | None:
        periods = [str(p) for p in (item.get("periods") or ()) if isinstance(p, str) and p]
        raw_req = self.params.get("timeframe")
        if isinstance(raw_req, str) and raw_req.strip():
            try:
                req_tf = normalize_timeframe(raw_req)
            except ValueError:
                req_tf = None
            if req_tf is not None and (not periods or req_tf in periods):
                return req_tf
        default_tf = item.get("defaultTimeframe")
        if isinstance(default_tf, str) and default_tf.strip():
            return default_tf
        return periods[0] if periods else None

    async def _resolve_available(self, gen: int) -> DerivedAvailability:
        """Diagnose availability, waiting briefly through transient ``starting`` transitions."""
        avail = await diagnose_derived_availability(self.market, self.raw.instrument, self.provider, self.metric_key)
        if avail.status != "starting":
            return avail
        self._emit_error("worker_restarted", avail.message or t("Provider module is starting…"))
        for delay in STARTING_RETRY_DELAYS:
            await asyncio.sleep(delay)
            if self._closed or gen != self._generation:
                return avail
            avail = await diagnose_derived_availability(self.market, self.raw.instrument, self.provider, self.metric_key)
            if avail.status != "starting":
                return avail
        return DerivedAvailability(
            "unavailable",
            code="source_disabled",
            message=t("Provider module disabled"),
            module_sig=avail.module_sig,
        )

    async def _open_and_run(self, gen: int) -> None:
        sub = None
        try:
            avail = await self._resolve_available(gen)
            if self._closed or gen != self._generation:
                return
            self._module_sig = avail.module_sig
            if avail.status != "available" or avail.item is None:
                self._emit_error(avail.code or "unavailable", avail.message or t("That didn't go through"))
                return

            item = avail.item
            self._catalog_item = item
            effective_tf = self._resolve_timeframe(item)
            binding = str(item.get("binding") or self.params.get("binding") or "instrument")
            if binding == "global":
                sub_inst = derived_value_instrument(self.provider, self.metric_key).wire_dict()
            else:
                sub_inst = self.raw.instrument
            sub_series = derived_value_series(
                MarketInstrument.from_wire(sub_inst),
                self.provider,
                self.metric_key,
                timeframe=effective_tf,
            ).to_dict()
            self._sub_instrument = sub_inst
            self._sub_series = sub_series

            if self._wants_bounded:
                self._is_historical_mode = True
                await self._load_bounded_window(gen)
                return

            self._is_historical_mode = False
            self._loaded_end_ms = None
            sub = await self.market.subscribe(sub_inst, sub_series, DEFAULT_WINDOW)
            if self._closed or gen != self._generation:
                await sub.close()
                return
            self._subscription = sub

            async for delivered in sub:
                if self._closed or gen != self._generation:
                    return
                should_stop = await self._handle_stream_item(delivered, gen)
                if should_stop:
                    return

            # Stream ended cleanly (EOF) while still attached: diagnose whether provider disappeared or restarted.
            if self._closed or gen != self._generation:
                return
            await self._handle_stream_termination(None, gen)
        except asyncio.CancelledError:
            raise
        except ContractError as exc:
            if self._closed or gen != self._generation:
                return
            await self._handle_stream_termination(exc, gen)
        except Exception as exc:  # noqa: BLE001 -- isolate unexpected stream error to this indicator instance
            if self._closed or gen != self._generation:
                return
            LOG.exception("Derived indicator %s:%s stopped unexpectedly", self.provider, self.metric_key)
            self._emit_error("unavailable", str(exc) or t("That didn't go through"))
        finally:
            if sub is not None:
                if self._subscription is sub:
                    self._subscription = None
                try:
                    await sub.close()
                except (ContractError, OSError) as exc:
                    LOG.debug("Closing derived subscription %s:%s failed: %s", self.provider, self.metric_key, exc)

    async def _handle_availability_failure(
        self,
        gen: int,
        fallback_code: str,
        fallback_message: str,
        *,
        reconnect_if_starting: bool = True,
    ) -> None:
        avail = await diagnose_derived_availability(self.market, self.raw.instrument, self.provider, self.metric_key)
        if self._closed or gen != self._generation:
            return
        self._module_sig = avail.module_sig
        if avail.status == "unavailable":
            self._stream_ready = False
            self._emit_error(avail.code or "unavailable", avail.message or t("That didn't go through"))
            return
        if reconnect_if_starting and avail.status == "starting":
            self._emit_error("worker_restarted", avail.message or t("Provider module is starting…"))
            self.start()
            return
        self._stream_ready = False
        self._emit_error(fallback_code, fallback_message)

    async def _handle_stream_termination(self, error: ContractError | None, gen: int) -> None:
        await self._handle_availability_failure(
            gen,
            error.code if error is not None else "unavailable",
            error.message if error is not None else t("External data stream ended unexpectedly"),
        )

    async def _handle_stream_item(self, item: dict, gen: int) -> bool:
        """Process one item from ``market.session``. Returns True if the stream loop should stop."""
        kind = item.get("type")
        if kind == "status":
            state = item.get("state")
            if state in ("live", "delayed", "history_only", "connecting", "recovering", "market_closed"):
                # history_only is stable and valid for derived_value metrics with live="none".
                return False
            if state == "failed":
                problem = item.get("problem") or {}
                await self._handle_availability_failure(
                    gen,
                    str(problem.get("code") or "unavailable"),
                    str(problem.get("message") or t("Market stopped the series")),
                )
                return True
            return False

        if kind == "replace":
            page = item["page"]
            fill = page.get("fill") or {}
            fill_state = fill.get("state") or "done"
            times, values = _parse_points(page.get("columns"))
            if fill_state == "filling" and not times:
                return False
            if fill_state == "failed" and not times:
                problem = fill.get("problem") or {}
                await self._handle_availability_failure(
                    gen,
                    str(problem.get("code") or "missing_data"),
                    str(problem.get("message") or t("Market returned no historical data for this metric")),
                    reconnect_if_starting=False,
                )
                return True
            self._stored_times = times
            self._stored_values = values
            self._has_more_before = bool(page.get("hasMoreBefore"))
            self._stream_ready = True
            if self.feed.ready.is_set():
                self._emit_replace()
                self._maybe_schedule_backfill()
            return False

        if kind == "append":
            added_times, added_values = _parse_points(item.get("columns"))
            if added_times:
                self._merge_stored_points(added_times, added_values)
                if self._stream_ready and self.feed.ready.is_set():
                    self._reconcile_closed_bars(min(added_times))
                    if not self.feed.projected and self.feed.forming is not None and not self._is_replay:
                        self._emit_forming()
            return False

        if kind == "update":
            row = item.get("row")
            if isinstance(row, dict) and row.get("time") is not None and row.get("value") is not None:
                try:
                    t_ms = int(row["time"]) // 1_000_000
                    val = float(row["value"])
                except (TypeError, ValueError):
                    return False
                if math.isfinite(val):
                    self._live_obs = (t_ms, val)
                    if self._stream_ready and self.feed.ready.is_set() and not self.feed.projected \
                            and self.feed.forming is not None and not self._is_replay:
                        self._emit_forming()
            return False

        return False

    def _merge_stored_points(self, added_times: list[int], added_values: list[float]) -> None:
        for ms, val in zip(added_times, added_values, strict=True):
            if not self._stored_times or ms > self._stored_times[-1]:
                self._stored_times.append(ms)
                self._stored_values.append(val)
            elif ms == self._stored_times[-1]:
                self._stored_values[-1] = val
            else:
                idx = bisect_right(self._stored_times, ms) - 1
                if idx >= 0 and self._stored_times[idx] == ms:
                    self._stored_values[idx] = val
                else:
                    self._stored_times.insert(idx + 1, ms)
                    self._stored_values.insert(idx + 1, val)
        overflow = len(self._stored_times) - MAX_DERIVED_POINTS
        if overflow > 0:
            del self._stored_times[:overflow]
            del self._stored_values[:overflow]

    def _reconcile_closed_bars(self, earliest_added_ms: int) -> None:
        """If newly appended points affect already-closed chart bars, emit updated values."""
        if self.output is None:
            return
        bar_times = self.feed.columns.get("time") or ()
        if not bar_times:
            return
        bar_closes = self.feed.columns.get("closeTime") or ()
        last_close = _bar_ref_time(bar_times[-1], bar_closes[-1] if len(bar_closes) == len(bar_times) else None)
        if earliest_added_ms > last_close:
            return
        out_times = self.output["time"]
        out_vals = self.output["values"].get("value") or []
        if len(out_times) != len(bar_times):
            self._emit_replace()
            return
        changed_times: list[int] = []
        changed_vals: list[float | None] = []
        for idx in range(len(bar_times) - 1, -1, -1):
            b_open = bar_times[idx]
            b_close = bar_closes[idx] if idx < len(bar_closes) else None
            ref = _bar_ref_time(b_open, b_close)
            if ref < earliest_added_ms:
                break
            p_idx = bisect_right(self._stored_times, ref) - 1
            new_val = self._stored_values[p_idx] if p_idx >= 0 else None
            old_val = out_vals[idx] if idx < len(out_vals) else None
            if new_val != old_val:
                changed_times.append(b_open)
                changed_vals.append(new_val)
        if not changed_times:
            return
        if len(changed_times) <= 8:
            changed_times.reverse()
            changed_vals.reverse()
            self._broadcast({
                "op": "append",
                "time": changed_times,
                "values": {"value": changed_vals},
                "colors": {},
            })
        else:
            self._emit_replace()

    def _maybe_schedule_backfill(self) -> None:
        if (
            self._closed
            or not self._has_more_before
            or not self._stored_times
            or self._sub_instrument is None
            or self._sub_series is None
        ):
            return
        bar_times = self.feed.columns.get("time") or ()
        if not bar_times:
            return
        target_ms = bar_times[0]
        if self._stored_times[0] <= target_ms:
            return
        if (
            self._backfill_task is not None
            and not self._backfill_task.done()
            and self._backfill_target is not None
            and self._backfill_target <= target_ms
        ):
            return
        if self._backfill_task is not None and not self._backfill_task.done():
            self._backfill_task.cancel()
        self._backfill_target = target_ms
        gen = self._generation
        self._backfill_task = asyncio.create_task(
            self._backfill_history(target_ms, gen),
            name=f"derived:backfill:{self.provider}:{self.metric_key}:{self.feed.key}",
        )

    async def _backfill_history(self, target_ms: int, gen: int) -> None:
        assert self._sub_instrument is not None and self._sub_series is not None
        prepended = False
        for _ in range(MAX_BACKFILL_PAGES):
            if self._closed or gen != self._generation or not self._stored_times or self._stored_times[0] <= target_ms:
                break
            first_ms = self._stored_times[0]
            try:
                page = await self.market.older(self._sub_instrument, self._sub_series, first_ms, DEFAULT_WINDOW)
            except asyncio.CancelledError:
                raise
            except ContractError as exc:
                LOG.debug("Derived backfill failed for %s:%s: %s", self.provider, self.metric_key, exc.message)
                break
            if self._closed or gen != self._generation:
                return
            older_times, older_values = _parse_points(page.get("columns"))
            filtered_t: list[int] = []
            filtered_v: list[float] = []
            for ms, val in zip(older_times, older_values, strict=True):
                if ms < first_ms:
                    filtered_t.append(ms)
                    filtered_v.append(val)
            self._has_more_before = bool(page.get("hasMoreBefore"))
            if not filtered_t:
                break
            self._stored_times[:0] = filtered_t
            self._stored_values[:0] = filtered_v
            prepended = True
            if not self._has_more_before:
                break
        if prepended and not self._closed and gen == self._generation and self.feed.ready.is_set():
            self._emit_replace()

    def _emit_replace(self) -> None:
        times = list(self.feed.columns["time"])
        closes = list(self.feed.columns.get("closeTime") or ())
        vals = align_points_to_bars(times, closes, self._stored_times, self._stored_values)
        self._broadcast({
            "op": "replace",
            "meta": self._meta(),
            "behindChart": False,
            "noScale": False,
            "time": times,
            "values": {"value": vals},
            "colors": {},
        })
        if not self.feed.projected and self.feed.forming is not None and not self._is_replay:
            self._emit_forming()

    def _emit_forming(self) -> None:
        bar = self.feed.forming
        if bar is None:
            return
        val = align_forming_point(
            bar["time"],
            bar.get("closeTime"),
            self._stored_times,
            self._stored_values,
            self._live_obs,
            allow_live=not self._is_replay,
        )
        seq = getattr(self.feed, "forming_seq", None)
        payload: dict[str, Any] = {
            "op": "update",
            "time": [bar["time"]],
            "values": {"value": [val]},
            "colors": {},
        }
        if seq:
            payload["seq"] = seq
        self._broadcast(payload)

    async def reevaluate_on_module_change(self) -> None:
        """React immediately to ``platform.modules.changes``: pause on disable/uninstall, reconnect on reload/upgrade."""
        if self._closed:
            return
        avail = await diagnose_derived_availability(self.market, self.raw.instrument, self.provider, self.metric_key)
        if self._closed:
            return
        prev_sig = self._module_sig
        self._module_sig = avail.module_sig

        if avail.status == "unavailable":
            self._cancel_tasks()
            await self._close_subscription()
            self._stream_ready = False
            self._emit_error(avail.code or "unavailable", avail.message or t("That didn't go through"))
            return

        if avail.status == "starting":
            already_waiting = (
                self._stream_task is not None
                and not self._stream_task.done()
                and self._subscription is None
                and self.error is not None
                and self.error.get("code") == "worker_restarted"
            )
            if already_waiting:
                return
            self._cancel_tasks()
            await self._close_subscription()
            self._stream_ready = False
            self.start()
            return

        # Provider is available: recover from any error, or reconnect if the provider module reloaded/upgraded.
        reloaded = prev_sig is not None and avail.module_sig is not None and prev_sig != avail.module_sig
        if self.error is not None or self._stream_task is None or self._stream_task.done() or reloaded:
            self.restart()

    async def _load_bounded_window(self, gen: int) -> None:
        """Read derived points strictly bounded to the active historical/replay window via
        ``market.read_series`` without subscribing to a live ``market.session``."""
        assert self._sub_instrument is not None and self._sub_series is not None
        start_ms, end_ms = self._window_bounds()
        if end_ms is None:
            self._stream_ready = True
            return
        all_times: list[int] = []
        all_values: list[float] = []
        before = end_ms + 1
        has_more = True
        for _ in range(MAX_BACKFILL_PAGES):
            if self._closed or gen != self._generation:
                return
            try:
                page = await self.market.older(self._sub_instrument, self._sub_series, before, DEFAULT_WINDOW)
            except asyncio.CancelledError:
                raise
            except ContractError as exc:
                if not all_times:
                    await self._handle_availability_failure(
                        gen,
                        exc.code or "missing_data",
                        exc.message or t("Market returned no historical data for this metric"),
                        reconnect_if_starting=False,
                    )
                    return
                break
            if self._closed or gen != self._generation:
                return
            older_times, older_values = _parse_points(page.get("columns"))
            filtered_t: list[int] = []
            filtered_v: list[float] = []
            for ms, val in zip(older_times, older_values, strict=True):
                if ms < before:
                    filtered_t.append(ms)
                    filtered_v.append(val)
            has_more = bool(page.get("hasMoreBefore"))
            if not filtered_t:
                break
            all_times[:0] = filtered_t
            all_values[:0] = filtered_v
            before = filtered_t[0]
            if (start_ms is not None and before <= start_ms) or not has_more:
                break
        self._stored_times = all_times
        self._stored_values = all_values
        self._has_more_before = has_more
        self._loaded_end_ms = end_ms
        self._stream_ready = True
        if self.feed.ready.is_set():
            self._emit_replace()

    async def ensure_replay_range(self, until_ms: int) -> None:
        """Extend stored derived points forward to ``until_ms`` in lockstep with replay extension."""
        if self._closed or self._sub_instrument is None or self._sub_series is None:
            return
        if self._loaded_end_ms is not None and until_ms <= self._loaded_end_ms:
            return
        if self._stored_times:
            start_after = self._stored_times[-1] + 1
        else:
            win_start, _ = self._window_bounds()
            start_after = win_start if win_start is not None else max(0, until_ms - 365 * 86_400_000)
        try:
            page = await self.market.newer(
                self._sub_instrument, self._sub_series, start_after, until_ms + 1, DEFAULT_WINDOW,
            )
        except ContractError as exc:
            LOG.debug("Derived replay extend failed for %s:%s: %s", self.provider, self.metric_key, exc.message)
            return
        if self._closed:
            return
        added_times, added_values = _parse_points(page.get("columns"))
        if added_times:
            self._merge_stored_points(added_times, added_values)
        self._loaded_end_ms = until_ms

    # ── Feed listener callbacks ──

    def on_replaced(self, feed) -> None:
        if self._closed:
            return
        wants_bounded = self._wants_bounded
        if wants_bounded != self._is_historical_mode:
            self.restart()
            return
        if self._is_historical_mode:
            start_ms, end_ms = self._window_bounds()
            if end_ms is not None and (
                self._loaded_end_ms is None
                or end_ms > self._loaded_end_ms
                or not self._stored_times
                or end_ms < self._stored_times[0]
            ):
                self.restart()
                return
            if start_ms is not None and self._stored_times and start_ms < self._stored_times[0] and self._has_more_before:
                self._emit_replace()
                self._maybe_schedule_backfill()
                return
        if self._stream_ready:
            self._emit_replace()
            self._maybe_schedule_backfill()

    def on_appended(self, feed, count: int) -> None:
        if not self._stream_ready or self.output is None:
            return
        start = len(feed.columns["time"]) - count
        times = list(feed.columns["time"][start:])
        closes = list((feed.columns.get("closeTime") or ())[start:])
        vals = align_points_to_bars(times, closes, self._stored_times, self._stored_values)
        self._broadcast({"op": "append", "time": times, "values": {"value": vals}, "colors": {}})

    def on_forming(self, feed) -> None:
        if self._stream_ready and not feed.projected and feed.forming is not None and not self._is_replay:
            self._emit_forming()

    def on_spliced(self, feed, start: int) -> None:
        if self._stream_ready:
            self._emit_replace()
            self._maybe_schedule_backfill()

    def on_format(self, feed) -> None:
        pass

    def on_status(self, feed) -> None:
        pass

    def close(self) -> None:
        self._closed = True
        if self in self.feed.listeners:
            self.feed.listeners.remove(self)
        had_running_stream = self._stream_task is not None and not self._stream_task.done()
        self._cancel_tasks()
        sub, self._subscription = self._subscription, None
        # When _stream_task was running, its cancellation finally-block already closes ``sub``.
        if sub is not None and not had_running_stream:
            with contextlib.suppress(RuntimeError):
                task = asyncio.ensure_future(sub.close())
                self._close_tasks.add(task)
                task.add_done_callback(self._close_tasks.discard)

    async def aclose(self) -> None:
        tasks = [
            task for task in (self._stream_task, self._backfill_task, *self._close_tasks)
            if task is not None and not task.done()
        ]
        self.close()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class NativeDerivedManager:
    """Shared registry of active native ``derived_value`` instances per feed + indicator + params."""

    def __init__(self, market: Market):
        self.market = market
        self.instances: dict[tuple, NativeDerivedInstance] = {}

    async def attach(
        self,
        feed: Feed | ProjectedFeed,
        ref: dict,
        params: dict,
        listener: Callable[[dict], None],
    ) -> NativeDerivedInstance:
        parse_derived_ref(ref)
        key = (feed.key, ref["id"], json.dumps(params, sort_keys=True))
        instance = self.instances.get(key)
        if instance is None:
            instance = self.instances[key] = NativeDerivedInstance(self, key, feed, ref, params)
            instance.listeners.append(listener)
            instance.start()
            return instance
        if instance.output is not None:
            listener(instance.replace())
            forming = instance.output.get("forming")
            if forming is not None:
                listener(dict(forming))
            if instance.error is not None and instance.error.get("code") == "worker_restarted":
                listener(instance.error)
        elif instance.error is not None:
            listener(instance.error)
        instance.listeners.append(listener)
        return instance

    def detach(self, instance: NativeDerivedInstance, listener: Callable[[dict], None]) -> None:
        if listener in instance.listeners:
            instance.listeners.remove(listener)
        if instance.listeners:
            return
        if self.instances.get(instance.share_key) is instance:
            del self.instances[instance.share_key]
        instance.close()

    async def on_modules_changed(self) -> None:
        """Re-evaluate all active derived instances when modules are enabled/disabled/reloaded/uninstalled."""
        for instance in list(self.instances.values()):
            await instance.reevaluate_on_module_change()

    async def close(self) -> None:
        instances = list(self.instances.values())
        self.instances.clear()
        for instance in instances:
            await instance.aclose()
