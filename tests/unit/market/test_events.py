"""v0.3.0 Block 2 unit tests — Market Events & Intel backend rework.

Covers:
1. High-SNR source defaults (no prnewswire, no global yahoo_news), human-readable provider names,
   and Chinese non-financial noise filtering without false-positives on macro/markets.
2. Single-language primary calendar (WSCN for zh-CN, ForexFactory for en), stable ForexFactory
   content-fingerprint externalId (immune to array index shifts), and strict dedup across calendar,
   earnings, and SEC filings (submissions + rolling atom).
3. WSCN region normalization (CH->CN, TE->EU, JN->JP, GE->DE, SZ->CH, SK->KR), non-macro
   misclassification cleanup (holidays & single-company events), read_events market-economy
   filtering (US/Gold/Crypto/USD-FX vs CN vs HK), strict minImportance, and clean details without
   None/null or summary==title duplication.
4. HTML main-content extraction, navigation/junk rejection (never returned or cached, purges
   previously cached junk), WSCN SPA fallback, Sina flash clean splitting (no mid-sentence cut),
   and SEC headers on filing body fetch.
5. Error isolation (yahoo_news never in global errors, disabling provider immediately clears errors,
   language switch hides inactive source errors) and dead parse_cninfo_filings removal.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import pytest
from talyx_sdk import i18n as sdk_i18n

from modules.market.backend import intel as intel_mod
from modules.market.backend import public_results as outputs
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, now_ns
from modules.market.backend.intel import (
    DEFAULT_RSS_URLS,
    FLASH_PROVIDERS,
    IntelStore,
    extract_article_text,
    is_cn_non_financial_noise,
    is_nav_or_junk_text,
    parse_eastmoney_live_news,
    parse_forexfactory_calendar,
    parse_sec_submissions,
    parse_sina_live_news,
    parse_wscn_calendar,
    parse_wscn_lives,
    provider_display_name,
)
from modules.market.backend.store import SeriesKey


class _LocalServer:
    """Zero-network local HTTP server recording paths and headers."""

    def __init__(self, routes: dict[str, tuple[int, str, bytes]]) -> None:
        self.routes = routes
        self.hits: list[str] = []
        self.full_hits: list[str] = []
        self.headers_seen: dict[str, dict[str, str]] = {}
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                parent.full_hits.append(self.path)
                path = self.path.split("?")[0]
                parent.hits.append(path)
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

    def __enter__(self) -> _LocalServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


# ── 1. High-SNR provider defaults, display names, dead code & CN noise filter ─


def test_provider_defaults_display_names_and_dead_code_removed(tmp_path: Path):
    assert not hasattr(intel_mod, "parse_cninfo_filings")

    provider_ids = {p["id"] for p in FLASH_PROVIDERS}
    assert "prnewswire" not in provider_ids
    assert "yahoo_news" not in provider_ids
    assert "prnewswire" not in DEFAULT_RSS_URLS
    assert "yahoo_news" not in DEFAULT_RSS_URLS
    assert {"cnbc", "coindesk", "cointelegraph", "fed", "wscn", "sina_live", "eastmoney_live", "chaincatcher"} <= provider_ids

    store = IntelStore(tmp_path / "intel.sqlite")
    try:
        zh_sw = {p["id"]: p for p in store.provider_switches("zh-CN")}
        en_sw = {p["id"]: p for p in store.provider_switches("en")}

        assert zh_sw["wscn"]["enabled"] is True
        assert zh_sw["wscn"]["name"] == "华尔街见闻"
        assert zh_sw["sina_live"]["name"] == "新浪财经"
        assert zh_sw["chaincatcher"]["name"] == "链捕手"
        assert zh_sw["cnbc"]["enabled"] is False

        assert en_sw["cnbc"]["enabled"] is True
        assert en_sw["coindesk"]["enabled"] is True
        assert en_sw["fed"]["enabled"] is True
        assert en_sw["wscn"]["enabled"] is False

        assert provider_display_name("sec_edgar", "en") == "SEC"
        assert provider_display_name("wscn_calendar", "zh-CN") == "华尔街见闻"
        assert provider_display_name("forexfactory", "en") == "ForexFactory"
        assert provider_display_name("sina_live", "zh-CN") == "新浪财经"
    finally:
        store.close()


def test_cn_non_financial_noise_filter_and_real_domestic_samples():
    # Pure non-financial noise MUST be filtered
    assert is_cn_non_financial_noise("中国地震台网正式测定：四川某地发生4.8级地震，震源深度10公里") is True
    assert is_cn_non_financial_noise("报道：内塔尼亚胡再次向埃森科特提议组建联合政府，轮流担任总理") is True
    assert is_cn_non_financial_noise("Meta：Facebook Dating是Facebook应用内的一款免费约会产品") is True
    assert is_cn_non_financial_noise("NBA常规赛：湖人队客场险胜对手") is True
    assert is_cn_non_financial_noise("某顶流明星绯闻引发热议，双方官宣恋情") is True

    # Macro policy, markets, and supply-chain impacts MUST NOT be false-positived
    assert is_cn_non_financial_noise("美联储宣布维持联邦基金利率目标区间不变，鲍威尔称关注通胀风险") is False
    assert is_cn_non_financial_noise("日本强震致当地半导体芯片工厂临时停产，供应链承压") is False
    assert is_cn_non_financial_noise("在岸人民币兑美元收报6.6607元，成交量472亿美元") is False
    assert is_cn_non_financial_noise("美国财政部明年料发行万亿美元短期国库券，融资成本恐攀升") is False

    # Inline synthetic domestic flash payloads testing noise filtering and clean title/summary splitting
    wscn_items = parse_wscn_lives({
        "data": {
            "items": [
                {"id": 1, "title": "美联储决议", "content_text": "美联储维持利率不变，关注通胀走势。", "display_time": 1796238000},
                {"id": 2, "title": "政治", "content_text": "报道：内塔尼亚胡再次提议组建联合政府，轮流担任总理。", "display_time": 1796238060},
            ]
        }
    })
    assert len(wscn_items) == 1
    assert all("轮流担任总理" not in it["title"] for it in wscn_items)

    long_body = "华尔街分析师警告美国财政部扩大短债发行将推升货币市场融资利率。" * 10
    sina_items = parse_sina_live_news({
        "result": {
            "data": {
                "feed": {
                    "list": [
                        {
                            "id": "s1",
                            "rich_text": f"【美国财政部明年料发行万亿美元短期国库券 华尔街警告融资成本恐攀升】{long_body}",
                            "create_time": "2026-12-02 10:00:00",
                            "tag": [{"name": "焦点"}],
                        },
                        {
                            "id": "s2",
                            "rich_text": "Meta：Facebook Dating是Facebook应用内的一款免费约会产品。",
                            "create_time": "2026-12-02 10:01:00",
                            "tag": [],
                        },
                    ]
                }
            }
        }
    })
    assert len(sina_items) == 1
    assert all("免费约会产品" not in it["title"] for it in sina_items)
    treasury = sina_items[0]
    assert treasury["title"] == "美国财政部明年料发行万亿美元短期国库券 华尔街警告融资成本恐攀升"
    assert len(treasury["summary"]) > 200

    em_items = parse_eastmoney_live_news({
        "data": {
            "fastNewsList": [
                {
                    "code": "em1",
                    "title": "央行逆回购",
                    "summary": "【央行逆回购】央行今日开展1000亿元逆回购操作，利率维持不变。",
                    "showTime": "2026-12-02 09:20:00",
                    "titleColor": 1,
                }
            ]
        }
    })
    assert len(em_items) == 1
    for it in em_items:
        assert not it["summary"].startswith(f"【{it['title']}】")

# ── 2. Stable ForexFactory IDs, strict dedup, single-language calendar ───────


def test_forexfactory_stable_fingerprint_and_strict_dedup(tmp_path: Path):
    base_items = [
        {"title": "ISM Services PMI", "country": "USD", "date": "2026-12-03T15:00:00Z", "impact": "High", "forecast": "54.6", "previous": "54.5"},
        {"title": "Unemployment Claims", "country": "USD", "date": "2026-12-03T13:30:00Z", "impact": "High", "forecast": "193K", "previous": "189K"},
    ]
    reordered = [
        {"title": "Natural Gas Storage", "country": "USD", "date": "2026-12-03T15:30:00Z", "impact": "Low", "previous": "-240B"},
        *reversed(base_items),
    ]

    p1 = parse_forexfactory_calendar(base_items)
    p2 = parse_forexfactory_calendar(reordered)
    id1 = {x["title"]: x["externalId"] for x in p1}
    id2 = {x["title"]: x["externalId"] for x in p2}
    assert id1["ISM Services PMI"] == id2["ISM Services PMI"]
    assert id1["Unemployment Claims"] == id2["Unemployment Claims"]
    assert all(x["country"] == "US" and x["currency"] == "USD" for x in p1)

    store = IntelStore(tmp_path / "intel.sqlite")
    try:
        # Also seed a legacy :idx row to prove upsert_many deduplicates against it in place
        ts = p1[0]["eventTimeNs"]
        store.upsert_many([{
            "kind": "macro",
            "provider": "forexfactory",
            "externalId": "USD:2026-12-03T15:00:00Z:ISM Services PMI:0",
            "title": "ISM Services PMI",
            "country": "USD",
            "currency": "USD",
            "importance": 3,
            "eventTimeNs": ts,
        }])
        res1 = store.upsert_many(p1)
        assert res1["updated"] == 1
        assert res1["inserted"] == 1
        res2 = store.upsert_many(p2)
        assert res2["inserted"] == 1  # only Natural Gas Storage is new
        assert res2["updated"] == 2

        rows = store.query(kinds=["macro"], order="desc", limit=20)
        assert len(rows) == 3
        # Strict descending timestamp order
        times = [r["timeNs"] for r in rows]
        assert times == sorted(times, reverse=True)
    finally:
        store.close()


def test_sec_submissions_and_rolling_atom_dedup_on_accession(tmp_path: Path):
    async def main():
        atom_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title>8-K - Apple Inc. (0000320193) (Filer)</title>
            <link href="https://www.sec.gov/Archives/edgar/data/320193/000032019325000010/0000320193-25-000010-index.htm"/>
            <id>urn:tag:sec.gov,2008:accession-number=0000320193-25-000010</id>
            <updated>2025-05-02T20:14:32Z</updated>
          </entry>
          <entry>
            <title>8-K - Apple Inc. (0000320193) (Filer)</title>
            <link href="https://www.sec.gov/Archives/edgar/data/320193/000032019325000010/0000320193-25-000010-index.htm"/>
            <id>urn:tag:sec.gov,2008:accession-number=0000320193-25-000010</id>
            <updated>2025-05-02T20:14:32Z</updated>
          </entry>
        </feed>"""

        market = Market(None, tmp_path / "m", sources=[])
        try:
            sub_items = parse_sec_submissions(
                {
                    "cik": "320193",
                    "filings": {
                        "recent": {
                            "accessionNumber": ["0000320193-25-000010"],
                            "form": ["8-K"],
                            "acceptanceDateTime": ["2025-05-02T20:14:32.000Z"],
                            "filingDate": ["2025-05-02"],
                            "primaryDocument": ["aapl-8k.htm"],
                            "primaryDocDescription": ["Form 8-K"],
                        }
                    },
                },
                symbol="AAPL",
                instrument_id="us:AAPL",
            )
            market.intel.store.upsert_many(sub_items)
            with _LocalServer({"/sec_atom": (200, "application/atom+xml", atom_xml)}) as srv:
                market.intel.sec_current_atom_url = f"{srv.base_url}/sec_atom"
                await market.intel.fetch_sec_rolling()
            filings = market.intel.store.query(kinds=["filing"], limit=20)
            assert len(filings) == 1
            assert filings[0]["externalId"] == "0000320193-25-000010"
        finally:
            await market.close()

    asyncio.run(main())


