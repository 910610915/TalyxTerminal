"""A single stock, without changing subscriptions, alert state or visible chart leases."""

import asyncio
import math
from datetime import datetime

from .monitor import now, parse_tencent_quotes, quote_decision, tencent_symbol
from .monitor_smart_service import CN, GRID, code_of


def strongest(days, day, clock):
    # The first five observations of each session cannot use a prior session close.
    bars = days[day]
    end = max(i for i, t in enumerate(GRID) if t <= clock)
    if any(i not in bars for i in range(end + 1)):
        raise ValueError("incomplete day")
    change, i = max(
        (
            ((bars[j].close / bars[j - 5].close - 1) * 100, j)
            for j in range(5, end + 1)
            if not 120 <= j < 125
        ),
        key=lambda x: abs(x[0]),
    )
    ids = range(i - 4, i + 1)
    reference = [d for d in sorted(days) if d < day and all(k in days[d] for k in ids)][-3:]
    return dict(
        start=GRID[i - 5],
        end=GRID[i],
        prices=[bars[i - 5].close, bars[i].close],
        percent=round(change, 4),
        shares=sum(bars[k].volume for k in ids),
        referenceDays=reference,
        referenceShares=[sum(days[d][k].volume for k in ids) for d in reference],
    )


async def snapshot(w, s, minutes):
    registry = w.market.registry
    stock = w.config["stocks"].get(s, {})
    quote = w.quotes.get(s) or {}
    t = now()
    gaps = []
    if not registry.enabled("tencent"):
        quote = {}
    elif not quote or not 0 <= t - quote.get("time", 0) <= 15000:
        try:
            provider = registry.entry("tencent").source
            key = tencent_symbol({"venueId": "CN", "symbol": s})
            raw = await asyncio.wait_for(provider._fetch_text(provider.quotes_url + key), 7)
            found = parse_tencent_quotes(raw)[key]
            quote = dict(
                name=found.get("name"),
                price=found["price"],
                prevClose=found["prevClose"],
                time=found["asOfNs"] // 1000000,
            )
        except Exception:
            quote = {}
    stamp = quote.get("time")
    if not stamp or not quote_decision(quote.get("price"), stamp, now()).permits("price"):
        quote = {}
        stamp = None
        gaps.append("quote_unavailable")
    prev = quote.get("prevClose")
    if not isinstance(prev, (int, float)) or not math.isfinite(prev) or prev <= 0:
        prev = None
    window = None
    if minutes and stamp:
        at = datetime.fromtimestamp(stamp / 1000, CN)
        try:
            days = await asyncio.wait_for(w.smart.sina(code_of(s), 1400), 9)
            window = strongest(days, at.date().isoformat(), at.strftime("%H:%M"))
        except Exception:
            gaps.append("minute_window_unavailable")
    alerts = sorted(
        {
            e["time"]
            for e in [*w.events, *w.smart.saved.get("events", [])]
            if e.get("symbol") == s
            and isinstance(e.get("time"), int)
            and stamp
            and e["time"] <= stamp
        },
        reverse=True,
    )[:10]
    return dict(
        symbol=s,
        name=stock.get("name") or quote.get("name"),
        tracked=bool(stock.get("enabled")),
        asOf=stamp,
        price=quote.get("price"),
        prevClose=prev,
        source="腾讯财经" + (" / 新浪分钟" if window else ""),
        alertTimes=alerts,
        window=window,
        gaps=gaps,
    )
