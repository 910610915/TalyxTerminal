"""Market bars nullable/orderflow columns, grouping, split adjustments, and CFD instrument terms."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest
from talyx_sdk.columns import TextColumn

from modules.market.backend import bars
from modules.market.backend import bars as market_bars
from modules.market.backend import models as market_models
from modules.market.backend import public_results as market_results
from modules.market.backend.common import DAY_NS, NS
from modules.market.backend.store import SeriesKey, SeriesStore
from vocabulary.python.types import Bar as VocabBar
from vocabulary.python.types import BarColumns as VocabBarColumns

REPO = Path(__file__).resolve().parents[3]


def test_bars_nullable_columns_fast_wire_old_parquet_group_and_adjust(tmp_path):
    vb = VocabBar(
        seriesId="vs1_test",
        time="1704067200000000000",
        timeUnit="ns",
        closed=True,
        open="10",
        high="12",
        low="9",
        close="11",
        volume="100",
        turnover="1100",
        buyVolume="60",
        sellVolume="40",
        delta="20",
        poc="10.5",
    )
    assert vb.turnover.root == "1100" and vb.poc.root == "10.5"
    vbc = VocabBarColumns(
        time=["1704067200000000000"],
        closeTime=["1704067260000000000"],
        open=["10"],
        high=["12"],
        low=["9"],
        close=["11"],
        volume=["100"],
        turnover=[None],
        buyVolume=["60"],
        sellVolume=["40"],
        delta=["20"],
        poc=[None],
    )
    assert vbc.turnover == [None]

    base_t = 1704067200 * 10**9
    six_col = {
        "time": np.array([base_t, base_t + 60 * 10**9], dtype=np.int64),
        "close_time": np.array([base_t + 60 * 10**9, base_t + 120 * 10**9], dtype=np.int64),
        "open": np.array([10.0, 11.0], dtype=np.float64),
        "high": np.array([12.0, 13.0], dtype=np.float64),
        "low": np.array([9.0, 10.0], dtype=np.float64),
        "close": np.array([11.0, 12.0], dtype=np.float64),
        "volume": np.array([100.0, 200.0], dtype=np.float64),
        "turnover": np.array([1100.0, np.nan], dtype=np.float64),
    }
    wire_fast = market_bars.to_wire(six_col, encoded=True)
    assert isinstance(wire_fast["open"], TextColumn)
    assert isinstance(wire_fast["turnover"], TextColumn)
    wire_plain = market_bars.to_wire(six_col, encoded=False)
    assert wire_plain["turnover"] == ["1100", None]

    store = SeriesStore(tmp_path / "store")
    key = SeriesKey(instrument_id="vi2_test", capability="ohlcv", price_basis="last", session_scope="regular", timeframe="1d")
    day1 = int(datetime(2024, 1, 2, tzinfo=UTC).timestamp()) * 10**9
    day2 = int(datetime(2025, 1, 2, tzinfo=UTC).timestamp()) * 10**9
    old_5col = {
        "time": np.array([day1], dtype=np.int64),
        "close_time": np.array([day1 + 86400 * 10**9], dtype=np.int64),
        "open": np.array([10.0]),
        "high": np.array([11.0]),
        "low": np.array([9.5]),
        "close": np.array([10.5]),
        "volume": np.array([1000.0]),
    }
    new_6col = {
        "time": np.array([day2], dtype=np.int64),
        "close_time": np.array([day2 + 86400 * 10**9], dtype=np.int64),
        "open": np.array([20.0]),
        "high": np.array([21.0]),
        "low": np.array([19.5]),
        "close": np.array([20.5]),
        "volume": np.array([2000.0]),
        "turnover": np.array([41000.0]),
    }
    store.write(key, old_5col, source="test")
    store.write(key, new_6col, source="test")
    combined = store.read(key, day1, day2 + 86400 * 10**9)
    assert len(combined["time"]) == 2
    assert np.isnan(combined["turnover"][0])
    assert combined["turnover"][1] == pytest.approx(41000.0)

    mixed = {
        "time": np.array([base_t, base_t + 60 * 10**9], dtype=np.int64),
        "close_time": np.array([base_t + 60 * 10**9, base_t + 120 * 10**9], dtype=np.int64),
        "open": np.array([10.0, 11.0]),
        "high": np.array([12.0, 13.0]),
        "low": np.array([9.0, 10.0]),
        "close": np.array([11.0, 12.0]),
        "volume": np.array([100.0, 200.0]),
        "turnover": np.array([1100.0, np.nan]),
        "poc": np.array([10.5, 11.5]),
    }
    keys = np.array([base_t, base_t], dtype=np.int64)
    closes = np.array([base_t + 120 * 10**9, base_t + 120 * 10**9], dtype=np.int64)
    grouped_incomplete = market_bars.group(mixed, keys, closes)
    assert np.isnan(grouped_incomplete["turnover"][0])
    assert np.isnan(grouped_incomplete["poc"][0])

    complete = {**mixed, "turnover": np.array([1100.0, 2400.0])}
    grouped_complete = market_bars.group(complete, keys, closes)
    assert grouped_complete["turnover"][0] == pytest.approx(3500.0)

    adj_in = {
        **complete,
        "buyVolume": np.array([60.0, 120.0]),
        "sellVolume": np.array([40.0, 80.0]),
        "delta": np.array([20.0, 40.0]),
    }
    split_time = np.array([base_t + 60 * 10**9], dtype=np.int64)
    adjusted = market_bars.adjust(adj_in, split_time, np.array([2.0]), np.array([1.0]), "split", "latest")
    assert adjusted["turnover"][0] == pytest.approx(1100.0)
    assert adjusted["poc"][0] == pytest.approx(5.25)
    assert adjusted["buyVolume"][0] == pytest.approx(120.0)
    assert adjusted["sellVolume"][0] == pytest.approx(80.0)
    assert adjusted["delta"][0] == pytest.approx(40.0)


def test_instrument_terms_cfd_model_and_generated_contract():
    cfd = market_models.CfdExecutionMaterial(
        contractSize="100000",
        point="0.00001",
        digits=5,
        tickSize="0.00001",
        tickValue="1.0",
        volumeMin="0.01",
        volumeStep="0.01",
        volumeMax="100",
        currencyBase="EUR",
        currencyProfit="USD",
        currencyMargin="EUR",
        calcMode="forex",
        swapMode="points",
        swapLong="-5.2",
        swapShort="1.8",
        swapRollover3Days=3,
        marginRate="0.01",
    )
    terms = market_results.InstrumentTerms(
        instrumentId="vi1_test",
        symbol="mt5:MetaQuotes-Demo:EURUSD",
        fees=None,
        minQuantity="0.01",
        quantityIncrement="0.01",
        quantityUnit="lots",
        contractMultiplier="100000",
        priceIncrement="0.00001",
        unavailable={},
        cfd=cfd,
    )
    assert terms.cfd is not None and terms.cfd.contractSize == "100000"
    contract = json.loads((REPO / "modules/market/public/contract.json").read_text(encoding="utf-8"))
    defs_text = json.dumps(contract["$defs"])
    assert "CfdExecutionMaterial" in defs_text and "swapRollover3Days" in defs_text


def test_bars_group_orderflow_nan_rule_and_adjust_unadjust_all_columns():
    t0 = int(datetime(2026, 2, 2, 10, 0, tzinfo=UTC).timestamp()) * NS
    t1 = t0 + 60 * NS
    keys = np.asarray([t0, t0], dtype=np.int64)
    closes = np.asarray([t0 + 300 * NS, t0 + 300 * NS], dtype=np.int64)

    # Sub-bar with volume > 0 and NaN orderflow MUST produce NaN (never treat NaN as 0)
    cols_incomplete = {
        "time": np.asarray([t0, t1], dtype=np.int64),
        "open": np.asarray([10.0, 10.5]),
        "high": np.asarray([10.8, 11.0]),
        "low": np.asarray([9.8, 10.2]),
        "close": np.asarray([10.5, 10.9]),
        "volume": np.asarray([100.0, 50.0]),
        "buyVolume": np.asarray([60.0, np.nan]),
        "sellVolume": np.asarray([40.0, np.nan]),
        "delta": np.asarray([20.0, np.nan]),
    }
    g_inc = bars.group(cols_incomplete, keys, closes)
    assert np.isnan(g_inc["buyVolume"][0])
    assert np.isnan(g_inc["sellVolume"][0])
    assert np.isnan(g_inc["delta"][0])

    # Sub-bar with volume == 0 and NaN orderflow keeps the valid sub-bar's sum
    cols_zero_vol = {**cols_incomplete, "volume": np.asarray([100.0, 0.0])}
    g_zv = bars.group(cols_zero_vol, keys, closes)
    assert g_zv["buyVolume"][0] == pytest.approx(60.0)
    assert g_zv["sellVolume"][0] == pytest.approx(40.0)
    assert g_zv["delta"][0] == pytest.approx(20.0)

    # Without a volume column, any NaN sub-bar marks the group incomplete -> NaN
    cols_no_vol = {k: v for k, v in cols_incomplete.items() if k != "volume"}
    g_nv = bars.group(cols_no_vol, keys, closes)
    assert np.isnan(g_nv["buyVolume"][0])
    assert np.isnan(g_nv["sellVolume"][0])
    assert np.isnan(g_nv["delta"][0])

    # adjust() scales spread + poc + orderflow; unadjust_splits() inverses them cleanly preserving NaN
    ex = t1 + DAY_NS
    raw_bars = {
        "time": np.asarray([t0, t1], dtype=np.int64),
        "open": np.asarray([100.0, 102.0]),
        "high": np.asarray([104.0, 106.0]),
        "low": np.asarray([98.0, 100.0]),
        "close": np.asarray([102.0, 104.0]),
        "poc": np.asarray([101.0, np.nan]),
        "spread": np.asarray([0.20, np.nan]),
        "volume": np.asarray([1000.0, 2000.0]),
        "buyVolume": np.asarray([600.0, np.nan]),
        "sellVolume": np.asarray([400.0, np.nan]),
        "delta": np.asarray([200.0, np.nan]),
    }
    adj = bars.adjust(
        raw_bars,
        np.asarray([ex], dtype=np.int64),
        np.asarray([4.0]),
        np.asarray([1.0]),
        "split",
        "latest",
    )
    assert adj["close"][0] == pytest.approx(25.5)
    assert adj["poc"][0] == pytest.approx(25.25)
    assert np.isnan(adj["poc"][1])
    assert adj["spread"][0] == pytest.approx(0.05)
    assert np.isnan(adj["spread"][1])
    assert adj["buyVolume"][0] == pytest.approx(2400.0)
    assert adj["sellVolume"][0] == pytest.approx(1600.0)
    assert adj["delta"][0] == pytest.approx(800.0)
    assert np.isnan(adj["delta"][1])

    restored = bars.unadjust_splits(adj, np.asarray([ex], dtype=np.int64), np.asarray([4.0]))
    assert restored["close"][0] == pytest.approx(102.0)
    assert restored["poc"][0] == pytest.approx(101.0)
    assert np.isnan(restored["poc"][1])
    assert restored["spread"][0] == pytest.approx(0.20)
    assert np.isnan(restored["spread"][1])
    assert restored["volume"][0] == pytest.approx(1000.0)
    assert restored["buyVolume"][0] == pytest.approx(600.0)
    assert restored["sellVolume"][0] == pytest.approx(400.0)
    assert restored["delta"][0] == pytest.approx(200.0)
    assert np.isnan(restored["buyVolume"][1])
