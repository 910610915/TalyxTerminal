"""One global, quote-driven watch engine. Panels only lease the minutes they display."""
import asyncio
import json
import logging
import math
import re
import time
from bisect import bisect_right
from functools import lru_cache

from talyx_sdk.i18n import t

from vocabulary.quality import minute_rows, quote_decision

from .monitor_delivery import Delivery
from .monitor_push import MonitorPush
from .monitor_rules import MINUTE, condition, description, midnight, needs_bars, session, validate
from .monitor_smart_service import SmartService
from .routing import LIVE
from .sources.tencent import parse_tencent_quotes, tencent_symbol

LOG = logging.getLogger(__name__)
KEY = "intraday-monitor.v1"
MAX_STOCKS = 100
SYMBOL = re.compile(r"(?:[036]\d{5}\.(?:SH|SZ)|[489]\d{5}\.BJ)$")


@lru_cache(maxsize=16000)
def initials(name):
    # GB2312's level-one ideographs are grouped in pinyin order.
    bounds = (1601, 1637, 1833, 2078, 2274, 2302, 2433, 2594, 2787, 3106, 3212,
              3472, 3635, 3722, 3730, 3858, 4027, 4086, 4390, 4558, 4684, 4925, 5249)
    result = ""
    for char in name.upper():
        data = char.encode("gb2312", "ignore")
        if len(data) == 2:
            pos = (data[0] - 160) * 100 + data[1] - 160
            if 1601 <= pos <= 5589:
                result += "ABCDEFGHJKLMNOPQRSTWXYZ"[bisect_right(bounds, pos) - 1]
        elif char.isascii() and char.isalnum():
            result += char
    return result


def now():
    return time.time_ns() // 1_000_000


