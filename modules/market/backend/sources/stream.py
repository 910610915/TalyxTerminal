"""Shared WebSocket connections for official live sources.

One pool per venue endpoint multiplexes many streams over few connections (a
connection carries up to ``max_streams``). Each stream has subscribers (queues)
that receive source events:

- ``{"type": "subscribed"}`` once a stream delivers data on a fresh connection;
- the venue's data events, already parsed by the venue's ``route`` function;
- ``{"type": "gap", "problem": ...}`` when the connection carrying it was lost
  (data may be missing until the next ``subscribed``).

A connection is replaced before the venue's planned disconnect (Binance closes
every connection after 24 hours): the new one is opened and subscribed first and
the old one closed once the new one delivers, so consumers see no gap. A
connection that delivers nothing for ``heartbeat`` seconds is treated as dead.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from talyx_sdk.i18n import t

from ..common import MarketError

BACKOFF = (0.5, 1, 2, 5, 10, 30)
PING = 6.0
_CLOSED = object()


class _Connection:
    def __init__(self, pool: WsPool, streams: set[str]):
        self.pool = pool
        self.streams = set(streams)
        self.ws = None
        self.reader: asyncio.Task | None = None
        self.opened = 0.0
        self.delivered: set[str] = set()
        self.received: set[str] = set()
        self.first_message = asyncio.Event()
        self.retiring = False
        self.reconnecting = False

    async def open(self) -> None:
        # WebSocket pings: a connection whose path went dead without closing (a proxy node switched away) is
        # noticed within about PING * 1.5 s, not after the venue's silence limit.
        self.ws = await self.pool.egress.websocket(self.pool.source_id, self.pool.url, heartbeat=PING)
        self.opened = time.monotonic()
        if self.streams:
            await self.send_subscribe(sorted(self.streams))
        self.reader = asyncio.ensure_future(self.read())

    async def send_subscribe(self, streams: list[str]) -> None:
        for message in self.pool.subscribe_messages(streams):
            await self.ws.send_str(message if isinstance(message, str) else json.dumps(message))

    async def send_unsubscribe(self, streams: list[str]) -> None:
        if self.ws is None or self.ws.closed:
            return
        for message in self.pool.unsubscribe_messages(streams):
            with contextlib.suppress(Exception):
                await self.ws.send_str(message if isinstance(message, str) else json.dumps(message))

    async def read(self) -> None:

        pinger = asyncio.ensure_future(self.ping()) if self.pool.ping else None
        problem = None
        try:
            while True:
                try:
                    if self.pool.allow_silent:
                        message = await self.ws.receive()
                    else:
                        message = await asyncio.wait_for(self.ws.receive(), self.pool.heartbeat)
                except TimeoutError:
                    logging.getLogger(__name__).info("%s sent nothing for %g s", self.pool.source_id, self.pool.heartbeat)
                    problem = {"code": "source_unavailable", "message": t("Reconnecting…"), "sourceId": self.pool.source_id,
                               "status": None, "retryAt": None}
                    break
                kind = getattr(message.type, "name", str(message.type))
                if kind in ("CLOSE", "CLOSING", "CLOSED", "ERROR"):
                    break
                if kind not in ("TEXT", "BINARY"):
                    continue
                data = message.data
                if self.pool.is_pong(data):
                    continue
                try:
                    events = self.pool.route(data)
                except Exception:  # noqa: BLE001 - one bad frame does not end the stream
                    continue
                if not events or any(event.get("type") not in ("gap", "error") for _stream, event in events):
                    self.first_message.set()
                for stream, event in events:
                    if stream == "*":
                        targets = [s for s in self.streams if s not in self.delivered] or list(self.streams)
                    elif stream in self.streams:
                        targets = [stream]
                    else:
                        continue
                    is_ack = event.get("type") == "subscribed"
                    is_data = event.get("type") not in ("gap", "error")
                    for target_stream in targets:
                        if is_ack:
                            self.received.add(target_stream)
                            if self.pool.ack_subscribe and target_stream not in self.delivered:
                                self.delivered.add(target_stream)
                                self.pool.deliver(target_stream, {"type": "subscribed", "mode": "live"})
                            continue
                        if is_data:
                            self.received.add(target_stream)
                            if target_stream not in self.delivered:
                                self.delivered.add(target_stream)
                                self.pool.deliver(target_stream, {"type": "subscribed", "mode": "live"})
                        self.pool.deliver(target_stream, event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - any transport failure ends this connection
            logging.getLogger(__name__).warning("%s stream closed: %s", self.pool.source_id, exc)
            problem = {"code": "source_unavailable", "message": t("Reconnecting…"),
                       "sourceId": self.pool.source_id, "status": None, "retryAt": None}
        finally:
            if pinger:
                pinger.cancel()
        if not self.retiring:
            await self.pool.lost(self, problem or {"code": "source_unavailable",
                                                   "message": t("Reconnecting…"),
                                                   "sourceId": self.pool.source_id, "status": None,
                                                   "retryAt": None})

    async def ping(self) -> None:
        while True:
            await asyncio.sleep(self.pool.ping_interval)
            if self.ws is None:
                continue
            with contextlib.suppress(Exception):
                payload = self.pool.ping() if callable(self.pool.ping) else self.pool.ping
                await self.ws.send_str(payload if isinstance(payload, str) else json.dumps(payload))

    async def close(self) -> None:
        self.retiring = True
        if self.reader:
            self.reader.cancel()
            with contextlib.suppress(BaseException):
                await self.reader
        if self.ws is not None:
            with contextlib.suppress(Exception):
                await self.ws.close()


class WsPool:
    def __init__(self, egress, source_id: str, url: str, *, route: Callable[[Any], list[tuple[str, dict]]],
                 subscribe: Callable[[list[str]], list], unsubscribe: Callable[[list[str]], list],
                 max_streams: int = 200, rotate_after: float | None = None, heartbeat: float = 60.0,
                 ping: str | dict | Callable[[], Any] | None = None, ping_interval: float = 20.0, pong: str | None = None,
                 ack_subscribe: bool = False, allow_silent: bool = False):
        self.egress, self.source_id, self.url = egress, source_id, url
        self.route, self.subscribe_messages, self.unsubscribe_messages = route, subscribe, unsubscribe
        self.max_streams, self.rotate_after, self.heartbeat = max_streams, rotate_after, heartbeat
        self.ping, self.ping_interval, self.pong = ping, ping_interval, pong
        self.ack_subscribe, self.allow_silent = ack_subscribe, allow_silent
        self.subscribers: dict[str, set[asyncio.Queue]] = {}
        self.connections: list[_Connection] = []
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._closed = False
        self.opened_connections = 0

    def is_pong(self, data) -> bool:
        return self.pong is not None and data == self.pong

    def deliver(self, stream: str, event: dict) -> None:
        for queue in tuple(self.subscribers.get(stream, ())):
            queue.put_nowait(event)

    def _spawn(self, coroutine) -> None:
        task = asyncio.ensure_future(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def subscribe(self, stream: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        async with self._lock:
            if self._closed:
                raise MarketError("source_unavailable", t("Reconnecting…"), source_id=self.source_id)
            listeners = self.subscribers.setdefault(stream, set())
            listeners.add(queue)
            if len(listeners) > 1:
                carrier = next((c for c in self.connections if stream in c.streams), None)
                if carrier is not None and not carrier.reconnecting:
                    if stream in carrier.delivered:
                        queue.put_nowait({"type": "subscribed", "mode": "live"})
                    elif self.allow_silent and not self.ack_subscribe and carrier.ws is not None and not carrier.ws.closed:
                        carrier.delivered.add(stream)
                        queue.put_nowait({"type": "subscribed", "mode": "live"})
                return queue
            connection = next((c for c in self.connections if not c.retiring and not c.reconnecting
                               and len(c.streams) < self.max_streams and c.ws is not None and not c.ws.closed), None)
            if connection is None:
                connection = _Connection(self, {stream})
                self.connections.append(connection)
                try:
                    await connection.open()
                    if self._closed:
                        raise MarketError("source_unavailable", t("Reconnecting…"), source_id=self.source_id)
                except BaseException:
                    if connection in self.connections:
                        self.connections.remove(connection)
                    listeners.discard(queue)
                    if not listeners:
                        self.subscribers.pop(stream, None)
                    await connection.close()
                    raise
                self.opened_connections += 1
                if self.rotate_after:
                    self._spawn(self._rotate_later(connection))
            else:
                connection.streams.add(stream)
                try:
                    await connection.send_subscribe([stream])
                    if self._closed:
                        raise MarketError("source_unavailable", t("Reconnecting…"), source_id=self.source_id)
                except BaseException:
                    connection.streams.discard(stream)
                    listeners.discard(queue)
                    if not listeners:
                        self.subscribers.pop(stream, None)
                    raise
            if self.allow_silent and not self.ack_subscribe and not connection.reconnecting:
                connection.delivered.add(stream)
                queue.put_nowait({"type": "subscribed", "mode": "live"})
        return queue

    async def unsubscribe(self, stream: str, queue: asyncio.Queue) -> None:
        async with self._lock:
            listeners = self.subscribers.get(stream)
            if not listeners:
                return
            listeners.discard(queue)
            if listeners:
                return
            del self.subscribers[stream]
            for connection in list(self.connections):
                if stream in connection.streams:
                    connection.streams.discard(stream)
                    connection.delivered.discard(stream)
                    if connection.streams:
                        await connection.send_unsubscribe([stream])
                    else:
                        self.connections.remove(connection)
                        await connection.close()

    async def lost(self, connection: _Connection, problem: dict) -> None:
        """A connection died: report a gap, then reconnect it with backoff."""
        connection.reconnecting = True
        for stream in connection.streams:
            self.deliver(stream, {"type": "gap", "problem": problem})
        connection.delivered.clear()
        self._spawn(self._reconnect(connection))

    async def _reconnect(self, connection: _Connection) -> None:
        attempt = 0
        while connection in self.connections and connection.streams:
            await asyncio.sleep(BACKOFF[min(attempt, len(BACKOFF) - 1)])
            attempt += 1
            if connection not in self.connections or not connection.streams:
                return
            fresh = _Connection(self, connection.streams)
            try:
                await fresh.open()
            except Exception as exc:  # noqa: BLE001 - retry on any transport or handshake failure
                await fresh.close()
                problem = exc.problem() if isinstance(exc, MarketError) else {
                    "code": "source_unavailable", "message": t("Reconnecting…"),
                    "sourceId": self.source_id, "status": None, "retryAt": None}
                for stream in connection.streams:
                    self.deliver(stream, {"type": "gap", "problem": problem})
                continue
            async with self._lock:
                if connection not in self.connections or not connection.streams or self._closed:
                    await fresh.close()
                    return
                added = sorted(connection.streams - fresh.streams)
                removed = sorted(fresh.streams - connection.streams)
                if added:
                    try:
                        await fresh.send_subscribe(added)
                    except Exception:  # noqa: BLE001 - retry on transport failure
                        await fresh.close()
                        continue
                if removed:
                    await fresh.send_unsubscribe(removed)
                fresh.streams = set(connection.streams)
                fresh.delivered &= fresh.streams
                self.connections[self.connections.index(connection)] = fresh
                self.opened_connections += 1
                if self.allow_silent and not self.ack_subscribe:
                    # Raw URL streams without subscribe ACK (e.g. Binance !forceOrder@arr) may stay silent after
                    # reconnect: immediately restore "subscribed" so recording resumes coverage spans without gaps.
                    for stream_name in sorted(fresh.streams):
                        if stream_name not in fresh.delivered:
                            fresh.delivered.add(stream_name)
                            self.deliver(stream_name, {"type": "subscribed", "mode": "live"})
            await connection.close()
            if self.rotate_after:
                self._spawn(self._rotate_later(fresh))
            return

    async def _rotate_later(self, connection: _Connection) -> None:
        """Replace a connection before the venue's planned disconnect, without a gap."""
        await asyncio.sleep(self.rotate_after)
        while connection in self.connections and not self._closed:
            fresh = _Connection(self, connection.streams)
            # No new "subscribed" for streams that never stopped; a stream the old connection lost does get one.
            fresh.delivered = set(connection.delivered)
            try:
                await fresh.open()
                if not (self.allow_silent and not self.ack_subscribe):
                    await asyncio.wait_for(fresh.first_message.wait(), self.heartbeat)
            except (MarketError, TimeoutError):
                await fresh.close()
                await asyncio.sleep(5)
                continue
            sync_failed = False
            async with self._lock:
                if connection not in self.connections or not connection.streams or self._closed:
                    await fresh.close()
                    return
                added = sorted(connection.streams - fresh.streams)
                removed = sorted(fresh.streams - connection.streams)
                if added:
                    try:
                        await fresh.send_subscribe(added)
                    except Exception:  # noqa: BLE001 - retry rotation if subscribe on new socket fails
                        sync_failed = True
                if not sync_failed:
                    if removed:
                        await fresh.send_unsubscribe(removed)
                    fresh.streams = set(connection.streams)
                    if connection.reconnecting:
                        # Old connection died mid-rotation (subscribers saw "gap"): deliver "subscribed" for any
                        # stream that already got a frame on fresh (or all streams for silent no-ACK raw URLs),
                        # and clear delivered for the rest so their next frame emits "subscribed".
                        already_live = (
                            set(fresh.streams)
                            if (self.allow_silent and not self.ack_subscribe)
                            else (fresh.received & fresh.streams)
                        )
                        fresh.delivered = set(already_live)
                        for stream_name in sorted(already_live):
                            self.deliver(stream_name, {"type": "subscribed", "mode": "live"})
                    else:
                        fresh.delivered = (fresh.delivered | connection.delivered) & fresh.streams
                    self.connections[self.connections.index(connection)] = fresh
                    self.opened_connections += 1
            if sync_failed:
                await fresh.close()
                await asyncio.sleep(5)
                continue
            await connection.close()
            self._spawn(self._rotate_later(fresh))
            return

    def _notify_closed(self) -> None:
        problem = {
            "code": "source_unavailable",
            "message": t("Reconnecting…"),
            "sourceId": self.source_id,
            "status": None,
            "retryAt": None,
        }
        gap = {"type": "gap", "problem": problem}
        for listeners in tuple(self.subscribers.values()):
            for queue in tuple(listeners):
                queue.put_nowait(gap)
                queue.put_nowait(_CLOSED)
        self.subscribers.clear()

    async def close(self) -> None:
        self._closed = True
        for task in list(self._tasks):
            task.cancel()
        self._notify_closed()
        for connection in list(self.connections):
            await connection.close()
        self.connections.clear()
        self._notify_closed()


async def events(pool: WsPool, stream: str):
    """Async iterator of one stream's events; unsubscribes when the consumer stops."""
    queue = await pool.subscribe(stream)
    try:
        while True:
            event = await queue.get()
            if event is _CLOSED:
                return
            yield event
    finally:
        await pool.unsubscribe(stream, queue)