def test_single_language_calendar_refresh_and_no_bilingual_mixing(tmp_path: Path):
    async def main():
        wscn_cal = json.dumps({
            "data": {
                "items": [{
                    "id": 9001,
                    "title": "11月ISM非制造业指数",
                    "country": "美国",
                    "country_id": "US",
                    "importance": 3,
                    "public_date": 1796310000,
                    "actual": "",
                    "forecast": "54.6",
                    "previous": "54.5",
                    "unit": "",
                    "calendar_type": "FD",
                }]
            }
        }).encode("utf-8")
        ff_cal = json.dumps([{
            "title": "ISM Services PMI",
            "country": "USD",
            "date": "2026-12-03T15:00:00Z",
            "impact": "High",
            "forecast": "54.6",
            "previous": "54.5",
        }]).encode("utf-8")
        nasdaq_empty = json.dumps({"data": {"rows": []}}).encode("utf-8")

        market = Market(None, tmp_path / "m", sources=[])
        prev_lang = sdk_i18n.language()
        try:
            with _LocalServer({
                "/wscn_cal": (200, "application/json", wscn_cal),
                "/ff_cal": (200, "application/json", ff_cal),
                "/nasdaq": (200, "application/json", nasdaq_empty),
            }) as srv:
                market.intel.wscn_calendar_url = f"{srv.base_url}/wscn_cal"
                market.intel.forexfactory_url = f"{srv.base_url}/ff_cal"
                market.intel.nasdaq_earnings_url = f"{srv.base_url}/nasdaq"

                # zh-CN refresh MUST fetch ONLY wscn_cal (never ff_cal)
                await market.intel.refresh_calendar_if_stale(ui_language="zh-CN", wait=True, force=True)
                assert "/wscn_cal" in srv.hits
                assert "/ff_cal" not in srv.hits

                srv.hits.clear()
                # en refresh MUST fetch ONLY ff_cal (never wscn_cal)
                await market.intel.refresh_calendar_if_stale(ui_language="en", wait=True, force=True)
                assert "/ff_cal" in srv.hits
                assert "/wscn_cal" not in srv.hits

            # Both providers now exist in DB, yet read_events returns ONLY the active language's calendar!
            sdk_i18n.set_language("zh-CN")
            zh_page = await market.intel.read_events({"kinds": ["macro"], "minImportance": 3})
            zh_titles = [e["title"] for e in zh_page["events"]]
            assert zh_titles == ["11月ISM非制造业指数"]
            assert zh_page["events"][0]["provider"] == "华尔街见闻"

            sdk_i18n.set_language("en")
            en_page = await market.intel.read_events({"kinds": ["macro"], "minImportance": 3})
            en_titles = [e["title"] for e in en_page["events"]]
            assert en_titles == ["ISM Services PMI"]
            assert en_page["events"][0]["provider"] == "ForexFactory"
        finally:
            sdk_i18n.set_language(prev_lang)
            await market.close()

    asyncio.run(main())


