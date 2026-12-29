"""Unit tests for Chart Derivatives category, ratio suffixes, and native Book Imbalance (C1, Part B.1, B.2)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError

from modules.chart.backend.alert_health import validate_latest_indicators
from modules.chart.backend.derived import PRICE_SUFFIXES, SUFFIXES, derived_of, suffix_label
from modules.chart.backend.orderflow import (
    NATIVE_OUTPUTS,
    NATIVE_SPECS,
    is_native_builtin,
    native_catalog_entry,
)
from modules.chart.backend.orderflow_book import (
    OrderBookImbalanceSession,
    bucket_imbalance_to_bars,
    compute_book_imbalance,
    extract_imbalance_points,
    parse_book_levels,
)
from modules.chart.backend.pine import preflight, worker
from modules.chart.backend.pine.engine import series_unavailable
from vocabulary.instruments import MarketInstrument

BUILTIN_DIR = Path(__file__).resolve().parents[3] / "modules" / "chart" / "backend" / "builtin"


def _binance_perp_wire() -> dict:
    return MarketInstrument(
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
        currency="USDT",
    ).wire_dict()


def test_derivatives_builtins_category_preflight_and_pynecore_describe() -> None:
    expected_derivatives = (
        "funding_rate",
        "derivatives_basis",
        "open_interest",
        "long_short_account_ratio",
        "top_trader_ratio",
        "taker_buy_sell_ratio",
    )
    for name in expected_derivatives:
        src_path = BUILTIN_DIR / f"{name}.py"
        assert src_path.is_file(), f"Missing builtin {name}.py"
        src = src_path.read_text(encoding="utf-8")
        assert "CATEGORY = 'Derivatives'" in src
        result = preflight.check_ast(src_path)
        assert result.error is None, f"Preflight error in {name}.py: {result.error}"
        described = worker.describe(src_path, None)
        assert described["title"]
        assert described["overlay"] is False


def test_derived_ratio_suffixes_and_error_labels() -> None:
    assert SUFFIXES["_LSAR"] == ("long_short_account_ratio", "ratio", False)
    assert SUFFIXES["_TTAR"] == ("top_trader_account_ratio", "ratio", False)
    assert SUFFIXES["_TTPR"] == ("top_trader_position_ratio", "ratio", False)
    assert SUFFIXES["_TVR"] == ("taker_volume", "ratio", False)
    for suffix in (*SUFFIXES, *PRICE_SUFFIXES):
        sym = f"BINANCE:BTC/USDT:USDT{suffix}"
        assert derived_of(sym) == ("BINANCE:BTC/USDT:USDT", suffix)
        label = suffix_label(suffix)
        assert label and label != suffix
        msg = series_unavailable(sym, "1h", "no history")
        assert "BINANCE:BTC/USDT:USDT" in msg
        assert suffix not in msg


def test_native_outputs_single_source_of_truth_and_alert_validation() -> None:
    assert set(NATIVE_OUTPUTS) == set(NATIVE_SPECS)
    assert NATIVE_OUTPUTS["book_imbalance"] == ("imbalance",)

    class FakeCatalog:
        async def describe(self, ref: dict) -> dict:
            return native_catalog_entry(ref)

    valid_cond = [{
        "left": {"kind": "indicator", "definition": {"source": "builtin", "id": "book_imbalance"}, "output": "imbalance"},
    }]
    asyncio.run(validate_latest_indicators(FakeCatalog(), valid_cond))  # type: ignore[arg-type]

    invalid_cond = [{
        "left": {"kind": "indicator", "definition": {"source": "builtin", "id": "book_imbalance"}, "output": "bogus"},
    }]
    with pytest.raises(ContractError) as exc_info:
        asyncio.run(validate_latest_indicators(FakeCatalog(), invalid_cond))  # type: ignore[arg-type]
    assert exc_info.value.code == "invalid_input"

    heatmap_invalid = [{
        "left": {"kind": "indicator", "definition": {"source": "builtin", "id": "liquidity_heatmap"}, "output": "any"},
    }]
    with pytest.raises(ContractError) as hm_exc:
        asyncio.run(validate_latest_indicators(FakeCatalog(), heatmap_invalid))  # type: ignore[arg-type]
    assert hm_exc.value.code == "invalid_input"


def test_book_imbalance_math_and_bucketing() -> None:
    assert is_native_builtin({"source": "builtin", "id": "book_imbalance"})
    entry = native_catalog_entry({"source": "builtin", "id": "book_imbalance"})
    assert entry["overlay"] is False
    assert NATIVE_SPECS["book_imbalance"]["category"] == "Order flow"
    assert entry["digest"].startswith("native:book_imbalance:")

    payload = json.dumps({
        "bids": [[99.0, 1.5], [100.0, 2.5], [98.0, 10.0]],
        "asks": [[102.0, 1.0], [101.0, 1.0], [103.0, 5.0]],
    })
    bids, asks = parse_book_levels(payload)
    # Sorted best-first: bids desc, asks asc
    assert bids[0] == (100.0, 2.5)
    assert asks[0] == (101.0, 1.0)
    # Top 2 levels: bid=4.0, ask=2.0 -> (4 - 2) / 6 = 1/3
    assert compute_book_imbalance(bids, asks, depth_levels=2) == pytest.approx(1.0 / 3.0)
    # Top 1 level: bid=2.5, ask=1.0 -> (2.5 - 1.0) / 3.5 = 3/7
    assert compute_book_imbalance(bids, asks, depth_levels=1) == pytest.approx(1.5 / 3.5)
    assert compute_book_imbalance([], [], depth_levels=10) is None

    # Extract & bucket across two 5m bars with multiple 1m snapshots
    t0 = 1_700_000_000_000
    cols = {
        "time": [str((t0 + 60_000) * 1_000_000), str((t0 + 120_000) * 1_000_000), str((t0 + 360_000) * 1_000_000)],
        "levels": [
            json.dumps({"bids": [[100, 3]], "asks": [[101, 1]]}),   # +0.5
            json.dumps({"bids": [[100, 1]], "asks": [[101, 3]]}),   # -0.5 -> bar 0 mean = 0.0
            json.dumps({"bids": [[100, 3]], "asks": [[101, 1]]}),   # +0.5 -> bar 1 mean = +0.5
        ],
    }
    pts = dict(extract_imbalance_points(cols, depth_levels=10))
    bar_times = [t0, t0 + 300_000]
    bar_closes = [t0 + 300_000, t0 + 600_000]
    vals = bucket_imbalance_to_bars(pts, bar_times, bar_closes, 300_000)
    assert vals[0] == pytest.approx(0.0)
    assert vals[1] == pytest.approx(0.5)
    # Replay cutoff hides snapshots after cutoff
    replay_vals = bucket_imbalance_to_bars(pts, bar_times, bar_closes, 300_000, cutoff_ms=t0 + 200_000)
    assert replay_vals[0] == pytest.approx(0.0)
    assert replay_vals[1] is None


def test_book_imbalance_session_live_replay_coalescing_and_isolation() -> None:
    t0 = 1_700_000_100_000  # aligned on 5m boundary
    t0 = (t0 // 300_000) * 300_000
    t1 = t0 + 300_000
    emitted: list[dict] = []

    class FakeClient:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def read_series(self, req: dict) -> dict:
            self.calls.append(req)
            start_ms = int(req["start"]) // 1_000_000
            before_ms = int(req["before"]) // 1_000_000
            all_rows = [
                (t0 - 300_000, json.dumps({"bids": [[100, 3]], "asks": [[101, 1]]})),  # +0.5 (older bar)
                (t0, json.dumps({"bids": [[100, 4]], "asks": [[101, 1]]})),            # +0.6
                (t1, json.dumps({"bids": [[100, 1]], "asks": [[101, 4]]})),            # -0.6
            ]
            filtered = [(ts, lv) for ts, lv in all_rows if start_ms <= ts < before_ms]
            return {
                "columns": {
                    "time": [str(ts * 1_000_000) for ts, _ in filtered],
                    "levels": [lv for _, lv in filtered],
                },
                "hasMoreBefore": False,
            }

    class FakeCtx:
        def __init__(self) -> None:
            self.subscribed = False

        async def subscribe(self, topic: str, params: dict):
            self.subscribed = True
            raise AssertionError("Replay and historical windows must never open a live order_book subscription")

    inst_wire = _binance_perp_wire()
    fake_client = FakeClient()
    fake_ctx = FakeCtx()
    raw = SimpleNamespace(
        key="k1",
        instrument=inst_wire,
        series={"timeframe": "5m"},
        columns={"time": [t0], "closeTime": [t1]},
        all={"time": [t0, t1], "closeTime": [t1, t1 + 300_000]},
        forming=None,
        projected=False,
        replay=True,
        has_more_after=False,
        at=t1 - 1,
        hub=SimpleNamespace(market=SimpleNamespace(client=fake_client, ctx=fake_ctx)),
    )

    session = OrderBookImbalanceSession(raw, raw, {"levels": 5}, emitted.append)
    # Appending before initial replace must be ignored (no append before replace)
    session.on_bar_appended(1)
    assert emitted == []

    asyncio.run(session.run())
    assert fake_ctx.subscribed is False
    assert emitted[-1]["op"] == "replace"
    assert emitted[-1]["values"]["imbalance"] == [pytest.approx(0.6)]

    # Replay developing bar (advance_to) updates via on_forming respecting raw.at
    raw.forming = {"time": t1, "closeTime": t1 + 60_000}
    raw.forming_seq = 2
    raw.at = t1 + 30_000
    session.on_forming()
    assert emitted[-1]["op"] == "update"
    assert emitted[-1]["time"] == [t1]
    assert emitted[-1]["values"]["imbalance"] == [pytest.approx(-0.6)]

    # Step replay forward by 1 bar
    raw.forming = None
    raw.columns["time"].append(t1)
    raw.columns["closeTime"].append(t1 + 300_000)
    raw.at = t1 + 300_000 - 1
    session.on_bar_appended(1)
    assert emitted[-1]["op"] == "append"
    assert emitted[-1]["values"]["imbalance"] == [pytest.approx(-0.6)]

    # Live stream high-frequency ticks coalesce into 1m buckets and average cleanly on a 5m forming bar
    raw.replay = False
    t2 = t1 + 300_000
    raw.forming = {"time": t2, "closeTime": t2 + 300_000}
    raw.forming_seq = 7
    # Minute 0 inside forming 5m bar: two rapid ticks -> coalesced to single minute entry (+0.8)
    session.handle_stream_item({
        "type": "update",
        "row": {"time": str((t2 + 1_000) * 1_000_000), "bids": [[100, 1]], "asks": [[101, 1]]},
    })
    session.handle_stream_item({
        "type": "update",
        "row": {"time": str((t2 + 5_000) * 1_000_000), "bids": [[100, 9]], "asks": [[101, 1]]},  # +0.8
    })
    assert emitted[-1]["op"] == "update"
    assert emitted[-1]["seq"] == 7
    assert emitted[-1]["values"]["imbalance"] == [pytest.approx(0.8)]
    # Minute 1 inside same 5m bar: tick with -0.2 -> running 5m mean = (0.8 + -0.2) / 2 = +0.3
    session.handle_stream_item({
        "type": "update",
        "row": {"time": str((t2 + 65_000) * 1_000_000), "bids": [[100, 2]], "asks": [[101, 3]]},  # -0.2
    })
    assert t2 in session.points and (t2 + 60_000) in session.points
    assert (t2 + 1_000) not in session.points and (t2 + 5_000) not in session.points
    assert emitted[-1]["values"]["imbalance"] == [pytest.approx(0.3)]

    # When forming is None, live update must NOT overwrite the last closed bar
    raw.forming = None
    before_len = len(emitted)
    session.handle_stream_item({
        "type": "update",
        "row": {"time": str((t2 + 125_000) * 1_000_000), "bids": [[100, 9]], "asks": [[101, 1]]},
    })
    assert len(emitted) == before_len

    # Scroll-left backfill loads older snapshots and re-emits replace
    async def _test_backfill() -> None:
        raw.columns["time"].insert(0, t0 - 300_000)
        raw.columns["closeTime"].insert(0, t0)
        session.on_replaced()
        assert session._backfill_task is not None
        await session._backfill_task
        assert emitted[-1]["op"] == "replace"
        assert emitted[-1]["values"]["imbalance"][0] == pytest.approx(0.5)

    asyncio.run(_test_backfill())


def test_book_imbalance_historical_window_projected_and_unsupported_error() -> None:
    t0 = 1_700_000_100_000
    t0 = (t0 // 60_000) * 60_000
    t1 = t0 + 60_000
    inst_wire = _binance_perp_wire()

    # 1. Historical window (has_more_after=True) must NOT subscribe to live order_book
    emitted_hist: list[dict] = []

    class NoSubCtx:
        async def subscribe(self, topic: str, params: dict):
            raise AssertionError("Historical window must never subscribe live")

    class EmptyClient:
        async def read_series(self, req: dict) -> dict:
            return {"columns": {"time": [], "levels": []}, "hasMoreBefore": False}

    hist_raw = SimpleNamespace(
        key="k-hist",
        instrument=inst_wire,
        series={"timeframe": "1m"},
        columns={"time": [t0], "closeTime": [t1]},
        forming=None,
        projected=False,
        replay=False,
        has_more_after=True,
        hub=SimpleNamespace(market=SimpleNamespace(client=EmptyClient(), ctx=NoSubCtx())),
    )
    hist_sess = OrderBookImbalanceSession(hist_raw, hist_raw, {"levels": 5}, emitted_hist.append)
    asyncio.run(hist_sess.run())
    assert emitted_hist[-1]["op"] == "replace"
    assert emitted_hist[-1]["values"]["imbalance"] == [None]

    # 2. Live chart on unsupported symbol must emit op="error" WITHOUT a premature all-None replace
    emitted_err: list[dict] = []

    class UnsupportedCtx:
        async def subscribe(self, topic: str, params: dict):
            raise ContractError("unsupported", "No order_book for symbol")

    live_raw = SimpleNamespace(
        key="k-unsup",
        instrument=inst_wire,
        series={"timeframe": "1m"},
        columns={"time": [t0], "closeTime": [t1]},
        forming=None,
        projected=False,
        replay=False,
        has_more_after=False,
        hub=SimpleNamespace(market=SimpleNamespace(client=EmptyClient(), ctx=UnsupportedCtx())),
    )
    err_sess = OrderBookImbalanceSession(live_raw, live_raw, {"levels": 5}, emitted_err.append)
    asyncio.run(err_sess.run())
    assert len(emitted_err) == 1
    assert emitted_err[0]["op"] == "error"
    assert emitted_err[0]["code"] == "unsupported"

    # 3. Projected brick chart maps snapshots via real raw bars + sourceTime, emitting display timestamps
    emitted_proj: list[dict] = []
    proj_feed = SimpleNamespace(
        key="k-renko",
        projected=True,
        columns={
            "time": [t0 + 1, t0 + 2, t0 + 3],          # synthetic brick timestamps
            "sourceTime": [t0, t0, t1],               # two bricks from raw bar t0, one from t1
            "closeTime": [t1, t1, t1 + 60_000],
        },
        forming=None,
    )
    proj_raw = SimpleNamespace(
        key="k-raw",
        instrument=inst_wire,
        series={"timeframe": "1m"},
        columns={"time": [t0, t1], "closeTime": [t1, t1 + 60_000]},
        forming=None,
        projected=False,
        replay=False,
        has_more_after=True,
        hub=None,
    )
    proj_sess = OrderBookImbalanceSession(proj_feed, proj_raw, {"levels": 5}, emitted_proj.append)
    proj_sess.points = {t0: 0.5, t1: -0.25}
    proj_sess.emit_replace()
    assert emitted_proj[-1]["time"] == [t0 + 1, t0 + 2, t0 + 3]
    assert emitted_proj[-1]["values"]["imbalance"] == [pytest.approx(0.5), pytest.approx(0.5), pytest.approx(-0.25)]
