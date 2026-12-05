"""Characterization and locking tests for Market Intel refactor (Lane 1).

Covers:
- Full symbol export compatibility for ``intel`` and ``intel_parsers``
- Safe HTTP host / SSRF checks (strict ``sec.gov`` hostname check, 10MB body cap, binary/PDF guard)
- ``_ArticleExtractor``, ``extract_article_text``, and ``is_nav_or_junk_text``
- News/RSS, economic calendar, Nasdaq earnings, Eastmoney financial summary, SEC/CN/HK filings,
  and crypto exchange announcement parsers
- ``IntelStore`` dedup, tiered retention, provider switches, and bounded LRU body cache
- ``IntelService`` async fetchers, refresh orchestration, error isolation, ``read_events``
  (corporate actions + PIT financials/earnings synthesis + macro filtering), and ``read_event_body``
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from talyx_sdk.errors import ContractError

from modules.market.backend import intel as intel_mod
from modules.market.backend import intel_parsers as parsers_mod
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns
from modules.market.backend.intel import (
    DEFAULT_RSS_URLS,
    FLASH_PROVIDERS,
    MAX_EVENT_BODY_BYTES,
    IntelService,
    IntelStore,
    _ArticleExtractor,
    _clean_stat,
    _extract_eastmoney_art_code,
    _extract_sec_accession,
    _is_binary_or_pdf,
    _is_sec_gov_url,
    _normalize_metric_key,
    _normalize_region,
    _parse_iso_or_rfc_dt,
    _parse_market_cap_usd,
    _parse_shanghai_dt,
    _split_cn_flash,
    clean_news_text,
    egress_source_id,
    extract_article_text,
    extract_mainstream_coin,
    is_cn_non_financial_noise,
    is_nav_or_junk_text,
    is_non_macro_calendar_event,
    match_exchange_announcement_coin,
    normalize_title,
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
    provider_display_name,
    resolve_sec_index_document_url,
    title_similarity,
    title_trigrams,
)


class _LocalHTTPServer:
    """Zero-network local HTTP server for replaying deterministic test fixtures."""

    def __init__(self, handler_fn):
        self._handler_fn = handler_fn
        self.requests: list[tuple[str, dict[str, str]]] = []
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                parent.requests.append((self.path, hdrs))
                status, ctype, body = parent._handler_fn(self.path, hdrs)
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                return

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._srv.server_address[1]}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self) -> _LocalHTTPServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._srv.shutdown()
        self._srv.server_close()


# ── 1. Symbol export compatibility ──────────────────────────────────────────


def test_symbol_exports_and_constants():
    expected_intel_symbols = {
        "BINANCE_ANN_URL",
        "BYBIT_ANN_URL",
        "CRYPTO_RSS_PROVIDERS",
        "DEDUP_SIMILARITY_THRESHOLD",
        "DEDUP_WINDOW_NS",
        "DEFAULT_BODY_CACHE_MAX_BYTES",
        "DEFAULT_RSS_URLS",
        "EASTMONEY_FILINGS_URL",
        "EASTMONEY_LIVE_URL",
        "EASTMONEY_NOTICE_DETAIL_URL",
        "FLASH_PROVIDERS",
        "FOREXFACTORY_URL",
        "HKEX_SEARCH_URL",
        "HKEX_STOCK_LIST_URL",
        "MAX_EVENT_BODY_BYTES",
        "NASDAQ_EARNINGS_URL",
        "NASDAQ_HEADERS",
        "OKX_ANN_URL",
        "PROVIDER_DISPLAY_NAMES",
        "SEC_CURRENT_ATOM_URL",
        "SEC_HEADERS",
        "SEC_SUBMISSIONS_URL",
        "SEC_TICKERS_URL",
        "SINA_LIVE_URL",
        "UNLINKED_RETENTION_DAYS",
        "WSCN_CALENDAR_URL",
        "WSCN_LIVES_URL",
        "YAHOO_SYMBOL_RSS_URL",
        "IntelService",
        "IntelStore",
        "_ArticleExtractor",
        "_CCY_TO_COUNTRY",
        "_CENTRAL_BANK_RE",
        "_CN_BRACKET_TITLE_RE",
        "_CN_COUNTRY_NAME_MAP",
        "_CN_FINANCE_KEEP_RE",
        "_CN_NOISE_RE",
        "_CRYPTO_TOKEN_RE",
        "_EGRESS_SOURCE_MAP",
        "_EMPTY_STAT_VALUES",
        "_EPS_PRIORITY",
        "_HOLIDAY_RE",
        "_HTML_TAG_RE",
        "_MAJOR_MACRO_FE_RE",
        "_NET_INCOME_PRIORITY",
        "_NET_INCOME_YOY_EXACT",
        "_NON_MACRO_EVENT_RE",
        "_NY",
        "_REVENUE_PRIORITY",
        "_REVENUE_YOY_EXACT",
        "_SEC_ACCESSION_RE",
        "_SHANGHAI",
        "_STRIP_TITLE_RE",
        "_WSCN_COUNTRY_MAP",
        "_clean_stat",
        "_extract_eastmoney_art_code",
        "_extract_sec_accession",
        "_is_binary_or_pdf",
        "_is_sec_gov_url",
        "_normalize_metric_key",
        "_normalize_region",
        "_parse_iso_or_rfc_dt",
        "_parse_market_cap_usd",
        "_parse_shanghai_dt",
        "_split_cn_flash",
        "_stable_id",
        "clean_news_text",
        "egress_source_id",
        "extract_article_text",
        "extract_mainstream_coin",
        "is_cn_non_financial_noise",
        "is_nav_or_junk_text",
        "is_non_macro_calendar_event",
        "match_exchange_announcement_coin",
        "normalize_title",
        "parse_crypto_exchange_announcements",
        "parse_eastmoney_filings",
        "parse_eastmoney_financial_summary",
        "parse_eastmoney_live_news",
        "parse_forexfactory_calendar",
        "parse_hkex_filings",
        "parse_hkex_stock_map",
        "parse_nasdaq_earnings",
        "parse_rss_feed",
        "parse_sec_submissions",
        "parse_sina_live_news",
        "parse_wscn_calendar",
        "parse_wscn_lives",
        "provider_display_name",
        "resolve_sec_index_document_url",
        "title_similarity",
        "title_trigrams",
    }
    for name in expected_intel_symbols:
        assert hasattr(intel_mod, name), f"intel.py missing {name}"

    expected_parser_only_extras = {
        "_HEADLINE_COIN_RULES",
        "_CATEGORY_COIN_EXACT",
        "_HTML_BLOCK_BREAK_RE",
        "_SKIP_TAGS",
        "_VOID_TAGS",
        "_BLOCK_TAGS",
        "_CHROME_ROLE_VALUES",
        "_CHROME_ATTR_RE",
        "_MAIN_ATTR_RE",
        "_NAV_HARD_PHRASES",
        "_NAV_SOFT_PHRASES",
        "_SENTENCE_END_RE",
    }
    for name in (expected_intel_symbols - {
        "IntelService",
        "IntelStore",
        "MAX_EVENT_BODY_BYTES",
        "_is_sec_gov_url",
        "_REVENUE_PRIORITY",
        "_REVENUE_YOY_EXACT",
        "_NET_INCOME_PRIORITY",
        "_NET_INCOME_YOY_EXACT",
        "_EPS_PRIORITY",
        "_normalize_metric_key",
    }) | expected_parser_only_extras:
        assert hasattr(parsers_mod, name), f"intel_parsers.py missing {name}"

    assert not hasattr(intel_mod, "parse_cninfo_filings")
    assert MAX_EVENT_BODY_BYTES == 10 * 1024 * 1024
    assert _normalize_metric_key("us-gaap:Revenues") == "revenues"
    assert "cnbc" in DEFAULT_RSS_URLS
    assert any(p["id"] == "wscn" for p in FLASH_PROVIDERS)


# ── 2. Safe HTTP / SSRF checks, binary guard, and _ArticleExtractor ─────────


def test_sec_gov_host_checks_binary_guard_and_provider_helpers():
    assert _is_sec_gov_url("https://sec.gov/Archives/edgar/data/1/doc.htm") is True
    assert _is_sec_gov_url("https://www.sec.gov/Archives/edgar/data/1/a-index.htm") is True
    assert _is_sec_gov_url("https://data.sec.gov/submissions/CIK0000320193.json") is True
    assert _is_sec_gov_url("http://SEC.GOV./Archives/a.htm") is True
    assert _is_sec_gov_url("https://evilsec.gov/a.htm") is False
    assert _is_sec_gov_url("https://sec.gov.evil.com/a.htm") is False
    assert _is_sec_gov_url("https://evil.com/sec.gov/a.htm") is False
    assert _is_sec_gov_url("ftp://www.sec.gov/a.htm") is False
    assert _is_sec_gov_url("javascript://sec.gov/alert(1)") is False
    assert _is_sec_gov_url("") is False

    assert _is_binary_or_pdf(b"%PDF-1.7 body", "", "https://example.com/x") is True
    assert _is_binary_or_pdf(b"hello", "application/pdf; charset=binary") is True
    assert _is_binary_or_pdf(b"hello", "application/octet-stream") is True
    assert _is_binary_or_pdf(b"\x00" * 16 + b"abc", "text/html") is True
    assert _is_binary_or_pdf(b"raw pdf stream", "", "https://example.com/doc.pdf?dl=1") is True
    assert _is_binary_or_pdf(b"<html><body>ok</body></html>", "text/html", "https://example.com/doc.pdf") is False
    assert _is_binary_or_pdf(b"", "text/plain") is False

    assert egress_source_id("eastmoney_live") == "eastmoney"
    assert egress_source_id("sec_edgar") == "sec"
    assert egress_source_id("yahoo_news") == "yfinance"
    assert egress_source_id("hkexnews") == "hkex"
    assert egress_source_id("cnbc") == "cnbc"

    assert provider_display_name("wscn", "en") == "WallstreetCN"
    assert provider_display_name("wscn", "zh-CN") == "华尔街见闻"
    assert provider_display_name("custom_feed", "en") == "custom_feed"
    assert provider_display_name("", "en") == ""


def test_article_extractor_and_nav_junk_guard():
    sample_html = """
    <html>
      <head><title>Ignored Title</title><style>.a{color:red;}</style></head>
      <body>
        <header><nav><a href="/">Home</a><a href="/markets">Markets</a></nav></header>
        <div class="cookie-consent">Accept all cookies</div>
        <div aria-hidden="true">Hidden helper text</div>
        <article>
          <h1>Quarterly Earnings Release</h1>
          <p>Revenue increased 18 percent year over year to 42 billion dollars.<br/>Operating margin expanded.</p>
          <p>Revenue increased 18 percent year over year to 42 billion dollars.<br/>Operating margin expanded.</p>
          <p><a href="/1">LinkOne</a> <a href="/2">LinkTwo</a></p>
          <p>Guidance for the next fiscal quarter exceeded analyst consensus estimates.</p>
        </article>
        <aside class="sidebar">Related stories and newsletter signup.</aside>
        <script>console.log("ignore");</script>
      </body>
    </html>
    """
    extractor = _ArticleExtractor()
    extractor.feed(sample_html)
    extractor.close()
    raw_out = extractor.result()
    assert "Quarterly Earnings Release" in raw_out
    assert "Revenue increased 18 percent" in raw_out
    assert "Guidance for the next fiscal quarter" in raw_out
    assert "Ignored Title" not in raw_out
    assert "Accept all cookies" not in raw_out
    assert "Hidden helper text" not in raw_out
    assert "Related stories" not in raw_out
    assert "LinkOne" not in raw_out
    # Duplicate consecutive paragraph collapsed
    assert raw_out.count("Revenue increased 18 percent") == 1

    extracted = extract_article_text(sample_html)
    assert extracted == raw_out
    assert extract_article_text("Plain financial summary sentence.") == "Plain financial summary sentence."
    assert extract_article_text("") is None
    assert extract_article_text("<nav>Skip Navigation Client Login</nav>") is None

    assert is_nav_or_junk_text("") is True
    assert is_nav_or_junk_text("%PDF-1.5 stream") is True
    assert is_nav_or_junk_text("abc\x00def") is True
    assert is_nav_or_junk_text("Please Enable JavaScript to view this page.") is True
    assert is_nav_or_junk_text("Document Format Files Sequence Filing Date Period of Report") is True
    assert is_nav_or_junk_text("Privacy Policy Terms of Use Sign In") is True
    assert is_nav_or_junk_text("Privacy Policy Terms of Use short text") is True
    assert is_nav_or_junk_text("A" * 200) is True
    assert is_nav_or_junk_text("\n".join(["Home", "Markets", "News", "Video", "Tech", "Politics"])) is True
    assert is_nav_or_junk_text("The Federal Reserve held its benchmark rate steady at 4.25% today.") is False
    assert is_nav_or_junk_text("中国人民银行今日开展1000亿元逆回购操作，利率维持不变。") is False


# ── 3. News / RSS, Calendar / Earnings, Filings, Crypto / Macro parsers ─────


def test_news_and_rss_parsers():
    assert clean_news_text("&lt;p&gt;Hello &amp; <b>World</b>&lt;/p&gt;") == "Hello & World"
    assert clean_news_text("<p>Line 1</p><p>Line 2</p>", preserve_newlines=True) == "Line 1\n\nLine 2"

    assert _split_cn_flash("【央行降准】央行宣布下调存款准备金率0.5个百分点。") == (
        "央行降准",
        "央行宣布下调存款准备金率0.5个百分点。",
    )
    long_cn = "美联储主席鲍威尔表示通胀持续放缓，今年晚些时候可能具备降息条件。" + ("市场预期利率维持在当前区间。" * 15)
    t_long, s_long = _split_cn_flash(long_cn)
    assert t_long.endswith("。")
    assert s_long == long_cn

    assert is_cn_non_financial_noise("某地发生4.5级地震，震源深度10公里") is True
    assert is_cn_non_financial_noise("某地发生4.5级地震影响芯片供应链及半导体产能") is False
    assert is_cn_non_financial_noise("英超热刺客场击败对手") is True

    assert normalize_title("【快讯】Apple Q4 Beat (Reuters)") == "appleq4beat"
    assert title_trigrams("ab") == {"ab"}
    assert title_similarity("Fed holds rates steady", "Fed holds rates steady!") == 1.0
    assert title_similarity("Fed holds rates steady", "Bitcoin hits record high") < 0.2

    assert extract_mainstream_coin("Bitcoin Cash forks again") == "BCH"
    assert extract_mainstream_coin("Ethereum surges while Bitcoin consolidates") == "ETH"
    assert extract_mainstream_coin("Macro update", ["Solana"]) == "SOL"
    assert extract_mainstream_coin("以太坊升级进展") == "ETH"

    wscn_items = parse_wscn_lives({
        "data": {
            "items": [
                {
                    "id": "101",
                    "title": "",
                    "content_text": "【比特币突破新高】比特币现货ETF净流入创新高。",
                    "content_more": "机构资金持续入场。",
                    "display_time": 1760000000,
                    "score": 3,
                    "uri": "https://wallstreetcn.com/livenews/101",
                    "channels": ["global-channel"],
                },
                {
                    "id": "102",
                    "content_text": "某地发生5.1级地震，震源深度12公里。",
                    "display_time": 1760000100,
                    "score": 1,
                },
            ]
        }
    })
    assert len(wscn_items) == 1
    assert wscn_items[0]["provider"] == "wscn"
    assert wscn_items[0]["importance"] == 3
    assert wscn_items[0]["coin"] == "BTC"
    assert "机构资金持续入场" in wscn_items[0]["summary"]

    em_live = parse_eastmoney_live_news({
        "data": {
            "fastNewsList": [
                {
                    "code": "em-1",
                    "title": "A股午盘走高",
                    "summary": "【A股午盘走高】沪指涨超1%，半导体板块领涨。",
                    "showTime": "2026-06-01 11:30:00",
                    "titleColor": 1,
                    "url": "https://finance.eastmoney.com/a/em-1.html",
                    "stockList": ["600519"],
                }
            ]
        }
    })
    assert len(em_live) == 1
    assert em_live[0]["importance"] == 3
    assert em_live[0]["title"] == "A股午盘走高"
    assert em_live[0]["summary"] == "沪指涨超1%，半导体板块领涨。"

    sina_live = parse_sina_live_news({
        "result": {
            "data": {
                "feed": {
                    "list": [
                        {
                            "id": "sina-1",
                            "rich_text": "【央行开展逆回购】今日净投放500亿元。",
                            "create_time": "2026-06-01 09:20:00",
                            "tag": [{"name": "央行"}],
                            "docurl": "https://finance.sina.com.cn/7x24/sina-1",
                        }
                    ]
                }
            }
        }
    })
    assert len(sina_live) == 1
    assert sina_live[0]["importance"] == 3
    assert sina_live[0]["title"] == "央行开展逆回购"

    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
      <channel>
        <item>
          <title>Bitcoin Rally Accelerates</title>
          <link>https://coindesk.com/btc-rally</link>
          <guid>cd-1</guid>
          <pubDate>Mon, 01 Jun 2026 12:00:00 GMT</pubDate>
          <description>&lt;p&gt;BTC breaks higher.&lt;/p&gt;</description>
          <category>Bitcoin</category>
          <dc:subject>Markets</dc:subject>
        </item>
      </channel>
    </rss>"""
    cd_items = parse_rss_feed(rss_xml, "coindesk")
    assert len(cd_items) == 1
    assert cd_items[0]["coin"] == "BTC"
    assert cd_items[0]["meta"]["categories"] == ["Bitcoin", "Markets"]
    assert cd_items[0]["summary"] == "BTC breaks higher."

    atom_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <title>FOMC Statement</title>
        <id>fed-1</id>
        <updated>2026-06-01T18:00:00Z</updated>
        <link href="https://www.federalreserve.gov/newsevents/pressreleases/monetary20260601a.htm"/>
        <summary>Rate decision summary.</summary>
        <category term="Monetary Policy"/>
      </entry>
    </feed>"""
    fed_items = parse_rss_feed(atom_xml, "fed")
    assert len(fed_items) == 1
    assert fed_items[0]["importance"] == 2
    assert fed_items[0]["coin"] is None
    assert parse_rss_feed("<broken", "cnbc") == []


def test_calendar_earnings_and_financial_summary_parsers():
    assert _normalize_region("CH", None, source="wscn") == ("CN", "CNY")
    assert _normalize_region("TE", None, source="wscn") == ("EU", "EUR")
    assert _normalize_region("CH", "CHF") == ("CH", "CHF")
    assert _normalize_region("USD", "USD") == ("US", "USD")
    assert _normalize_region("", "", country_name="中国香港") == ("HK", "HKD")

    assert _clean_stat("--") is None
    assert _clean_stat("$N/A") is None
    assert _clean_stat("3.2%") == "3.2%"

    assert _parse_market_cap_usd("$3.2T") == pytest.approx(3.2e12)
    assert _parse_market_cap_usd("$55B") == pytest.approx(5.5e10)
    assert _parse_market_cap_usd("120M") == pytest.approx(1.2e8)
    assert _parse_market_cap_usd(42) == 42.0
    assert _parse_market_cap_usd("bad") is None

    assert is_non_macro_calendar_event("Fed Interest Rate Decision", calendar_type="FE", has_figures=False) is False
    assert is_non_macro_calendar_event("US Bank Holiday", impact="Holiday") is True
    assert is_non_macro_calendar_event("Apple Annual Shareholder Meeting") is True
    assert is_non_macro_calendar_event("Random Industry Forum", calendar_type="FE", has_figures=False) is True
    assert is_non_macro_calendar_event("OPEC Ministerial Meeting", calendar_type="FE", has_figures=False) is False

    wscn_cal = parse_wscn_calendar({
        "data": {
            "items": [
                {
                    "id": "cal-1",
                    "title": "美国CPI同比",
                    "public_date": 1760000000,
                    "country_id": "US",
                    "country": "美国",
                    "importance": 3,
                    "actual": "2.9",
                    "forecast": "3.0",
                    "previous": "3.1",
                    "unit": "%",
                    "calendar_type": "FD",
                },
                {
                    "id": "cal-2",
                    "title": "某公司新品发布会",
                    "public_date": 1760003600,
                    "country_id": "CH",
                    "country": "中国",
                    "importance": 3,
                    "calendar_type": "FE",
                },
            ]
        }
    })
    assert len(wscn_cal) == 2
    assert wscn_cal[0]["actual"] == "2.9%"
    assert wscn_cal[0]["country"] == "US"
    assert wscn_cal[0]["importance"] == 3
    assert wscn_cal[1]["country"] == "CN"
    assert wscn_cal[1]["meta"]["nonMacro"] is True
    assert wscn_cal[1]["importance"] == 1

    ff_payload = [
        {"title": "FOMC Rate Decision", "country": "USD", "date": "2026-06-10T14:00:00-04:00", "impact": "High", "forecast": "4.25%", "previous": "4.25%"},
        {"title": "FOMC Rate Decision", "country": "USD", "date": "2026-06-10T14:00:00-04:00", "impact": "High", "forecast": "4.25%", "previous": "4.25%"},
        {"title": "Bank Holiday", "country": "GBP", "date": "2026-06-11T00:00:00-04:00", "impact": "Holiday"},
    ]
    ff_a = parse_forexfactory_calendar(ff_payload)
    ff_b = parse_forexfactory_calendar(list(reversed(ff_payload)))
    assert len(ff_a) == 2
    assert {e["externalId"] for e in ff_a} == {e["externalId"] for e in ff_b}
    fomc = next(e for e in ff_a if e["kind"] == "central_bank")
    assert fomc["country"] == "US" and fomc["currency"] == "USD" and fomc["importance"] == 3

    nq = parse_nasdaq_earnings(
        {
            "data": {
                "rows": [
                    {
                        "symbol": "AAPL",
                        "name": "Apple Inc.",
                        "time": "time-after-hours",
                        "fiscalQuarterEnding": "Mar/2026",
                        "epsForecast": "$1.62",
                        "eps": "$1.68",
                        "lastYearEPS": "$1.53",
                        "marketCap": "$3,400,000,000,000",
                    },
                    {
                        "symbol": "MIDC",
                        "name": "Mid Corp",
                        "time": "time-pre-market",
                        "fiscalQuarterEnding": "Mar/2026",
                        "epsForecast": "$N/A",
                        "marketCap": "$20,000,000,000",
                    },
                ]
            }
        },
        "2026-05-01",
    )
    assert len(nq) == 2
    assert nq[0]["importance"] == 3 and nq[0]["actual"] == "$1.68"
    assert nq[1]["importance"] == 2 and nq[1]["forecast"] is None

    fin = parse_eastmoney_financial_summary(
        {
            "result": {
                "data": [
                    {
                        "REPORT_DATE": "2026-03-31 00:00:00",
                        "REPORT_DATE_NAME": "2026一季报",
                        "NOTICE_DATE": "2026-04-28 00:00:00",
                        "TOTAL_OPERATE_INCOME": 1200000000,
                        "TOTAL_OPERATE_INCOME_YOY": 12.5,
                        "PARENT_NETPROFIT": 300000000,
                        "PARENT_NETPROFIT_YOY": "--",
                        "ROEJQ": 6.2,
                        "BASIC_EPS": 1.25,
                    }
                ]
            }
        },
        market="CN",
        period_scope="auto",
    )
    assert len(fin) == 1
    assert fin[0]["currency"] == "CNY"
    assert fin[0]["periodScope"] == "cumulative"
    assert fin[0]["netIncomeYoY"] is None
    assert fin[0]["eps"] == pytest.approx(1.25)


def test_filings_and_crypto_announcement_parsers():
    assert _extract_sec_accession("urn:tag:0000320193-26-000012") == "0000320193-26-000012"
    assert _extract_eastmoney_art_code({"meta": {"artCode": "AN2026001"}}) == "AN2026001"
    assert _extract_eastmoney_art_code({"url": "https://data.eastmoney.com/notices/detail/600519/AN2026002.html"}) == "AN2026002"
    assert _extract_eastmoney_art_code({"provider": "eastmoney_filings", "externalId": "AN2026003"}) == "AN2026003"

    index_html = """
    <table class="tableFile">
      <tr><td>1</td><td>EX-99.1</td><td><a href="/Archives/edgar/data/1/ex99.htm">ex99.htm</a></td></tr>
      <tr><td>2</td><td>8-K</td><td><a href="/ix?doc=/Archives/edgar/data/1/primary8k.htm">primary8k.htm</a></td></tr>
      <tr><td>3</td><td>Complete</td><td><a href="/Archives/edgar/data/1/full.txt">full.txt</a></td></tr>
    </table>
    """
    resolved = resolve_sec_index_document_url(index_html, "https://www.sec.gov/Archives/edgar/data/1/0001-index.htm")
    assert resolved == "https://www.sec.gov/Archives/edgar/data/1/primary8k.htm"

    sec_items = parse_sec_submissions(
        {
            "cik": "0000320193",
            "filings": {
                "recent": {
                    "form": ["10-K", "4"],
                    "accessionNumber": ["0000320193-26-000010", "0000320193-26-000011"],
                    "acceptanceDateTime": ["2026-05-01T20:30:00.000Z", "2026-05-02T14:00:00.000Z"],
                    "filingDate": ["2026-05-01", "2026-05-02"],
                    "primaryDocument": ["aapl-20260328.htm", "form4.xml"],
                    "primaryDocDescription": ["Annual Report", "Statement of Changes"],
                }
            },
        },
        "AAPL",
        "inst-aapl",
    )
    assert len(sec_items) == 2
    assert sec_items[0]["importance"] == 3
    assert sec_items[0]["url"] == "https://www.sec.gov/Archives/edgar/data/320193/000032019326000010/aapl-20260328.htm"
    assert sec_items[1]["importance"] == 1

    em_filings = parse_eastmoney_filings(
        {
            "data": {
                "list": [
                    {
                        "art_code": "AN2026001",
                        "title_ch": "2025年年度报告摘要",
                        "codes": [{"stock_code": "600519", "market_code": "1", "short_name": "贵州茅台"}],
                        "columns": [{"column_name": "年报"}],
                        "display_time": "2026-04-20 18:00:00",
                    }
                ]
            }
        },
        code_to_id={"600519.SH": "inst-moutai"},
    )
    assert len(em_filings) == 1
    assert em_filings[0]["symbol"] == "600519.SH"
    assert em_filings[0]["instrumentId"] == "inst-moutai"
    assert em_filings[0]["importance"] == 2

    hk_map = parse_hkex_stock_map([{"c": "700", "i": "12345"}])
    assert hk_map["00700"] == "12345" and hk_map["00700.HK"] == "12345"
    hk_filings = parse_hkex_filings(
        {
            "result": json.dumps([
                {
                    "NEWS_ID": "hk-1",
                    "TITLE": "Annual Results Announcement",
                    "STOCK_CODE": "00700<br/>00700",
                    "STOCK_NAME": "TENCENT",
                    "DATE_TIME": "20/03/2026 17:15",
                    "FILE_LINK": "/listedco/listconews/sehk/2026/0320/doc.pdf",
                    "LONG_TEXT": "Results",
                }
            ])
        },
        code_to_id={"00700.HK": "inst-700"},
    )
    assert len(hk_filings) == 1
    assert hk_filings[0]["symbol"] == "00700.HK"
    assert hk_filings[0]["url"] == "https://www1.hkexnews.hk/listedco/listconews/sehk/2026/0320/doc.pdf"

    tokens = {"BTC/USDT": ("BTC", "inst-btc"), "ETHUSDT": ("ETH", "inst-eth")}
    assert match_exchange_announcement_coin("binance", "Binance Lists BTC/USDT Margin Pair", tokens) == (
        "BTC",
        "inst-btc",
        "BTC/USDT",
    )
    bn_ann = parse_crypto_exchange_announcements(
        "binance",
        {
            "data": {
                "catalogs": [
                    {
                        "catalogName": "New Listings",
                        "articles": [
                            {"id": 1, "code": "abc", "title": "Binance Updates ETHUSDT Leverage", "releaseDate": 1760000000000},
                            {"id": 2, "code": "def", "title": "Scheduled Wallet Maintenance", "releaseDate": 1760000001000},
                        ],
                    }
                ]
            }
        },
        tokens,
    )
    assert len(bn_ann) == 2
    assert bn_ann[0]["coin"] == "ETH" and bn_ann[0]["importance"] == 2
    assert bn_ann[1]["coin"] is None and bn_ann[1]["importance"] == 1

    okx_ann = parse_crypto_exchange_announcements(
        "okx",
        {"data": [{"details": [{"title": "OKX Lists BTC/USDT", "pTime": "1760000000000", "url": "https://okx.com/a1", "annType": "Listing"}]}]},
        tokens,
    )
    assert len(okx_ann) == 1 and okx_ann[0]["coin"] == "BTC"

    bybit_ann = parse_crypto_exchange_announcements(
        "bybit",
        {"result": {"list": [{"title": "Bybit ETHUSDT Update", "dateTimestamp": 1760000000000, "url": "https://bybit.com/b1", "type": {"title": "Spot"}}]}},
        tokens,
    )
    assert len(bybit_ann) == 1 and bybit_ann[0]["coin"] == "ETH"


def test_macro_country_matching_and_calendar_providers():
    assert IntelService.calendar_providers("en") == ["forexfactory", "nasdaq_earnings"]
    assert IntelService.calendar_providers("en", include_earnings=False) == ["forexfactory"]
    assert IntelService.calendar_providers("zh-CN") == ["wscn_calendar", "nasdaq_earnings"]
    assert IntelService.excluded_calendar_providers("en") == ["wscn_calendar"]
    assert IntelService.excluded_calendar_providers("zh-CN") == ["forexfactory"]

    assert IntelService._macro_countries_for_records([]) is None
    assert IntelService._macro_countries_for_records([{"venueId": "CN", "symbol": "600519.SH"}]) == {"CN", "US"}
    assert IntelService._macro_countries_for_records([{"venueId": "HK", "symbol": "00700.HK"}]) == {"CN", "HK", "US"}
    assert IntelService._macro_countries_for_records([{"venueId": "FX", "assetClass": "fx", "symbol": "EURUSD"}]) == {"EU", "US"}
    assert IntelService._macro_countries_for_records([{"venueId": "FX", "assetClass": "precious_metal", "symbol": "XAUUSD"}]) == {"US"}
    assert IntelService._macro_countries_for_records([{"venueId": "binance", "identityVersion": 1, "symbol": "BTC/USDT"}]) == {"US"}

    assert IntelService._event_matches_countries({"country": "US"}, None) is True
    assert IntelService._event_matches_countries({"country": "CH", "provider": "wscn_calendar"}, {"CN"}) is True
    assert IntelService._event_matches_countries({"currency": "JPY"}, {"JP"}) is True
    assert IntelService._event_matches_countries({"title": "FOMC Press Conference"}, {"US"}) is True
    assert IntelService._event_matches_countries({"title": "China PBOC Briefing"}, {"CN"}) is True
    assert IntelService._event_matches_countries({"country": "JP", "currency": "JPY"}, {"US"}) is False


# ── 4. IntelStore persistence, dedup, retention, and LRU body cache ─────────


def test_intel_store_dedup_retention_and_lru_cache(tmp_path: Path):
    toggled: list[tuple[str, bool]] = []
    store = IntelStore(
        tmp_path / "intel.sqlite",
        max_body_cache_bytes=120,
        on_provider_toggle=lambda p, e: toggled.append((p, e)),
    )
    try:
        now = now_ns()
        old = now - 100 * DAY_NS
        stats = store.upsert_many([
            # Unlinked old news -> should be purged
            {"kind": "news", "provider": "cnbc", "externalId": "old-1", "title": "Old unlinked flash", "eventTimeNs": old, "publishedAtNs": old},
            # Linked old news -> permanent=1, must survive purge
            {"kind": "news", "provider": "coindesk", "externalId": "old-btc", "title": "Old BTC flash", "coin": "BTC", "eventTimeNs": old, "publishedAtNs": old},
            # News 3-gram dedup merge
            {"kind": "news", "provider": "cnbc", "externalId": "dup-1", "title": "Federal Reserve keeps benchmark rates unchanged", "summary": "Short", "importance": 1, "eventTimeNs": now},
            {"kind": "news", "provider": "fed", "externalId": "dup-2", "title": "Federal Reserve keeps benchmark rates unchanged!", "summary": "Longer authoritative summary", "importance": 3, "eventTimeNs": now + 60 * NS},
            # Macro content-fingerprint dedup
            {"kind": "macro", "provider": "wscn_calendar", "externalId": "m-1", "title": "美国CPI同比", "country": "CH", "eventTimeNs": now},
            {"kind": "macro", "provider": "wscn_calendar", "externalId": "m-2", "title": "美国CPI同比", "country": "CH", "actual": "3.0%", "eventTimeNs": now + 10 * NS},
            # Earnings same-day dedup
            {"kind": "earnings", "provider": "nasdaq_earnings", "externalId": "e-1", "title": "AAPL Q1", "symbol": "AAPL", "eventTimeNs": now},
            {"kind": "earnings", "provider": "nasdaq_earnings", "externalId": "e-2", "title": "AAPL Q1", "symbol": "AAPL", "actual": "$1.65", "eventTimeNs": now + 3600 * NS},
            # SEC accession normalization dedup
            {"kind": "filing", "provider": "sec_edgar", "externalId": "urn:0000320193-26-000099", "title": "8-K", "eventTimeNs": now},
            {"kind": "filing", "provider": "sec_edgar", "externalId": "0000320193-26-000099", "title": "8-K Updated", "eventTimeNs": now},
        ])
        assert stats == {"inserted": 6, "merged": 1, "updated": 3}

        purged = store.purge_expired(now_timestamp_ns=now)
        assert purged == 1
        assert len(store.query(kinds=["news"], coins=["BTC"], limit=10)) == 1
        crypto_news = store.query_crypto_news(["coindesk"], flash_providers=["cnbc"], limit=10)
        assert len(crypto_news) == 1

        merged_ev = next(e for e in store.query(kinds=["news"], limit=10) if e["externalId"] == "dup-1")
        assert merged_ev["importance"] == 3
        assert merged_ev["summary"] == "Longer authoritative summary"
        assert set(merged_ev["meta"]["sources"]) == {"cnbc", "fed"}

        store.set_provider_enabled("cnbc", False)
        assert toggled == [("cnbc", False)]
        en_switches = {s["id"]: s["enabled"] for s in store.provider_switches("en")}
        assert en_switches["cnbc"] is False

        # Bounded LRU cache eviction
        store.put_cached_body("ev_1", "A" * 50)
        store.put_cached_body("ev_2", "B" * 50)
        assert store.get_cached_body("ev_1") is not None  # touch ev_1 so ev_2 is LRU
        store.put_cached_body("ev_3", "C" * 50)
        assert store.get_cached_body("ev_2") is None
        assert store.get_cached_body("ev_1") is not None
        assert store.get_cached_body("ev_3") is not None
    finally:
        store.close()


# ── 5. IntelService fetchers, refresh orchestration, read_events, read_event_body ──


def test_intel_service_fetchers_refresh_and_error_isolation(tmp_path: Path):
    def handle(path: str, _hdrs: dict[str, str]):
        p = urlsplit(path).path
        qs = parse_qs(urlsplit(path).query)
        if p == "/nasdaq":
            return 200, "application/json", json.dumps({
                "data": {"rows": [{"symbol": "AAPL", "name": "Apple Inc.", "time": "time-after-hours", "fiscalQuarterEnding": "Mar/2026", "epsForecast": "$1.60", "marketCap": "$3T"}]}
            }).encode("utf-8")
        if p == "/ff":
            return 200, "application/json", json.dumps([
                {"title": "US Non-Farm Payrolls", "country": "USD", "date": "2026-06-05T08:30:00-04:00", "impact": "High", "forecast": "200K", "previous": "185K"}
            ]).encode("utf-8")
        if p == "/wscn_cal":
            return 200, "application/json", json.dumps({
                "data": {"items": [{"id": "wc-1", "title": "中国CPI同比", "public_date": 1760000000, "country_id": "CH", "country": "中国", "importance": 3, "actual": "0.5", "unit": "%"}]}
            }).encode("utf-8")
        if p == "/wscn_lives":
            return 200, "application/json", json.dumps({
                "data": {"items": [{"id": "wl-1", "content_text": "【快讯】美联储维持利率不变。", "display_time": 1760000000, "score": 3}]}
            }).encode("utf-8")
        if p == "/em_live":
            return 200, "application/json", json.dumps({
                "data": {"fastNewsList": [{"code": "eml-1", "title": "东财快讯", "summary": "沪指收涨1%。", "showTime": "2026-06-01 15:00:00", "titleColor": 1}]}
            }).encode("utf-8")
        if p == "/sina_live":
            return 200, "application/json", json.dumps({
                "result": {"data": {"feed": {"list": [{"id": "sl-1", "rich_text": "【新浪快讯】市场情绪回暖。", "create_time": "2026-06-01 15:05:00", "tag": [{"name": "焦点"}]}]}}}
            }).encode("utf-8")
        if p == "/em_filings":
            return 200, "application/json", json.dumps({
                "data": {"list": [{"art_code": "AN9001", "title_ch": "年度业绩报告", "codes": [{"stock_code": "600519", "market_code": "1"}], "display_time": "2026-06-01 18:00:00"}]}
            }).encode("utf-8")
        if p == "/hkex_map":
            return 200, "application/json", json.dumps([{"c": "00700", "i": "70001"}]).encode("utf-8")
        if p == "/hkex_search":
            return 200, "application/json", json.dumps({
                "result": json.dumps([{"NEWS_ID": "hk-901", "TITLE": "Interim Report", "STOCK_CODE": "00700", "DATE_TIME": "01/06/2026 18:00", "FILE_LINK": "/doc.pdf"}])
            }).encode("utf-8")
        if p == "/sec_tickers":
            return 200, "application/json", json.dumps({"0": {"ticker": "AAPL", "cik_str": 320193}}).encode("utf-8")
        if p == "/sec_sub/CIK0000320193.json":
            return 200, "application/json", json.dumps({
                "cik": "0000320193",
                "filings": {"recent": {"form": ["8-K"], "accessionNumber": ["0000320193-26-000101"], "acceptanceDateTime": ["2026-06-01T20:00:00.000Z"], "primaryDocument": ["k8.htm"], "primaryDocDescription": ["Current Report"]}}
            }).encode("utf-8")
        if p == "/sec_atom":
            return 200, "application/atom+xml", b"""<?xml version="1.0"?>
            <feed xmlns="http://www.w3.org/2005/Atom">
              <entry><title>8-K - Apple Inc.</title><id>urn:tag:0000320193-26-000102</id><updated>2026-06-01T21:00:00Z</updated><link href="https://www.sec.gov/Archives/edgar/data/320193/000032019326000102/0000320193-26-000102-index.htm"/></entry>
            </feed>"""
        if p == "/yahoo_rss":
            sym = (qs.get("s") or [""])[0]
            return 200, "application/rss+xml", f"<rss><channel><item><title>{sym} Earnings Preview</title><guid>yh-{sym}</guid><pubDate>Mon, 01 Jun 2026 12:00:00 GMT</pubDate></item></channel></rss>".encode()
        if p == "/cnbc_rss":
            return 200, "application/rss+xml", b"<rss><channel><item><title>US Equities Advance</title><guid>cnbc-1</guid><pubDate>Mon, 01 Jun 2026 12:00:00 GMT</pubDate></item></channel></rss>"
        if p == "/fail_rss":
            return 500, "text/plain", b"server error"
        if p == "/bn_ann":
            return 200, "application/json", json.dumps({"data": {"catalogs": [{"catalogName": "Listings", "articles": [{"id": 10, "code": "c1", "title": "Binance Lists BTC/USDT", "releaseDate": 1760000000000}]}]}}).encode("utf-8")
        if p == "/okx_ann":
            return 200, "application/json", json.dumps({"data": []}).encode("utf-8")
        if p == "/bybit_ann":
            return 200, "application/json", json.dumps({"result": {"list": []}}).encode("utf-8")
        return 404, "text/plain", b"not found"

    async def run():
        with _LocalHTTPServer(handle) as srv:
            m = Market(None, tmp_path / "m", sources=[])
            try:
                id_us = m.identity.upsert_listings("US", [{"code": "AAPL", "name": "Apple", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}], source="test")[0]
                id_cn = m.identity.upsert_listings("CN", [{"code": "600519.SH", "name": "Moutai", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}], source="test")[0]
                id_hk = m.identity.upsert_listings("HK", [{"code": "00700.HK", "name": "Tencent", "assetClass": "equity", "currency": "HKD", "calendarId": "XHKG"}], source="test")[0]
                m.identity.upsert_contracts("binance", [{
                    "venueId": "binance", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "venueSymbol": "BTCUSDT",
                    "name": "Bitcoin", "base": "BTC", "quote": "USDT", "marketType": "spot", "assetClass": "crypto",
                    "calendarId": "24_7", "active": True,
                }])

                m.intel.nasdaq_earnings_url = f"{srv.base_url}/nasdaq"
                m.intel.forexfactory_url = f"{srv.base_url}/ff"
                m.intel.wscn_calendar_url = f"{srv.base_url}/wscn_cal"
                m.intel.wscn_lives_url = f"{srv.base_url}/wscn_lives"
                m.intel.eastmoney_live_url = f"{srv.base_url}/em_live"
                m.intel.sina_live_url = f"{srv.base_url}/sina_live"
                m.intel.eastmoney_filings_url = f"{srv.base_url}/em_filings"
                m.intel.hkex_stock_list_url = f"{srv.base_url}/hkex_map"
                m.intel.hkex_search_url = f"{srv.base_url}/hkex_search"
                m.intel.sec_tickers_url = f"{srv.base_url}/sec_tickers"
                m.intel.sec_submissions_url = f"{srv.base_url}/sec_sub"
                m.intel.sec_current_atom_url = f"{srv.base_url}/sec_atom"
                m.intel.yahoo_symbol_rss_url = f"{srv.base_url}/yahoo_rss"
                m.intel.binance_ann_url = f"{srv.base_url}/bn_ann"
                m.intel.okx_ann_url = f"{srv.base_url}/okx_ann"
                m.intel.bybit_ann_url = f"{srv.base_url}/bybit_ann"
                m.intel.rss_urls = {"cnbc": f"{srv.base_url}/cnbc_rss", "fed": f"{srv.base_url}/fail_rss"}

                assert len(await m.intel.fetch_nasdaq_earnings("2026-05-01")) == 1
                assert len(await m.intel.fetch_forexfactory()) == 1
                assert len(await m.intel.fetch_wscn_calendar(1759900000, 1760100000)) == 1
                assert len(await m.intel.fetch_wscn_lives()) == 1
                assert len(await m.intel.fetch_eastmoney_live()) == 1
                assert len(await m.intel.fetch_sina_live()) == 1
                em_f = await m.intel.fetch_eastmoney_filings("600519.SH")
                assert len(em_f) == 1 and em_f[0]["instrumentId"] == id_cn
                hk_f = await m.intel.fetch_hkex_filings("00700.HK")
                assert len(hk_f) == 1 and hk_f[0]["instrumentId"] == id_hk
                sec_f = await m.intel.fetch_sec_filings("AAPL", id_us)
                assert len(sec_f) == 1 and sec_f[0]["instrumentId"] == id_us
                sec_r = await m.intel.fetch_sec_rolling()
                assert len(sec_r) == 1 and sec_r[0]["externalId"] == "0000320193-26-000102"
                yh = await m.intel.fetch_yahoo_symbol_news("AAPL")
                assert len(yh) == 1 and yh[0]["instrumentId"] == id_us
                bn = await m.intel.fetch_crypto_announcements(["binance", "okx", "bybit"])
                assert len(bn) == 1 and bn[0]["coin"] == "BTC"

                # Refresh orchestration + error isolation
                await m.intel.refresh_flashes_if_stale("en", wait=True, force=True)
                assert "rss:fed" in m.intel.errors("en")
                assert "rss:fed" not in m.intel.errors("zh-CN")
                m.intel.set_provider_enabled("fed", False)
                assert "rss:fed" not in m.intel.errors("en")

                await m.intel.refresh_announcements_if_stale(wait=True, force=True)
                assert await m.intel.refresh_instrument_filings_if_stale(m.identity.record(id_us), wait=True, force=True) is True
            finally:
                await m.close()

    asyncio.run(run())


def test_intel_service_read_events_pit_financials_actions_and_pagination(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            iid = m.identity.upsert_listings(
                "US",
                [{"code": "AAPL", "name": "Apple Inc.", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}],
                source="test",
            )[0]

            div_ns = int(datetime(2026, 2, 10, tzinfo=UTC).timestamp()) * NS
            split_ns = int(datetime(2026, 3, 10, tzinfo=UTC).timestamp()) * NS
            m.actions.write(
                iid,
                [
                    {"kind": "cash_dividend", "exDate": div_ns, "amount": 0.25, "currency": "USD"},
                    {"kind": "split", "exDate": split_ns, "ratio": 2.0},
                    {"kind": "factor", "exDate": split_ns, "dividendFactor": 0.5},
                ],
                start=div_ns - DAY_NS,
                end=split_ns + DAY_NS,
                source="yfinance",
                revision=1,
            )

            p25_end = int(datetime(2025, 3, 31, tzinfo=UTC).timestamp()) * NS
            p25_known = int(datetime(2025, 5, 1, tzinfo=UTC).timestamp()) * NS
            p26_end = int(datetime(2026, 3, 31, tzinfo=UTC).timestamp()) * NS
            p26_known = int(datetime(2026, 5, 1, tzinfo=UTC).timestamp()) * NS
            p26_restate = int(datetime(2026, 8, 1, tzinfo=UTC).timestamp()) * NS
            future_known = int(datetime(2026, 11, 1, tzinfo=UTC).timestamp()) * NS

            m.research.documents["financials"].write(
                iid,
                {
                    "rows": [
                        {"periodEnd": p25_end, "periodKind": "FQ", "knownAt": p25_known, "metric": "us-gaap:Revenues", "value": 100.0, "currency": "USD"},
                        {"periodEnd": p25_end, "periodKind": "FQ", "knownAt": p25_known, "metric": "us-gaap:NetIncomeLoss", "value": 20.0, "currency": "USD"},
                        {"periodEnd": p26_end, "periodKind": "FQ", "knownAt": p26_known, "metric": "us-gaap:Revenues", "value": 120.0, "currency": "USD"},
                        # Substring trap CostOfRevenue must NEVER overwrite Revenues
                        {"periodEnd": p26_end, "periodKind": "FQ", "knownAt": p26_restate, "metric": "us-gaap:CostOfRevenue", "value": 50.0, "currency": "USD"},
                        {"periodEnd": p26_end, "periodKind": "FQ", "knownAt": p26_restate, "metric": "us-gaap:NetIncomeLoss", "value": 30.0, "currency": "USD"},
                        {"periodEnd": p26_end, "periodKind": "FQ", "knownAt": p26_known, "metric": "us-gaap:EarningsPerShareDiluted", "value": 1.75, "currency": "USD"},
                        # Future disclosure must be excluded by asOf
                        {"periodEnd": future_known, "periodKind": "FQ", "knownAt": future_known, "metric": "revenues", "value": 999.0, "currency": "USD"},
                    ]
                },
            )
            m.research.documents["earnings_dates"].write(
                iid,
                {
                    "source": "yfinance",
                    "rows": [{"date": p26_known, "knownAt": p26_known, "epsEstimate": 1.65, "epsActual": 1.75}],
                },
            )

            macro_us_ns = int(datetime(2026, 4, 15, 12, 30, tzinfo=UTC).timestamp()) * NS
            macro_jp_ns = int(datetime(2026, 4, 16, 12, 30, tzinfo=UTC).timestamp()) * NS
            m.intel.store.upsert_many([
                {"kind": "macro", "provider": "forexfactory", "externalId": "us-cpi", "title": "US CPI y/y", "country": "US", "currency": "USD", "importance": 3, "eventTimeNs": macro_us_ns, "actual": "2.8%"},
                {"kind": "macro", "provider": "forexfactory", "externalId": "jp-cpi", "title": "JP CPI y/y", "country": "JP", "currency": "JPY", "importance": 3, "eventTimeNs": macro_jp_ns, "actual": "2.1%"},
            ])

            periods = m.intel._financial_periods_pit(iid, int(datetime(2026, 9, 1, tzinfo=UTC).timestamp()) * NS)
            assert len(periods) == 2
            q26 = periods[1]
            assert q26["revenue"] == pytest.approx(120.0)
            assert q26["revenueYoY"] == pytest.approx(20.0)
            assert q26["netIncome"] == pytest.approx(30.0)
            assert q26["netIncomeYoY"] == pytest.approx(50.0)
            assert q26["knownAtNs"] == p26_known  # anchored to earliest disclosure

            page1 = await m.intel.read_events({
                "instrumentId": iid,
                "kinds": ["actions", "earnings", "macro"],
                "language": "en",
                "asOf": "2026-09-01",
                "start": "2026-01-01",
                "end": "2026-09-01",
                "limit": 2,
            })
            assert page1["total"] == 4  # D, S, E (2026-05-01), M (US CPI; JP CPI filtered out)
            assert len(page1["events"]) == 2
            assert page1["nextCursor"] == "2"

            page2 = await m.intel.read_events({
                "instrumentId": iid,
                "kinds": ["actions", "earnings", "macro"],
                "language": "en",
                "asOf": "2026-09-01",
                "start": "2026-01-01",
                "end": "2026-09-01",
                "cursor": page1["nextCursor"],
                "limit": 10,
            })
            all_events = page1["events"] + page2["events"]
            assert page2["nextCursor"] is None
            marks = {e["mark"] for e in all_events}
            assert marks == {"D", "S", "E", "M"}
            e_ev = next(e for e in all_events if e["mark"] == "E")
            assert e_ev["details"]["revenue"] == pytest.approx(120.0)
            assert e_ev["details"]["revenueYoY"] == pytest.approx(20.0)
            assert e_ev["details"]["epsEstimate"] == pytest.approx(1.65)
            m_ev = next(e for e in all_events if e["mark"] == "M")
            assert m_ev["title"] == "US CPI y/y"
        finally:
            await m.close()

    asyncio.run(run())


def test_intel_service_read_event_body_ssrf_eastmoney_sec_and_cap(tmp_path: Path):
    big_html = b"<html><body><article>" + (b"<p>Strong revenue growth across cloud divisions.</p>\n" * 400) + b"</article></body></html>"

    def handle(path: str, _hdrs: dict[str, str]):
        p = urlsplit(path).path
        qs = parse_qs(urlsplit(path).query)
        if p == "/em_detail":
            art = (qs.get("art_code") or [""])[0]
            if art == "AN_TEXT":
                return 200, "application/json", json.dumps({
                    "data": {"notice_content": "<p>公司2025年度实现营业收入100亿元，同比增长15%。</p>", "attach_url": "https://pdf.dfcfw.com/text.pdf"}
                }).encode("utf-8")
            return 200, "application/json", json.dumps({
                "data": {"notice_content": "详见附件PDF全文", "attach_url": "https://pdf.dfcfw.com/only.pdf", "attach_type": "0"}
            }).encode("utf-8")
        if p == "/sec/0001-index.htm":
            return 200, "text/html", b'<table><tr><td>8-K</td><td><a href="/sec/doc8k.htm">doc8k.htm</a></td></tr></table>'
        if p == "/sec/doc8k.htm":
            return 200, "text/html", b"<html><body><article><p>Item 2.02 Results of Operations and Financial Condition.</p></article></body></html>"
        if p == "/article":
            return 200, "text/html", b"<html><body><article><p>Central bank officials signaled patience on monetary policy adjustments.</p></article></body></html>"
        if p == "/big":
            return 200, "text/html", big_html
        return 404, "text/plain", b"missing"

    async def run():
        with _LocalHTTPServer(handle) as srv:
            m = Market(None, tmp_path / "m", sources=[])
            try:
                now = now_ns()
                m.intel.eastmoney_notice_detail_url = f"{srv.base_url}/em_detail"
                m.intel.store.upsert_many([
                    {"kind": "news", "provider": "cnbc", "externalId": "private-ssrf", "title": "Private", "url": f"{srv.base_url}/article", "eventTimeNs": now},
                    {"kind": "news", "provider": "cnbc", "externalId": "bad-scheme", "title": "Bad", "url": "file:///etc/passwd", "eventTimeNs": now},
                    {"kind": "filing", "provider": "eastmoney_filings", "externalId": "AN_TEXT", "title": "年报公告", "url": "https://data.eastmoney.com/notices/detail/600519/AN_TEXT.html", "eventTimeNs": now},
                    {"kind": "filing", "provider": "eastmoney_filings", "externalId": "AN_PDF", "title": "PDF公告", "url": "https://data.eastmoney.com/notices/detail/600519/AN_PDF.html", "eventTimeNs": now},
                    {"kind": "filing", "provider": "sec_edgar", "externalId": "0000320193-26-000555", "title": "8-K", "url": f"{srv.base_url}/sec/0001-index.htm", "eventTimeNs": now},
                    {"kind": "news", "provider": "cnbc", "externalId": "big-1", "title": "Big", "url": f"{srv.base_url}/big", "eventTimeNs": now},
                ])
                by_ext = {r["externalId"]: r["id"] for r in m.intel.store.query(limit=20)}

                with pytest.raises(ContractError) as exc_nf:
                    await m.intel.read_event_body("ev_does_not_exist")
                assert exc_nf.value.code == "not_found"

                # Default public_body_only=True blocks private/loopback and non-http schemes
                with pytest.raises(MarketError) as exc_priv:
                    await m.intel.read_event_body(by_ext["private-ssrf"])
                assert exc_priv.value.code == "invalid_input"

                with pytest.raises(MarketError) as exc_scheme:
                    await m.intel.read_event_body(by_ext["bad-scheme"])
                assert exc_scheme.value.code == "invalid_input"

                # Eastmoney notice API works for clean text and PDF detection
                res_em = await m.intel.read_event_body(by_ext["AN_TEXT"])
                assert "实现营业收入100亿元" in res_em["body"]
                assert res_em["cached"] is False
                res_em_cached = await m.intel.read_event_body(by_ext["AN_TEXT"])
                assert res_em_cached["cached"] is True

                res_pdf = await m.intel.read_event_body(by_ext["AN_PDF"])
                assert res_pdf["contentType"] == "application/pdf"
                assert res_pdf["url"] == "https://pdf.dfcfw.com/only.pdf"
                assert m.intel.store.get_cached_body(by_ext["AN_PDF"]) is None

                # Local HTTP extraction, junk cache purge, SEC index follow, and max_body_bytes cap
                m.intel.public_body_only = False
                m.intel.store.put_cached_body(by_ext["private-ssrf"], "Skip Navigation Client Login")
                res_art = await m.intel.read_event_body(by_ext["private-ssrf"])
                assert res_art["cached"] is False
                assert "Central bank officials signaled patience" in res_art["body"]

                res_sec = await m.intel.read_event_body(by_ext["0000320193-26-000555"])
                assert "Item 2.02 Results of Operations" in res_sec["body"]
                assert res_sec["url"].endswith("/sec/doc8k.htm")

                m.intel.max_body_bytes = 1024
                res_big = await m.intel.read_event_body(by_ext["big-1"])
                assert len(res_big["body"]) <= 1024
                assert "Strong revenue growth" in res_big["body"]
            finally:
                await m.close()

    asyncio.run(run())


def test_timestamp_parsers():
    assert _parse_shanghai_dt("2026-06-01 08:00:00") == int(datetime(2026, 6, 1, 0, 0, tzinfo=UTC).timestamp()) * NS
    assert _parse_shanghai_dt("") is None
    assert _parse_iso_or_rfc_dt("1760000000") == 1760000000 * NS
    assert _parse_iso_or_rfc_dt("1760000000000") == 1760000000 * NS
    assert _parse_iso_or_rfc_dt("2026-06-01T12:00:00Z") == int(datetime(2026, 6, 1, 12, 0, tzinfo=UTC).timestamp()) * NS
    assert _parse_iso_or_rfc_dt("Mon, 01 Jun 2026 12:00:00 GMT") == int(datetime(2026, 6, 1, 12, 0, tzinfo=UTC).timestamp()) * NS
    assert _parse_iso_or_rfc_dt("0") is None
