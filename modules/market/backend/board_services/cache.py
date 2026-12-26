"""Unified bounded LRU dictionary and singleflight TTL cache for Market Board services."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

from ..common import MarketError
from ..network import localize_error

logger = logging.getLogger(__name__)


def _refresh_error_types() -> tuple[type[BaseException], ...]:
    import ccxt

    return (MarketError, OSError, TimeoutError, ValueError, TypeError, RuntimeError, ccxt.BaseError)


class _BoundedDict(OrderedDict):
    """Size-bounded LRU dictionary preventing unbounded in-memory cache growth."""

    def __init__(self, max_size: int = 1024):
        super().__init__()
        self.max_size = max_size

    def __setitem__(self, key: Any, value: Any) -> None:
        if key in self:
            self.move_to_end(key)
        super().__setitem__(key, value)
        while len(self) > self.max_size:
            self.popitem(last=False)

    def update(self, *args: Any, **kwargs: Any) -> None:
        for k, v in dict(*args, **kwargs).items():
            self[k] = v


class SingleflightCache:
    """Unified singleflight refresh coordinator with error-safe TTL, stale-on-error fallback, and bounded LRU storage."""

    def __init__(
        self,
        *,
        max_size: int = 1024,
        track_task: Callable[[asyncio.Task[Any]], Any] | None = None,
    ) -> None:
        self.values: _BoundedDict = _BoundedDict(max_size)
        self.refreshed_at: dict[str, float] = {}
        self.tasks: dict[str, asyncio.Task[Any]] = {}
        self.errors: dict[str, str] = {}
        self.error_objs: dict[str, tuple[str, BaseException]] = {}
        self._track_task = track_task

    def _track(self, task: asyncio.Task[Any]) -> None:
        if self._track_task is not None:
            self._track_task(task)

    def is_stale(self, key: str, ttl_seconds: float) -> bool:
        last = self.refreshed_at.get(key)
        return last is None or (time.monotonic() - last) >= ttl_seconds

    @staticmethod
    def is_fresh_entry(entry: dict[str, Any] | None, ttl_seconds: float) -> bool:
        if not entry:
            return False
        return (time.monotonic() - float(entry.get("_at", 0.0))) < ttl_seconds

    def record_error(self, key: str, exc: BaseException) -> str:
        msg = localize_error(exc)
        self.errors[key] = msg
        self.error_objs[key] = (msg, exc)
        return msg

    def localized_error(self, key: str) -> str | None:
        if key not in self.errors:
            self.error_objs.pop(key, None)
            return None
        raw_msg = self.errors[key]
        entry = self.error_objs.get(key)
        if entry is None and key == "coingecko":
            for sub_k in ("coingecko:markets", "coingecko:categories", "coingecko:global"):
                cand = self.error_objs.get(sub_k)
                if cand is not None and cand[0] == raw_msg:
                    entry = cand
                    break
        if entry is not None and entry[0] == raw_msg:
            return localize_error(entry[1])
        return raw_msg

    def clear_source_errors(self, source_id: str) -> None:
        """Remove cached board errors belonging to a disabled or reconfigured source."""
        sid = (source_id or "").strip().lower()
        if not sid:
            return
        by_source: dict[str, tuple[str, ...]] = {
            "coingecko": ("coingecko", "coingecko:global", "coingecko:markets", "coingecko:categories"),
            "eastmoney": (
                "cn_boards", "cn_csi300", "cn_all", "cn_pools", "cn_margin",
                "cn_lhb", "cn_lhb_seats", "hk_snapshot", "us_breadth",
            ),
            "twse": ("tw_snapshot", "tw_screener_snapshot", "tw_institutional"),
            "fugle": ("tw_snapshot", "tw_screener_snapshot"),
            "yfinance": ("us_top",),
        }
        prefixes: tuple[str, ...] = (f"{sid}:", f"crypto:{sid}:")
        if sid == "eastmoney":
            prefixes = (*prefixes, "cn_sector:")
        elif sid == "yfinance":
            prefixes = (*prefixes, "yahoo_spark:")
        elif sid == "dukascopy":
            prefixes = (*prefixes, "precious:")
        exact = set(by_source.get(sid, ())) | {sid}
        for key in list(self.errors):
            if key in exact or key.startswith(prefixes):
                self.errors.pop(key, None)
                self.error_objs.pop(key, None)
        for key in list(self.error_objs):
            if key in exact or key.startswith(prefixes):
                self.error_objs.pop(key, None)

    async def await_bounded(self, awaitable: Any, timeout: float | None) -> None:
        task = awaitable if isinstance(awaitable, asyncio.Future) else asyncio.ensure_future(awaitable)
        if isinstance(task, asyncio.Task):
            self._track(task)
        try:
            if timeout is not None:
                await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
            else:
                await asyncio.shield(task)
        except TimeoutError:
            return
        except asyncio.CancelledError:
            # Propagate caller cancellation; swallow only if the shielded task itself was cancelled.
            if not task.cancelled():
                raise
        except Exception:
            # Task-side failure is recorded/inspected by the caller via task outcome.
            if task.done() and not task.cancelled():
                task.exception()

    async def run_refresh(
        self,
        key: str,
        ttl_seconds: float,
        coro_factory: Callable[[], Awaitable[Any]],
        *,
        wait: bool = False,
        force: bool = False,
        timeout: float | None = None,
    ) -> bool:
        """Run an async refresh with singleflight deduplication and error-safe TTL."""
        if not force and not self.is_stale(key, ttl_seconds):
            return False
        existing = self.tasks.get(key)
        if existing is not None and not existing.done():
            if wait:
                await self.await_bounded(existing, timeout)
            return True

        async def _runner() -> None:
            try:
                await coro_factory()
            except _refresh_error_types() as exc:
                # NEVER update refreshed_at on error so retries work immediately.
                self.record_error(key, exc)
                logger.debug("Board refresh %s failed: %s", key, exc)
            else:
                self.refreshed_at[key] = time.monotonic()
                self.errors.pop(key, None)
                self.error_objs.pop(key, None)
            finally:
                if self.tasks.get(key) is asyncio.current_task():
                    self.tasks.pop(key, None)

        task = asyncio.create_task(_runner())
        self.tasks[key] = task
        self._track(task)
        if wait:
            await self.await_bounded(task, timeout)
        return True

    def _resolve_fetch_outcome(
        self,
        task: asyncio.Task[Any],
        key: str,
        *,
        stale_on_error: bool,
    ) -> Any:
        """Resolve a completed or still-running get_or_fetch task identically for leader and waiters."""
        if not task.done():
            return self.values.get(key)
        if task.cancelled():
            return self.values.get(key) if stale_on_error else None
        unhandled = task.exception()
        if unhandled is not None:
            if stale_on_error and key in self.values:
                return self.values[key]
            raise unhandled
        outcome = task.result()
        if isinstance(outcome, tuple) and len(outcome) == 3:
            ok, val, err = outcome
            if ok:
                return val
            if stale_on_error and key in self.values:
                return self.values[key]
            if err is not None:
                raise err
            return None
        return self.values.get(key)

    async def get_or_fetch(
        self,
        key: str,
        ttl_seconds: float,
        coro_factory: Callable[[], Awaitable[Any]],
        *,
        force: bool = False,
        timeout: float | None = None,
        stale_on_error: bool = True,
    ) -> Any:
        """Fetch a bounded cached value with singleflight dedup, TTL expiry, and stale-on-error fallback."""
        if not force and key in self.values and not self.is_stale(key, ttl_seconds):
            return self.values[key]
        existing = self.tasks.get(key)
        if existing is not None and not existing.done():
            await self.await_bounded(existing, timeout)
            return self._resolve_fetch_outcome(existing, key, stale_on_error=stale_on_error)

        async def _runner() -> tuple[bool, Any, BaseException | None]:
            try:
                result = await coro_factory()
            except _refresh_error_types() as exc:
                self.record_error(key, exc)
                logger.debug("Singleflight value fetch %s failed: %s", key, exc)
                return (False, None, exc)
            else:
                self.values[key] = result
                self.refreshed_at[key] = time.monotonic()
                self.errors.pop(key, None)
                self.error_objs.pop(key, None)
                return (True, result, None)
            finally:
                if self.tasks.get(key) is asyncio.current_task():
                    self.tasks.pop(key, None)

        task = asyncio.create_task(_runner())
        self.tasks[key] = task
        self._track(task)
        await self.await_bounded(task, timeout)
        return self._resolve_fetch_outcome(task, key, stale_on_error=stale_on_error)

    async def fetch_entry(
        self,
        mapping: dict[str, dict[str, Any]],
        key: str,
        ttl_seconds: float,
        coro_factory: Callable[[], Awaitable[dict[str, Any] | None]],
        *,
        force: bool = False,
        timeout: float | None = None,
        task_namespace: str = "entry",
    ) -> dict[str, Any] | None:
        """Singleflight refresh for per-item timed dict caches (entries carrying ``_at``)."""
        cached = mapping.get(key)
        if not force and self.is_fresh_entry(cached, ttl_seconds):
            return cached
        task_key = f"{task_namespace}:{key}"
        existing = self.tasks.get(task_key)
        if existing is not None and not existing.done():
            await self.await_bounded(existing, timeout)
            return mapping.get(key)

        async def _runner() -> None:
            try:
                result = await coro_factory()
            except _refresh_error_types() as exc:
                logger.debug("Board cache entry %s failed: %s", task_key, exc)
            else:
                if result is not None:
                    mapping[key] = {**result, "_at": time.monotonic()}
            finally:
                if self.tasks.get(task_key) is asyncio.current_task():
                    self.tasks.pop(task_key, None)

        task = asyncio.create_task(_runner())
        self.tasks[task_key] = task
        self._track(task)
        await self.await_bounded(task, timeout)
        return mapping.get(key)