# ── 3. Non-macro cleanup, economy filtering, minImportance, clean details ────


def test_wscn_region_normalization_non_macro_cleanup_and_economy_filtering(tmp_path: Path):
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        prev_lang = sdk_i18n.language()
        try:
            aapl_id = market.identity.upsert_listings("US", [{"code": "AAPL", "name": "Apple", "currency": "USD", "active": True}], source="test")[0]
            cn_id = market.identity.upsert_listings("CN", [{"code": "600519.SH", "name": "Moutai", "currency": "CNY", "active": True}], source="test")[0]
            hk_id = market.identity.upsert_listings("HK", [{"code": "00700.HK", "name": "Tencent", "currency": "HKD", "active": True}], source="test")[0]
            btc_id = market.identity.upsert_contracts("binance", [{
                "venueId": "binance", "symbol": "BTCUSDT", "displaySymbol": "BTC/USDT", "venueSymbol": "BTCUSDT",
                "name": "Bitcoin", "base": "BTC", "quote": "USDT", "marketType": "spot", "assetClass": "crypto", "active": True,
            }])[0]
            gold_id = market.identity.upsert_listings("FX", [{
                "code": "FX:XAUUSD", "name": "Gold Spot", "currency": "USD", "assetClass": "precious_metal", "active": True,
            }], source="test")[0]

            ts = int(datetime(2026, 12, 3, 13, 30, tzinfo=UTC).timestamp())
            wscn_items = parse_wscn_calendar({
                "data": {
                    "items": [
                        {"id": 1, "title": "美国11月CPI同比", "country": "美国", "country_id": "US", "importance": 3, "public_date": ts, "actual": "", "forecast": "2.7", "previous": "2.6", "unit": "%", "calendar_type": "FD"},
                        {"id": 2, "title": "中国11月CPI同比", "country": "中国", "country_id": "CH", "importance": 3, "public_date": ts + 60, "actual": "", "forecast": "0.5", "previous": "0.3", "unit": "%", "calendar_type": "FD"},
                        {"id": 3, "title": "香港三季度GDP同比", "country": "香港", "country_id": "HK", "importance": 3, "public_date": ts + 120, "actual": "", "forecast": "2.1", "previous": "1.8", "unit": "%", "calendar_type": "FD"},
                        {"id": 4, "title": "欧元区11月CPI同比", "country": "欧元区", "country_id": "TE", "importance": 3, "public_date": ts + 180, "actual": "", "forecast": "2.2", "previous": "2.0", "unit": "%", "calendar_type": "FD"},
                        {"id": 5, "title": "韩国11月CPI同比", "country": "韩国", "country_id": "SK", "importance": 3, "public_date": ts + 240, "actual": "2.7", "forecast": "2.8", "previous": "2.8", "unit": "%", "calendar_type": "FD"},
                        {"id": 6, "title": "美国EIA原油库存变动", "country": "美国", "country_id": "US", "importance": 2, "public_date": ts + 300, "actual": "328.8", "forecast": "", "previous": "110.9", "unit": "万桶", "calendar_type": "FD"},
                        # Non-macro items that MUST NOT become 3-star macro
                        {"id": 7, "title": "特斯拉年度股东大会", "country": "美国", "country_id": "US", "importance": 3, "public_date": ts + 360, "actual": "", "forecast": "", "previous": "", "unit": "", "calendar_type": "FE"},
                        {"id": 8, "title": "美国感恩节休市", "country": "美国", "country_id": "US", "importance": 3, "public_date": ts + 420, "actual": "", "forecast": "", "previous": "", "unit": "", "calendar_type": "FE"},
                    ]
                }
            })

            by_id = {x["externalId"]: x for x in wscn_items}
            assert by_id["2"]["country"] == "CN" and by_id["2"]["currency"] == "CNY"
            assert by_id["4"]["country"] == "EU" and by_id["4"]["currency"] == "EUR"
            assert by_id["5"]["country"] == "KR" and by_id["5"]["currency"] == "KRW"
            assert by_id["7"]["importance"] == 1 and by_id["7"]["meta"]["nonMacro"] is True
            assert by_id["8"]["importance"] == 1 and by_id["8"]["meta"]["nonMacro"] is True

            market.intel.store.upsert_many(wscn_items)
            sdk_i18n.set_language("zh-CN")

            # US equity, Crypto, and Gold -> ONLY US 3-star macro (no CN/HK/EU/KR, no 2-star EIA, no Tesla meeting/holiday)
            for iid in (aapl_id, btc_id, gold_id):
                page = await market.intel.read_events({"instrumentId": iid, "kinds": ["macro", "central_bank"], "minImportance": 3})
                validated = outputs.EventsPage.model_validate(page)
                assert [e.title for e in validated.events] == ["美国11月CPI同比"]
                ev0 = validated.events[0]
                # Empty actual MUST be omitted (no None/null!), summary MUST NOT duplicate title
                assert "actual" not in ev0.details
                assert ev0.details["forecast"] == "2.7%"
                assert ev0.details["previous"] == "2.6%"
                assert ev0.summary == ""

            # CN A-share -> CN + US
            cn_page = await market.intel.read_events({"instrumentId": cn_id, "kinds": ["macro", "central_bank"], "minImportance": 3})
            assert {e["title"] for e in cn_page["events"]} == {"美国11月CPI同比", "中国11月CPI同比"}

            # HK stock -> CN + HK + US
            hk_page = await market.intel.read_events({"instrumentId": hk_id, "kinds": ["macro", "central_bank"], "minImportance": 3})
            assert {e["title"] for e in hk_page["events"]} == {"美国11月CPI同比", "中国11月CPI同比", "香港三季度GDP同比"}
        finally:
            sdk_i18n.set_language(prev_lang)
            await market.close()

    asyncio.run(main())


