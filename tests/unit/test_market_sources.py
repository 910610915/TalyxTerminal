"""Market 2.0 sources (build criteria 26-30): renames from Alpaca, ranking, switching sources,
conformance tests and "test all", and owner approval of write_source."""

from __future__ import annotations

import asyncio
import json
import socket
from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from ib_async import BarData

from modules.market.backend import bars, calendars
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns, ns_of_date
from modules.market.backend.sources.base import History, Source, Target, coverage, row
from modules.market.backend.sources.gateways import FutuSource, IbSource, local_off
from tests.fixtures.market.replay import ReplayEgress
from vocabulary.instruments import MarketInstrument, ohlcv_series

NASDAQ = ("nasdaqtrader", "symbol-directory")


def run(coro):
    return asyncio.run(coro)


def ny(day: str) -> int:
    return int(calendars.local_midnight("XNYS", np.asarray([np.datetime64(day, "D")]))[0])


async def open_us(root, egress) -> Market:
    egress.add("/TICKERS.json", {"datatable": {"columns": [], "data": []}, "meta": {"next_cursor_id": None}})
    market = Market(None, root, egress=egress)
    await market.start(load_catalogs=False)
    # Only these US catalogs have upstream recordings in this fixture.
    for source_id, entry in market.registry.entries.items():
        if entry.source.supports("catalog") and source_id not in ("nasdaqtrader", "sharadar"):
            market.registry.set_enabled(source_id, False)
    await market.instruments.load("nasdaqtrader", "US", "listings")
    return market


async def us(market, code):
    return (await market.instruments.resolve({"text": code, "market": "US"}))["instrument"]


async def keys(market, source_id, values):
    await market.admin.configure(source_id, values, allow_secrets=True)


# ── 26. renames from Alpaca ────────────────────────────────────────────────


def test_alpaca_renames_make_fb_and_meta_one_listing_and_map_old_index_members(tmp_path):
    async def scenario():
        egress = ReplayEgress(NASDAQ, ("alpaca", "renames"), ("yfinance", "renames"), ("sp500_history", "members"))
        market = await open_us(tmp_path, egress)
        try:
            meta, fb_etf = await us(market, "META"), await us(market, "FB")
            elv, cor = await us(market, "ELV"), await us(market, "COR")
            # Today's FB is an ETF from 2025-06-26: its code period starts at its first bar.
            await market.data.read({"instrument": fb_etf, "series": ohlcv_series(
                MarketInstrument.from_wire(fb_etf), "1d", adjustment="raw").to_dict(), "fill": "await",
                "start": str(ns_of_date("2025-06-01")), "end": str(ns_of_date("2025-07-15"))})
            assert market.identity.codes(fb_etf["instrumentId"])[0]["from"] == str(ny("2025-06-26"))
            # Without a key nothing joins FB and META.
            assert await market.load_code_history(force=True) == 0
            assert [c["code"] for c in market.identity.codes(meta["instrumentId"])] == ["META"]

            await keys(market, "alpaca", {"keyId": "test-key", "secretKey": "test-secret"})
            await market.load_code_history(force=True)
            codes = [(c["code"], c["until"]) for c in market.identity.codes(meta["instrumentId"])]
            assert codes == [("FB", str(ny("2022-06-09"))), ("META", None)]
            assert market.identity.codes(meta["instrumentId"])[1]["from"] == str(ny("2022-06-09"))
            assert [(c["code"], c["until"]) for c in market.identity.codes(elv["instrumentId"])] == \
                [("ANTM", str(ny("2022-06-28"))), ("ELV", None)]
            assert [(c["code"], c["until"]) for c in market.identity.codes(cor["instrumentId"])] == \
                [("ABC", str(ny("2023-08-30"))), ("COR", None)]
            assert market.identity.codes(fb_etf["instrumentId"]) == \
                [{"code": "FB", "name": market.identity.codes(fb_etf["instrumentId"])[0]["name"],
                  "from": str(ny("2025-06-26")), "until": None}]

            found = await market.instruments.search({"query": "FB", "markets": ["US"]})
            by_id = {r["instrument"]["instrumentId"]: r for r in found["results"]}
            assert by_id[meta["instrumentId"]]["formerCode"] == {"code": "FB", "until": str(ny("2022-06-09"))}
            assert fb_etf["instrumentId"] in by_id and by_id[fb_etf["instrumentId"]]["formerCode"] is None

            index = (await market.instruments.resolve({"text": "^GSPC"}))["instrument"] \
                if market.identity.find_code("US", "^GSPC") else None
            if index is None:
                market.identity.upsert_listings("US", [{"type": "listing", "market": "US", "code": "^GSPC",
                                                        "name": "S&P 500", "assetClass": "index"}], source="test")
                index = (await market.instruments.resolve({"text": "^GSPC"}))["instrument"]
            page = await market.research.read({"kind": "members", "index": index, "limit": 5000,
                                               "at": str(ns_of_date("2020-03-03"))})
            mapped = dict(zip(page["columns"]["code"], page["columns"]["instrumentId"], strict=True))
            assert mapped["FB"] == meta["instrumentId"]
            assert mapped["ANTM"] == elv["instrumentId"]
            assert mapped["ABC"] == cor["instrumentId"]
            # A second run asks Alpaca again (forced) but changes nothing.
            assert await market.load_code_history(force=True) == 0
        finally:
            await market.close()
    run(scenario())


