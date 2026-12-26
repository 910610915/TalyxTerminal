"""Regression tests for Market Data panel estimates, capabilities, and metadata hygiene."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from modules.market.backend.app import Market
from modules.market.backend.common import MarketError
from modules.market.backend.display import place_name
from modules.market.backend.public_results import FetchEstimate
from modules.market.backend.sources.indices import NOTE as SP500_NOTE
from modules.market.backend.sources.indices import Sp500History


def _run(coro):
    return asyncio.run(coro)


async def _make_offline_market(tmp_path: Path) -> Market:
    market = Market(None, tmp_path / "market")
    await market.start(load_catalogs=False)
    # Populate declared coverages offline (no network requests).
    for sid in ("baostock", "sina", "tencent", "eastmoney", "yfinance", "sec", "deribit", "kraken", "okx"):
        entry = market.registry.entries.get(sid)
        if entry is not None and entry.coverage is None:
            entry.coverage = await entry.source.describe(sid)
    return market


def _seed_cn_equities(market: Market, count: int) -> list[str]:
    t_2015 = str(int(datetime(2015, 1, 5, tzinfo=UTC).timestamp() * 1_000_000_000))
    rows = [
        {
            "type": "listing",
            "market": "CN",
            "code": f"{600000 + i:06d}.SH",
            "name": f"CN Stock {i}",
            "assetClass": "equity",
            "currency": "CNY",
            "calendarId": "XSHG",
            "listedFrom": t_2015,
            "active": True,
        }
        for i in range(count)
    ]
    return market.identity.upsert_listings("CN", rows, source="baostock")


def test_polluted_source_rates_floor_and_462_cn_five_year_eta(tmp_path: Path):
    """462 A-shares x 5 years daily bars must estimate realistically (2-30 min, never thousands of min)
    even when disk source-rates has been poisoned to 1.0 rows/s by tiny incremental fills."""
    async def scenario():
        market = await _make_offline_market(tmp_path)
        try:
            # Poison on-disk throughput cache for Baostock, Sina and Yahoo with 1.0 rows/s.
            for sid in ("baostock", "sina", "yfinance"):
                market.jobs._rates.write(sid, {"rowsPerSec": 1.0, "samples": 12})

            # Floor protection prevents poisoned cache from collapsing rows/s.
            assert market.jobs._rows_per_sec("baostock") >= 550.0
            assert market.jobs._rows_per_sec("sina") >= 1125.0
            assert market.jobs._rows_per_sec("yfinance") >= 3000.0

            # Tiny incremental fills (< 200 rows) must NOT overwrite or record throughput samples.
            market.jobs._rates.write("baostock", {"rowsPerSec": 1800.0, "samples": 4})
            market.jobs._record_rate("baostock", rows=5, elapsed=12.0)
            assert market.jobs._rates.read("baostock")["rowsPerSec"] == 1800.0
            assert market.jobs._rates.read("baostock")["samples"] == 4

            # Re-poison and run realistic 462 CN stocks x 5 years daily estimate via Baostock (rpm=30).
            market.jobs._rates.write("baostock", {"rowsPerSec": 1.0, "samples": 12})
            market.jobs._rates.write("sina", {"rowsPerSec": 1.0, "samples": 12})
            market.registry.set_enabled("sina", False)
            market.registry.set_enabled("yfinance", False)
            ids = _seed_cn_equities(market, 462)

            call = SimpleNamespace(workspace_id="ws-eta")
            est_bs = await market.public.estimate_fetch({
                "symbols": ids,
                "data": [{"kind": "bars", "timeframe": "1d"}],
                "start": "2021-01-01",
                "end": "2026-01-01",
            }, call)
            FetchEstimate.model_validate(est_bs)
            assert est_bs["estimatedBytes"] > 5_000_000
            assert est_bs["estimatedSeconds"] is not None
            # 462 requests at Baostock rpm=30 -> ~15.4 minutes (strictly inside 2-30 min, never 5927 min!).
            assert 120.0 <= est_bs["estimatedSeconds"] <= 1800.0
            assert est_bs["failures"] == []

            # Also verify with Sina enabled (rpm=60 -> ~7.7 minutes).
            market.registry.set_enabled("sina", True)
            market.registry.set_enabled("baostock", False)
            est_sina = await market.public.estimate_fetch({
                "symbols": ids,
                "data": [{"kind": "bars", "timeframe": "1d"}],
                "start": "2021-01-01",
                "end": "2026-01-01",
            }, call)
            FetchEstimate.model_validate(est_sina)
            assert est_sina["estimatedSeconds"] is not None
            assert 120.0 <= est_sina["estimatedSeconds"] <= 1800.0
            assert est_sina["failures"] == []
        finally:
            await market.close()

    _run(scenario())


def test_estimate_never_silently_skips_unsupported_kinds_and_501_not_rate_limited(tmp_path: Path):
    """Unsupported series/research kinds must produce explicit failures in estimate_details & estimate_fetch;
    supported research kinds contribute to estimates; HTTP 501 must not trigger wait_out cooldown."""
    async def scenario():
        market = await _make_offline_market(tmp_path)
        try:
            # CN with only Baostock + Eastmoney (no 1m bars source; Baostock has 5m/15m/30m/1h/1d).
            market.registry.set_enabled("yfinance", False)
            market.registry.set_enabled("sina", False)
            ids = _seed_cn_equities(market, 3)

            call = SimpleNamespace(workspace_id="ws-warn")
            est = await market.public.estimate_fetch({
                "symbols": ids,
                "data": [
                    {"kind": "bars", "timeframe": "1d"},
                    {"kind": "bars", "timeframe": "1m"},
                    {"kind": "funding_rate"},
                ],
                "start": "2024-01-01",
                "end": "2025-01-01",
            }, call)
            validated = FetchEstimate.model_validate(est)
            assert validated.estimatedBytes > 0
            failed_kinds = {f.kind: f.problem.code for f in validated.failures}
            assert failed_kinds.get("bars:1m") == "unsupported"
            assert failed_kinds.get("funding_rate") == "unsupported"

            # Research kind without configured source (CN earnings_dates has no enabled source) -> explicit failure.
            est_res_missing = await market.public.estimate_fetch({
                "symbols": ids[:2],
                "data": [{"kind": "earnings_dates"}],
                "start": "2024-01-01",
                "end": "2025-01-01",
            }, call)
            validated_missing = FetchEstimate.model_validate(est_res_missing)
            assert any(f.kind == "earnings_dates" and f.problem.code == "unsupported" for f in validated_missing.failures)

            # CN financials now has enabled strict PIT source (Baostock) -> contributes realistic estimate, 0 failures.
            est_fin_cn = await market.public.estimate_fetch({
                "symbols": ids[:2],
                "data": [{"kind": "financials"}],
                "start": "2024-01-01",
                "end": "2025-01-01",
            }, call)
            validated_fin_cn = FetchEstimate.model_validate(est_fin_cn)
            assert validated_fin_cn.estimatedBytes > 0
            assert (validated_fin_cn.estimatedSeconds or 0) > 0
            assert validated_fin_cn.failures == []

            # Research kind WITH enabled source (CN dragon_tiger via Eastmoney) -> contributes bytes & time, 0 failures.
            est_lhb = await market.public.estimate_fetch({
                "symbols": ids[:2],
                "data": [{"kind": "dragon_tiger"}],
                "start": "2024-01-01",
                "end": "2025-01-01",
            }, call)
            validated_lhb = FetchEstimate.model_validate(est_lhb)
            assert validated_lhb.estimatedBytes > 0
            assert (validated_lhb.estimatedSeconds or 0) > 0
            assert validated_lhb.failures == []

            # HTTP 501 must NOT be treated as a rate-limit cooldown in wait_out.
            job = await market.jobs.prepare(
                {"targets": [{"instrument": market.identity.record(ids[0])}], "kinds": [{"kind": "bars", "timeframe": "1d"}]},
                "k-501",
                workspace_id="ws-warn",
            )
            err_501 = MarketError("source_unavailable", "Not implemented", source_id="baostock", status=501)
            assert await market.jobs.wait_out(job, err_501) is False
        finally:
            await market.close()

    _run(scenario())


def test_get_lists_deribit_spot_isolation_zero_filtering_and_cn_capabilities(tmp_path: Path):
    """Deribit Spot never counts options/futures, empty (count==0) indices & markets are filtered out,
    CN downloadKinds excludes Tencent trades while recordKinds includes Tencent trades (never order_book),
    and source/venue metadata hides internal identifiers."""
    async def scenario():
        market = await _make_offline_market(tmp_path)
        try:
            # Disable other crypto exchanges so counts are deterministic.
            for vid in list(market.registry.entries):
                if vid in ("binance", "bitfinex", "bitget", "bybit", "coinbase", "cryptocom", "gate", "htx", "hyperliquid", "kucoin", "mexc", "okx"):
                    market.registry.set_enabled(vid, False)
            market.registry.set_enabled("deribit", True)
            market.registry.set_enabled("kraken", True)
            # Disable Yahoo on CN so Baostock + Sina + Tencent + Eastmoney drive CN capabilities.
            market.registry.set_enabled("yfinance", False)

            # Seed 2 CN equities (US/HK/FX stay empty -> must be filtered out!).
            _seed_cn_equities(market, 2)

            # Seed CN indices: CSI 300 has 2 active members, CSI 500 has 0 members (must be filtered out!).
            idx_ids = market.identity.upsert_listings("CN", [
                {"type": "listing", "market": "CN", "code": "000300.SH", "name": "沪深300指数",
                 "assetClass": "index", "currency": "CNY", "calendarId": "XSHG", "active": True},
                {"type": "listing", "market": "CN", "code": "000905.SH", "name": "中证500指数",
                 "assetClass": "index", "currency": "CNY", "calendarId": "XSHG", "active": True},
            ], source="baostock")
            market.research.documents["members"].write(idx_ids[0], {
                "source": "baostock",
                "fetchedAt": 1,
                "revision": 1,
                "rows": [
                    {"code": "600000.SH", "from": "100", "until": "200", "knownAt": "100"},
                    {"code": "600001.SH", "from": "100", "until": "200", "knownAt": "100"},
                ],
            })
            market.research.documents["members"].write(idx_ids[1], {
                "source": "baostock", "fetchedAt": 1, "revision": 1, "rows": [],
            })

            # Seed Deribit: 2 options + 1 dated future + 1 perpetual swap, ZERO spot!
            market.identity.upsert_contracts("deribit", [
                {"identityVersion": 1, "venueId": "deribit", "symbol": "BTC/USD:BTC-261225-100000-C",
                 "displaySymbol": "BTCUSD261225C100000", "base": "BTC", "quote": "USD", "settle": "BTC",
                 "marketType": "option", "assetClass": "crypto", "contractOrientation": "inverse",
                 "calendarId": "24_7", "adjustmentEligible": False, "nativeId": "BTC-25DEC26-100000-C", "active": True},
                {"identityVersion": 1, "venueId": "deribit", "symbol": "ETH/USD:ETH-261225-5000-P",
                 "displaySymbol": "ETHUSD261225P5000", "base": "ETH", "quote": "USD", "settle": "ETH",
                 "marketType": "option", "assetClass": "crypto", "contractOrientation": "inverse",
                 "calendarId": "24_7", "adjustmentEligible": False, "nativeId": "ETH-25DEC26-5000-P", "active": True},
                {"identityVersion": 1, "venueId": "deribit", "symbol": "BTC/USD:BTC-261225",
                 "displaySymbol": "BTCUSDZ2026", "base": "BTC", "quote": "USD", "settle": "BTC",
                 "marketType": "future", "assetClass": "crypto", "contractOrientation": "inverse",
                 "calendarId": "24_7", "adjustmentEligible": False, "nativeId": "BTC-25DEC26", "active": True},
                {"identityVersion": 1, "venueId": "deribit", "symbol": "BTC/USD:BTC",
                 "displaySymbol": "BTCUSD.P", "base": "BTC", "quote": "USD", "settle": "BTC",
                 "marketType": "swap", "assetClass": "crypto", "contractOrientation": "inverse",
                 "calendarId": "24_7", "adjustmentEligible": False, "nativeId": "BTC-PERPETUAL", "active": True},
            ])
            # Seed Kraken: 2 spot pairs, ZERO perpetuals!
            market.identity.upsert_contracts("kraken", [
                {"identityVersion": 1, "venueId": "kraken", "symbol": "BTC/USD", "displaySymbol": "BTCUSD",
                 "base": "BTC", "quote": "USD", "settle": None, "marketType": "spot", "assetClass": "crypto",
                 "contractOrientation": "none", "calendarId": "24_7", "adjustmentEligible": False,
                 "nativeId": "XXBTZUSD", "active": True},
                {"identityVersion": 1, "venueId": "kraken", "symbol": "ETH/USD", "displaySymbol": "ETHUSD",
                 "base": "ETH", "quote": "USD", "settle": None, "marketType": "spot", "assetClass": "crypto",
                 "contractOrientation": "none", "calendarId": "24_7", "adjustmentEligible": False,
                 "nativeId": "XETHZUSD", "active": True},
            ])

            lists = await market.panel.call({"op": "get_lists"}, "ws-lists")

            # 1. Empty equity markets (US/HK with 0 instruments) are filtered out; CN (and seeded FX) remain.
            eq_ids = [m["id"] for m in lists["equityMarkets"]]
            assert "CN" in eq_ids
            assert "US" not in eq_ids
            assert "HK" not in eq_ids
            assert all(m["count"] > 0 for m in lists["equityMarkets"])

            # 2. Deribit Spot MUST NOT appear (0 spot, options/futures excluded!); Deribit Swap has count 1.
            #    Kraken Spot has count 2; Kraken Perpetual (0) MUST NOT appear!
            crypto_by_id = {m["id"]: m["count"] for m in lists["cryptoMarkets"]}
            assert "crypto:deribit:spot" not in crypto_by_id
            assert crypto_by_id.get("crypto:deribit:swap") == 1
            assert crypto_by_id.get("crypto:kraken:spot") == 2
            assert "crypto:kraken:swap" not in crypto_by_id
            assert all(m["count"] > 0 for m in lists["markets"])

            # 3. Empty index (000905.SH with 0 members) is filtered out; 000300.SH has clean English name.
            idx_by_sym = {i["symbol"]: i for i in lists["indices"]}
            assert "000905.SH" not in idx_by_sym
            assert "000300.SH" in idx_by_sym
            assert idx_by_sym["000300.SH"]["count"] == 2
            assert idx_by_sym["000300.SH"]["name"] == "CSI 300"

            # 4. CN capabilities: Download history NEVER includes Tencent trades or unsupported 1m bars;
            #    Live recording includes Tencent trades and NEVER order_book!
            cn_caps = lists["capabilities"]["cn"]
            cn_dl_ids = [k["id"] for k in cn_caps["downloadKinds"]]
            assert "bars:1d" in cn_dl_ids
            assert "bars:1h" in cn_dl_ids
            assert "bars:5m" in cn_dl_ids
            assert "bars:1m" not in cn_dl_ids
            assert "trades" not in cn_dl_ids
            assert "actions" in cn_dl_ids
            assert "dragon_tiger" in cn_dl_ids
            assert "margin" in cn_dl_ids
            cn_rec_ids = [r["id"] for r in cn_caps["recordKinds"]]
            assert cn_rec_ids == ["trades"]
            assert cn_caps["recordKinds"][0]["sourceId"] == "tencent"

            # 5. Kraken Spot capabilities: no funding_rate / open_interest; live recording has trades + order_book.
            kraken_spot_caps = lists["capabilities"]["crypto:kraken:spot"]
            ks_dl_ids = [k["id"] for k in kraken_spot_caps["downloadKinds"]]
            assert "bars:1d" in ks_dl_ids
            assert "funding_rate" not in ks_dl_ids
            assert "open_interest" not in ks_dl_ids
            ks_rec_ids = {r["id"] for r in kraken_spot_caps["recordKinds"]}
            assert ks_rec_ids == {"trades", "order_book"}

            # 6. Metadata hygiene: no personal GitHub handle in SP500 source name/note, clean venue display names.
            assert "fja05680" not in Sp500History.descriptor["name"]
            assert "fja05680" not in SP500_NOTE
            assert "survivorship" in SP500_NOTE
            for code, expected in (
                ("okx", "OKX"),
                ("htx", "HTX"),
                ("kucoin", "KuCoin"),
                ("mexc", "MEXC"),
                ("cryptocom", "Crypto.com"),
                ("coinbase", "Coinbase"),
                ("bybit", "Bybit"),
                ("binance", "Binance"),
                ("bitget", "Bitget"),
                ("kraken", "Kraken"),
                ("deribit", "Deribit"),
                ("COIN", "Crypto"),
            ):
                assert place_name(code) == expected
        finally:
            await market.close()

    _run(scenario())

# ── Platform autoUpdate setting & pause check ───────────────────────────────

def test_auto_update_reads_platform_setting_and_pauses(tmp_path: Path):
    async def main():
        calls: list[tuple[str, str]] = []

        class FakePlatform:
            def __init__(self, val: bool):
                self.val = val

            async def setting(self, key: str, *, workspace: str):
                calls.append((key, workspace))
                return self.val

        class FakeCtx:
            def __init__(self, val: bool):
                self.platform = FakePlatform(val)

        ctx = FakeCtx(False)
        market = Market(ctx, tmp_path / "m", sources=[])
        try:
            assert await market.auto_update_enabled() is False
            assert calls[-1] == ("autoUpdate", "global")
            panel_ans = await market.panel.call({"op": "auto_update"})
            assert panel_ans == {"autoUpdate": False}
            assert await market.auto_update_once() == 0

            ctx.platform.val = True
            assert await market.auto_update_enabled() is True
            assert await market.panel.call({"op": "auto_update"}) == {"autoUpdate": True}
        finally:
            await market.close()

    _run(main())
