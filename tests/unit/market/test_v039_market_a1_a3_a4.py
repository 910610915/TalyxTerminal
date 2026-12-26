"""Offline unit tests for v0.3.9 Market A1 (intraday/watchlist/Dukascopy FX), A3 (sources form), and A4 (terms)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import numpy as np
import pytest

from modules.market.backend import bars
from modules.market.backend.app import Market
from modules.market.backend.board_data import BoardService
from modules.market.backend.board_services.common import (
    compute_adjusted_metrics,
    market_code_for_venue,
)
from modules.market.backend.common import NS
from modules.market.backend.routing import FREE_BILLING, BillingPolicy
from modules.market.backend.sources.base import History
from modules.market.backend.sources.precious import (
    FX_LISTINGS,
    precious_point_scale,
    precious_price_decimals,
)
from modules.market.backend.sources.tencent import parse_tencent_minute
from modules.market.backend.store import SeriesKey
from vocabulary.instruments import MarketInstrument


class _CountingReplayServer:
    """Offline local HTTP server with per-path call counting."""

    def __init__(self, handler_fn) -> None:
        self.handler_fn = handler_fn
        self.calls: list[str] = []
        parent = self

        class _H(BaseHTTPRequestHandler):
            def do_GET(self):
                parent.calls.append(self.path)
                status, ctype, body = parent.handler_fn(self.path)
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        self._srv = HTTPServer(("127.0.0.1", 0), _H)
        self.base_url = f"http://127.0.0.1:{self._srv.server_port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._srv.shutdown()
        self._srv.server_close()


def _make_tencent_minute_payload(qcode: str, date_str: str, rows: list[str], prev_close: float = 10.0) -> bytes:
    payload = {
        "code": 0,
        "data": {
            qcode: {
                "data": {"date": date_str, "data": rows},
                "qt": {qcode: ["1", "TestName", qcode[2:], "10.50", str(prev_close)]},
            }
        },
    }
    return json.dumps(payload).encode()


def _wire_inst(
    symbol: str,
    venue: str,
    *,
    name: str | None = None,
    asset_class: str = "equity",
    calendar_id: str = "XSHG",
    quote: str | None = None,
) -> dict:
    iid = f"vi2_{hashlib.md5(f'{venue}:{symbol}'.encode()).hexdigest()}"
    wire = MarketInstrument(
        instrumentId=iid,
        identityVersion=2,
        venueId=venue,
        symbol=symbol,
        displaySymbol=symbol,
        marketType="spot",
        assetClass=asset_class,
        contractOrientation="none",
        calendarId=calendar_id,
        adjustmentEligible=(asset_class == "equity"),
        quote=quote,
    ).wire_dict()
    wire["name"] = name or symbol
    wire["active"] = True
    return wire


def _make_bars_cols(rows: list[tuple[int, int, float, float, float, float, float, float]]) -> dict[str, np.ndarray]:
    return {
        "time": np.asarray([r[0] for r in rows], dtype=np.int64),
        "close_time": np.asarray([r[1] for r in rows], dtype=np.int64),
        "open": np.asarray([r[2] for r in rows], dtype=np.float64),
        "high": np.asarray([r[3] for r in rows], dtype=np.float64),
        "low": np.asarray([r[4] for r in rows], dtype=np.float64),
        "close": np.asarray([r[5] for r in rows], dtype=np.float64),
        "volume": np.asarray([r[6] for r in rows], dtype=np.float64),
        "turnover": np.asarray([r[7] for r in rows], dtype=np.float64),
    }


def _register_inst(
    market: Market,
    symbol: str,
    venue: str,
    *,
    name: str | None = None,
    asset_class: str = "equity",
    calendar_id: str = "XSHG",
    quote: str | None = None,
) -> dict:
    wire = _wire_inst(symbol, venue, name=name, asset_class=asset_class, calendar_id=calendar_id, quote=quote)
    res = market.instruments.accept_record(wire)
    return market.identity.record(res["id"])


# ── A1: Tencent minute/query parsing rules ────────────────────────────────────


def test_parse_tencent_minute_cn_multipliers_after_hours_discard_and_negative_diff():
    # Mainboard CN stock (x100), includes >15:00 after-hours row (15:05) and negative volume anomaly
    raw = json.loads(
        _make_tencent_minute_payload(
            "sz001201",
            "20260415",
            [
                "0930 10.00 100 100000.00",
                "0931 10.10 150 150500.00",
                "0932 10.05 140 140000.00",  # negative diff -> clamped to 0
                "1500 10.20 200 201000.00",
                "1505 10.25 250 252250.00",  # after-hours -> MUST BE DISCARDED, not folded into 15:00
            ],
            prev_close=9.90,
        ).decode()
    )
    parsed = parse_tencent_minute(raw, "sz001201")
    assert parsed is not None
    pts = parsed["points"]
    assert len(pts) == 4
    # 15:00 Asia/Shanghai == 07:00 UTC
    assert pts[-1]["t"] == "2026-04-15T07:00:00Z"
    assert pts[-1]["c"] == pytest.approx(10.20)
    # Volume multiplier = 100 for SZ mainboard
    assert pts[0]["v"] == pytest.approx(10000.0)
    assert pts[1]["v"] == pytest.approx(5000.0)
    assert pts[2]["v"] == 0.0  # negative diff clamped to 0
    assert pts[3]["v"] == pytest.approx(6000.0)  # 200 - 140 = 60 * 100
    assert parsed["prev"] == pytest.approx(9.90)

    # STAR 688* (x1), Convertible bond (x10), SZ index 399* (x1), SH index / BJ stock & BJ index (x100)
    for qcode, expected_v in [
        ("sh688001", 100.0),
        ("sh113050", 1000.0),
        ("sz399001", 100.0),
        ("sh000001", 10000.0),
        ("bj920000", 10000.0),
        ("bj899050", 10000.0),
    ]:
        p = parse_tencent_minute(
            json.loads(_make_tencent_minute_payload(qcode, "20260415", ["0930 50.00 100 5000.00"]).decode()),
            qcode,
        )
        assert p is not None and p["points"][0]["v"] == pytest.approx(expected_v), qcode


def test_parse_tencent_minute_hk_close_auction_fold_and_us_rejected():
    # HK: 09:30..16:08 -> 16:01..16:08 close auction folds into 16:00 bar; volume multiplier x1
    hk_raw = json.loads(
        _make_tencent_minute_payload(
            "hk00700",
            "20260415",
            [
                "0930 380.00 1000 380000.00",
                "1600 385.00 5000 1920000.00",
                "1608 386.20 5800 2228960.00",
            ],
            prev_close=379.0,
        ).decode()
    )
    hk = parse_tencent_minute(hk_raw, "hk00700")
    assert hk is not None
    assert len(hk["points"]) == 2
    # 16:00 Asia/Hong_Kong == 08:00 UTC
    assert hk["points"][-1]["t"] == "2026-04-15T08:00:00Z"
    assert hk["points"][-1]["c"] == pytest.approx(386.20)
    # 16:00 delta was 4000 + 16:08 delta 800 = 4800
    assert hk["points"][-1]["v"] == pytest.approx(4800.0)

    # HSI index supported too
    hsi_raw = json.loads(
        _make_tencent_minute_payload("hkHSI", "20260415", ["0930 21000.0 100 0", "1600 21200.0 300 0"]).decode()
    )
    hsi = parse_tencent_minute(hsi_raw, "hkHSI")
    assert hsi is not None and len(hsi["points"]) == 2

    # US symbol must NOT use Tencent minute/query
    assert parse_tencent_minute({}, "usAAPL") is None


# ── A1: Purity boundary, singleflight/TTL, Detail 4-tier priority, Watchlist ─


def test_tencent_minute_purity_singleflight_and_detail_priority(tmp_path):
    cn_rows = [
        "0930 10.00 100 100000",
        "1030 10.20 220 222000",
        "1130 10.15 300 303200",
        "1500 10.40 500 511200",
    ]
    bj_rows = [
        "0930 1100.00 50 55000",
        "1030 1115.00 120 132000",
        "1500 1120.00 200 221600",
    ]

    def route(path: str):
        if "code=sz001201" in path:
            return 200, "application/json", _make_tencent_minute_payload("sz001201", "20260415", cn_rows, prev_close=9.95)
        if "code=bj899050" in path:
            return 200, "application/json", _make_tencent_minute_payload("bj899050", "20260415", bj_rows, prev_close=1095.0)
        return 404, "application/json", b"{}"

    async def scenario():
        with _CountingReplayServer(route) as srv:
            market = Market(None, tmp_path)
            await market.start(load_catalogs=False)
            try:
                board = BoardService(market)
                board.tencent_minute_url = f"{srv.base_url}/minute/query"

                # 1. Singleflight + TTL cache: 4 concurrent requests -> 1 upstream HTTP call
                results = await asyncio.gather(
                    board._fetch_tencent_minute("CN", "001201.SZ"),
                    board._fetch_tencent_minute("CN", "001201.SZ"),
                    board._fetch_tencent_minute("CN", "001201.SZ"),
                    board._fetch_tencent_minute("CN", "001201.SZ"),
                )
                assert all(r is not None and len(r["points"]) == 4 for r in results)
                assert sum(1 for c in srv.calls if "sz001201" in c) == 1

                # BJ index 899050.BJ also works via Tencent minute/query
                bj = await board._fetch_tencent_minute("CN", "899050.BJ")
                assert bj is not None and len(bj["points"]) == 3

                # 2. HARD PURITY BOUNDARY: Market.store has ZERO 1m/5m/15m Parquet files written!
                inst = _register_inst(market, "001201.SZ", "CN", name="TestCN", calendar_id="XSHG")
                for tf in ("1m", "5m", "15m"):
                    key = SeriesKey(inst["instrumentId"], "ohlcv", "last", "regular", tf)
                    assert bars.length(market.store.read(key)) == 0

                # 3. Detail tier 3: falls through to Tencent minute/query when local & free fill unavailable
                for sid in list(market.registry.entries):
                    if sid != "tencent":
                        market.registry.set_enabled(sid, False)
                detail = await board.instrument_detail({"instrumentId": inst["instrumentId"], "symbol": "001201.SZ"})
                assert len(detail["intraday"]) == 4
                assert detail["intraday"][-1]["c"] == pytest.approx(10.40)
                # Still ZERO minute bars persisted into Market.store
                for tf in ("1m", "5m", "15m"):
                    key = SeriesKey(inst["instrumentId"], "ohlcv", "last", "regular", tf)
                    assert bars.length(market.store.read(key)) == 0

                # 4. When tencent is disabled too -> honest empty intraday (NEVER daily fallback)
                market.registry.set_enabled("tencent", False)
                board._tencent_minute_cache.clear()
                detail_empty = await board.instrument_detail({"instrumentId": inst["instrumentId"], "symbol": "001201.SZ"})
                assert detail_empty["intraday"] == []

                # 5. Tier 1: Local multi-day 1m store bars clipped strictly to latest single trading day
                t_day1 = int(datetime(2026, 4, 14, 6, 55, tzinfo=UTC).timestamp()) * NS  # 14:55 +08:00
                t_day2_a = int(datetime(2026, 4, 15, 1, 30, tzinfo=UTC).timestamp()) * NS  # 09:30 +08:00
                t_day2_b = int(datetime(2026, 4, 15, 1, 31, tzinfo=UTC).timestamp()) * NS  # 09:31 +08:00
                cols_1m = _make_bars_cols([
                    (ot, ot + 60 * NS, px, px + 0.1, px - 0.1, px, 100.0, px * 100.0)
                    for ot, px in [(t_day1, 9.5), (t_day2_a, 10.0), (t_day2_b, 10.1)]
                ])
                key_1m = SeriesKey(inst["instrumentId"], "ohlcv", "last", "regular", "1m")
                market.store.write(key_1m, cols_1m)

                detail_local = await board.instrument_detail({"instrumentId": inst["instrumentId"], "symbol": "001201.SZ"})
                # Day 1 bar MUST be clipped out; only Day 2 bars returned!
                assert len(detail_local["intraday"]) == 2
                assert [p["c"] for p in detail_local["intraday"]] == [10.0, 10.1]

                # 6. Watchlist separation: daily history NEVER backfills intradaySpark/spark; visibleIds bounds enrichment
                market.registry.set_enabled("tencent", True)
                board._tencent_minute_cache.clear()
                inst_hidden = _register_inst(
                    market, "001202.SZ", "CN", name="HiddenCN", calendar_id="XSHG"
                )
                key_1d = SeriesKey(inst_hidden["instrumentId"], "ohlcv", "last", "regular", "1d")
                base_dt = datetime(2026, 3, 1, 0, 0, tzinfo=UTC)
                d_cols = _make_bars_cols([
                    (
                        int((base_dt + timedelta(days=i)).timestamp()) * NS,
                        int((base_dt + timedelta(days=i + 1)).timestamp()) * NS,
                        20.0 + i, 21.0 + i, 19.0 + i, 20.5 + i, 1000.0, 20000.0,
                    )
                    for i in range(30)
                ])
                market.store.write(key_1d, d_cols)

                wm = await board.watchlist_metrics(
                    {"instrumentIds": [inst["instrumentId"], inst_hidden["instrumentId"]], "visibleIds": [inst["instrumentId"]], "view": "overview"}
                )
                hidden_m = wm["metrics"][inst_hidden["instrumentId"]]
                assert len(hidden_m["dailySpark"]) == 30
                assert hidden_m.get("intradaySpark", []) == []
                assert hidden_m.get("spark", []) == []
                assert not any("sz001202" in c for c in srv.calls)
            finally:
                await market.close()

    asyncio.run(scenario())


def test_detail_tier2_uses_free_billing_and_skips_paid_sources(tmp_path):
    """Tier 2 passes explicit BillingPolicy('free') to market.data, skipping paid sources like Databento."""
    observed_billing: list[str] = []

    async def free_minute_stub(
        source_id, target, kind, timeframe, price_basis, start, end, archive=None, *, billing: BillingPolicy = FREE_BILLING
    ) -> History:
        observed_billing.append(billing.mode)
        t0 = (start // (60 * NS)) * (60 * NS)
        cols = _make_bars_cols([
            (t0, t0 + 60 * NS, 150.0, 151.0, 149.5, 150.5, 100.0, 15050.0),
            (t0 + 60 * NS, t0 + 120 * NS, 150.5, 152.0, 150.0, 151.2, 120.0, 18144.0),
        ])
        return History(cols)

    async def scenario():
        market = Market(None, tmp_path)
        await market.start(load_catalogs=False)
        try:
            for sid in list(market.registry.entries):
                if sid not in ("yfinance", "databento"):
                    market.registry.set_enabled(sid, False)
            await market.admin.configure("databento", {"apiKey": "paid-key", "dataset": "XNAS.ITCH"}, allow_secrets=True)
            yf_source = market.registry.entries["yfinance"].source
            yf_source.accepts_billing_policy = True
            yf_source.history = free_minute_stub

            async def fail_if_paid(*_args, **_kwargs):
                raise AssertionError("Paid Databento source MUST be skipped when billing='free'")

            market.registry.entries["databento"].source.history = fail_if_paid

            inst = _register_inst(market, "AAPL", "US", name="Apple", calendar_id="XNYS")
            board = BoardService(market)
            detail = await board.instrument_detail({"instrumentId": inst["instrumentId"], "symbol": "AAPL"})
            assert "free" in observed_billing
            assert len(detail["intraday"]) == 2
            assert detail["intraday"][-1]["c"] == pytest.approx(151.2)
        finally:
            await market.close()

    asyncio.run(scenario())


# ── A1: Dukascopy 13 FX/precious scale & venue routing ────────────────────────


def test_dukascopy_point_scale_precision_and_venue_mapping():
    for fx5 in ("EURUSD", "GBPUSD", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD", "EURGBP", "USDCNH"):
        assert precious_point_scale(fx5) == 100000.0
        assert precious_price_decimals(fx5) == 5
    for fx3 in ("USDJPY", "EURJPY", "GBPJPY"):
        assert precious_point_scale(fx3) == 1000.0
        assert precious_price_decimals(fx3) == 3
    for metal in ("XAUUSD", "XAGUSD"):
        assert precious_point_scale(metal) == 1000.0

    assert market_code_for_venue("TW") == "TW"
    assert market_code_for_venue("mt5:ICMarkets-Demo") == "FX"
    assert market_code_for_venue("FX") == "FX"
    assert market_code_for_venue("binance") == "CR"


# ── A3: SourceAdmin details(), configuredSecrets, effective defaults, preservation ─


def test_a3_admin_details_configured_secrets_defaults_and_preservation(tmp_path):
    async def scenario():
        market = Market(None, tmp_path)
        await market.start(load_catalogs=False)
        try:
            # Effective non-secret defaults populated cleanly
            assert market.admin.details("ib")["settings"]["values"]["port"] == 4001
            assert market.admin.details("ib")["settings"]["values"]["clientId"] == 17
            assert market.admin.details("futu")["settings"]["values"]["port"] == 11111
            assert market.admin.details("databento")["settings"]["values"]["dataset"] == "XNAS.ITCH"
            assert market.admin.details("mt5")["settings"]["values"]["timezoneRule"] == "auto"

            def _key_configured(sid: str) -> bool:
                return bool(market.admin.row(sid)["keyConfigured"])

            # Partial multi-secret tracking (never exposes plaintext!)
            await market.admin.configure("futu_openapi", {"appKey": "secret-app-1"}, allow_secrets=True)
            d1 = market.admin.details("futu_openapi")
            assert d1["settings"]["configuredSecrets"] == ["appKey"]
            assert _key_configured("futu_openapi") is False
            assert "appKey" not in d1["settings"]["values"]
            assert "secret-app-1" not in json.dumps(d1)

            # Configure second secret -> both tracked, keyConfigured becomes True
            await market.admin.configure("futu_openapi", {"privateKey": "secret-pem-1"}, allow_secrets=True)
            d2 = market.admin.details("futu_openapi")
            assert sorted(d2["settings"]["configuredSecrets"]) == ["appKey", "privateKey"]
            assert _key_configured("futu_openapi") is True
            assert "secret-pem-1" not in json.dumps(d2)

            # Editing non-secret setting preserves BOTH secrets
            await market.admin.configure("futu_openapi", {"requestsPerMinute": 90}, allow_secrets=True)
            d3 = market.admin.details("futu_openapi")
            assert d3["settings"]["values"]["requestsPerMinute"] == 90
            assert sorted(d3["settings"]["configuredSecrets"]) == ["appKey", "privateKey"]

            # Explicit None clears ONLY that single secret
            await market.admin.configure("futu_openapi", {"privateKey": None}, allow_secrets=True)
            d4 = market.admin.details("futu_openapi")
            assert d4["settings"]["configuredSecrets"] == ["appKey"]
            assert _key_configured("futu_openapi") is False
        finally:
            await market.close()

    asyncio.run(scenario())


# ── A4: terms.py FX priceIncrement for all 11 Dukascopy FX pairs ──────────────


def test_a4_terms_returns_price_increment_for_all_11_dukascopy_fx_pairs(tmp_path):
    fx_pairs = [item["code"] for item in FX_LISTINGS]
    assert len(fx_pairs) == 11

    async def scenario():
        market = Market(None, tmp_path)
        await market.start(load_catalogs=False)
        try:
            for code in fx_pairs:
                inst = _register_inst(
                    market, code, "FX", asset_class="fx", calendar_id="FX_24_5", quote=code[3:]
                )
                res = await market.terms.read({"instruments": [inst]})
                item = res["items"][0]
                expected = "0.001" if code.endswith("JPY") else "0.00001"
                assert item["priceIncrement"] == expected, f"{code}: {item}"
                assert "priceIncrement" not in item["unavailable"]

            # Metals still keep their exact increments too
            xau = _register_inst(
                market, "XAUUSD", "FX", asset_class="precious_metal", calendar_id="FX_24_5", quote="USD"
            )
            xau_res = await market.terms.read({"instruments": [xau]})
            assert xau_res["items"][0]["priceIncrement"] == "0.01"
        finally:
            await market.close()

    asyncio.run(scenario())


# ── Regression tests: ex-div quote coherence, Tencent quote overlay, FX dp & weekend ─


def test_ex_dividend_compute_adjusted_metrics_keeps_prev_chg_pct_coherent():
    """600519.SH ex-dividend day: prev, chg, and pct must all use the ex-div adjusted prior close."""
    metrics = compute_adjusted_metrics(
        closes=[1512.00, 1516.44],
        adj_closes=[1486.40, 1516.44],
    )
    assert metrics["last"] == pytest.approx(1516.44)
    assert metrics["prev"] == pytest.approx(1486.40)
    assert metrics["chg"] == pytest.approx(30.04, abs=1e-4)
    assert metrics["pct"] == pytest.approx(2.02, abs=1e-2)


def test_cn_detail_overlays_tencent_ex_div_quote_even_when_local_1m_is_fresh(tmp_path):
    """Even when Tier 1 local 1m bars are fresh, CN Detail overlays authoritative Tencent ex-div prev/chg/pct/turnover."""
    # Tencent qt.gtimg.cn format: ~-separated fields (idx 3=last, 4=prevClose, 5=open, 6=vol_hands,
    # 31=change, 32=pct, 33=high, 34=low, 35=px/vol/turnover_cny)
    qt_fields = [""] * 40
    qt_fields[1] = "XD贵州茅台"
    qt_fields[2] = "600519"
    qt_fields[3] = "1516.44"
    qt_fields[4] = "1486.40"
    qt_fields[5] = "1490.00"
    qt_fields[6] = "33470"  # 33,470 hands -> 3,347,000 shares
    qt_fields[30] = "20261218150000"
    qt_fields[31] = "30.04"
    qt_fields[32] = "2.02"
    qt_fields[33] = "1522.00"
    qt_fields[34] = "1486.60"
    qt_fields[35] = "1516.44/33470/5040000000"
    qt_fields[37] = "504000"
    tc_body = f'v_sh600519="{"~".join(qt_fields)}";\n'.encode("gbk")

    # Also verify parse_tencent_minute extracts volume & turnover cleanly
    min_payload = {
        "code": 0,
        "data": {
            "sh600519": {
                "data": {"date": "20261218", "data": ["0930 1490.00 100 14900000", "1500 1516.44 33470 5040000000"]},
                "qt": {"sh600519": qt_fields},
            }
        },
    }
    parsed_min = parse_tencent_minute(min_payload, "sh600519")
    assert parsed_min is not None
    assert parsed_min["prev"] == pytest.approx(1486.40)
    assert parsed_min["change"] == pytest.approx(30.04)
    assert parsed_min["pct"] == pytest.approx(2.02)
    assert parsed_min["volume"] == pytest.approx(3347000.0)
    assert parsed_min["turnover"] == pytest.approx(5040000000.0)

    def _handler(_path: str):
        return 200, "text/plain; charset=gbk", tc_body

    async def scenario():
        with _CountingReplayServer(_handler) as srv:
            market = Market(None, tmp_path)
            await market.start(load_catalogs=False)
            try:
                inst = _register_inst(market, "600519.SH", "CN", name="贵州茅台", calendar_id="XSHG")
                iid = inst["instrumentId"]
                # Seed unadjusted local 1d bars (prev_raw = 1512.00) AND fresh local 1m bars for today.
                now_dt = datetime.now(UTC)
                t0 = int((now_dt - timedelta(minutes=20)).timestamp()) * NS
                t1 = int((now_dt - timedelta(minutes=19)).timestamp()) * NS
                m_cols = {
                    "time": np.asarray([t0, t1], dtype=np.int64),
                    "close_time": np.asarray([t0 + 60 * NS, t1 + 60 * NS], dtype=np.int64),
                    "open": np.asarray([1490.0, 1510.0], dtype=np.float64),
                    "high": np.asarray([1515.0, 1521.0], dtype=np.float64),
                    "low": np.asarray([1486.6, 1508.0], dtype=np.float64),
                    "close": np.asarray([1510.0, 1516.44], dtype=np.float64),
                    "volume": np.asarray([100000.0, 200000.0], dtype=np.float64),
                }
                market.store.write(
                    SeriesKey(iid, "ohlcv", "last", "regular", "1m"),
                    m_cols,
                    fetched=[(t0, t1 + 60 * NS)],
                    source="yfinance",
                )
                d0 = int((now_dt - timedelta(days=2)).timestamp()) * NS
                d1 = int((now_dt - timedelta(days=1)).timestamp()) * NS
                d_cols = {
                    "time": np.asarray([d0, d1], dtype=np.int64),
                    "close_time": np.asarray([d0 + 86400 * NS, d1 + 86400 * NS], dtype=np.int64),
                    "open": np.asarray([1510.0, 1490.0], dtype=np.float64),
                    "high": np.asarray([1515.0, 1521.0], dtype=np.float64),
                    "low": np.asarray([1505.0, 1486.6], dtype=np.float64),
                    "close": np.asarray([1512.0, 1516.44], dtype=np.float64),
                    "volume": np.asarray([3000000.0, 3347004.0], dtype=np.float64),
                }
                market.store.write(
                    SeriesKey(iid, "ohlcv", "last", "regular", "1d"),
                    d_cols,
                    fetched=[(d0, d1 + 86400 * NS)],
                    source="yfinance",
                )

                board = BoardService(market)
                board.tencent_quote_url = f"{srv.base_url}/q="
                detail = await board.instrument_detail({"instrumentId": iid, "symbol": "600519.SH"})
                out_inst = detail["instrument"]
                assert out_inst["last"] == pytest.approx(1516.44)
                assert out_inst["prev"] == pytest.approx(1486.40)
                assert out_inst["chg"] == pytest.approx(30.04)
                assert out_inst["pct"] == pytest.approx(2.02)
                assert out_inst["turnover"] == pytest.approx(5040000000.0)
            finally:
                await market.close()

    asyncio.run(scenario())


def test_watchlist_precious_metric_sets_exact_fx_decimals_and_sunday_1m_walkback(tmp_path):
    """Dukascopy FX pairs emit exact dp (5/3/2) in watchlist metrics and walk back 3 days across Sunday closures."""
    async def scenario():
        market = Market(None, tmp_path)
        await market.start(load_catalogs=False)
        try:
            board = BoardService(market)
            board._precious_quotes["EURUSD"] = {"last": 1.08456}
            board._precious_quotes["USDJPY"] = {"last": 154.321}
            board._precious_quotes["XAUUSD"] = {"last": 2650.45}
            board._precious_context["EURUSD"] = {"prev": 1.08000, "spark": [1.081, 1.084]}
            board._precious_context["USDJPY"] = {"prev": 154.000, "spark": [154.1, 154.3]}
            board._precious_context["XAUUSD"] = {"prev": 2640.00, "spark": [2642.0, 2650.0]}

            item_eur: dict = {}
            item_jpy: dict = {}
            item_xau: dict = {}
            board._watchlist._overlay_precious_metric(item_eur, "EURUSD")
            board._watchlist._overlay_precious_metric(item_jpy, "USDJPY")
            board._watchlist._overlay_precious_metric(item_xau, "XAUUSD")
            assert item_eur["dp"] == 5
            assert item_jpy["dp"] == 3
            assert item_xau["dp"] == 2

            # Simulate Sunday (today & yesterday empty, 2 days ago Friday has bars): walkback MUST find Friday.
            sunday_ns = int(datetime(2026, 4, 19, 12, 0, tzinfo=UTC).timestamp()) * NS
            fri_date = datetime(2026, 4, 17, tzinfo=UTC).date()
            called_dates: list = []

            class _FakeDuk:
                async def _day_1m(self, _code, _scale, d):
                    called_dates.append(d)
                    if d == fri_date:
                        t0 = int(datetime(2026, 4, 17, 15, 0, tzinfo=UTC).timestamp()) * NS
                        return {
                            "time": np.asarray([t0, t0 + 60 * NS], dtype=np.int64),
                            "close": np.asarray([1.08123, 1.08456], dtype=np.float64),
                            "volume": np.asarray([10.0, 12.0], dtype=np.float64),
                        }
                    return None

            spark, prev = await board._global._precious_spark_from_1m(_FakeDuk(), "EURUSD", sunday_ns, None)
            assert len(spark) == 2
            assert spark[-1] == pytest.approx(1.08456)
            assert prev == pytest.approx(1.08123)
            assert fri_date in called_dates
        finally:
            await market.close()

    asyncio.run(scenario())