class Monitor:
    def __init__(self, market):
        self.market = market
        self.store = market.workspace_store
        self.config = json.loads(self.store.get_meta(KEY) or '{"revision":0,"stocks":{}}')
        for stock in self.config["stocks"].values():
            stock.update(validate(stock))
        self.events = json.loads(self.store.get_meta(KEY + ".events") or "[]")
        self.layout = json.loads(self.store.get_meta(KEY + ".layout") or "null")
        self.quotes = {}
        self.captured = False
        self.bars = {}
        self.bar_at = {}
        self.retry = {}
        self.loading = set()
        self.visible = {}
        self.previous = {}
        self.levels = {}
        self.last_fire = {(e["symbol"], e["rule"]): e["time"] for e in reversed(self.events)}
        self.error = ""
        self.wake = asyncio.Event()
        self.worker = None
        self.slots = asyncio.Semaphore(3)
        self.smart = SmartService(self)
        self.delivery = Delivery(self)
        self.push = MonitorPush(self)

    def start(self):
        if self.config["stocks"] and (self.worker is None or self.worker.done()):
            self.worker = self.market.track_task(asyncio.create_task(self.run()))
        self.wake.set()

    def catalog(self):
        rows = self.market.identity.db().execute(
            "SELECT code,name FROM instruments WHERE market='CN' AND asset_class='equity' "
            "AND active=1 AND merged_into IS NULL ORDER BY code")
        return {code: name or code for code, name in rows if SYMBOL.fullmatch(code)}

    def lookup(self, query, exact=False):
        catalog = self.catalog()
        result, missing = {}, []
        for word in re.split(r"[\s,，、;；]+", query.strip().upper())[:MAX_STOCKS + 1]:
            if not word:
                continue
            word = re.sub(r"^(SH|SZ|BJ)(\d{6})$", r"\2.\1", word)
            matches = [s for s, name in catalog.items() if word in (s, s[:6], name.upper())]
            if not matches and word.isascii() and word.isalpha():
                matches = [s for s, name in catalog.items() if initials(name) == word]
            if not matches and not exact:
                matches = [s for s, name in catalog.items() if s.startswith(word) or word in name.upper()
                           or (word.isascii() and word.isalpha() and initials(name).startswith(word))][:12]
            if not matches or (exact and len(matches) != 1):
                missing.append(word)
            else:
                result.update({s: catalog[s] for s in matches})
        return {"matches": result, "missing": missing}

    def lists(self):
        result = []
        with self.store._lock:
            rows = self.store.db.execute("SELECT name, sections FROM watchlists ORDER BY rowid").fetchall()
        for name, sections in rows:
            symbols = list(dict.fromkeys(member["instrument"]["symbol"] for section in json.loads(sections)
                                        for member in section["members"] if member["instrument"].get("venueId") == "CN"
                                        and member["instrument"].get("assetClass") == "equity"))
            if symbols and {"name": name, "symbols": symbols} not in result:
                result.append({"name": name, "symbols": symbols})
        return {"lists": result}

    async def request(self, data):
        action = data.get("action", "read")
        if action == "pushSettings":
            return await self.push.settings()
        if action == "pushSave":
            return await self.push.save(data.get("config"))
        if action == "pushReceipts":
            return await self.push.receipts()
        if action == "smart":
            return self.smart.configure(data.get("mode"))
        if action == "search":
            if data.get("exact"):
                query = str(data.get("query", "")).strip()
                if len(query) > 3000 or len(re.split(r"[\s,，、;；]+", query)) > MAX_STOCKS:
                    return {"matches": {}, "missing": [], "error": "一次最多导入 100 只股票"}
                return await asyncio.to_thread(self.lookup, query, True)
            return await asyncio.to_thread(self.lookup, str(data.get("query", ""))[:150])
        if action == "lists":
            return await asyncio.to_thread(self.lists)
        if action == "read":
            return self.read(data.get("visible", []))
        if action == "layout":
            layout = data["layout"]
            def symbols(node, depth=0):
                if depth > 7:
                    raise ValueError("Invalid layout")
                if "tabs" in node and node["active"] in node["tabs"]:
                    return node["tabs"]
                if node["axis"] not in ("x", "y") or not .1 <= node["ratio"] <= .9:
                    raise ValueError("Invalid split")
                return symbols(node["first"], depth + 1) + symbols(node["second"], depth + 1)
            if sorted(symbols(layout)) == sorted(self.config["stocks"]):
                self.store.set_meta(KEY + ".layout", json.dumps(layout))
                self.layout = layout
            return {}
        matches = {}
        if action == "add":
            query = str(data.get("query", ""))
            if len(re.split(r"[\s,，、;；]+", query.strip())) > MAX_STOCKS:
                return {"error": "一次最多添加 100 只股票"}
            found = await asyncio.to_thread(self.lookup, query, True)
            if found["missing"] or not found["matches"]:
                return {"error": "未找到或存在重名，请核对代码：" + "、".join(found["missing"][:8])}
            matches = found["matches"]
        if data.get("revision") != self.config["revision"]:
            return {"error": "盯盘列表已更新，请重试"}
        stocks = dict(self.config["stocks"])
        targets = list(matches) if matches else data.get("symbols", [])
        if not targets or (not matches and not all(s in stocks for s in targets)):
            return {"error": "请先选中股票"}
        try:
            if action in ("save", "add"):
                settings = {s: validate(data["settings"], s) for s in targets}
        except (KeyError, ValueError, TypeError, OverflowError):
            return {"error": "请核对阈值和每只股票的基准价，避免重复条件"}
        for s in targets:
            if action == "add":
                stocks.setdefault(s, {"name": matches[s], "enabled": True, "startPending": True, **settings[s]})
            elif action == "remove":
                stocks.pop(s, None)
            elif action == "save":
                stocks[s] = {**stocks[s], **settings[s]}
                if data.get("resetStart") or ("startPrice" not in stocks[s] and
                                             any(r.get("basis") == "start" for r in stocks[s]["rules"])):
                    stocks[s].pop("startPrice", None)
                    stocks[s].pop("startTime", None)
                    stocks[s]["startPending"] = True
            elif action == "enable":
                stocks[s] = {**stocks[s], "enabled": bool(data["enabled"])}
            else:
                return {"error": "未知操作"}
        if len(stocks) > MAX_STOCKS:
            return {"error": "最多同时盯盘 100 只股票"}
        new = {"revision": self.config["revision"] + 1, "stocks": stocks}
        self.store.set_meta(KEY, json.dumps(new, ensure_ascii=False))
        for s in targets:
            if self.config["stocks"].get(s) != stocks.get(s):
                self.reset(s)
            if s not in stocks:
                for cache in (self.quotes, self.bars, self.bar_at, self.retry, self.visible):
                    cache.pop(s, None)
        self.config = new
        self.start()
        return {"config": new, "targets": targets}

    def read(self, visible):
        tick = now()
        stocks = self.config["stocks"]
        screen = {}
        for s in visible[:8]:
            if s in stocks:
                self.visible[s] = tick + 10_000
                if stocks[s]["enabled"] and s not in self.bars and s not in self.loading and tick >= self.retry.get(s, 0):
                    self.wake.set()
                screen[s] = list(self.bars.get(s, {}).values())
        response = {"pushEnabled": self.push.ready, "pushPending": self.push.cfg["enabled"] and not self.push.ready,
                "config": self.config, "layout": self.layout, "quotes": self.quotes.copy(), "smart": self.smart.read(),
                "events": sorted([*self.events, *self.smart.saved.get("events", [])],
                                 key=lambda e: (-e["time"], -e.get("level", 0)))[:100], "charts": screen,
                "error": self.error, "session": session(tick), "time": tick, "missing": list(self.retry)}

        try:
            if self.smart.notes:
                response["events"] = self.smart.notes.decorate(response["events"])
        except Exception:
            LOG.debug("Alert details unavailable", exc_info=True)
        return response

    def reset(self, s):
        self.previous.pop(s, None)
        self.levels.pop(s, None)

    def accept(self, s, quote, tick):
        stock = self.config["stocks"].get(s)
        if not stock or not stock["enabled"]:
            return
        if not quote_decision(quote.get("price"), quote.get("time"), tick).permits("price"):
            self.reset(s)
            return
        quote = dict(quote)
        for field in ("prevClose", "open", "high", "low", "limitUp"):
            value = quote.get(field)
            if value is not None and (not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0):
                quote[field] = None
        stamp = quote["time"]
        last = self.quotes.get(s)
        if last and last["time"] > stamp:
            return
        # Never capture a delayed quote while trading. Outside the session use the latest
        # published price and keep its timestamp visible when editing the reference.
        fresh = -3000 <= tick - stamp <= 30_000
        if stock.get("startPending") and (fresh or (stamp <= tick and session(tick) != "交易中")):
            stock.update(startPrice=quote["price"], startTime=stamp, startPending=False)
            self.captured = True
        quote = {**quote, "start": stock.get("startPrice")}
        self.quotes[s] = quote
        if midnight(self.bar_at.get(s, 0)) != midnight(stamp):
            self.bars.pop(s, None)
        prev = self.previous.get(s)
        if not fresh or (session(stamp - 1) != "交易中" and session(stamp) != "交易中"):
            self.reset(s)
            return
        self.previous[s] = quote
        if not prev or stamp - prev["time"] > 30_000:
            self.levels[s] = {}
            return
        if stamp <= prev["time"]:
            return
        levels = self.levels[s]
        for rule in stock["rules"]:
            label = description(rule)
            bars = self.bars.get(s, {})
            if needs_bars(rule):
                # The most recent minute may still be forming in an older snapshot.
                as_of = min(stamp, self.bar_at.get(s, 0))
                if bars and next(reversed(bars)) + MINUTE > as_of:
                    bars = {t: b for t, b in bars.items() if t + MINUTE <= as_of}
            hit = condition(rule, prev, quote, bars)
            active = levels.get(label)
            if hit is None:
                continue
            levels[label] = hit
            edge = rule["kind"] in ("crossUp", "crossDown", "unseal")
            # For level rules seed from the previous fresh sample, avoiding a burst on launch.
            if active is None and not edge:
                active = condition(rule, prev, prev, bars)
            if not hit or (not edge and active is not False):
                continue
            key = (s, label)
            elapsed = stamp - self.last_fire.get(key, 0)
            if elapsed <= 0 or elapsed < rule.get("cooldown", stock["cooldown"]) * MINUTE:
                continue
            event = {"time": stamp, "name": stock["name"], "symbol": s, "rule": label, "price": quote["price"]}
            self.events = [event, *self.events[:499]]
            self.store.set_meta(KEY + ".events", json.dumps(self.events, ensure_ascii=False))
            self.last_fire[key] = stamp
            self.delivery.manual(event, rule["kind"], stock["sound"], tick)
            self.push.manual(event, rule["kind"])

    async def notify(self, event, sound):
        try:
            await self.market.ctx.call("platform.notifications.toast", {
                "title": f'盯盘 · {event["name"]} {event["symbol"]}',
                "message": t("{rule} · Last price {price}", rule=event["rule"], price=f'{event["price"]:.2f}'),
                "silent": not sound})
        except Exception:
            LOG.warning("Monitor notification failed", exc_info=True)
            event["failed"] = True
            self.store.set_meta(KEY + ".events", json.dumps(self.events, ensure_ascii=False))

    async def fetch_minutes(self, s):
        try:
            async with self.slots:
                if not self.config["stocks"].get(s, {}).get("enabled") or not self.market.registry.enabled("tencent"):
                    return
                timestamp, columns = await self.market.registry.call(
                    "tencent", "chart_snapshot", {"venueId": "CN", "symbol": s}, "1m", priority=LIVE)
                if s not in self.config["stocks"]:
                    return
                ms = timestamp // 1_000_000
                if midnight(ms) != midnight(self.quotes.get(s, {}).get("time", ms)):
                    raise ValueError("Minute snapshot belongs to a different session")
                if ms < self.bar_at.get(s, 0) or ms > now() + 3000:
                    raise ValueError("Outdated or future snapshot")
                rows = ([int(t) // 1_000_000, *map(float, values)] for t, *values in
                        zip(*(columns[k] for k in ("time", "open", "high", "low", "close", "volume")), strict=True))
                bars = minute_rows(rows, ms)
                if any(midnight(t) != midnight(ms) for t in bars):
                    raise ValueError("Mixed sessions")
                self.bars[s] = bars
                self.bar_at[s] = ms
                self.retry.pop(s, None)
        except Exception:
            LOG.debug("Monitor minutes unavailable for %s", s, exc_info=True)
            self.retry[s] = now() + MINUTE
        finally:
            self.loading.discard(s)

    async def poll(self):
        tick = now()
        live = session(tick) == "交易中"
        stocks = self.config["stocks"]
        enabled = {s: cfg for s, cfg in stocks.items() if cfg["enabled"]}
        try:
            self.smart.tick(tick, enabled)
        except Exception:
            LOG.warning("Smart watch scheduling failed", exc_info=True)
        registry = self.market.registry
        if not registry.enabled("tencent"):
            self.error = "腾讯财经已停用，请在数据源中启用"
            self.previous.clear()
            return
        wanted = {s for s, cfg in enabled.items() if any(needs_bars(r) for r in cfg["rules"])}
        wanted.update(s for s, until in self.visible.items() if until > tick and s in enabled)
        for s in wanted:
            age = tick - self.bar_at.get(s, 0)
            refresh = live and age >= (15_000 if self.visible.get(s, 0) > tick else MINUTE)
            if s not in self.loading and tick >= self.retry.get(s, 0) and (
                    s not in self.bars or refresh or s in self.retry or
                    (not live and age > MINUTE and session(self.bar_at.get(s, 0)) == "交易中")):
                self.loading.add(s)
                self.market.track_task(asyncio.create_task(self.fetch_minutes(s)))
        self.error = ""
        if not enabled:
            return
        codes = {tencent_symbol({"venueId": "CN", "symbol": s}): s for s in enabled}
        source = registry.entry("tencent").source
        text = await source._fetch_text(source.quotes_url + ",".join(codes))
        parsed = parse_tencent_quotes(text)
        missing = 0
        tick = now()
        for code, s in codes.items():
            item = parsed.get(code)
            if self.config["stocks"].get(s) is not enabled[s]:
                continue
            if not item or not item.get("asOfNs") or not quote_decision(item.get("price"), item["asOfNs"] // 1_000_000, tick).permits("price"):
                missing += 1
                self.reset(s)
                continue
            quote = {k: item.get(k) for k in ("price", "open", "prevClose", "changePct", "high", "low", "limitUp", "volume")}
            self.accept(s, {**quote, "time": item["asOfNs"] // 1_000_000}, tick)
        # Commit all newly locked references in one write, even for a 100-stock batch.
        if self.captured:
            self.store.set_meta(KEY, json.dumps(self.config, ensure_ascii=False))
            self.captured = False
        if missing:
            self.error = f"{missing} 只暂无有效报价，自动重试"

    async def run(self):
        while self.config["stocks"]:
            self.wake.clear()
            try:
                await self.poll()
            except Exception:
                self.previous.clear()
                self.error = "腾讯财经连接失败，自动重试中"
                LOG.warning("Monitor poll failed", exc_info=True)
            tick = now()
            delay = 3 if session(tick) == "交易中" else min(60, 60 - tick % MINUTE / 1000 + .2)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=delay)
            except TimeoutError:
                pass
