"""Reference series use the public Market series contract and preserve exact bar-time alignment."""
from __future__ import annotations

import pandas as pd
import pytest
from talyx_sdk import ContractError
from test_quant_market2_inputs import stock

from modules.quant.backend import market_inputs as M
from modules.quant.backend import strategy_inputs
from modules.quant.backend.freeze_store import DataFreezeStore
from vocabulary.instruments import MarketInstrument


def test_reference_series_are_explicit_and_join_by_bar_time(tmp_path):
    instrument = stock()
    series = [M.price_series(instrument, "1d", False, price_basis=basis) for basis in ("last", "mark", "index")]
    assert len({item["seriesId"] for item in series}) == 3
    assert all(item["adjustment"] == "raw" for item in series)

    perp = MarketInstrument(
        identityVersion=2,
        instrumentId="vi2_" + "e" * 32,
        venueId="okx",
        symbol="BTC/USDT:USDT",
        displaySymbol="BTC/USDT:USDT",
        marketType="swap",
        contractOrientation="linear",
        assetClass="crypto",
        calendarId="24_7",
        currency="USDT",
        base="BTC",
        quote="USDT",
        settle="USDT",
        contractSize="0.01",
        adjustmentEligible=False,
    ).to_dict()
    open_ms = int(pd.Timestamp("2024-01-02T00:00:00Z").value // 1_000_000)
    close_ms = int(pd.Timestamp("2024-01-03T00:00:00Z").value // 1_000_000)
    bars = pd.DataFrame({
        "time": [open_ms],
        "openAt": [open_ms],
        "closeAt": [close_ms],
        "knownAt": [close_ms],
        "sessionDate": ["2024-01-02"],
        "label": [open_ms],
        "instrumentId": [perp["instrumentId"]],
        "column": ["BTC/USDT:USDT"],
        "open": [100.0],
        "high": [101.0],
        "low": [99.0],
        "close": [100.0],
        "volume": [1000.0],
        "turnover": [100_000.0],
        "mp": [1.0],
        "mv": [1.0],
    })
    info = {
        "annualization": 365,
        "dailyAnnualization": 365,
        "barAnnualization": 365,
        "instruments": [{**perp, "column": "BTC/USDT:USDT", "timezone": "UTC", "dayStart": "00:00"}],
        "calendars": {"24_7": {"timezone": "UTC", "dayStart": "00:00", "sessions": {"2024-01-02": [open_ms, close_ms]}, "breaks": {}}},
    }
    store = DataFreezeStore(tmp_path)
    try:
        good_mark = {"kind": "mark", "byInstrument": {perp["instrumentId"]: [
            {"time": open_ms, "open": 97.0, "high": 97.0, "low": 97.0, "close": 97.0},
        ]}}
        fid = store.write_freeze(
            fingerprint_payload={"ref": "good"}, timeframe="1d", start_date="2024-01-02", end_date="2024-01-02",
            bars=bars, info=info, extras={"mark": good_mark},
        )["freezeId"]
        md, _, _ = strategy_inputs.load_market_data_from_freeze(store, fid, {"exchange": {"stopTrigger": "mark"}})
        assert md.mark_close[0, 0] == pytest.approx(97.0)

        bad_mark = {"kind": "mark", "byInstrument": {perp["instrumentId"]: [
            {"time": open_ms + 1, "open": 97.0, "high": 97.0, "low": 97.0, "close": 97.0},
        ]}}
        fid_bad = store.write_freeze(
            fingerprint_payload={"ref": "bad"}, timeframe="1d", start_date="2024-01-02", end_date="2024-01-02",
            bars=bars, info=info, extras={"mark": bad_mark},
        )["freezeId"]
        with pytest.raises(ContractError, match="mark prices do not cover"):
            strategy_inputs.load_market_data_from_freeze(store, fid_bad, {"exchange": {"stopTrigger": "mark"}})
    finally:
        store.close()
