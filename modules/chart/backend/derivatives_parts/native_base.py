"""Shared base classes for in-process native derivatives indicator instances and managers.

Provides common feed attachment, ``share_key`` management, generic output/status broadcasting
with timestamp-deduplicated incremental merges, synchronized task restart/cancellation,
replay range extension hooks, and clean ``aclose()`` shutdown.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
from bisect import bisect_left
from collections.abc import Callable
from typing import Any, Generic, TypeVar

from ..feeds import Feed, ProjectedFeed, is_feed_historical
from ..marketdata import Market
from ..pine.symbols import color_param
from ..wire import GENERIC_INDICATOR_EXTRA_KEYS, MAX_WINDOW

__all__ = [
    "GENERIC_INDICATOR_EXTRA_KEYS",
    "NativeIndicatorInstanceBase",
    "NativeIndicatorManagerBase",
    "safe_color",
]


def safe_color(value: object, fallback: str) -> str:
    if isinstance(value, str) and value.strip():
        try:
            return color_param(value)
        except ValueError:
            return fallback
    return fallback


class NativeIndicatorInstanceBase:
    """Base lifecycle and broadcast skeleton for one shared native indicator attached to a Feed."""

    def __init__(
        self,
        manager: NativeIndicatorManagerBase[Any],
        key: tuple,
        feed: Feed | ProjectedFeed,
        indicator_id: str,
        params: dict,
    ):
        self.manager = manager
        self.market = manager.market
        self.share_key = key
        self.feed = feed
        self.raw: Feed = feed.raw
        self.indicator_id = indicator_id
        self.params = dict(params)
        self.listeners: list[Callable[[dict], None]] = []
        self.output: dict | None = None
        self.error: dict | None = None

        self._closed = False
        self._generation = 0
        self._task: asyncio.Task | None = None
        self._backfill_task: asyncio.Task | None = None
        self._sub: Any = None
        self._close_tasks: set[asyncio.Task] = set()
        self._throttle_handle: asyncio.TimerHandle | None = None
        self.feed.listeners.append(self)

    @property
    def _is_replay(self) -> bool:
        return bool(getattr(self.raw, "replay", False))

    @property
    def _wants_bounded(self) -> bool:
        return bool(self._is_replay or is_feed_historical(self.raw))

    def _cutoff_ms(self) -> int | None:
        return getattr(self.raw, "at", None) if self._is_replay else None

    def _market(self) -> Market | None:
        if self.market is not None:
            return self.market
        hub = getattr(self.raw, "hub", None)
        return getattr(hub, "market", None)

    def _clear_data(self) -> None:
        """Override in subclasses to clear buffered state before a fresh start/restart."""

    async def _run(self, gen: int) -> None:
        """Override in subclasses to run the indicator's historical/live loop for generation ``gen``."""
        raise NotImplementedError

    def _task_name(self) -> str:
        return f"native:{self.indicator_id}:{self.feed.key}"

    def _cancel_throttle(self) -> None:
        if self._throttle_handle is not None:
            self._throttle_handle.cancel()
            self._throttle_handle = None

    def _schedule_throttled(self, delay_s: float, callback: Callable[[], None]) -> None:
        if self._closed or self._throttle_handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            callback()
            return

        def _fire() -> None:
            self._throttle_handle = None
            if not self._closed:
                callback()

        self._throttle_handle = loop.call_later(delay_s, _fire)

    def _cancel_tasks(self) -> tuple[asyncio.Task | None, asyncio.Task | None]:
        self._generation += 1
        self._cancel_throttle()
        prev_backfill = self._backfill_task
        if prev_backfill is not None and not prev_backfill.done():
            prev_backfill.cancel()
        self._backfill_task = None
        prev_task = self._task
        if prev_task is not None and not prev_task.done():
            prev_task.cancel()
        self._task = None
        return prev_task, prev_backfill

    def start(self) -> None:
        if self._closed:
            return
        self._generation += 1
        gen = self._generation
        self._task = asyncio.create_task(self._run(gen), name=self._task_name())

    def restart(self) -> None:
        """Synchronously request a clean restart: awaits previous task/subscription teardown before spawning."""
        if self._closed:
            return
        self.error = None
        prev_task, prev_backfill = self._cancel_tasks()
        self._clear_data()
        gen = self._generation

        async def _coordinated_run() -> None:
            prior = [task for task in (prev_task, prev_backfill) if task is not None and not task.done()]
            if prior:
                await asyncio.gather(*prior, return_exceptions=True)
            if self._closed or gen != self._generation:
                return
            await self._run(gen)

        self._task = asyncio.create_task(_coordinated_run(), name=self._task_name())

    def close(self) -> None:
        self._closed = True
        if self in self.feed.listeners:
            self.feed.listeners.remove(self)
        prev_task, _ = self._cancel_tasks()
        had_running = prev_task is not None and not prev_task.done()
        sub, self._sub = self._sub, None
        if sub is not None and not had_running:
            with contextlib.suppress(RuntimeError):
                task = asyncio.ensure_future(sub.close())
                self._close_tasks.add(task)
                task.add_done_callback(self._close_tasks.discard)

    async def aclose(self) -> None:
        tasks = [
            task for task in (self._task, self._backfill_task, *self._close_tasks)
            if task is not None and not task.done()
        ]
        self.close()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def replace(self) -> dict:
        out = self.output
        assert out is not None
        msg: dict[str, Any] = {
            "op": "replace",
            "meta": out["meta"],
            "behindChart": out["behindChart"],
            "noScale": out["noScale"],
            "time": list(out["time"]),
            "values": {k: list(v) for k, v in out["values"].items()},
            "colors": {k: list(v) for k, v in out["colors"].items()},
        }
        for key in GENERIC_INDICATOR_EXTRA_KEYS:
            if key in out:
                msg[key] = out[key]
        return msg

    def _merge_output_rows(self, message: dict) -> None:
        """Merge incoming ``append``/``splice`` rows by timestamp without ever creating duplicate timestamps."""
        assert self.output is not None
        self.output["forming"] = None
        out_times: list[int] = self.output["time"]
        out_values: dict[str, list] = self.output["values"]
        out_colors: dict[str, list] = self.output["colors"]

        if message["op"] == "splice" and isinstance(message.get("start"), int):
            start = max(0, min(message["start"], len(out_times)))
            del out_times[start:]
            for col in out_values.values():
                del col[start:]
            for col in out_colors.values():
                del col[start:]

        in_times = message["time"]
        in_values = message["values"]
        in_colors = message["colors"]
        val_keys = out_values.keys() | in_values.keys()
        col_keys = out_colors.keys() | in_colors.keys()

        for pos, bar_time in enumerate(in_times):
            if not out_times or bar_time > out_times[-1]:
                prev_len = len(out_times)
                out_times.append(bar_time)
                for key in val_keys:
                    col = out_values.setdefault(key, [None] * prev_len)
                    src = in_values.get(key)
                    col.append(src[pos] if src is not None and pos < len(src) else None)
                for key in col_keys:
                    col = out_colors.setdefault(key, ["na"] * prev_len)
                    src = in_colors.get(key)
                    col.append(src[pos] if src is not None and pos < len(src) else "na")
                continue

            idx = bisect_left(out_times, bar_time)
            if idx < len(out_times) and out_times[idx] == bar_time:
                cur_len = len(out_times)
                for key in val_keys:
                    col = out_values.setdefault(key, [None] * cur_len)
                    src = in_values.get(key)
                    col[idx] = src[pos] if src is not None and pos < len(src) else None
                for key in col_keys:
                    col = out_colors.setdefault(key, ["na"] * cur_len)
                    src = in_colors.get(key)
                    col[idx] = src[pos] if src is not None and pos < len(src) else "na"
            else:
                prev_len = len(out_times)
                out_times.insert(idx, bar_time)
                for key in val_keys:
                    col = out_values.setdefault(key, [None] * prev_len)
                    src = in_values.get(key)
                    col.insert(idx, src[pos] if src is not None and pos < len(src) else None)
                for key in col_keys:
                    col = out_colors.setdefault(key, ["na"] * prev_len)
                    src = in_colors.get(key)
                    col.insert(idx, src[pos] if src is not None and pos < len(src) else "na")

        drop = len(out_times) - MAX_WINDOW
        if drop > 0:
            del out_times[:drop]
            for col in out_values.values():
                del col[:drop]
            for col in out_colors.values():
                del col[:drop]

    def _broadcast(self, message: dict) -> None:
        if self._closed:
            return
        op = message["op"]
        if op == "error":
            self.output, self.error = None, message
        elif op == "replace":
            stored: dict[str, Any] = {
                "meta": message["meta"],
                "behindChart": message["behindChart"],
                "noScale": message["noScale"],
                "time": list(message["time"]),
                "values": {k: list(v) for k, v in message["values"].items()},
                "colors": {k: list(v) for k, v in message["colors"].items()},
                "forming": None,
            }
            for key in GENERIC_INDICATOR_EXTRA_KEYS:
                if key in message:
                    stored[key] = message[key]
            self.output = stored
            self.error = None
        elif self.output is not None:
            for key in GENERIC_INDICATOR_EXTRA_KEYS:
                if key in message:
                    self.output[key] = message[key]
            if op == "update":
                self.output["forming"] = message
            elif op in ("append", "splice"):
                self._merge_output_rows(message)
        for listener in list(self.listeners):
            listener(message)

    async def ensure_replay_range(self, until_ms: int) -> None:
        """Extend stored history forward to ``until_ms`` in lockstep with replay auto-extension."""
        return None

    def on_view_changed(self, view: dict) -> bool:
        """Optionally handle a chart viewport change in-place; return True to keep instance & stream alive."""
        return False

    # ── Default Feed listener callbacks ─────────────────────────────────────

    def on_replaced(self, feed) -> None:
        pass

    def on_appended(self, feed, count: int) -> None:
        pass

    def on_forming(self, feed) -> None:
        pass

    def on_spliced(self, feed, start: int) -> None:
        pass

    def on_format(self, feed) -> None:
        pass

    def on_status(self, feed) -> None:
        pass


