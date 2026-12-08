"""Wave 3 Block 4 unit tests — IntelStore, retention, 3-gram dedup, exact coin linking,
real local sample replay over local HTTP server, board parsers, HK treemap, and public events contract."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

from modules.market.backend.app import Market
from modules.market.backend.board_data import (
    complete_industry_name,
    is_non_theme_concept,
    parse_eastmoney_boards,
    parse_eastmoney_hk_list,
    parse_eastmoney_limit_pool,
)
from modules.market.backend.common import DAY_NS, NS, now_ns
from modules.market.backend.intel import (
    IntelStore,
    parse_crypto_exchange_announcements,
    parse_eastmoney_filings,
    parse_eastmoney_financial_summary,
    parse_eastmoney_live_news,
    parse_forexfactory_calendar,
    parse_hkex_filings,
    parse_hkex_stock_map,
    parse_nasdaq_earnings,
    parse_rss_feed,
    parse_sec_submissions,
    parse_sina_live_news,
    parse_wscn_calendar,
    parse_wscn_lives,
    title_similarity,
)
from modules.market.backend.store import SeriesKey


class _LocalReplayServer:
    """Zero-network local HTTP server serving static payloads and recording request headers."""

    def __init__(self, routes: dict[str, tuple[int, str, bytes]]) -> None:
        self.routes = routes
        self.headers_seen: dict[str, dict[str, str]] = {}
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                path = self.path.split("?")[0]
                parent.headers_seen[path] = {k.lower(): v for k, v in self.headers.items()}
                if path not in parent.routes:
                    self.send_response(404)
                    self.end_headers()
                    return
                code, ctype, body = parent.routes[path]
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _LocalReplayServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


# ── 1. Tiered retention in intel.sqlite + 3-gram dedup vs distinct filings ────


def test_intel_store_tiered_retention_and_dedup(tmp_path):
    store = IntelStore(tmp_path / "intel.sqlite")
    try:
        now = now_ns()
        old = now - 120 * DAY_NS  # 120 days ago (> 90d threshold)

        items = [
            {
                "kind": "news",
                "provider": "wscn",
                "externalId": "old_flash_1",
                "title": "Global equities drift lower in quiet session",
                "eventTimeNs": old,
                "publishedAtNs": old,
                "instrumentId": None,
                "coin": None,
            },
            {
                "kind": "news",
                "provider": "wscn",
                "externalId": "new_flash_1",
                "title": "Tech shares rally on chip demand",
                "eventTimeNs": now - 10 * DAY_NS,
                "publishedAtNs": now - 10 * DAY_NS,
                "instrumentId": None,
                "coin": None,
            },
            {
                "kind": "filing",
                "provider": "sec_edgar",
                "externalId": "0000320193-25-000001",
                "title": "AAPL Form 10-K Annual Report",
                "eventTimeNs": old,
                "publishedAtNs": old,
                "instrumentId": "us:AAPL",
                "symbol": "AAPL",
                "coin": None,
            },
            {
                "kind": "announcement",
                "provider": "binance_announcements",
                "externalId": "bn-123",
                "title": "Binance Will List SOL Perpetual",
                "eventTimeNs": old,
                "publishedAtNs": old,
                "instrumentId": None,
                "coin": "SOL",
            },
            {
                "kind": "macro",
                "provider": "forexfactory",
                "externalId": "ff-cpi-1",
                "title": "US CPI YoY",
                "eventTimeNs": old,
                "publishedAtNs": old,
                "importance": 3,
            },
            {
                "kind": "earnings",
                "provider": "nasdaq_earnings",
                "externalId": "AAPL:2025-01-30",
                "title": "Apple Inc (AAPL) Q1 Earnings",
                "eventTimeNs": old,
                "publishedAtNs": old,
                "symbol": "AAPL",
            },
        ]
        res = store.upsert_many(items)
        assert res["inserted"] == 6

        purged = store.purge_expired(now_timestamp_ns=now)
        assert purged == 1

        remaining = store.query(limit=50)
        rem_ids = {r["externalId"] for r in remaining}
        assert "old_flash_1" not in rem_ids
        assert {"new_flash_1", "0000320193-25-000001", "bn-123", "ff-cpi-1", "AAPL:2025-01-30"} <= rem_ids

        # 15-min window normalized 3-gram similarity >= 0.75 dedup for flashes
        t1 = now - 60 * NS
        t2 = t1 + 5 * 60 * NS
        a = "Federal Reserve holds benchmark interest rate steady at 4.50 percent"
        b = "Federal Reserve holds benchmark interest rate steady at 4.50 percent!"
        assert title_similarity(a, b) >= 0.75

        store.upsert_many([
            {"kind": "news", "provider": "wscn", "externalId": "f-a", "title": a, "eventTimeNs": t1, "publishedAtNs": t1},
            {"kind": "news", "provider": "sina_live", "externalId": "f-b", "title": b, "eventTimeNs": t2, "publishedAtNs": t2},
        ])
        flashes = [r for r in store.query(kinds=["news"], limit=50) if "Federal Reserve holds" in r["title"]]
        assert len(flashes) == 1
        assert set(flashes[0]["meta"].get("sources") or []) >= {"wscn", "sina_live"}

        # Official filings NEVER merge by title
        store.upsert_many([
            {"kind": "filing", "provider": "sec_edgar", "externalId": "acc-1", "title": "Quarterly Report Form 10-Q", "eventTimeNs": t1, "publishedAtNs": t1, "instrumentId": "us:AAPL"},
            {"kind": "filing", "provider": "sec_edgar", "externalId": "acc-2", "title": "Quarterly Report Form 10-Q", "eventTimeNs": t2, "publishedAtNs": t2, "instrumentId": "us:AAPL"},
        ])
        filings = [r for r in store.query(kinds=["filing"], limit=50) if "Quarterly Report Form 10-Q" in r["title"]]
        assert len(filings) == 2
    finally:
        store.close()


# ── 2. Exact crypto exchange coin linking vs media RSS never guessing ─────────


def test_crypto_exact_coin_linking_and_rss_never_guesses(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            iid_sol = market.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance",
                    "symbol": "SOLUSDT",
                    "displaySymbol": "SOL/USDT",
                    "venueSymbol": "SOLUSDT",
                    "name": "Solana",
                    "base": "SOL",
                    "quote": "USDT",
                    "marketType": "spot",
                    "assetClass": "crypto",
                    "active": True,
                }],
            )[0]
            iid_btc = market.identity.upsert_contracts(
                "okx",
                [{
                    "venueId": "okx",
                    "symbol": "BTCUSDT",
                    "displaySymbol": "BTC/USDT",
                    "venueSymbol": "BTC-USDT",
                    "name": "Bitcoin",
                    "base": "BTC",
                    "quote": "USDT",
                    "marketType": "spot",
                    "assetClass": "crypto",
                    "active": True,
                }],
            )[0]

            bn_tokens = market.intel.venue_catalog_tokens("binance")
            okx_tokens = market.intel.venue_catalog_tokens("okx")
            bybit_tokens = market.intel.venue_catalog_tokens("bybit")

            bn_items = parse_crypto_exchange_announcements(
                "binance",
                {
                    "data": {
                        "catalogs": [
                            {
                                "articles": [
                                    {"id": 101, "code": "c1", "title": "Binance Will List SOLUSDT Margin Pair", "releaseDate": 1735689600000},
                                    {"id": 102, "code": "c2", "title": "Binance Maintenance Notice for FAKECOINUSDT", "releaseDate": 1735689600000},
                                ]
                            }
                        ]
                    }
                },
                bn_tokens,
            )
            okx_items = parse_crypto_exchange_announcements(
                "okx",
                {"data": [{"details": [{"title": "OKX to list BTC-USDT perpetual upgrade", "pTime": "1735689600000", "url": "https://okx.com/1"}]}]},
                okx_tokens,
            )
            bybit_items = parse_crypto_exchange_announcements(
                "bybit",
                {"result": {"list": [{"title": "Bybit System Upgrade", "dateTimestamp": 1735689600000, "url": "https://bybit.com/1"}]}},
                bybit_tokens,
            )
            rss_xml = """<?xml version="1.0"?>
            <rss version="2.0"><channel><title>CoinDesk</title>
              <item><title>SOL and BTC surge 12% after ETF inflows</title><link>https://coindesk.com/a1</link><pubDate>Wed, 01 Jan 2025 12:00:00 GMT</pubDate></item>
            </channel></rss>"""
            rss_items = parse_rss_feed(rss_xml, provider="coindesk")

            market.intel.store.upsert_many(bn_items + okx_items + bybit_items + rss_items)
            all_rows = market.intel.store.query(limit=50)
            by_ext = {r["externalId"]: r for r in all_rows}

            assert by_ext["101"]["coin"] == "SOL"
            assert by_ext["101"]["instrumentId"] == iid_sol
            assert by_ext["102"]["coin"] is None
            assert by_ext["102"]["instrumentId"] is None

            okx_row = [r for r in all_rows if r["provider"] == "okx_announcements"][0]
            assert okx_row["coin"] == "BTC"
            assert okx_row["instrumentId"] == iid_btc

            rss_row = [r for r in all_rows if r["provider"] == "coindesk"][0]
            assert rss_row["coin"] == "SOL"
            assert rss_row["instrumentId"] is None
            assert rss_row["symbol"] is None
        finally:
            await market.close()

    asyncio.run(run())


# ── 3. Language-based per-provider flash switches ─────────────────────────────


def test_provider_switches_default_by_ui_language(tmp_path):
    store = IntelStore(tmp_path / "intel.sqlite")
    try:
        zh_sw = {p["id"]: p["enabled"] for p in store.provider_switches("zh-CN")}
        en_sw = {p["id"]: p["enabled"] for p in store.provider_switches("en")}
        assert zh_sw["wscn"] is True
        assert zh_sw["eastmoney_live"] is True
        assert zh_sw["cnbc"] is False
        assert en_sw["cnbc"] is True
        assert "yahoo_news" not in en_sw
        assert en_sw["wscn"] is False
        assert en_sw["eastmoney_live"] is False
    finally:
        store.close()


# ── 4. Real local samples replayed over local fake HTTP server ────────────────


def test_board_and_intel_parsers_replay_via_local_http():
    ind_payload = {"data": {"diff": [
        {"f12": f"BK04{i:02d}", "f14": name, "f2": 1000 + i, "f3": 1.2, "f6": 2e10, "f104": 30, "f105": 10, "f128": "龙头", "f136": 2.0, "f140": "600001", "f141": 1}
        for i, name in enumerate(["化学制药", "房地产开发", "银行", "半导体", "软件开发", "证券"])
    ]}}
    con_payload = {"data": {"diff": [
        {"f12": "BK0900", "f14": "人工智能", "f2": 2000, "f3": 3.2, "f6": 5e10, "f104": 80, "f105": 20},
        {"f12": "BK0901", "f14": "昨日涨停", "f2": 1000, "f3": 2.0, "f6": 1e10, "f104": 10, "f105": 5},
    ]}}
    zt_payload = {"data": {"pool": [
        {"c": "000001", "m": 0, "n": "平安银行", "p": 12500, "zdp": 10.0, "amount": 3e9, "lbc": 2, "hybk": "化学制药"},
        {"c": "000002", "m": 0, "n": "万科A", "p": 9800, "zdp": 10.0, "amount": 2e9, "lbc": 1, "hybk": "房地产开"},
    ]}}
    hk_payload = {"data": {"total": 2, "diff": [
        {"f12": "00700", "f14": "腾讯控股", "f2": 410.0, "f3": 2.1, "f6": 8e9, "f100": "软件服务"},
        {"f12": "09988", "f14": "阿里巴巴", "f2": 95.0, "f3": 1.5, "f6": 5e9, "f100": "电子商贸"},
    ]}}
    em_filings_payload = {"data": {"list": [
        {"art_code": "AN20261202001", "title_ch": "2026年年度业绩预告", "notice_date": "2026-12-02 18:00:00",
         "codes": [{"stock_code": "000001", "market_code": "0"}], "columns": [{"column_name": "业绩预告"}]},
    ]}}
    em_live_payload = {"data": {"fastNewsList": [
        {"code": "EM001", "title": "央行开展逆回购操作", "summary": "【央行开展逆回购操作】央行今日开展1000亿元7天期逆回购操作。", "showTime": "2026-12-02 09:20:00", "titleColor": 1},
    ]}}
    sina_live_payload = {"result": {"data": {"feed": {"list": [
        {"id": "SINA001", "rich_text": "【在岸人民币收升】在岸人民币兑美元收报7.1200元。", "create_time": "2026-12-02 16:30:00", "tag": [{"name": "焦点"}]},
    ]}}}}
    wscn_live_payload = {"data": {"items": [
        {"id": 1001, "title": "美联储会议纪要", "content_text": "美联储官员普遍认为利率处于限制性区间。", "display_time": 1796238000},
    ]}}
    wscn_macro_payload = {"data": {"items": [
        {"id": 2001, "title": "美国11月CPI同比", "country": "美国", "country_id": "US", "importance": 3, "public_date": 1796238000, "actual": "2.7", "forecast": "2.7", "previous": "2.6", "unit": "%", "calendar_type": "FD"},
    ]}}
    cc_rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>ChainCatcher</title>
      <item><title>ETH Layer2 TVL hits record high</title><link>https://chaincatcher.com/a1</link><pubDate>Wed, 02 Dec 2026 10:00:00 GMT</pubDate></item>
    </channel></rss>"""

    routes = {
        "/em_limit_up": (200, "application/json", json.dumps(zt_payload).encode("utf-8")),
        "/em_boards_ind": (200, "application/json", json.dumps(ind_payload).encode("utf-8")),
        "/em_boards_con": (200, "application/json", json.dumps(con_payload).encode("utf-8")),
        "/em_hk_list": (200, "application/json", json.dumps(hk_payload).encode("utf-8")),
        "/em_filings": (200, "application/json", json.dumps(em_filings_payload).encode("utf-8")),
        "/em_live": (200, "application/json", json.dumps(em_live_payload).encode("utf-8")),
        "/sina_live": (200, "application/json", json.dumps(sina_live_payload).encode("utf-8")),
        "/wscn_live": (200, "application/json", json.dumps(wscn_live_payload).encode("utf-8")),
        "/wscn_macro": (200, "application/json", json.dumps(wscn_macro_payload).encode("utf-8")),
        "/chaincatcher_rss": (200, "application/xml", cc_rss_xml),
    }

    with _LocalReplayServer(routes) as srv, httpx.Client() as client:
        ind_boards = parse_eastmoney_boards(client.get(f"{srv.base_url}/em_boards_ind").json(), kind="industry")
        assert len(ind_boards) == 6
        ind_names = [b["name"] for b in ind_boards]

        con_boards = parse_eastmoney_boards(client.get(f"{srv.base_url}/em_boards_con").json(), kind="concept")
        assert [b["name"] for b in con_boards] == ["人工智能"]
        for b in con_boards:
            assert not is_non_theme_concept(b["name"]), f"Non-theme leaked: {b['name']}"

        zt_rows = parse_eastmoney_limit_pool(client.get(f"{srv.base_url}/em_limit_up").json(), full_industries=ind_names)
        assert len(zt_rows) == 2
        assert all(0.5 < r["price"] < 5000.0 for r in zt_rows)
        assert complete_industry_name("化学制药", ind_names) == "化学制药"
        assert complete_industry_name("房地产开", ["房地产开发", "银行"]) == "房地产开发"

        hk_parsed = parse_eastmoney_hk_list(client.get(f"{srv.base_url}/em_hk_list").json())
        assert hk_parsed["total"] == 2
        assert len(hk_parsed["mapGroups"]) >= 2
        assert len(hk_parsed["rows"]) == 2

        em_filings = parse_eastmoney_filings(client.get(f"{srv.base_url}/em_filings").json(), code_to_id={"000001": "cn:000001"})
        assert len(em_filings) == 1 and em_filings[0]["kind"] == "filing"

        em_live = parse_eastmoney_live_news(client.get(f"{srv.base_url}/em_live").json())
        assert len(em_live) == 1 and em_live[0]["kind"] == "news"

        sina_live = parse_sina_live_news(client.get(f"{srv.base_url}/sina_live").json())
        assert len(sina_live) == 1

        wscn_live = parse_wscn_lives(client.get(f"{srv.base_url}/wscn_live").json())
        assert len(wscn_live) == 1

        wscn_macro = parse_wscn_calendar(client.get(f"{srv.base_url}/wscn_macro").json())
        assert len(wscn_macro) == 1 and wscn_macro[0]["kind"] in ("macro", "central_bank")

        cc_rss = parse_rss_feed(client.get(f"{srv.base_url}/chaincatcher_rss").text, provider="chaincatcher")
        assert len(cc_rss) == 1
        assert all(it["instrumentId"] is None and it["symbol"] is None for it in cc_rss)