# ── 27. ranking ────────────────────────────────────────────────────────────


def test_ranking_of_us_daily_and_intraday_follows_keys_and_switches(tmp_path):
    async def scenario():
        market = await open_us(tmp_path, ReplayEgress(NASDAQ))
        try:
            aapl = await us(market, "AAPL")

            def first(timeframe):
                return market.registry.rank(aapl, "bars", timeframe)[0][0]

            assert (first("1d"), first("1m")) == ("yfinance", "yfinance")
            await keys(market, "alpaca", {"keyId": "k", "secretKey": "s"})
            assert (first("1d"), first("1m"), first("5m")) == ("yfinance", "alpaca", "alpaca")
            await keys(market, "sharadar", {"apiKey": "k"})
            assert (first("1d"), first("1m")) == ("sharadar", "alpaca")
            await market.admin.write({"operation": {"op": "disable", "source": "alpaca"}})
            assert (first("1d"), first("1m")) == ("sharadar", "yfinance")
            await market.admin.configure("ib", {"port": 4002}, allow_secrets=False)
            for timeframe in ("1d", "1m", "1h"):
                ranked = [sid for sid, _row in market.registry.rank(aapl, "bars", timeframe)]
                assert "ib" in ranked and ranked[0] != "ib"
            selection = (await market.admin.read({"view": "selection", "market": "US"}))["selection"]
            daily = next(item for item in selection if item["kind"] == "bars" and item["timeframes"] == "daily")
            assert daily["source"]["sourceId"] == "sharadar" and "Yahoo Finance" in daily["reason"]
        finally:
            await market.close()
    run(scenario())


# ── 28. switching sources ──────────────────────────────────────────────────