TInst = TypeVar("TInst", bound=NativeIndicatorInstanceBase)


class NativeIndicatorManagerBase(Generic[TInst]):
    """Shared registry of active native indicator instances keyed by ``(feed.key, indicator_id, params)``."""

    def __init__(self, market: Market | None = None):
        self.market = market
        self.instances: dict[tuple, TInst] = {}

    def _create_instance(
        self,
        key: tuple,
        feed: Feed | ProjectedFeed,
        ref: dict,
        params: dict,
    ) -> TInst:
        raise NotImplementedError

    async def attach(
        self,
        feed: Feed | ProjectedFeed,
        ref: dict,
        params: dict,
        listener: Callable[[dict], None],
    ) -> TInst:
        key = (feed.key, ref["id"], json.dumps(params, sort_keys=True))
        instance = self.instances.get(key)
        if instance is None:
            instance = self.instances[key] = self._create_instance(key, feed, ref, params)
            instance.listeners.append(listener)
            instance.start()
            return instance
        if instance.output is not None:
            listener(instance.replace())
            forming = instance.output.get("forming")
            if forming is not None:
                listener(dict(forming))
        elif instance.error is not None:
            listener(instance.error)
        instance.listeners.append(listener)
        return instance

    def detach(self, instance: TInst, listener: Callable[[dict], None]) -> None:
        if listener in instance.listeners:
            instance.listeners.remove(listener)
        if instance.listeners:
            return
        if self.instances.get(instance.share_key) is instance:
            del self.instances[instance.share_key]
        instance.close()

    async def aclose(self) -> None:
        instances = list(self.instances.values())
        self.instances.clear()
        for instance in instances:
            await instance.aclose()