# ── 5. Nasdaq earnings, ForexFactory, SEC EDGAR, HKEXnews, CNINFO, EM financials ─


def test_global_intel_parsers_and_nasdaq_headers():
    nasdaq_body = json.dumps({
        "data": {
            "rows": [
                {
                    "symbol": "AAPL",
                    "name": "Apple Inc.",
                    "time": "time-after-hours",
                    "epsForecast": "$2.35",
                    "lastYearEPS": "$2.18",
                    "fiscalQuarterEnding": "Dec/2025",
                    "marketCap": "$3.5T",
                }
            ]
        }
    }).encode("utf-8")

    with _LocalReplayServer({"/api/calendar/earnings": (200, "application/json", nasdaq_body)}) as srv:
        with httpx.Client() as client:
            r = client.get(
                f"{srv.base_url}/api/calendar/earnings?date=2026-01-30",
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                    "Referer": "https://www.nasdaq.com/",
                },
            )
            assert srv.headers_seen["/api/calendar/earnings"]["referer"] == "https://www.nasdaq.com/"
            assert "mozilla" in srv.headers_seen["/api/calendar/earnings"]["user-agent"].lower()
            earn = parse_nasdaq_earnings(r.json(), report_date="2026-01-30")
            assert len(earn) == 1
            assert earn[0]["symbol"] == "AAPL"
            assert earn[0]["forecast"] == "$2.35"

    ff = parse_forexfactory_calendar([
        {"title": "FOMC Statement", "country": "USD", "date": "2026-01-28T19:00:00Z", "impact": "High", "forecast": "4.25%", "previous": "4.50%"},
        {"title": "Core CPI m/m", "country": "USD", "date": "2026-01-15T13:30:00Z", "impact": "High", "forecast": "0.3%", "previous": "0.3%"},
    ])
    assert len(ff) == 2
    assert ff[0]["kind"] == "central_bank" and ff[0]["importance"] == 3
    assert ff[1]["kind"] == "macro"

    sec = parse_sec_submissions(
        {
            "cik": "320193",
            "filings": {
                "recent": {
                    "accessionNumber": ["0000320193-25-000010"],
                    "form": ["10-Q"],
                    "acceptanceDateTime": ["2025-05-02T20:14:32.000Z"],
                    "filingDate": ["2025-05-02"],
                    "primaryDocument": ["aapl-20250329.htm"],
                    "primaryDocDescription": ["Form 10-Q"],
                }
            },
        },
        symbol="AAPL",
    )
    assert len(sec) == 1
    assert sec[0]["provider"] == "sec_edgar"
    assert sec[0]["eventTimeNs"] == int(datetime(2025, 5, 2, 20, 14, 32, tzinfo=UTC).timestamp()) * NS

    hk_map = parse_hkex_stock_map([{"c": "00700", "i": 1020}, {"c": "09988", "i": 9988}])
    assert hk_map["00700"] == "1020"
    hk_filings = parse_hkex_filings(
        {
            "result": json.dumps([
                {
                    "NEWS_ID": "112233",
                    "STOCK_CODE": "00700",
                    "TITLE": "Annual Results Announcement",
                    "DATE_TIME": "20/03/2026 17:15",
                    "FILE_LINK": "/listedco/listconews/sehk/2026/0320/doc.pdf",
                }
            ])
        },
        code_to_id={"00700": "hk:00700"},
    )
    assert len(hk_filings) == 1
    assert hk_filings[0]["provider"] == "hkexnews"

    fin_cn = parse_eastmoney_financial_summary(
        {
            "result": {
                "data": [
                    {
                        "REPORT_DATE": "2025-09-30 00:00:00",
                        "TOTAL_OPERATE_INCOME": 120_000_000_000,
                        "PARENT_NETPROFIT": 38_000_000_000,
                        "TOTAL_OPERATE_INCOME_YOY": 8.2,
                        "PARENT_NETPROFIT_YOY": 11.4,
                        "BASIC_EPS": 1.95,
                        "ROEJQ": 12.1,
                    }
                ]
            }
        },
        market="CN",
        period_scope="cumulative",
    )
    assert fin_cn[0]["periodScope"] == "cumulative"
    assert fin_cn[0]["revenue"] == 120_000_000_000
    fin_q = parse_eastmoney_financial_summary(
        {"result": {"data": [{"REPORT_DATE": "2025-09-30", "TOTAL_OPERATE_INCOME": 40_000_000_000}]}},
        market="CN",
        period_scope="single_quarter",
    )
    assert fin_q[0]["periodScope"] == "single_quarter"


