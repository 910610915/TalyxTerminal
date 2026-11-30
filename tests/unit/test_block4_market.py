"""Comprehensive unit tests for Block 4 (Market module audit fixes)."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

from modules.market.backend import (
    admin,
    bars,
    codes,
    display,
    library,
    live,
    network,
    research,
    terms,
)
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, ns_of_date
from modules.market.backend.entry import upgrade_v5_bad_caches
from modules.market.backend.sources import base as source_base
from modules.market.backend.sources import coingecko, crypto, crypto_live, sec, stream, tushare
from modules.market.backend.store import SeriesKey, SeriesStore
from tests.fixtures.market.replay import ReplayEgress
from vocabulary.instruments import MarketInstrument, market_data_series


def run(coro):
    return asyncio.run(coro)


def _ohlcv(times: list[int], volume: float = 100.0) -> bars.Columns:
    t = np.asarray(times, dtype=np.int64)
    return {
        "time": t,
        "close_time": t + DAY_NS,
        "open": np.full(len(t), 100.0, dtype=np.float64),
        "high": np.full(len(t), 110.0, dtype=np.float64),
        "low": np.full(len(t), 95.0, dtype=np.float64),
        "close": np.full(len(t), 105.0, dtype=np.float64),
        "volume": np.full(len(t), volume, dtype=np.float64),
    }


def _contract(venue: str, market_type: str = "swap", size: str = "0.0001", orientation: str | None = None) -> dict:
    ori = orientation or ("linear" if market_type != "spot" else "none")
    symbol = "BTC/USD:BTC" if ori == "inverse" else ("BTC/USDT:USDT" if market_type != "spot" else "BTC/USDT")
    return {
        "type": "contract",
        "venueId": venue,
        "symbol": symbol,
        "displaySymbol": "BTCUSD.P" if ori == "inverse" else ("BTCUSDT.P" if market_type != "spot" else "BTCUSDT"),
        "base": "BTC",
        "quote": "USD" if ori == "inverse" else "USDT",
        "settle": "BTC" if ori == "inverse" else ("USDT" if market_type != "spot" else None),
        "marketType": market_type,
        "assetClass": "crypto",
        "contractOrientation": ori,
        "contractSize": size if market_type != "spot" else None,
        "calendarId": "24_7",
        "adjustmentEligible": False,
        "nativeId": "BTCUSD_PERP" if ori == "inverse" else "BTC_USDT",
    }


# ── 1. data_format 4 -> 5 migration (User Decision #9) ──────────────────────


def test_data_format_v4_to_v5_purges_only_bad_caches_and_preserves_good_and_imports(tmp_path):
    market = Market(None, tmp_path, sources=[])
    day = ns_of_date("2025-01-02")

    ids = {}
    for name, cand in [
        ("gate_swap", _contract("gate", "swap", "0.0001")),
        ("gate_spot", _contract("gate", "spot")),
        ("kucoin_swap", _contract("kucoin", "swap", "0.001")),
        ("mexc_swap", _contract("mexc", "swap", "0.0001")),
        ("coinbase_swap", _contract("coinbase", "swap", "0.01")),
        ("htx_swap", _contract("htx", "swap", "0.001")),
        ("bybit_swap", _contract("bybit", "swap", "1")),
        ("binance_swap", _contract("binance", "swap", "1")),
        ("binance_coinm", _contract("binance", "swap", "100", orientation="inverse")),
    ]:
        ids[name] = market.identity.upsert_contracts(cand["venueId"], [cand])[0]
    ids["aapl"] = market.identity.upsert_listings("US", [{"code": "AAPL", "assetClass": "equity"}], source="test")[0]

    store = SeriesStore(tmp_path)
    # Bad caches that MUST be purged (Gate/KuCoin/MEXC/Coinbase derivatives, Binance COIN-M 1m, Gate funding, Bybit OI):
    bad_keys = [
        (SeriesKey(ids["gate_swap"], "ohlcv", "last", "continuous", "1h"), "gate", _ohlcv([day], 1e6)),
        (SeriesKey(ids["kucoin_swap"], "ohlcv", "last", "continuous", "1h"), "kucoin", _ohlcv([day], 1e5)),
        (SeriesKey(ids["mexc_swap"], "ohlcv", "last", "continuous", "1h"), "mexc", _ohlcv([day], 1e6)),
        (SeriesKey(ids["coinbase_swap"], "ohlcv", "last", "continuous", "1h"), "coinbase", _ohlcv([day], 1e4)),
        (SeriesKey(ids["binance_coinm"], "ohlcv", "last", "continuous", "1m"), "binance", _ohlcv([day], 1e4)),
        (SeriesKey(ids["gate_swap"], "funding_rate", "last", "continuous", "8h"), "gate",
         {"time": np.asarray([day], np.int64), "rate": np.asarray([0.0001]), "intervalHours": np.asarray([8.0])}),
        (SeriesKey(ids["bybit_swap"], "open_interest", "last", "continuous", "5m"), "bybit",
         {"time": np.asarray([day], np.int64), "value": np.asarray([500.0]), "valueQuote": np.asarray([np.nan])}),
    ]
    # Good market caches (including HTX swaps, Gate spot, Binance linear, Binance COIN-M 1h) + user imports MUST stay:
    good_keys = [
        (SeriesKey(ids["htx_swap"], "ohlcv", "last", "continuous", "1h"), "htx", _ohlcv([day], 25.0)),
        (SeriesKey(ids["gate_spot"], "ohlcv", "last", "continuous", "1h"), "gate", _ohlcv([day], 50.0)),
        (SeriesKey(ids["binance_swap"], "ohlcv", "last", "continuous", "1h"), "binance", _ohlcv([day], 120.0)),
        (SeriesKey(ids["binance_coinm"], "ohlcv", "last", "continuous", "1h"), "binance", _ohlcv([day], 15.0)),
        (SeriesKey(ids["aapl"], "ohlcv", "last", "regular", "1d"), "yfinance", _ohlcv([day], 1000.0)),
        (SeriesKey(ids["gate_swap"], "ohlcv", "last", "continuous", "1h", import_id="user-gate"), "import:user-gate", _ohlcv([day], 10.0)),
        (SeriesKey(ids["aapl"], "ohlcv", "last", "regular", "1d", import_id="user-us"), "import:user-us", _ohlcv([day], 20.0)),
    ]
    for key, src, cols in bad_keys + good_keys:
        store.write(key, cols, fetched=[(day, day + DAY_NS)], source=src, revision=1)

    ctx = SimpleNamespace(platform=SimpleNamespace(storage=AsyncMock(return_value={"dataDir": str(tmp_path)})))
    run(upgrade_v5_bad_caches(ctx))

    fresh = SeriesStore(tmp_path)
    for key, _, _ in bad_keys:
        assert fresh.pointer(key) is None, f"expected bad cache {key} to be purged"
    for key, _, _ in good_keys:
        assert fresh.pointer(key) is not None, f"expected good/imported cache {key} to be preserved"
        assert fresh.pointer(key)["rows"] == 1


# ── 2. OE-M1 & manifest/GUIDE invariants ────────────────────────────────────


def test_oe_m1_professional_removed_official_kept_and_manifest_consistent(tmp_path):
    root = Path(__file__).parents[2] / "modules" / "market"
    assert not (root / "backend" / "professional.py").exists()
    assert not (root / "backend" / "professional-materials.schema.json").exists()
    assert (root / "backend" / "sources" / "official.py").is_file()

    contract = json.loads((root / "public" / "contract.json").read_text(encoding="utf-8"))
    assert "read_professional" not in contract.get("actions", {})

    manifest = json.loads((root / "talyx.module.json").read_text(encoding="utf-8"))
    assert manifest["name"] == manifest["panels"]["main"]["title"] == "Market"

    guide_text = (root / "GUIDE.md").read_text(encoding="utf-8")
    body = guide_text.split("---", 2)[-1].strip()
    assert len(body) <= 2500

    market = Market(None, tmp_path, sources=[])
    assert not hasattr(market, "professional")


# ── 3. M-P0-06 volume normalization & Gate 3-column funding_rate ────────────


def test_perpetual_volume_normalized_to_base_currency():
    assert crypto._volume_conversion("gate", {"marketType": "swap", "contractOrientation": "linear", "contractSize": "0.0001"}, "last") == (0.0001, False)
    assert crypto._volume_conversion("kucoin", {"marketType": "swap", "contractOrientation": "linear", "contractSize": "0.001"}, "last") == (0.001, False)
    assert crypto._volume_conversion("mexc", {"marketType": "swap", "contractOrientation": "linear", "contractSize": "0.0001"}, "last") == (0.0001, False)
    # HTX, OKX, Binance already return base currency from CCXT parse_ohlcv: must NOT double-scale!
    assert crypto._volume_conversion("htx", {"marketType": "swap", "contractOrientation": "linear", "contractSize": "0.001"}, "last") == (1.0, False)
    assert crypto._volume_conversion("okx", {"marketType": "swap", "contractOrientation": "linear", "contractSize": "0.01"}, "last") == (1.0, False)
    assert crypto._volume_conversion("binance", {"marketType": "swap", "contractOrientation": "linear", "contractSize": "1"}, "last") == (1.0, False)
    # Spot and mark/index bars are untouched.
    assert crypto._volume_conversion("gate", {"marketType": "spot", "contractOrientation": "none", "contractSize": None}, "last") == (1.0, False)
    assert crypto._volume_conversion("gate", {"marketType": "swap", "contractOrientation": "linear", "contractSize": "0.0001"}, "mark") == (1.0, False)


def test_gate_funding_file_has_three_columns_and_merges_with_rest(tmp_path):
    market = Market(None, tmp_path, egress=ReplayEgress(("gate", "files")))
    source = market.registry.entry("gate").source
    gate_btc = {
        "instrumentId": "vi1_" + "a" * 64, "identityVersion": 1, "venueId": "gate",
        "symbol": "BTC/USDT:USDT", "displaySymbol": "BTCUSDT.P", "base": "BTC", "quote": "USDT",
        "settle": "USDT", "marketType": "swap", "assetClass": "crypto", "contractOrientation": "linear",
        "contractSize": "0.0001", "calendarId": "24_7", "adjustmentEligible": False, "nativeId": "BTC_USDT",
    }

    async def scenario():
        try:
            target = source_base.Target(gate_btc, [])
            month = ("month", ns_of_date("2024-01-01"))
            hist = await source.history("gate", target, "funding_rate", None, "last",
                                        ns_of_date("2024-01-01"), ns_of_date("2024-02-01"), month)
            assert set(hist.columns) == {"time", "rate", "intervalHours"}
            assert (hist.columns["intervalHours"] > 0).all()
            key = SeriesKey(gate_btc["instrumentId"], "funding_rate", "last", "continuous", "8h")
            market.store.write(key, hist.columns, source="gate")
            rest_day = ns_of_date("2024-02-02")
            rest_cols = {"time": np.asarray([rest_day], np.int64), "rate": np.asarray([0.0002]),
                         "intervalHours": np.asarray([8.0])}
            market.store.write(key, rest_cols, source="gate")
            merged = market.store.read(key)
            assert len(merged["time"]) == len(hist.columns["time"]) + 1
            assert "intervalHours" in merged
        finally:
            await market.close()

    run(scenario())


# ── 4. M-P0-03 / M-P0-04 / UD-M1 NaN handling & illegal NaN rejection ───────


def test_store_rejects_illegal_nan_and_public_data_emits_json_null_for_nullable_nan(tmp_path):
    market = Market(None, tmp_path, sources=[])
    inst_id = market.identity.upsert_contracts("bybit", [_contract("bybit", "swap", "1")])[0]
    record = market.identity.record(inst_id)
    day = ns_of_date("2025-02-01")

    # Reject NaN in OHLC close price before disk write.
    bad_bar = _ohlcv([day])
    bad_bar["close"][0] = np.nan
    with pytest.raises(MarketError):
        market.store.write(SeriesKey(inst_id, "ohlcv", "last", "continuous", "1d"), bad_bar, source="bybit")

    # Reject Inf in any float column.
    inf_bar = _ohlcv([day])
    inf_bar["volume"][0] = np.inf
    with pytest.raises(MarketError):
        market.store.write(SeriesKey(inst_id, "ohlcv", "last", "continuous", "1d"), inf_bar, source="bybit")

    # Reject all-NaN open_interest row.
    oi_key = SeriesKey(inst_id, "open_interest", "last", "continuous", "5m")
    with pytest.raises(MarketError):
        market.store.write(oi_key, {"time": np.asarray([day], np.int64), "value": np.asarray([np.nan]),
                                    "valueQuote": np.asarray([np.nan])}, source="bybit")

    # Nullable valueQuote=NaN (Bybit OI) writes cleanly and serializes to valid JSON with null.
    oi_series = market_data_series(MarketInstrument.from_wire(record), "open_interest")
    plan = market.data.plan(record, oi_series, day, local_only=True)
    market.store.write(plan.key, {"time": np.asarray([day], np.int64), "value": np.asarray([1234.5]),
                                  "valueQuote": np.asarray([np.nan])}, fetched=[(day, day + DAY_NS)], source="bybit")
    table, meta = market.public.instrument_table([(record, oi_series, plan, None, day, day + DAY_NS, False, None)], None, False)
    encoded = json.dumps(table.to_pydict(), allow_nan=False)
    assert '"valueQuote": [null]' in encoded
    assert meta["units"]["volume"] == "BTC"


# ── 5. M-P0-01 / M-P1-10 Paid source fake key no-hijack + HTTP 400 + Clear ──


def test_paid_source_http_400_and_fake_key_rejection_does_not_hijack_free_sources(tmp_path):
    from modules.market.backend import network

    err = network.status_error("databento", 400, '{"detail":"auth_authentication_failed"}')
    assert err.code == "unauthorized"

    async def scenario():
        egress = ReplayEgress()
        egress.add("hist.databento.com", b'{"detail":"invalid api key"}', status=400)
        market = Market(None, tmp_path, egress=egress)
        await market.start(load_catalogs=False)
        try:
            await market.admin.configure("databento", {"apiKey": "fake-key"}, allow_secrets=True)
            test_res = await market.admin.test("databento")
            assert test_res["unreachable"] == "key_rejected"
            assert market.registry.entry("databento").rejected == "unauthorized"
            # Free source Yahoo must still rank first for US daily bars (Databento must not hijack).
            us_probe = {"identityVersion": 2, "venueId": "US", "assetClass": "equity", "marketType": "spot"}
            ranked = [sid for sid, _ in market.registry.rank(us_probe, "bars", "1d")]
            assert "databento" not in ranked
            assert "yfinance" in ranked
            # Clearing key resets configured state cleanly.
            await market.admin.configure("databento", {"apiKey": None}, allow_secrets=True)
            assert not market.registry.entry("databento").source.key_configured
            state, _ = market.admin.state("databento")
            assert state == "not_configured"
        finally:
            await market.close()

    run(scenario())


# ── 6. M-P0-02 / M-P1-12 Panel._detail partial history + YYYY-MM-DD dates ───


def test_panel_detail_with_partial_history_and_older_dividends_never_500s(tmp_path):
    async def scenario():
        egress = ReplayEgress()
        egress.add("finance.yahoo.com", b"{}", status=503)
        market = Market(None, tmp_path, egress=egress)
        await market.start(load_catalogs=False)
        try:
            inst_id = market.identity.upsert_listings("US", [{"code": "AAPL", "assetClass": "equity", "calendarId": "XNYS"}], source="test")[0]
            recent = ns_of_date("2025-11-10")
            key = SeriesKey(inst_id, "ohlcv", "last", "regular", "1d")
            market.store.write(key, _ohlcv([recent]), fetched=[(recent, recent + DAY_NS)], source="yfinance")
            # Write an older 2020 cash dividend whose daily reference close is NOT stored locally.
            from modules.market.backend import calendars
            old_ex = int(calendars.local_midnight("XNYS", np.asarray([np.datetime64("2020-05-08", "D")]))[0])
            market.actions.write(inst_id, [{"exDate": str(old_ex), "kind": "cash_dividend", "amount": "0.82",
                                            "currency": "USD", "knownAt": str(old_ex)}],
                                 start=old_ex, end=recent + DAY_NS, source="yfinance", revision=1)
            # Direct factors call must format missing ex-date as YYYY-MM-DD (not raw nanoseconds).
            with pytest.raises(MarketError) as exc_info:
                market.actions.factors(inst_id, key, "XNYS")
            assert "2020-05-08" in exc_info.value.message
            assert str(old_ex) not in exc_info.value.message
            # Panel._detail must NOT crash (degrades gracefully even offline).
            detail = await market.panel._detail({"instrumentId": inst_id, "capability": "ohlcv", "timeframe": "1d"}, None)
            assert len(detail["latest"]) == 1
            assert len(detail["actions"]) == 1
            assert detail["actions"][0]["date"] == "2020-05-08"
        finally:
            await market.close()

    run(scenario())


# ── 7. M-P0-08 WsPool dead-socket & cancel safety ───────────────────────────


def test_wspool_skips_reconnecting_socket_and_rolls_back_on_cancel():
    class FakeWs:
        def __init__(self, closed=False):
            self.closed = closed
            self.sent = []

        async def send_str(self, msg):
            self.sent.append(msg)

        async def receive(self):
            await asyncio.sleep(60)

        async def close(self):
            self.closed = True

    class FakeEgress:
        def __init__(self):
            self.calls = 0

        async def websocket(self, source_id, url, **kwargs):
            self.calls += 1
            if self.calls == 2:
                raise asyncio.CancelledError()
            return FakeWs()

    async def scenario():
        pool = stream.WsPool(FakeEgress(), "okx", "wss://example.invalid",
                             route=lambda d: [], subscribe=lambda s: ["sub"], unsubscribe=lambda s: ["unsub"])
        q1 = await pool.subscribe("candle1m:BTC-USDT")
        assert len(pool.connections) == 1
        # Mark first connection as reconnecting: new subscribe must open a new connection instead of reusing it.
        pool.connections[0].reconnecting = True
        with pytest.raises(asyncio.CancelledError):
            await pool.subscribe("candle1m:ETH-USDT")
        # Cancellation must have rolled back subscribers and connections cleanly.
        assert "candle1m:ETH-USDT" not in pool.subscribers
        assert len(pool.connections) == 1
        await pool.unsubscribe("candle1m:BTC-USDT", q1)
        await pool.close()

    run(scenario())


# ── 8. M-P1-03 FX alias, M-P1-05 Futu, M-P1-06 SEC, M-P1-07 Jobs, M-P1-08 ──


def test_fx_alias_sec_config_futu_no_leak_and_non_ohlcv_detail(tmp_path):
    assert codes.parse_typed("USDCNY=X") == ("FX", "CNY=X")
    assert codes.parse_typed("USDJPY=X") == ("FX", "JPY=X")
    assert codes.parse_typed("EURUSD=X") == ("FX", "EURUSD=X")
    assert codes.yahoo_symbol("FX", "USDCNY=X") == "CNY=X"

    async def scenario():
        market = Market(None, tmp_path, egress=ReplayEgress())
        await market.start(load_catalogs=False)
        try:
            # M-P1-06: SEC without contactEmail is not_configured and fails test with key_missing.
            state, _ = market.admin.state("sec")
            assert state == "not_configured"
            res = await market.admin.test("sec")
            assert res["unreachable"] == "key_missing"

            # M-P1-05: Futu on a closed port fails via TCP pre-check without importing futu.
            futu = market.registry.entry("futu").source
            futu.settings["port"] = 1  # unused local port
            with pytest.raises(MarketError) as exc_info:
                futu.context()
            assert (exc_info.value.details or {}).get("reason") == "local_program_off"

            # M-P1-08: Non-OHLCV detail returns dynamic columns and latest rows.
            inst_id = market.identity.upsert_contracts("binance", [_contract("binance", "swap", "1")])[0]
            day = ns_of_date("2025-03-01")
            oi_key = SeriesKey(inst_id, "open_interest", "last", "continuous", "5m")
            market.store.write(oi_key, {"time": np.asarray([day], np.int64), "value": np.asarray([250.0]),
                                        "valueQuote": np.asarray([15_000_000.0])},
                               fetched=[(day, day + 300 * NS)], source="binance")
            detail = await market.panel._detail({"instrumentId": inst_id, "capability": "open_interest", "timeframe": "5m"}, None)
            assert detail["columns"] == ["value", "valueQuote"]
            assert detail["latest"][0]["value"] == 250.0
        finally:
            await market.close()

    run(scenario())


# ── 9. M-P1-07 Cancelled job resume & M-P1-13 Updates min(last) + priceBasis


def test_cancelled_job_resume_and_updates_min_last_with_price_basis(tmp_path):
    async def scenario():
        market = Market(None, tmp_path, sources=[])
        inst1 = market.identity.upsert_contracts("okx", [_contract("okx", "swap", "0.01")])[0]
        d1, d2, d3 = ns_of_date("2024-01-02"), ns_of_date("2024-06-03"), ns_of_date("2025-11-10")
        market.store.write(SeriesKey(inst1, "ohlcv", "last", "continuous", "1d"), _ohlcv([d1, d2]),
                           fetched=[(d1, d2 + DAY_NS)], source="okx")
        market.store.write(SeriesKey(inst1, "ohlcv", "mark", "continuous", "1d"), _ohlcv([d2, d3]),
                           fetched=[(d2, d3 + DAY_NS)], source="okx")

        # _updates groups by priceBasis and starts from min(last), not max(first).
        updates = await market.panel._updates({}, None)
        reqs = {r["data"][0].get("priceBasis", "last"): r for r in updates["requests"]}
        assert reqs["last"]["start"] == "2024-06-03"
        assert reqs["mark"]["start"] == "2025-11-10"
        assert reqs["mark"]["data"][0]["priceBasis"] == "mark"

        # Deleting mark bars must NOT delete last bars!
        await market.write_data.delete({
            "op": "delete",
            "symbols": ["okx:BTC/USDT:USDT"],
            "kinds": [{"kind": "bars", "timeframe": "1d", "priceBasis": "mark"}],
        })
        assert market.store.pointer(SeriesKey(inst1, "ohlcv", "mark", "continuous", "1d")) is None
        assert market.store.pointer(SeriesKey(inst1, "ohlcv", "last", "continuous", "1d")) is not None

        # Cancelled job can be resumed.
        job = await market.jobs.create({"targets": [], "kinds": [{"kind": "bars", "timeframe": "1d"}]}, "k1", workspace_id=None)
        await market.jobs.cancel(job.id)
        assert job.record["state"] == "cancelled"
        market.jobs.resume(job.id)
        await job.done.wait()
        assert job.record["state"] == "completed"

    run(scenario())


# ── 10. M-P1-11 / M-P2-09 CSV import, M-P1-16, M-P1-17, M-P1-18, P2 polish ──


def test_csv_import_utf8_negative_volume_backward_history_and_gaps(tmp_path):
    async def scenario():
        market = Market(None, tmp_path, sources=[])
        folder = tmp_path / "imp"
        folder.mkdir()
        async def read_bytes(path: str) -> bytes:
            return Path(path).read_bytes()

        # Non-UTF8 file gives clean localized message (no raw Python codec error).
        (folder / "BAD.csv").write_bytes(b"\xff\xfe\x00\x00invalid")
        parsed_bad = await market.write_data._parse(str(folder / "BAD.csv"), {}, read_bytes)
        assert parsed_bad["problem"] == "File is not readable UTF-8 text"

        # Negative volume row is rejected.
        (folder / "NEG.csv").write_text("date,open,high,low,close,volume\n2025-01-02,10,11,9,10.5,-5\n2025-01-03,10,11,9,10.5,100\n", encoding="utf-8")
        res_neg = await market.write_data.import_files([str(folder / "NEG.csv")], {"market": "US"}, read_bytes)
        assert res_neg["rows"] == 1 and res_neg["rejectedCount"] == 1

        # Multi-file reverse chronological import for unmatched listing succeeds and preserves 6-month gap!
        (folder / "FOO_2025.csv").write_text("date,open,high,low,close,volume\n2025-07-01,20,21,19,20.5,50\n", encoding="utf-8")
        (folder / "FOO_2024.csv").write_text("date,open,high,low,close,volume\n2024-01-02,10,11,9,10.5,50\n", encoding="utf-8")
        r1 = await market.write_data.import_files([str(folder / "FOO_2025.csv")], {"market": "US", "symbol": "FOOZ"}, read_bytes)
        r2 = await market.write_data.import_files([str(folder / "FOO_2024.csv")], {"market": "US", "symbol": "FOOZ"}, read_bytes)
        assert r1["rows"] == 1 and r2["rows"] == 1
        # Library gap count on single-file imported daily series matches Detail (0 phantom gaps).
        lib_rows = library.series_rows(market, {})
        neg_row = next(r for r in lib_rows if r["symbol"] == "NEG")
        assert neg_row["gaps"] == 0

    run(scenario())


def test_rename_spans_same_day_actions_sec_10q_and_p2_invariants(tmp_path):
    # M-P1-16: Target.code_spans splits across rename boundary.
    d1, cut, d2 = ns_of_date("2022-01-01"), ns_of_date("2022-06-09"), ns_of_date("2022-12-31")
    target = source_base.Target(
        {"symbol": "META", "venueId": "US"},
        [{"code": "FB", "from": str(ns_of_date("2012-05-18")), "until": str(cut)},
         {"code": "META", "from": str(cut), "until": None}],
    )
    assert target.code_spans(d1, d2) == [("FB", d1, cut), ("META", cut, d2)]

    # M-P1-17: Two same-day cash dividends are both retained and combined in factor calculation.
    market = Market(None, tmp_path, sources=[])
    inst_id = market.identity.upsert_listings("US", [{"code": "DIVX", "assetClass": "equity", "calendarId": "XNYS"}], source="test")[0]
    ref_day, ex_day = ns_of_date("2025-05-01"), ns_of_date("2025-05-02")
    key = SeriesKey(inst_id, "ohlcv", "last", "regular", "1d")
    market.store.write(key, _ohlcv([ref_day, ex_day]), fetched=[(ref_day, ex_day + DAY_NS)], source="yfinance")
    market.actions.write(inst_id, [
        {"exDate": str(ex_day), "kind": "cash_dividend", "amount": "1.0", "currency": "USD", "knownAt": str(ex_day)},
        {"exDate": str(ex_day), "kind": "cash_dividend", "amount": "2.0", "currency": "USD", "knownAt": str(ex_day)},
    ], start=ref_day, end=ex_day + DAY_NS, source="yfinance", revision=1)
    assert len(market.actions.read(inst_id)["rows"]) == 2
    _t, _r, divs = market.actions.factors(inst_id, key, "XNYS")
    assert divs[0] == pytest.approx(1.0 - 3.0 / 105.0)

    # M-P1-18: SEC 10-Q comparative prior-FY balance sheet fact is filtered out.
    sec_data = {"facts": {"us-gaap": {"Assets": {"units": {"USD": [
        {"accn": "0001-25-0001", "form": "10-Q", "fp": "Q2", "end": "2025-03-29", "filed": "2025-05-02", "val": 350e9},
        {"accn": "0001-25-0001", "form": "10-Q", "fp": "Q2", "end": "2024-09-28", "filed": "2025-05-02", "val": 340e9},
    ]}}}}}
    sec_rows = sec.facts_rows(sec_data)
    assert len(sec_rows) == 1 and sec_rows[0]["value"] == "350000000000"

    # M-P2-10, M-P2-11, M-P2-12, UD-M2:
    assert "e" not in coingecko._decimal(1.23e-7).lower()
    assert "e" not in coingecko._decimal(1.5e12).lower()
    assert "e" not in research._text(1.5e12).lower()
    assert terms.tick("HK", 15000.0, "2026-11-13") == Decimal("5")
    hourly = tushare._error("40203", "\u6bcf\u5c0f\u65f6\u6700\u591a\u8bbf\u95ee\u8be5\u63a5\u53e350\u6b21")
    assert hourly.code == "rate_limited" and hourly.retry_at is not None
    assert crypto_live._trade_id_key("abc-uuid")[0] == 1
    assert "BTC/USDE" in display.typed_codes("BTCUSDE")
    assert "BTC/PYUSD:PYUSD" in display.typed_codes("BTCPYUSD.P")
    assert "SOL/EURC" in display.typed_codes("SOLEURC")


# ── 10. Wave 1 Review Regressions (Blockers #1-#2, Majors #3-#5, Minors #6-#7)


def test_review_wave1_crypto_volume_normalization_htx_coinbase_inverse_and_coinm():
    # HTX already returns base currency -> never scale down.
    htx_inst = {"marketType": "swap", "contractOrientation": "linear", "contractSize": "0.001"}
    assert crypto._volume_conversion("htx", htx_inst, "last") == (1.0, False)

    # Coinbase derivatives return contracts -> scale by contractSize (REST + coinbase_minutes).
    cb_inst = {"marketType": "swap", "contractOrientation": "linear", "contractSize": "0.01"}
    assert crypto._volume_conversion("coinbase", cb_inst, "last") == (0.01, False)

    async def check_cb_and_inverse():
        batches = [
            [{"timestamp": 60_000, "id": "1", "price": 50000.0, "amount": 100.0}],
            [{"timestamp": 120_000, "id": "2", "price": 50100.0, "amount": 50.0}],
        ]
        cb_client = SimpleNamespace(watch_trades=AsyncMock(side_effect=batches))
        gen = crypto_live.coinbase_minutes(cb_client, "BTC/USD:USD", volume_scale=0.01, inverse_volume=False)
        events = [await anext(gen), await anext(gen), await anext(gen)]
        closed = next(e for e in events if e["type"] == "bar" and e["closed"])
        assert closed["row"]["volume"] == pytest.approx(1.0)  # 100 contracts * 0.01 = 1.0 BTC

        # Gate / KuCoin 1-USD inverse swap (contractSize == "1") MUST convert contracts/close -> BTC.
        inv_inst = {"marketType": "swap", "contractOrientation": "inverse", "contractSize": "1"}
        assert crypto._volume_conversion("gate", inv_inst, "last") == (1.0, True)
        assert crypto._volume_conversion("kucoin", inv_inst, "last") == (1.0, True)
        inv_client = SimpleNamespace(watch_ohlcv=AsyncMock(return_value=[[60_000, 50000.0, 50100.0, 49900.0, 50000.0, 100000.0]]))
        gen_inv = crypto_live.ccxt_bars(inv_client, "BTC/USD:BTC", "1m", {}, volume_scale=1.0, inverse_volume=True)
        await anext(gen_inv)
        bar_ev = await anext(gen_inv)
        assert bar_ev["row"]["volume"] == pytest.approx(2.0)  # 100,000 USD / $50,000 = 2.0 BTC

    run(check_cb_and_inverse())

    # Binance COIN-M WS reads k["q"] (base volume) instead of k["v"] (100-USD contracts).
    frame = json.dumps({
        "stream": "btcusd_perp@kline_1m",
        "data": {"e": "kline", "k": {"t": 60_000, "T": 119_999, "o": "50000", "h": "50100", "l": "49900", "c": "50000", "v": "600", "q": "1.2", "x": True}},
    })
    assert crypto_live.binance_route(frame, inverse=False)[0][1]["row"]["volume"] == pytest.approx(600.0)
    assert crypto_live.binance_route(frame, inverse=True)[0][1]["row"]["volume"] == pytest.approx(1.2)


def test_review_wave1_paid_http_403_and_persisted_rejection_across_restart(tmp_path):
    # Alpaca HTTP 403 {"message":"forbidden."} -> unauthorized (key_rejected), NOT geo-block.
    alpaca_auth = network.status_error("alpaca", 403, '{"message":"forbidden."}')
    assert alpaca_auth.code == "unauthorized"
    assert admin.unreachable_of(alpaca_auth) == ("key_rejected", 403)

    # Paid entitlement 403s (Alpaca SIP, Sharadar QEPx04, Databento) -> forbidden + unsubscribed (NOT geo-block).
    for sid, body in [
        ("alpaca", '{"message":"subscription does not permit querying recent SIP data"}'),
        ("sharadar", '{"quandl_error":{"code":"QEPx04","message":"Not subscribed"}}'),
        ("databento", '{"detail":"Dataset entitlement required"}'),
    ]:
        err = network.status_error(sid, 403, body)
        assert err.code == "forbidden" and (err.details or {}).get("reason") == "unsubscribed"
        assert admin.unreachable_of(err) == ("unsubscribed", 403)

    # Paid source 403 rejection persists across restarts keyed by secret digest, and panel._configure probes before switching.
    async def scenario():
        class Paid403Source(source_base.Source):
            id = "alpaca"
            descriptor = {
                "name": "Alpaca", "sourceIds": ["alpaca"], "kinds": ["bars"], "assetClasses": ["equity"],
                "credentials": "required", "paid": True, "supports": ["history", "configure"],
                "settings": [{"name": "keyId", "label": "Key", "type": "string", "secret": True, "required": True}],
            }
            secret_settings = ("keyId",)

            async def describe(self, source_id):
                return source_base.coverage([source_base.row({"markets": ["US"]}, "bars", [("1d", "2016-01-01", 1000)])],
                                            concurrency=1, rpm=60)

            async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
                raise network.status_error("alpaca", 403, '{"message":"forbidden."}')

        market = Market(None, tmp_path, sources=[])
        src = Paid403Source(market)
        market.registry.add(src)
        await market.registry.refresh("alpaca")
        res = await market.panel.call({"op": "configure", "source": "alpaca", "settings": {"keyId": "bad-key"}})
        assert res["test"]["unreachable"] == "key_rejected"
        assert market.registry.entry("alpaca").rejected == "unauthorized"
        assert not market.registry.usable(market.registry.entry("alpaca"))
        assert market.admin.switching is None  # did not trigger switch on rejected key!
        await market.close()

        # Reopen with the same persisted secret -> rejection is restored on boot!
        market2 = Market(None, tmp_path, sources=[])
        src2 = Paid403Source(market2)
        market2.registry.add(src2)
        market2._secrets["source:alpaca:keyId"] = "bad-key"
        await market2.start(load_catalogs=False)
        assert market2.registry.entry("alpaca").rejected == "unauthorized"
        assert not market2.registry.usable(market2.registry.entry("alpaca"))
        # Changing the secret clears persisted rejection on next boot.
        market2._secrets["source:alpaca:keyId"] = "different-key"
        await src2.load_secrets("alpaca")
        market2.registry.restore_rejected("alpaca")
        assert market2.registry.entry("alpaca").rejected is None
        await market2.close()

    run(scenario())


def test_review_wave1_live_upstream_attach_and_aux_session_retry_reset(tmp_path):
    async def scenario():
        market = Market(None, tmp_path, sources=[])
        inst_id = market.identity.upsert_contracts("binance", [_contract("binance", "swap", "1")])[0]
        rec = market.identity.record(inst_id)
        from vocabulary.instruments import MarketInstrument, market_data_series, ohlcv_series

        # 1. Upstream.attach resets stale "failed" state when restarting a done task during grace period.
        series = ohlcv_series(MarketInstrument.from_wire(rec), "1m")
        plan = market.data.plan(rec, series, None)
        upstream = live.Upstream(market.sessions, ("k",), "binance", rec, plan, "production")
        upstream.state, upstream.problem, upstream.subscribed = "failed", {"code": "forbidden"}, True
        upstream.run = AsyncMock()
        upstream.write_loop = AsyncMock()
        seen_statuses: list[tuple[str, dict | None]] = []

        class FakeSession:
            def set_status(self, status, problem=None):
                seen_statuses.append((status, problem))

        await upstream.attach(FakeSession())
        assert seen_statuses[0] == ("connecting", None)
        assert upstream.state == "connecting" and upstream.problem is None
        await upstream.stop()

        # 2. Failed AuxSession teardown clears entry.failed and stored region refusals.
        class StubVenue(source_base.Source):
            id = "binance"
            descriptor = {
                "name": "Binance", "sourceIds": ["binance"], "kinds": ["funding_rate"], "assetClasses": ["crypto"],
                "credentials": "none", "paid": False, "supports": ["history", "live"], "settings": [],
            }

            async def describe(self, source_id):
                return source_base.coverage([source_base.row({"venues": ["binance"]}, "funding_rate", live="realtime")],
                                            concurrency=1, rpm=60)

        market.registry.add(StubVenue(market))
        await market.registry.refresh("binance")
        market.registry.entry("binance").failed = {"code": "forbidden", "status": 451}
        aux_series = market_data_series(MarketInstrument.from_wire(rec), "funding_rate", timeframe="8h")
        aux_key = SeriesKey(inst_id, "funding_rate", aux_series.priceBasis, aux_series.sessionScope, aux_series.timeframe)
        day = ns_of_date("2025-01-02")
        market.store.write(aux_key, {}, unavailable=[(day, day + DAY_NS, day + 2 * DAY_NS, {"code": "forbidden", "status": 451})], source="binance")
        assert market.store.pointer(aux_key)["unavailable"]
        dead_aux = SimpleNamespace(state="failed", source_id="binance", end=AsyncMock())
        session_key = (aux_series.seriesId, "production", 0)
        market.sessions.sessions[session_key] = dead_aux
        from modules.market.backend import live_aux

        orig_begin = live_aux.AuxSession.begin
        live_aux.AuxSession.begin = AsyncMock()
        try:
            await market.sessions._session({"instrument": rec, "series": aux_series.to_dict()})
        finally:
            live_aux.AuxSession.begin = orig_begin
        assert market.registry.entry("binance").failed is None
        assert market.store.pointer(aux_key)["unavailable"] == []
        await market.close()

    run(scenario())


def test_review_wave1_market_prefixed_fx_hk_cn_codes_and_search(tmp_path):
    assert codes.parse_typed("FX:USDCNY=X") == ("FX", "CNY=X")
    assert codes.parse_typed("FX:USDJPY=X") == ("FX", "JPY=X")
    assert codes.parse_typed("HK:700.HK") == ("HK", "00700.HK")
    assert codes.parse_typed("CN:600519") == ("CN", "600519.SH")

    async def scenario():
        market = Market(None, tmp_path, sources=[])
        market.identity.upsert_listings("FX", [{"code": "CNY=X", "name": "USD/CNY", "assetClass": "fx", "calendarId": "24_5"}], source="test")
        market.identity.upsert_listings("HK", [{"code": "00700.HK", "name": "Tencent", "assetClass": "equity", "calendarId": "XHKG"}], source="test")
        market.identity.upsert_listings("CN", [{"code": "600519.SH", "name": "Moutai", "assetClass": "equity", "calendarId": "XSHG"}], source="test")

        for typed, expected in [("FX:USDCNY=X", "CNY=X"), ("HK:700.HK", "00700.HK"), ("CN:600519", "600519.SH")]:
            resolved = await market.instruments.resolve({"text": typed})
            assert resolved["instrument"]["symbol"] == expected
            searched = await market.instruments.search({"query": typed})
            assert any(r["instrument"]["symbol"] == expected for r in searched["results"]), (typed, searched)
        await market.close()

    run(scenario())


def test_review_wave1_blank_oi_rows_and_ratios_canonical_validation(tmp_path):
    from modules.market.backend.sources import binance_files

    # Blank open_interest rows in Binance daily metrics CSV are dropped rather than aborting the day.
    csv_rows = [
        ["2025-01-02 00:00:00", "BTCUSDT", "", "", "1.2", "1.3", "1.4", "1.5"],
        ["2025-01-02 00:05:00", "BTCUSDT", "100.0", "5000000.0", "1.2", "1.3", "1.4", "1.5"],
    ]
    oi_cols = binance_files._metric_columns(csv_rows, "open_interest")
    assert len(oi_cols["time"]) == 1 and oi_cols["value"][0] == pytest.approx(100.0)

    # All 4 RATIOS capabilities reject NaN before writing to disk.
    store = SeriesStore(tmp_path)
    day = ns_of_date("2025-01-02")
    for cap in ("top_trader_account_ratio", "top_trader_position_ratio", "long_short_account_ratio", "taker_volume"):
        key = SeriesKey("vi1_" + "2" * 32, cap, "last", "continuous", "5m")
        with pytest.raises(MarketError):
            store.write(key, {"time": np.asarray([day], np.int64), "ratio": np.asarray([np.nan])}, source="binance")
        store.write(key, {"time": np.asarray([day], np.int64), "ratio": np.asarray([1.25])}, source="binance")
        assert store.read(key)["ratio"][0] == pytest.approx(1.25)
