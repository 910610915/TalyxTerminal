"""Optional closed-minute analysis. Independent of hand-configured quote rules."""

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone

from .monitor_rules import MINUTE, midnight, minutes
from .monitor_smart import GRID, Bar, Lane, packet, profile
from .sources.tencent import MINUTES_URL, _volume_multiplier

LOG = logging.getLogger(__name__)
CN = timezone(timedelta(hours=8))
KEY = "monitor.smart.v24"
SINA = "https://quotes.sina.cn/cn/api/openapi.php/CN_MarketDataService.getKLineData"
INDEX = {v: i for i, v in enumerate(GRID)}


def code_of(s):
    return s[-2:].lower() + s[:6]


def sina_days(data):
    days = {}
    for r in data["result"]["data"]:
        d, t = r["day"].split()
        if t[:5] not in INDEX:
            continue
        slot = INDEX[t[:5]]
        minutes_day = days.setdefault(d, {})
        if slot in minutes_day:
            raise ValueError("duplicate minute")
        minutes_day[slot] = Bar(float(r["close"]), int(r["volume"]))
    return days


def prefix(data, end):
    return tuple(data[i] for i in range(end + 1))


def baseline(days, d):
    prior = sorted(k for k in days if k < d)[-3:]
    if len(prior) != 3:
        raise ValueError("insufficient history")
    return profile([prefix(days[k], len(GRID) - 1) for k in prior])


def tencent_rows(payload, code, date, end):
    data = payload["data"][code]
    if data["qt"][code][2] != code[2:]:
        raise ValueError("wrong stock")
    items = [r for r in data["m1"] if r[0].startswith(date.replace("-", ""))][: end + 1]
    if [r[0] for r in items] != [
        date.replace("-", "") + t.replace(":", "") for t in GRID[: end + 1]
    ]:
        raise ValueError("stale or incomplete")
    return tuple(
        Bar(float(r[2]), round(float(r[5]) * _volume_multiplier(code))) for r in items
    )


