"""Comprehensive tests for Block 1B: ExtensionSource fixes, research validation, SourceAdmin probes,
and the complete three-tier ``derived_value`` (instrument / asset / global) pipeline."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.parquet as pq
import pytest
from talyx_sdk.process import Codec

from modules.market.backend import bars, derived, library, live_aux
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, MarketError, now_ns, ns_of_date
from modules.market.backend.models import (
    SourceHistoryInput,
    SourceLiveParams,
    SourceQuotesInput,
    SourceQuotesOutput,
    SourceResearchInput,
    SourceResearchOutput,
)
from modules.market.backend.sources import base as source_base
from modules.market.backend.sources import official
from modules.market.backend.sources.extension import ExtensionSource
from modules.market.backend.store import SeriesKey
from vocabulary.instruments import (
    MarketInstrument,
    derived_value_instrument,
    derived_value_series,
    market_data_series,
)

HISTORY_INPUT_CODEC = Codec(SourceHistoryInput)
QUOTES_INPUT_CODEC = Codec(SourceQuotesInput)
QUOTES_OUTPUT_CODEC = Codec(SourceQuotesOutput)
RESEARCH_INPUT_CODEC = Codec(SourceResearchInput)
RESEARCH_OUTPUT_CODEC = Codec(SourceResearchOutput)
LIVE_PARAMS_CODEC = Codec(SourceLiveParams)


class _AsyncQueueSub:
    """Controllable async subscription double for live extension stream tests."""

    def __init__(self, initial: list[Any] | None = None):
        self.queue: asyncio.Queue[Any] = asyncio.Queue()
        self.closed = False
        for item in initial or ():
            self.queue.put_nowait(item)

    def push(self, item: Any) -> None:
        self.queue.put_nowait(item)

    def finish(self) -> None:
        self.queue.put_nowait(None)

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        while True:
            item = await self.queue.get()
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    async def close(self) -> None:
        self.closed = True


class _FakePlatform:
    def __init__(self):
        self._secrets: dict[str, str] = {}

    async def secret(self, key: str) -> str | None:
        return self._secrets.get(key)

    async def set_secret(self, key: str, value: str | None) -> None:
        if value is None:
            self._secrets.pop(key, None)
        else:
            self._secrets[key] = value

    async def secret_configured(self, key: str) -> bool:
        return key in self._secrets


class _FakeCtx:
    def __init__(self, *, call_handler=None, subscribe_handler=None):
        self.platform = _FakePlatform()
        self.calls: list[tuple[str, str, str, str, dict]] = []
        self.subscribes: list[tuple[str, str, str, str, dict]] = []
        self._call_handler = call_handler
        self._subscribe_handler = subscribe_handler

    async def call_extension(self, point: str, module_id: str, impl_id: str, method: str, value: dict):
        self.calls.append((point, module_id, impl_id, method, value))
        if method == "history":
            HISTORY_INPUT_CODEC.check(value)
        elif method == "quotes":
            QUOTES_INPUT_CODEC.check(value)
        elif method == "research":
            RESEARCH_INPUT_CODEC.check(value)
        if self._call_handler is None:
            raise AssertionError(f"Unexpected call_extension: {module_id}:{impl_id}.{method}")
        result = await self._call_handler(module_id, impl_id, method, value)
        if method == "quotes":
            QUOTES_OUTPUT_CODEC.check(result)
        elif method == "research":
            RESEARCH_OUTPUT_CODEC.check(result)
        return result

    async def subscribe_extension(self, point: str, module_id: str, impl_id: str, method: str, params: dict):
        self.subscribes.append((point, module_id, impl_id, method, params))
        LIVE_PARAMS_CODEC.check(params)
        if self._subscribe_handler is None:
            raise AssertionError(f"Unexpected subscribe_extension: {module_id}:{impl_id}.{method}")
        return await self._subscribe_handler(module_id, impl_id, method, params)


def _crypto_contract(venue: str, symbol: str, base: str, quote: str = "USDT", market_type: str = "swap") -> dict:
    settle = quote if market_type == "swap" else None
    orientation = "linear" if market_type == "swap" else "none"
    return {
        "venueId": venue,
        "symbol": symbol,
        "displaySymbol": symbol,
        "marketType": market_type,
        "assetClass": "crypto",
        "base": base,
        "quote": quote,
        "settle": settle,
        "contractOrientation": orientation,
        "calendarId": "24_7",
        "adjustmentEligible": False,
        "nativeId": symbol.split(":", 1)[0].replace("/", ""),
    }


def _register_ext(
    market: Market,
    source_id: str,
    *,
    name: str,
    supports: list[str],
    kinds: list[str],
    asset_classes: list[str],
    module_id: str = "ext_mod",
) -> ExtensionSource:
    item = {
        "moduleId": module_id,
        "id": source_id,
        "descriptor": {
            "name": name,
            "sourceIds": [source_id],
            "kinds": kinds,
            "assetClasses": asset_classes,
            "credentials": "none",
            "paid": False,
            "supports": supports,
            "localGateway": False,
            "settings": [],
            "withKey": None,
        },
    }
    ext = ExtensionSource(market, item)
    market.registry.add(ext)
    return ext


# ── 1. Vocabulary, regex, and asset normalization ─────────────────────────────


def test_vocabulary_derived_identifiers_and_series_signature():
    inst = MarketInstrument(
        identityVersion=1,
        venueId="binance",
        symbol="BTC/USDT:USDT",
        displaySymbol="BTC/USDT:USDT",
        marketType="swap",
        assetClass="crypto",
        base="BTC",
        quote="USDT",
        settle="USDT",
        contractOrientation="linear",
        calendarId="24_7",
        adjustmentEligible=False,
    )
    s_tf = derived_value_series(inst, "onchain_ext", "mvrv_z-1", timeframe="1d")
    assert s_tf.capability == "derived_value"
    assert s_tf.provider == "onchain_ext"
    assert s_tf.key == "mvrv_z-1"
    assert s_tf.timeframe == "1d"
    assert s_tf.seriesId.startswith("vs1_")

    s_none = derived_value_series(inst, "onchain_ext", "mvrv_z-1")
    assert s_none.timeframe is None
    assert s_none.seriesId != s_tf.seriesId

    s_via_factory = market_data_series(inst, "derived_value", timeframe="1d", provider="onchain_ext", key="mvrv_z-1")
    assert s_via_factory.seriesId == s_tf.seriesId

    g_inst = derived_value_instrument("macro_feed", "us_m2_yoy")
    assert g_inst.venueId == "macro_feed"
    assert g_inst.displaySymbol == "us_m2_yoy"
    assert g_inst.symbol == "US_M2_YOY"
    assert g_inst.assetClass == "unknown"
    assert g_inst.marketType == "unknown"
    assert g_inst.calendarId == "24_7"
    assert derived.is_any_global_instrument(g_inst.wire_dict())
    assert g_inst.instrumentId == derived_value_instrument("macro_feed", "us_m2_yoy").instrumentId

    for bad in ("", "BadUpper", "0startsdigit", "has:colon", "has/slash", "has.dot", "a" * 65):
        with pytest.raises(ValueError):
            derived_value_series(inst, bad, "ok_key")
        with pytest.raises(ValueError):
            derived_value_series(inst, "ok_prov", bad)
        with pytest.raises(ValueError):
            derived_value_instrument(bad, "ok_key")


def test_asset_normalization_prefixes_aliases_and_strict_exclusions():
    btc_perp = MarketInstrument(**_crypto_contract("binance", "BTC/USDT:USDT", "BTC")).wire_dict()
    pepe_1k = MarketInstrument(**_crypto_contract("binance", "1000PEPE/USDT:USDT", "1000PEPE")).wire_dict()
    sats_10k = MarketInstrument(**_crypto_contract("okx", "10000SATS/USDT:USDT", "10000SATS")).wire_dict()
    mog_1m = MarketInstrument(**_crypto_contract("bybit", "1000000MOG/USDT:USDT", "1000000MOG")).wire_dict()
    baby_1m = MarketInstrument(**_crypto_contract("binance", "1MBABYDOGE/USDT:USDT", "1MBABYDOGE")).wire_dict()
    xbt_spot = MarketInstrument(**_crypto_contract("kraken", "XBT/USD", "XBT", "USD", "spot")).wire_dict()
    us_btc_equity = MarketInstrument(
        instrumentId="vi2_" + "a" * 32,
        identityVersion=2,
        venueId="US",
        symbol="BTC",
        displaySymbol="BTC",
        marketType="spot",
        assetClass="equity",
        contractOrientation="none",
        calendarId="XNYS",
        adjustmentEligible=True,
    ).wire_dict()
    fx_eurusd = MarketInstrument(
        instrumentId="vi2_" + "b" * 32,
        identityVersion=2,
        venueId="FX",
        symbol="EURUSD=X",
        displaySymbol="EUR/USD",
        marketType="spot",
        assetClass="fx",
        base="EUR",
        quote="USD",
        contractOrientation="none",
        calendarId="FX_24_5",
        adjustmentEligible=False,
    ).wire_dict()

    assert derived.normalize_asset_code(btc_perp) == ("crypto", "BTC")
    assert derived.normalize_asset_code(pepe_1k) == ("crypto", "PEPE")
    assert derived.normalize_asset_code(sats_10k) == ("crypto", "SATS")
    assert derived.normalize_asset_code(mog_1m) == ("crypto", "MOG")
    assert derived.normalize_asset_code(baby_1m) == ("crypto", "BABYDOGE")
    # Fallback to raw base when assets explicitly lists the unstripped contract base
    assert derived.normalize_asset_code(pepe_1k, assets=["1000PEPE"]) == ("crypto", "1000PEPE")
    # Source baseAliases override
    assert derived.normalize_asset_code(xbt_spot, assets=["BTC"], base_aliases={"XBT": "BTC"}) == ("crypto", "BTC")
    # Strict exclusions: US equity ticker "BTC" and FX pair NEVER match crypto asset binding
    assert derived.normalize_asset_code(us_btc_equity) is None
    assert derived.normalize_asset_code(fx_eurusd) is None
    assert derived.normalize_asset_code(fx_eurusd, asset_classes=["fx"]) is None


# ── 2. SeriesStore layout, strict validation, and zero legacy migration ───────


def test_series_store_two_layer_layout_validation_and_legacy_preservation(tmp_path: Path):
    async def scenario():
        market = Market(None, tmp_path)
        await market.start(load_catalogs=False)
        try:
            t0 = ns_of_date("2025-01-01")
            t1 = t0 + DAY_NS
            cols = {
                "time": np.asarray([t0, t1], dtype=np.int64),
                "value": np.asarray([1.25, 2.5], dtype=np.float64),
            }
            k_inst = SeriesKey("vi1_inst_demo", "derived_value", "last", "all", "1d", provider="glass_ext", key="nupl")
            k_asset = SeriesKey("asset__crypto__BTC", "derived_value", "last", "all", "1d", provider="glass_ext", key="mvrv_z")
            k_glob = SeriesKey("global__glass_ext", "derived_value", "last", "all", None, provider="glass_ext", key="fear_greed")

            for key in (k_inst, k_asset, k_glob):
                market.store.write(key, cols, fetched=[(t0, t1 + DAY_NS)], source="glass_ext", revision=1)
                folder = market.store.directory(key)
                rel = folder.relative_to(market.store.root)
                assert len(rel.parts) == 2
                assert all(":" not in part for part in rel.parts)
                assert (folder / "pointer.json").exists()

            assert k_inst.name == "derived_value.1d.p-glass_ext.k-nupl"
            assert k_asset.name == "derived_value.1d.p-glass_ext.k-mvrv_z"
            assert k_glob.name == "derived_value.none.p-glass_ext.k-fear_greed"

            # Round-trip through SeriesStore.keys()
            discovered = set(market.store.keys())
            assert {k_inst, k_asset, k_glob} <= discovered

            # Legacy non-derived directory names remain 100% unchanged
            legacy_ohlcv = SeriesKey("vi1_legacy", "ohlcv", "last", "continuous", "1d")
            legacy_funding = SeriesKey("vi1_legacy", "funding_rate", "last", "continuous", "8h")
            assert legacy_ohlcv.name == "ohlcv.last.continuous.1d"
            assert legacy_funding.name == "funding_rate.last.continuous.8h"
            assert SeriesKey.parse("vi1_legacy", "ohlcv.last.continuous.1d") == legacy_ohlcv
            assert SeriesKey.parse("vi1_legacy", "funding_rate.last.continuous.8h") == legacy_funding

            # Strict derived_value validation: reject NaN, Inf, non-increasing time, negative time
            bad_cases = [
                {"time": np.asarray([t0, t1], dtype=np.int64), "value": np.asarray([1.0, np.nan], dtype=np.float64)},
                {"time": np.asarray([t0, t1], dtype=np.int64), "value": np.asarray([1.0, np.inf], dtype=np.float64)},
                {"time": np.asarray([t1, t1], dtype=np.int64), "value": np.asarray([1.0, 2.0], dtype=np.float64)},
                {"time": np.asarray([t1, t0], dtype=np.int64), "value": np.asarray([1.0, 2.0], dtype=np.float64)},
                {"time": np.asarray([-10, t0], dtype=np.int64), "value": np.asarray([1.0, 2.0], dtype=np.float64)},
            ]
            for bad in bad_cases:
                with pytest.raises(MarketError):
                    market.store.write(k_asset, bad, fetched=[(t0, t1 + DAY_NS)], source="glass_ext")
        finally:
            await market.close()

    asyncio.run(scenario())


# ── 3. ExtensionSource history/quotes/research/live wire conformance ──────────


def test_extension_history_dispatch_by_kind_and_live_wire_events(tmp_path: Path):
    t0 = ns_of_date("2025-02-01")
    t1 = t0 + 1_000_000_000

    async def handle_call(_mod, _impl, method, value):
        if method == "history":
            kind = value["kind"]
            if kind == "trades":
                return {
                    "columns": {
                        "time": [str(t0), str(t1)],
                        "price": ["100.5", "100.75"],
                        "size": ["2.0", "3.5"],
                        "side": ["buy", "sell"],
                        "trade_id": ["tr-1", "tr-2"],
                    },
                    "next": None,
                    "emptyReason": None,
                    "none": [],
                }
            if kind == "quotes":
                return {
                    "columns": {
                        "time": [str(t0)],
                        "bid": ["1.0801"],
                        "ask": ["1.0803"],
                        "flags": [6],
                    },
                    "next": None,
                    "emptyReason": None,
                    "none": [],
                }
            if kind == "derived_value":
                return {
                    "columns": {"time": [str(t0), str(t1)], "value": ["42.5", "43.0"]},
                    "next": None,
                    "emptyReason": None,
                    "none": [],
                }
            return {"columns": {}, "next": None, "emptyReason": "source_has_none", "none": []}
        raise AssertionError(method)

    async def scenario():
        ctx = _FakeCtx(call_handler=handle_call)
        market = Market(ctx, tmp_path)
        await market.start(load_catalogs=False)
        try:
            ext = _register_ext(
                market,
                "multi_ext",
                name="Multi Ext",
                supports=["history", "live"],
                kinds=["trades", "quotes", "derived_value"],
                asset_classes=["crypto"],
            )
            iid = market.identity.upsert_contracts("binance", [_crypto_contract("binance", "BTC/USDT:USDT", "BTC")])[0]
            rec = market.identity.record(iid)
            target = source_base.Target(rec, [], key="my_metric")

            # trades non-float columns preserved cleanly (side int8, trade_id object)
            tr_hist = await ext.history("multi_ext", target, "trades", None, "last", t0, t1 + DAY_NS)
            assert tr_hist.columns["side"].dtype == np.int8
            assert tr_hist.columns["side"].tolist() == [1, -1]
            assert tr_hist.columns["trade_id"].tolist() == ["tr-1", "tr-2"]

            # quotes flags preserved as int32
            q_hist = await ext.history("multi_ext", target, "quotes", None, "last", t0, t1 + DAY_NS)
            assert q_hist.columns["flags"].dtype == np.int32
            assert q_hist.columns["flags"].tolist() == [6]

            # derived_value columns parsed as (int64, float64)
            d_hist = await ext.history("multi_ext", target, "derived_value", "1d", "last", t0, t1 + DAY_NS)
            assert set(d_hist.columns) == {"time", "value"}
            assert d_hist.columns["value"].tolist() == [42.5, 43.0]

            # Empty wire payload returns kind-appropriate empty columns
            empty_hist = await ext.history("multi_ext", target, "order_book", None, "last", t0, t1 + DAY_NS)
            assert set(empty_hist.columns) == {"time", "levels"}
            assert bars.length(empty_hist.columns) == 0

            # Wire live event conversions: trade & book -> internal trades & observation
            trade_ev = official.from_wire_event({
                "type": "trade",
                "time": str(t0),
                "price": "100.5",
                "size": "1.25",
                "side": "buy",
                "id": "t-1",
            })
            assert trade_ev == {
                "type": "trades",
                "rows": [{"time": str(t0), "price": "100.5", "amount": "1.25", "side": "buy", "id": "t-1"}],
            }
            book_ev = official.from_wire_event({
                "type": "book",
                "time": str(t0),
                "bids": [["100.0", "5.0"]],
                "asks": [["100.1", "4.0"]],
            })
            assert book_ev == {
                "type": "observation",
                "row": {"time": str(t0), "bids": [["100.0", "5.0"]], "asks": [["100.1", "4.0"]]},
            }

            # SourceLiveParams codec accepts funding_rate, open_interest, derived_value
            for kind in ("funding_rate", "open_interest", "derived_value", "trades", "order_book"):
                LIVE_PARAMS_CODEC.check({
                    "sourceId": "multi_ext",
                    "target": target.wire(),
                    "kind": kind,
                    "timeframe": "1d" if kind == "derived_value" else None,
                    "priceBasis": "last",
                })
        finally:
            await market.close()

    asyncio.run(scenario())


def test_extension_quotes_research_validation_and_source_admin(tmp_path: Path):
    now = now_ns()
    t0 = now - 3 * DAY_NS
    t1 = now - 2 * DAY_NS
    recorded_targets: dict[str, list[dict]] = {"history": [], "quotes": [], "research": []}
    bad_research_mode = {"mode": None}

    async def handle_call(_mod, _impl, method, value):
        if method == "describe":
            return source_base.coverage(
                [
                    source_base.row({"markets": ["CN"], "assetClasses": ["equity"]}, "quotes", live="none"),
                    source_base.row({"markets": ["CN"], "assetClasses": ["equity"]}, "classification", live="none"),
                    source_base.row({"markets": ["CN"]}, "members", live="none"),
                    source_base.row(
                        {"markets": ["CN"], "assetClasses": ["equity"]},
                        "derived_value",
                        [("1d", "P30D", 100)],
                        live="none",
                        metrics=[
                            {
                                "key": "cn_alpha",
                                "label": "CN Alpha Score",
                                "unit": "score",
                                "binding": "instrument",
                                "defaultStyle": "line",
                                "periods": ["1d"],
                                "live": "none",
                            }
                        ],
                    ),
                ],
                concurrency=2,
                rpm=60,
            )
        if method == "quotes":
            recorded_targets["quotes"].extend(value["targets"])
            return {
                "items": [
                    {
                        "instrumentId": tgt["instrument"]["instrumentId"],
                        "quote": {
                            "price": "1500.0",
                            "last": "1500.0",
                            "bid": "1499.5",
                            "ask": "1500.5",
                            "mark": None,
                            "index": None,
                            "change": "12.0",
                            "changePercent": "0.8",
                            "changeBasis": "previous_session_close",
                            "asOf": str(now),
                            "fieldAsOf": {"price": str(now)},
                            "delayed": False,
                        },
                        "problem": None,
                    }
                    for tgt in value["targets"]
                ]
            }
        if method == "research":
            recorded_targets["research"].append(value)
            mode = bad_research_mode["mode"]
            if mode == "missing_knownAt":
                return {"rows": [{"scheme": "csrc", "level": "industry", "code": "C39", "name": "Tech"}]}
            if mode == "bad_knownAt":
                return {"rows": [{"scheme": "csrc", "level": "industry", "code": "C39", "name": "Tech", "knownAt": "2025-01-01"}]}
            if mode == "extra_column":
                return {
                    "rows": [
                        {
                            "scheme": "csrc",
                            "level": "industry",
                            "code": "C39",
                            "name": "Tech",
                            "knownAt": str(t0),
                            "injected": "nope",
                        }
                    ]
                }
            if value["kind"] == "members":
                return {"rows": [{"code": "600519.SH", "from": str(t0), "until": None, "knownAt": str(t0)}]}
            return {
                "rows": [
                    {
                        "scheme": "csrc",
                        "level": "industry",
                        "code": "C39",
                        "name": "Electronics",
                        "knownAt": str(t0),
                    }
                ]
            }
        if method == "history":
            recorded_targets["history"].append(value)
            assert value["kind"] == "derived_value"
            assert value["target"].get("key") == "cn_alpha"
            return {
                "columns": {"time": [str(t0), str(t1)], "value": ["1.5", "2.0"]},
                "next": None,
                "emptyReason": None,
                "none": [],
            }
        raise AssertionError(method)

    async def scenario():
        ctx = _FakeCtx(call_handler=handle_call)
        market = Market(ctx, tmp_path)
        await market.start(load_catalogs=False)
        try:
            # Disable built-in CN sources so our third-party source ranks first for CN quotes & classification
            for sid in list(market.registry.entries):
                market.registry.set_enabled(sid, False)

            _register_ext(
                market,
                "cn_ext",
                name="CN Ext",
                supports=["history", "quotes", "research"],
                kinds=["quotes", "classification", "members", "derived_value"],
                asset_classes=["equity"],
            )
            await market.registry.refresh("cn_ext")

            # SourceAdmin probe & full conformance test pass cleanly
            probe_res = await market.admin.probe("cn_ext")
            assert probe_res["unreachable"] is None
            assert probe_res["failed"] == []
            assert probe_res["passed"] == 1

            test_res = await market.admin.test("cn_ext")
            assert test_res["unreachable"] is None
            assert test_res["failed"] == []
            assert test_res["passed"] >= 8

            # Verify Target.key populated on derived_value, quotes probed, and research used CN (never US:AAPL)
            assert any(call["target"]["key"] == "cn_alpha" for call in recorded_targets["history"])
            assert len(recorded_targets["quotes"]) >= 1
            assert recorded_targets["quotes"][0]["instrument"]["venueId"] == "CN"
            assert len(recorded_targets["research"]) >= 1
            assert all(call["target"]["instrument"]["venueId"] == "CN" for call in recorded_targets["research"])
            assert all(call["target"]["instrument"]["symbol"] != "AAPL" for call in recorded_targets["research"])

            # End-to-end quotes & research reads through Market services
            cn_id = market.identity.upsert_listings(
                "CN", [{"code": "600519.SH", "name": "Moutai", "assetClass": "equity"}], source="cn_ext"
            )[0]
            cn_rec = market.identity.record(cn_id)

            q_out = await market.quotes.current({"instruments": [cn_rec]})
            assert q_out["items"][0]["quote"]["price"] == "1500.0"

            r_out = await market.research.read({"kind": "classification", "instruments": [cn_rec]})
            assert r_out["columns"]["code"] == ["C39"]
            assert r_out["columns"]["name"] == ["Electronics"]

            # Strict research validation rejects missing knownAt, bad knownAt, and unexpected columns
            for bad_mode in ("missing_knownAt", "bad_knownAt", "extra_column"):
                bad_research_mode["mode"] = bad_mode
                with pytest.raises(MarketError) as exc_info:
                    await market.research.ensure(cn_rec, "classification", refresh=True)
                assert exc_info.value.code == "source_unavailable"
            bad_research_mode["mode"] = None
        finally:
            await market.close()

    asyncio.run(scenario())


# ── 4. Full three-tier derived_value pipeline ─────────────────────────────────


def test_derived_value_three_tiers_shared_storage_single_upstream_and_catalog(tmp_path: Path):
    now = now_ns()
    day0 = (now // DAY_NS - 5) * DAY_NS
    day1 = day0 + DAY_NS
    day2 = day1 + DAY_NS
    day3 = day2 + DAY_NS

    history_calls: list[dict] = []
    live_subs: list[tuple[dict, _AsyncQueueSub]] = []

    async def handle_call(_mod, _impl, method, value):
        if method == "describe":
            return source_base.coverage(
                [
                    source_base.row(
                        {"venues": ["binance"], "assetClasses": ["crypto"]},
                        "derived_value",
                        [("1h", "P30D", 200)],
                        live="realtime",
                        metrics=[
                            {
                                "key": "venue_oi_delta",
                                "label": "Venue OI Delta",
                                "unit": "USD",
                                "binding": "instrument",
                                "defaultStyle": "histogram",
                                "periods": ["1h"],
                                "live": "realtime",
                            }
                        ],
                    ),
                    source_base.row(
                        {"assetClasses": ["crypto"]},
                        "derived_value",
                        [("1d", "P365D", 365)],
                        live="realtime",
                        metrics=[
                            {
                                "key": "mvrv_z",
                                "label": "MVRV Z-Score",
                                "unit": "z-score",
                                "binding": "asset",
                                "assetClasses": ["crypto"],
                                "assets": ["BTC", "PEPE"],
                                "defaultStyle": "line",
                                "periods": ["1d"],
                                "live": "realtime",
                                "description": "On-chain valuation ratio",
                            },
                            {
                                "key": "realized_cap",
                                "label": "Realized Cap",
                                "unit": "USD",
                                "binding": "asset",
                                "assetClasses": ["crypto"],
                                "assets": ["BTC"],
                                "defaultStyle": "area",
                                "periods": ["1d"],
                                "live": "none",
                            },
                        ],
                    ),
                    source_base.row(
                        {},
                        "derived_value",
                        [("1mo", "2020-01-01", 200)],
                        live="none",
                        metrics=[
                            {
                                "key": "macro_liq",
                                "label": "Global Liquidity Index",
                                "unit": "index",
                                "binding": "global",
                                "defaultStyle": "line",
                                "periods": ["1mo"],
                                "live": "none",
                            }
                        ],
                    ),
                ],
                concurrency=4,
                rpm=120,
            )
        if method == "history":
            history_calls.append(value)
            mkey = value["target"].get("key")
            if mkey == "macro_liq":
                m0 = ns_of_date("2025-01-01")
                m1 = ns_of_date("2025-02-01")
                return {
                    "columns": {"time": [str(m0), str(m1)], "value": ["101.2", "102.8"]},
                    "next": None,
                    "emptyReason": None,
                    "none": [],
                }
            if mkey == "realized_cap":
                return {
                    "columns": {"time": [str(day0), str(day1)], "value": ["500000000000", "505000000000"]},
                    "next": None,
                    "emptyReason": None,
                    "none": [],
                }
            if mkey == "mvrv_z":
                base_val = "2.1" if value["target"].get("sourceKey") == "BTC" else "0.85"
                next_val = "2.4" if value["target"].get("sourceKey") == "BTC" else "0.95"
                return {
                    "columns": {"time": [str(day0), str(day1)], "value": [base_val, next_val]},
                    "next": None,
                    "emptyReason": None,
                    "none": [],
                }
            if mkey == "venue_oi_delta":
                return {
                    "columns": {"time": [str(day0), str(day0 + 3600 * 10**9)], "value": ["1500000", "-400000"]},
                    "next": None,
                    "emptyReason": None,
                    "none": [],
                }
            raise AssertionError(f"Unexpected metric key {mkey}")
        raise AssertionError(method)

    async def handle_subscribe(_mod, _impl, _method, params):
        sub = _AsyncQueueSub([{"type": "status", "state": "subscribed", "problem": None}])
        live_subs.append((params, sub))
        return sub

    async def scenario():
        ctx = _FakeCtx(call_handler=handle_call, subscribe_handler=handle_subscribe)
        market = Market(ctx, tmp_path)
        await market.start(load_catalogs=False)
        try:
            _register_ext(
                market,
                "onchain_ext",
                name="Onchain Ext",
                supports=["history", "live"],
                kinds=["derived_value"],
                asset_classes=["crypto", "derived"],
            )
            await market.registry.refresh("onchain_ext")

            # Seed real instruments: Binance BTC perp, OKX BTC spot, Binance 1000PEPE perp, US equity BTC, FX EUR/USD
            bn_btc_id = market.identity.upsert_contracts(
                "binance", [_crypto_contract("binance", "BTC/USDT:USDT", "BTC", "USDT", "swap")]
            )[0]
            okx_btc_id = market.identity.upsert_contracts(
                "okx", [_crypto_contract("okx", "BTC/USDT", "BTC", "USDT", "spot")]
            )[0]
            bn_pepe_id = market.identity.upsert_contracts(
                "binance", [_crypto_contract("binance", "1000PEPE/USDT:USDT", "1000PEPE", "USDT", "swap")]
            )[0]
            us_btc_id = market.identity.upsert_listings(
                "US", [{"code": "BTC", "name": "Grayscale BTC Mini Trust", "assetClass": "equity"}], source="test"
            )[0]
            fx_eur_id = market.identity.upsert_listings(
                "FX", [{"code": "EURUSD=X", "name": "EUR/USD", "assetClass": "fx"}], source="test"
            )[0]

            bn_btc = market.identity.record(bn_btc_id)
            okx_btc = market.identity.record(okx_btc_id)
            bn_pepe = market.identity.record(bn_pepe_id)
            us_btc = market.identity.record(us_btc_id)
            fx_eur = market.identity.record(fx_eur_id)

            # Fail fast if Binance or OKX ever gets called for derived_value!
            def _forbid(*_args, **_kwargs):
                raise AssertionError("Exchange source must NEVER be called for derived_value")

            market.registry.entry("binance").source.history = _forbid
            market.registry.entry("binance").source.live = _forbid
            market.registry.entry("okx").source.history = _forbid
            market.registry.entry("okx").source.live = _forbid

            # 1. read_derived_catalog discovery
            cat_bn = await market.public.derived_catalog({"instrumentId": bn_btc_id})
            bn_ids = [item["id"] for item in cat_bn["items"]]
            assert bn_ids == [
                "onchain_ext:venue_oi_delta",
                "onchain_ext:mvrv_z",
                "onchain_ext:realized_cap",
                "onchain_ext:macro_liq",
            ]
            mvrv_item = next(i for i in cat_bn["items"] if i["key"] == "mvrv_z")
            assert mvrv_item["binding"] == "asset"
            assert mvrv_item["assetCode"] == "BTC"
            assert mvrv_item["storageInstrumentId"] == "asset__crypto__BTC"
            assert mvrv_item["defaultStyle"] == "line"
            assert mvrv_item["live"] == "realtime"
            assert mvrv_item["series"]["provider"] == "onchain_ext"
            assert mvrv_item["series"]["key"] == "mvrv_z"

            # OKX BTC gets asset + global (NOT binance instrument-bound metric)
            cat_okx = await market.public.derived_catalog({"instrumentId": okx_btc_id})
            assert [item["id"] for item in cat_okx["items"]] == [
                "onchain_ext:mvrv_z",
                "onchain_ext:realized_cap",
                "onchain_ext:macro_liq",
            ]

            # US equity "BTC" and FX EUR/USD NEVER match crypto asset metrics; only global metrics appear
            cat_us = await market.public.derived_catalog({"instrumentId": us_btc_id})
            assert [item["id"] for item in cat_us["items"]] == ["onchain_ext:macro_liq"]
            cat_fx = await market.public.derived_catalog({"instrumentId": fx_eur_id})
            assert [item["id"] for item in cat_fx["items"]] == ["onchain_ext:macro_liq"]
            assert market.registry.rank(us_btc, "derived_value", "1d", provider="onchain_ext", key="mvrv_z") == []
            assert market.registry.rank(fx_eur, "derived_value", "1d", provider="onchain_ext", key="mvrv_z") == []

            # Query filter works
            cat_q = await market.public.derived_catalog({"instrumentId": bn_btc_id, "query": "liquidity"})
            assert [item["id"] for item in cat_q["items"]] == ["onchain_ext:macro_liq"]

            # 2. Shared asset-level storage across Binance & OKX + 1000PEPE normalization
            s_bn_mvrv = derived_value_series(MarketInstrument.from_wire(bn_btc), "onchain_ext", "mvrv_z", timeframe="1d")
            s_okx_mvrv = derived_value_series(MarketInstrument.from_wire(okx_btc), "onchain_ext", "mvrv_z", timeframe="1d")

            page_bn = await market.data.read({
                "instrument": bn_btc,
                "series": s_bn_mvrv.to_dict(),
                "start": str(day0),
                "end": str(day2),
            })
            assert page_bn["instrumentId"] == bn_btc_id
            assert page_bn["seriesId"] == s_bn_mvrv.seriesId
            assert page_bn["columns"]["value"] == ["2.1", "2.4"]
            assert len(history_calls) == 1
            assert history_calls[0]["target"]["key"] == "mvrv_z"
            assert history_calls[0]["target"]["sourceKey"] == "BTC"

            # Second read from OKX hits the EXACT SAME shared cache: ZERO additional history calls!
            page_okx = await market.data.read({
                "instrument": okx_btc,
                "series": s_okx_mvrv.to_dict(),
                "start": str(day0),
                "end": str(day2),
            })
            assert page_okx["instrumentId"] == okx_btc_id
            assert page_okx["seriesId"] == s_okx_mvrv.seriesId
            assert page_okx["columns"]["value"] == ["2.1", "2.4"]
            assert len(history_calls) == 1

            # Verify exact physical directory layout: ONE two-layer colon-free directory
            asset_dir = market.store.root / "asset__crypto__BTC" / "derived_value.1d.p-onchain_ext.k-mvrv_z"
            assert (asset_dir / "pointer.json").exists()
            assert not (market.store.root / bn_btc_id / "derived_value.1d.p-onchain_ext.k-mvrv_z").exists()
            assert not (market.store.root / okx_btc_id / "derived_value.1d.p-onchain_ext.k-mvrv_z").exists()

            # 1000PEPE normalizes to PEPE
            s_pepe = derived_value_series(MarketInstrument.from_wire(bn_pepe), "onchain_ext", "mvrv_z", timeframe="1d")
            page_pepe = await market.data.read({
                "instrument": bn_pepe,
                "series": s_pepe.to_dict(),
                "start": str(day0),
                "end": str(day2),
            })
            assert page_pepe["columns"]["value"] == ["0.85", "0.95"]
            assert (market.store.root / "asset__crypto__PEPE" / "derived_value.1d.p-onchain_ext.k-mvrv_z" / "pointer.json").exists()

            # 3. Shared single upstream live stream for Binance + OKX with projected subscriber headers
            stream_bn = market.sessions.open({"instrument": bn_btc, "series": s_bn_mvrv.to_dict(), "warmup": 20})
            stream_okx = market.sessions.open({"instrument": okx_btc, "series": s_okx_mvrv.to_dict(), "warmup": 20})

            ev_bn_1 = await asyncio.wait_for(anext(stream_bn), 5)
            ev_okx_1 = await asyncio.wait_for(anext(stream_okx), 5)
            assert ev_bn_1["type"] == "replace"
            assert ev_okx_1["type"] == "replace"
            assert ev_bn_1["page"]["instrumentId"] == bn_btc_id
            assert ev_bn_1["page"]["seriesId"] == s_bn_mvrv.seriesId
            assert ev_okx_1["page"]["instrumentId"] == okx_btc_id
            assert ev_okx_1["page"]["seriesId"] == s_okx_mvrv.seriesId
            # ONLY ONE upstream subscription opened!
            assert len(live_subs) == 1
            assert live_subs[0][0]["kind"] == "derived_value"
            assert live_subs[0][0]["target"]["key"] == "mvrv_z"
            assert live_subs[0][0]["target"]["sourceKey"] == "BTC"

            # Wait for opening WindowFill to finish so both subscribers have drained any post-fill replace
            shared_session = next(s for s in market.sessions.sessions.values() if getattr(s, "capability", None) == "derived_value")
            await asyncio.wait_for(shared_session.window.done.wait(), 5)

            # Drain status / post-fill replace until live, then emit a tick update and a closed observation append
            async def _next_of(stream, wanted_type: str):
                for _ in range(10):
                    item = await asyncio.wait_for(anext(stream), 5)
                    if item["type"] == wanted_type:
                        return item
                raise AssertionError(f"Did not receive {wanted_type}")

            sub_q = live_subs[0][1]
            sub_q.push({"type": "observation", "row": {"time": str(day2), "value": "2.65"}})

            upd_bn = await _next_of(stream_bn, "update")
            upd_okx = await _next_of(stream_okx, "update")
            assert upd_bn["row"]["value"] == "2.65"
            assert upd_okx["row"]["value"] == "2.65"

            # Emit closed observation -> persisted & appended to both subscribers
            sub_q.push({"type": "observation", "row": {"time": str(day3), "value": "2.75"}, "closed": True})
            app_bn = await _next_of(stream_bn, "append")
            app_okx = await _next_of(stream_okx, "append")
            assert app_bn["columns"] == {"time": [str(day3)], "value": ["2.75"]}
            assert app_okx["columns"] == {"time": [str(day3)], "value": ["2.75"]}

            await stream_bn.aclose()
            await stream_okx.aclose()

            # 4. live == "none" enters stable history_only state without calling entry.source.live()
            subs_before = len(live_subs)
            s_static = derived_value_series(
                MarketInstrument.from_wire(bn_btc), "onchain_ext", "realized_cap", timeframe="1d"
            )
            stream_static = market.sessions.open({"instrument": bn_btc, "series": s_static.to_dict(), "warmup": 20})
            first_ev = await asyncio.wait_for(anext(stream_static), 5)
            second_ev = await asyncio.wait_for(anext(stream_static), 5)
            assert first_ev["type"] == "replace"
            assert second_ev == {"type": "status", "state": "history_only", "problem": None, "since": second_ev["since"]}
            assert len(live_subs) == subs_before  # NEVER called subscribe_extension!
            await stream_static.aclose()

            # 5. Global derived_value: no symbols needed in read_data, zero identity.sqlite pollution, 1mo poll guard
            ident_count_before = market.identity.db().execute("select count(*) from instruments").fetchone()[0]
            glob_page = await market.public.read({
                "data": "derived_value",
                "provider": "onchain_ext",
                "key": "macro_liq",
                "timeframe": "1mo",
                "start": "2025-01-01",
                "end": "2025-03-01",
            })
            assert [list(r) for r in glob_page["rows"]] == [
                ["onchain_ext:macro_liq", "2025-01-01", 101.2],
                ["onchain_ext:macro_liq", "2025-02-01", 102.8],
            ]
            assert glob_page["meta"][0]["units"] == {"value": "index"}
            ident_count_after = market.identity.db().execute("select count(*) from instruments").fetchone()[0]
            assert ident_count_after == ident_count_before  # global metric did NOT pollute identity.sqlite!
            assert (market.store.root / "global__onchain_ext" / "derived_value.1mo.p-onchain_ext.k-macro_liq" / "pointer.json").exists()

            # Non-global metric omitting symbols fails with invalid_input
            with pytest.raises(MarketError) as exc_non_glob:
                await market.public.read({
                    "data": "derived_value",
                    "provider": "onchain_ext",
                    "key": "mvrv_z",
                    "timeframe": "1d",
                })
            assert exc_non_glob.value.code == "invalid_input"

            # Guard 1mo & None base timeframe in late_point_from and live_aux._poll_step_ns
            g_inst = derived_value_instrument("onchain_ext", "macro_liq").wire_dict()
            g_series = derived_value_series(MarketInstrument.from_wire(g_inst), "onchain_ext", "macro_liq", timeframe="1mo")
            g_plan = market.data.plan(g_inst, g_series, None)
            assert live_aux._poll_step_ns(g_plan) == DAY_NS
            assert live_aux._poll_step_ns(None) == DAY_NS
            assert market.data.late_point_from(g_plan, {}, 0, now) is None

            # Global live session enters history_only without crashing
            g_stream = market.sessions.open({"instrument": g_inst, "series": g_series.to_dict(), "warmup": 20})
            g_ev1 = await asyncio.wait_for(anext(g_stream), 5)
            g_ev2 = await asyncio.wait_for(anext(g_stream), 5)
            assert g_ev1["type"] == "replace"
            assert g_ev1["page"]["columns"]["value"] == ["101.2", "102.8"]
            assert g_ev2["state"] == "history_only"
            await g_stream.aclose()

            # 6. Library, Panel, Export, and exact Delete by (provider, key)
            # Also store realized_cap so asset__crypto__BTC holds TWO distinct keys (mvrv_z + realized_cap)
            await market.data.read({
                "instrument": bn_btc,
                "series": s_static.to_dict(),
                "start": str(day0),
                "end": str(day2),
            })

            lib_rows = library.series_rows(market, {"kind": "derived_value"})
            assert all(row["venue"] != "?" for row in lib_rows)
            by_key = {(row["venue"], row["symbol"], row["key"]): row for row in lib_rows}
            assert ("asset:crypto", "BTC", "mvrv_z") in by_key
            assert ("asset:crypto", "BTC", "realized_cap") in by_key
            assert ("global", "onchain_ext:macro_liq", "macro_liq") in by_key
            assert by_key[("asset:crypto", "BTC", "mvrv_z")]["metricLabel"] == "MVRV Z-Score"

            # Panel dataset_of keeps distinct keys in separate datasets and builds valid updates/selections/detail
            view = market.panel.library_view()
            ds_by_key = {ds["key"]: ds for ds in view["datasets"] if ds["kind"] == "derived_value"}
            assert {"mvrv_z", "realized_cap", "macro_liq"} <= set(ds_by_key)
            assert ds_by_key["mvrv_z"]["sampleInstrumentId"] is None
            assert ds_by_key["macro_liq"]["sampleInstrumentId"] is None

            updates = await market.panel._updates({"datasets": [ds_by_key["macro_liq"]["id"]]}, None)
            assert len(updates["requests"]) == 1
            assert updates["requests"][0]["series"][0]["series"]["key"] == "macro_liq"

            detail = await market.panel._detail(
                {
                    "instrumentId": "asset__crypto__BTC",
                    "capability": "derived_value",
                    "provider": "onchain_ext",
                    "key": "mvrv_z",
                    "timeframe": "1d",
                },
                None,
            )
            assert detail["columns"] == ["value"]
            assert len(detail["latest"]) >= 2

            # Export produces distinct filenames containing provider & key (zero collisions)
            exp_dir = tmp_path / "exp_out"
            exp_res = await market.exports.export(
                {
                    "format": "parquet",
                    "fill": "none",
                    "destination": {"folder": str(exp_dir)},
                    "selections": [
                        {"instrument": bn_btc, "series": s_bn_mvrv.to_dict()},
                        {"instrument": bn_btc, "series": s_static.to_dict()},
                        {"instrument": g_inst, "series": g_series.to_dict()},
                    ],
                }
            )
            names = sorted(Path(f["path"]).name for f in exp_res["files"])
            assert names == [
                "derived_value_onchain_ext_macro_liq_1mo.parquet",
                "derived_value_onchain_ext_mvrv_z_1d.parquet",
                "derived_value_onchain_ext_realized_cap_1d.parquet",
            ]
            tbl = pq.read_table(exp_dir / "derived_value_onchain_ext_mvrv_z_1d.parquet")
            assert "value" in tbl.column_names and tbl.num_rows >= 2

            # Exact delete by (provider, key) deletes ONLY mvrv_z, leaving realized_cap & macro_liq untouched
            del_res = await market.write_data.delete({
                "op": "delete",
                "symbols": [bn_btc_id],
                "kinds": [{"kind": "derived_value", "provider": "onchain_ext", "key": "mvrv_z"}],
            })
            assert del_res["deletedBytes"] > 0
            assert not (market.store.root / "asset__crypto__BTC" / "derived_value.1d.p-onchain_ext.k-mvrv_z").exists()
            assert (market.store.root / "asset__crypto__BTC" / "derived_value.1d.p-onchain_ext.k-realized_cap" / "pointer.json").exists()
            assert (market.store.root / "global__onchain_ext" / "derived_value.1mo.p-onchain_ext.k-macro_liq" / "pointer.json").exists()

            # Global delete without symbols works by exact (provider, key)
            del_glob = await market.write_data.delete({
                "op": "delete",
                "kinds": [{"kind": "derived_value", "provider": "onchain_ext", "key": "macro_liq"}],
            })
            assert del_glob["deletedBytes"] > 0
            assert not (market.store.root / "global__onchain_ext" / "derived_value.1mo.p-onchain_ext.k-macro_liq").exists()
        finally:
            await market.close()

    asyncio.run(scenario())


def test_source_admin_flags_invalid_derived_value_coverage(tmp_path: Path):
    async def handle_call(_mod, _impl, method, _value):
        if method == "describe":
            return source_base.coverage(
                [
                    source_base.row(
                        {"assetClasses": ["fx"]},
                        "derived_value",
                        [("1d", "P30D", 30)],
                        live="none",
                        metrics=[
                            {
                                "key": "BadKey:1",
                                "label": "Broken",
                                "binding": "asset",
                                "assetClasses": ["fx"],
                            }
                        ],
                    )
                ],
                concurrency=1,
                rpm=60,
            )
        return {"columns": {}, "next": None, "emptyReason": "source_has_none", "none": []}

    async def scenario():
        ctx = _FakeCtx(call_handler=handle_call)
        market = Market(ctx, tmp_path)
        await market.start(load_catalogs=False)
        try:
            _register_ext(
                market,
                "bad_ext",
                name="Bad Ext",
                supports=["history"],
                kinds=["derived_value"],
                asset_classes=["fx"],
            )
            res = await market.admin.test("bad_ext")
            checks = {item["check"] for item in res["failed"]}
            assert "derived_metrics" in checks
        finally:
            await market.close()

    asyncio.run(scenario())


def test_review_regressions_admin_periods_orphan_asset_window_and_aux_disable(tmp_path: Path):
    async def scenario():
        now = now_ns()
        old_month_t = (now - 180 * DAY_NS) // DAY_NS * DAY_NS
        recent_month_t = (now - 90 * DAY_NS) // DAY_NS * DAY_NS

        async def handle_call(_mod, _impl, method, value):
            sid = value.get("sourceId")
            if method == "describe":
                if sid == "noperiod_ext":
                    return source_base.coverage(
                        [
                            {
                                "scope": {},
                                "kind": "derived_value",
                                "live": "none",
                                "metrics": [
                                    {"key": "idx", "label": "No Period Metric", "binding": "global", "live": "none"}
                                ],
                            }
                        ],
                        concurrency=1,
                        rpm=60,
                    )
                if sid == "badtf_ext":
                    return source_base.coverage(
                        [
                            {
                                "scope": {},
                                "kind": "derived_value",
                                "live": "none",
                                "metrics": [
                                    {
                                        "key": "idx",
                                        "label": "Bad TF",
                                        "binding": "global",
                                        "periods": ["not_a_tf"],
                                        "live": "none",
                                    }
                                ],
                            }
                        ],
                        concurrency=1,
                        rpm=60,
                    )
                if sid == "tick_ext":
                    return source_base.coverage(
                        [{"scope": {"assetClasses": ["crypto"]}, "kind": "ticker", "live": "realtime"}],
                        concurrency=1,
                        rpm=60,
                    )
                return source_base.coverage(
                    [
                        source_base.row(
                            {},
                            "derived_value",
                            [("1mo", "P730D", 24)],
                            live="none",
                            metrics=[
                                {
                                    "key": "macro_m",
                                    "label": "Macro Monthly",
                                    "binding": "global",
                                    "periods": ["1mo"],
                                    "live": "none",
                                }
                            ],
                        )
                    ],
                    concurrency=1,
                    rpm=60,
                )
            if method == "history":
                if sid == "noperiod_ext":
                    return {"columns": {"time": [str(now - 2 * DAY_NS)], "value": ["1.5"]}, "next": None, "emptyReason": None}
                if sid == "monthly_ext":
                    start = int(value["start"])
                    end = int(value["end"])
                    pts = [(t, v) for t, v in ((old_month_t, "10.0"), (recent_month_t, "20.0")) if start <= t < end]
                    return {
                        "columns": {"time": [str(t) for t, _ in pts], "value": [v for _, v in pts]} if pts else {},
                        "next": None,
                        "emptyReason": None if pts else "source_has_none",
                    }
            return {"columns": {}, "next": None, "emptyReason": "source_has_none"}

        ticker_sub = _AsyncQueueSub([
            {"type": "subscribed"},
            {"type": "quote", "quote": {"price": "123.45", "asOf": str(now)}},
        ])

        async def handle_subscribe(_mod, _impl, _method, _params):
            return ticker_sub

        ctx = _FakeCtx(call_handler=handle_call, subscribe_handler=handle_subscribe)
        market = Market(ctx, tmp_path)
        await market.start(load_catalogs=False)
        try:
            # 1. SourceAdmin._checks on derived_value without periods (must NOT raise ValueError("all"))
            _register_ext(market, "noperiod_ext", name="NoPeriod", supports=["history"], kinds=["derived_value"], asset_classes=["crypto"])
            res_np = await market.admin.test("noperiod_ext")
            assert res_np["failed"] == []

            # 2. SourceAdmin._checks on derived_value with invalid timeframe flags checks instead of crashing
            _register_ext(market, "badtf_ext", name="BadTF", supports=["history"], kinds=["derived_value"], asset_classes=["crypto"])
            res_btf = await market.admin.test("badtf_ext")
            failed_checks = {item["check"] for item in res_btf["failed"]}
            assert "derived_metrics" in failed_checks and "periods" in failed_checks

            # 3. Data._page uses plan.base ("1mo") when series.timeframe is None (does not truncate to 24 days!)
            _register_ext(market, "monthly_ext", name="Monthly", supports=["history"], kinds=["derived_value"], asset_classes=["crypto"])
            await market.registry.refresh("monthly_ext")
            g_inst = derived_value_instrument("monthly_ext", "macro_m").wire_dict()
            g_series = derived_value_series(MarketInstrument.from_wire(g_inst), "monthly_ext", "macro_m", timeframe=None)
            page = await market.data.page(g_inst, g_series, limit=24, fill="await")
            assert page["columns"]["value"] == ["10", "20"]

            # 4. Orphan asset__ derived series in Library survives _record_for_library_item + _series_of + data.page
            orphan_key = SeriesKey("asset__crypto__SOL", "derived_value", "last", "all", "1d", None, "production", provider="monthly_ext", key="sol_score")
            market.store.write(
                orphan_key,
                {"time": np.asarray([now - 2 * DAY_NS], dtype=np.int64), "value": np.asarray([42.0], dtype=np.float64)},
                fetched=[(now - 3 * DAY_NS, now)],
                source="monthly_ext",
            )
            lib_item = {
                "instrumentId": "asset__crypto__SOL",
                "kind": "derived_value",
                "provider": "monthly_ext",
                "key": "sol_score",
                "timeframe": "1d",
                "priceBasis": "last",
            }
            rec = market.panel._record_for_library_item(lib_item)
            assert rec["identityVersion"] == 1 and rec["venueId"] == "asset:crypto"
            from modules.market.backend.panel import _series_of
            ser_wire = _series_of(rec, lib_item)
            read_orphan = await market.data.read({"instrument": rec, "series": ser_wire, "limit": 10, "fill": "none"})
            assert read_orphan["columns"]["value"] == ["42"]
            assert market.identity.record(rec["instrumentId"]) is None

            # 5. Disabling a source via SourceAdmin immediately fails active history_only AuxSession
            stream = market.sessions.open({"instrument": g_inst, "series": g_series.to_dict(), "warmup": 24})
            got_first = await asyncio.wait_for(stream.__anext__(), timeout=2.0)
            assert got_first["type"] == "replace"
            got_status = await asyncio.wait_for(stream.__anext__(), timeout=2.0)
            assert got_status["type"] == "status" and got_status["state"] == "history_only"
            await market.admin.write({"operation": {"op": "disable", "source": "monthly_ext"}})
            got_failed = await asyncio.wait_for(stream.__anext__(), timeout=2.0)
            assert got_failed["type"] == "status" and got_failed["state"] == "failed"
            assert got_failed["problem"]["code"] == "source_unavailable"
            assert "disabled" in got_failed["problem"]["message"]
            await stream.aclose()

            # 6. AuxSession handles wire "quote" -> "ticker" events without dropping them
            _register_ext(market, "tick_ext", name="TickExt", supports=["live"], kinds=["ticker"], asset_classes=["crypto"])
            await market.registry.refresh("tick_ext")
            btc = _crypto_contract("tick_ext", "BTC/USDT", "BTC", market_type="spot")
            btc_id = market.identity.upsert_contracts("tick_ext", [btc])[0]
            btc_rec = market.identity.record(btc_id)
            t_series = market_data_series(MarketInstrument.from_wire(btc_rec), "ticker")
            t_stream = market.sessions.open({"instrument": btc_rec, "series": t_series.to_dict(), "warmup": 1})
            updates = []
            for _ in range(4):
                ev = await asyncio.wait_for(t_stream.__anext__(), timeout=2.0)
                if ev["type"] == "update":
                    updates.append(ev)
                    break
            assert updates and updates[0]["row"]["price"] == "123.45"
            await t_stream.aclose()
        finally:
            await market.close()

    asyncio.run(scenario())
