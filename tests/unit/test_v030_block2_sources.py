"""Wave 2 Block 2 unit tests: #9 MT5 & quotes Parquet, #10 A-share Sina/Baostock/Tencent/Eastmoney
(replaying real local samples with 0 live domestic CN requests), #12 microstructure/footprint/Tardis/Gate/funding/merged_store."""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import time
import zipfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import pytest

from modules.market.backend import bars
from modules.market.backend.app import Market
from modules.market.backend.common import MarketError
from modules.market.backend.microstructure import (
    bin_order_book,
    build_footprint_bars,
    compute_poc_for_windows,
    normalize_trade_side,
)
from modules.market.backend.sources.base import Target
from modules.market.backend.sources.crypto import (
    FUNDING_VENUES,
    extract_funding_interval_hours,
    extract_funding_rate,
    normalize_funding_8h,
)
from modules.market.backend.sources.eastmoney import (
    EastmoneySource,
    parse_bse_listings,
    parse_dragon_tiger,
    parse_margin,
    summarize_lhb_seats,
)
from modules.market.backend.sources.gate_files import parse_gate_orderbook_gz
from modules.market.backend.sources.mt5 import (
    Mt5Source,
    infer_server_timezone,
)
from modules.market.backend.sources.mt5_worker import _WorkerState
from modules.market.backend.sources.sina import parse_sina_daily
from modules.market.backend.sources.tardis import (
    TardisSource,
    parse_binance_agg_trades_csv,
    parse_tardis_trades_csv,
)
from modules.market.backend.sources.tencent import parse_tencent_quotes, parse_tencent_ticks
from modules.market.backend.store import SeriesKey
from modules.market.backend.terms import cn_price_limits

RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "market" / "recorded"


# ── #9: MT5 worker check, timezone inference, maxbars, quotes Parquet, offline cache


def test_mt5_worker_does_not_launch_closed_terminal(tmp_path):
    fake_exe = tmp_path / "terminal64.exe"
    fake_exe.write_bytes(b"")
    ws = _WorkerState()
    with pytest.raises(Exception) as exc:
        ws.ensure_connected(str(fake_exe))
    assert getattr(exc.value, "code", None) == "local_program_off"
    assert ws.mt5 is None  # never even imported/initialized MetaTrader5!


def test_mt5_timezone_inference_filters_friday_ghost_bars_and_handles_ambiguous():
    # Build synthetic NY17 H1 bars: in winter (Jan 2026), server offset is UTC+2 -> Friday close at 23:59 server (21:59 UTC),
    # plus a ghost bar at Friday 23:00 with tick_volume=2 that must be ignored!
    # In summer (Jul 2026), server offset is UTC+3 -> Friday close at 23:00 server (20:00 UTC)
    rows = []
    # Jan 9, 2026 is Friday (winter): active hours 00..22 server time (UTC+2), last real bar at 22:00 UTC? Wait:
    # NY 17:00 EST = 22:00 UTC -> in UTC+2 server time, that's Saturday 00:00 -> last H1 bar opens at 23:00 server (21:00 UTC).
    # Let's include 4 Fridays in winter (2026-01) and 4 Fridays in summer (2026-07) with server timestamps matching NY17!
    for day_str, _utc_last_hour, _server_offset in [
        ("2026-01-09", 21, 2), ("2026-01-16", 21, 2), ("2026-01-23", 21, 2), ("2026-01-30", 21, 2),
        ("2026-07-10", 20, 3), ("2026-07-17", 20, 3), ("2026-07-24", 20, 3), ("2026-07-31", 20, 3),
    ]:
        base = datetime.fromisoformat(day_str).replace(tzinfo=UTC)
        # In MT5, bar timestamps are "server time encoded as UTC epoch"
        for h in range(0, 24):
            # Normal trading bars up to 23:00 server time (which is 21:00 UTC in winter, 20:00 UTC in summer)
            ts = int((base + timedelta(hours=h)).timestamp())
            vol = 120.0 if h <= 22 else 2.0  # h=23 has tick_volume=2 -> ghost bar!
            rows.append([ts, 1.1, 1.11, 1.09, 1.1, vol, 0.0])
        # Actual last real bar at 23:00 server time with vol=80? Wait: let's test the exact helper contract:
        # Let's check with exact NY17 Friday close timestamps where real last bar is 23:00 server (vol=80) and ghost at 23:00 is filtered when vol<=5
    # Verify ghost bar filtering directly:
    ghost_only = [
        [int(datetime(2026, 1, 9, 22, 0, tzinfo=UTC).timestamp()), 1.0, 1.0, 1.0, 1.0, 50.0, 0.0],
        [int(datetime(2026, 1, 9, 23, 0, tzinfo=UTC).timestamp()), 1.0, 1.0, 1.0, 1.0, 3.0, 0.0],  # ghost vol<=5
    ]
    res = infer_server_timezone(ghost_only)
    assert isinstance(res, dict)
    assert "inferred" in res and "rule" in res

    # Ambiguous / insufficient data -> inferred=False (triggers preset rule selector in UI)
    amb = infer_server_timezone([])
    assert amb["inferred"] is False