class SmartService:
    def __init__(self, owner):
        self.owner = owner
        self.market = owner.market
        self.store = owner.store
        self.mode = self.store.get_meta(KEY) or "off"
        try:
            self.saved = json.loads(self.store.get_meta(KEY + ".state") or "{}")
            if (
                not isinstance(self.saved, dict)
                or not {"day", "last", "events", "spoken"} <= self.saved.keys()
            ):
                self.saved = {}
        except (ValueError, TypeError):
            self.saved = {}
        self.day = ""
        self.lanes = {}
        self.retry = {}
        self.pending = {}
        self.fail = {}
        self.status = "等待交易时段"
        self.generation = 0
        self.slots = asyncio.Semaphore(6)
        self.batch = {}
        self.flusher = None
        self.notes = None
        try:
            if getattr(self.market, "intelligence", None) is not None:
                from .intel_alerts import Explanations
                self.notes = Explanations(self.market)
        except Exception:
            LOG.debug("Alert details disabled", exc_info=True)

    def read(self):
        return dict(mode=self.mode, status=self.status)

    def configure(self, mode):
        if mode not in ("off", "direction", "important"):
            raise ValueError("invalid smart notification mode")
        self.store.set_meta(KEY, mode)
        if self.mode != mode and "off" in (self.mode, mode):
            self.reset()
            self.saved["last"] = {}
            self.saved["sources"] = {}
            self.store.set_meta(
                KEY + ".state", json.dumps(self.saved, ensure_ascii=False)
            )
        self.mode = mode
        if mode == "off":
            self.owner.delivery.release()
        self.owner.start()
        return self.read()

    def reset(self):
        self.generation += 1
        try:
            if self.notes:
                self.notes.stop()
        except Exception:
            LOG.debug("Alert context reset failed", exc_info=True)
        for task in self.pending.values():
            task.cancel()
        if self.flusher and not self.flusher.done():
            self.flusher.cancel()
        self.flusher = None
        self.pending.clear()
        self.batch.clear()
        self.fail.clear()
        self.retry.clear()
        self.lanes.clear()
        self.status = "等待交易时段"

    def tick(self, ms, enabled):
        if self.mode == "off":
            return
        day = midnight(ms)
        grid = minutes(day)
        if not grid or ms < grid[0] - 10 * MINUTE or ms > grid[-1] + MINUTE * 2:
            self.status = "等待交易时段"
            return
        if self.day != day:
            self.reset()
            self.day = day
            if self.saved.get("day") != day:
                self.saved = {
                    "day": day,
                    "last": {},
                    "spoken": -1,
                    "events": self.saved.get("events", []),
                }
        valid = {s for s in enabled if s.endswith((".SZ", ".SH"))}
        if valid and len(grid)>120 and (ms < grid[119] + 2 * MINUTE or ms >= grid[120] - MINUTE):
            try:
                context = getattr(getattr(self.market, "intelligence", None), "fuyao", None)
                if context is not None:
                    context.kick(valid)
            except Exception:
                LOG.debug("Optional market context unavailable", exc_info=True)
        for s in (set(self.lanes) | set(self.pending)) - valid:
            if s in self.pending:
                self.pending.pop(s).cancel()
            self.lanes.pop(s, None)
            self.retry.pop(s, None)
        i = sum(t + MINUTE + 2500 <= ms for t in grid[: len(GRID)]) - 1
        for s in sorted(valid):
            lane = self.lanes.get(s)
            if (
                (lane and lane.last >= i)
                or s in self.pending
                or ms < self.retry.get(s, 0)
            ):
                continue
            task = asyncio.create_task(self.step(s, i, day, self.generation))
            self.market.track_task(task)
            self.pending[s] = task
        try:
            if self.notes and valid:
                self.notes.schedule(ms, valid)
        except Exception:
            LOG.debug("No alert context refresh", exc_info=True)
        ready = sum(self.lanes[s].last >= i for s in valid if s in self.lanes)
        if i < 0:
            self.status = f"基线就绪 {ready}/{len(valid)}"
            return
        alternate = sum(x.name == "sina" for x in self.lanes.values())
        self.status = (
            f"分钟就绪 {ready}/{len(valid)}"
            + (f" · 新浪 {alternate}" if alternate else "")
            + (f" · 重试 {len(self.retry)}" if self.retry else "")
        )
        if not self.market.registry.enabled("sina") and ready < len(valid):
            self.status = "基线需启用新浪财经"

    async def sina(self, code, count):
        if not self.market.registry.enabled("sina"):
            raise ValueError("disabled")
        provider = self.market.registry.entry("sina").source
        data = await provider._paced_json(
            SINA, dict(symbol=code, scale=1, ma="no", datalen=count)
        )
        return sina_days(data)

    async def review(self, data):
        """On demand only. Reproduce a legacy event without touching live lanes or notifications."""
        event = next((e for e in self.saved.get("events", [])
                      if all(e.get(k) == data.get(k) for k in ("symbol", "time", "rule"))), None)
        if not event or event.get("evidence"):
            return {"error": "该记录不可复核"}
        try:
            return await asyncio.wait_for(self._review(event), 12)
        except Exception:
            LOG.debug("Legacy alert review unavailable", exc_info=True)
            return {"error": "原行情源不可用或历史分钟线不足，无法复核。"}

    async def _review(self, event):
        at = datetime.fromtimestamp(event["time"] / 1000, CN)
        i = INDEX[at.strftime("%H:%M")]
        date = at.date().isoformat()
        code = code_of(event["symbol"])
        _, label, source, *_ = event["rule"].split(" · ")
        days = await self.sina(code, 1400)
        if source.startswith("新浪"):
            name, rows = "sina", prefix(days[date], i)
        elif source == "腾讯" and self.market.registry.enabled("tencent"):
            payload = await self.market.egress.json(
                "tencent", MINUTES_URL, params={"param": f"{code},m1,,240"}, timeout=5,
            )
            name, rows = "tx", tencent_rows(payload, code, date, i)
        else:
            return {"error": "原行情源不可用，无法复核。"}

        def replay():
            lane = Lane(baseline(days, date))
            for hit in lane.consume(name, rows, i):
                if hit["i"] == i and hit["label"] == label and hit["price"] == event["price"]:
                    return {"evidence": lane.stream.base.evidence(hit)}
            return {"error": "历史分钟线与原记录的触发价或类型不符，保留原记录。"}

        return await asyncio.to_thread(replay)

    async def step(self, s, i, day, epoch):
        try:
            date = datetime.fromtimestamp(day / 1000, CN).date().isoformat()
            code = code_of(s)
            lane = self.lanes.get(s)
            prev = self.saved["last"].get(s, -1)
            if lane is None:
                days = await self.sina(code, 1400)
                normal = await asyncio.to_thread(baseline, days, date)
                lane = Lane(normal)
                if epoch != self.generation:
                    return
                self.lanes[s] = lane

            # A queued history request may span several closes under source pacing.
            def current_slot():
                now = time.time_ns() // 1_000_000
                return (
                    sum(t + MINUTE + 2500 <= now for t in minutes(day)[: len(GRID)]) - 1
                )

            i = max(i, current_slot())
            if i < 0:
                self.retry.pop(s, None)
                self.fail.pop(s, None)
                return
            tx = None
            other = None
            if self.market.registry.enabled("tencent"):
                try:
                    async with self.slots:
                        payload = await self.market.egress.json(
                            "tencent",
                            MINUTES_URL,
                            params={"param": f"{code},m1,,240"},
                            timeout=5,
                        )
                    i = max(i, current_slot())
                    tx = tencent_rows(payload, code, date, i)
                except Exception:
                    LOG.debug(
                        "Smart watch primary unavailable for %s", s, exc_info=True
                    )
            prior = self.saved.get("sources", {}).get(s)
            returning = (
                lane.name == "sina" and lane.probes >= 1 and lane.last_probe == i - 1
            )
            if (
                tx is None
                or (lane.name == "sina" and not returning)
                or (lane.last < 0 and prior == "sina")
            ):
                try:
                    latest = (await self.sina(code, 300))[date]
                    if tx is None:
                        i = max(i, current_slot())
                    other = prefix(latest, i)
                except Exception:
                    if tx is None:
                        raise
            if epoch != self.generation or not self.owner.config["stocks"].get(
                s, {}
            ).get("enabled"):
                return
            first = lane.last < 0
            if first and 0 <= prev <= i:
                old = other if prior == "sina" else tx
                if old is not None:
                    lane.consume(prior or "tx", old, prev)
                elif prior and prior != ("tx" if tx else "sina"):
                    # Never compare different feeds without overlapping prices.
                    anchor = self.saved.get("anchor", {}).get(s)
                    if anchor and abs((tx or other)[prev].close / anchor - 1) > 0.02:
                        raise ValueError("restart mismatch")
            try:
                result = lane.choose(tx, other, i)
            except ValueError:
                if not returning or other is not None:
                    raise
                # Reject a mis-scaled primary and stay on the standby feed.
                other = prefix((await self.sina(code, 300))[date], i)
                if epoch != self.generation:
                    return
                result = lane.choose(None, other, i)
            self.saved.setdefault("sources", {})[s] = lane.name
            self.saved.setdefault("anchor", {})[s] = lane.stream.base.rows[-1].close
            self.retry.pop(s, None)
            self.fail.pop(s, None)
            now = time.time_ns() // 1_000_000
            for e in result:
                j = e["i"]
                if j <= prev or (first and prev < 0 and j < i):
                    continue
                close = minutes(day)[j] + MINUTE
                late = j < i or now - close >= MINUTE
                try:
                    e["evidence"] = lane.stream.base.evidence(e)
                except Exception:
                    LOG.debug("Could not capture alert evidence", exc_info=True)
                self.batch.setdefault(j, []).append(
                    dict(e, code=s, time=close, late=late)
                )
                if (not late and self.notes and e["level"] and not e.get("repeat")
                    and (self.mode=="direction" or e["level"]==2)
                    and j>=5 and not 120<=j<125):
                    try:
                        self.notes.prime(close,s,self.owner.config["stocks"])
                    except Exception:
                        LOG.debug("Optional price preview unavailable",exc_info=True)
            self.saved["last"][s] = max(prev, i)
            if not self.flusher or self.flusher.done():
                self.flusher = asyncio.create_task(self.flush(epoch))
                self.market.track_task(self.flusher)
        except Exception:
            LOG.debug("Smart watch failed for %s", s, exc_info=True)
            n = self.fail.get(s, 0)
            self.fail[s] = n + 1
            self.retry[s] = time.time_ns() // 1_000_000 + 1000 * min(
                30, 3 * (2 ** min(n, 4))
            )
        finally:
            if self.pending.get(s) is asyncio.current_task():
                self.pending.pop(s, None)

    async def flush(self, epoch):
        await asyncio.sleep(1)
        for _ in range(36):
            if not self.pending:
                break
            await asyncio.sleep(0.25)
        if epoch != self.generation:
            return
        self.flusher = None
        batches, self.batch = self.batch, {}
        stocks = self.owner.config["stocks"]
        notifications = []
        delivered = []
        for j, records in sorted(batches.items()):
            items = [e for e in records if stocks.get(e["code"], {}).get("enabled")]
            for e in items:
                symbol = e["code"]
                level = ("记录", "方向", "重要")[e["level"]]
                tag = " · 补记" if e["late"] else ""
                src = "新浪" if e["source"] == "sina" else "腾讯"
                if e.get("backup"):
                    src += "备源"
                label = f"{level} · {e['label']} · {src}{tag}"
                self.saved["events"].append(
                    dict(
                        time=e["time"],
                        name=stocks[symbol]["name"],
                        symbol=symbol,
                        price=e["price"],
                        rule=label,
                        level=e["level"],
                        evidence=e.get("evidence"),
                    )
                )
                delivered.append(self.saved["events"][-1])
            p = packet(
                [
                    e
                    for e in items
                    if not e["late"]
                    and time.time_ns() // 1_000_000 - e["time"] < MINUTE
                ]
            )
            if (
                not p
                or j <= self.saved["spoken"]
                or (self.mode == "important" and not p["important"])
            ):
                continue
            self.saved["spoken"] = j
            notifications.append((j, p))
        self.saved["events"] = sorted(
            self.saved["events"], key=lambda e: (e["time"], e["level"]), reverse=True
        )[:500]
        self.store.set_meta(KEY + ".state", json.dumps(self.saved, ensure_ascii=False))
        updates=[]
        for j, p in notifications:
            if epoch != self.generation:
                return
            alert = p["items"]
            self.owner.push.smart(alert)
            title = f"盯盘 · {GRID[j]} · 重要 {p['important']} 条 · 方向 {len(alert) - p['important']} 条"
            text = "，".join(
                stocks[e["code"]]["name"]
                + " "
                + e["label"]
                + ("（新浪备源）" if e.get("backup") else "")
                for e in alert[:3]
            )
            if len(alert) > 3:
                text += " 等，详见提醒记录"
            sound = any(stocks[e["code"]]["sound"] and e["level"] == 2 for e in alert)
            try:
                summary={}
                t=alert[0]["time"]
                codes=list(dict.fromkeys(e["code"] for e in alert))[:3]
                mode=self.mode
                if self.notes:
                    try:
                        summary=self.notes.highlights(t,codes,self.lanes,stocks,True)
                        lines=self.compare_lines(summary,{},stocks)
                        if lines:
                            text+="\n"+lines
                    except Exception:
                        summary={}
                        LOG.debug("No immediate comparison",exc_info=True)
                await self.owner.delivery.smart(alert, title, text, sound)
                if self.notes and any(len(summary.get(c,(None,{}))[1])<2 for c in codes):
                    updates.append((j,t,codes,mode,summary))
            except Exception:
                LOG.warning("Smart watch toast failed", exc_info=True)
        if delivered and epoch == self.generation and self.notes:
            try:
                jobs=self.notes.offer(delivered, self.lanes, stocks)
                for j,t,codes,mode,summary in updates:
                    if jobs.get(t):
                        more=self.follow_up(epoch,j,t,codes,mode,summary,jobs[t])
                        self.market.track_task(asyncio.create_task(more))
            except Exception:
                LOG.debug("Skipped optional alert details", exc_info=True)

    @staticmethod
    def compare_lines(summary,previous,stocks):
        lines=[]
        for code,(change,fields) in summary.items():
            sent=previous.get(code,(None,{}))[1]
            extra=[v for k,v in fields.items() if k not in sent]
            if extra:
                lines.append(f'{stocks[code]["name"]} 近5分钟 {change} · '+" · ".join(extra))
        return "\n".join(lines)

    async def follow_up(self,epoch,j,t,codes,mode,summary,job):
        # Never hold up an alert, cancel its analysis, or replay old comparisons.
        try:
            await asyncio.wait({job},timeout=8)
            if (epoch!=self.generation or self.mode!=mode or self.mode=="off"
                or not 0<=time.time_ns()//1_000_000-t<MINUTE):
                return
            stocks=self.owner.config["stocks"]
            current=self.notes.highlights(t,codes,self.lanes,stocks,False)
            lines=self.compare_lines(current,summary,stocks)
            if lines:
                await self.market.ctx.call("platform.notifications.toast",
                    dict(title=f"盯盘 · {GRID[j]} · 异动对比",message=lines,silent=True))
        except Exception:
            LOG.debug("Skipped optional comparison notice",exc_info=True)