# ── 4. HTML article extraction, nav-junk rejection, WSCN SPA & SEC headers ───


def test_read_event_body_strips_nav_rejects_junk_and_sends_sec_headers(tmp_path: Path):
    async def main():
        prn_nav_html = b"""<!doctype html><html><head><title>PR</title></head><body>
          <header><nav><a href="/a">Accessibility Statement</a><a href="/b">Skip Navigation</a>
          <a href="/c">Resources</a><a href="/d">Investor Relations</a><a href="/e">Client Login</a></nav></header>
          <div class="site-menu">Accessibility Statement Skip Navigation Resources Investor Relations Client Login Contact Us Sign In</div>
        </body></html>"""
        clean_article_html = b"""<!doctype html><html><head><style>body{color:#000}</style><script>var x=1;</script></head><body>
          <nav><a href="/">Home</a><a href="/markets">Markets</a><a href="/login">Client Login</a></nav>
          <main><article>
            <h1>Federal Reserve Holds Benchmark Rate Steady</h1>
            <p>The Federal Open Market Committee voted unanimously to maintain its target range at 4.25% to 4.50%.</p>
            <p>Officials noted that inflation has moderated while labor market conditions remain solid.</p>
          </article></main>
          <footer>All Rights Reserved. Privacy Policy. Cookie Policy.</footer>
        </body></html>"""
        wscn_spa_html = b"<!doctype html><html><body><div id='app'></div><script>window.__STATE__={}</script></body></html>"

        assert extract_article_text(prn_nav_html.decode("utf-8")) is None
        assert is_nav_or_junk_text("Accessibility Statement Skip Navigation Resources Investor Relations Client Login") is True
        extracted_clean = extract_article_text(clean_article_html.decode("utf-8"))
        assert extracted_clean is not None
        assert "Federal Open Market Committee" in extracted_clean
        assert "Client Login" not in extracted_clean
        assert "Privacy Policy" not in extracted_clean

        market = Market(None, tmp_path / "m", sources=[])
        market.intel.public_body_only = False
        try:
            with _LocalServer({
                "/nav": (200, "text/html", prn_nav_html),
                "/clean": (200, "text/html", clean_article_html),
                "/wscn_spa": (200, "text/html", wscn_spa_html),
                "/sec_8k": (200, "text/html", clean_article_html),
            }) as srv:
                t_ns = 1_796_238_000 * NS
                market.intel.store.upsert_many([
                    {"kind": "news", "provider": "cnbc", "externalId": "nav-1", "title": "Headline A", "summary": "Clean CNBC summary.", "url": f"{srv.base_url}/nav", "eventTimeNs": t_ns},
                    {"kind": "news", "provider": "cnbc", "externalId": "clean-1", "title": "Fed Decision", "summary": "Short summary.", "url": f"{srv.base_url}/clean", "eventTimeNs": t_ns + 1},
                    {"kind": "news", "provider": "wscn", "externalId": "wscn-1", "title": "在岸人民币收报6.6607元", "summary": "在岸人民币兑美元北京时间03:00收报6.6607元，成交量472.56亿美元。", "url": f"{srv.base_url}/wscn_spa", "eventTimeNs": t_ns + 2},
                    {"kind": "filing", "provider": "sec_edgar", "externalId": "0000320193-25-000099", "title": "8-K Current Report", "summary": "AAPL 8-K", "url": f"{srv.base_url}/sec_8k", "eventTimeNs": t_ns + 3},
                ])
                rows = {r["externalId"]: r["id"] for r in market.intel.store.query(limit=20)}

                # 1. Poisoned cache entry is purged & nav HTML falls back cleanly to summary WITHOUT caching junk
                market.intel.store.put_cached_body(rows["nav-1"], "Skip Navigation Accessibility Statement Client Login")
                nav_res = await market.intel.read_event_body(rows["nav-1"])
                assert nav_res["body"] == "Clean CNBC summary."
                assert nav_res["url"] == f"{srv.base_url}/nav"
                assert "Skip Navigation" not in nav_res["body"]
                assert market.intel.store.get_cached_body(rows["nav-1"]) is None

                # 2. Clean article extracts <article> prose and caches it
                clean_res = await market.intel.read_event_body(rows["clean-1"])
                assert "Federal Open Market Committee" in clean_res["body"]
                assert "Client Login" not in clean_res["body"]
                assert market.intel.store.get_cached_body(rows["clean-1"]) is not None

                # 3. WSCN SPA returns full Chinese flash text (never blank!)
                wscn_res = await market.intel.read_event_body(rows["wscn-1"])
                assert "6.6607" in wscn_res["body"]
                assert len(wscn_res["body"]) > 20

                # 4. SEC filing body request includes SEC User-Agent header
                sec_res = await market.intel.read_event_body(rows["0000320193-25-000099"])
                assert "Federal Open Market Committee" in sec_res["body"]
                assert "talyx" in srv.headers_seen["/sec_8k"].get("user-agent", "").lower()
        finally:
            await market.close()

    asyncio.run(main())