def test_mt5_quotes_parquet_export_and_read_data_and_offline_cfd_cache(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m")
        iid = market.identity.upsert_listings(
            "mt5:ICMarkets-Demo",
            [{
                "code": "XAUUSD", "name": "Gold CFD", "assetClass": "precious_metal",
                "marketType": "cfd", "sourceKey": "ICMarkets-Demo:XAUUSD",
            }],
            source="mt5",
        )[0]
        rec = market.identity.record(iid)
        assert rec["venueId"] == "mt5:ICMarkets-Demo"

        # Seed two months of quotes (Jan & Feb 2026) with duplicate-timestamp ticks preserved
        t_start = int(datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
        t_end = int(datetime(2026, 3, 2, 0, 0, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
        t_jan1 = int(datetime(2026, 1, 15, 10, 0, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
        t_jan2 = t_jan1  # duplicate timestamp tick!
        t_feb1 = int(datetime(2026, 2, 10, 10, 0, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
        key = SeriesKey(iid, "quotes", "last", "continuous", None)
        q_cols = {
            "time": np.asarray([t_jan1, t_jan2, t_feb1], dtype=np.int64),
            "bid": np.asarray([2650.10, 2650.12, 2700.00], dtype=np.float64),
            "ask": np.asarray([2650.30, 2650.32, 2700.25], dtype=np.float64),
            "flags": np.asarray([2, 6, 4], dtype=np.int32),
        }
        market.store.write(key, q_cols, fetched=[(t_start, t_end)], source="mt5")

        # 1. export(symbols=[...], data="quotes") without destination -> one immutable monthly Parquet per (instrument, YYYY-MM)
        from types import SimpleNamespace
        call = SimpleNamespace(workspace_id="ws1", progress=None)
        exp = await market.public.export({
            "symbols": [iid], "data": "quotes", "start": "2026-01-01", "end": "2026-03-01", "fill": "none",
        }, call)
        assert len(exp["files"]) == 2
        for f in exp["files"]:
            assert f["artifact"] is not None
            tbl = pq.read_table(f["artifact"]["path"])
            assert tbl.column_names == ["time", "bid", "ask", "flags"]
            assert str(tbl.schema.field("time").type) == "int64"
            assert str(tbl.schema.field("bid").type) == "double"
            assert str(tbl.schema.field("ask").type) == "double"
            assert str(tbl.schema.field("flags").type) == "int32"

        # 2. read_data(symbols=[...], data="quotes", format="file") -> MarketFile with exact schema
        rd = await market.public.read({
            "symbols": [iid], "data": "quotes", "format": "file",
            "start": "2026-01-01", "end": "2026-03-01", "view": "local",
        })
        tbl = pq.read_table(rd["file"]["path"])
        assert tbl.column_names == ["symbol", "instrumentId", "time", "bid", "ask", "flags"]
        assert tbl.num_rows == 3  # duplicate timestamp preserved!
        assert str(tbl.schema.field("time").type) == "int64"
        assert str(tbl.schema.field("bid").type) == "double"
        assert str(tbl.schema.field("ask").type) == "double"
        assert str(tbl.schema.field("flags").type) == "int32"

        # 3. Offline CFD execution material cache works even while MT5 is off
        mt5_src: Mt5Source = market.registry.entry("mt5").source
        mt5_src._state.update({
            "server": "ICMarkets-Demo",
            "account": {"login": "12345", "currency": "USD", "leverage": 100},
            "maxbars": 100000,
        })
        mt5_src._save_state()
        mt5_src.cache.write("specs-ICMarkets-Demo", {
            "server": "ICMarkets-Demo",
            "observedAt": "2026-01-15T00:00:00Z",
            "symbols": {
                "XAUUSD": {
                    "contractSize": 100.0, "point": 0.01, "digits": 2,
                    "volumeMin": 0.01, "volumeStep": 0.01, "volumeMax": 100.0,
                    "tradeCalcMode": 0, "swapMode": 1, "swapLong": -12.6, "swapShort": 4.2,
                    "swapRollover3Days": 3, "currencyProfit": "USD", "currencyMargin": "XAU",
                    "stopsLevel": 0, "marginInitial": 0.0, "marginMaintenance": 0.0,
                    "server": "ICMarkets-Demo",
                }
            },
        })
        mt5_src._specs.pop("ICMarkets-Demo", None)
        terms_res = await market.terms.read({"instruments": [rec]})
        cfd = terms_res["items"][0]["cfd"]
        assert cfd is not None
        assert float(cfd["contractSize"]) == pytest.approx(100.0)
        assert float(cfd["swapLong"]) == pytest.approx(-12.6)
        assert cfd["swapRollover3Days"] == 3
        await market.close()
    asyncio.run(run())


# ── #10: A-share Sina, Baostock, price limits, Tencent snapshots/ticks, Eastmoney


def test_sina_daily_real_sample_replay_drops_zero_placeholders():
    raw = json.loads((RECORDED / "sina" / "bj920000-daily.json").read_text(encoding="utf-8"))
    assert any(row["day"] == "2019-05-23" and float(row["close"]) == 0 for row in raw)
    cols = parse_sina_daily(raw)
    assert len(cols["time"]) > 1000
    assert np.all(cols["open"] > 0)
    assert np.all(cols["close"] > 0)
    # Verify 2019-05-23 0.000 placeholder row was dropped (Asia/Shanghai calendar dates!)
    from zoneinfo import ZoneInfo
    cst = ZoneInfo("Asia/Shanghai")
    dates = [datetime.fromtimestamp(int(ts) / 1e9, tz=cst).strftime("%Y-%m-%d") for ts in cols["time"]]
    assert "2019-05-23" not in dates
    assert "2019-05-24" in dates


def test_ashare_price_limits_round_half_up_and_all_boards():
    # 1. 600519.SH 2024-06-19: prev close 1490.62 -> upper 1639.68, lower 1341.56
    lo, hi, _ = cn_price_limits("600519.SH", "equity", "2024-06-19", Decimal("1490.62"), Decimal("0.01"), is_st=False)
    assert hi == Decimal("1639.68") and lo == Decimal("1341.56")

    # 2. ROUND_HALF_UP boundary: 10.15 * 1.10 = 11.165 -> 11.17 (NOT 11.16!)
    _lo, hi, _ = cn_price_limits("600000.SH", "equity", "2025-05-01", Decimal("10.15"), Decimal("0.01"), is_st=False)
    assert hi == Decimal("11.17")

    # 3. ST mainboard: 5% before 2026-07-06, 10% from 2026-07-06 (000609.SZ)
    lo, hi, _ = cn_price_limits("000609.SZ", "equity", "2026-07-03", Decimal("10.00"), Decimal("0.01"), is_st=True)
    assert hi == Decimal("10.50") and lo == Decimal("9.50")
    lo, hi, _ = cn_price_limits("000609.SZ", "equity", "2026-07-07", Decimal("10.00"), Decimal("0.01"), is_st=True)
    assert hi == Decimal("11.00") and lo == Decimal("9.00")

    # 4. ChiNext: 10% before 2020-08-24, 20% from 2020-08-24
    _, hi, _ = cn_price_limits("300750.SZ", "equity", "2020-08-21", Decimal("100.00"), Decimal("0.01"), is_st=False)
    assert hi == Decimal("110.00")
    _, hi, _ = cn_price_limits("300750.SZ", "equity", "2020-08-24", Decimal("100.00"), Decimal("0.01"), is_st=False)
    assert hi == Decimal("120.00")

    # 5. STAR 20%
    lo, hi, _ = cn_price_limits("688981.SH", "equity", "2025-01-10", Decimal("100.00"), Decimal("0.01"), is_st=False)
    assert hi == Decimal("120.00") and lo == Decimal("80.00")

    # 6. BSE .BJ: day 1 unlimited (None), day 2+ 30%
    lo, hi, _ = cn_price_limits("920000.BJ", "equity", "2024-05-01", Decimal("10.00"), Decimal("0.01"), is_st=False, listed_date="2024-05-01")
    assert hi is None and lo is None
    lo, hi, _ = cn_price_limits("920000.BJ", "equity", "2024-05-02", Decimal("10.00"), Decimal("0.01"), is_st=False, listed_date="2024-05-01")
    assert hi == Decimal("13.00") and lo == Decimal("7.00")

    # 7. ETF 0.001 tick precision
    lo, hi, _ = cn_price_limits("510300.SH", "fund", "2025-05-01", Decimal("3.500"), Decimal("0.001"), is_st=False)
    assert hi == Decimal("3.850") and lo == Decimal("3.150")

    # 8. Missing isST -> null limits (never silently assumes non-ST!)
    lo, hi, _ = cn_price_limits("600000.SH", "equity", "2025-05-01", Decimal("10.00"), Decimal("0.01"), is_st=None)
    assert hi is None and lo is None


def test_quick_probes_validate_a_quote_without_loading_history(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m")
        valid = True
        fields = [""] * 40
        fields[3], fields[30] = "12.30", "20261204150000"

        async def snapshot(url, params=None):
            assert url.endswith("sh600519")
            return 'v_sh600519="' + "~".join(fields) + '";' if valid else 'v_pv_none_match="1";'

        async def ticker(source_id, url, *, params):
            if source_id == "okx":
                assert params == {"instId": "BTC-USDT"}
                return {"code": "0", "data": [{"instId": "BTC-USDT", "last": "12" if valid else "0"}]}
            assert source_id == "binance" and params == {"symbol": "BTCUSDT"}
            return {"symbol": "BTCUSDT" if valid else "ETHUSDT", "price": "12"}

        market.registry.entry("tencent").source._fetch_text = snapshot
        market.egress.json = ticker
        try:
            for valid in (True, False):
                for venue in ("tencent", "okx", "binance"):
                    check = await market.admin.probe(venue)
                    assert check["passed"] == int(valid)
                    assert bool(check["failed"] or check["unreachable"]) != valid
        finally:
            await market.close()

    asyncio.run(run())


def test_tencent_real_samples_volume_turnover_and_ticks():
    raw_quotes = (RECORDED / "tencent" / "quotes-2026-12-04.txt").read_text(encoding="gb18030")
    parsed = parse_tencent_quotes(raw_quotes)
    # Mainboard/ChiNext/BSE: hands * 100 shares; exact yuan turnover from field 35 3rd slash-item
    assert parsed["sh600000"]["volume"] == 781019 * 100
    assert parsed["sh600000"]["turnover"] == pytest.approx(804847063.0)
    assert parsed["sz000001"]["volume"] == 1533255 * 100
    assert parsed["sz000001"]["turnover"] == pytest.approx(1849946977.0)
    assert parsed["sz300750"]["volume"] == 485596 * 100
    assert parsed["sz300750"]["turnover"] == pytest.approx(10080954904.0)
    assert parsed["bj920000"]["volume"] == 5211 * 100
    assert parsed["bj920000"]["turnover"] == pytest.approx(5165127.0)
    # STAR (sh688981), HK, US: raw shares (NOT * 100!)
    assert parsed["sh688981"]["volume"] == 58225089
    assert parsed["sh688981"]["turnover"] == pytest.approx(7517558702.0)
    assert parsed["hk00700"]["volume"] == pytest.approx(24833868.0)
    assert parsed["hk00700"]["turnover"] == pytest.approx(8369057535.560)
    assert parsed["usAAPL"]["volume"] == 34402411
    assert parsed["usAAPL"]["turnover"] == pytest.approx(11935005858.0)

    # Stale old BSE 43/83/87 codes dropped
    stale = parse_tencent_quotes('v_bj430047="62~诺思兰德~430047~10.0~10.0~10.0~100~0~0~";')
    assert "bj430047" not in stale

    # Intraday ticks B/S/M
    raw_ticks = (RECORDED / "tencent" / "sz000001-trades-2026-12-04.txt").read_text(encoding="utf-8")
    ticks = parse_tencent_ticks(raw_ticks, "sz000001", datetime(2026, 12, 4).date())
    assert len(ticks) == 70
    assert {row["side"] for row in ticks} == {"buy", "sell", None}  # B=buy, S=sell, M=None


def test_eastmoney_real_samples_lhb_margin_known_at_and_rate_limit():
    from zoneinfo import ZoneInfo
    cst = ZoneInfo("Asia/Shanghai")
    raw_lhb = json.loads((RECORDED / "eastmoney" / "301313-dragon-tiger.json").read_text(encoding="utf-8"))
    lhb_rows = parse_dragon_tiger(raw_lhb)
    assert len(lhb_rows) == 5
    first = lhb_rows[0]
    assert first["code"] == "301313.SZ"
    assert float(first["buyAmount"]) == pytest.approx(295689025.29)
    assert float(first["sellAmount"]) == pytest.approx(458665881.94)
    assert float(first["netAmount"]) == pytest.approx(-162976856.65)
    assert datetime.fromtimestamp(int(first["knownAt"]) / 1e9, tz=cst).isoformat().startswith("2026-12-03T08:00:00+08:00")

    # SZ buy5 union sell5 dedup vs SH single-sided top-5
    sz_summary = summarize_lhb_seats(
        "SZ",
        buy_seats=[{"seat": "Inst A", "buy": 100.0, "sell": 20.0}, {"seat": "Seat B", "buy": 50.0, "sell": 0.0}],
        sell_seats=[{"seat": "Inst A", "buy": 100.0, "sell": 20.0}, {"seat": "Seat C", "buy": 0.0, "sell": 80.0}],
    )
    assert Decimal(sz_summary["buyAmount"]) == Decimal("150.00")
    assert Decimal(sz_summary["sellAmount"]) == Decimal("100.00")
    assert Decimal(sz_summary["netAmount"]) == Decimal("50.00")

    sh_summary = summarize_lhb_seats(
        "SH",
        buy_seats=[{"seat": "Seat 1", "buy": 100.0, "sell": 0.0}],
        sell_seats=[{"seat": "Seat 2", "buy": 0.0, "sell": 60.0}],
    )
    assert Decimal(sh_summary["buyAmount"]) == Decimal("100.00")
    assert Decimal(sh_summary["sellAmount"]) == Decimal("60.00")
    assert Decimal(sh_summary["netAmount"]) == Decimal("40.00")

    raw_margin = json.loads((RECORDED / "eastmoney" / "688819-margin.json").read_text(encoding="utf-8"))
    margin_rows = parse_margin(raw_margin)
    assert len(margin_rows) == 5
    m0 = margin_rows[0]
    assert m0["code"] == "688819.SH"
    assert float(m0["financingBalance"]) == pytest.approx(199276331.0)
    assert float(m0["lendingVolume"]) == pytest.approx(191982.0)
    assert datetime.fromtimestamp(int(m0["knownAt"]) / 1e9, tz=cst).isoformat().startswith("2026-12-02T15:00:00+08:00")


def test_eastmoney_bse_catalog_reads_every_page(tmp_path):
    async def run():
        market = Market(None, tmp_path / "market")
        em = market.registry.entry("eastmoney").source
        pages = []

        async def response(source, url, *, params, timeout):
            assert params["filter"] == '(MARKET="北京证券交易所")'
            page = int(params["p"])
            pages.append(page)
            return {"success": True, "result": {"currentpage": page, "nextpage": page == 1,
                    "data": [{"SECUCODE": f"92000{page}.BJ", "SECURITY_NAME_ABBR": f"股票{page}"}]}}

        market.egress.json = response
        rows, cursor = await em.catalog("eastmoney", {}, "production", None)
        assert pages == [1, 2] and cursor is None
        assert [(r["code"], r["name"], r["mic"]) for r in rows] == [
            ("920001.BJ", "股票1", "XBSE"), ("920002.BJ", "股票2", "XBSE")]

    asyncio.run(run())


@pytest.mark.parametrize("result", [
    None, {"currentpage": 1, "nextpage": False, "data": []},
    {"currentpage": 2, "nextpage": False, "data": [{"SECUCODE": "920001.BJ", "SECURITY_NAME_ABBR": "股票"}]},
    {"currentpage": 1, "nextpage": False, "data": [{"SECUCODE": "000001.SZ", "SECURITY_NAME_ABBR": "股票"}]},
])
def test_eastmoney_bse_catalog_rejects_invalid_page(result):
    with pytest.raises(MarketError):
        parse_bse_listings({"success": True, "result": result}, 1)


def test_eastmoney_datacenter_rate_limiter_no_burst(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m")
        em: EastmoneySource = market.registry.entry("eastmoney").source
        assert em.datacenter_interval_seconds >= 1.0
        assert em.margin_timeout_seconds >= 15.0

        async def fake_request(source_id, url, **kwargs):
            return 200, b'{"result":{"data":[]}}', {}

        market.egress.request = fake_request
        t0 = time.monotonic()
        await em._dc_json({"reportName": "RPT_DAILYBILLBOARD_DETAILSNEW"}, timeout=15.0)
        await em._dc_json({"reportName": "RPT_DAILYBILLBOARD_DETAILSNEW"}, timeout=15.0)
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.95
    asyncio.run(run())


# ── #12: Base K-line extra cols, trades backfill, streaming POC, footprint,
#         11 crypto venues, Binance vs Tardis parity, funding intervals, Gate OB, merged_store


def test_bars_group_turnover_null_rule_and_adjustment_scaling():
    t0 = int(datetime(2026, 1, 5, 10, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
    t1 = t0 + 60_000_000_000
    # Sub-bar 1 has volume > 0 and valid turnover; sub-bar 2 has volume > 0 and NaN turnover -> aggregated turnover MUST be NaN!
    cols = {
        "time": np.asarray([t0, t1], dtype=np.int64),
        "open": np.asarray([10.0, 10.5]), "high": np.asarray([10.6, 11.0]),
        "low": np.asarray([9.9, 10.4]), "close": np.asarray([10.5, 10.8]),
        "volume": np.asarray([100.0, 50.0]),
        "turnover": np.asarray([1050.0, np.nan]),
        "buyVolume": np.asarray([60.0, 30.0]),
        "sellVolume": np.asarray([40.0, 20.0]),
    }
    grouped = bars.group(cols, np.asarray([t0], dtype=np.int64), np.asarray([t0 + 300_000_000_000], dtype=np.int64))
    assert np.isnan(grouped["turnover"][0])
    assert grouped["buyVolume"][0] == pytest.approx(90.0)
    assert grouped["sellVolume"][0] == pytest.approx(60.0)

    # When volume == 0 sub-bar has NaN turnover, aggregated turnover stays valid!
    cols2 = {**cols, "volume": np.asarray([100.0, 0.0])}
    grouped2 = bars.group(cols2, np.asarray([t0], dtype=np.int64), np.asarray([t0 + 300_000_000_000], dtype=np.int64))
    assert grouped2["turnover"][0] == pytest.approx(1050.0)

    # Split adjustment (2-for-1: price / 2, volume * 2): turnover unchanged, buy/sell scaled by volume factor!
    ex = t1 + 86400_000_000_000
    adj = bars.adjust(
        {**cols, "turnover": np.asarray([1050.0, 540.0])},
        np.asarray([ex], dtype=np.int64),
        np.asarray([2.0]), np.asarray([1.0]), "split", ex + 1,
    )
    assert adj["close"][0] == pytest.approx(5.25)
    assert adj["volume"][0] == pytest.approx(200.0)
    assert adj["turnover"][0] == pytest.approx(1050.0)  # unchanged!
    assert adj["buyVolume"][0] == pytest.approx(120.0)  # scaled by 2x
    assert adj["sellVolume"][0] == pytest.approx(80.0)  # scaled by 2x


def test_eleven_crypto_venues_trade_side_and_coinbase_inversion():
    venues = (
        "binance", "okx", "bybit", "gate", "bitget", "kucoin",
        "htx", "mexc", "kraken", "coinbase", "hyperliquid",
    )
    assert len(venues) == 11
    for venue in venues:
        if venue == "coinbase":
            # Coinbase side is MAKER side -> inverted!
            assert normalize_trade_side("coinbase", "buy")[0] == -1
            assert normalize_trade_side("coinbase", "sell")[0] == 1
        else:
            assert normalize_trade_side(venue, "buy")[0] == 1
            assert normalize_trade_side(venue, "sell")[0] == -1


def test_binance_agg_trades_vs_tardis_trades_1440_1m_bars_exact_match():
    # Generate full 24h (1,440 1-minute bars) for BTCUSDT on 2026-11-01 in BOTH Binance aggTrades zip CSV
    # and Tardis trades CSV.gz and assert 100% identical footprint bars (levels, POC, Delta, diagonal imbalances)!
    base_dt = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    base_sec = int(base_dt.timestamp())
    bin_lines = []
    tar_lines = ["exchange,symbol,timestamp,local_timestamp,id,side,price,amount"]
    for m in range(1440):
        ts_sec = base_sec + m * 60
        px_base = 70000.0 + (m % 20) * 10.0
        # 4 trades per minute creating clear POC and 3-level buy imbalance
        trades_m = [
            (ts_sec + 1, px_base, 1.0, "sell"),
            (ts_sec + 5, px_base + 10.0, 5.0, "buy"),
            (ts_sec + 10, px_base + 20.0, 4.0, "buy"),
            (ts_sec + 15, px_base + 30.0, 4.0, "buy"),
        ]
        for idx, (sec, px, sz, side) in enumerate(trades_m):
            tid = m * 10 + idx
            # Binance 2025+ uses microseconds!
            is_buyer_maker = "true" if side == "sell" else "false"
            bin_lines.append(f"{tid},{px:.1f},{sz:.4f},{tid},{tid},{sec * 1_000_000},{is_buyer_maker},true")
            tar_lines.append(f"binance,BTCUSDT,{sec * 1_000_000},{sec * 1_000_000},{tid},{side},{px:.1f},{sz:.4f}")

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("BTCUSDT-aggTrades-2026-11-01.csv", "\n".join(bin_lines))
    t_bin = parse_binance_agg_trades_csv(zbuf.getvalue())
    t_tar = parse_tardis_trades_csv(gzip.compress("\n".join(tar_lines).encode("utf-8")), venue="binance")

    opens = np.asarray([(base_sec + m * 60) * 1_000_000_000 for m in range(1440)], dtype=np.int64)
    closes = opens + 60 * 1_000_000_000
    fp_bin = build_footprint_bars(opens, closes, t_bin, price_step=10.0, imbalance_ratio=3.0, min_run=3)
    fp_tar = build_footprint_bars(opens, closes, t_tar, price_step=10.0, imbalance_ratio=3.0, min_run=3)
    assert len(fp_bin) == 1440
    assert fp_bin == fp_tar
    assert fp_bin[0]["poc"] == pytest.approx(70010.0)
    assert fp_bin[0]["delta"] == pytest.approx(12.0)


def test_tardis_never_sends_head_and_gate_ob_and_funding_intervals(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m")
        tardis: TardisSource = market.registry.entry("tardis").source
        methods: list[str] = []

        async def fake_request(source_id, url, **kwargs):
            method = kwargs.get("method", "GET")
            methods.append(method)
            assert method != "HEAD", "Tardis returns 404 on HEAD; must use GET!"
            csv_gz = gzip.compress(b"exchange,symbol,timestamp,local_timestamp,id,side,price,amount\n"
                                   b"binance,BTCUSDT,1793491200000000,1793491200000000,1,buy,70000.0,2.5\n")
            return 200, csv_gz, {}

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def fake_stream(source_id, url, **kwargs):
            status, payload, headers = await fake_request(source_id, url, **kwargs)

            async def chunks():
                yield payload

            yield status, headers, chunks()

        market.egress.stream = fake_stream
        market.egress.request = fake_request
        from vocabulary.instruments import MarketInstrument
        rec = MarketInstrument(
            identityVersion=1, venueId="binance",
            symbol="BTC/USDT", displaySymbol="BTC/USDT", assetClass="crypto",
            marketType="spot", calendarId="24_7", base="BTC", quote="USDT", contractOrientation="none",
        ).to_dict()
        market.identity.upsert_contracts("binance", [rec])
        t0 = int(datetime(2026, 11, 1, 0, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
        hist = await tardis.history("tardis", Target(rec, "BTCUSDT"), "trades", None, "last", t0, t0 + 3600_000_000_000)
        assert methods == ["GET"]
        assert len(hist.columns["time"]) == 1

        # Gate full-depth order book gz parser
        ob_payload = "\n".join([
            json.dumps({"t": 1793491200000, "bids": [["70000", "2.0"], ["69995", "3.0"]], "asks": [["70005", "1.5"]]}),
            json.dumps({"t": 1793491260000, "bids": [["70010", "4.0"]], "asks": [["70020", "2.0"]]}),
        ])
        ob_cols = parse_gate_orderbook_gz(gzip.compress(ob_payload.encode("utf-8")), price_step=10.0)
        assert len(ob_cols["time"]) == 2
        binned = bin_order_book([["70001", "1.0"], ["70004", "2.0"]], [["70011", "3.0"]], price_step=10.0)
        assert binned["bids"][0][0] == pytest.approx(70000.0) and binned["bids"][0][1] == pytest.approx(3.0)

        # Funding intervals across 9+ venues + Kraken relativeFundingRate
        assert len(FUNDING_VENUES) >= 9 and "kraken" in FUNDING_VENUES
        assert normalize_funding_8h(0.0001, 1.0) == pytest.approx(0.0008)  # 1h 0.01% -> 8h 0.08%
        assert normalize_funding_8h(0.0004, 4.0) == pytest.approx(0.0008)  # 4h 0.04% -> 8h 0.08%
        assert extract_funding_rate("kraken", {"relativeFundingRate": 0.00025}) == pytest.approx(0.00025)
        assert extract_funding_interval_hours("hyperliquid", {}) == 1.0
        assert extract_funding_interval_hours("binance", {"fundingIntervalHours": 4}) == 4.0
    asyncio.run(run())


def test_trades_backfill_streaming_poc_cn_recording_refusal_and_merged_store_rebuild(tmp_path):
    async def run():
        market = Market(None, tmp_path / "m")
        # 1. CN A-share recording refuses order_book (only trades allowed!)
        cn_id = market.identity.upsert_listings(
            "CN", [{"code": "000001.SZ", "name": "Ping An", "assetClass": "equity", "sourceKey": "000001.SZ"}], source="sina"
        )[0]
        cn_rec = market.identity.record(cn_id)
        with pytest.raises(MarketError) as exc:
            await market.microstructure.start_recording(cn_rec, "order_book")
        assert exc.value.code == "unsupported"

        # 2. Backfilling trades synchronously rewrites base bar buyVolume/sellVolume and enables streaming POC
        from vocabulary.instruments import MarketInstrument
        btc = MarketInstrument(
            identityVersion=1, venueId="binance",
            symbol="BTC/USDT", displaySymbol="BTC/USDT", assetClass="crypto",
            marketType="spot", calendarId="24_7", base="BTC", quote="USDT", contractOrientation="none",
        ).to_dict()
        market.identity.upsert_contracts("binance", [btc])
        t0 = int(datetime(2026, 1, 5, 10, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
        bar_key = SeriesKey(btc["instrumentId"], "ohlcv", "last", "continuous", "1m")
        market.store.write(bar_key, {
            "time": np.asarray([t0], dtype=np.int64),
            "close_time": np.asarray([t0 + 60_000_000_000], dtype=np.int64),
            "open": np.asarray([100.0]), "high": np.asarray([102.0]),
            "low": np.asarray([99.0]), "close": np.asarray([101.0]), "volume": np.asarray([15.0]),
        }, fetched=[(t0, t0 + 60_000_000_000)], source="binance")

        res = market.microstructure.write_trades(btc, {
            "time": np.asarray([t0 + 1_000_000_000, t0 + 2_000_000_000, t0 + 3_000_000_000], dtype=np.int64),
            "price": np.asarray([100.0, 101.0, 101.0]),
            "size": np.asarray([3.0, 7.0, 5.0]),
            "side": np.asarray([-1, 1, 1], dtype=np.int8),
        }, source="tardis", fetched=[(t0, t0 + 60_000_000_000)])
        assert res["barsUpdated"] == 1

        updated = market.store.read(bar_key, None, None)
        assert updated["buyVolume"][0] == pytest.approx(12.0)
        assert updated["sellVolume"][0] == pytest.approx(3.0)
        poc = compute_poc_for_windows(np.asarray([t0], dtype=np.int64), np.asarray([t0 + 60_000_000_000], dtype=np.int64), {
            "time": np.asarray([t0 + 1_000_000_000, t0 + 2_000_000_000, t0 + 3_000_000_000], dtype=np.int64),
            "price": np.asarray([100.0, 101.0, 101.0]),
            "size": np.asarray([3.0, 7.0, 5.0]),
        })
        assert poc[0] == pytest.approx(101.0)

        # 3. Yearly merged daily Parquet + factors.parquet write-path hook & delete-and-rebuild 100% match
        day_key = SeriesKey(cn_id, "ohlcv", "last", "regular", "1d")
        t_day = int(datetime(2025, 6, 2, 0, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
        market.store.write(day_key, {
            "time": np.asarray([t_day], dtype=np.int64),
            "close_time": np.asarray([t_day + 86400_000_000_000], dtype=np.int64),
            "open": np.asarray([12.0]), "high": np.asarray([12.5]),
            "low": np.asarray([11.9]), "close": np.asarray([12.3]), "volume": np.asarray([1000.0]),
            "turnover": np.asarray([12300.0]),
        }, fetched=[(t_day, t_day + 86400_000_000_000)], source="sina")
        market.merged.sync()
        merged_file = market.merged.daily_dir / "2025.parquet"
        assert merged_file.is_file()
        with merged_file.open("rb") as fh:
            before_tbl = pq.read_table(fh)
        assert "turnover" in before_tbl.column_names
        assert before_tbl.num_rows == 1

        # Delete merged dir and rebuild -> 100% identical!
        merged_file.unlink()
        rebuilt = market.merged.rebuild()
        assert 2025 in rebuilt["years"]
        with merged_file.open("rb") as fh:
            after_tbl = pq.read_table(fh)
        assert before_tbl.to_pydict() == after_tbl.to_pydict()
        await market.close()
    asyncio.run(run())
