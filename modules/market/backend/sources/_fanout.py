"""Unified bounded-queue fanout hub with backpressure for live high-frequency streams and quote pollers."""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any, Literal

CLOSED = object()
_CONTROL_EVENT_TYPES = frozenset({"subscribed", "gap", "_error"})
BackpressurePolicy = Literal["drop_oldest", "coalesce_latest"]


def is_control_event(item: Any, sentinel: object = CLOSED) -> bool:
    """True for lifecycle/control events that must never be silently evicted behind data ticks."""
    return item is sentinel or (isinstance(item, dict) and item.get("type") in _CONTROL_EVENT_TYPES)


class BoundedSubscriberQueue:
    """Bounded async queue with deterministic backpressure (``drop_oldest`` or ``coalesce_latest``)."""

    def __init__(
        self,
        *,
        maxsize: int = 256,
        policy: BackpressurePolicy = "drop_oldest",
        sentinel: object = CLOSED,
    ) -> None:
        if maxsize < 1:
            raise ValueError(f"maxsize must be >= 1, got {maxsize}")
        if policy not in ("drop_oldest", "coalesce_latest"):
            raise ValueError(f"Unknown backpressure policy: {policy!r}")
        self.maxsize = int(maxsize)
        self.policy: BackpressurePolicy = policy
        self._sentinel = sentinel
        self._items: deque[Any] = deque()
        self._ready = asyncio.Event()
        self.dropped = 0

    def _evict_oldest_data(self) -> bool:
        for idx, existing in enumerate(self._items):
            if not is_control_event(existing, self._sentinel):
                del self._items[idx]
                return True
        return False

    def put_nowait(self, item: Any) -> None:
        if is_control_event(item, self._sentinel):
            if len(self._items) >= self.maxsize and self._evict_oldest_data():
                self.dropped += 1
            self._items.append(item)
            self._ready.set()
            return
        if self.policy == "coalesce_latest":
            if self._items and not is_control_event(self._items[-1], self._sentinel):
                self._items[-1] = item
                self.dropped += 1
                self._ready.set()
                return
        if len(self._items) >= self.maxsize:
            if not self._evict_oldest_data():
                self.dropped += 1
                return
            self.dropped += 1
        self._items.append(item)
        self._ready.set()

    async def get(self) -> Any:
        while not self._items:
            self._ready.clear()
            await self._ready.wait()
        item = self._items.popleft()
        if not self._items:
            self._ready.clear()
        return item

    def get_nowait(self) -> Any:
        if not self._items:
            raise asyncio.QueueEmpty
        item = self._items.popleft()
        if not self._items:
            self._ready.clear()
        return item

    def qsize(self) -> int:
        return len(self._items)

    def empty(self) -> bool:
        return not self._items

    def full(self) -> bool:
        return len(self._items) >= self.maxsize


class BoundedFanoutHub:
    """Manages keyed sets of ``BoundedSubscriberQueue`` instances with uniform broadcast & close semantics."""

    def __init__(
        self,
        *,
        maxsize: int = 256,
        policy: BackpressurePolicy = "drop_oldest",
        sentinel: object = CLOSED,
    ) -> None:
        self.maxsize = int(maxsize)
        self.policy: BackpressurePolicy = policy
        self.sentinel = sentinel
        self._subscribers: dict[Any, set[BoundedSubscriberQueue]] = {}

    def subscribe(self, key: Any) -> BoundedSubscriberQueue:
        queue = BoundedSubscriberQueue(maxsize=self.maxsize, policy=self.policy, sentinel=self.sentinel)
        self._subscribers.setdefault(key, set()).add(queue)
        return queue

    def unsubscribe(self, key: Any, queue: BoundedSubscriberQueue) -> bool:
        """Remove ``queue`` from ``key``; returns ``True`` when no subscribers remain for ``key``."""
        listeners = self._subscribers.get(key)
        if listeners is None:
            return False
        listeners.discard(queue)
        if not listeners:
            self._subscribers.pop(key, None)
            return True
        return False

    def subscribers(self, key: Any) -> tuple[BoundedSubscriberQueue, ...]:
        return tuple(self._subscribers.get(key, ()))

    def keys(self) -> list[Any]:
        return list(self._subscribers)

    def has_key(self, key: Any) -> bool:
        return key in self._subscribers

    def has_subscribers(self) -> bool:
        return bool(self._subscribers)

    def broadcast(self, key: Any, item: Any) -> None:
        for queue in tuple(self._subscribers.get(key, ())):
            queue.put_nowait(item)

    def broadcast_all(self, item: Any) -> None:
        for listeners in tuple(self._subscribers.values()):
            for queue in tuple(listeners):
                queue.put_nowait(item)

    def close_key(self, key: Any) -> None:
        self.broadcast(key, self.sentinel)
        self._subscribers.pop(key, None)

    def close_all(self) -> None:
        self.broadcast_all(self.sentinel)
        self._subscribers.clear()
