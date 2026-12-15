"""Chart backend external signal subscription hub and per-channel history cache.

Maintains one shared ``platform.signals.changes`` subscription for channel metadata/state
and one reference-counted ``platform.signals.events`` cursor stream per active ``channelId``,
plus historical window pagination over ``platform.signals.read``.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .pine.signals import normalize_record

LOG = logging.getLogger(__name__)

MAX_CACHED_EVENTS = 50_000
MAX_READ_PAGES = 200
RECONNECT_DELAYS = (1.0, 2.0, 5.0, 10.0, 30.0)
DEGRADED_STATUSES = frozenset({"disabled", "deleted", "not_found", "reconnecting", "error"})

# Callback signature: (new_event_or_None, status_str, channel_name_str)
ChannelListener = Callable[[dict[str, Any] | None, str, str], None]


def channel_status_from_meta(meta: dict[str, Any] | None) -> str:
    """Map a platform ``SignalChannel`` record (or None if missing/deleted) to Pine status."""
    if meta is None:
        return "deleted"
    if not meta.get("enabled") or meta.get("state") == "disabled":
        return "disabled"
    state = str(meta.get("state") or "")
    if state in ("connecting", "reconnecting"):
        return "reconnecting"
    if state == "error":
        return "error"
    if state in ("listening", "connected"):
        return "ok"
    return "ok"


def degraded_message(status: str) -> str | None:
    """Human-readable non-fatal status text for the chart legend when a channel is degraded."""
    if status == "disabled":
        return t("Signal channel disabled")
    if status == "deleted":
        return t("Signal channel deleted")
    if status == "not_found":
        return t("Signal channel not found")
    if status == "reconnecting":
        return t("Signal channel reconnecting…")
    if status == "error":
        return t("Signal channel connection error")
    return None


class _ChannelFeed:
    """Shared per-channel live stream + bounded sorted event cache."""

    def __init__(self, hub: SignalHub, channel_id: str):
        self.hub = hub
        self.channel_id = channel_id
        self.listeners: set[ChannelListener] = set()
        self.events_by_seq: dict[int, dict[str, Any]] = {}
        self.last_seq: int | None = None
        meta = hub.channels.get(channel_id)
        self.status: str = hub.status_of(channel_id)
        self.name: str = hub.name_of(channel_id)
        self._last_received_at: Any = meta.get("lastReceivedAt") if isinstance(meta, dict) else None
        self._disconnected_at_ms: int | None = None
        self.task: asyncio.Task | None = None
        self._closed = False
        self._wake = asyncio.Event()
        self._wake_seq = 0

    def start(self) -> None:
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run(), name=f"chart.signals:{self.channel_id}")

    def wake(self) -> None:
        self._wake_seq += 1
        self._wake.set()

    def merge_events(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        added: list[dict[str, Any]] = []
        for raw in items:
            ev = normalize_record(raw)
            seq = ev["seq"]
            is_new = seq not in self.events_by_seq
            self.events_by_seq[seq] = ev
            if self.last_seq is None or seq > self.last_seq:
                self.last_seq = seq
            recv = ev.get("receivedAt")
            if isinstance(recv, int) and recv > 0 and (self._last_received_at is None or recv > self._last_received_at):
                self._last_received_at = recv
            if is_new:
                added.append(ev)
        if len(self.events_by_seq) > MAX_CACHED_EVENTS:
            drop_count = len(self.events_by_seq) - MAX_CACHED_EVENTS
            for seq in sorted(self.events_by_seq)[:drop_count]:
                del self.events_by_seq[seq]
        return added

    def _with_live_name(self, ev: dict[str, Any]) -> dict[str, Any]:
        if self.name:
            return {**ev, "channelName": self.name}
        return dict(ev)

    def events_in_window(self, since_ms: int | None, until_ms: int | None) -> list[dict[str, Any]]:
        out = [
            self._with_live_name(ev) for ev in self.events_by_seq.values()
            if (since_ms is None or ev["time"] >= since_ms)
            and (until_ms is None or ev["time"] <= until_ms)
        ]
        out.sort(key=lambda item: (item["time"], item["seq"]))
        return out

    def notify(self, event: dict[str, Any] | None) -> None:
        delivered = self._with_live_name(event) if event is not None else None
        for listener in list(self.listeners):
            try:
                listener(delivered, self.status, self.name)
            except Exception:  # noqa: BLE001 -- one consumer error must not drop other consumers
                LOG.exception("Signal listener failed for channel %s", self.channel_id)

    def on_channel_meta(self, meta: dict[str, Any] | None) -> None:
        prev_status = self.status
        prev_name = self.name
        prev_last_received = self._last_received_at
        self.status = channel_status_from_meta(meta)
        if meta is not None and meta.get("name"):
            self.name = str(meta["name"])
        next_last_received = meta.get("lastReceivedAt") if isinstance(meta, dict) else None
        self._last_received_at = next_last_received
        cleared = (
            meta is not None
            and prev_last_received is not None
            and next_last_received is None
            and bool(self.events_by_seq)
        )
        if cleared:
            self.events_by_seq.clear()
            self.last_seq = None
        if prev_status == "ok" and self.status in ("disabled", "reconnecting", "error"):
            if self._disconnected_at_ms is None:
                self._disconnected_at_ms = int(time.time() * 1000)
        if self.status != prev_status or self.name != prev_name or cleared:
            self.notify(None)
        if self.status in ("ok", "reconnecting"):
            self.wake()

    async def _catchup_empty_gap(self, since_ms: int) -> None:
        """Recover any signal emitted in the brief race between re-enabling an empty channel and subscribing."""
        try:
            items = await self.hub.read_window(self.channel_id, since_ms, None, update_feed_cache=False)
        except Exception:  # noqa: BLE001 -- best-effort gap recovery
            return
        if not items or self._closed:
            return
        added = self.merge_events(items)
        for ev in added:
            self.notify(ev)

    async def _run(self) -> None:
        attempt = 0
        while not self._closed:
            if self.status in ("disabled", "deleted"):
                self._wake.clear()
                if self._closed or self.status not in ("disabled", "deleted"):
                    continue
                await self._wake.wait()
                continue
            start_seq = self._wake_seq
            subscription = None
            try:
                gap_since = self._disconnected_at_ms if self.last_seq is None else None
                subscription = await self.hub.ctx.subscribe(
                    "platform.signals.events",
                    {"channelId": self.channel_id},
                    cursor=self.last_seq,
                )
                attempt = 0
                self._disconnected_at_ms = None
                meta = self.hub.channels.get(self.channel_id)
                next_status = channel_status_from_meta(meta) if meta is not None else "ok"
                if next_status != self.status:
                    self.status = next_status
                    self.notify(None)
                if gap_since is not None:
                    await self._catchup_empty_gap(max(0, gap_since - 1_000))
                async for item in subscription:
                    if self._closed:
                        break
                    ev = normalize_record(item)
                    if ev["channelName"] and ev["channelName"] != self.channel_id:
                        self.name = ev["channelName"]
                    self._last_received_at = ev["receivedAt"] or self._last_received_at
                    self.merge_events([ev])
                    self.notify(ev)
            except asyncio.CancelledError:
                raise
            except ContractError as error:
                if error.code == "channel_disabled":
                    if self._wake_seq != start_seq:
                        continue
                    if self._disconnected_at_ms is None:
                        self._disconnected_at_ms = int(time.time() * 1000)
                    if self.status != "disabled":
                        self.status = "disabled"
                        self.notify(None)
                    continue
                if error.code in ("channel_deleted", "not_found"):
                    if self._wake_seq != start_seq:
                        continue
                    if self.status != "deleted":
                        self.status = "deleted"
                        self.notify(None)
                    continue
                if error.code == "cursor_out_of_range" and self.last_seq is not None:
                    LOG.warning(
                        "Signal stream cursor %s for %s is out of range (%s); resetting to live tail",
                        self.last_seq,
                        self.channel_id,
                        error.message,
                    )
                    had_events = bool(self.events_by_seq)
                    self.last_seq = None
                    self._last_received_at = None
                    self._disconnected_at_ms = None
                    if had_events:
                        self.events_by_seq.clear()
                        self.notify(None)
                    attempt = 0
                    continue
                if error.code == "unavailable" and error.message == "TALYX is closing":
                    return
                if self._disconnected_at_ms is None:
                    self._disconnected_at_ms = int(time.time() * 1000)
                if self._wake_seq == start_seq and self.status != "reconnecting":
                    self.status = "reconnecting"
                    self.notify(None)
            except Exception as error:  # noqa: BLE001 -- bounded retry on transient stream failure
                LOG.warning("Signal events stream %s failed: %s", self.channel_id, error)
                if self._disconnected_at_ms is None:
                    self._disconnected_at_ms = int(time.time() * 1000)
                if self._wake_seq == start_seq and self.status != "reconnecting":
                    self.status = "reconnecting"
                    self.notify(None)
            finally:
                if subscription is not None:
                    try:
                        await subscription.close()
                    except (ContractError, OSError, RuntimeError) as error:
                        LOG.debug("Closing signal events subscription %s failed: %s", self.channel_id, error)
            if self._closed:
                return
            if self._wake_seq != start_seq:
                continue
            delay = RECONNECT_DELAYS[min(attempt, len(RECONNECT_DELAYS) - 1)]
            attempt += 1
            self._wake.clear()
            if self._closed or self._wake_seq != start_seq:
                continue
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except TimeoutError:
                pass

    async def close(self) -> None:
        self._closed = True
        self.wake()
        if self.task is not None and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


class _RefBinding:
    """Tracks a subscriber bound by channel ID OR case-insensitive channel display name."""

    def __init__(self, hub: SignalHub, ref: str, listener: ChannelListener):
        self.hub = hub
        self.ref = ref
        self.listener = listener
        self.resolved_id: str | None = None
        self._feed: _ChannelFeed | None = None
        self._closed = False

    def attach(self, channel_id: str | None) -> None:
        if self._closed or channel_id == self.resolved_id:
            return
        self.detach_feed()
        self.resolved_id = channel_id
        if channel_id is not None:
            feed = self.hub._acquire_feed(channel_id)
            feed.listeners.add(self.listener)
            self._feed = feed

    def detach_feed(self) -> None:
        if self._feed is not None:
            self.hub._release_feed(self._feed, self.listener)
            self._feed = None
        self.resolved_id = None

    def close(self) -> None:
        self._closed = True
        self.detach_feed()


class SignalHub:
    """Shared Chart-side cache & live subscription manager for ``platform.signals.*``."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.channels: dict[str, dict[str, Any]] = {}
        self._name_to_id: dict[str, str] = {}
        self.channels_loaded = False
        self.feeds: dict[str, _ChannelFeed] = {}
        self._ref_bindings: list[_RefBinding] = []
        self._changes_sub = None
        self._changes_task: asyncio.Task | None = None
        self._closing_tasks: set[asyncio.Task] = set()
        self._load_lock = asyncio.Lock()
        self._closed = False

    def _rebuild_name_index(self) -> None:
        # Deterministic ordering: enabled channels take precedence on name collisions, then channelId.
        ordered = sorted(
            self.channels.values(),
            key=lambda ch: (0 if ch.get("enabled") else 1, str(ch.get("channelId") or "")),
        )
        index: dict[str, str] = {}
        for item in ordered:
            cid = str(item.get("channelId") or "")
            name = str(item.get("name") or "").strip()
            if cid and name:
                index.setdefault(name.casefold(), cid)
        self._name_to_id = index

    def resolve_channel_ref(self, channel_ref: str) -> str | None:
        """Resolve a channel ID or case-insensitive channel display name to its canonical ``channelId``."""
        ref = channel_ref.strip() if isinstance(channel_ref, str) else ""
        if not ref:
            return None
        if ref in self.channels:
            return ref
        by_name = self._name_to_id.get(ref.casefold())
        if by_name is not None:
            return by_name
        if not self.channels_loaded and ref.startswith("sig_"):
            return ref
        return None

    def status_of(self, channel_ref: str) -> str:
        ref = channel_ref.strip() if isinstance(channel_ref, str) else ""
        if not ref:
            return "empty"
        if not self.channels_loaded:
            return "ok"
        resolved = self.resolve_channel_ref(ref)
        if resolved is None:
            return "deleted" if ref.startswith("sig_") else "not_found"
        feed = self.feeds.get(resolved)
        if feed is not None:
            return feed.status
        return channel_status_from_meta(self.channels.get(resolved))

    def name_of(self, channel_ref: str) -> str:
        ref = channel_ref.strip() if isinstance(channel_ref, str) else ""
        if not ref:
            return ""
        resolved = self.resolve_channel_ref(ref)
        if resolved is None:
            return ""
        feed = self.feeds.get(resolved)
        if feed is not None and feed.name:
            return feed.name
        meta = self.channels.get(resolved)
        return str(meta.get("name") or "") if meta else ""

    def _acquire_feed(self, channel_id: str) -> _ChannelFeed:
        feed = self.feeds.get(channel_id)
        if feed is None:
            feed = _ChannelFeed(self, channel_id)
            self.feeds[channel_id] = feed
            feed.start()
        return feed

    def _release_feed(self, feed: _ChannelFeed, listener: ChannelListener) -> None:
        feed.listeners.discard(listener)
        if not feed.listeners and self.feeds.get(feed.channel_id) is feed:
            del self.feeds[feed.channel_id]
            task = asyncio.create_task(feed.close(), name=f"chart.signal.close:{feed.channel_id}")
            self._closing_tasks.add(task)
            task.add_done_callback(self._closing_tasks.discard)

    def _rebind_ref_subscriptions(self) -> None:
        for binding in list(self._ref_bindings):
            if binding._closed:
                continue
            prev_id = binding.resolved_id
            next_id = self.resolve_channel_ref(binding.ref)
            if next_id != prev_id:
                binding.attach(next_id)
                st = self.status_of(binding.ref)
                nm = self.name_of(binding.ref)
                try:
                    binding.listener(None, st, nm)
                except Exception:  # noqa: BLE001 -- isolate consumer errors
                    LOG.exception("Signal listener failed on rebind for %s", binding.ref)

    async def _sync_channels(self) -> bool:
        try:
            rows = await self.ctx.call("platform.signals.channels", {})
        except ContractError as error:
            LOG.debug("platform.signals.channels unavailable: %s", error.message)
            return False
        if not isinstance(rows, list):
            return False
        next_channels = {
            str(item["channelId"]): item
            for item in rows
            if isinstance(item, dict) and item.get("channelId")
        }
        self.channels = next_channels
        self._rebuild_name_index()
        self.channels_loaded = True
        for channel_id, feed in list(self.feeds.items()):
            feed.on_channel_meta(next_channels.get(channel_id))
        self._rebind_ref_subscriptions()
        return True

    async def ensure_channels(self) -> None:
        if self.channels_loaded or self._closed:
            return
        async with self._load_lock:
            if self.channels_loaded or self._closed:
                return
            if not await self._sync_channels():
                return
            if self._changes_task is None and not self._closed:
                self._changes_task = asyncio.create_task(self._watch_changes(), name="chart.signals.changes")

    async def _watch_changes(self) -> None:
        attempt = 0
        reconnecting = False
        while not self._closed:
            sub = None
            try:
                sub = await self.ctx.subscribe("platform.signals.changes", {})
                self._changes_sub = sub
                attempt = 0
                if reconnecting:
                    await self._sync_channels()
                    reconnecting = False
                async for change in sub:
                    if self._closed:
                        break
                    self._apply_change(change)
            except asyncio.CancelledError:
                raise
            except ContractError as error:
                if error.code == "unavailable" and error.message == "TALYX is closing":
                    return
                if error.code in ("not_found", "unsupported"):
                    return
                LOG.debug("platform.signals.changes stream ended: %s", error.message)
            except Exception as error:  # noqa: BLE001
                LOG.warning("platform.signals.changes watch failed: %s", error)
            finally:
                if sub is not None:
                    try:
                        await sub.close()
                    except (ContractError, OSError, RuntimeError) as error:
                        LOG.debug("Closing platform.signals.changes subscription failed: %s", error)
                if self._changes_sub is sub:
                    self._changes_sub = None
            if self._closed:
                return
            reconnecting = True
            delay = RECONNECT_DELAYS[min(attempt, len(RECONNECT_DELAYS) - 1)]
            attempt += 1
            await asyncio.sleep(delay)

    def _apply_change(self, change: dict[str, Any]) -> None:
        kind = change.get("kind")
        channel_id = str(change.get("channelId") or "")
        if not channel_id:
            return
        if kind == "deleted":
            self.channels.pop(channel_id, None)
            self._rebuild_name_index()
            feed = self.feeds.get(channel_id)
            if feed is not None:
                feed.on_channel_meta(None)
            self._rebind_ref_subscriptions()
            return
        channel = change.get("channel")
        if isinstance(channel, dict):
            self.channels[channel_id] = channel
            self._rebuild_name_index()
            feed = self.feeds.get(channel_id)
            if feed is not None:
                feed.on_channel_meta(channel)
            self._rebind_ref_subscriptions()

    async def read_window(
        self,
        channel_ref: str,
        since_ms: int | None,
        until_ms: int | None,
        *,
        update_feed_cache: bool = True,
    ) -> list[dict[str, Any]]:
        """Fetch historical signals for ``channel_ref`` (ID or display name) across ``[since_ms, until_ms]``."""
        if not channel_ref or self._closed:
            return []
        await self.ensure_channels()
        channel_id = self.resolve_channel_ref(channel_ref)
        if channel_id is None:
            return []
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_READ_PAGES):
            payload: dict[str, Any] = {"channelId": channel_id, "limit": 500}
            if since_ms is not None:
                payload["since"] = int(since_ms)
            if until_ms is not None:
                payload["until"] = int(until_ms)
            if cursor is not None:
                payload["cursor"] = cursor
            try:
                page = await self.ctx.call("platform.signals.read", payload)
            except ContractError as error:
                if error.code in ("not_found", "channel_deleted"):
                    break
                LOG.warning("platform.signals.read failed for %s: %s", channel_id, error.message)
                break
            raw_items = page.get("items") if isinstance(page, dict) else None
            if isinstance(raw_items, list):
                items.extend(normalize_record(item) for item in raw_items if isinstance(item, dict))
            next_cursor = page.get("nextCursor") if isinstance(page, dict) else None
            if not next_cursor or next_cursor == cursor:
                break
            cursor = str(next_cursor)
        feed = self.feeds.get(channel_id)
        if update_feed_cache and feed is not None:
            if items:
                feed.merge_events(items)
            return feed.events_in_window(since_ms, until_ms)
        live_name = self.name_of(channel_id)
        dedup: dict[int, dict[str, Any]] = {}
        for ev in items:
            if (since_ms is None or ev["time"] >= since_ms) and (until_ms is None or ev["time"] <= until_ms):
                dedup[ev["seq"]] = {**ev, "channelName": live_name} if live_name else ev
        result = list(dedup.values())
        result.sort(key=lambda item: (item["time"], item["seq"]))
        return result

    def _populate_aliases(
        self,
        ref: str,
        resolved_id: str | None,
        name: str,
        aliases: dict[str, str],
    ) -> None:
        if resolved_id and resolved_id != ref:
            aliases.setdefault(resolved_id, ref)
        if name and name != ref:
            aliases.setdefault(name, ref)

    async def prepare_snapshot(
        self,
        channel_refs: list[str],
        since_ms: int | None,
        until_ms: int | None,
        *,
        update_feed_cache: bool = True,
    ) -> dict[str, Any]:
        """Fetch historical signals + status + channel names for one indicator instance."""
        await self.ensure_channels()
        unique = [ch for ch in dict.fromkeys(c.strip() for c in channel_refs if isinstance(c, str) and c.strip())]
        events_map: dict[str, list[dict[str, Any]]] = {}
        status_map: dict[str, str] = {}
        names_map: dict[str, str] = {}
        aliases: dict[str, str] = {}
        for ref in unique:
            resolved_id = self.resolve_channel_ref(ref)
            events_map[ref] = (
                await self.read_window(resolved_id, since_ms, until_ms, update_feed_cache=update_feed_cache)
                if resolved_id is not None
                else []
            )
            status_map[ref] = self.status_of(ref)
            name = self.name_of(ref)
            names_map[ref] = name
            self._populate_aliases(ref, resolved_id, name, aliases)
        return {"events": events_map, "status": status_map, "channelNames": names_map, "aliases": aliases}

    def current_snapshot(
        self,
        channel_refs: list[str],
        since_ms: int | None,
        until_ms: int | None,
    ) -> dict[str, Any]:
        """Build an immediate in-memory snapshot from subscribed channel caches (zero I/O)."""
        unique = [ch for ch in dict.fromkeys(c.strip() for c in channel_refs if isinstance(c, str) and c.strip())]
        events_map: dict[str, list[dict[str, Any]]] = {}
        status_map: dict[str, str] = {}
        names_map: dict[str, str] = {}
        aliases: dict[str, str] = {}
        for ref in unique:
            resolved_id = self.resolve_channel_ref(ref)
            feed = self.feeds.get(resolved_id) if resolved_id is not None else None
            events_map[ref] = feed.events_in_window(since_ms, until_ms) if feed is not None else []
            status_map[ref] = self.status_of(ref)
            name = self.name_of(ref)
            names_map[ref] = name
            self._populate_aliases(ref, resolved_id, name, aliases)
        return {"events": events_map, "status": status_map, "channelNames": names_map, "aliases": aliases}

    def delta_snapshot(
        self,
        channel_refs: list[str],
        target_ref: str,
        event: dict[str, Any],
    ) -> dict[str, Any]:
        """Build a compact incremental payload containing only the newly arrived event + current metadata."""
        unique = [ch for ch in dict.fromkeys(c.strip() for c in channel_refs if isinstance(c, str) and c.strip())]
        status_map: dict[str, str] = {}
        names_map: dict[str, str] = {}
        aliases: dict[str, str] = {}
        for ref in unique:
            resolved_id = self.resolve_channel_ref(ref)
            status_map[ref] = self.status_of(ref)
            name = self.name_of(ref)
            names_map[ref] = name
            self._populate_aliases(ref, resolved_id, name, aliases)
        return {
            "events": {target_ref: [dict(event)]},
            "status": status_map,
            "channelNames": names_map,
            "aliases": aliases,
        }

    async def subscribe_channel(self, channel_ref: str, listener: ChannelListener) -> Callable[[], None]:
        """Attach ``listener`` to a channel ID or case-insensitive display name; dynamically rebinds on rename/create."""
        await self.ensure_channels()
        ref = channel_ref.strip() if isinstance(channel_ref, str) else ""
        binding = _RefBinding(self, ref, listener)
        self._ref_bindings.append(binding)
        resolved_id = self.resolve_channel_ref(ref)
        if resolved_id is not None:
            binding.attach(resolved_id)

        def unsubscribe() -> None:
            if binding in self._ref_bindings:
                self._ref_bindings.remove(binding)
            binding.close()

        return unsubscribe

    async def close(self) -> None:
        self._closed = True
        if self._changes_task is not None and not self._changes_task.done():
            self._changes_task.cancel()
            await asyncio.gather(self._changes_task, return_exceptions=True)
        self._changes_task = None
        if self._changes_sub is not None:
            try:
                await self._changes_sub.close()
            except (ContractError, OSError, RuntimeError) as error:
                LOG.debug("Closing platform.signals.changes handle failed: %s", error)
            self._changes_sub = None
        for binding in list(self._ref_bindings):
            binding._closed = True
            binding._feed = None
            binding.resolved_id = None
        self._ref_bindings.clear()
        feeds = list(self.feeds.values())
        self.feeds.clear()
        for feed in feeds:
            await feed.close()
        if self._closing_tasks:
            await asyncio.gather(*list(self._closing_tasks), return_exceptions=True)
            self._closing_tasks.clear()
