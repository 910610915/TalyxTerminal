"""Wave 3 Block 4 unit tests — IntelStore, retention, 3-gram dedup, exact coin linking,
real local sample replay over local HTTP server, board parsers, HK treemap, and public events contract."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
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

REPO_ROOT = Path(__file__).resolve().parents[2]
OTHERPC_SAMPLES = REPO_ROOT / "output" / "tmp" / "v030" / "samples-otherpc" / "samples"
DEVPC_SAMPLES = REPO_ROOT / "output" / "tmp" / "v030" / "samples-devpc"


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


def test_real_local_samples_replay_via_local_http():
    if not OTHERPC_SAMPLES.exists() or not DEVPC_SAMPLES.exists():
        pytest.skip("Local v0.3.0 sample corpus not present on this machine")

    routes = {
        "/em_limit_up": (200, "application/json", (OTHERPC_SAMPLES / "em_limit_up_pool.txt").read_bytes()),
        "/em_boards_ind": (200, "application/json", (OTHERPC_SAMPLES / "em_boards_industry.txt").read_bytes()),
        "/em_boards_con": (200, "application/json", (OTHERPC_SAMPLES / "em_boards_concept.txt").read_bytes()),
        "/em_hk_list": (200, "application/json", (OTHERPC_SAMPLES / "em_hk_list_with_industry.txt").read_bytes()),
        "/em_filings": (200, "application/json", (OTHERPC_SAMPLES / "em_filings_000001.txt").read_bytes()),
        "/em_live": (200, "application/json", (OTHERPC_SAMPLES / "em_live_news.txt").read_bytes()),
        "/sina_live": (200, "application/json", (OTHERPC_SAMPLES / "sina_live_news.txt").read_bytes()),
        "/wscn_live": (200, "application/json", (DEVPC_SAMPLES / "wallstreetcn_live.txt").read_bytes()),
        "/wscn_macro": (200, "application/json", (DEVPC_SAMPLES / "wallstreetcn_calendar.txt").read_bytes()),
        "/chaincatcher_rss": (200, "application/xml", (OTHERPC_SAMPLES / "chaincatcher_rss.txt").read_bytes()),
    }

    with _LocalReplayServer(routes) as srv, httpx.Client() as client:
        ind_boards = parse_eastmoney_boards(client.get(f"{srv.base_url}/em_boards_ind").json(), kind="industry")
        assert len(ind_boards) >= 20
        ind_names = [b["name"] for b in ind_boards]

        con_boards = parse_eastmoney_boards(client.get(f"{srv.base_url}/em_boards_con").json(), kind="concept")
        assert len(con_boards) > 0
        for b in con_boards:
            assert not is_non_theme_concept(b["name"]), f"Non-theme leaked: {b['name']}"

        zt_rows = parse_eastmoney_limit_pool(
            client.get(f"{srv.base_url}/em_limit_up").json(),
            full_industries=ind_names,
        )
        assert len(zt_rows) > 0
        assert all(0.5 < r["price"] < 5000.0 for r in zt_rows)
        assert complete_industry_name("化学制药", ind_names) == "化学制药"
        assert complete_industry_name("房地产开", ["房地产开发", "银行"]) == "房地产开发"

        hk_parsed = parse_eastmoney_hk_list(client.get(f"{srv.base_url}/em_hk_list").json())
        assert hk_parsed["total"] >= 4000
        assert len(hk_parsed["mapGroups"]) >= 5
        assert len(hk_parsed["rows"]) > 0

        em_filings = parse_eastmoney_filings(client.get(f"{srv.base_url}/em_filings").json(), code_to_id={"000001": "cn:000001"})
        assert len(em_filings) > 0 and em_filings[0]["kind"] == "filing"

        em_live = parse_eastmoney_live_news(client.get(f"{srv.base_url}/em_live").json())
        assert len(em_live) > 0 and em_live[0]["kind"] == "news"

        sina_live = parse_sina_live_news(client.get(f"{srv.base_url}/sina_live").json())
        assert len(sina_live) > 0

        wscn_live = parse_wscn_lives(client.get(f"{srv.base_url}/wscn_live").json())
        assert len(wscn_live) > 0

        wscn_macro = parse_wscn_calendar(client.get(f"{srv.base_url}/wscn_macro").json())
        assert len(wscn_macro) > 0 and wscn_macro[0]["kind"] in ("macro", "central_bank")

        cc_rss = parse_rss_feed(client.get(f"{srv.base_url}/chaincatcher_rss").text, provider="chaincatcher")
        assert len(cc_rss) > 0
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
