"""Optional same-minute price comparisons. This module never subscribes a stock or sends a toast."""
import asyncio
import hashlib
import math
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from .sources.tencent import MINUTES_URL

INDEX = "sh000300"
CN = timezone(timedelta(hours=8))


def five(payload, ticker, t):
    """Use only a complete six-close window ending at the alert, never a current quote."""
    end = datetime.fromtimestamp(t/1000,CN)
    hm = end.strftime("%H:%M")
    if t % 60000 or not ("09:36"<=hm<="11:30" or "13:06"<=hm<="14:57"):
        return None
    data = payload["data"][ticker]
    quote = data["qt"][ticker]
    if quote[2]!=ticker[2:] or not str(quote[30]).startswith(end.strftime("%Y%m%d")):
        return None
    stamps = [(end-timedelta(minutes=i)).strftime("%Y%m%d%H%M") for i in range(5,-1,-1)]
    prices = {}
    for row in data["m1"]:
        if row[0] not in stamps:
            continue
        price = float(row[2])
        if row[0] in prices or price<=0 or not math.isfinite(price):
            return None
        prices[row[0]]=price
    if list(prices)!=stamps:
        return None
    change=100*(prices[stamps[-1]]/prices[stamps[0]]-1)
    return change if math.isfinite(change) else None


def basket(table, held, required):
    # Stable and independent of price performance. Exclude all watched names.
    groups=defaultdict(list)
    for code,industry in table.items():
        if (industry in required and code not in held and
            re.fullmatch(r"(?:60|68)\d{4}\.SH|(?:00|30)\d{4}\.SZ",code)):
            groups[industry].append(code)
    return {ind:sorted(codes,key=lambda c:hashlib.sha256(c.encode()).digest())[:5]
            for ind,codes in groups.items()}


class References:
    def __init__(self,market):
        self.market=market
        self.jobs={}
        self.samples={}
        self.slots=asyncio.Semaphore(2)
        self.early={}
        self.minute=None
        self.industry=None
        self.extra=()

    def prime(self,t,held,industry,table):
        # One index and at most one peer basket during the existing packet window.
        if self.minute==t or not 0<=time.time_ns()//1_000_000-t<60000:
            return
        self.minute=t
        self.industry=industry
        self.extra=()
        self.early={}
        def start(ticker):
            task=asyncio.create_task(self.fetch(ticker,t))
            self.early[ticker]=task
            self.market.track_task(task)
        start(INDEX)
        if industry:
            async def more():
                group=await asyncio.to_thread(basket,table,held,{industry})
                if self.minute!=t:
                    return
                self.extra=tuple(group.get(industry,()))
                for c in self.extra:
                    start(c[-2:].lower()+c[:6])
            self.market.track_task(asyncio.create_task(more()))

    def preview(self,t,c,industry):
        if self.minute!=t:
            return {}
        def read(key):
            task=self.early.get(key)
            return task.result() if task and task.done() and not task.cancelled() else None
        ref=dict(index=read(INDEX))
        if industry and industry==self.industry:
            rows={s:read(s[-2:].lower()+s[:6]) for s in self.extra}
            if all(self.early[s[-2:].lower()+s[:6]].done() for s in self.extra):
                ref["peers"]={s:x for s,x in rows.items() if x is not None}
        return ref

    def stop(self):
        for task in self.jobs.values():
            task.cancel()
        self.jobs.clear()
        self.minute=None
        for task in self.early.values():
            task.cancel()
        self.early.clear()

    def submit(self,t,codes,changes,sectors,held,table):
        # No catch-up network storm on restart. Exact historical minutes only.
        age=time.time_ns()//1_000_000-t
        codes=[s for s in dict.fromkeys(codes) if s in changes]
        if not codes or not 0<=age<60000 or len(self.jobs)>=3:
            return
        token=object()
        task=asyncio.create_task(self.run(t,codes,changes,sectors,held,table))
        self.jobs[token]=task
        task.add_done_callback(lambda _: self.jobs.pop(token,None))
        self.market.track_task(task)
        return task

    async def load(self,ticker,t):
        if self.minute==t and ticker in self.early:
            return await asyncio.shield(self.early[ticker])
        return await self.fetch(ticker,t)

    async def fetch(self,ticker,t):
        try:
            async with self.slots:
                if not self.market.registry.enabled("tencent"):
                    return None
                payload=await asyncio.wait_for(self.market.egress.json("tencent",MINUTES_URL,
                    params={"param":ticker+",m1,,240"},timeout=4),5)
                return five(payload,ticker,t)
        except Exception:
            return None

    async def run(self,t,codes,changes,sectors,held,table):
        wanted=defaultdict(list)
        for c in codes:
            ind=sectors.get(c)
            if ind and sum(1 for k in changes if k!=c and sectors.get(k)==ind)<3:
                wanted[ind].append(c)
        groups=await asyncio.to_thread(basket,table,held,wanted) if wanted else {}
        async def index():
            value=await self.load(INDEX,t)
            if value is not None:
                for c in codes:
                    self.save((c,t),index=value)
        async def peers():
            for ind,stocks in wanted.items():
                if not groups.get(ind):
                    continue
                sample=groups[ind]
                values=await asyncio.gather(*(self.load(s[-2:].lower()+s[:6],t) for s in sample))
                extra={c:v for c,v in zip(sample,values) if v is not None}
                if not extra:
                    continue
                for c in stocks:
                    local={k:v for k,v in changes.items() if k!=c and sectors.get(k)==ind}
                    self.save((c,t),industry=ind,peers={**local,**extra},extra=tuple(extra))
        try:
            await asyncio.wait_for(asyncio.gather(index(),peers()),25)
        except TimeoutError:
            pass

    def save(self,key,**fields):
        if key not in self.samples and len(self.samples)>=500:
            self.samples.pop(next(iter(self.samples)))
        self.samples.setdefault(key,{}).update(fields)