# ── 5. Error isolation: no yahoo_news bleed & disabling clears _last_errors ──


def test_error_isolation_disabling_provider_clears_errors_and_yahoo_symbol_only(tmp_path: Path):
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            with _LocalServer({
                "/cnbc_fail": (500, "text/plain", b"server error"),
                "/yahoo_404": (404, "text/plain", b"not found"),
            }) as srv:
                market.intel.rss_urls = {"cnbc": f"{srv.base_url}/cnbc_fail"}
                market.intel.yahoo_symbol_rss_url = f"{srv.base_url}/yahoo_404"

                # Global refresh in EN hits cnbc (fails) and NEVER hits yahoo_news
                await market.intel.refresh_flashes_if_stale("en", wait=True, force=True)
                assert "/yahoo_404" not in srv.hits
                errs_en = market.intel.errors("en")
                assert "rss:cnbc" in errs_en
                assert not any("yahoo_news" in k for k in errs_en)

                # Switching to zh-CN hides inactive EN provider errors
                assert market.intel.errors("zh-CN") == {}

                # Disabling cnbc immediately clears its error entry
                market.intel.store.set_provider_enabled("cnbc", False)
                assert market.intel.errors("en") == {}

                # On-demand per-symbol Yahoo news 404 NEVER pollutes global errors
                items = await market.intel.fetch_yahoo_symbol_news("AAPL")
                assert items == []
                assert market.intel.errors("en") == {}
        finally:
            await market.close()

    asyncio.run(main())


