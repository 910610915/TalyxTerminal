"""Fugle's Taiwan stock source: manifest, catalog, 6-digit code parsing, lazy XTAI calendar,
cold-start historical resolve, search overhead guard, daily & intraday history, closing auction
same-day guard, null OHLC safety, microsecond-to-nanosecond quotes, 403/429 handling, and admin checks."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path

import exchange_calendars as xcals
import numpy as np
import pytest

from modules.market.backend import calendars, common
from modules.market.backend.admin import sample_target
from modules.market.backend.app import Market, _official
from modules.market.backend.codes import market_codes, parse_typed
from modules.market.backend.common import NS, MarketError, ns_of_iso
from modules.market.backend.display import EXCHANGES, place_name
from modules.market.backend.network import localize_problem, source_name
from modules.market.backend.public_data import make_series
from modules.market.backend.sources.base import Target
from modules.market.backend.sources.fugle import FugleSource
from tests.fixtures.market.replay import ReplayEgress
from vocabulary.instruments import MarketInstrument, ohlcv_series

NOW = ns_of_iso("2024-07-02T12:00:00+08:00")
TODAY = ns_of_iso("2024-07-01T10:00:30+08:00")
KEY = "synthetic-fugle-key"

_SYNTHETIC_TICKERS = [
    (
        {"type": "EQUITY", "market": "TSE"},
        {
            "date": "2024-07-01",
            "type": "EQUITY",
            "exchange": "TWSE",
            "market": "TSE",
            "data": [
                {"symbol": "2330", "name": "台積電"},
                {"symbol": "2412", "name": "中華電"},
                {"symbol": "0050", "name": "元大台灣50"},
                {"symbol": "006208", "name": "富邦台50"},
                {"symbol": "00632R", "name": "元大台灣50反1"},
                {"symbol": "020000", "name": "富邦特選蘋果N"},
            ],
        },
    ),
    (
        {"type": "EQUITY", "market": "OTC", "exchange": "TPEx"},
        {
            "date": "2024-07-01",
            "type": "EQUITY",
            "exchange": "TPEx",
            "market": "OTC",
            "data": [
                {"symbol": "8069", "name": "元太"},
                {"symbol": "6488", "name": "環球晶"},
                {"symbol": "006201", "name": "元大富櫃50"},
            ],
        },
    ),
    (
        {"type": "INDEX", "exchange": "TWSE"},
        {
            "date": "2024-07-01",
            "type": "INDEX",
            "exchange": "TWSE",
            "data": [
                {"symbol": "IX0001", "name": "發行量加權股價指數"},
                {"symbol": "TWMC", "name": "臺灣中型100指數"},
            ],
        },
    ),
    (
        {"type": "INDEX", "exchange": "TPEx"},
        {
            "date": "2024-07-01",
            "type": "INDEX",
            "exchange": "TPEx",
            "data": [
                {"symbol": "IX0043", "name": "櫃買指數"},
            ],
        },
    ),
]


def run(coro):
    return asyncio.run(coro)


def local(day: str) -> int:
    """Midnight of a date on the Taiwan exchange calendar, as UTC nanoseconds."""
    return int(calendars.local_midnight("XTAI", np.asarray([np.datetime64(day, "D")]))[0])


def record(symbol: str = "2330.TW", asset: str = "equity") -> dict:
    return {
        "instrumentId": "vi2_" + "3" * 32,
        "identityVersion": 2,
        "venueId": "TW",
        "symbol": symbol,
        "displaySymbol": symbol,
        "marketType": "spot",
        "assetClass": asset,
        "calendarId": "XTAI",
        "adjustmentEligible": False,
    }


def target(symbol: str = "2330.TW", asset: str = "equity") -> Target:
    return Target(record(symbol, asset), [])


@pytest.fixture
def clock():
    common.set_clock(lambda: NOW)
    yield
    common.set_clock(None)


@pytest.fixture
def at_open():
    common.set_clock(lambda: TODAY)
    yield
    common.set_clock(None)


def add_tickers(egress: ReplayEgress) -> None:
    """Register all four synthetic `/intraday/tickers` responses keyed by query parameters."""
    for expected_params, body in _SYNTHETIC_TICKERS:
        egress.add(
            lambda url, params, ep=expected_params: url.endswith("/intraday/tickers") and params == ep,
            body,
        )


async def opened(tmp_path: Path, *, configure: bool = True):
    egress = ReplayEgress()
    market = Market(None, tmp_path, egress=egress, sources=[])
    source = FugleSource(market)
    market.registry.add(source)
    await market.start(load_catalogs=False)
    if configure:
        await market.admin.configure("fugle", {"apiKey": KEY}, allow_secrets=True)
    return market, source, egress


def series(record_: dict, timeframe: str = "1d") -> dict:
    return ohlcv_series(MarketInstrument.from_wire(record_), timeframe, adjustment="raw").to_dict()


# ── declaration, wiring and admin integration ──────────────────────────────


def test_fugle_declaration_wiring_and_admin_selection(tmp_path):
    async def scenario():
        market, source, _egress = await opened(tmp_path, configure=False)
        try:
            manifest = json.loads(
                (Path(__file__).parents[2] / "modules/market/talyx.module.json").read_text(encoding="utf-8")
            )
            entry = {item["id"]: item["descriptor"] for item in manifest["provides"]["market.data_source"]}["fugle"]
            assert entry == source.descriptor
            assert source.id == "fugle" and source.source_ids == ["fugle"]
            assert source.descriptor["credentials"] == "required" and source.descriptor["paid"] is False
            assert source.descriptor["kinds"][:1] == ["bars"]
            assert set(source.descriptor["kinds"]) == {"bars", "quotes", "listings"}
            assert set(source.descriptor["assetClasses"]) == {"equity", "fund", "index"}
            assert source.descriptor["supports"] == ["catalog", "history"]

            settings = {item["name"]: item for item in source.descriptor["settings"]}
            assert settings["apiKey"]["secret"] is True and settings["apiKey"]["required"] is True

            coverage = await source.describe("fugle")
            kinds = [item["kind"] for item in coverage["rows"]]
            assert kinds.count("bars") == 4 and "quotes" in kinds and "listings" in kinds
            daily = [
                item for item in coverage["rows"]
                if item["kind"] == "bars" and any(p["timeframe"] == "1d" for p in item["periods"])
            ]
            assert {p["depth"] for item in daily for p in item["periods"] if p["timeframe"] == "1d"} == {
                "2010-01-04",
                "2015-01-05",
            }
            intraday = [
                item for item in coverage["rows"]
                if item["kind"] == "bars" and any(p["timeframe"] == "5m" for p in item["periods"])
            ]
            assert {tuple(sorted(item["scope"]["assetClasses"])) for item in intraday} == {
                ("equity", "fund"),
                ("index",),
            }
            assert {p["depth"] for item in intraday for p in item["periods"]} == {"2023-05-23"}
            assert coverage["requestsPerMinute"] == 60 and coverage["concurrency"] == 2

            # Display & network source/market mappings
            assert source_name("fugle") == "Fugle"
            assert place_name("fugle") == "Fugle"
            assert place_name("TW") == "Taiwan"
            assert EXCHANGES["XTAI"] == "TWSE" and EXCHANGES["ROCO"] == "TPEx"

            # Admin sample_target and selection include TW
            sample = sample_target(market.registry.entry("fugle"))
            assert sample is not None
            assert (sample.market, sample.instrument["symbol"], sample.instrument["calendarId"]) == (
                "TW",
                "2330.TW",
                "XTAI",
            )
            assert sample.instrument["adjustmentEligible"] is False

            before_sel = market.admin.selection()
            tw_before = [item for item in before_sel if item["market"] == "TW"]
            assert len(tw_before) == 2 and all(item["source"] is None for item in tw_before)

            await market.admin.configure("fugle", {"apiKey": KEY}, allow_secrets=True)
            after_sel = market.admin.selection()
            tw_after = [item for item in after_sel if item["market"] == "TW"]
            assert any(item["kind"] == "bars" and item.get("timeframes") == "daily" and item["source"]["sourceId"] == "fugle" for item in tw_after)
            assert any(item["kind"] == "bars" and item.get("timeframes") == "intraday" and item["source"]["sourceId"] == "fugle" for item in tw_after)
            assert any(item["kind"] == "listings" and item["source"]["sourceId"] == "fugle" for item in tw_after)
        finally:
            await market.close()

    run(scenario())


def test_the_official_source_list_registers_fugle(tmp_path):
    market = Market(None, tmp_path, egress=ReplayEgress(), sources=[])
    try:
        sources = _official(market)
        assert "fugle" in [s.id for s in sources]
        assert "fugle" in [sid for s in sources for sid in s.source_ids]
    finally:
        run(market.egress.close())


# ── lazy XTAI calendar (no startup regression) ─────────────────────────────


def test_xtai_calendar_is_lazy_loaded_and_not_eager_in_prepare(monkeypatch):
    assert "XTAI" not in calendars.EXCHANGES
    calendars._exchange.cache_clear()
    calendars._schedule.cache_clear()
    calendars._session_midnights.cache_clear()

    loaded: list[str] = []
    real_get_calendar = xcals.get_calendar

    def spy_get_calendar(name, *args, **kwargs):
        loaded.append(name)
        return real_get_calendar(name, *args, **kwargs)

    monkeypatch.setattr(xcals, "get_calendar", spy_get_calendar)
    calendars.prepare()
    assert "XTAI" not in loaded

    xtai = calendars.exchange("XTAI")
    assert "XTAI" in loaded
    assert calendars.exchange("ROCO") is xtai
    assert calendars.timezone("XTAI") == "Asia/Taipei"
    assert calendars.timezone("ROCO") == "Asia/Taipei"


# ── catalog, 6-digit ETF/ETN parsing, cold-start resolve, search guard ─────


def test_fugle_catalog_lists_twse_tpex_funds_indices_and_refuses_adjustments(tmp_path):
    async def scenario():
        market, _source, egress = await opened(tmp_path)
        add_tickers(egress)
        try:
            await market.instruments.load("fugle", "TW", "listings")
            listed = {
                item["symbol"]: item
                for item in market.identity.catalog_page(
                    "TW",
                    kinds=("listing",),
                    asset_classes=None,
                    market_types=None,
                    include_inactive=False,
                    after=None,
                    limit=1000,
                )
            }
            assert set(listed) == {
                "2330.TW",
                "2412.TW",
                "0050.TW",
                "006208.TW",
                "00632R.TW",
                "020000.TW",
                "8069.TWO",
                "6488.TWO",
                "006201.TWO",
                "IX0001.TW",
                "TWMC.TW",
                "IX0043.TWO",
            }
            tsmc = listed["2330.TW"]
            assert (tsmc["venueId"], tsmc["mic"], tsmc["calendarId"], tsmc["currency"]) == (
                "TW",
                "XTAI",
                "XTAI",
                "TWD",
            )
            assert (tsmc["assetClass"], tsmc["securityType"]) == ("equity", "common_stock")
            assert (listed["0050.TW"]["assetClass"], listed["0050.TW"]["securityType"]) == ("fund", "etf")
            assert (listed["006208.TW"]["assetClass"], listed["006208.TW"]["securityType"]) == ("fund", "etf")
            assert listed["00632R.TW"]["assetClass"] == "fund"
            assert listed["8069.TWO"]["mic"] == "ROCO" and listed["006201.TWO"]["mic"] == "ROCO"
            assert listed["IX0001.TW"]["assetClass"] == "index"
            assert listed["2330.TW"]["name"] == "台積電"

            # Adjustment eligibility is False for all Taiwan listings; split/dividend requests are refused.
            assert all(item["adjustmentEligible"] is False for item in listed.values())
            assert make_series(tsmc, {}).adjustment == "not_applicable"
            with pytest.raises(MarketError, match="does not support adjustment"):
                make_series(tsmc, {"adjustment": "split"})

            # OTC query explicitly names exchange=TPEx; warrants/ESB/TIB/odd lots are never queried.
            ticker_params = [req["params"] for req in egress.requests if req["url"].endswith("/intraday/tickers")]
            otc_queries = [p for p in ticker_params if p.get("market") == "OTC"]
            assert otc_queries and all(p.get("exchange") == "TPEx" for p in otc_queries)
            assert all(p.get("type") in ("EQUITY", "INDEX") for p in ticker_params)
            assert all(p.get("market") not in ("ESB", "TIB") and "isOddLot" not in p for p in ticker_params)

            # Name search reaches Taiwan listing.
            found = await market.instruments.search({"query": "台積電", "markets": ["TW"]})
            assert [item["instrument"]["symbol"] for item in found["results"]][:1] == ["2330.TW"]
        finally:
            await market.close()

    run(scenario())


def test_parse_typed_six_digit_tw_etf_etn_and_zero_cross_market_regressions(tmp_path):
    # Six-digit TW prefixed codes NEVER recurse into cn_code()!
    assert parse_typed("TW:006208") == ("TW", "006208")
    assert parse_typed("TW:006205") == ("TW", "006205")
    assert parse_typed("TW:020000") == ("TW", "020000")
    assert parse_typed("TW:700001") == ("TW", "700001")
    assert parse_typed("TW:006208.tw") == ("TW", "006208.TW")
    assert parse_typed("006208.TW") == ("TW", "006208.TW")
    assert parse_typed("006201.two") == ("TW", "006201.TWO")
    assert parse_typed("2330.TW") == ("TW", "2330.TW")
    assert parse_typed("8069.two") == ("TW", "8069.TWO")
    assert parse_typed("TW:2330") == ("TW", "2330")
    assert parse_typed("2330") == (None, "2330")

    # Zero regressions for CN, HK, US, FX
    assert parse_typed("600519") == ("CN", "600519.SH")
    assert parse_typed("000001") == ("CN", "000001.SZ")
    assert parse_typed("CN:600519") == ("CN", "600519.SH")
    assert parse_typed("CN:600519.ss") == ("CN", "600519.SH")
    assert parse_typed("700.HK") == ("HK", "00700.HK")
    assert parse_typed("HK:700.hk") == ("HK", "00700.HK")
    assert parse_typed("HK:00700") == ("HK", "00700")
    assert parse_typed("AAPL") == (None, "AAPL")
    assert parse_typed("US:AAPL") == ("US", "AAPL")
    assert parse_typed("US:700001") == ("US", "700001")
    assert parse_typed("FX:USDCNY=X") == ("FX", "CNY=X")
    assert parse_typed("XAUUSD") == ("FX", "XAUUSD")
    assert market_codes("TW", "006208") == ["006208.TW", "006208.TWO"]
    assert market_codes("US", "AAPL") == ["AAPL"]

    async def scenario():
        market, _source, egress = await opened(tmp_path)
        add_tickers(egress)
        await market.instruments.load("fugle", "TW", "listings")
        try:
            etf_tw = (await market.instruments.resolve({"text": "TW:006208"}))["instrument"]
            etf_dot = (await market.instruments.resolve({"text": "006208.TW"}))["instrument"]
            etf_mkt = (await market.instruments.resolve({"text": "006208", "market": "TW"}))["instrument"]
            assert etf_tw["symbol"] == "006208.TW"
            assert etf_tw["instrumentId"] == etf_dot["instrumentId"] == etf_mkt["instrumentId"]

            otc_etf = (await market.instruments.resolve({"text": "TW:006201"}))["instrument"]
            assert otc_etf["symbol"] == "006201.TWO"

            etn = (await market.instruments.resolve({"text": "TW:020000"}))["instrument"]
            assert etn["symbol"] == "020000.TW"

            bare = await market.instruments.resolve({"text": "2330"})
            assert bare["matched"] == "code" and bare["instrument"]["symbol"] == "2330.TW"
        finally:
            await market.close()

    run(scenario())


def test_cold_start_historical_tw_resolve_and_board_upgrade_ambiguity(tmp_path, clock):
    async def scenario():
        market, _source, egress = await opened(tmp_path)
        add_tickers(egress)
        try:
            # Cold-start: catalog has NOT been loaded yet; resolve TW:2330 and TW:8069 with explicit `at`.
            resolved_tw = await market.instruments.resolve({"text": "TW:2330", "at": str(NOW)})
            assert resolved_tw["matched"] == "code"
            assert resolved_tw["instrument"]["symbol"] == "2330.TW"

            resolved_two = await market.instruments.resolve({"text": "TW:8069", "at": str(NOW)})
            assert resolved_two["matched"] == "code"
            assert resolved_two["instrument"]["symbol"] == "8069.TWO"

            # Same company upgraded from TPEx (1234.TWO) to TWSE (1234.TW) under one instrumentId: unambiguous.
            upgrade_at = local("2024-05-01")
            up_id = market.identity.upsert_listings(
                "TW",
                [{"code": "1234.TW", "name": "Upgraded Co", "assetClass": "equity", "codeFrom": str(upgrade_at)}],
                source="fugle",
            )[0]
            market.identity.set_code_periods(
                up_id,
                "TW",
                [("1234.TWO", local("2020-01-02"), upgrade_at), ("1234.TW", upgrade_at, None)],
            )
            before_up = await market.instruments.resolve({"text": "TW:1234", "at": str(local("2024-03-01"))})
            after_up = await market.instruments.resolve({"text": "TW:1234", "at": str(local("2024-06-01"))})
            assert before_up["instrument"]["instrumentId"] == up_id
            assert after_up["instrument"]["instrumentId"] == up_id

            # Two distinct active listings matching .TW and .TWO must raise ambiguous, never silently pick .TW!
            market.identity.upsert_listings(
                "TW",
                [
                    {"code": "9999.TW", "name": "Alpha TWSE", "assetClass": "equity"},
                    {"code": "9999.TWO", "name": "Beta TPEx", "assetClass": "equity"},
                ],
                source="fugle",
            )
            with pytest.raises(MarketError) as amb:
                await market.instruments.resolve({"text": "TW:9999"})
            assert amb.value.code == "ambiguous"
            assert {c["symbol"] for c in amb.value.details["candidates"]} == {"9999.TW", "9999.TWO"}
        finally:
            await market.close()

    run(scenario())


def test_identity_search_only_expands_tw_suffixes_when_tw_is_allowed(tmp_path, monkeypatch):
    from modules.market.backend import codes as codes_module

    async def scenario():
        market, _source, egress = await opened(tmp_path)
        add_tickers(egress)
        await market.instruments.load("fugle", "TW", "listings")
        market.identity.upsert_listings("US", [{"code": "AAPL", "name": "Apple Inc", "assetClass": "equity"}], source="test")
        market.identity.upsert_listings("CN", [{"code": "600519.SH", "name": "贵州茅台", "assetClass": "equity"}], source="test")
        market.identity.upsert_listings("HK", [{"code": "00700.HK", "name": "腾讯控股", "assetClass": "equity"}], source="test")
        try:
            calls: list[tuple[str, str]] = []
            real_market_codes = codes_module.market_codes

            def spy_market_codes(mkt: str, code: str) -> list[str]:
                calls.append((mkt, code))
                return real_market_codes(mkt, code)

            monkeypatch.setattr(codes_module, "market_codes", spy_market_codes)

            # Scoped non-TW searches MUST NOT trigger TW .TW/.TWO variant expansion!
            assert market.identity.search("AAPL", markets=["US"])
            assert market.identity.search("600519", markets=["CN"])
            assert market.identity.search("00700", markets=["HK"])
            market.identity.search("BTC", venues=["okx"])
            market.identity.search("BTC", asset_classes=["crypto"])
            assert calls == []

            # TW-scoped searches DO expand and find both 4-digit stocks and 6-digit ETFs at rank 0.
            tw_etf = market.identity.search("006208", markets=["TW"])
            assert tw_etf and tw_etf[0]["instrument"]["symbol"] == "006208.TW" and tw_etf[0]["rank"] == 0
            tw_stock = market.identity.search("2330", markets=["TW"])
            assert tw_stock and tw_stock[0]["instrument"]["symbol"] == "2330.TW" and tw_stock[0]["rank"] == 0
            assert ("TW", "006208") in calls and ("TW", "2330") in calls
        finally:
            await market.close()

    run(scenario())


# ── daily history, paging and null OHLC safety ─────────────────────────────


def test_fugle_daily_reads_through_planner_and_drops_null_ohlc_safely(tmp_path, clock):
    async def scenario():
        market, _source, egress = await opened(tmp_path)
        add_tickers(egress)
        days = ["2024-06-03", "2024-06-04", "2024-06-05", "2024-06-06", "2024-06-07"]
        rows = [
            {
                "date": day,
                "open": 845.0 + i * 4.0,
                "high": 850.0 + i * 4.0,
                "low": 842.0 + i * 4.0,
                "close": 846.0 + i * 4.0,
                "volume": 25_000_000 + i * 100_000,
            }
            for i, day in enumerate(days)
        ]
        # Inject null-price rows (untraded/halted or partial nulls) to verify zero TypeError & zero NaN writes.
        rows.insert(2, {"date": "2024-06-11", "open": None, "high": None, "low": None, "close": None, "volume": None})
        rows.append({"date": "2024-06-12", "open": None, "high": 870.0, "low": 860.0, "close": 865.0, "volume": 1000})

        egress.add(
            lambda url, _params: "/historical/candles/2330" in url,
            {
                "symbol": "2330",
                "type": "EQUITY",
                "exchange": "TWSE",
                "market": "TSE",
                "timeframe": "D",
                "data": rows,
                "sort": "asc",
            },
        )
        try:
            await market.instruments.load("fugle", "TW", "listings")
            tsmc = (await market.instruments.resolve({"text": "2330.TW"}))["instrument"]
            page = await market.data.read(
                {
                    "instrument": tsmc,
                    "series": series(tsmc),
                    "start": str(local("2024-06-03")),
                    "end": str(local("2024-06-15")),
                    "fill": "await",
                }
            )
            assert page["source"]["sourceId"] == "fugle"
            assert page["columns"]["time"] == [str(local(day)) for day in days]
            assert [round(float(v), 2) for v in page["columns"]["close"]] == [846.0, 850.0, 854.0, 858.0, 862.0]
            assert page["columns"]["volume"][0] == "25000000"
            assert int(page["columns"]["closeTime"][0]) == local(days[0]) + (13 * 3600 + 30 * 60) * NS
            sent = [item["params"] for item in egress.requests if "/historical/candles/2330" in item["url"]][0]
            assert (sent["timeframe"], sent["from"], sent["to"], sent["sort"]) == ("D", "2024-06-03", "2024-06-14", "asc")
        finally:
            await market.close()

    run(scenario())


def test_fugle_daily_pages_under_a_year_and_404_keeps_continuation(tmp_path, clock):
    async def scenario():
        market, source, egress = await opened(tmp_path)
        days = [
            str(day)
            for day in calendars.exchange("XTAI").schedule.index
            if "2022-01-03" <= str(day) <= "2024-06-21"
        ]

        def answer(_url, params):
            rows = [
                {"date": day, "open": 800.0, "high": 805.0, "low": 798.0, "close": 802.0, "volume": 12_000_000}
                for day in days
                if params["from"] <= day <= params["to"]
            ]
            return {"symbol": "2330", "type": "EQUITY", "exchange": "TWSE", "market": "TSE", "timeframe": "D", "data": rows}

        egress.add(lambda url, _params: "/historical/candles/2330" in url, answer)
        try:
            history = await source.history("fugle", target(), "bars", "1d", "last", local("2022-01-03"), local("2024-06-22"))
            windows = [item["params"] for item in egress.requests if "/historical/candles/2330" in item["url"]]
            assert len(windows) == 1
            assert (windows[0]["from"], windows[0]["to"]) == ("2022-01-03", "2022-12-28")
            assert history.next == local("2022-12-29")
            while True:
                span = (date.fromisoformat(windows[-1]["to"]) - date.fromisoformat(windows[-1]["from"])).days
                assert 0 <= span < 365
                if history.next is None:
                    break
                history = await source.history("fugle", target(), "bars", "1d", "last", history.next, local("2024-06-22"))
                windows = [item["params"] for item in egress.requests if "/historical/candles/2330" in item["url"]]
            assert len(windows) == 3

            # 404 on an empty span returns empty history with continuation preserved.
            egress.add(
                lambda url, _params: "/historical/candles/2330" in url,
                {"message": "Resource Not Found", "statusCode": 404},
                status=404,
            )
            missing = await source.history("fugle", target(), "bars", "1d", "last", local("2019-01-01"), local("2021-01-01"))
            assert not len(missing.columns["time"]) and missing.empty_reason == "source_has_none"
            assert missing.next == local("2019-12-27")
        finally:
            await market.close()

    run(scenario())


# ── intraday history, closing auction, non-trading-day guard & volume units ─


def test_intraday_today_lots_to_shares_and_forming_bar_excluded(tmp_path, at_open):
    async def scenario():
        market, source, egress = await opened(tmp_path)
        # TODAY is 2024-07-01T10:00:30+08:00: the 10:00 bar closes at 10:01 (> TODAY) and must be excluded.
        egress.add(
            lambda url, _params: "/intraday/candles/2412" in url,
            {
                "symbol": "2412",
                "type": "EQUITY",
                "exchange": "TWSE",
                "market": "TSE",
                "timeframe": "1",
                "data": [
                    {"date": "2024-07-01T09:00:00.000+08:00", "open": 125.0, "high": 126.0, "low": 124.5, "close": 125.5, "volume": 820},
                    {"date": "2024-07-01T09:01:00.000+08:00", "open": 125.5, "high": 126.0, "low": 125.0, "close": 125.5, "volume": 431},
                    {"date": "2024-07-01T09:02:00.000+08:00", "open": None, "high": None, "low": None, "close": None, "volume": 0},
                    {"date": "2024-07-01T09:59:00.000+08:00", "open": 126.0, "high": 126.5, "low": 125.5, "close": 126.0, "volume": 610},
                    {"date": "2024-07-01T10:00:00.000+08:00", "open": 126.0, "high": 126.5, "low": 126.0, "close": 126.5, "volume": 95},
                ],
            },
        )
        try:
            session = local("2024-07-01") + 9 * 3600 * NS
            history = await source.history(
                "fugle",
                target("2412.TW"),
                "bars",
                "1m",
                "last",
                session,
                local("2024-07-01") + (10 * 3600 + 30 * 60) * NS,
            )
            assert egress.count("/intraday/candles/2412") == 1
            assert egress.count("/historical/candles/2412") == 0
            opens = [int(v) for v in history.columns["time"]]
            assert opens == [session + offset * 60 * NS for offset in (0, 1, 59)]
            assert [int(v) for v in history.columns["volume"]] == [820_000, 431_000, 610_000]
            assert history.next is None
        finally:
            await market.close()

    run(scenario())


def test_intraday_closing_auction_fold_and_non_trading_day_guard(tmp_path, clock):
    async def scenario():
        market, source, egress = await opened(tmp_path)
        # 2024-06-28 is Friday: 13:29 bar + 13:30 closing auction fold into 13:29 slot.
        egress.add(
            lambda url, _params: "/historical/candles/2412" in url,
            {
                "symbol": "2412",
                "type": "EQUITY",
                "exchange": "TWSE",
                "market": "TSE",
                "timeframe": "1",
                "data": [
                    {"date": "2024-06-28T09:00:00.000+08:00", "open": 125.0, "high": 125.5, "low": 124.5, "close": 125.0, "volume": 500},
                    {"date": "2024-06-28T13:29:00.000+08:00", "open": 126.0, "high": 126.2, "low": 125.8, "close": 126.0, "volume": 248},
                    {"date": "2024-06-28T13:30:00.000+08:00", "open": 126.5, "high": 126.5, "low": 126.5, "close": 126.5, "volume": 4000},
                ],
            },
        )
        try:
            session = local("2024-06-28") + 9 * 3600 * NS
            close = local("2024-06-28") + (13 * 3600 + 30 * 60) * NS
            history = await source.history("fugle", target("2412.TW"), "bars", "1m", "last", session, close)
            times = [int(v) for v in history.columns["time"]]
            assert times == [session, session + 269 * 60 * NS]
            assert int(history.columns["close_time"][-1]) == close
            assert int(history.columns["volume"][-1]) == 4248 * 1000
            assert round(float(history.columns["close"][-1]), 2) == 126.5
            assert round(float(history.columns["high"][-1]), 2) == 126.5

            # Non-trading-day guard: Saturday 2024-06-29T13:30 MUST NOT fold into Friday's closing bar!
            egress.add(
                lambda url, _params: "/historical/candles/2412" in url,
                {
                    "symbol": "2412",
                    "type": "EQUITY",
                    "exchange": "TWSE",
                    "market": "TSE",
                    "timeframe": "1",
                    "data": [
                        {"date": "2024-06-28T13:29:00.000+08:00", "open": 126.0, "high": 126.0, "low": 126.0, "close": 126.0, "volume": 10},
                        {"date": "2024-06-29T13:30:00.000+08:00", "open": 127.0, "high": 127.0, "low": 127.0, "close": 127.0, "volume": 10},
                    ],
                },
            )
            with pytest.raises(MarketError) as err:
                await source.history("fugle", target("2412.TW"), "bars", "1m", "last", session, local("2024-06-30"))
            assert err.value.code == "unsupported"

            # Solo and leading 13:30 closing auction bars (illiquid stocks) must still fold into 13:29 instead of
            # dropping or failing off-grid when bar_grid starts after 13:29.
            egress.add(
                lambda url, _params: "/historical/candles/2412" in url,
                {
                    "symbol": "2412",
                    "type": "EQUITY",
                    "exchange": "TWSE",
                    "market": "TSE",
                    "timeframe": "1",
                    "data": [
                        {"date": "2024-06-28T13:30:00.000+08:00", "open": 126.5, "high": 126.5, "low": 126.5, "close": 126.5, "volume": 50},
                    ],
                },
            )
            solo = await source.history("fugle", target("2412.TW"), "bars", "1m", "last", session, close)
            assert [int(v) for v in solo.columns["time"]] == [session + 269 * 60 * NS]
            assert int(solo.columns["volume"][0]) == 50_000

            egress.add(
                lambda url, _params: "/historical/candles/2412" in url,
                {
                    "symbol": "2412",
                    "type": "EQUITY",
                    "exchange": "TWSE",
                    "market": "TSE",
                    "timeframe": "1",
                    "data": [
                        {"date": "2024-06-28T13:30:00.000+08:00", "open": 126.5, "high": 126.5, "low": 126.5, "close": 126.5, "volume": 50},
                        {"date": "2024-07-01T09:00:00.000+08:00", "open": 127.0, "high": 127.0, "low": 127.0, "close": 127.0, "volume": 30},
                    ],
                },
            )
            leading = await source.history("fugle", target("2412.TW"), "bars", "1m", "last", session, local("2024-07-02"))
            assert [int(v) for v in leading.columns["time"]] == [
                session + 269 * 60 * NS,
                local("2024-07-01") + 9 * 3600 * NS,
            ]
        finally:
            await market.close()

    run(scenario())


def test_index_intraday_preserves_traded_amount_and_folds_auction_without_1325_bar(tmp_path, clock):
    async def scenario():
        market, _source, egress = await opened(tmp_path)
        add_tickers(egress)
        rows = [
            {"date": "2024-06-28T09:00:00.000+08:00", "open": 22000.0, "high": 22050.0, "low": 21950.0, "close": 22010.0, "volume": 1234567890},
            {"date": "2024-06-28T13:20:00.000+08:00", "open": 22010.0, "high": 22060.0, "low": 22000.0, "close": 22040.0, "volume": 2345678901},
            # Closing auction at 13:30 with no 13:25 bar folds cleanly into the 13:25-13:30 slot.
            {"date": "2024-06-28T13:30:00.000+08:00", "open": 22100.0, "high": 22120.0, "low": 22090.0, "close": 22110.0, "volume": 9999999999},
        ]
        egress.add(
            lambda url, _params: "/historical/candles/IX0001" in url,
            {"symbol": "IX0001", "type": "INDEX", "exchange": "TWSE", "market": "TSE", "timeframe": "5", "data": rows},
        )
        try:
            await market.instruments.load("fugle", "TW", "listings")
            index = (await market.instruments.resolve({"text": "IX0001.TW"}))["instrument"]
            start = local("2024-06-28") + 9 * 3600 * NS
            close = local("2024-06-28") + (13 * 3600 + 30 * 60) * NS
            page = await market.data.read(
                {"instrument": index, "series": series(index, "5m"), "start": str(start), "end": str(close), "fill": "await"}
            )
            assert page["source"]["sourceId"] == "fugle"
            assert [int(v) for v in page["columns"]["time"]] == [
                start,
                local("2024-06-28") + (13 * 3600 + 20 * 60) * NS,
                local("2024-06-28") + (13 * 3600 + 25 * 60) * NS,
            ]
            assert int(page["columns"]["closeTime"][-1]) == close
            # Index volume is TWD traded amount, never multiplied by 1,000.
            assert [float(v) for v in page["columns"]["volume"]] == [1234567890.0, 2345678901.0, 9999999999.0]
        finally:
            await market.close()

    run(scenario())


# ── quotes (microsecond -> nanosecond conversion!) ─────────────────────────


def test_quotes_convert_microsecond_last_updated_to_nanoseconds_and_handle_fallbacks(tmp_path):
    async def scenario():
        market, source, egress = await opened(tmp_path)
        # Real Fugle API returns 16-digit Unix microseconds (2026-12-08T13:30:00+08:00 = 1796707800000000 us).
        egress.add(
            lambda url, _params: "/intraday/quote/2330" in url,
            {
                "date": "2026-12-08",
                "type": "EQUITY",
                "exchange": "TWSE",
                "market": "TSE",
                "symbol": "2330",
                "previousClose": 2140,
                "closePrice": 2140,  # stale prior close during session
                "lastPrice": 2130,
                "change": -10,
                "changePercent": -0.47,
                "bids": [{"price": 2130, "size": 337}],
                "asks": [{"price": 2135, "size": 27}],
                "lastUpdated": 1796707800000000,
            },
        )
        # Index quote omits lastPrice, falls back to closePrice; zero bid/ask stay None.
        egress.add(
            lambda url, _params: "/intraday/quote/IX0001" in url,
            {
                "date": "2026-12-08",
                "type": "INDEX",
                "exchange": "TWSE",
                "market": "TSE",
                "symbol": "IX0001",
                "previousClose": 38886.28,
                "closePrice": 38976.81,
                "change": 90.53,
                "changePercent": 0.23,
                "closeTime": 1796707800000000,
                "lastUpdated": 1796707800000000,
            },
        )
        # Stock before first trade: lastPrice=0 and market-order 0 bid/ask.
        egress.add(
            lambda url, _params: "/intraday/quote/8069" in url,
            {
                "date": "2026-12-08",
                "type": "EQUITY",
                "exchange": "TPEx",
                "market": "OTC",
                "symbol": "8069",
                "previousClose": 119,
                "closePrice": 127,
                "lastPrice": 0,
                "bids": [{"price": 0, "size": 5}],
                "asks": [{"price": 0, "size": 6}],
                "lastUpdated": 1796707800123456,
            },
        )
        try:
            t_tsmc = target("2330.TW", "equity")
            t_idx = Target({**record("IX0001.TW", "index"), "instrumentId": "vi2_" + "4" * 32}, [])
            t_otc = Target({**record("8069.TWO", "equity"), "instrumentId": "vi2_" + "5" * 32}, [])
            answers = await source.quotes("fugle", [t_tsmc, t_idx, t_otc], "rolling_24h")

            q_tsmc = answers[t_tsmc.instrument["instrumentId"]]["quote"]
            assert (q_tsmc["price"], q_tsmc["last"]) == ("2130", "2130")
            assert (q_tsmc["bid"], q_tsmc["ask"]) == ("2130", "2135")
            assert (q_tsmc["change"], q_tsmc["changePercent"]) == ("-10", "-0.47")
            assert q_tsmc["changeBasis"] == "previous_session_close" and q_tsmc["delayed"] is False
            assert q_tsmc["asOf"] == "1796707800000000000"
            dt = datetime.fromtimestamp(int(q_tsmc["asOf"]) / 1e9, UTC)
            assert dt.year == 2026 and dt.month == 12 and dt.day == 8

            q_idx = answers[t_idx.instrument["instrumentId"]]["quote"]
            assert q_idx["price"] == "38976.81" and q_idx["asOf"] == "1796707800000000000"

            q_otc = answers[t_otc.instrument["instrumentId"]]["quote"]
            assert q_otc["price"] == "127" and (q_otc["bid"], q_otc["ask"]) == (None, None)
            assert q_otc["asOf"] == "1796707800123456000"
        finally:
            await market.close()

    run(scenario())


# ── auth, 403 JSON vs WAF HTML, 429 cooldown, RPM, admin conformance test ──


def test_missing_key_403_json_vs_waf_html_and_429_rate_limit(tmp_path, clock):
    async def scenario():
        market, source, egress = await opened(tmp_path, configure=False)
        try:
            # 1. Missing key -> unauthorized, secret never leaked
            assert source.key_configured is False
            assert market.admin.row("fugle")["state"] == "not_configured"
            with pytest.raises(MarketError) as no_key:
                await market.registry.call(
                    "fugle", "history", target(), "bars", "1d", "last", local("2024-06-03"), local("2024-06-22")
                )
            assert no_key.value.code == "unauthorized" and KEY not in no_key.value.message

            await market.admin.configure("fugle", {"apiKey": KEY}, allow_secrets=True)

            # 2. Cloudflare/WAF HTML 403 -> transient source_unavailable, does NOT poison rejected="unsubscribed"
            egress.add(
                lambda url, _params: "/historical/candles/2330" in url,
                "<html><title>403 Forbidden</title>Cloudflare</html>",
                status=403,
            )
            with pytest.raises(MarketError) as waf:
                await market.registry.call(
                    "fugle", "history", target(), "bars", "1d", "last", local("2024-06-03"), local("2024-06-22")
                )
            assert waf.value.code == "source_unavailable" and waf.value.status == 403
            assert market.registry.entry("fugle").rejected is None
            assert market.admin.row("fugle")["state"] == "failing"

            # 3. Fugle API JSON 403 -> forbidden + unsubscribed, localized accurately (NOT region block!)
            egress.add(
                lambda url, _params: "/historical/candles/2330" in url,
                {"message": "Forbidden", "statusCode": 403},
                status=403,
            )
            with pytest.raises(MarketError) as plan:
                await market.registry.call(
                    "fugle", "history", target(), "bars", "1d", "last", local("2024-06-03"), local("2024-06-22")
                )
            assert plan.value.code == "forbidden" and plan.value.status == 403
            assert plan.value.details["reason"] == "unsubscribed"
            row = market.admin.row("fugle")
            assert row["state"] == "unsubscribed"
            assert "paid plan" in row["problem"]["message"]
            assert "region" not in row["problem"]["message"]

            # 4. 429 rate limit on quotes cools the gate & propagates (while 404 stays per-symbol)
            await market.admin.configure("fugle", {"apiKey": KEY, "requestsPerMinute": 30}, allow_secrets=True)
            assert source.rpm == 30 and market.registry.entry("fugle").gate.rpm == 30
            with pytest.raises(MarketError) as bad_rpm:
                await market.admin.configure("fugle", {"requestsPerMinute": 0}, allow_secrets=False)
            assert bad_rpm.value.code == "invalid_input"

            egress.add(
                lambda url, _params: "/intraday/quote/2330" in url,
                {"message": "Rate limit exceeded", "statusCode": 429},
                status=429,
                headers={"Retry-After": "60"},
            )
            with pytest.raises(MarketError) as limited:
                await market.registry.call("fugle", "quotes", [target()], "rolling_24h")
            assert limited.value.code == "rate_limited"
            assert limited.value.retry_at == NOW + 60 * NS
            assert market.registry.entry("fugle").gate.cool_until == NOW + 60 * NS
            assert market.admin.row("fugle")["state"] == "rate_limited"

            # 5. Non-dict JSON payload becomes source_unavailable (unreadable_json), never AttributeError.
            market.registry.entry("fugle").gate.cool_until = 0
            egress.add(lambda url, _params: "/historical/candles/2330" in url, ["unexpected", "list"])
            with pytest.raises(MarketError) as bad_json:
                await source.history("fugle", target(), "bars", "1d", "last", local("2024-06-03"), local("2024-06-22"))
            assert bad_json.value.code == "source_unavailable"
            assert (bad_json.value.details or {}).get("reason") == "unreadable_json"
        finally:
            await market.close()

    run(scenario())


def test_localize_problem_zh_cn_does_not_misclassify_generic_connection_messages():
    from talyx_sdk import i18n as sdk_i18n

    # Regression guard for network._msg_matches(): zh-CN must require ALL template segments, not ANY segment,
    # otherwise messages containing "连接" get rewritten to "Proxy connection failed...".
    prev_files, prev_platform, prev_lang = dict(sdk_i18n._files), dict(sdk_i18n._platform_files), sdk_i18n.language()
    try:
        sdk_i18n.configure({"zh-CN": Path(__file__).parents[2] / "modules/market/locales/zh-CN.json"}, "en")
        unrelated = {
            "code": "source_unavailable",
            "sourceId": "mt5",
            "status": None,
            "message": "MetaTrader 5 与券商服务器断开连接",
        }
        assert localize_problem(unrelated, ui_language="en") == "MetaTrader 5 与券商服务器断开连接"

        proxy_without_label = {
            "code": "source_unavailable",
            "sourceId": "fugle",
            "status": None,
            "message": "连接 Fugle 的代理失败，请检查「设置 → 网络」中的本地代理配置。",
        }
        assert "Proxy connection failed for Fugle" in localize_problem(proxy_without_label, ui_language="en")

        proxy_with_label = {
            "code": "source_unavailable",
            "sourceId": "fugle",
            "status": None,
            "message": "无法通过代理 http://127.0.0.1:7890 连接 Fugle，请检查「设置 → 网络」中的本地代理配置。",
        }
        assert "Proxy connection failed for Fugle" in localize_problem(proxy_with_label, ui_language="en")

        paid_zh = {
            "code": "forbidden",
            "sourceId": "fugle",
            "status": 403,
            "message": "Fugle 需要付费套餐",
        }
        assert localize_problem(paid_zh, ui_language="en") == "Fugle needs a paid plan"
    finally:
        sdk_i18n.configure(prev_files, prev_lang, prev_platform)


def test_admin_conformance_test_passes_for_fugle(tmp_path, clock):
    async def scenario():
        market, _source, egress = await opened(tmp_path)
        egress.add(
            lambda url, _params: "/historical/candles/2330" in url,
            {
                "symbol": "2330",
                "type": "EQUITY",
                "exchange": "TWSE",
                "market": "TSE",
                "timeframe": "1",
                "data": [
                    {"date": "2024-06-28T09:00:00.000+08:00", "open": 960.0, "high": 965.0, "low": 958.0, "close": 962.0, "volume": 120},
                    {"date": "2024-06-28T09:01:00.000+08:00", "open": 962.0, "high": 966.0, "low": 961.0, "close": 965.0, "volume": 95},
                ],
            },
        )
        egress.add(
            lambda url, _params: "/intraday/candles/2330" in url,
            {
                "symbol": "2330",
                "type": "EQUITY",
                "exchange": "TWSE",
                "market": "TSE",
                "timeframe": "1",
                "data": [
                    {"date": "2024-07-02T09:00:00.000+08:00", "open": 970.0, "high": 972.0, "low": 968.0, "close": 971.0, "volume": 80},
                ],
            },
        )
        egress.add(
            lambda url, _params: "/candles/ZZZZQ" in url,
            {"message": "Resource Not Found", "statusCode": 404},
            status=404,
        )
        try:
            result = await market.admin.test("fugle")
            assert result["unreachable"] is None
            assert result["failed"] == [], result["failed"]
            assert result["passed"] >= 7
        finally:
            await market.close()

    run(scenario())