def test_spy_keeps_yahoo_history_and_reads_yahoo_with_sharadar_configured(tmp_path):
    async def scenario():
        egress = ReplayEgress(NASDAQ)
        market = await open_us(tmp_path, egress)
        try:
            spy_id, = market.identity.upsert_listings("US", [{"code": "SPY", "assetClass": "fund"}], source="test")
            spy = market.identity.record(spy_id)
            series = ohlcv_series(MarketInstrument.from_wire(spy), "1d", adjustment="raw").to_dict()
            days = ["1997-12-31", "1998-01-02"]
            quote = {k: [40, 42] for k in ("open", "high", "low", "close", "volume")}
            egress.add("/chart/SPY", {"chart": {"result": [{"timestamp": [ny(d) // NS + 36000 for d in days],
                                                             "indicators": {"quote": [quote]}}]}})
            args = {"instrument": spy, "series": series, "start": str(ny(days[0])),
                    "end": str(ny("1998-01-03"))}
            await market.data.read({**args, "end": str(ny("1998-01-01"))})
            await keys(market, "sharadar", {"apiKey": "test-key"})
            await market.admin.switching
            page = await market.data.read(args)
            assert page["source"]["sourceId"] == "yfinance"
            assert page["columns"]["time"] == [str(ny(day)) for day in days]
            assert page["columns"]["close"] == ["40", "42"] and egress.count("/SEP.json") == 0
        finally:
            await market.close()
    run(scenario())


def test_sharadar_cannot_replace_a_longer_stored_series(tmp_path):
    async def scenario():
        egress = ReplayEgress(NASDAQ)
        market = await open_us(tmp_path, egress)
        try:
            equity = await us(market, "AAPL")
            series = ohlcv_series(MarketInstrument.from_wire(equity), "1d", adjustment="raw")
            key = market.data.plan(equity, series, None).key
            dates = np.array([ny("1997-12-31"), ny("1998-01-02")])
            rows = {"time": dates, "close_time": dates + 16 * 3600 * NS,
                    **{field: np.array([40., 42.]) for field in ("open", "high", "low", "close", "volume")}}
            market.store.write(key, rows, source="yfinance", fetched=[(int(dates[0]), int(dates[-1]) + DAY_NS)])
            await keys(market, "sharadar", {"apiKey": "sample"})
            await market.admin.write({"operation": {"op": "disable", "source": "yfinance"}})
            assert await market.admin.switching == [] and egress.count("/SEP.json") == 0
            for candidate in (bars.empty(), bars.take(rows, slice(1, None))):
                assert not market.store.switch_source(key, candidate, [], "sharadar")
            assert market.store.read(key)["time"].tolist() == dates.tolist()
            assert market.store.pointer(key)["source"] == "yfinance"
        finally:
            await market.close()
    run(scenario())


def test_sharadar_delisted_prices_and_old_members_follow_the_permaticker(tmp_path):
    """Nasdaq TICKERS/SEP layouts. Two holders of the same code exercise Sharadar's numeric suffix."""
    def table(fields, rows):
        return {"datatable": {"columns": [{"name": name} for name in fields.split()], "data": rows},
                "meta": {"next_cursor_id": None}}

    async def scenario():
        egress = ReplayEgress(NASDAQ)
        market = await open_us(tmp_path, egress)
        try:
            current, index = market.identity.upsert_listings("US", [
                {"code": "SIVB", "codeFrom": str(ny("2025-01-02")), "assetClass": "equity"},
                {"code": "^GSPC", "assetClass": "index"}], source="test")
            listing = table("ticker permaticker name firstpricedate lastpricedate relatedtickers isdelisted",
                            [["SIVB1", 12345, "SVB Financial Group", "1998-01-02", "2023-03-09", None, "Y"]])
            egress.add("/TICKERS.json", lambda _, p: table("ticker permaticker", [["SIVB1", 12345]])
                       if p.get("permaticker") == "12345" else listing)
            egress.add("sp500_ticker_start_end.csv", "ticker,start_date,end_date\nSIVB,2018-03-19,2023-03-15\n")
            egress.add(lambda url, p: "/SEP.json" in url and p["ticker"] == "SIVB1",
                       table("date open high low close volume closeunadj",
                             [["2023-03-09", 176.59, 177, 100, 106.04, 38767000, 106.04]]))
            await keys(market, "sharadar", {"apiKey": "sample"})
            await market.instruments.load("sharadar", "US", "delisted_listings")
            old = market.identity.find_source_key("sharadar", "12345")
            record = market.identity.record(old)
            assert old != current and record["active"] is False and record["delistedAt"] == str(ny("2023-03-10"))
            page = await market.research.read({"index": market.identity.record(index), "kind": "members",
                                               "at": str(ny("2022-01-03"))})
            assert page["columns"]["instrumentId"] == [old] and market.identity.find_code("US", "SIVB") == current
            series = ohlcv_series(MarketInstrument.from_wire(record), "1d", adjustment="raw")
            price = await market.data.read({"instrument": record, "series": series.to_dict(),
                                            "start": str(ny("2023-03-09")), "end": str(ny("2023-03-10"))})
            assert price["columns"]["close"] == ["106.04"] and price["source"]["sourceId"] == "sharadar"
        finally:
            await market.close()
    run(scenario())


def test_paid_rpm_settings_release_waiting_upstream_requests(tmp_path):
    async def scenario():
        egress = ReplayEgress()
        market = Market(None, tmp_path, egress=egress)
        await market.start(load_catalogs=False)
        try:
            for name, default in (("alpaca", 200), ("tushare", 50), ("sharadar", 200), ("databento", 100)):
                assert market.admin.details(name)["settings"]["values"]["requestsPerMinute"] == default
            source = market.registry.entry("tushare").source
            egress.add("api.tushare.pro", {"code": 0, "data": {"fields": [], "items": []}})
            await keys(market, "tushare", {"token": "sample", "requestsPerMinute": 1})
            await source._call("daily", {"ts_code": "000001.SZ"})
            pending = asyncio.create_task(source._call("daily", {"ts_code": "000002.SZ"}))
            await asyncio.sleep(0)
            assert not pending.done() and egress.count("api.tushare.pro") == 1
            await market.admin.configure("tushare", {"requestsPerMinute": 2}, allow_secrets=False)
            await pending
            assert egress.count("api.tushare.pro") == 2
        finally:
            await market.close()
    run(scenario())


# ── 29. conformance tests and "test all" ───────────────────────────────────


def minute_bars(start: int, end: int) -> list[BarData]:
    """IB's documented reqHistoricalData answer (formatDate=2): UTC datetimes, regular hours."""
    opens, _closes = calendars.bar_grid("XNYS", "1m", start, end)
    rows = []
    for index, moment in enumerate(opens.tolist()):
        price = 190 + (index % 50) / 10
        rows.append(BarData(date=datetime.fromtimestamp(moment / NS, UTC), open=price, high=price + 0.2,
                            low=price - 0.2, close=price + 0.1, volume=1200.0 + index, average=price, barCount=40))
    return [bar for bar in rows if int(bar.date.timestamp()) * NS + 60 * NS <= now_ns()]


class FakeIB:
    def isConnected(self):
        return True

    async def connectAsync(self, *_args, **_kwargs):
        return self

    async def reqHistoricalDataAsync(self, contract, endDateTime, durationStr, barSizeSetting, **_kwargs):
        if contract.symbol.startswith("ZZZZQ"):
            return []  # IB answers an unknown contract with no bars (and error 200 on the event stream)
        end = int(endDateTime.timestamp()) * NS
        days = int(durationStr.split()[0])
        return minute_bars(end - days * DAY_NS, end)

    def disconnect(self):
        pass


class FakeFutu:
    """futu-api's OpenQuoteContext.request_history_kline as documented: (ret, DataFrame, page_req_key)."""

    def request_history_kline(self, code, start, end, ktype, autype, max_count, page_req_key):
        if "ZZZZQ" in code:
            return -1, "Unknown stock ZZZZQ", None
        if code.startswith("HK."):
            cal, tz = "XHKG", "Asia/Hong_Kong"
        elif code.startswith(("SH.", "SZ.")):
            cal, tz = "XSHG", "Asia/Shanghai"
        else:
            cal, tz = "XNYS", "America/New_York"
        opens, _closes = calendars.bar_grid(cal, "1m", ns_of_date(start), ns_of_date(end) + DAY_NS)
        ends = [moment + 60 * NS for moment in opens.tolist() if moment + 60 * NS <= now_ns()]
        local = pd.DatetimeIndex(np.asarray(ends, dtype="datetime64[ns]")).tz_localize("UTC") \
            .tz_convert(tz).strftime("%Y-%m-%d %H:%M:%S")
        frame = pd.DataFrame({"code": code, "name": "APPLE", "time_key": list(local),
                              "open": 190.0, "close": 190.1, "high": 190.3, "low": 189.9, "pe_ratio": 30.0,
                              "turnover_rate": 0.0001, "volume": 1000, "turnover": 190000.0,
                              "change_rate": 0.01, "last_close": 189.0})
        return 0, frame, None

    def close(self):
        pass


def databento_day(url, params):
    """Databento's documented JSON lines (pretty_px, pretty_ts) for ohlcv-1m, plus free metadata.list_datasets."""
    if "metadata.list_datasets" in url:
        return json.dumps(["XNAS.ITCH", "EQUS.MINI"])
    if params["symbols"].startswith("ZZZZQ"):
        return ""
    start = int(datetime.fromisoformat(params["start"].replace("Z", "+00:00")).timestamp()) * NS
    end = int(datetime.fromisoformat(params["end"].replace("Z", "+00:00")).timestamp()) * NS
    opens, _closes = calendars.bar_grid("XNYS", "1m", start, end)
    lines = []
    for moment in opens.tolist():
        if moment + 60 * NS > now_ns():
            continue
        stamp = datetime.fromtimestamp(moment / NS, UTC).strftime("%Y-%m-%dT%H:%M:%S.000000000Z")
        lines.append(json.dumps({"hd": {"ts_event": stamp, "rtype": 33, "publisher_id": 2, "instrument_id": 38},
                                 "open": "190.500000000", "high": "190.700000000", "low": "190.400000000",
                                 "close": "190.600000000", "volume": "1500", "symbol": params["symbols"]}))
    return "\n".join(lines)


class Faulty(Source):
    """Pages that repeat a row and times in milliseconds: exactly the paging and unit checks fail."""

    id = "faulty"
    descriptor = {"name": "Faulty test source", "sourceIds": ["faulty"], "kinds": ["bars"], "assetClasses": ["equity"],
                  "credentials": "none", "paid": False, "supports": ["history"]}

    async def describe(self, source_id):
        return coverage([row({"markets": ["US"]}, "bars", [("1d", "P3650D", 5)])], concurrency=1, rpm=None)

    async def history(self, source_id, target, kind, timeframe, price_basis, start, end):
        if target.code_at().startswith("ZZZZQ"):
            raise MarketError("not_found", "no such code", source_id=source_id)
        days = [d for d in range(start // DAY_NS + 1, end // DAY_NS)][:6]
        times = np.asarray([d * DAY_NS // 10**6 for d in days], dtype=np.int64)  # milliseconds: wrong
        columns = {"time": times, "close_time": times + 86_400_000, "open": np.ones(len(times)),
                   "high": np.ones(len(times)), "low": np.ones(len(times)), "close": np.ones(len(times)),
                   "volume": np.ones(len(times))}
        page = bars.take(columns, np.arange(len(times)) < 5)
        # The next page starts one row early: the fifth row comes again.
        return History(page, next=days[4] * DAY_NS if len(days) > 5 else None)


def test_conformance_checks_pass_for_ib_databento_futu_and_catch_a_faulty_source(tmp_path, monkeypatch):
    async def scenario():
        egress = ReplayEgress()
        egress.add(lambda url, params: "hist.databento.com" in url, databento_day)
        market = Market(None, tmp_path, egress=egress)
        market.registry.add(Faulty(market))
        monkeypatch.setattr(IbSource, "client", lambda self: FakeIB())
        monkeypatch.setattr(FutuSource, "context", lambda self: FakeFutu())
        await market.start(load_catalogs=False)
        try:
            await keys(market, "databento", {"apiKey": "test-key", "dataset": "XNAS.ITCH"})
            await market.admin.configure("ib", {"port": 4001}, allow_secrets=False)
            await market.admin.configure("futu", {"port": 11111}, allow_secrets=False)
            result = await market.admin.write({"operation": {"op": "test",
                                                             "sources": ["ib", "databento", "futu", "faulty"]}})
            tests = {item["source"]: item for item in result["tests"]}
            for name in ("ib", "futu"):
                assert tests[name]["failed"] == [], (name, tests[name]["failed"])
                assert tests[name]["unreachable"] is None and tests[name]["passed"] >= 6
                assert isinstance(tests[name]["latencyMs"], int)
            # v0.3.0: Databento test uses free metadata.list_datasets probe (0 paid timeseries requests).
            assert tests["databento"]["failed"] == []
            assert tests["databento"]["unreachable"] is None and tests["databento"]["passed"] >= 1
            assert isinstance(tests["databento"]["latencyMs"], int)
            assert all("timeseries.get_range" not in req["url"] for req in egress.requests)
            assert sorted(item["check"] for item in tests["faulty"]["failed"]) == ["paging", "time_unit"]
            assert isinstance(tests["faulty"]["latencyMs"], int)
        finally:
            await market.close()
    run(scenario())



def databento_daily(_url, params):
    """Databento's documented ohlcv-1d JSON lines (pretty_px, pretty_ts) from EQUS.MINI: rtype 35, publisher
    EQUS.MINI.EQUS (95), each bar stamped at the start of its UTC day."""
    lines = [{"hd": {"ts_event": f"{day}T00:00:00.000000000Z", "rtype": 35, "publisher_id": 95, "instrument_id": 38},
              "open": o, "high": h, "low": low, "close": c, "volume": v, "symbol": params["symbols"]}
             for day, o, h, low, c, v in (("2024-01-02", "187.150000000", "188.440000000", "183.890000000",
                                           "185.640000000", "82488674"),
                                          ("2024-01-03", "184.220000000", "185.880000000", "183.430000000",
                                           "184.250000000", "58414460"))]
    return "\n".join(json.dumps(line) for line in lines)


def test_databento_reads_equs_mini_and_no_longer_offers_dbeq_basic(tmp_path):
    from modules.market.backend.sources.base import Target

    async def scenario():
        egress = ReplayEgress()
        egress.add(lambda url, params: "hist.databento.com" in url, databento_daily)
        market = Market(None, tmp_path, egress=egress)
        await market.start(load_catalogs=False)
        try:
            # Databento retired DBEQ.BASIC; EQUS.MINI is its successor.
            with pytest.raises(MarketError) as refused:
                await keys(market, "databento", {"apiKey": "test-key", "dataset": "DBEQ.BASIC"})
            assert refused.value.code == "invalid_input"
            await keys(market, "databento", {"apiKey": "test-key", "dataset": "EQUS.MINI"})
            source = market.registry.entry("databento").source
            assert (await source.describe("databento"))["plan"] == "EQUS.MINI"
            aapl = {"instrumentId": "vi2_" + "0" * 32, "identityVersion": 2, "venueId": "US", "symbol": "AAPL",
                    "calendarId": "XNYS"}
            from modules.market.backend.routing import PAID_BILLING
            # Default billing='free' refuses paid Databento historical requests without hitting the network.
            with pytest.raises(MarketError) as unpaid:
                await source.history("databento", Target(aapl, []), "bars", "1d", "last", ny("2024-01-02"),
                                     ny("2024-01-04"))
            assert unpaid.value.code == "payment_required"
            assert unpaid.value.remedy is not None and unpaid.value.remedy["action"] == "market.fetch"
            history = await source.history(
                "databento", Target(aapl, []), "bars", "1d", "last", ny("2024-01-02"), ny("2024-01-04"),
                billing=PAID_BILLING,
            )
            sent = egress.requests[-1]["params"]
            assert (sent["dataset"], sent["schema"], sent["symbols"]) == ("EQUS.MINI", "ohlcv-1d", "AAPL")
            columns = history.columns
            assert columns["time"].tolist() == [ny("2024-01-02"), ny("2024-01-03")]
            assert columns["close"].tolist() == [185.64, 184.25] and columns["volume"].tolist() == [82488674, 58414460]
        finally:
            await market.close()
    run(scenario())


def test_saved_dbeq_basic_choice_becomes_equs_mini_and_stored_data_stays(tmp_path):
    from unittest.mock import AsyncMock

    from modules.market.backend.entry import upgrade_databento_dataset
    from modules.market.backend.source_settings import SourceSettings

    ctx = SimpleNamespace(platform=SimpleNamespace(storage=AsyncMock(return_value={"dataDir": str(tmp_path)})))
    run(upgrade_databento_dataset(ctx))  # nothing saved yet: nothing to do, and no settings file appears
    assert list(tmp_path.iterdir()) == []

    call = SimpleNamespace(call_id="c1", workspace_id="w1", caller=SimpleNamespace(origin="agent", run=None))
    saved = SourceSettings(tmp_path)
    saved.write("databento", "settings", {"dataset", "requestsPerMinute"},
                {"dataset": "XNAS.ITCH", "requestsPerMinute": 30})
    saved.write("databento", "settings", {"dataset"}, {"dataset": "DBEQ.BASIC"}, call)
    saved.write("databento", "enabled", {"enabled"}, {"enabled": False})
    other = tmp_path / "series" / "kept.parquet"
    other.parent.mkdir()
    other.write_bytes(b"rows")
    for _ in range(2):  # a step may run again after failing part way
        run(upgrade_databento_dataset(ctx))
    reread = SourceSettings(tmp_path)
    assert reread.saved["databento"] == {"settings": {"dataset": "EQUS.MINI", "requestsPerMinute": 30},
                                         "enabled": False}
    assert reread.change("c1", "undo")[3] == {"dataset": "XNAS.ITCH"}
    assert reread.change("c1", "redo")[3] == {"dataset": "EQUS.MINI"}
    assert other.read_bytes() == b"rows"

    async def opened():
        market = Market(None, tmp_path, egress=ReplayEgress())
        try:
            return market.registry.entry("databento").source.settings["dataset"]
        finally:
            await market.close()
    assert run(opened()) == "EQUS.MINI"


class Fake(Source):
    def __init__(self, market, source_id, behaviour, *, credentials="none", local=False):
        super().__init__(market)
        self.id, self.behaviour = source_id, behaviour
        self.descriptor = {"name": source_id, "sourceIds": [source_id], "kinds": ["bars"],
                           "assetClasses": ["equity"], "credentials": credentials, "paid": False,
                           "supports": ["history"], **({"localGateway": True} if local else {})}

    async def describe(self, source_id):
        if self.behaviour == "rejected":
            raise MarketError("unauthorized", "Invalid token", source_id=source_id, status=401)
        return coverage([row({"markets": ["US"]}, "bars", [("1d", "P30D", 100)])], concurrency=1, rpm=None)

    async def history(self, source_id, target, kind, timeframe, price_basis, start, end):
        if self.behaviour == "451":
            raise MarketError("forbidden", "Service unavailable from a restricted location", source_id=source_id,
                              status=451)
        if self.behaviour == "slow":
            await asyncio.sleep(12)
        if self.behaviour == "local":
            port = _closed_port()
            try:
                _reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
            except OSError as exc:
                raise local_off(source_id, "Test gateway", exc) from exc
        await asyncio.sleep(0.02)
        return History(bars.empty())


def _closed_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def test_test_all_reports_latency_or_why_for_every_source_within_ten_seconds(tmp_path, monkeypatch):
    from modules.market.backend import admin as market_admin

    assert market_admin.TEST_SECONDS == 10
    monkeypatch.setattr(market_admin, "TEST_SECONDS", 0.2)

    async def refused(*_args, **_kwargs):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(asyncio, "open_connection", refused)

    async def scenario():
        market = Market(None, tmp_path, egress=ReplayEgress(), sources=[])
        for source_id, behaviour, credentials, local in (("ok", "ok", "none", False), ("blocked", "451", "none", False),
                                                         ("silent", "slow", "none", False),
                                                         ("keyed", "ok", "required", False),
                                                         ("gateway", "local", "none", True),
                                                         ("switched_off", "ok", "none", False)):
            market.registry.add(Fake(market, source_id, behaviour, credentials=credentials, local=local))
        market.registry.set_enabled("switched_off", False)
        await market.start(load_catalogs=False)
        try:
            result = await asyncio.wait_for(market.admin.write({"operation": {"op": "test_all"}}), timeout=5.0)
            tests = {item["source"]: item for item in result["tests"]}
            assert isinstance(tests["ok"]["latencyMs"], int) and tests["ok"]["unreachable"] is None
            assert (tests["blocked"]["unreachable"], tests["blocked"]["httpStatus"]) == ("http_error", 451)
            assert tests["silent"]["unreachable"] == "timeout" and tests["silent"]["latencyMs"] is None
            assert tests["keyed"]["unreachable"] == "key_missing"
            assert tests["gateway"]["unreachable"] == "local_program_off"
            assert isinstance(tests["switched_off"]["latencyMs"], int)
            listed = {item["source"]["sourceId"]: item for item in
                      (await market.admin.read({"view": "list"}))["sources"]}
            assert listed["switched_off"]["state"] == "off" and listed["keyed"]["state"] == "not_configured"
            # A source whose last test did not get through is not listed as working.
            assert listed["ok"]["state"] == "working" and listed["ok"]["problem"] is None
            assert (listed["blocked"]["state"], listed["blocked"]["problem"]["code"],
                    listed["blocked"]["problem"]["status"]) == ("failing", "forbidden", 451)
            assert listed["silent"]["state"] == "failing" and listed["gateway"]["state"] == "failing"
        finally:
            await market.close()
    run(scenario())


def test_a_single_test_that_did_not_get_through_stands_until_the_next(tmp_path):
    """Testing one source (as after typing its key) leaves the same mark as testing all: a rejected key is listed
    as failing, not as working, until a test gets through."""
    async def scenario():
        market = Market(None, tmp_path, egress=ReplayEgress(), sources=[])
        source = Fake(market, "keyed", "ok")
        market.registry.add(source)
        await market.start(load_catalogs=False)
        try:
            source.behaviour = "rejected"
            result = await market.admin.write({"operation": {"op": "test", "sources": ["keyed"]}})
            assert result["tests"][0]["unreachable"] == "key_rejected"
            listed = (await market.admin.read({"view": "list"}))["sources"][0]
            assert (listed["state"], listed["problem"]["code"]) == ("failing", "unauthorized")
            source.behaviour = "ok"
            await market.admin.write({"operation": {"op": "test", "sources": ["keyed"]}})
            assert (await market.admin.read({"view": "list"}))["sources"][0]["state"] == "working"
        finally:
            await market.close()
    run(scenario())


def test_a_source_is_working_only_once_it_answered(tmp_path):
    """On and set up is not connected: a source nothing has reached yet since Market started is listed as untested;
    a real request that gets an answer (or a test that gets through) makes it working."""
    async def scenario():
        market = Market(None, tmp_path, egress=ReplayEgress(), sources=[])
        market.registry.add(Fake(market, "fresh", "ok"))
        market.registry.add(Fake(market, "used", "ok"))
        market.registry.add(Fake(market, "tested", "ok"))
        await market.start(load_catalogs=False)
        try:
            listed = {item["source"]["sourceId"]: item["state"] for item in
                      (await market.admin.read({"view": "list"}))["sources"]}
            assert listed == {"fresh": "untested", "used": "untested", "tested": "untested"}
            target = Target({"instrumentId": "vi2_" + "0" * 32, "identityVersion": 2, "venueId": "US", "symbol": "AAPL",
                             "displaySymbol": "AAPL", "assetClass": "equity", "marketType": "spot",
                             "calendarId": "XNYS", "adjustmentEligible": True}, [])
            await market.registry.call("used", "history", target, "bars", "1d", "last", 0, 1)
            await market.admin.write({"operation": {"op": "test", "sources": ["tested"]}})
            listed = {item["source"]["sourceId"]: item["state"] for item in
                      (await market.admin.read({"view": "list"}))["sources"]}
            assert listed == {"fresh": "untested", "used": "working", "tested": "working"}
        finally:
            await market.close()
    run(scenario())


def test_a_source_whose_real_request_did_not_get_through_is_failing_until_one_does(tmp_path):
    """Market's state of a source follows its real requests, not only its tests: one that did not get through shows the
    source failing with the source's reason (and, for a live stream, when Market tries again); an answer makes it working
    again. A symbol the source does not have is an answer, not a failure."""
    class Flaky(Fake):
        async def history(self, source_id, target, *args):
            if self.behaviour == "down":
                raise MarketError("source_unavailable", "flaky answered HTTP 502", source_id=source_id, status=502)
            if self.behaviour == "unknown":
                raise MarketError("not_found", "No such symbol", source_id=source_id)
            return await super().history(source_id, target, *args)

    async def scenario():
        market = Market(None, tmp_path, egress=ReplayEgress(), sources=[])
        flaky = Flaky(market, "flaky", "ok")
        market.registry.add(flaky)
        market.registry.add(Fake(market, "blocked", "451"))
        await market.start(load_catalogs=False)
        target = Target({"instrumentId": "vi2_" + "0" * 32, "identityVersion": 2, "venueId": "US", "symbol": "AAPL",
                         "displaySymbol": "AAPL", "assetClass": "equity", "marketType": "spot",
                         "calendarId": "XNYS", "adjustmentEligible": True}, [])

        async def ask(source_id):
            try:
                await market.registry.call(source_id, "history", target, "bars", "1d", "last", 0, 1)
            except MarketError:
                pass

        async def listed():
            return {item["source"]["sourceId"]: (item["state"], item["problem"]) for item in
                    (await market.admin.read({"view": "list"}))["sources"]}
        try:
            await ask("flaky")
            assert (await listed())["flaky"] == ("working", None)
            flaky.behaviour = "down"
            await ask("flaky")
            await ask("blocked")
            states = await listed()
            assert states["flaky"][0] == "failing" and states["flaky"][1]["sourceId"] == "flaky"
            assert (states["flaky"][1]["code"], states["flaky"][1]["message"], states["flaky"][1]["status"]) == ("source_unavailable", "flaky answered HTTP 502", 502)
            assert states["blocked"][0] == "failing" and states["blocked"][1]["status"] == 451
            # a live stream that dropped says when Market connects again
            again = now_ns() + 30 * NS
            market.registry.unreached("flaky", MarketError("network_unreachable", "The network is unreachable", source_id="flaky"), again)
            assert (await listed())["flaky"][1]["retryAt"] == str(again)
            flaky.behaviour = "unknown"
            await ask("flaky")
            assert (await listed())["flaky"][0] == "failing"
            flaky.behaviour = "ok"
            await ask("flaky")
            assert (await listed())["flaky"] == ("working", None)
        finally:
            await market.close()
    run(scenario())


# ── 30. settings, never keys ───────────────────────────────────────────────
# Whether an AI may call write_source at all is decided by the AI side from the declared effects; Market itself
# never asks for approval.


def test_write_source_sets_declared_settings_and_never_a_key(tmp_path):
    secrets = {}

    async def secret_configured(key):
        return key in secrets

    async def secret(key):
        return secrets.get(key)

    async def set_secret(key, value):
        secrets[key] = value

    ctx = SimpleNamespace(platform=SimpleNamespace(secret=secret, set_secret=set_secret,
                                                   secret_configured=secret_configured))

    async def scenario():
        market = Market(ctx, tmp_path, egress=ReplayEgress())
        await market.start(load_catalogs=False)
        try:
            await market.admin.write({"operation": {"op": "configure", "source": "ib", "settings": {"port": 4002}}})
            call = SimpleNamespace(call_id="call-port", workspace_id="work",
                                   caller=SimpleNamespace(origin="ai", run={"id":"run-source"}))
            await market.admin.write({"operation":{"op":"configure","source":"ib","settings":{"port":4003}}}, call)
            await market.admin.write({"operation":{"op":"configure","source":"ib","settings":{"clientId":22}}})
            changes = market.registry.preferences.list(["call-port"], "run-source")
            assert [item["objectId"] for item in changes] == ["ib"]
            for direction, port in (("undo",4002),("redo",4003)):
                await market.admin.revert("call-port", direction)
                ib = market.registry.entry("ib").source
                assert ib.settings["port"] == port and ib.settings["clientId"] == 22
            await market.admin.write({"operation": {"op": "disable", "source": "yfinance"}})
            assert not market.registry.enabled("yfinance")
            with pytest.raises(MarketError) as secret_setting:
                await market.admin.write({"operation": {"op": "configure", "source": "alpaca",
                                                        "settings": {"keyId": "x"}}})
            assert secret_setting.value.code == "invalid_input" and secrets == {}
        finally:
            await market.close()
    run(scenario())
    contract = json.loads(open("modules/market/public/contract.json", encoding="utf-8").read())
    assert {"write", "external"} <= set(contract["actions"]["write_source"]["effects"])