# ── 6. Public market.read_events & market.read_event_body (bounded LRU cache) ─


def test_public_read_events_and_body_cache(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            iid = market.identity.upsert_listings(
                "US",
                [{"code": "AAPL", "name": "Apple Inc", "currency": "USD", "active": True}],
                source="test",
            )[0]
            ex1 = int(datetime(2025, 2, 10, tzinfo=UTC).timestamp()) * NS
            ex2 = int(datetime(2025, 2, 15, tzinfo=UTC).timestamp()) * NS
            market.actions.write(
                iid,
                [
                    {"exDate": ex1, "kind": "cash_dividend", "amount": 0.25, "currency": "USD"},
                    {"exDate": ex2, "kind": "split", "ratio": 2.0},
                ],
                start=ex1 - 5 * DAY_NS,
                end=ex2 + 5 * DAY_NS,
                source="test",
                revision=1,
            )
            t_ev = int(datetime(2025, 2, 12, 21, 0, tzinfo=UTC).timestamp()) * NS
            with _LocalReplayServer({"/article/1": (200, "text/html", b"<html><body><h1>Filing Body</h1><p>Revenue up 12%.</p></body></html>")}) as srv:
                market.intel.public_body_only = False
                market.intel.store.upsert_many([
                    {
                        "kind": "earnings",
                        "provider": "nasdaq_earnings",
                        "externalId": "AAPL:2025-02-12",
                        "title": "Apple Q1 Earnings",
                        "eventTimeNs": t_ev,
                        "publishedAtNs": t_ev,
                        "symbol": "AAPL",
                        "instrumentId": iid,
                        "actual": "$2.40",
                        "forecast": "$2.35",
                        "importance": 2,
                    },
                    {
                        "kind": "filing",
                        "provider": "sec_edgar",
                        "externalId": "sec-aapl-1",
                        "title": "Form 8-K",
                        "eventTimeNs": t_ev + 3600 * NS,
                        "publishedAtNs": t_ev + 3600 * NS,
                        "symbol": "AAPL",
                        "instrumentId": iid,
                        "url": f"{srv.base_url}/article/1",
                        "importance": 2,
                    },
                    {
                        "kind": "macro",
                        "provider": "forexfactory",
                        "externalId": "ff-cpi",
                        "title": "US CPI YoY",
                        "eventTimeNs": t_ev + 7200 * NS,
                        "publishedAtNs": t_ev + 7200 * NS,
                        "importance": 3,
                    },
                ])

                out = await market.intel.read_events({
                    "instrumentId": iid,
                    "start": "2025-02-01T00:00:00Z",
                    "end": "2025-03-01T00:00:00Z",
                    "includeActions": True,
                    "includeMacro": True,
                })
                assert len(json.dumps(out, ensure_ascii=False)) <= 20_000
                kinds = {e["kind"] for e in out["events"]}
                assert {"action", "earnings", "filing", "macro"} <= kinds
                marks = {e.get("mark") for e in out["events"] if e.get("mark")}
                assert {"D", "S", "E"} <= marks

                filing_id = [e["id"] for e in out["events"] if e["kind"] == "filing"][0]
                body_res = await market.intel.read_event_body(filing_id)
                assert "Revenue up 12%." in body_res["body"]
                assert body_res["cached"] is False

                body_cached = await market.intel.read_event_body(filing_id)
                assert body_cached["cached"] is True
                assert body_cached["body"] == body_res["body"]

                # Verify bounded LRU cache eviction respects max_body_cache_bytes
                small_store = IntelStore(tmp_path / "small_intel.sqlite", max_body_cache_bytes=800)
                try:
                    small_store.put_cached_body("ev_a", "A" * 500)
                    small_store.put_cached_body("ev_b", "B" * 500)
                    assert small_store.get_cached_body("ev_a") is None
                    got_b = small_store.get_cached_body("ev_b")
                    assert got_b is not None and got_b["text"] == "B" * 500
                finally:
                    small_store.close()
        finally:
            await market.close()

    asyncio.run(run())

# ── Local replay refresh wiring & crypto funding/OI/48h events/metrics ──────

def _ib_daily_bars(start_day: str, closes: list[float], *, volumes: list[float] | None = None,
                step_ns: int = DAY_NS) -> dict[str, np.ndarray]:
    base = int(datetime.fromisoformat(start_day).replace(tzinfo=UTC).timestamp()) * NS
    n = len(closes)
    t_arr = np.asarray([base + i * step_ns for i in range(n)], dtype=np.int64)
    c_arr = np.asarray(closes, dtype=np.float64)
    v_arr = np.asarray(volumes if volumes is not None else [10_000.0] * n, dtype=np.float64)
    return {
        "time": t_arr,
        "close_time": t_arr + step_ns,
        "open": c_arr * 0.99,
        "high": c_arr * 1.02,
        "low": c_arr * 0.98,
        "close": c_arr,
        "volume": v_arr,
        "turnover": c_arr * v_arr,
    }


def _ib_recent_start_day(count: int) -> str:
    return (datetime.now(UTC) - timedelta(days=max(count, 1) + 3)).date().isoformat()


def _ib_seed_equity(market: Market, market_code: str, code: str, name: str, *, industry: str | None = None,
                 closes: list[float] | None = None, volumes: list[float] | None = None,
                 start_day: str | None = None) -> str:
    row: dict[str, Any] = {
        "code": code,
        "name": name,
        "assetClass": "equity",
        "currency": "CNY" if market_code == "CN" else "HKD" if market_code == "HK" else "USD",
    }
    if industry:
        row["industry"] = industry
    iid = market.identity.upsert_listings(market_code, [row], source="test")[0]
    if closes is not None:
        key = SeriesKey(iid, "ohlcv", "last", "regular", "1d")
        day0 = start_day or _ib_recent_start_day(len(closes))
        market.store.write(key, _ib_daily_bars(day0, closes, volumes=volumes), source="test")
    return iid


def _ib_seed_crypto_perp(market: Market, venue: str, base: str, *, closes: list[float],
                      rate: float | None = None, interval_h: float = 8.0,
                      oi_base: float | None = None, oi_quote: float | None = None) -> str:
    sym = f"{base}/USDT:USDT"
    iid = market.identity.upsert_contracts(venue, [{
        "venueId": venue,
        "symbol": sym,
        "displaySymbol": f"{base}USDT.P",
        "marketType": "swap",
        "assetClass": "crypto",
        "base": base,
        "quote": "USDT",
        "settle": "USDT",
        "contractOrientation": "linear",
        "calendarId": "24_7",
        "adjustmentEligible": False,
    }])[0]
    market.store.write(SeriesKey(iid, "ohlcv", "last", "continuous", "1d"),
                       _ib_daily_bars(_ib_recent_start_day(len(closes)), closes), source=venue)
    ts = now_ns() - DAY_NS
    if rate is not None:
        market.store.write(SeriesKey(iid, "funding_rate", "last", "continuous", None), {
            "time": np.asarray([ts], dtype=np.int64),
            "rate": np.asarray([rate], dtype=np.float64),
            "intervalHours": np.asarray([interval_h], dtype=np.float64),
        }, source=venue)
    if oi_base is not None or oi_quote is not None:
        market.store.write(SeriesKey(iid, "open_interest", "last", "continuous", None), {
            "time": np.asarray([ts], dtype=np.int64),
            "value": np.asarray([oi_base if oi_base is not None else np.nan], dtype=np.float64),
            "valueQuote": np.asarray([oi_quote if oi_quote is not None else np.nan], dtype=np.float64),
        }, source=venue)
    return iid


def test_board_and_intel_runtime_refresh_wiring_local_replay(tmp_path: Path):
    async def main():
        payloads: dict[str, tuple[int, str, bytes]] = {
            "/cn_ind": (200, "application/json", json.dumps({
                "data": {"diff": [{"f12": "BK0475", "f14": "银行", "f2": 1000.0, "f3": 1.2, "f6": 5e9, "f104": 30, "f105": 5, "f128": "招商银行", "f140": "600036", "f141": 1, "f136": 2.1}]}
            }).encode()),
            "/cn_con": (200, "application/json", json.dumps({
                "data": {"diff": [{"f12": "BK0800", "f14": "人工智能", "f2": 1200.0, "f3": 2.5, "f6": 9e9, "f104": 80, "f105": 10}]}
            }).encode()),
            "/hk_list": (200, "application/json", json.dumps({
                "data": {"total": 1, "diff": [{"f12": "00700", "f14": "腾讯控股", "f2": 420.0, "f3": 1.8, "f6": 8e9, "f100": "软件服务"}]}
            }).encode()),
            "/zt_pool": (200, "application/json", json.dumps({
                "data": {"pool": [{"c": "600519", "m": 1, "n": "贵州茅台", "p": 1500000, "zdp": 10.0, "amount": 2e9, "lbc": 2, "hybk": "银行"}]}
            }).encode()),
            "/fin_summary": (200, "application/json", json.dumps({
                "result": {"data": [{"REPORT_DATE": "2025-09-30 00:00:00", "REPORT_DATE_NAME": "2025三季报", "TOTAL_OPERATE_INCOME": 120e9, "TOTAL_OPERATE_INCOME_YOY": 12.5, "PARENT_NETPROFIT": 60e9, "PARENT_NETPROFIT_YOY": 14.2, "NOTICE_DATE": "2025-10-28"}]}
            }).encode()),
            "/nasdaq": (200, "application/json", json.dumps({
                "data": {"rows": [{"symbol": "AAPL", "name": "Apple Inc.", "fiscalQuarterEnding": "Sep/2025", "epsForecast": "$1.60", "eps": "$1.68", "time": "time-after-hours"}]}
            }).encode()),
            "/ff": (200, "application/json", json.dumps([
                {"title": "US CPI y/y", "country": "USD", "date": datetime.now(UTC).isoformat(), "impact": "High", "forecast": "2.9%", "previous": "3.0%"}
            ]).encode()),
            "/wscn_cal": (200, "application/json", json.dumps({
                "data": {"items": [{"id": "w1", "title": "FOMC Rate Decision", "public_date": int(datetime.now(UTC).timestamp()), "importance": 3, "country_id": "US"}]}
            }).encode()),
            "/wscn_lives": (200, "application/json", json.dumps({
                "data": {"items": [{"id": "l1", "title": "Fed speaks on rates", "content_text": "Fed speaks on rates today.", "display_time": int(datetime.now(UTC).timestamp()), "score": 3}]}
            }).encode()),
            "/rss": (200, "application/xml", b"""<?xml version="1.0"?><rss version="2.0"><channel><item><title>Market wrap</title><guid>g1</guid><description>Stocks rose.</description></item></channel></rss>"""),
            "/hkex_map": (200, "application/json", json.dumps([{"c": "00700", "i": "12345"}]).encode()),
            "/hkex_search": (200, "application/json", json.dumps({
                "result": json.dumps([{"NEWS_ID": "hk1", "STOCK_CODE": "00700", "TITLE": "Interim Results", "DATE_TIME": "01/10/2025 18:00", "FILE_LINK": "/listedco/test.pdf"}])
            }).encode()),
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path in payloads:
                    code, ctype, body = payloads[path]
                    self.send_response(code)
                    self.send_header("Content-Type", ctype)
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(503)
                    self.end_headers()

            def log_message(self, format, *args):
                return

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}"

        market = Market(None, tmp_path / "m", sources=[])
        try:
            cn_id = _ib_seed_equity(market, "CN", "600519.SH", "贵州茅台", closes=[1500.0, 1650.0])
            hk_id = _ib_seed_equity(market, "HK", "00700.HK", "腾讯控股", closes=[410.0, 420.0])
            _ib_seed_equity(market, "US", "AAPL", "Apple", closes=[190.0, 195.0])

            market.board.cn_industry_url = f"{base_url}/cn_ind"
            market.board.cn_concept_url = f"{base_url}/cn_con"
            market.board.hk_snapshot_url = f"{base_url}/hk_list"
            market.board.cn_pool_urls = {"limit_up": f"{base_url}/zt_pool", "broken": f"{base_url}/broken_503", "limit_down": f"{base_url}/down_503"}
            market.board.fin_summary_url = f"{base_url}/fin_summary"

            market.intel.nasdaq_earnings_url = f"{base_url}/nasdaq"
            market.intel.forexfactory_url = f"{base_url}/ff"
            market.intel.wscn_calendar_url = f"{base_url}/wscn_cal"
            market.intel.wscn_lives_url = f"{base_url}/wscn_lives"
            market.intel.rss_urls = {"cnbc": f"{base_url}/rss"}
            market.intel.hkex_stock_list_url = f"{base_url}/hkex_map"
            market.intel.hkex_search_url = f"{base_url}/hkex_search"

            await market.board.refresh_cn_boards_if_stale(wait=True)
            await market.board.refresh_hk_snapshot_if_stale(wait=True)
            await market.board.refresh_cn_pools_if_stale(wait=True)
            assert len(market.board._cn_industries) == 1
            assert len(market.board._cn_concepts) == 1
            assert market.identity.industry(hk_id) == "软件服务"
            assert market.identity.industry(cn_id) == "银行"
            assert len(market.screener._pool_snapshots.get("limit_up", [])) == 1

            # Eastmoney financial summary fallback in instrument_detail
            detail = await market.board.instrument_detail({"instrumentId": cn_id})
            assert len(detail["financials"]) == 1
            assert detail["financials"][0]["revenue"] == 120e9

            # Intel calendar, flash/RSS, and HKEX filings refresh
            await market.intel.refresh_calendar_if_stale(wait=True)
            await market.intel.refresh_flashes_if_stale("en", wait=True)
            await market.intel.refresh_instrument_filings_if_stale(market.identity.record(hk_id), wait=True)
            assert market.intel.store.query(kinds=["earnings"], limit=10)
            assert market.intel.store.query(kinds=["macro", "central_bank"], limit=10)
            assert market.intel.store.query(kinds=["news"], limit=10)
            assert market.intel.store.query(kinds=["filing"], instrument_ids=[hk_id], limit=10)
        finally:
            await market.close()
            server.shutdown()
            server.server_close()

    asyncio.run(main())


def test_crypto_funding_oi_events_48h_board_and_watchlist_metrics(tmp_path: Path):
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            sol_id = _ib_seed_crypto_perp(market, "bybit", "SOL", closes=[90.0, 94.4], rate=0.0001, interval_h=1.0,
                                       oi_base=5_000.0, oi_quote=472_000_000.0)
            _ib_seed_crypto_perp(market, "bybit", "BTC", closes=[60_000.0, 59_000.0], rate=0.0002, interval_h=8.0,
                              oi_base=10_000.0, oi_quote=590_000_000.0)

            # Detail prefers USD valueQuote OI
            det = await market.board.instrument_detail({"instrumentId": sol_id})
            assert det["instrument"]["oi"] == pytest.approx(472_000_000.0)
            assert det["instrument"]["oiUsd"] is True
            assert det["instrument"]["funding8h"] == pytest.approx(0.08)

            # Screener populates funding_8h & oi from stored series
            scr = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "crypto", "marketType": "swap", "venue": "bybit"},
                "formula": "funding_8h > 0 and oi > 1000000",
                "sortBy": "oi",
            })
            assert scr["total"] == 2
            cols = [c["name"] for c in scr["columns"]]
            assert scr["rows"][0][cols.index("oi")] == pytest.approx(590_000_000.0)
            assert scr["rows"][1][cols.index("funding_8h")] == pytest.approx(0.08)

            # Crypto Overview returns real funding, openInterest, capMapGroups, and filters losers strictly < 0
            ov_cr = await market.board.overview({"market": "crypto", "scope": "perp", "venue": "bybit"}, workspace_id="w1")
            assert len(ov_cr["funding"]) == 2
            assert len(ov_cr["openInterest"]) == 2
            assert len(ov_cr["capMapGroups"]) > 0
            assert all(r["pct"] < 0 for r in ov_cr["movers"]["losers"])
            assert all(r["pct"] > 0 for r in ov_cr["movers"]["gainers"])

            # CN Overview marginTop + losers < 0
            cn1 = _ib_seed_equity(market, "CN", "600519.SH", "贵州茅台", industry="白酒", closes=[1500.0, 1550.0])
            market.screener.set_margin_snapshot([{"instrumentId": cn1, "financingNetBuy": 5.5e8, "financingBalance": 1.2e10}])
            ov_cn = await market.board.overview({"market": "a-shares"}, workspace_id="w1")
            assert ov_cn["movers"]["losers"] == []  # positive stock must NOT pad losers!
            assert len(ov_cn["marginTop"]) == 1
            assert ov_cn["marginTop"][0]["financingNetBuy"] == pytest.approx(5.5e8)

            # Events 48h window filtering
            now_dt = datetime.now(UTC)
            old_ns = int((now_dt - timedelta(days=7)).timestamp()) * NS
            in_win_ns = int((now_dt + timedelta(hours=4)).timestamp()) * NS
            market.intel.store.upsert_many([
                {"kind": "macro", "provider": "forexfactory", "externalId": "old", "title": "Old CPI", "importance": 3, "eventTimeNs": old_ns},
                {"kind": "macro", "provider": "forexfactory", "externalId": "now", "title": "Today CPI", "importance": 3, "eventTimeNs": in_win_ns},
            ])
            ev_view = await market.board.events_view({
                "language": "en",
                "start": (now_dt - timedelta(hours=1)).isoformat(),
                "end": (now_dt + timedelta(hours=47)).isoformat(),
            }, workspace_id="w1")
            cal_titles = [e["title"] for e in ev_view["calendar"]]
            assert "Today CPI" in cal_titles
            assert "Old CPI" not in cal_titles

            # board_list_rows supports preset, saved screen, and watchlist
            wl = market.watchlists.create("w1", "Tech", [{"id": "s1", "name": "Core", "members": [{"instrument": market.identity.record(cn1)}]}])
            wl_rows = await market.board.list_rows({"listId": wl["id"]}, workspace_id="w1")
            assert len(wl_rows["rows"]) == 1
            preset_rows = await market.board.list_rows({"listId": "preset:crypto_oi"}, workspace_id="w1")
            assert len(preset_rows["rows"]) == 2

            # board_watchlist_metrics populates Performance & Fundamentals
            id_perf = _ib_seed_equity(market, "US", "AAPL", "Apple", closes=[100.0 + i for i in range(30)])
            market.research.write_financials(id_perf, {
                "source": "test", "fetchedAt": now_ns(), "revision": 1,
                "rows": [
                    {"metric": "pe", "periodEnd": str(now_ns()), "periodKind": "FQ", "value": 28.5, "knownAt": str(now_ns())},
                    {"metric": "pb", "periodEnd": str(now_ns()), "periodKind": "FQ", "value": 42.1, "knownAt": str(now_ns())},
                    {"metric": "roe", "periodEnd": str(now_ns()), "periodKind": "FQ", "value": 145.0, "knownAt": str(now_ns())},
                ],
            })
            met = await market.board.watchlist_metrics({"instrumentIds": [id_perf]})
            m_aapl = met["metrics"][id_perf]
            assert m_aapl["p5"] is not None
            assert m_aapl["p1m"] is not None
            assert m_aapl["pe"] == pytest.approx(28.5)
            assert m_aapl["pb"] == pytest.approx(42.1)
            assert m_aapl["roe"] == pytest.approx(145.0)
        finally:
            await market.close()

    asyncio.run(main())
