"""Regression tests for Market blind-test fixes (Sections A & B)."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import numpy as np
import pyarrow as pa

from modules.market.backend import codes
from modules.market.backend import models as m
from modules.market.backend.app import Market
from modules.market.backend.board_common import (
    DEFAULT_GLOBAL_GROUPS,
    parse_eastmoney_lhb_seats,
)
from modules.market.backend.board_crypto import clean_crypto_rows, is_excluded_crypto_base
from modules.market.backend.common import DAY_NS, NS, now_ns
from modules.market.backend.entry import upgrade_member_dates
from modules.market.backend.identity import BUILTIN_BENCHMARKS, IdentityStore
from modules.market.backend.intel import (
    extract_article_text,
    is_nav_or_junk_text,
    parse_nasdaq_earnings,
    resolve_sec_index_document_url,
)
from modules.market.backend.merged_store import _atomic_write_parquet
from modules.market.backend.sources.mt5 import (
    _maxbars_horizon_ns,
    server_to_utc_sec,
    utc_to_server_sec,
)
from modules.market.backend.sp500_constituents import sp500_gics_sector
from modules.market.backend.store import DocumentStore, SeriesKey
from vocabulary.identity import timeframe_nanoseconds
from vocabulary.instruments import MarketInstrument


class _FakeServer:
    def __init__(self, routes: dict[str, tuple[int, str, bytes]]):
        self.routes = routes
        self._srv: HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self) -> _FakeServer:
        routes = self.routes

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                parsed = urlparse(self.path)
                match = routes.get(self.path) or routes.get(parsed.path)
                if match is None:
                    for key, val in routes.items():
                        if parsed.path.startswith(key):
                            match = val
                            break
                if match is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                code, ct, body = match
                self.send_response(code)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                return

        self._srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = self._srv.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()


# ── A1. MT5 negative epoch & huge maxbars ───────────────────────────────────


def test_mt5_negative_seconds_and_huge_maxbars_never_raise_oserror():
    for rule in ("eu", "ny17", "utc", "fixed:2"):
        # Negative epoch seconds must never raise OSError on Windows.
        u = server_to_utc_sec(-86400, rule)
        s = utc_to_server_sec(-86400, rule)
        assert isinstance(u, int) and isinstance(s, int)
        assert server_to_utc_sec(utc_to_server_sec(0, rule), rule) == 0

        now = 1_760_000_000 * NS
        for tf in ("1d", "1h", "1m"):
            step = timeframe_nanoseconds(tf)
            horizon = _maxbars_horizon_ns(now, 100_000_000, step, rule, skip_weekends=True)
            assert horizon >= 0
            horizon_no_skip = _maxbars_horizon_ns(now, 100_000_000, step, rule, skip_weekends=False)
            assert horizon_no_skip >= 0


# ── A2. Identity search TypeError, prefix queries, FX:XAUUSD, equity ranking ─


def test_identity_search_mixed_types_prefix_precious_and_equity_ranking(tmp_path: Path):
    store = IdentityStore(tmp_path / "id.sqlite")
    store.seed_builtin_precious_metals()

    # Insert US primary JPM, US preferred JPM$C, MT5 CFD JPM + JPM-PC..PM, and a crypto v1 contract matching JPM/XAU.
    store.upsert_listings("US", [
        {"code": "JPM", "name": "JPMorgan Chase & Co.", "assetClass": "equity"},
        {"code": "JPM$C", "name": "JPMorgan Chase Preferred C", "assetClass": "equity", "securityType": "preferred"},
    ], source="nasdaqtrader")
    store.upsert_listings("mt5:MetaQuotes-Demo", [
        {"code": "JPM", "name": "JPMorgan CFD", "assetClass": "equity", "marketType": "cfd"},
        {"code": "JPM-PC", "name": "JPMorgan Pref C CFD", "assetClass": "equity", "marketType": "cfd"},
        {"code": "JPM-PD", "name": "JPMorgan Pref D CFD", "assetClass": "equity", "marketType": "cfd"},
        {"code": "XAUUSD", "name": "Gold vs US Dollar CFD", "assetClass": "precious_metal", "marketType": "cfd"},
    ], source="mt5")
    store.upsert_contracts("okx", [
        {
            "venueId": "okx", "symbol": "JPM/USDT", "displaySymbol": "JPMUSDT",
            "marketType": "spot", "assetClass": "crypto", "base": "JPM", "quote": "USDT",
            "contractOrientation": "none", "calendarId": "24_7", "adjustmentEligible": False,
        },
        {
            "venueId": "okx", "symbol": "XAU/USDT:USDT", "displaySymbol": "XAUUSDT.P",
            "marketType": "swap", "assetClass": "crypto", "base": "XAU", "quote": "USDT",
            "settle": "USDT", "contractOrientation": "linear", "calendarId": "24_7", "adjustmentEligible": False,
        },
    ])

    # Must NEVER raise TypeError when v1 crypto and v2 listings mix in the same search result!
    res_all = store.search("JPM", limit=20)
    assert res_all
    assert res_all[0]["instrument"]["venueId"] == "US"
    assert res_all[0]["instrument"]["symbol"] == "JPM"

    # Under Stocks (assetClass="equity"), US primary JPM ranks first, ahead of MT5 CFD and preferred shares.
    res_eq = store.search("JPM", asset_classes=["equity"], limit=20)
    syms_eq = [(r["instrument"]["venueId"], r["instrument"]["symbol"]) for r in res_eq]
    assert syms_eq[0] == ("US", "JPM")
    assert syms_eq.index(("US", "JPM")) < syms_eq.index(("mt5:MetaQuotes-Demo", "JPM"))
    assert syms_eq.index(("US", "JPM")) < syms_eq.index(("US", "JPM$C"))
    assert syms_eq.index(("US", "JPM")) < syms_eq.index(("mt5:MetaQuotes-Demo", "JPM-PC"))

    # Prefixed queries work directly in IdentityStore.search.
    res_us_pref = store.search("US:JPM", limit=10)
    assert res_us_pref
    assert {r["instrument"]["venueId"] for r in res_us_pref} == {"US"}
    assert res_us_pref[0]["instrument"]["symbol"] == "JPM"

    res_fx_pref = store.search("FX:XAUUSD", limit=10)
    assert len(res_fx_pref) == 1
    assert res_fx_pref[0]["instrument"]["venueId"] == "FX"
    assert res_fx_pref[0]["instrument"]["symbol"] == "XAUUSD"

    # Searching XAU / XAUUSD under Forex tab (asset_classes=["fx"]) still finds free spot FX:XAUUSD first!
    for q in ("XAU", "XAUUSD", "FX:XAUUSD"):
        res_fx = store.search(q, asset_classes=["fx"], limit=10)
        assert res_fx
        assert res_fx[0]["instrument"]["venueId"] == "FX"
        assert res_fx[0]["instrument"]["symbol"] == "XAUUSD"


# ── A3. MergedStore RLock & PermissionError retry ───────────────────────────


def test_merged_store_concurrent_rebuild_and_replace_retry(tmp_path: Path, monkeypatch):
    async def main():
        m = Market(None, tmp_path / "m", sources=[])
        try:
            iid = m.identity.upsert_listings("US", [{"code": "AAPL", "name": "Apple", "assetClass": "equity"}], source="test")[0]
            ts = np.asarray([1_760_000_000 * NS], dtype=np.int64)
            key = SeriesKey(iid, "ohlcv", "last", "regular", "1d")
            m.store.write(key, {
                "time": ts, "close_time": ts + DAY_NS,
                "open": np.asarray([200.0]), "high": np.asarray([205.0]),
                "low": np.asarray([199.0]), "close": np.asarray([204.0]),
                "volume": np.asarray([1_000_000.0]),
            }, source="test")

            errors: list[Exception] = []

            def worker():
                try:
                    for _ in range(4):
                        m.merged.rebuild()
                        m.merged.ensure_synced()
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(4)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            assert not errors

            # Verify _atomic_write_parquet retries transient WinError 5 PermissionError.
            import os as _os
            real_replace = _os.replace
            calls = {"n": 0}

            def flaky_replace(src, dst):
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise PermissionError(5, "Access is denied")
                return real_replace(src, dst)

            monkeypatch.setattr(_os, "replace", flaky_replace)
            tbl = pa.table({"a": [1, 2]})
            target = tmp_path / "retry_test.parquet"
            _atomic_write_parquet(target, tbl)
            assert target.is_file()
            assert calls["n"] == 3
        finally:
            await m.close()

    asyncio.run(main())


# ── B1. Event reader 4 sources & Nasdaq earnings importance ─────────────────


def test_event_reader_eastmoney_cnbc_sec_hkex_and_earnings_importance(tmp_path: Path):
    # 1. Eastmoney ICP/disclaimer footer rejected
    em_footer = "郑重声明：东方财富网发布此信息的目的在于传播更多信息，与本站立场无关。本网不保证其真实性。沪ICP证：沪B2-20070217 沪ICP备05006054号"
    assert is_nav_or_junk_text(em_footer) is True

    # 2. CNBC nested divs inside ArticleBody preserve all <p> paragraphs
    cnbc_html = """
    <html><body>
      <header><nav>Markets Business Investing</nav></header>
      <div class="ArticleBody-articleBody" id="RegularArticle-ArticleBody-5">
        <div class="RenderKeyPoints-list"><p>Key point summary about Nvidia chips.</p></div>
        <h2 class="ArticleBody-subtitle">Inside the keynote</h2>
        <div class="group">
          <p>First full paragraph discussing AI datacenter demand across hyperscalers.</p>
          <p>Second full paragraph detailing Blackwell ramp schedules and supply chain updates.</p>
        </div>
        <div class="Promo-banner"><p>Subscribe now</p></div>
        <div class="group">
          <p>Third full paragraph quoting executive remarks on gross margins.</p>
        </div>
      </div>
    </body></html>
    """
    cnbc_text = extract_article_text(cnbc_html)
    assert cnbc_text is not None
    assert "First full paragraph discussing AI datacenter demand" in cnbc_text
    assert "Second full paragraph detailing Blackwell ramp" in cnbc_text
    assert "Third full paragraph quoting executive remarks" in cnbc_text
    assert "Subscribe now" not in cnbc_text

    # 3. SEC EDGAR -index.htm resolves primary 8-K document (unwrapping /ix?doc=)
    sec_index_html = """
    <html><body>
      <table class="tableFile">
        <tr><th>Seq</th><th>Description</th><th>Document</th><th>Type</th></tr>
        <tr><td>1</td><td>8-K</td><td><a href="/ix?doc=/Archives/edgar/data/723254/000072325426000012/ctas-20261202.htm">ctas-20261202.htm</a></td><td>8-K</td></tr>
        <tr><td>2</td><td>EX-99.1</td><td><a href="/Archives/edgar/data/723254/000072325426000012/ex991.htm">ex991.htm</a></td><td>EX-99.1</td></tr>
      </table>
    </body></html>
    """
    resolved = resolve_sec_index_document_url(
        sec_index_html,
        "https://www.sec.gov/Archives/edgar/data/723254/000072325426000012/0000723254-26-000012-index.htm",
    )
    assert resolved == "https://www.sec.gov/Archives/edgar/data/723254/000072325426000012/ctas-20261202.htm"

    # 4. Nasdaq earnings importance differentiates large-cap vs small-cap
    earns = parse_nasdaq_earnings({
        "data": {"rows": [
            {"symbol": "NVDA", "name": "NVIDIA Corp", "marketCap": "$3,400,000,000,000", "epsForecast": "0.85"},
            {"symbol": "TINY", "name": "Tiny Micro Corp", "marketCap": "$85,000,000", "epsForecast": "-0.12"},
        ]}
    }, "2026-12-04")
    by_sym = {e["symbol"]: e for e in earns}
    assert by_sym["NVDA"]["importance"] == 3
    assert by_sym["TINY"]["importance"] == 1

    # 5. End-to-end read_event_body: Eastmoney JSON API, Eastmoney PDF-only, SEC index follow, HKEX PDF contentType
    em_json_ok = json.dumps({
        "data": {"notice_content": "关于2026年度利润分配预案的公告。公司拟每10股派发现金红利5.00元。"}
    }).encode("utf-8")
    em_json_pdf = json.dumps({
        "data": {"notice_content": "详见PDF公告全文", "attach_url": "https://pdf.dfcfw.com/test.pdf", "attach_type": "0"}
    }).encode("utf-8")
    sec_doc_html = b"<html><body><main><p>Item 2.02 Results of Operations and Financial Condition. Revenue grew 11% year over year.</p></main></body></html>"
    pdf_bytes = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF"

    async def main():
        m = Market(None, tmp_path / "m_intel", sources=[])
        try:
            with _FakeServer({
                "/em_api?art_code=AN2026001&client_source=web&page_index=1": (200, "application/json", em_json_ok),
                "/em_api?art_code=AN2026002&client_source=web&page_index=1": (200, "application/json", em_json_pdf),
                "/sec/0000723254-26-000012-index.htm": (200, "text/html", sec_index_html.replace("/Archives/edgar/data/723254/000072325426000012/ctas-20261202.htm", "/sec/ctas-8k.htm").encode("utf-8")),
                "/sec/ctas-8k.htm": (200, "text/html", sec_doc_html),
                "/hkex/00005.pdf": (200, "application/pdf", pdf_bytes),
            }) as srv:
                m.intel.eastmoney_notice_detail_url = f"{srv.base_url}/em_api"
                now = 1_760_000_000 * NS
                m.intel.store.upsert_many([
                    {
                        "kind": "filing", "provider": "eastmoney_filings", "externalId": "AN2026001",
                        "title": "利润分配公告", "summary": "", "url": "https://data.eastmoney.com/notices/detail/600519/AN2026001.html",
                        "eventTimeNs": now, "meta": {"artCode": "AN2026001"},
                    },
                    {
                        "kind": "filing", "provider": "eastmoney_filings", "externalId": "AN2026002",
                        "title": "年度报告PDF", "summary": "", "url": "https://data.eastmoney.com/notices/detail/600519/AN2026002.html",
                        "eventTimeNs": now, "meta": {"artCode": "AN2026002"},
                    },
                    {
                        "kind": "filing", "provider": "sec_edgar", "externalId": "0000723254-26-000012",
                        "title": "8-K · CINTAS CORP", "summary": "Cintas 8-K", "url": f"{srv.base_url}/sec/0000723254-26-000012-index.htm",
                        "eventTimeNs": now,
                    },
                    {
                        "kind": "filing", "provider": "hkexnews", "externalId": "hk-pdf-1",
                        "title": "00005.HK Results", "summary": "", "url": f"{srv.base_url}/hkex/00005.pdf",
                        "eventTimeNs": now,
                    },
                ])
                by_ext = {r["externalId"]: r["id"] for r in m.intel.store.query(kinds=["filing"], limit=10)}
                m.intel.public_body_only = False

                r_em = await m.intel.read_event_body(by_ext["AN2026001"])
                assert "每10股派发现金红利" in r_em["body"]
                assert r_em["contentType"] == "text/plain"

                r_em_pdf = await m.intel.read_event_body(by_ext["AN2026002"])
                assert r_em_pdf["contentType"] == "application/pdf"

                r_sec = await m.intel.read_event_body(by_ext["0000723254-26-000012"])
                assert "Revenue grew 11% year over year" in r_sec["body"]

                r_hk = await m.intel.read_event_body(by_ext["hk-pdf-1"])
                assert r_hk["contentType"] == "application/pdf"
                assert "%PDF-" not in r_hk["body"]
        finally:
            await m.close()

    asyncio.run(main())


# ── B2 & B3. Global consistency, Tencent fallback, LHB single-day, xStocks, i18n ─


def test_lhb_single_day_and_seat_reason_alignment(tmp_path: Path):
    # Seat parser prefers single-day explanation when both 1-day and 3-day reasons exist.
    seats = parse_eastmoney_lhb_seats({
        "result": {
            "data": [
                {"OPERATEDEPT_NAME": "三日席位A", "BUY": 500_000_000, "SELL": 0, "NET": 500_000_000, "EXPLANATION": "连续三个交易日内涨幅偏离值累计达20%"},
                {"OPERATEDEPT_NAME": "单日席位1", "BUY": 100_000_000, "SELL": 7_000_000, "NET": 93_000_000, "EXPLANATION": "日涨幅偏离值达7%"},
                {"OPERATEDEPT_NAME": "单日席位2", "BUY": 50_000_000, "SELL": 0, "NET": 50_000_000, "EXPLANATION": "日涨幅偏离值达7%"},
            ]
        }
    })
    assert [s["seat"] for s in seats] == ["单日席位1", "单日席位2"]

    async def main():
        m = Market(None, tmp_path / "m_lhb", sources=[])
        try:
            m.board._cn_lhb = [
                {"id": "000158.SZ:2026-12-02", "code": "000158.SZ", "name": "常山北明", "date": "2026-12-02", "close": 25.50, "pct": 10.0, "buy": 600e6, "sell": 26e6, "net": 574e6, "deal": 1e9, "reason": "日涨幅偏离值达7%", "buys": [], "sells": []},
                {"id": "000158.SZ:2026-12-01", "code": "000158.SZ", "name": "常山北明", "date": "2026-12-01", "close": 23.18, "pct": 10.0, "buy": 120e6, "sell": 27e6, "net": 93e6, "deal": 8e8, "reason": "日涨幅偏离值达7%", "buys": [], "sells": []},
            ]
            res = await m.board.lhb({})
            assert len(res["rows"]) == 1
            assert res["rows"][0]["date"] == "2026-12-02"
            assert res["rows"][0]["close"] == 25.50
        finally:
            await m.close()

    asyncio.run(main())


def test_cn_and_hk_tencent_fallback_when_eastmoney_refused(tmp_path: Path):
    tc_cn_line = (
        'v_sh600519="1~贵州茅台~600519~1520.00~1500.00~1505.00~35000~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261204150000~20.00~1.33~1525.00~1498.00~1520.00/35000/5320000000~35000~532000~0.28~20.0";\n'
        'v_sz300750="51~宁德时代~300750~265.00~260.00~261.00~120000~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261204150000~5.00~1.92~268.00~259.00~265.00/120000/3180000000~120000~318000~0.50~25.0";\n'
        'v_sh000001="1~上证指数~000001~3660.00~3650.00~3652.00~4000000~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~20261204150000~10.00~0.27~3670.00~3645.00~3660.00/4000000/480000000000~4000000~48000000~0~0";\n'
    ).encode("gbk")
    tc_hk_line = (
        'v_hk00700="100~腾讯控股~00700~415.00~410.00~412.00~18000000~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~2026/12/04 16:00:00~5.00~1.22~418.00~409.00~415.00/18000000/7470000000~18000000~7470000000~0.2~16.0";\n'
        'v_hkHSI="100~恒生指数~HSI~19800.00~19700.00~19750.00~100000~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~0~2026/12/04 16:00:00~100.00~0.51~19850.00~19680.00~19800/0/100000000000~0~100000000000~0~0";\n'
    ).encode("gbk")

    async def main():
        m = Market(None, tmp_path / "m_fb")
        try:
            with _FakeServer({
                "/em_blocked": (403, "text/plain", b"refused"),
                "/tc_cn": (200, "text/plain", tc_cn_line),
                "/tc_hk": (200, "text/plain", tc_hk_line),
            }) as srv:
                m.board.cn_stock_clist_url = f"{srv.base_url}/em_blocked"
                m.board.hk_snapshot_url = f"{srv.base_url}/em_blocked"
                m.board.tencent_quote_url = f"{srv.base_url}/tc_cn?q="
                await m.board.refresh_cn_csi300_if_stale(wait=True, force=True)
                assert len(m.board._cn_csi300_snapshot) == 2
                assert m.board._cn_csi300_snapshot[0]["turnover"] > 0

                # Global and A-shares agree on 000001.SH via Tencent
                gl = await m.board.global_view(None, {"force": True})
                all_gl = [r for g in gl["groups"] for r in g["rows"]]
                sse_gl = next(r for r in all_gl if r["symbol"] == "000001.SH")
                assert sse_gl["last"] == 3660.0
                assert sse_gl["pct"] == 0.27
                assert sse_gl["sym"] is False
                gold_gl = next(r for r in all_gl if r["symbol"] == "FX:XAUUSD")
                silver_gl = next(r for r in all_gl if r["symbol"] == "FX:XAGUSD")
                assert gold_gl["dp"] == 2
                assert silver_gl["dp"] == 3

                m.board.tencent_quote_url = f"{srv.base_url}/tc_hk?q="
                await m.board.refresh_hk_snapshot_if_stale(wait=True, force=True)
                assert len(m.board._hk_snapshot["rows"]) == 1
                assert len(m.board._hk_snapshot["mapGroups"]) == 1
                assert m.board._hk_snapshot["rows"][0]["code"] == "00700.HK"
        finally:
            await m.close()

    asyncio.run(main())


def test_okx_xstocks_filter_preserves_real_crypto_and_sp500_brk_goog_and_zh_i18n(tmp_path: Path):
    # OKX xStocks filtered out (including 2-letter stems like XMU and instCategory='3' like XSKHY)
    for xstock in ("XSNXX", "XSNDK", "XKORU", "XSOXL", "XNVDA", "XTSLA", "XAAPL", "XMU", "XGS", "XKO"):
        assert is_excluded_crypto_base(xstock) is True, f"{xstock} should be filtered"
    from modules.market.backend.board_crypto import _market_asset_class
    from modules.market.backend.sources.crypto import record_of
    skhy_meta = {
        "id": "XSKHY-USDT", "symbol": "XSKHY/USDT", "base": "XSKHY", "quote": "USDT",
        "settle": None, "type": "spot", "spot": True, "linear": None, "inverse": None,
        "option": False, "contractSize": None, "expiry": None, "strike": None, "optionType": None,
        "active": True, "info": {"instCategory": "3", "baseCcy": "XSKHY"},
    }
    assert _market_asset_class(skhy_meta) == "tokenized_equity"
    assert is_excluded_crypto_base("XSKHY", asset_class=_market_asset_class(skhy_meta)) is True
    assert record_of("okx", skhy_meta, {})["assetClass"] == "tokenized_equity"

    # Forex assetClass search also surfaces MT5 precious_metal CFDs (e.g. XAUUSD) while ranking FX:XAUUSD first
    ident = IdentityStore(tmp_path / "m_fx_mt5.sqlite")
    ident.seed_builtin_precious_metals()
    ident.upsert_listings("mt5:MetaQuotes-Demo", [
        {"code": "XAUUSD", "name": "Gold vs US Dollar CFD", "assetClass": "precious_metal", "marketType": "cfd"},
    ], source="mt5")
    fx_hits = ident.search("XAUUSD", asset_classes=["fx"])
    venues_in_order = [h["instrument"]["venueId"] for h in fx_hits]
    assert venues_in_order == ["FX", "mt5:MetaQuotes-Demo"]

    # Genuine X-prefixed coins preserved
    for real_coin in ("XRP", "XLM", "XMR", "XTZ", "XEC", "XAI", "XPL"):
        assert is_excluded_crypto_base(real_coin) is False, f"{real_coin} must NOT be filtered"

    cleaned = clean_crypto_rows([
        {"base": "XSNXX", "ccy": "USDT", "turnover": 5_000_000, "pct": 12.0},
        {"base": "XSOXL", "ccy": "USDT", "turnover": 8_000_000, "pct": 18.0},
        {"base": "XRP", "ccy": "USDT", "turnover": 900_000_000, "pct": 5.0},
        {"base": "XPL", "ccy": "USDT", "turnover": 2_000_000, "pct": 4.0},
    ])
    assert {r["base"] for r in cleaned} == {"XRP", "XPL"}

    # S&P 500 BRK/B, BRK.B, BRK-B normalized and GOOG deduplicated when GOOGL present
    assert sp500_gics_sector("BRK/B", translate=False) == "Financials"
    assert sp500_gics_sector("BRK.B", translate=False) == "Financials"
    assert sp500_gics_sector("BRK-B", translate=False) == "Financials"

    async def main():
        m = Market(None, tmp_path / "m_sp", sources=[])
        try:
            m.board._us_all_snapshot = [
                {"code": "BRK.B", "symbol": "BRK.B", "name": "Berkshire", "last": 460.0, "pct": 0.5, "cap": 950e9, "turnover": 2e9},
                {"code": "GOOGL", "symbol": "GOOGL", "name": "Alphabet A", "last": 180.0, "pct": 1.2, "cap": 2.2e12, "turnover": 5e9},
                {"code": "GOOG", "symbol": "GOOG", "name": "Alphabet C", "last": 181.0, "pct": 1.1, "cap": 2.2e12, "turnover": 4e9},
            ]
            ov = await m.board.overview({"market": "us"}, None)
            all_codes = {s["code"] for g in ov["mapGroups"] for s in g["stocks"]}
            assert "BRK.B" in all_codes
            assert "GOOGL" in all_codes
            assert "GOOG" not in all_codes
        finally:
            await m.close()

    asyncio.run(main())

    # zh-CN.json translates Financials -> 金融 and @context.detail.Financials -> 财务
    zh = json.loads(Path("modules/market/locales/zh-CN.json").read_text(encoding="utf-8"))
    assert zh["Financials"] == "金融"
    assert zh["@context"]["detail"]["Financials"] == "财务"
    assert zh["PDF document — click Original link to open full filing"] == "该公告为 PDF 原件，请点击右上角「原文链接」查看全文"
    assert any(it["symbol"] == "^FVX" for g in DEFAULT_GLOBAL_GROUPS for it in g["items"])

# ── Built-in benchmarks, industry persistence, and member date upgrade ──────

def _ci_daily_bars(start_day: str, closes: list[float], *, volumes: list[float] | None = None,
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


def _ci_recent_start_day(count: int) -> str:
    return (datetime.now(UTC) - timedelta(days=max(count, 1) + 3)).date().isoformat()


def _ci_seed_equity(market: Market, market_code: str, code: str, name: str, *, industry: str | None = None,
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
        day0 = start_day or _ci_recent_start_day(len(closes))
        market.store.write(key, _ci_daily_bars(day0, closes, volumes=volumes), source="test")
    return iid


def test_builtin_benchmarks_cold_start_resolve_idempotent_and_yahoo_codes(tmp_path: Path):
    async def scenario():
        market = Market(None, tmp_path / "m", sources=[])
        await market.start(load_catalogs=True)
        try:
            # Every built-in benchmark is seeded and passes strict MarketInstrument & Instrument validation
            for item in BUILTIN_BENCHMARKS:
                iid = market.identity.find_code(item["market"], item["code"])
                assert iid is not None, item
                rec = market.identity.record(iid)
                assert rec is not None
                assert rec["assetClass"] == item["assetClass"]
                assert rec["calendarId"] == item["calendarId"]
                assert rec["currency"] == item["currency"]
                assert rec["adjustmentEligible"] is False
                MarketInstrument.from_wire(rec)
                m.Instrument.model_validate(rec)

            # Zero-ambiguity resolve for ^GSPC (qualified and unqualified), HK indices, FX/DXY, WTI, CN indices
            gspc_plain = (await market.instruments.resolve({"text": "^GSPC"}))["instrument"]
            gspc_qual = (await market.instruments.resolve({"text": "US:^GSPC"}))["instrument"]
            assert gspc_plain["instrumentId"] == gspc_qual["instrumentId"]
            assert (gspc_plain["venueId"], gspc_plain["assetClass"]) == ("US", "index")

            hsi = (await market.instruments.resolve({"text": "^HSI"}))["instrument"]
            hsi_qual = (await market.instruments.resolve({"text": "HK:^HSI"}))["instrument"]
            assert hsi["instrumentId"] == hsi_qual["instrumentId"]
            assert (hsi["venueId"], hsi["calendarId"], hsi["currency"]) == ("HK", "XHKG", "HKD")

            dxy = (await market.instruments.resolve({"text": "DX-Y.NYB"}))["instrument"]
            assert (dxy["venueId"], dxy["assetClass"]) == ("FX", "index")
            assert (await market.instruments.resolve({"text": "USDCNY=X"}))["instrument"]["symbol"] == "CNY=X"
            assert (await market.instruments.resolve({"text": "USDJPY=X"}))["instrument"]["symbol"] == "JPY=X"
            assert (await market.instruments.resolve({"text": "^TNX"}))["instrument"]["assetClass"] == "rate"
            assert (await market.instruments.resolve({"text": "CL=F"}))["instrument"]["assetClass"] == "commodity"
            assert (await market.instruments.resolve({"text": "000300.SH"}))["instrument"]["venueId"] == "CN"
            assert (await market.instruments.resolve({"text": "899050.BJ"}))["instrument"]["venueId"] == "CN"

            # Idempotent & never overwrites existing records
            custom_id = market.identity.upsert_listings(
                "US",
                [{"code": "^GSPC", "name": "Custom S&P Name", "assetClass": "index"}],
                source="user",
            )[0]
            assert custom_id == gspc_plain["instrumentId"]
            ids_again = market.identity.seed_builtin_benchmarks()
            assert gspc_plain["instrumentId"] in ids_again
            assert market.identity.record(gspc_plain["instrumentId"])["name"] == "Custom S&P Name"
        finally:
            await market.close()

    asyncio.run(scenario())

    # codes.yahoo_symbol & market_from_yahoo edge cases
    assert codes.yahoo_symbol("HK", "^HSI") == "^HSI"
    assert codes.yahoo_symbol("HK", "^HSTECH") == "^HSTECH"
    assert codes.yahoo_symbol("HK", "^HSCE") == "^HSCE"
    assert codes.yahoo_symbol("HK", "00700.HK") == "0700.HK"
    assert codes.yahoo_symbol("US", "DX-Y.NYB") == "DX-Y.NYB"
    assert codes.yahoo_symbol("FX", "DX-Y.NYB") == "DX-Y.NYB"
    assert codes.yahoo_symbol("US", "CL=F") == "CL=F"
    assert codes.yahoo_symbol("US", "BRK.B") == "BRK-B"
    assert codes.market_from_yahoo("^HSI") == ("HK", "^HSI")
    assert codes.market_from_yahoo("DX-Y.NYB") == ("FX", "DX-Y.NYB")
    assert codes.market_from_yahoo("USDCNY=X") == ("FX", "CNY=X")


def test_identity_industry_persistence_treemap_and_screener(tmp_path: Path):
    async def main():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            id_a = _ci_seed_equity(market, "US", "NVDA", "NVIDIA", industry="Semiconductors", closes=[100.0, 105.0])
            id_b = _ci_seed_equity(market, "US", "JPM", "JPMorgan", closes=[200.0, 202.0])
            # Store research classification fallback for JPM
            market.research.documents["classification"].write(id_b, {
                "source": "test",
                "fetchedAt": now_ns(),
                "revision": 1,
                "rows": [{"scheme": "GICS", "level": "industry", "code": "4010", "name": "Banks", "from": None, "until": None, "knownAt": str(now_ns())}],
            })

            # Instrument record itself MUST remain strictly compliant with extra="forbid"
            rec_a = market.identity.record(id_a)
            assert rec_a is not None
            assert "industry" not in rec_a
            m.Instrument.model_validate(rec_a)
            assert market.identity.industry(id_a) == "Semiconductors"

            # Overview treemap groups by real GICS sectors instead of collapsing into "Equities"
            ov = await market.board.overview({"market": "us"}, workspace_id="w1")
            group_names = {g["name"] for g in ov["mapGroups"]}
            assert "Information Technology" in group_names
            assert "Financials" in group_names
            assert "Equities" not in group_names

            # Screener industry predicate works
            scr = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "industry == 'Semiconductors'",
                "columns": ["industry"],
            })
            assert scr["total"] == 1
            sym_idx = [c["name"] for c in scr["columns"]].index("symbol")
            ind_idx = [c["name"] for c in scr["columns"]].index("industry")
            assert scr["rows"][0][sym_idx] == "NVDA"
            assert scr["rows"][0][ind_idx] == "Semiconductors"
        finally:
            await market.close()

    asyncio.run(main())


def test_upgrade_member_dates_handles_missing_source(tmp_path: Path):
    async def main():
        data_dir = tmp_path / "data"
        members = DocumentStore(data_dir / "research", "members")
        members.write("idx_no_source", {"rows": [{"code": "AAPL", "from": "100", "until": None}]})

        class FakePlatform:
            async def storage(self):
                return {"dataDir": str(data_dir)}

        class FakeCtx:
            platform = FakePlatform()

        # Must NOT raise KeyError: 'source'
        await upgrade_member_dates(FakeCtx())

    asyncio.run(main())
