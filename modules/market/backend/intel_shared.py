"""One coordinator per host. Consumers share a refresh, but never trigger one for a past view."""

import asyncio
from dataclasses import dataclass

from .intel_hub import Record, clock, symbol


@dataclass(frozen=True)
class Page:
    records: list[Record]
    origin: list
    partial: str = ""


class Shared:
    def __init__(self, hub, now=clock, limit=4):
        self.hub = hub
        self.now = now
        self.pending = {}
        self.gate = asyncio.Semaphore(limit)

    def _state(self, c, k, ttl):
        with self.hub.view(self.now()) as v:
            return v.status(c, k, ttl)

    async def refresh(self, c, feed, fetch, *, ttl=60000, retry=30000):
        c = symbol(c)
        key = (c, feed)
        job = self.pending.get(key)
        if job is None:
            job = asyncio.create_task(self._refresh(c, feed, fetch, ttl, retry))
            self.pending[key] = job

            def finished(task):
                if self.pending.get(key) is task:
                    self.pending.pop(key, None)
                if not task.cancelled():
                    task.exception()

            job.add_done_callback(finished)
        return await asyncio.shield(job)

    async def _refresh(self, c, k, fetch, ttl, retry):
        async with self.gate:
            state = await asyncio.to_thread(self._state, c, k, ttl)
            cooldown = retry if state["status"] in ("error", "empty") else ttl
            if self.now() - state.get("observed", 0) < cooldown:
                return state
            try:
                page = await asyncio.wait_for(fetch(c, k), timeout=12)
                if not isinstance(page, Page):
                    raise ValueError("invalid page")
                await asyncio.to_thread(
                    self.hub.ingest,
                    c,
                    k,
                    self.now(),
                    page.origin,
                    page.records,
                    partial=page.partial,
                )
            except Exception as e:
                import logging
                logging.getLogger(__name__).info("Refresh unavailable %s %s (%s)", c, k, type(e).__name__)
                await asyncio.to_thread(
                    self.hub.ingest,
                    c,
                    k,
                    self.now(),
                    [dict(feed=k, attempt=True)],
                    [],
                    issue=type(e).__name__,
                )
            return await asyncio.to_thread(self._state, c, k, ttl)

    def read(self, subjects, *, asof=None, lookback=86400000):
        # A consistent transaction across the entire portfolio. Historical calls never perform I/O to sources.
        cut = self.now() if asof is None else asof
        if cut > self.now():
            raise ValueError("future cutoff")
        with self.hub.view(cut) as view:
            return {
                c: view.context(c, lookback)
                for c in dict.fromkeys(map(symbol, subjects))
            }
