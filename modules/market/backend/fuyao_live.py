"""Demand-driven, shared Fuyao snapshots. Never put an HTTP await in the alert path."""

import asyncio
import logging
import time

from . import fuyao_cache
from .fuyao import LABEL, Context, stamp

LOG = logging.getLogger(__name__)
SECRET = "source:fuyao:apiKey"
BASE = "https://fuyao.aicubes.cn/api/"
SPECIAL = "a-share/special-data/"
INDEX = "a-share-index/"
# The desktop transport returned 710 IDs in one request. Split smaller on URL errors.
BATCH = 710
FULL_MS = 240000
FAST_MS = 60000
DAILY = 86400000


def clock():
    return time.time_ns() // 1_000_000


def schedule(t):
    hm = stamp(t).strftime("%H:%M")
    return "09:15" <= hm <= "11:31" or "13:00" <= hm <= "15:02"


def due_at(t, interval):
    if interval >= DAILY or schedule(t):
        return t + interval
    result = t + max(interval, 900000)
    for h, m in [(9, 15), (13, 0)]:
        boundary = int(
            stamp(t).replace(hour=h, minute=m, second=0, microsecond=0).timestamp() * 1000
        )
        if t < boundary:
            result = min(result, boundary)
    return result


class Live(Context):
    def __init__(self, market):
        super().__init__()
        self.market = market
        self.path = market.root / "fuyao-boards.sqlite" if getattr(market, "root", None) else None
        self.task = self.loader = None
        self.day = self.enabled = None
        self.next_check = self.blocked = self.next_request = 0
        self.due = {}
        self.failed = set()
        self.index_ids = ()
        self.gate = asyncio.Semaphore(3)
        self.pace = asyncio.Lock()
        self.interest = {}
        self.batch = BATCH
        self.backoff = 0
        self.errors_in_row = 0
        self.wakeup = None
        self.until = 0

    def kick(self, symbols=(), *, periodic=False):
        now = clock()
        if not periodic:
            self.until = now + 85000
        self.interest = {s: t for s, t in self.interest.items() if t > now}
        self.interest.update({s: now + 100000 for s in symbols})
        if self.task and not self.task.done():
            return self.task
        if now < max(self.next_check, self.blocked):
            return None
        self.next_check = now + 10000
        self.task = self.market.track_task(asyncio.create_task(self.refresh()))
        return self.task

    async def ready(self, task):
        now = clock()
        if task and self.enabled is not False and not all(self.get(k, now) for k in LABEL):
            await asyncio.wait({task}, timeout=4.5)
            # Windows can resume the event loop late during cold module startup.
            # A cached member list can be usable just before the first HTTP response.
            if not task.done() and not self.get("indices", clock()) and self.index_ids:
                await asyncio.wait({task}, timeout=2.2)

    def close(self):
        self.until = 0
        if self.wakeup:
            self.wakeup.cancel()
            self.wakeup = None

    def coverage(self):
        n = len(self.index_ids)
        have = sum(bool(self.history.get("m" + s[:6])) for s in self.index_ids)
        return have, n

    def priority(self, t):
        ids = set()
        for s, until in self.interest.items():
            if until > t:
                ids.update(self.by_stock.get(s, ()))
        catalog = {
            v[0]: code
            for cat in ("industry", "cn_concept")
            for code, v in (self.get(cat, t) or (None, None, {}))[2].items()
        }
        reasons = self.get("reasons", t)
        if reasons:
            for _, line in reasons[2].values():
                parts = line.split(" · ", 2)
                if len(parts) > 1:
                    ids.update(catalog[w] for w in parts[1].split("、") if w in catalog)
        quotes = self.get("indices", t)
        if quotes:
            ids.update(sorted(quotes[2], key=lambda code: -abs(quotes[2][code][2]))[:20])
        return ids.intersection(self.index_ids)

    def pause(self, delay):
        self.blocked = max(self.blocked, clock() + delay)
        self.failed.add("service")

    async def request(self, key, path, params):
        async with self.gate:
            async with self.pace:
                await asyncio.sleep(max(0, self.next_request - time.monotonic()))
                if clock() < self.blocked or self.day != stamp(clock()).date():
                    raise RuntimeError("paused")
                self.next_request = time.monotonic() + 0.26
            try:
                payload = await self.market.egress.json(
                    "fuyao",
                    BASE + path,
                    params=params,
                    headers={"X-api-key": key},
                    allow_redirects=False,
                    timeout=6,
                    max_bytes=4000000,
                )
                code = payload.get("code")
                if code in (2001, 2002, 2003):
                    self.pause(900000)
                if code == 4001:
                    self.limit()
                if code != 0:
                    raise ValueError("provider error")
                self.errors_in_row = 0
                return payload["data"]
            except Exception as exc:
                if (
                    getattr(exc, "code", None) == "rate_limited"
                    or (getattr(exc, "details", None) or {}).get("status") == 429
                ):
                    self.limit()
                self.errors_in_row += 1
                if self.errors_in_row >= 5:
                    self.pause(120000)
                raise

    def limit(self):
        self.backoff = min(self.backoff + 1, 5)
        self.pause(60000 * 2 ** (self.backoff - 1))

    def fail(self, k, exc):
        if k not in self.failed:
            LOG.warning("Fuyao %s unavailable (%s)", k, type(exc).__name__)
        self.failed.add(k)
        self.due[k] = clock() + (90000 if schedule(clock()) else 600000)

    async def get_one(self, key, k, path, params, ms):
        if self.due.get(k, 0) > clock() or self.blocked > clock():
            return
        try:
            data = await self.request(key, path, params)
            now = clock()
            if ms == DAILY and not data["item"]:
                raise ValueError("empty catalog or membership")
            self.add(k, data, now)
            del self.history[k][:-16]
            self.failed.discard(k)
            self.due[k] = (
                due_at(now, ms)
                if ms == DAILY or schedule(now)
                else min(
                    due_at(now, ms), now + (300000 if k in ("hot", "hour", "surge") else 900000)
                )
            )
            if ms == DAILY:
                return k, now, data
        except Exception as exc:
            self.fail(k, exc)

    async def members(self, key, day):
        # One small queue, shared pacing with quotes. Checkpoint as results arrive.
        keys = iter(
            s
            for s in self.index_ids
            if "m" + s[:6] not in self.history and self.due.get("m" + s[:6], 0) <= clock()
        )

        async def worker():
            saved = []
            try:
                for code in keys:
                    if self.day != day or stamp(clock()).date() != day or clock() < self.blocked:
                        break
                    result = await self.get_one(
                        key,
                        "m" + code[:6],
                        INDEX + "constituents/ths-stock-list",
                        {"thscode": code},
                        DAILY,
                    )
                    if result:
                        saved.append(result)
                    if len(saved) >= 12:
                        await asyncio.to_thread(fuyao_cache.store, self.path, saved)
                        saved = []
            finally:
                if saved:
                    await asyncio.to_thread(fuyao_cache.store, self.path, saved)

        await asyncio.gather(worker(), worker())

    async def quotes(self, key, ids, full):
        name = "indices" if full else "fast"
        try:
            parts = []
            offset = 0
            while offset < len(ids):
                batch = ids[offset : offset + self.batch]
                try:
                    data = await self.request(
                        key, INDEX + "prices/snapshot", {"thscodes": ",".join(batch)}
                    )
                except Exception as exc:
                    status = (getattr(exc, "details", None) or {}).get("status")
                    if status in (400, 414) and len(batch) > 100 and not self.blocked > clock():
                        self.batch = len(batch) // 2
                        continue
                    raise
                if len(data["item"]) != len(batch) or {r["thscode"] for r in data["item"]} != set(
                    batch
                ):
                    raise ValueError("incomplete board quote batch")
                parts.append(data)
                offset += len(batch)
            now = clock()
            if full:
                self.add(
                    "indices",
                    dict(
                        timestamp=min(p["timestamp"] for p in parts),
                        item=[x for p in parts for x in p["item"]],
                    ),
                    now,
                )
                del self.history["indices"][:-16]
                self.due["indices"] = due_at(now, FULL_MS)
                self.failed.discard("indices")
            for part in parts:
                self.add_fast(part, now)
            self.failed.discard("fast")
            self.due["fast"] = due_at(now, FAST_MS)
        except Exception as exc:
            self.fail(name, exc)

    def wake(self):
        self.wakeup = None
        if clock() < self.until:
            self.kick(periodic=True)

    async def refresh(self):
        try:
            start = clock()
            day = stamp(start).date()
            if self.day == day and self.due and min(self.due.values()) > start:
                return
            key = await self.market.secret_get(SECRET)
            self.enabled = bool(key)
            if not key:
                self.next_check = start + 300000
                return
            if day != self.day:
                if self.loader and not self.loader.done():
                    self.loader.cancel()
                    await asyncio.gather(self.loader, return_exceptions=True)
                cached = await asyncio.to_thread(fuyao_cache.restore, self.path, start)
                self.history, self.by_stock = cached.history, cached.by_stock
                self.fast.clear()
                self.index_ids = ()
                self.due = {k: start + DAILY for k in self.history}
                self.failed.clear()
                self.day = day
                self.backoff = 0
            self.failed.discard("service")
            day_ms = int(
                stamp(start).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
            )

            async def boards():
                missing = [k for k in ("industry", "cn_concept") if not self.history.get(k)]
                if missing:
                    catalog = await asyncio.gather(
                        *(
                            self.get_one(
                                key, k, INDEX + "catalog/ths-index-list", {"tag": k}, DAILY
                            )
                            for k in missing
                        )
                    )
                    new = [r for r in catalog if r]
                    if new:
                        await asyncio.to_thread(fuyao_cache.store, self.path, new)
                ids = tuple(
                    sorted(
                        {
                            code
                            for k in ("industry", "cn_concept")
                            if (block := self.get(k, clock()))
                            for code in block[2]
                        }
                    )
                )
                if not ids:
                    return
                if ids != self.index_ids:
                    self.index_ids = ids
                    self.due.pop("indices", None)
                now = clock()
                if now >= self.due.get("indices", 0):
                    await self.quotes(key, ids, True)
                elif schedule(now) and now >= self.due.get("fast", 0):
                    priority = self.priority(now)
                    if priority:
                        await self.quotes(key, sorted(priority), False)
                if (
                    (not self.loader or self.loader.done())
                    and self.coverage()[0] < len(ids)
                    and clock() >= self.blocked
                ):
                    self.loader = self.market.track_task(
                        asyncio.create_task(self.members(key, day))
                    )

            await asyncio.gather(
                boards(),
                self.get_one(
                    key, "hour", SPECIAL + "hot-stock-list", dict(period="hour", limit=100), 150000
                ),
                self.get_one(
                    key, "hot", SPECIAL + "hot-stock-list", dict(period="day", limit=100), 300000
                ),
                self.get_one(
                    key, "surge", SPECIAL + "skyrocket-list", dict(period="hour", limit=100), 180000
                ),
                self.get_one(
                    key,
                    "up",
                    SPECIAL + "limit-up-pool",
                    dict(page=1, size=200, date_ms=day_ms),
                    60000,
                ),
                self.get_one(
                    key,
                    "burst",
                    SPECIAL + "limit-break-pool",
                    dict(page=1, size=200, date_ms=day_ms),
                    60000,
                ),
                self.get_one(key, "reasons", SPECIAL + "anomaly-analysis-list", {}, 120000),
            )
            if not self.failed:
                self.backoff = 0
        except Exception as exc:
            LOG.warning("Fuyao refresh unavailable (%s)", type(exc).__name__)
            self.next_check = clock() + 120000
        finally:
            if self.enabled and schedule(clock()) and self.until > clock() and self.wakeup is None:
                delay = max(10, (min(self.due.values(), default=clock() + 60000) - clock()) / 1000)
                if clock() + delay * 1000 < self.until:
                    self.wakeup = asyncio.get_running_loop().call_later(delay, self.wake)
