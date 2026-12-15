"""Priority-aware in-flight coordination for ``Data.fill``.

``Data.fill`` must never hold a per-series lock across network I/O or rate-limit gates: doing so causes
priority inversion whenever a low-priority background download (``JOBS``) blocks an interactive chart open
(``INTERACTIVE`` / ``LIVE``) on the same series.

Instead, ``Data.fill`` holds the series lock only around fast local store commits, and uses
``FillCoordinator`` to deduplicate overlapping work at the same or higher priority while allowing strictly
higher-priority callers to bypass lower-priority in-flight fetches immediately.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from .store import SeriesKey


@dataclass
class _InflightUnit:
    key: SeriesKey
    start: int
    end: int
    archive: tuple[str, int] | None
    priority: int
    source_id: str | None = None
    persist_refusal: bool = True
    done: asyncio.Event = field(default_factory=asyncio.Event)
    problem: dict | None = None
    cancelled: bool = False


class FillCoordinator:
    """Tracks active fills per series and coordinates priority-aware unit deduplication."""

    def __init__(self) -> None:
        self._active: dict[SeriesKey, int] = {}
        self._units: dict[SeriesKey, list[_InflightUnit]] = {}

    @asynccontextmanager
    async def track(self, key: SeriesKey):
        self._active[key] = self._active.get(key, 0) + 1
        try:
            yield
        finally:
            remaining = self._active.get(key, 1) - 1
            if remaining <= 0:
                self._active.pop(key, None)
            else:
                self._active[key] = remaining

    def is_active(self, key: SeriesKey) -> bool:
        return self._active.get(key, 0) > 0

    def _covering_peer(
        self,
        key: SeriesKey,
        start: int,
        end: int,
        archive: tuple[str, int] | None,
        priority: int,
        source_id: str | None,
        persist_refusal: bool,
    ) -> _InflightUnit | None:
        for item in self._units.get(key, ()):
            if (
                item.priority <= priority
                and item.source_id == source_id
                and (item.persist_refusal or not persist_refusal)
                and item.archive == archive
                and item.start <= start
                and item.end >= end
            ):
                return item
        return None

    async def execute_unit(
        self,
        key: SeriesKey,
        start: int,
        end: int,
        archive: tuple[str, int] | None,
        priority: int,
        work: Callable[[], Awaitable[dict | None]],
        *,
        source_id: str | None = None,
        persist_refusal: bool = True,
    ) -> tuple[bool, dict | None]:
        """Run ``work`` for one unit or deduplicate against an equal/higher-priority peer.

        Returns ``(deduped, problem)``: when ``deduped`` is True, a peer of equal or higher priority
        already ran this unit (and ``problem`` is its failure problem, if any). Strictly higher-priority
        callers (lower ``priority`` integer) never wait on lower-priority peers.
        """
        while True:
            peer = self._covering_peer(key, start, end, archive, priority, source_id, persist_refusal)
            if peer is None:
                break
            await peer.done.wait()
            if not peer.cancelled:
                return True, peer.problem

        entry = _InflightUnit(
            key=key,
            start=start,
            end=end,
            archive=archive,
            priority=priority,
            source_id=source_id,
            persist_refusal=persist_refusal,
        )
        bucket = self._units.setdefault(key, [])
        bucket.append(entry)
        try:
            problem = await work()
            entry.problem = problem
            return False, problem
        except asyncio.CancelledError:
            entry.cancelled = True
            raise
        except BaseException:
            entry.cancelled = True
            raise
        finally:
            try:
                bucket.remove(entry)
            except ValueError:
                pass
            if not bucket:
                self._units.pop(key, None)
            entry.done.set()