def test_read_event_body_rejects_pdf_and_binary_and_purges_cached_pdf(tmp_path: Path):
    """Audit #8 #10: PDF and binary announcement links never extract/cache binary garbage."""
    pdf_bytes = b"%PDF-1.5\n1 0 obj\n<< /Type /Catalog /Length 42 >>\nstream\nx\x9c\xed\xbd\x00\x00binary\nendstream\n%%EOF"
    bin_bytes = b"PK\x03\x04\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"

    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        market.intel.public_body_only = False
        try:
            with _LocalServer({
                "/hkex/ann.pdf": (200, "application/pdf", pdf_bytes),
                "/cn/ann_no_ct": (200, "text/html", pdf_bytes),
                "/cn/raw.bin": (200, "application/octet-stream", bin_bytes),
            }) as srv:
                now = 1_700_000_000 * NS
                market.intel.store.upsert_many([
                    {
                        "kind": "filing", "provider": "hkexnews", "externalId": "pdf-1",
                        "title": "Annual Results Announcement", "summary": "HKEX PDF summary",
                        "url": f"{srv.base_url}/hkex/ann.pdf", "eventTimeNs": now,
                    },
                    {
                        "kind": "filing", "provider": "eastmoney_filings", "externalId": "pdf-2",
                        "title": "A-share PDF Notice", "summary": "",
                        "url": f"{srv.base_url}/cn/ann_no_ct", "eventTimeNs": now,
                    },
                    {
                        "kind": "filing", "provider": "eastmoney_filings", "externalId": "bin-1",
                        "title": "Binary Attachment", "summary": "Clean fallback text",
                        "url": f"{srv.base_url}/cn/raw.bin", "eventTimeNs": now,
                    },
                ])
                by_ext = {r["externalId"]: r["id"] for r in market.intel.store.query(kinds=["filing"], limit=10)}

                # Pre-poison body_cache with old %PDF garbage and verify it gets purged
                market.intel.store.put_cached_body(by_ext["pdf-1"], "%PDF-1.5 << /Type /Catalog >> stream", "text/plain")
                res1 = await market.intel.read_event_body(by_ext["pdf-1"])
                assert res1["body"] == "HKEX PDF summary"
                assert "%PDF-" not in res1["body"]
                assert market.intel.store.get_cached_body(by_ext["pdf-1"]) is None

                res2 = await market.intel.read_event_body(by_ext["pdf-2"])
                assert res2["body"] == "A-share PDF Notice"
                assert market.intel.store.get_cached_body(by_ext["pdf-2"]) is None

                res3 = await market.intel.read_event_body(by_ext["bin-1"])
                assert res3["body"] == "Clean fallback text"
                assert market.intel.store.get_cached_body(by_ext["bin-1"]) is None
        finally:
            await market.close()

    asyncio.run(main())


def test_events_view_preserves_wscn_nasdaq_and_filing_errors_and_usd_fx_both_economies(tmp_path: Path):
    """Audit #8 #11 & #11 #8: events_view must surface wscn_lives/nasdaq_earnings/filings errors,
    and USD FX pairs must include BOTH base & quote macro economies."""
    # #11 #8: USD FX pairs keep both economies
    assert intel_mod.IntelService._macro_countries_for_records([{"venueId": "FX", "assetClass": "fx", "symbol": "EURUSD"}]) == {"EU", "US"}
    assert intel_mod.IntelService._macro_countries_for_records([{"venueId": "FX", "assetClass": "fx", "symbol": "USD/JPY"}]) == {"US", "JP"}
    assert intel_mod.IntelService._macro_countries_for_records([{"venueId": "FX", "assetClass": "fx", "symbol": "GBPUSD=X"}]) == {"UK", "US"}
    assert intel_mod.IntelService._macro_countries_for_records([{"venueId": "FX", "assetClass": "precious_metal", "symbol": "XAUUSD"}]) == {"US"}

    # #8 #11: events_view preserves wscn_lives, nasdaq_earnings:*, em_filing:*, hkex:*, sec:*, crypto_ann:all
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            market.intel._last_errors["wscn_lives"] = "wscn failed"
            market.intel._last_errors["nasdaq_earnings:2026-12-03"] = "nasdaq failed"
            market.intel._last_errors["em_filing:rolling"] = "em filing failed"
            market.intel._last_errors["hkex:rolling"] = "hkex failed"
            market.intel._last_errors["sec:rolling"] = "sec failed"
            market.intel._last_errors["crypto_ann:all"] = "crypto ann failed"

            ev_zh = await market.board.events_view({"language": "zh-CN"}, None)
            for key in ("wscn_lives", "nasdaq_earnings:2026-12-03", "em_filing:rolling", "hkex:rolling", "sec:rolling", "crypto_ann:all"):
                assert key in ev_zh["errors"], f"Expected {key} in events_view errors"
        finally:
            await market.close()

    asyncio.run(main())


