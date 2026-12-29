"""Market keeps no bar before 1970: vocabulary times are non-negative nanoseconds.

Fetching S&P 500 members' whole daily history from Yahoo stored IBM, Boeing and others from
1962; their listedFrom became negative, every record failed to load and the panel stopped updating.
"""

from __future__ import annotations

import asyncio

import numpy as np

from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS
from modules.market.backend.sources.base import History, Source, coverage, row
from tests.fixtures.market.replay import ReplayEgress
from vocabulary.instruments import MarketInstrument, ohlcv_series


class OldListing(Source):
    """A daily source whose answer starts in 1969, whatever start is asked."""

    id = "old"
    descriptor = {"name": "Old", "sourceIds": ["old"], "kinds": ["bars"], "assetClasses": ["equity"],
                  "credentials": "none", "paid": False, "supports": ["history"]}
    asked: list[int] = []

    async def describe(self, source_id):
        return coverage([row({"markets": ["US"]}, "bars", [("1d", "1962-01-02", 10000)])], concurrency=1, rpm=None)

    async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
        OldListing.asked.append(start)
        times = np.arange(-3 * DAY_NS, 5 * DAY_NS, DAY_NS, dtype=np.int64) + 5 * 3600 * 10**9
        ones = np.ones(len(times))
        return History({"time": times, "close_time": times + 16 * 3600 * 10**9, "open": ones, "high": ones,
                        "low": ones, "close": ones, "volume": ones})


def test_nothing_before_1970_is_asked_for_kept_or_dated(tmp_path):
    async def scenario():
        market = Market(None, tmp_path, egress=ReplayEgress(), sources=[])
        market.registry.add(OldListing(market))
        await market.start(load_catalogs=False)
        try:
            record = {"instrumentId": "vi2_" + "1" * 32, "identityVersion": 2, "venueId": "US", "symbol": "IBMQ",
                      "displaySymbol": "IBMQ", "marketType": "spot", "assetClass": "equity", "calendarId": "XNYS",
                      "adjustmentEligible": False}
            record = (await market.public.get({"records": [record]}))["items"][0]["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(record), "1d").to_dict()
            page = await market.data.read({"instrument": record, "series": series, "fill": "await",
                                           "start": "0", "end": str(6 * DAY_NS)})
            times = [int(value) for value in page["columns"]["time"]]
            assert times and min(times) >= 0
            assert min(OldListing.asked) >= 0
            stored = market.identity.record(record["instrumentId"])
            MarketInstrument.from_wire(stored)          # a record that loads: listedFrom is not negative
            assert int(stored["listedFrom"]) == times[0]
        finally:
            await market.close()

    asyncio.run(scenario())


class FirstTradeDateSource(Source):
    """Daily source whose response includes an authoritative meta.firstTradeDate (like Yahoo)."""

    id = "ftd"
    descriptor = {"name": "FirstTradeDate", "sourceIds": ["ftd"], "kinds": ["bars"], "assetClasses": ["equity"],
                  "credentials": "none", "paid": False, "supports": ["history"]}

    def __init__(self, market, first_trade_ns: int):
        super().__init__(market)
        self.first_trade_ns = first_trade_ns

    async def describe(self, source_id):
        return coverage([row({"markets": ["US"]}, "bars", [("1d", "1970-01-01", 10000)])], concurrency=1, rpm=None)

    async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
        times = np.arange(start, end, DAY_NS, dtype=np.int64)
        ones = np.ones(len(times), dtype=np.float64)
        hist = History({"time": times, "close_time": times + 6 * 3600 * 10**9, "open": ones, "high": ones,
                        "low": ones, "close": ones, "volume": ones})
        hist.extra["firstTradeDate"] = max(0, self.first_trade_ns)
        return hist


def test_short_window_fetch_uses_source_first_trade_date_for_listed_from_while_preserving_code_start(tmp_path):
    async def scenario():
        t0 = 1_750_000_000 * 10**9
        ipo_1980 = 345_479_400 * 10**9  # 1980-12-12 (AAPL)

        # 1. Established stock fetched on a short recent slice uses source firstTradeDate for listedFrom
        #    while anchoring codes.start to the observed first bar.
        m1 = Market(None, tmp_path / "m1", egress=ReplayEgress(), sources=[])
        m1.registry.add(FirstTradeDateSource(m1, first_trade_ns=ipo_1980))
        await m1.start(load_catalogs=False)
        try:
            rec = {"instrumentId": "vi2_" + "2" * 32, "identityVersion": 2, "venueId": "US", "symbol": "AAPL",
                   "displaySymbol": "AAPL", "marketType": "spot", "assetClass": "equity", "calendarId": "XNYS",
                   "adjustmentEligible": False}
            rec = (await m1.public.get({"records": [rec]}))["items"][0]["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1d").to_dict()
            await m1.data.read({"instrument": rec, "series": series, "fill": "await",
                                "start": str(t0), "end": str(t0 + 10 * DAY_NS)})
            stored = m1.identity.record(rec["instrumentId"])
            assert int(stored["listedFrom"]) == ipo_1980
            periods = m1.identity.codes(rec["instrumentId"])
            assert [int(p["from"]) for p in periods if p["code"] == "AAPL"] == [t0]
        finally:
            await m1.close()

        # 2. Pre-1970 firstTradeDate clamps safely to 0 (non-negative TimestampNs) and loads cleanly.
        m2 = Market(None, tmp_path / "m2", egress=ReplayEgress(), sources=[])
        m2.registry.add(FirstTradeDateSource(m2, first_trade_ns=-252_336_600 * 10**9))
        await m2.start(load_catalogs=False)
        try:
            rec2 = {"instrumentId": "vi2_" + "3" * 32, "identityVersion": 2, "venueId": "US", "symbol": "OLDX",
                    "displaySymbol": "OLDX", "marketType": "spot", "assetClass": "equity", "calendarId": "XNYS",
                    "adjustmentEligible": False}
            rec2 = (await m2.public.get({"records": [rec2]}))["items"][0]["instrument"]
            series2 = ohlcv_series(MarketInstrument.from_wire(rec2), "1d").to_dict()
            await m2.data.read({"instrument": rec2, "series": series2, "fill": "await",
                                "start": str(t0), "end": str(t0 + 10 * DAY_NS)})
            stored2 = m2.identity.record(rec2["instrumentId"])
            MarketInstrument.from_wire(stored2)
            assert int(stored2["listedFrom"]) == 0
        finally:
            await m2.close()

    asyncio.run(scenario())
