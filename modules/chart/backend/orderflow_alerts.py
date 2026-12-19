"""Footprint imbalance alert session management and bar-level deduplication.

Subscribes to Market's ``market.footprint_session`` stream and translates footprint bars
into Chart's standard indicator stream protocol (``replace`` / ``append`` / ``update`` / ``error``)
for stacked buy/sell imbalance alert conditions, POC, and bar delta.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .feeds import Feed, ProjectedFeed

LOG = logging.getLogger(__name__)
ALERT_CONDITION = "alertcondition:"
MAX_FP_BARS = 5_000
MAX_DEDUP_CLOSED = 2_048

_DAY_MS = 86_400_000
_UNIT_MS = {
    "s": 1_000,
    "m": 60_000,
    "h": 3_600_000,
    "d": _DAY_MS,
    "w": 7 * _DAY_MS,
    "mo": 30 * _DAY_MS,
    "y": 365 * _DAY_MS,
}


def timeframe_ms(timeframe: str | None) -> int | None:
    if not timeframe:
        return None
    text = timeframe.strip()
    digits = "".join(ch for ch in text if ch.isdigit())
    unit = text[len(digits):]
    if not digits:
        return None
    count = int(digits)
    unit_key = "mo" if unit == "M" else unit.lower()
    base = _UNIT_MS.get(unit_key)
    return count * base if base is not None and count > 0 else None


def supports_footprint_timeframe(timeframe: str | None) -> bool:
    ms = timeframe_ms(timeframe)
    return ms is not None and ms <= _DAY_MS


def bar_time_ms(raw) -> int:
    if isinstance(raw, (int, float)):
        val = int(raw)
        return val // 1_000_000 if val > 10**14 else val
    text = str(raw).strip()
    if text.isdigit():
        val = int(text)
        return val // 1_000_000 if val > 10**14 else val
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def fp_row_values(bar: dict | None) -> dict[str, float | None]:
    if bar is None:
        return {
            f"{ALERT_CONDITION}stacked_buy": 0.0,
            f"{ALERT_CONDITION}stacked_sell": 0.0,
            "buy_imbalance_runs": 0.0,
            "sell_imbalance_runs": 0.0,
            "poc": None,
            "delta": None,
        }
    buy_runs = len(bar.get("buyImbalanceRuns") or ())
    sell_runs = len(bar.get("sellImbalanceRuns") or ())
    return {
        f"{ALERT_CONDITION}stacked_buy": 1.0 if buy_runs > 0 else 0.0,
        f"{ALERT_CONDITION}stacked_sell": 1.0 if sell_runs > 0 else 0.0,
        "buy_imbalance_runs": float(buy_runs),
        "sell_imbalance_runs": float(sell_runs),
        "poc": None if bar.get("poc") is None else float(bar["poc"]),
        "delta": None if bar.get("delta") is None else float(bar["delta"]),
    }


def footprint_meta() -> list[dict]:
    return [
        {"id": "buy_imbalance_runs", "kind": "plot", "title": t("Buy stacked imbalances"),
         "style": "columns", "color": "#26A69AFF", "display": "none"},
        {"id": "sell_imbalance_runs", "kind": "plot", "title": t("Sell stacked imbalances"),
         "style": "columns", "color": "#EF5350FF", "display": "none"},
        {"id": "poc", "kind": "plot", "title": "POC", "style": "line",
         "color": "#FFD54FFF", "display": "none"},
        {"id": "delta", "kind": "plot", "title": t("Delta"), "style": "columns",
         "color": "#2962FFFF", "display": "none"},
    ]


class FootprintAlertSession:
    """Manages one ``market.footprint_session`` stream with bounded bar cache and alert deduplication."""

    def __init__(
        self,
        feed: Feed | ProjectedFeed,
        raw: Feed,
        params: dict,
        broadcast: Callable[[dict], None],
    ):
        self.feed = feed
        self.raw = raw
        self.params = params
        self._broadcast = broadcast
        self._closed = False
        self._sub = None
        self._task: asyncio.Task | None = None
        self.bars_by_time: dict[int, dict] = {}
        self._replay_all_bars: dict[int, dict] = {}
        # Deduplication state: maps closed bar timestamp -> (stacked_buy, stacked_sell, buy_runs, sell_runs)
        self._closed_signatures: dict[int, tuple[float, float, float, float]] = {}
        self._last_forming_sig: tuple[int, float, float, float, float, float | None, float | None] | None = None

    def start(self) -> asyncio.Task:
        self._task = asyncio.create_task(self.run(), name=f"orderflow:fp:{self.feed.key}")
        return self._task

    def _trim_cache(self) -> None:
        if len(self.bars_by_time) > MAX_FP_BARS:
            overflow = len(self.bars_by_time) - MAX_FP_BARS
            for old_ts in sorted(self.bars_by_time)[:overflow]:
                self.bars_by_time.pop(old_ts, None)
        if len(self._closed_signatures) > MAX_DEDUP_CLOSED:
            overflow = len(self._closed_signatures) - MAX_DEDUP_CLOSED
            for old_ts in sorted(self._closed_signatures)[:overflow]:
                self._closed_signatures.pop(old_ts, None)

    def emit_replace(self) -> None:
        feed_times = list(self.feed.columns["time"])
        times = feed_times if (feed_times or getattr(self.raw, "replay", False)) else sorted(self.bars_by_time)
        keys = (
            f"{ALERT_CONDITION}stacked_buy",
            f"{ALERT_CONDITION}stacked_sell",
            "buy_imbalance_runs",
            "sell_imbalance_runs",
            "poc",
            "delta",
        )
        values: dict[str, list[float | None]] = {k: [] for k in keys}
        for ts in times:
            row = fp_row_values(self.bars_by_time.get(ts))
            for k in keys:
                values[k].append(row[k])
        self._broadcast({
            "op": "replace",
            "meta": footprint_meta(),
            "behindChart": True,
            "noScale": False,
            "time": times,
            "values": values,
            "colors": {},
        })

    def handle_item(self, item: dict) -> bool:
        """Process one stream item. Returns ``False`` when the stream should terminate."""
        kind = item.get("type")
        if kind == "snapshot":
            self.bars_by_time = {bar_time_ms(bar["time"]): bar for bar in item.get("bars") or ()}
            self._trim_cache()
            self._closed_signatures.clear()
            self._last_forming_sig = None
            self.emit_replace()
            return True
        if kind == "bar":
            bar = item["bar"]
            ts = bar_time_ms(bar["time"])
            self.bars_by_time[ts] = bar
            self._trim_cache()
            row = fp_row_values(bar)
            vals = {k: [v] for k, v in row.items()}
            buy_flag = float(row[f"{ALERT_CONDITION}stacked_buy"] or 0.0)
            sell_flag = float(row[f"{ALERT_CONDITION}stacked_sell"] or 0.0)
            buy_runs = float(row["buy_imbalance_runs"] or 0.0)
            sell_runs = float(row["sell_imbalance_runs"] or 0.0)
            if item.get("closed"):
                sig = (buy_flag, sell_flag, buy_runs, sell_runs)
                if self._closed_signatures.get(ts) == sig:
                    return True
                self._closed_signatures[ts] = sig
                self._last_forming_sig = None
                self._trim_cache()
                self._broadcast({"op": "append", "time": [ts], "values": vals, "colors": {}})
            else:
                forming_sig = (ts, buy_flag, sell_flag, buy_runs, sell_runs, row["poc"], row["delta"])
                if self._last_forming_sig == forming_sig:
                    return True
                self._last_forming_sig = forming_sig
                seq = getattr(self.raw, "forming_seq", None)
                self._broadcast({
                    "op": "update", "time": [ts], "values": vals, "colors": {},
                    **({"seq": seq} if seq is not None else {}),
                })
            return True
        if kind == "status":
            state = item.get("state")
            problem = item.get("problem") or {}
            code = problem.get("code")
            if state in ("closed", "failed") or code in ("unsupported", "not_found", "invalid_input"):
                self._broadcast({
                    "op": "error",
                    "code": code or "unsupported",
                    "message": problem.get("message") or t("Footprint data is not available for this symbol"),
                })
                return False
        return True

    def replay_append(self, new_times: list[int]) -> None:
        """Reveal newly stepped replay bars from the preloaded historical footprint snapshot."""
        if not new_times or self._closed:
            return
        keys = (
            f"{ALERT_CONDITION}stacked_buy",
            f"{ALERT_CONDITION}stacked_sell",
            "buy_imbalance_runs",
            "sell_imbalance_runs",
            "poc",
            "delta",
        )
        values: dict[str, list[float | None]] = {k: [] for k in keys}
        for ts in new_times:
            bar = self._replay_all_bars.get(ts)
            if bar is not None:
                self.bars_by_time[ts] = bar
            row = fp_row_values(bar)
            for k in keys:
                values[k].append(row[k])
        self._trim_cache()
        self._broadcast({"op": "append", "time": list(new_times), "values": values, "colors": {}})

    async def _run_replay(self, timeframe: str) -> None:
        """Replay-safe footprint evaluation: never subscribe to live ``market.footprint_session``."""
        hub = getattr(self.raw, "hub", None)
        market = getattr(hub, "market", None)
        client = getattr(market, "client", None)
        all_times = getattr(self.raw, "all", {}).get("time") or self.feed.columns["time"]
        all_closes = getattr(self.raw, "all", {}).get("closeTime") or self.feed.columns.get("closeTime") or []
        cutoff = getattr(self.raw, "at", None)
        if client is not None and hasattr(client, "read_footprint") and all_times:
            start_ms = all_times[0]
            end_ms = (all_closes[-1] if all_closes and all_closes[-1] > all_times[-1] else all_times[-1] + (timeframe_ms(timeframe) or 60_000))
            req: dict = {
                "instrumentId": self.raw.instrument["instrumentId"],
                "timeframe": timeframe,
                "start": str(start_ms * 1_000_000),
                "end": str(end_ms * 1_000_000),
                "imbalanceRatio": float(self.params.get("imbalanceRatio") or 3.0),
                "minImbalanceRun": int(self.params.get("minImbalanceRun") or 3),
                "limit": MAX_FP_BARS,
            }
            step = float(self.params.get("priceStep") or 0.0)
            if step > 0:
                req["priceStep"] = step
            mode = self.params.get("mode")
            if mode in ("auto", "trades"):
                req["mode"] = mode
            try:
                resp = await client.read_footprint(req)
                bars = resp.get("bars") if isinstance(resp, dict) else None
                for bar in bars or ():
                    ts = bar_time_ms(bar["time"])
                    self._replay_all_bars[ts] = bar
            except asyncio.CancelledError:
                raise
            except (ContractError, AttributeError, TypeError) as exc:
                LOG.debug("Historical footprint replay read unavailable for %s: %s", self.feed.key, exc)
        if self._closed:
            return
        shown_times = set(self.feed.columns["time"])
        self.bars_by_time = {
            ts: bar for ts, bar in self._replay_all_bars.items()
            if ts in shown_times and (cutoff is None or ts <= cutoff)
        }
        self._trim_cache()
        self.emit_replace()

    async def run(self) -> None:
        timeframe = self.raw.series.get("timeframe")
        if not supports_footprint_timeframe(timeframe):
            self._broadcast({
                "op": "error",
                "code": "unsupported",
                "message": t("Footprint alerts support intraday and daily timeframes only"),
            })
            return
        if getattr(self.raw, "replay", False):
            await self._run_replay(timeframe)
            return
        hub = getattr(self.raw, "hub", None)
        market = getattr(hub, "market", None)
        ctx = getattr(market, "ctx", None)
        if ctx is None:
            self._broadcast({
                "op": "error",
                "code": "unavailable",
                "message": t("Footprint data is not available for this symbol"),
            })
            return
        params: dict = {
            "instrument": self.raw.instrument,
            "timeframe": timeframe,
            "imbalanceRatio": float(self.params.get("imbalanceRatio") or 3.0),
            "minImbalanceRun": int(self.params.get("minImbalanceRun") or 3),
        }
        step = float(self.params.get("priceStep") or 0.0)
        if step > 0:
            params["priceStep"] = step
        mode = self.params.get("mode")
        if mode in ("auto", "trades"):
            params["mode"] = mode
        terminated = False
        try:
            self._sub = await ctx.subscribe("market.footprint_session", params)
            async for item in self._sub:
                if self._closed:
                    break
                if not self.handle_item(item):
                    terminated = True
                    return
            if not self._closed and not terminated:
                self._broadcast({
                    "op": "error",
                    "code": "unavailable",
                    "message": t("Footprint data stream ended unexpectedly"),
                })
        except asyncio.CancelledError:
            raise
        except ContractError as exc:
            LOG.warning("Footprint session for %s ended: %s", self.feed.key, exc.message)
            self._broadcast({
                "op": "error",
                "code": exc.code,
                "message": exc.message,
            })
        except Exception as exc:  # noqa: BLE001 -- report unexpected stream failures so alerts never stay falsely Active
            LOG.warning("Footprint session for %s failed: %s", self.feed.key, exc)
            self._broadcast({
                "op": "error",
                "code": "unavailable",
                "message": str(exc) or t("Footprint data is not available for this symbol"),
            })
        finally:
            if self._sub is not None:
                try:
                    await self._sub.close()
                except (ContractError, OSError, RuntimeError) as exc:
                    LOG.debug("Closing footprint session for %s: %s", self.feed.key, exc)
                self._sub = None

    def close(self) -> None:
        self._closed = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