def test_seven_day_calendar_window_multi_day_nasdaq_and_dynamic_error_localization(tmp_path: Path):
    """Slice B: 7-day calendar window (-1d..+5d), WSCN -2d..+6d fetch, multi-day weekday Nasdaq earnings,
    cold macro wait even when earnings exist, and dynamic localization of intel._last_errors."""
    from urllib.parse import parse_qs, urlparse

    from modules.market.backend.common import DAY_NS, now_ns
    from modules.market.backend.network import status_error

    prev_files = dict(sdk_i18n._files)
    prev_platform_files = dict(sdk_i18n._platform_files)
    prev_lang = sdk_i18n.language()
    try:
        sdk_i18n.configure({"zh-CN": Path("modules/market/locales/zh-CN.json")}, "en")

        async def main():
            now = now_ns()
            future_3d_s = int((now + 3 * DAY_NS) // NS)
            wscn_cal = json.dumps({
                "data": {
                    "items": [{
                        "id": 9901,
                        "title": "美国非农就业人口变动",
                        "country": "美国",
                        "country_id": "US",
                        "importance": 3,
                        "public_date": future_3d_s,
                        "actual": "",
                        "forecast": "18.0",
                        "previous": "15.0",
                        "unit": "万人",
                        "calendar_type": "FD",
                    }]
                }
            }).encode("utf-8")
            nasdaq_ok = json.dumps({"data": {"rows": []}}).encode("utf-8")

            market = Market(None, tmp_path / "m", sources=[])
            try:
                # 1. Cached MarketError in intel._last_errors re-localizes dynamically on language switch
                async def _fail_ff():
                    raise status_error("wscn_calendar", 503, "")

                await market.intel._run_refresh("wscn_calendar", 900.0, _fail_ff, wait=True, force=True)
                assert market.intel._last_errors["wscn_calendar"] == "Can't reach WallstreetCN. Check your network or proxy."
                assert market.intel.errors("en") == {}
                sdk_i18n.set_language("zh-CN")
                assert market.intel.errors("zh-CN")["wscn_calendar"] == "连不上 华尔街见闻，检查网络或代理"
                sdk_i18n.set_language("en")

                # Clear error and verify 7-day calendar refresh & cold macro wait when earnings already exist
                market.intel._last_errors.pop("wscn_calendar", None)
                market.intel._last_error_objs.pop("wscn_calendar", None)
                market.intel.store.upsert_many([{
                    "kind": "earnings",
                    "provider": "nasdaq_earnings",
                    "externalId": "AAPL:seed",
                    "title": "AAPL Seed Earnings",
                    "symbol": "AAPL",
                    "eventTimeNs": now + DAY_NS,
                }])

                with _LocalServer({
                    "/wscn_cal": (200, "application/json", wscn_cal),
                    "/nasdaq": (200, "application/json", nasdaq_ok),
                }) as srv:
                    market.intel.wscn_calendar_url = f"{srv.base_url}/wscn_cal"
                    market.intel.nasdaq_earnings_url = f"{srv.base_url}/nasdaq"
                    # Mark flashes/announcements fresh so events_view only exercises calendar cold start
                    now_mono = 1e12
                    for k in ("flashes:zh-CN", "announcements:ALL"):
                        market.intel._refreshed_at[k] = now_mono

                    ev = await market.board.events_view({"language": "zh-CN"}, None)
                    cal_titles = {c["title"] for c in ev["calendar"]}
                    assert "美国非农就业人口变动" in cal_titles
                    assert "AAPL Seed Earnings" in cal_titles
                    assert isinstance(ev["syncingCalendar"], bool)
                    assert isinstance(ev["syncingStream"], bool)

                    wscn_urls = [u for u in srv.full_hits if u.startswith("/wscn_cal")]
                    assert len(wscn_urls) == 1
                    wscn_qs = parse_qs(urlparse(wscn_urls[0]).query)
                    span_s = int(wscn_qs["end"][0]) - int(wscn_qs["start"][0])
                    assert span_s == 8 * 86400

                    nasdaq_urls = [u for u in srv.full_hits if u.startswith("/nasdaq")]
                    nasdaq_dates = [parse_qs(urlparse(u).query)["date"][0] for u in nasdaq_urls]
                    # 7 calendar days (-1d..+5d) contain 5 weekdays -> 5 concurrent weekday fetches, 0 weekend dates
                    assert 4 <= len(nasdaq_dates) <= 6
                    for ds in nasdaq_dates:
                        assert datetime.strptime(ds, "%Y-%m-%d").weekday() < 5
            finally:
                await market.close()

        asyncio.run(main())
    finally:
        sdk_i18n.configure(prev_files, prev_lang, prev_platform_files)


def test_sec_url_guards_ixbrl_resolution_country_matching_and_events_pagination(tmp_path: Path):
    from modules.market.backend.common import DAY_NS, NS
    from modules.market.backend.intel import (
        IntelService,
        _is_sec_gov_url,
        resolve_sec_index_document_url,
    )

    # Strict sec.gov host/scheme allowlist
    for ok_url in ("https://sec.gov/Archives/a.htm", "https://data.sec.gov/sub.json", "http://SEC.GOV./a.htm"):
        assert _is_sec_gov_url(ok_url) is True
    for bad_url in ("https://evilsec.gov/a.htm", "https://sec.gov.evil.com/a.htm", "ftp://www.sec.gov/a.htm", "javascript://sec.gov/x", ""):
        assert _is_sec_gov_url(bad_url) is False

    # iXBRL /ix?doc= stripping on SEC index pages
    idx_html = '<table><tr><td>8-K</td><td><a href="/ix?doc=/Archives/edgar/data/1/primary8k.htm">p</a></td></tr></table>'
    assert resolve_sec_index_document_url(idx_html, "https://www.sec.gov/Archives/edgar/data/1/0001-index.htm") == "https://www.sec.gov/Archives/edgar/data/1/primary8k.htm"

    # Macro country matching edge cases
    assert IntelService._event_matches_countries({"country": "CH", "provider": "wscn_calendar"}, {"CN"}) is True
    assert IntelService._event_matches_countries({"currency": "JPY"}, {"JP"}) is True
    assert IntelService._event_matches_countries({"title": "FOMC Press Conference"}, {"US"}) is True
    assert IntelService._event_matches_countries({"country": "JP", "currency": "JPY"}, {"US"}) is False

    # Cursor pagination across actions + earnings + macro with country filter
    async def run():
        m = Market(None, tmp_path / "m_ev_page", sources=[])
        try:
            iid = m.identity.upsert_listings("US", [{"code": "AAPL", "name": "Apple", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}], source="test")[0]
            div_ns = int(datetime(2026, 2, 10, tzinfo=UTC).timestamp()) * NS
            split_ns = int(datetime(2026, 3, 10, tzinfo=UTC).timestamp()) * NS
            m.actions.write(iid, [
                {"kind": "cash_dividend", "exDate": div_ns, "amount": 0.25, "currency": "USD"},
                {"kind": "split", "exDate": split_ns, "ratio": 2.0},
            ], start=div_ns - DAY_NS, end=split_ns + DAY_NS, source="yfinance", revision=1)
            earn_ns = int(datetime(2026, 5, 1, tzinfo=UTC).timestamp()) * NS
            m.research.documents["earnings_dates"].write(iid, {"source": "yfinance", "rows": [{"date": earn_ns, "knownAt": earn_ns, "epsEstimate": 1.65, "epsActual": 1.75}]})
            m.intel.store.upsert_many([
                {"kind": "macro", "provider": "forexfactory", "externalId": "us-cpi", "title": "US CPI", "country": "US", "currency": "USD", "importance": 3, "eventTimeNs": int(datetime(2026, 4, 15, 12, 30, tzinfo=UTC).timestamp()) * NS},
                {"kind": "macro", "provider": "forexfactory", "externalId": "jp-cpi", "title": "JP CPI", "country": "JP", "currency": "JPY", "importance": 3, "eventTimeNs": int(datetime(2026, 4, 16, 12, 30, tzinfo=UTC).timestamp()) * NS},
            ])
            base = {"instrumentId": iid, "kinds": ["actions", "earnings", "macro"], "language": "en", "asOf": "2026-09-01", "start": "2026-01-01", "end": "2026-09-01", "limit": 2}
            p1 = await m.intel.read_events(base)
            p2 = await m.intel.read_events({**base, "cursor": p1["nextCursor"], "limit": 10})
            assert p1["total"] == 4 and len(p1["events"]) == 2 and p1["nextCursor"] == "2" and p2["nextCursor"] is None
            assert {e["mark"] for e in p1["events"] + p2["events"]} == {"D", "S", "E", "M"}
        finally:
            await m.close()

    asyncio.run(run())

# ── Synthesizing & enriching earnings events from research store ────────────

def _ev_seed_equity(market: Market, market_code: str, code: str, name: str, *, closes: list[float]) -> str:
    iid = market.identity.upsert_listings(market_code, [{"code": code, "name": name, "assetClass": "equity", "currency": "USD"}], source="test")[0]
    day0 = (datetime.now(UTC) - timedelta(days=max(len(closes), 1) + 3)).date().isoformat()
    base = int(datetime.fromisoformat(day0).replace(tzinfo=UTC).timestamp()) * NS
    n = len(closes)
    t_arr = np.asarray([base + i * DAY_NS for i in range(n)], dtype=np.int64)
    c_arr = np.asarray(closes, dtype=np.float64)
    v_arr = np.full(n, 10_000.0, dtype=np.float64)
    market.store.write(SeriesKey(iid, "ohlcv", "last", "regular", "1d"), {
        "time": t_arr, "close_time": t_arr + DAY_NS,
        "open": c_arr * 0.99, "high": c_arr * 1.02, "low": c_arr * 0.98,
        "close": c_arr, "volume": v_arr, "turnover": c_arr * v_arr,
    }, source="test")
    return iid


def test_read_events_synthesizes_and_enriches_earnings_from_research(tmp_path: Path):
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            aapl_id = _ev_seed_equity(market, "US", "AAPL", "Apple", closes=[220.0, 225.0])
            q3_24_end = int(datetime(2024, 9, 30, tzinfo=UTC).timestamp()) * NS
            q3_24_known = int(datetime(2024, 11, 1, tzinfo=UTC).timestamp()) * NS
            q3_25_end = int(datetime(2025, 9, 30, tzinfo=UTC).timestamp()) * NS
            q3_25_known = int(datetime(2025, 10, 30, tzinfo=UTC).timestamp()) * NS
            future_known = now_ns() + 30 * DAY_NS

            market.research.write_financials(aapl_id, {
                "source": "sec",
                "fetchedAt": now_ns(),
                "revision": 1,
                "rows": [
                    {"metric": "us-gaap:Revenues", "periodEnd": str(q3_24_end), "periodKind": "FQ", "value": 90e9, "currency": "USD", "knownAt": str(q3_24_known)},
                    {"metric": "us-gaap:NetIncomeLoss", "periodEnd": str(q3_24_end), "periodKind": "FQ", "value": 20e9, "currency": "USD", "knownAt": str(q3_24_known)},
                    {"metric": "us-gaap:Revenues", "periodEnd": str(q3_25_end), "periodKind": "FQ", "value": 99e9, "currency": "USD", "knownAt": str(q3_25_known)},
                    {"metric": "us-gaap:NetIncomeLoss", "periodEnd": str(q3_25_end), "periodKind": "FQ", "value": 24e9, "currency": "USD", "knownAt": str(q3_25_known)},
                    # Future knownAt row MUST NOT leak
                    {"metric": "us-gaap:Revenues", "periodEnd": str(q3_25_end), "periodKind": "FQ", "value": 999e9, "currency": "USD", "knownAt": str(future_known)},
                ],
            })
            market.research.documents["earnings_dates"].write(aapl_id, {
                "source": "yahoo",
                "fetchedAt": now_ns(),
                "revision": 1,
                "rows": [{"date": str(q3_25_known), "epsEstimate": 1.60, "epsActual": 1.72, "knownAt": str(q3_25_known)}],
            })

            page = await market.intel.read_events({
                "instrumentId": aapl_id,
                "kinds": ["earnings"],
                "start": "2025-10-01",
                "end": "2025-11-15",
            })
            validated = outputs.EventsPage.model_validate(page)
            assert validated.total == 1
            ev = validated.events[0]
            assert ev.mark == "E"
            assert ev.details["epsActual"] == 1.72
            assert ev.details["epsEstimate"] == 1.60
            assert ev.details["revenue"] == pytest.approx(99e9)
            assert ev.details["revenueYoY"] == pytest.approx(10.0)
            assert ev.details["netIncome"] == pytest.approx(24e9)
            assert ev.details["netIncomeYoY"] == pytest.approx(20.0)
            assert ev.details["currency"] == "USD"
        finally:
            await market.close()

    asyncio.run(main())
