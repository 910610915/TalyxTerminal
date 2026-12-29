"""Unit & contract-validated integration tests for Chart Native Derivatives Engine & Liquidation Heatmap.

Every mock Market aggregate payload is validated through Market's real Pydantic models
(``CryptoAggregateSeriesPage``, ``AggregateSessionItem1..4``). Covers all 5 native derivative
indicators (``open_interest``, ``funding_rate``, ``liquidation_flow``, ``realized_liquidations``,
``liquidation_heatmap``), shared ``native_base.py`` lifecycle/shutdown, and all CH-C1..C6 / H1..H7 fixes.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError

from modules.chart.backend.actions import _with_default_params
from modules.chart.backend.alert_health import _current_digest, validate_latest_indicators
from modules.chart.backend.derivatives import (
    DERIVATIVES_OUTPUTS,
    DERIVATIVES_SPECS,
    NativeDerivativesManager,
    _aggregate_timeframe,
    bounded_long_short_weights,
    compute_liquidation_heatmap,
    compute_price_grid_step,
    compute_realized_liquidation_profile,
    convert_funding_percent,
    derivative_definition,
    derivative_reads_view,
    is_native_derivative,
    liquidation_prices,
)
from modules.chart.backend.derivatives_parts import liquidation_flow as lf_mod
from modules.chart.backend.derivatives_parts import realized_liquidations as rl_mod
from modules.chart.backend.derived import SUFFIXES, derived_of
from modules.chart.backend.flows import ChartFlow, IndicatorBinding
from modules.chart.backend.orderflow import (
    NATIVE_OUTPUTS,
    NATIVE_SPECS,
    is_native_builtin,
    native_catalog_entry,
)
from modules.chart.backend.pine.engine import PineEngine
from modules.chart.backend.pine.indicators import Catalog, Pins
from modules.chart.backend.pine.visible import VIEW
from modules.chart.backend.streams import Outbox
from modules.market.backend.models.actions import (
    AggregateSessionItem1,
    AggregateSessionItem2,
    AggregateSessionItem3,
    AggregateSessionItem4,
    CryptoAggregateSeriesPage,
)
from vocabulary.instruments import MarketInstrument

MINUTE = 60_000
FIVE_MIN = 5 * MINUTE
T0 = 1_700_000_100_000 // FIVE_MIN * FIVE_MIN


def _ns(ms: int) -> str:
    return str(ms * 1_000_000)


def _validated_agg_page(**overrides) -> dict:
    """Build and strictly Pydantic-validate a Market CryptoAggregateSeriesPage."""
    base = {
        "coin": "BTC",
        "metric": "open_interest",
        "timeframe": "5m",
        "mode": "local_sum",
        "source": "local_sum",
        "sourceLabel": "Cross-venue sum",
        "includedVenues": ["binance", "okx", "bybit"],
        "includedVenueNames": ["Binance", "OKX", "Bybit"],
        "excludedVenues": [],
        "warnings": [],
        "statusText": None,
        "statusDetail": None,
        "remedy": None,
        "coveredSpans": [],
        "nextBefore": None,
        "columns": {"time": []},
    }
    base.update(overrides)
    return CryptoAggregateSeriesPage.model_validate(base).model_dump(mode="json")


def _validated_agg_replace(**page_overrides) -> dict:
    page = _validated_agg_page(**page_overrides)
    return AggregateSessionItem1.model_validate({"type": "replace", "page": page}).model_dump(mode="json")


def _validated_agg_append(columns: dict, revision: int = 1) -> dict:
    return AggregateSessionItem2.model_validate(
        {"type": "append", "columns": columns, "revision": revision}
    ).model_dump(mode="json")


def _validated_agg_update(row: dict, received_at_ms: int) -> dict:
    return AggregateSessionItem3.model_validate(
        {"type": "update", "row": row, "receivedAt": _ns(received_at_ms)}
    ).model_dump(mode="json")


def _validated_agg_status(state: str, since_ms: int, **extra) -> dict:
    return AggregateSessionItem4.model_validate(
        {"type": "status", "state": state, "since": _ns(since_ms), **extra}
    ).model_dump(mode="json")


def _perp_wire(
    venue_id: str = "binance",
    symbol: str = "BTC/USDT:USDT",
    base: str = "BTC",
    venue_name: str = "Binance",
    orientation: str = "linear",
    quote: str = "USDT",
) -> dict:
    return MarketInstrument(
        venueId=venue_id,
        venueName=venue_name,
        symbol=symbol,
        displaySymbol=symbol,
        marketType="swap",
        assetClass="crypto",
        base=base,
        quote=quote,
        settle=quote,
        contractOrientation=orientation,
        calendarId="24_7",
        currency=quote,
    ).wire_dict()


class _AsyncStream:
    def __init__(self, items: list[dict] | None = None):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False
        for item in items or ():
            self.queue.put_nowait(item)

    def push(self, item: dict) -> None:
        self.queue.put_nowait(item)

    def finish(self) -> None:
        self.queue.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.queue.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def close(self) -> None:
        self.closed = True
        self.queue.put_nowait(None)


async def _settle(steps: int = 20) -> None:
    for _ in range(steps):
        await asyncio.sleep(0)


def _make_feed(
    inst: dict,
    times: list[int],
    *,
    step: int = FIVE_MIN,
    timeframe: str = "5m",
    closes_px: list[float] | None = None,
    highs_px: list[float] | None = None,
    lows_px: list[float] | None = None,
    volumes: list[float | None] | None = None,
    replay: bool = False,
    at: int | None = None,
    has_more_after: bool = False,
    all_times: list[int] | None = None,
    price_format: dict | None = None,
    market=None,
) -> SimpleNamespace:
    close_times = [t + step for t in times]
    all_t = all_times if all_times is not None else list(times)
    all_c = [t + step for t in all_t]
    px = closes_px if closes_px is not None else [50_000.0] * len(times)
    hi = highs_px if highs_px is not None else [p + 100.0 for p in px]
    lo = lows_px if lows_px is not None else [p - 100.0 for p in px]
    vols = volumes if volumes is not None else [100.0] * len(times)
    ready = asyncio.Event()
    ready.set()
    feed = SimpleNamespace(
        key=f"{inst['instrumentId']}:{timeframe}",
        instrument=inst,
        series={"timeframe": timeframe, "seriesId": f"s:{timeframe}"},
        columns={
            "time": list(times),
            "closeTime": close_times,
            "open": list(px),
            "high": list(hi),
            "low": list(lo),
            "close": list(px),
            "volume": list(vols),
        },
        all={"time": all_t, "closeTime": all_c, "close": [50_000.0] * len(all_t)},
        forming=None,
        forming_seq=None,
        projected=False,
        replay=replay,
        at=at if at is not None else (close_times[-1] - 1 if close_times else T0),
        has_more_after=has_more_after,
        price_format=price_format or {"precision": 2, "minMove": 0.5},
        listeners=[],
        ready=ready,
        status=None,
        hub=SimpleNamespace(market=market),
    )
    feed.raw = feed
    return feed


def test_catalog_all_five_indicators_per_indicator_digests_and_declarative_unit(tmp_path: Path) -> None:
    assert set(NATIVE_OUTPUTS) == set(NATIVE_SPECS)
    all_five = ("open_interest", "funding_rate", "liquidation_flow", "realized_liquidations", "liquidation_heatmap")
    digests = set()
    for ind_id in all_five:
        ref = {"source": "builtin", "id": ind_id}
        assert is_native_builtin(ref)
        assert is_native_derivative(ref)
        assert ind_id in DERIVATIVES_SPECS
        assert ind_id in DERIVATIVES_OUTPUTS
        digests.add(derivative_definition(ref).digest)
    # Per-indicator digests (not one monolithic hash)
    assert len(digests) == len(all_five)
    assert NATIVE_OUTPUTS["realized_liquidations"] == ()
    assert NATIVE_OUTPUTS["liquidation_heatmap"] == ()
    assert DERIVATIVES_SPECS["realized_liquidations"]["visibleRange"] is True
    assert derivative_reads_view({"source": "builtin", "id": "realized_liquidations"}, {"rangeMode": "visible"}) is True
    assert derivative_reads_view({"source": "builtin", "id": "realized_liquidations"}, {"rangeMode": "lookback_bars"}) is False
    assert DERIVATIVES_SPECS["liquidation_heatmap"]["overlay"] is True

    # Declarative open_interest unit=["auto","coin","usd"], default="auto" (ZERO special-casing in _with_default_params!)
    oi_inputs = DERIVATIVES_SPECS["open_interest"]["inputs"]
    unit_inp = next(i for i in oi_inputs if i["id"] == "unit")
    assert unit_inp["default"] == "auto"
    assert unit_inp["options"] == ["auto", "coin", "usd"]
    assert _with_default_params(oi_inputs, {"scope": "aggregated"})["unit"] == "auto"
    assert _with_default_params(oi_inputs, {"scope": "aggregated", "unit": "coin"})["unit"] == "coin"
    assert _with_default_params(oi_inputs, {})["unit"] == "auto"

    # Catalog lists each indicator once, hides legacy Pine scripts, keeps _OI/_FR suffixes
    engine = PineEngine(tmp_path / "logs")
    catalog = Catalog(engine, tmp_path / "user")
    builtin_ids = [r["id"] for r in catalog.refs() if r["source"] == "builtin"]
    for ind_id in all_five:
        assert builtin_ids.count(ind_id) == 1
    assert SUFFIXES["_OI"] == ("open_interest", "value", True)
    assert SUFFIXES["_FR"] == ("funding_rate", "rate", False)
    assert derived_of("BINANCE:BTC/USDT:USDT_OI") == ("BINANCE:BTC/USDT:USDT", "_OI")

    # Alert digest & validation compatibility
    pins = Pins(catalog, tmp_path / "pins")
    for ind_id in ("open_interest", "funding_rate", "liquidation_flow"):
        ref = {"source": "builtin", "id": ind_id}
        assert _current_digest(pins, ref, {}) == f"native:{ind_id}"
        assert pins.pin(ref).startswith(f"native:{ind_id}:")

    valid_conditions = [
        {"left": {"kind": "indicator", "definition": {"source": "builtin", "id": "open_interest"}, "output": "Open Interest (close)"}},
        {"left": {"kind": "indicator", "definition": {"source": "builtin", "id": "funding_rate"}, "output": "Funding rate"}},
        {"left": {"kind": "indicator", "definition": {"source": "builtin", "id": "liquidation_flow"}, "output": "short_liq"}},
        {"left": {"kind": "indicator", "definition": {"source": "builtin", "id": "liquidation_flow"}, "output": "long_liq"}},
        {"left": {"kind": "indicator", "definition": {"source": "builtin", "id": "liquidation_flow"}, "output": "net_liq"}},
    ]
    asyncio.run(validate_latest_indicators(catalog, valid_conditions))

    # liquidation_heatmap & realized_liquidations have empty outputs -> rejected for alerts
    for visual_id in ("realized_liquidations", "liquidation_heatmap"):
        with pytest.raises(ContractError):
            asyncio.run(validate_latest_indicators(catalog, [{
                "left": {"kind": "indicator", "definition": {"source": "builtin", "id": visual_id}, "output": "any"},
            }]))


def test_sub_minute_timeframe_mapping_and_funding_conversions() -> None:
    # CH-C5: sub-minute timeframes NEVER map to 5m (always 1m)
    assert _aggregate_timeframe("1s") == "1m"
    assert _aggregate_timeframe("5s") == "1m"
    assert _aggregate_timeframe("15s") == "1m"
    assert _aggregate_timeframe("30s") == "1m"
    assert _aggregate_timeframe("1m") == "1m"
    assert _aggregate_timeframe("2m") == "1m"
    assert _aggregate_timeframe("3m") == "1m"
    assert _aggregate_timeframe("5m") == "5m"
    assert _aggregate_timeframe("10m") == "5m"
    assert _aggregate_timeframe("20m") == "15m"

    assert convert_funding_percent(0.0001, display="interval", interval_hours=1.0) == pytest.approx(0.01)
    assert convert_funding_percent(0.0001, display="8h", interval_hours=1.0) == pytest.approx(0.08)
    assert convert_funding_percent(0.0001, display="annual", interval_hours=1.0) == pytest.approx(87.6)
    assert convert_funding_percent(0.0001, display="8h", interval_hours=8.0) == pytest.approx(0.01)
    assert convert_funding_percent(0.0001, display="annual", interval_hours=8.0) == pytest.approx(10.95)
    assert convert_funding_percent(0.0001, display="annual", is_already_8h=True) == pytest.approx(10.95)


def test_open_interest_line_vs_candle_instrument_id_and_generic_status() -> None:
    async def main() -> None:
        inst = _perp_wire("binance", "BTC/USDT:USDT", "BTC", "Binance")
        t1 = T0 + FIVE_MIN
        t2 = T0 + 2 * FIVE_MIN

        # 1. Venue mode with single OI point per bar -> renders as clean LINE (no flat O=H=L=C dashes!)
        venue_flat = _AsyncStream([
            {
                "type": "replace",
                "page": {
                    "columns": {
                        "time": [_ns(T0), _ns(t1)],
                        "value": ["100.0", "120.0"],
                        "valueQuote": ["5000000.0", "6000000.0"],
                    },
                    "fill": {"state": "done", "problem": None},
                    "hasMoreBefore": False,
                },
            },
        ])
        fake_market = SimpleNamespace(subscribe=lambda i, s, w: _async_return(venue_flat), client=SimpleNamespace())
        feed = _make_feed(inst, [T0, t1], closes_px=[50_000.0, 50_000.0], market=fake_market)
        mgr = NativeDerivativesManager(fake_market)
        emitted: list[dict] = []
        await mgr.attach(feed, {"source": "builtin", "id": "open_interest"}, {"unit": "auto"}, emitted.append)
        await _settle()
        assert emitted[-1]["op"] == "replace"
        assert len(emitted[-1]["meta"]) == 1
        assert emitted[-1]["meta"][0]["kind"] == "plot"
        assert emitted[-1]["meta"][0]["style"] == "line"
        assert emitted[-1]["values"]["Open Interest (close)"] == [100.0, 120.0]
        assert "subtitleMeta" not in emitted[-1]
        assert "notice" not in emitted[-1]
        await mgr.aclose()

        # 2. Venue mode with multiple intraday OI points per bar -> renders single CANDLE (no hidden display=none plot!)
        venue_ohlc = _AsyncStream([
            {
                "type": "replace",
                "page": {
                    "columns": {
                        "time": [_ns(T0), _ns(T0 + MINUTE), _ns(T0 + 2 * MINUTE), _ns(t1)],
                        "value": ["100.0", "115.0", "95.0", "120.0"],
                        "valueQuote": ["5000000.0", "5750000.0", "4750000.0", "6000000.0"],
                    },
                    "fill": {"state": "done", "problem": None},
                    "hasMoreBefore": False,
                },
            },
        ])
        market_ohlc = SimpleNamespace(subscribe=lambda i, s, w: _async_return(venue_ohlc), client=SimpleNamespace())
        feed_ohlc = _make_feed(inst, [T0, t1], market=market_ohlc)
        mgr_ohlc = NativeDerivativesManager(market_ohlc)
        out_ohlc: list[dict] = []
        await mgr_ohlc.attach(feed_ohlc, {"source": "builtin", "id": "open_interest"}, {}, out_ohlc.append)
        await _settle()
        assert len(out_ohlc[-1]["meta"]) == 1
        assert out_ohlc[-1]["meta"][0]["kind"] == "candle"
        assert out_ohlc[-1]["values"]["Open Interest (high)"][0] == 115.0
        assert out_ohlc[-1]["values"]["Open Interest (low)"][0] == 95.0
        await mgr_ohlc.aclose()

        # 3. Aggregated mode passes instrumentId directly to Market, renders LINE, forwards statusText/remedy
        remedy = {
            "label": "Configure data sources",
            "action": "platform.panels.open_target",
            "input": {"module": "market", "panelType": "main", "objectId": "source"},
        }
        agg_item = _validated_agg_replace(
            metric="open_interest",
            timeframe="5m",
            statusText="2 venues (partial)",
            statusDetail="Gate excluded: coverage below 95%",
            remedy=remedy,
            coveredSpans=[{"start": _ns(T0), "end": _ns(t2), "unit": "ns", "bounds": "[)"}],
            columns={"time": [_ns(T0), _ns(t1)], "oiUsd": [15_000_000_000.0, 15_500_000_000.0], "oiCoin": [300_000.0, 310_000.0]},
        )
        agg_stream = _AsyncStream([agg_item])
        agg_calls: list[dict] = []

        async def _sub_agg(coin=None, metric="open_interest", timeframe="5m", *, instrument_id=None, margin_scope="all_perp"):
            agg_calls.append({"coin": coin, "instrument_id": instrument_id, "metric": metric, "timeframe": timeframe})
            return agg_stream

        agg_market = SimpleNamespace(subscribe_aggregate=_sub_agg, client=SimpleNamespace())
        feed_agg = _make_feed(inst, [T0, t1], market=agg_market)
        mgr_agg = NativeDerivativesManager(agg_market)
        out_usd: list[dict] = []
        await mgr_agg.attach(feed_agg, {"source": "builtin", "id": "open_interest"}, {"scope": "aggregated", "unit": "auto"}, out_usd.append)
        await _settle()
        assert agg_calls[0]["instrument_id"] == inst["instrumentId"]
        assert agg_calls[0]["coin"] is None
        assert out_usd[-1]["meta"][0]["kind"] == "plot"
        assert out_usd[-1]["meta"][0]["style"] == "line"
        assert out_usd[-1]["values"]["Open Interest (close)"] == [15_000_000_000.0, 15_500_000_000.0]
        assert out_usd[-1]["statusText"] == "2 venues (partial)"
        assert out_usd[-1]["statusDetail"] == "Gate excluded: coverage below 95%"
        assert out_usd[-1]["remedy"]["label"] == remedy["label"]
        assert out_usd[-1]["remedy"]["action"] == remedy["action"]
        assert out_usd[-1]["remedy"]["input"] == remedy["input"]
        await mgr_agg.aclose()
        assert agg_stream.closed is True

    asyncio.run(main())


def test_funding_rate_ignores_aggregated_live_update_predicted_repaint() -> None:
    async def main() -> None:
        inst = _perp_wire("binance", "BTC/USDT:USDT", "BTC", "Binance")
        t0, t1, t2 = T0, T0 + FIVE_MIN, T0 + 2 * FIVE_MIN
        agg_stream = _AsyncStream([
            _validated_agg_replace(
                metric="funding_rate",
                timeframe="5m",
                columns={"time": [_ns(t0)], "rate8h": [0.0001]},
            ),
        ])
        market = SimpleNamespace(subscribe_aggregate=lambda *a, **k: _async_return(agg_stream), client=SimpleNamespace())
        feed = _make_feed(inst, [t0, t1], market=market)
        feed.forming = {"time": t2, "closeTime": t2 + FIVE_MIN, "close": 50_000.0}
        mgr = NativeDerivativesManager(market)
        emitted: list[dict] = []
        ind = await mgr.attach(
            feed,
            {"source": "builtin", "id": "funding_rate"},
            {"scope": "aggregated", "display": "interval"},
            emitted.append,
        )
        await _settle()
        # CH-M2: interval display in aggregated mode clearly notes 8h normalization
        assert emitted[-1]["statusText"] is not None
        assert "8h" in emitted[-1]["statusText"] or "8" in emitted[-1]["statusText"]
        before = len(emitted)

        # CH-H5: live `update` predicted rate in aggregated mode MUST be ignored (no repaint!)
        agg_stream.push(_validated_agg_update({"time": _ns(t2), "rate8h": 0.99}, t2))
        await _settle()
        assert len(emitted) == before
        assert ind._fr_times == [t0]

        # Settled `append` IS ingested cleanly
        agg_stream.push(_validated_agg_append({"time": [_ns(t2)], "rate8h": [0.0002]}))
        await _settle()
        assert ind._fr_times == [t0, t2]
        await mgr.aclose()

    asyncio.run(main())


def test_liquidation_flow_subminute_no_lookahead_and_quiet_live_bar_stays_zero() -> None:
    async def main() -> None:
        inst = _perp_wire("binance", "BTC/USDT:USDT", "BTC", "Binance")
        sec30 = 30_000
        s0, s1 = T0, T0 + sec30

        # 1. CH-C5: 30s venue chart queries tick liquidations (timeframe=None) and bins strictly per 30s bar!
        seen_series: list[dict] = []

        async def _read_ticks(req: dict) -> dict:
            seen_series.append(req["series"])
            return {
                "columns": {
                    "time": [_ns(s0 + 5_000), _ns(s1 + 5_000)],
                    "price": ["50000.0", "50010.0"],
                    "size": ["1.0", "2.0"],
                    "notionalUsd": ["50000.0", "100020.0"],
                    "side": ["long", "short"],
                    "eventId": ["t1", "t2"],
                },
                "hasMoreBefore": False,
            }

        tick_market = SimpleNamespace(
            client=SimpleNamespace(read_series=_read_ticks),
            subscribe=lambda i, s, w: _async_return(_AsyncStream([])),
        )
        feed_30s = _make_feed(inst, [s0, s1], step=sec30, timeframe="30s", market=tick_market)
        mgr_30s = NativeDerivativesManager(tick_market)
        out_30s: list[dict] = []
        await mgr_30s.attach(feed_30s, {"source": "builtin", "id": "liquidation_flow"}, {"scope": "venue"}, out_30s.append)
        await _settle()
        assert seen_series[0]["timeframe"] is None
        # Bar s0 has ONLY the s0+5s long liquidation; s1+5s short liquidation NEVER leaks into s0!
        assert out_30s[-1]["values"]["long_liq"] == [50_000.0, 0.0]
        assert out_30s[-1]["values"]["short_liq"] == [0.0, 100_020.0]
        await mgr_30s.aclose()

        # 2. CH-C5: 30s aggregated chart does NOT leak 1m/5m bucket into 30s bar
        agg_30s_market = SimpleNamespace(
            subscribe_aggregate=lambda *a, **k: _async_fail("should not subscribe sub-bucket aggregate"),
            client=SimpleNamespace(),
        )
        feed_agg_30s = _make_feed(inst, [s0, s1], step=sec30, timeframe="30s", market=agg_30s_market)
        mgr_agg_30s = NativeDerivativesManager(agg_30s_market)
        out_agg_30s: list[dict] = []
        await mgr_agg_30s.attach(
            feed_agg_30s, {"source": "builtin", "id": "liquidation_flow"}, {"scope": "aggregated"}, out_agg_30s.append,
        )
        await _settle()
        assert out_agg_30s[-1]["values"]["long_liq"] == [None, None]
        assert out_agg_30s[-1]["statusText"] is not None
        await mgr_agg_30s.aclose()

        # 3. CH-H4: Quiet live bar closes as 0.0 (never flickers 0.0 -> None on bar close!)
        t0, t1, t2 = T0, T0 + FIVE_MIN, T0 + 2 * FIVE_MIN
        live_stream = _AsyncStream([
            {
                "type": "replace",
                "page": {
                    "columns": {"time": [], "longUsd": [], "shortUsd": []},
                    "coveredSpans": [],
                    "fill": {"state": "done", "problem": None},
                    "hasMoreBefore": False,
                },
            },
            {"type": "status", "state": "live", "since": _ns(t1)},
        ])
        live_market = SimpleNamespace(
            subscribe=lambda i, s, w: _async_return(live_stream),
            client=SimpleNamespace(),
        )
        feed_live = _make_feed(inst, [t0], market=live_market)
        feed_live.forming = {"time": t1, "closeTime": t2, "close": 50_000.0}
        mgr_live = NativeDerivativesManager(live_market)
        out_live: list[dict] = []
        ind_live = await mgr_live.attach(feed_live, {"source": "builtin", "id": "liquidation_flow"}, {}, out_live.append)
        await _settle()
        # Forming bar t1 shows 0.0 while connected
        assert out_live[-1]["op"] == "update"
        assert out_live[-1]["values"]["long_liq"] == [0.0]

        # Quiet bar t1 closes with zero liquidations -> MUST stay 0.0, NOT flip to None!
        feed_live.columns["time"].append(t1)
        feed_live.columns["closeTime"].append(t2)
        feed_live.columns["close"].append(50_000.0)
        feed_live.forming = {"time": t2, "closeTime": t2 + FIVE_MIN, "close": 50_000.0}
        ind_live.on_appended(feed_live, 1)
        assert out_live[-1]["op"] == "append"
        assert out_live[-1]["values"]["long_liq"] == [0.0]
        assert out_live[-1]["values"]["short_liq"] == [0.0]
        assert out_live[-1]["values"]["net_liq"] == [0.0]
        await mgr_live.aclose()

    asyncio.run(main())


def test_realized_liquidations_sorted_trim_dedupe_in_place_view_and_non_crypto_status(monkeypatch) -> None:
    async def main() -> None:
        inst = _perp_wire("okx", "BTC/USDT:USDT", "BTC", "OKX")
        t0, t1, t2 = T0, T0 + FIVE_MIN, T0 + 2 * FIVE_MIN

        # Pure binning unit check with cutoff
        binned = compute_realized_liquidation_profile(
            [(t0 + 1_000, 50_000.0, 10_000.0, "long"), (t1 + 1_000, 50_100.0, 20_000.0, "short")],
            start_ms=t0,
            end_ms=t2,
            row_count=20,
            price_increment=0.5,
            cutoff_ms=t1 - 1,
        )
        assert len(binned) == 1
        assert binned[0]["longUsd"] == pytest.approx(10_000.0)

        # 1. CH-C3 + CH-H7: `visible` mode updates in-place via ChartFlow.follow_view WITHOUT closing WS or wiping live ticks,
        #    and emits compact `time: []`, `values: {}`!
        subscribe_count = 0
        active_stream = _AsyncStream([])

        async def _sub(i, s, w):
            nonlocal subscribe_count
            subscribe_count += 1
            return active_stream

        async def _read_ticks(req: dict) -> dict:
            return {
                "columns": {
                    "time": [_ns(t0 + 10_000), _ns(t1 + 10_000)],
                    "price": ["50000.0", "50100.0"],
                    "size": ["0.5", "0.2"],
                    "notionalUsd": ["25000.0", "10020.0"],
                    "side": ["long", "short"],
                    "eventId": ["", ""],  # empty eventIds test tuple dedupe!
                },
                "hasMoreBefore": False,
            }

        market = SimpleNamespace(client=SimpleNamespace(read_series=_read_ticks), subscribe=_sub)
        feed = _make_feed(inst, [t0, t1], market=market)
        mgr = NativeDerivativesManager(market)
        emitted: list[dict] = []
        ind = await mgr.attach(
            feed,
            {"source": "builtin", "id": "realized_liquidations"},
            {"rangeMode": "visible", VIEW: {"left": t0, "right": t0}, "dock": "left"},
            emitted.append,
        )
        await _settle()
        assert subscribe_count == 1
        assert emitted[-1]["time"] == []
        assert emitted[-1]["values"] == {}
        assert len(emitted[-1]["profileRows"]) == 1
        assert emitted[-1]["profileRows"][0]["longUsd"] == pytest.approx(25_000.0)

        # Duplicate tick without eventId MUST be deduped (never double-counted!)
        assert ind._ingest_liq_tick_columns({
            "time": [_ns(t0 + 10_000)],
            "price": ["50000.0"],
            "size": ["0.5"],
            "notionalUsd": ["25000.0"],
            "side": ["long"],
            "eventId": [""],
        }) == 0

        # Pan/zoom via ChartFlow.follow_view -> calls ind.on_view_changed() IN-PLACE!
        out = Outbox()
        fake_flow = SimpleNamespace(
            lock=asyncio.Lock(),
            view={"left": t0, "right": t1},
            bindings={},
            replay_bindings={},
            out=out,
            current=True,
            replay=None,
            _replay_transitioning=False,
            feed=feed,
        )
        binding = IndicatorBinding(fake_flow, "rl-1", {"source": "builtin", "id": "realized_liquidations"}, {"rangeMode": "visible"})
        binding.feed = feed
        binding.instance = ind
        binding.view = {"left": t0, "right": t0}
        unbind_called = False
        orig_unbind = binding.unbind

        def _spy_unbind(*a, **k):
            nonlocal unbind_called
            unbind_called = True
            return orig_unbind(*a, **k)

        binding.unbind = _spy_unbind
        fake_flow.bindings["rl-1"] = binding

        await ChartFlow.follow_view(fake_flow)
        assert unbind_called is False
        assert subscribe_count == 1
        assert active_stream.closed is False
        assert binding.view == {"left": t0, "right": t1}
        assert len(emitted[-1]["profileRows"]) == 2

        # 2. CH-C6: Out-of-order backfill keeps ticks strictly sorted ascending and trims OLDEST (keeping NEWEST!) + prunes seen sets
        monkeypatch.setattr(rl_mod, "MAX_LIQ_TICKS", 3)
        # Ingest older tick (t0 - 10_000) and newer tick (t2 + 5_000) out of order
        ind._ingest_liq_tick_columns({
            "time": [_ns(t2 + 5_000), _ns(t0 - 10_000)],
            "price": ["50200.0", "49900.0"],
            "size": ["1.0", "1.0"],
            "notionalUsd": ["50200.0", "49900.0"],
            "side": ["short", "long"],
            "eventId": ["newest", "oldest"],
        })
        assert len(ind._liq_ticks) == 3
        kept_times = [rec[0] for rec in ind._liq_ticks]
        assert kept_times == sorted(kept_times)
        # Oldest (t0 - 10_000) was dropped; newest (t2 + 5_000) was KEPT!
        assert (t0 - 10_000) not in kept_times
        assert (t2 + 5_000) in kept_times
        assert "oldest" not in ind._seen_ids
        assert "newest" in ind._seen_ids
        assert len(ind._seen_tuples) == 3
        await mgr.aclose()

        # 3. CH-C6: Non-crypto / spot `unsupported` emits clean "No liquidation data for this symbol" (NO recording/Tardis hint!)
        async def _read_unsup(req: dict) -> dict:
            raise ContractError("unsupported", "No liquidation data for this symbol")

        unsup_market = SimpleNamespace(
            client=SimpleNamespace(read_series=_read_unsup),
            subscribe=lambda *a, **k: _async_raise(ContractError("unsupported", "No liquidation data for this symbol")),
        )
        stock_inst = MarketInstrument(
            venueId="us", venueName="US", symbol="AAPL", displaySymbol="AAPL",
            marketType="spot", assetClass="equity", calendarId="XNYS", currency="USD",
        ).wire_dict()
        feed_aapl = _make_feed(stock_inst, [t0, t1], market=unsup_market)
        mgr_aapl = NativeDerivativesManager(unsup_market)
        out_aapl: list[dict] = []
        await mgr_aapl.attach(feed_aapl, {"source": "builtin", "id": "realized_liquidations"}, {}, out_aapl.append)
        await _settle()
        assert out_aapl[-1]["profileRows"] == []
        assert out_aapl[-1]["statusText"] == "No liquidation data for this symbol"
        assert out_aapl[-1]["statusDetail"] is None
        assert out_aapl[-1]["remedy"] is None
        await mgr_aapl.aclose()

    asyncio.run(main())


def test_liquidation_heatmap_math_linear_inverse_sweep_decay_skew_and_replay_cutoff() -> None:
    # 1. Liquidation prices: linear vs inverse & invalid mmr/leverage guard
    lp_lin = liquidation_prices(50_000.0, 25.0, 0.005, inverse=False)
    assert lp_lin is not None
    assert lp_lin[0] == pytest.approx(50_000.0 * (1.0 - 0.04 + 0.005))
    assert lp_lin[1] == pytest.approx(50_000.0 * (1.0 + 0.04 - 0.005))
    assert lp_lin[0] < 50_000.0 < lp_lin[1]

    lp_inv = liquidation_prices(50_000.0, 25.0, 0.005, inverse=True)
    assert lp_inv is not None
    assert lp_inv[0] == pytest.approx(50_000.0 / (1.0 + 0.04 - 0.005))
    assert lp_inv[1] == pytest.approx(50_000.0 / (1.0 - 0.04 + 0.005))
    assert lp_inv[0] < 50_000.0 < lp_inv[1]

    # Leverage < 2 or 1/L <= mmr rejected safely (no negative/zero denominator!)
    assert liquidation_prices(50_000.0, 1.5, 0.005) is None
    assert liquidation_prices(50_000.0, 100.0, 0.02) is None

    # 2. Bounded skew always stays in [0.30, 0.70] and sums to 1.0
    for z in (-100.0, -2.0, 0.0, 2.0, 100.0):
        wl, ws = bounded_long_short_weights(z)
        assert 0.30 <= wl <= 0.70
        assert wl + ws == pytest.approx(1.0)
    assert bounded_long_short_weights(0.0) == (0.5, 0.5)

    # 3. Quantity-space ΔOI: rising price with FLAT base OI creates ZERO hallucinated clusters!
    times = [T0 + i * FIVE_MIN for i in range(5)]
    flat_grid = compute_liquidation_heatmap(
        times=times,
        highs=[50_100, 51_100, 52_100, 53_100, 54_100],
        lows=[49_900, 50_900, 51_900, 52_900, 53_900],
        closes=[50_000, 51_000, 52_000, 53_000, 54_000],
        volumes=[10.0] * 5,
        oi_coin=[1_000.0] * 5,
        oi_usd=[50e6, 51e6, 52e6, 53e6, 54e6],  # USD rose purely from price drift!
        inverse=False,
    )
    assert flat_grid["columns"] == []

    # 4. Positive ΔOI deposits clusters, price sweep clears penetrated side, negative ΔOI decays remaining clusters,
    #    and replay cutoff strictly hides future bars!
    grid = compute_liquidation_heatmap(
        times=times,
        highs=[50_050, 50_050, 52_500, 50_050, 50_050],  # bar 2 rallies to 52,500 -> sweeps short clusters <= 52,500!
        lows=[49_950, 49_950, 50_000, 49_950, 49_950],
        closes=[50_000, 50_000, 50_000, 50_000, 50_000],
        volumes=[100.0] * 5,
        oi_coin=[1_000.0, 1_500.0, 1_500.0, 750.0, 2_000.0],  # bar 1: +500 BTC OI; bar 3: -50% OI decay; bar 4: +1250 BTC
        oi_usd=[50e6, 75e6, 75e6, 37.5e6, 100e6],
        inverse=False,
        mmr=0.005,
        color_mode="bipolar",
        price_increment=0.5,
        cutoff_ms=times[3] + FIVE_MIN - 1,  # Replay cutoff at bar 3's close excludes bar 4!
    )
    assert grid["colorMode"] == "bipolar"
    assert grid["priceStep"] > 0
    col_by_t = {c["time"]: c["levels"] for c in grid["columns"]}
    assert times[4] not in col_by_t  # Replay cutoff enforced
    assert times[1] in col_by_t
    # Bar 1 deposited both long (below 50k) and short (above 50k) clusters
    b1_longs = sum(lvl["longQty"] for lvl in col_by_t[times[1]] if lvl["price"] < 50_000)
    b1_shorts = sum(lvl["shortQty"] for lvl in col_by_t[times[1]] if lvl["price"] > 50_000)
    assert b1_longs > 0
    assert b1_shorts > 0
    # Bar 2 swept short clusters <= 52,500 (100x/50x/25x shorts cleared!)
    b2_shorts_below_52500 = sum(lvl["shortQty"] for lvl in col_by_t[times[2]] if lvl["price"] <= 52_500)
    assert b2_shorts_below_52500 == 0.0
    # Bar 3 negative ΔOI (-50%) decayed remaining long clusters by at least 50%
    b2_longs = sum(lvl["longQty"] for lvl in col_by_t[times[2]])
    b3_longs = sum(lvl["longQty"] for lvl in col_by_t[times[3]])
    assert b3_longs < b2_longs * 0.55

    # 5. Bar-close cutoff gating: cutoff at bar 3's OPEN (times[3]) strictly excludes in-progress bar 3!
    grid_mid = compute_liquidation_heatmap(
        times=times,
        highs=[50_050, 50_050, 52_500, 50_050, 50_050],
        lows=[49_950, 49_950, 50_000, 49_950, 49_950],
        closes=[50_000, 50_000, 50_000, 50_000, 50_000],
        volumes=[100.0] * 5,
        oi_coin=[1_000.0, 1_500.0, 1_500.0, 750.0, 2_000.0],
        oi_usd=[50e6, 75e6, 75e6, 37.5e6, 100e6],
        inverse=False,
        mmr=0.005,
        cutoff_ms=times[3],
        bar_step_ms=FIVE_MIN,
    )
    mid_times = {c["time"] for c in grid_mid["columns"]}
    assert times[2] in mid_times
    assert times[3] not in mid_times

    # 6. Inverse contract volume uses USD contract notional (NOT vol * close which would saturate decay!)
    inv_low_vol = compute_liquidation_heatmap(
        times=times[:3],
        highs=[50_010, 50_010, 50_010],
        lows=[49_990, 49_990, 49_990],
        closes=[50_000.0, 50_000.0, 50_000.0],
        volumes=[10_000.0, 10_000.0, 10_000.0],  # $10k USD contracts vs $100M OI -> tiny turnover (~0.01%)
        oi_coin=[None, None, None],
        oi_usd=[100_000_000.0, 110_000_000.0, 110_000_000.0],
        inverse=True,
        contract_size=1.0,
    )
    inv_cols = {c["time"]: c["levels"] for c in inv_low_vol["columns"]}
    b1_inv = sum(lvl["longQty"] for lvl in inv_cols[times[1]])
    b2_inv = sum(lvl["longQty"] for lvl in inv_cols[times[2]])
    # Tiny $10k turnover on $110M OI should preserve >99% of cluster (old bug multiplied by 50,000 -> exp(-0.25) = 77.9%!)
    assert b2_inv > b1_inv * 0.99


def test_liquidation_heatmap_instance_emits_compact_grid_and_forwards_through_flows() -> None:
    async def main() -> None:
        inst = _perp_wire("binance", "BTC/USDT:USDT", "BTC", "Binance")
        t_list = [T0 + i * FIVE_MIN for i in range(4)]

        async def _read_series(req: dict) -> dict:
            cap = req["series"]["capability"]
            if cap == "open_interest":
                return {
                    "columns": {
                        "time": [_ns(t) for t in t_list],
                        "value": ["1000.0", "1400.0", "1600.0", "1500.0"],
                        "valueQuote": ["50000000.0", "70000000.0", "80000000.0", "75000000.0"],
                    },
                    "hasMoreBefore": False,
                }
            return {"columns": {"time": []}, "hasMoreBefore": False}

        market = SimpleNamespace(
            client=SimpleNamespace(read_series=_read_series),
            default_series=lambda i, tf: {"capability": "ohlcv", "timeframe": tf},
            span=lambda *a, **k: _async_return({"columns": {"time": []}}),
            subscribe=lambda i, s, w: _async_return(_AsyncStream([])),
        )
        feed = _make_feed(inst, t_list, timeframe="5m", market=market)
        mgr = NativeDerivativesManager(market)
        emitted: list[dict] = []
        await mgr.attach(
            feed,
            {"source": "builtin", "id": "liquidation_heatmap"},
            {"scope": "venue", "lookback": "24h", "color_mode": "bipolar", "mmr": 0.005},
            emitted.append,
        )
        await _settle()
        msg = emitted[-1]
        assert msg["op"] == "replace"
        assert msg["time"] == []
        assert msg["values"] == {}
        assert msg["heatmapGrid"]["colorMode"] == "bipolar"
        assert len(msg["heatmapGrid"]["columns"]) > 0
        await mgr.aclose()

        # Verify IndicatorBinding forwards generic statusText, statusDetail, remedy, profileRows, heatmapGrid
        out = Outbox()
        fake_flow = SimpleNamespace(current=True, replay=None, _replay_transitioning=False, feed=feed, bindings={}, replay_bindings={}, out=out)
        binding = IndicatorBinding(fake_flow, "lh-1", {"source": "builtin", "id": "liquidation_heatmap"}, {})
        binding.feed = feed
        fake_flow.bindings["lh-1"] = binding
        binding({
            **msg,
            "statusText": "Partial",
            "statusDetail": "Detail",
            "remedy": {"label": "Configure", "action": "platform.panels.open_target", "input": {}},
        })
        sent = out.items[-1][1][0]
        assert sent["statusText"] == "Partial"
        assert sent["statusDetail"] == "Detail"
        assert sent["remedy"]["action"] == "platform.panels.open_target"
        assert sent["heatmapGrid"] == msg["heatmapGrid"]
        assert "subtitleMeta" not in sent
        assert "notice" not in sent

    asyncio.run(main())


def test_chart_zh_cn_preserves_global_layout_and_interval_keys() -> None:
    zh = json.loads(
        (Path(__file__).resolve().parents[3] / "modules" / "chart" / "locales" / "zh-CN.json").read_text(encoding="utf-8")
    )
    assert zh["Layout"] == "布局"
    assert zh["Interval"] == "间隔"
    assert zh["Bar layout"] == "柱状布局"
    assert zh["Per interval"] == "单期"
    assert zh["Liquidation Heatmap"] == "清算热力图"


def test_native_catalog_entry_metadata_matches_market_public_contract_shapes() -> None:
    contract = json.loads(
        (Path(__file__).resolve().parents[3] / "modules" / "market" / "public" / "contract.json").read_text(encoding="utf-8")
    )
    assert "read_crypto_aggregate_series" in contract["actions"]
    assert "aggregate_session" in contract["streams"]

    liq = native_catalog_entry({"source": "builtin", "id": "liquidation_flow"})
    assert liq["overlay"] is False
    assert [inp["id"] for inp in liq["inputs"]][:2] == ["scope", "layout"]

    rl = native_catalog_entry({"source": "builtin", "id": "realized_liquidations"})
    assert rl["overlay"] is True
    assert rl["visibleRange"] is True

    lh = native_catalog_entry({"source": "builtin", "id": "liquidation_heatmap"})
    assert lh["overlay"] is True
    assert [inp["id"] for inp in lh["inputs"]] == ["scope", "lookback", "color_mode", "mmr"]


async def _async_return(value):
    return value


async def _async_fail(msg: str):
    raise AssertionError(msg)


async def _async_raise(exc: BaseException):
    raise exc


def test_ensure_replay_range_and_historical_to_live_switch() -> None:
    async def main() -> None:
        inst = _perp_wire("binance", "BTC/USDT:USDT", "BTC", "Binance")
        t0, t1, t2 = T0, T0 + FIVE_MIN, T0 + 2 * FIVE_MIN
        read_calls: list[dict] = []

        async def _read_series(req: dict) -> dict:
            read_calls.append(req)
            if len(read_calls) == 1:
                return {
                    "columns": {"time": [_ns(t0)], "value": ["100.0"], "valueQuote": ["5000000.0"]},
                    "hasMoreBefore": False,
                }
            return {
                "columns": {"time": [_ns(t1), _ns(t2)], "value": ["120.0", "140.0"], "valueQuote": ["6000000.0", "7000000.0"]},
                "hasMoreBefore": False,
            }

        live_sub_count = 0

        async def _sub(i, s, w):
            nonlocal live_sub_count
            live_sub_count += 1
            return _AsyncStream([
                {
                    "type": "replace",
                    "page": {
                        "columns": {"time": [_ns(t0), _ns(t1), _ns(t2)], "value": ["100.0", "120.0", "150.0"]},
                        "fill": {"state": "done", "problem": None},
                        "hasMoreBefore": False,
                    },
                },
            ])

        market = SimpleNamespace(client=SimpleNamespace(read_series=_read_series), subscribe=_sub)
        # Start in replay mode (bounded)
        feed = _make_feed(inst, [t0], all_times=[t0], replay=True, at=t1 - 1, market=market)
        mgr = NativeDerivativesManager(market)
        emitted: list[dict] = []
        ind = await mgr.attach(feed, {"source": "builtin", "id": "open_interest"}, {}, emitted.append)
        await _settle()
        assert live_sub_count == 0
        assert emitted[-1]["values"]["Open Interest (close)"] == [100.0]

        # Replay extends forward -> ensure_replay_range loads t1..t2 cleanly!
        feed.all["time"].extend([t1, t2])
        feed.all["closeTime"].extend([t2, t2 + FIVE_MIN])
        feed.columns["time"].extend([t1, t2])
        feed.columns["closeTime"].extend([t2, t2 + FIVE_MIN])
        feed.columns["close"].extend([50_000.0, 50_000.0])
        feed.at = t2 + FIVE_MIN - 1
        await ind.ensure_replay_range(t2 + FIVE_MIN)
        assert emitted[-1]["values"]["Open Interest (close)"] == [100.0, 120.0, 140.0]

        # Switch from historical/replay mode back to live mode -> on_replaced restarts into live subscription!
        feed.replay = False
        feed.has_more_after = False
        ind.on_replaced(feed)
        await _settle()
        assert live_sub_count == 1
        assert emitted[-1]["values"]["Open Interest (close)"] == [100.0, 120.0, 150.0]
        await mgr.aclose()

    asyncio.run(main())


def test_liquidation_heatmap_live_append_replay_step_no_lookahead_90d_fallback_and_pagination() -> None:
    HOUR = 3_600_000
    FIFTEEN_MIN = 15 * MINUTE
    FOUR_HOUR = 4 * HOUR
    # Align cleanly to 4h boundary so 1h -> 4h resampling buckets are deterministic.
    base_4h = (T0 // FOUR_HOUR) * FOUR_HOUR

    async def main() -> None:
        inst = _perp_wire("binance", "BTC/USDT:USDT", "BTC", "Binance")

        # ── A. Live on_appended when bar_tf == calc_tf (5m / 24h) advances heatmap immediately (NO freeze!) ──
        t_list = [base_4h + i * FIVE_MIN for i in range(3)]
        oi_stream_live = _AsyncStream([])

        async def _read_live(req: dict) -> dict:
            if req["series"]["capability"] == "open_interest":
                return {
                    "columns": {
                        "time": [_ns(t) for t in t_list],
                        "value": ["1000.0", "1500.0", "1600.0"],
                        "valueQuote": ["50000000.0", "75000000.0", "80000000.0"],
                    },
                    "hasMoreBefore": False,
                }
            return {"columns": {"time": []}, "hasMoreBefore": False}

        market_live = SimpleNamespace(
            client=SimpleNamespace(read_series=_read_live),
            default_series=lambda i, tf: {"capability": "ohlcv", "timeframe": tf},
            span=lambda *a, **k: _async_return({"columns": {"time": []}}),
            subscribe=lambda i, s, w: _async_return(oi_stream_live),
        )
        feed_live = _make_feed(inst, t_list, timeframe="5m", step=FIVE_MIN, market=market_live)
        mgr_live = NativeDerivativesManager(market_live)
        emitted_live: list[dict] = []
        ind_live = await mgr_live.attach(
            feed_live,
            {"source": "builtin", "id": "liquidation_heatmap"},
            {"scope": "venue", "lookback": "24h"},
            emitted_live.append,
        )
        await _settle()
        initial_times = [c["time"] for c in emitted_live[-1]["heatmapGrid"]["columns"]]
        assert t_list[-1] in initial_times

        # Append a new live 5m bar + OI delta -> heatmap advances with t3 column!
        t3 = base_4h + 3 * FIVE_MIN
        oi_stream_live.push({
            "type": "append",
            "columns": {"time": [_ns(t3)], "value": ["2000.0"], "valueQuote": ["100000000.0"]},
        })
        await _settle()
        feed_live.columns["time"].append(t3)
        feed_live.columns["closeTime"].append(t3 + FIVE_MIN)
        feed_live.columns["open"].append(50_000.0)
        feed_live.columns["high"].append(50_050.0)
        feed_live.columns["low"].append(49_950.0)
        feed_live.columns["close"].append(50_000.0)
        feed_live.columns["volume"].append(100.0)
        ind_live.on_appended(feed_live, 1)
        new_times = [c["time"] for c in emitted_live[-1]["heatmapGrid"]["columns"]]
        assert t3 in new_times
        await mgr_live.aclose()

        # ── B. Live on_appended when bar_tf != calc_tf (5m chart / 7d -> 15m calc_tf) fetches newer 15m bar! ──
        m15_0, m15_1, m15_2 = base_4h, base_4h + FIFTEEN_MIN, base_4h + 2 * FIFTEEN_MIN
        span_calls_b: list[tuple[int, int]] = []

        async def _span_b(i, s, start_ms, end_ms, **kw):
            span_calls_b.append((start_ms, end_ms))
            if len(span_calls_b) == 1:
                return {
                    "columns": {
                        "time": [_ns(m15_0), _ns(m15_1)],
                        "high": [50_050.0, 50_050.0],
                        "low": [49_950.0, 49_950.0],
                        "close": [50_000.0, 50_000.0],
                        "volume": [100.0, 100.0],
                    },
                }
            return {
                "columns": {
                    "time": [_ns(m15_1), _ns(m15_2)],
                    "high": [50_050.0, 50_050.0],
                    "low": [49_950.0, 49_950.0],
                    "close": [50_000.0, 50_000.0],
                    "volume": [100.0, 100.0],
                },
            }

        async def _read_b(req: dict) -> dict:
            if req["series"]["capability"] == "open_interest":
                return {
                    "columns": {
                        "time": [_ns(m15_0), _ns(m15_1), _ns(m15_2)],
                        "value": ["1000.0", "1500.0", "2000.0"],
                        "valueQuote": ["50000000.0", "75000000.0", "100000000.0"],
                    },
                    "hasMoreBefore": False,
                }
            return {"columns": {"time": []}, "hasMoreBefore": False}

        market_b = SimpleNamespace(
            client=SimpleNamespace(read_series=_read_b),
            default_series=lambda i, tf: {"capability": "ohlcv", "timeframe": tf},
            span=_span_b,
            subscribe=lambda i, s, w: _async_return(_AsyncStream([])),
        )
        # Chart starts with 5m bars up to m15_1 + 10m (so [m15_1, m15_2) closed)
        feed_b = _make_feed(
            inst,
            [base_4h + k * FIVE_MIN for k in range(6)],
            timeframe="5m",
            step=FIVE_MIN,
            market=market_b,
        )
        mgr_b = NativeDerivativesManager(market_b)
        emitted_b: list[dict] = []
        ind_b = await mgr_b.attach(
            feed_b,
            {"source": "builtin", "id": "liquidation_heatmap"},
            {"scope": "venue", "lookback": "7d"},
            emitted_b.append,
        )
        await _settle()
        assert len(span_calls_b) == 1
        assert [c["time"] for c in emitted_b[-1]["heatmapGrid"]["columns"]] == [m15_1]

        # Append 3 more 5m bars completing [m15_2, m15_2 + 15m) -> triggers incremental calc_tf fetch!
        for k in range(6, 9):
            t_k = base_4h + k * FIVE_MIN
            feed_b.columns["time"].append(t_k)
            feed_b.columns["closeTime"].append(t_k + FIVE_MIN)
            feed_b.columns["open"].append(50_000.0)
            feed_b.columns["high"].append(50_050.0)
            feed_b.columns["low"].append(49_950.0)
            feed_b.columns["close"].append(50_000.0)
            feed_b.columns["volume"].append(100.0)
        ind_b.on_appended(feed_b, 3)
        await _settle()
        assert len(span_calls_b) == 2
        assert m15_2 in [c["time"] for c in emitted_b[-1]["heatmapGrid"]["columns"]]
        await mgr_b.aclose()

        # ── C. Replay bar-close cutoff (ZERO lookahead inside forming 15m bar during 5m replay!) ──
        # 15m bars: m15_0 (base), m15_1 (+500 OI), m15_2 (huge high wick 55,000 sweeping shorts + OI jump at m15_2 + 12m!)
        async def _span_replay(i, s, start_ms, end_ms, **kw):
            return {
                "columns": {
                    "time": [_ns(m15_0), _ns(m15_1), _ns(m15_2)],
                    "high": [50_050.0, 50_050.0, 55_000.0],
                    "low": [49_950.0, 49_950.0, 49_950.0],
                    "close": [50_000.0, 50_000.0, 50_000.0],
                    "volume": [100.0, 100.0, 100.0],
                },
            }

        async def _read_replay(req: dict) -> dict:
            if req["series"]["capability"] == "open_interest":
                return {
                    "columns": {
                        "time": [_ns(m15_0), _ns(m15_1), _ns(m15_2 + 12 * MINUTE)],
                        "value": ["1000.0", "1500.0", "3000.0"],
                        "valueQuote": ["50000000.0", "75000000.0", "150000000.0"],
                    },
                    "hasMoreBefore": False,
                }
            return {"columns": {"time": []}, "hasMoreBefore": False}

        market_r = SimpleNamespace(
            client=SimpleNamespace(read_series=_read_replay),
            default_series=lambda i, tf: {"capability": "ohlcv", "timeframe": tf},
            span=_span_replay,
        )
        all_5m = [base_4h + k * FIVE_MIN for k in range(9)]
        # Reveal first 7 bars (0..6): ends at m15_2 + 5m - 1 (1st 5m bar INSIDE forming 15m bar m15_2!)
        feed_r = _make_feed(
            inst,
            all_5m[:7],
            all_times=all_5m,
            timeframe="5m",
            step=FIVE_MIN,
            replay=True,
            at=m15_2 + FIVE_MIN - 1,
            market=market_r,
        )
        mgr_r = NativeDerivativesManager(market_r)
        emitted_r: list[dict] = []
        ind_r = await mgr_r.attach(
            feed_r,
            {"source": "builtin", "id": "liquidation_heatmap"},
            {"scope": "venue", "lookback": "7d"},
            emitted_r.append,
        )
        await _settle()
        cols_mid = {c["time"]: c["levels"] for c in emitted_r[-1]["heatmapGrid"]["columns"]}
        assert m15_1 in cols_mid
        assert m15_2 not in cols_mid  # Forming 15m bar MUST NOT leak its future 55k wick or +1500 OI!

        # Step 1 more 5m bar (bar 7, ending at m15_2 + 10m - 1): STILL forming 15m bar -> STILL excluded!
        feed_r.columns["time"].append(all_5m[7])
        feed_r.columns["closeTime"].append(all_5m[7] + FIVE_MIN)
        feed_r.columns["open"].append(50_000.0)
        feed_r.columns["high"].append(50_050.0)
        feed_r.columns["low"].append(49_950.0)
        feed_r.columns["close"].append(50_000.0)
        feed_r.columns["volume"].append(100.0)
        feed_r.at = m15_2 + 2 * FIVE_MIN - 1
        ind_r.on_appended(feed_r, 1)
        assert m15_2 not in {c["time"] for c in emitted_r[-1]["heatmapGrid"]["columns"]}

        # Step final 5m bar (bar 8, ending at m15_2 + 15m - 1): 15m bar m15_2 is now CLOSED -> INCLUDED!
        feed_r.columns["time"].append(all_5m[8])
        feed_r.columns["closeTime"].append(all_5m[8] + FIVE_MIN)
        feed_r.columns["open"].append(50_000.0)
        feed_r.columns["high"].append(55_000.0)
        feed_r.columns["low"].append(49_950.0)
        feed_r.columns["close"].append(50_000.0)
        feed_r.columns["volume"].append(100.0)
        feed_r.at = m15_2 + FIFTEEN_MIN - 1
        ind_r.on_appended(feed_r, 1)
        cols_done = {c["time"]: c["levels"] for c in emitted_r[-1]["heatmapGrid"]["columns"]}
        assert m15_2 in cols_done
        await mgr_r.aclose()

        # ── D. 90d 1h -> 4h fallback resamples bars BEFORE switching _calc_tf + multi-page nextBefore + bounded _sim_bounds ──
        h_times = [base_4h + k * HOUR for k in range(12)]  # 3 full 4h buckets: base_4h, +4h, +8h
        agg_requests: list[dict] = []

        async def _agg_90d(*, instrument_id=None, metric="open_interest", timeframe="1h", start_ms=0, end_ms=0, fill="await"):
            agg_requests.append({"timeframe": timeframe, "start_ms": start_ms, "end_ms": end_ms})
            if timeframe == "1h":
                return _validated_agg_page(metric="open_interest", timeframe="1h", columns={"time": []})
            # Multi-page 4h response: page 1 returns newest (+8h) with nextBefore=+8h; page 2 returns base_4h & +4h
            if end_ms > base_4h + FOUR_HOUR:
                return _validated_agg_page(
                    metric="open_interest",
                    timeframe="4h",
                    nextBefore=_ns(base_4h + FOUR_HOUR),
                    columns={
                        "time": [_ns(base_4h + 2 * FOUR_HOUR)],
                        "oiCoin": [2_000.0],
                        "oiUsd": [100_000_000.0],
                    },
                )
            return _validated_agg_page(
                metric="open_interest",
                timeframe="4h",
                nextBefore=None,
                columns={
                    "time": [_ns(base_4h), _ns(base_4h + FOUR_HOUR)],
                    "oiCoin": [1_000.0, 1_500.0],
                    "oiUsd": [50_000_000.0, 75_000_000.0],
                },
            )

        market_90d = SimpleNamespace(
            aggregate_series=_agg_90d,
            subscribe_aggregate=lambda *a, **k: _async_return(_AsyncStream([])),
            default_series=lambda i, tf: {"capability": "ohlcv", "timeframe": tf},
            span=lambda *a, **k: _async_return({"columns": {"time": []}}),  # forces 1h -> 4h resampling!
            client=SimpleNamespace(read_series=lambda req: _async_return({"columns": {"time": []}})),
        )
        feed_90d = _make_feed(inst, h_times, timeframe="1h", step=HOUR, market=market_90d)
        mgr_90d = NativeDerivativesManager(market_90d)
        emitted_90d: list[dict] = []
        ind_90d = await mgr_90d.attach(
            feed_90d,
            {"source": "builtin", "id": "liquidation_heatmap"},
            {"scope": "aggregated", "lookback": "90d"},
            emitted_90d.append,
        )
        await _settle()
        assert ind_90d._calc_tf == "4h"
        # Multi-page pagination fetched 1h (empty) + 4h page 1 + 4h page 2!
        assert [r["timeframe"] for r in agg_requests] == ["1h", "4h", "4h"]
        # Bars were resampled to exact 4h buckets (3 bars, NOT 12 1h bars -> ZERO 3-hour OI lookahead!)
        assert ind_90d._bar_times == [base_4h, base_4h + FOUR_HOUR, base_4h + 2 * FOUR_HOUR]
        col_times_90d = [c["time"] for c in emitted_90d[-1]["heatmapGrid"]["columns"]]
        assert col_times_90d == [base_4h + FOUR_HOUR, base_4h + 2 * FOUR_HOUR]
        await mgr_90d.aclose()

        # Verify _sim_bounds on a 416-day 1h chart with lookback="24h" bounds cleanly to 24h (NOT 416 days!)
        long_end = base_4h + 10_000 * HOUR
        long_start = base_4h
        feed_long = _make_feed(inst, [long_start, long_end - HOUR], timeframe="1h", step=HOUR, market=market_90d)
        mgr_long = NativeDerivativesManager(market_90d)
        ind_long = mgr_long._create_instance(("k",), feed_long, {"id": "liquidation_heatmap"}, {"lookback": "24h"})
        sim_s, sim_e = ind_long._sim_bounds()
        assert sim_e - sim_s == 24 * HOUR
        assert sim_s == long_end - 24 * HOUR
        ind_long.close()

    asyncio.run(main())


def test_broadcast_append_dedupe_and_delayed_closed_bar_splice() -> None:
    async def main() -> None:
        inst = _perp_wire("binance", "BTC/USDT:USDT", "BTC", "Binance")
        t0, t1, t2 = T0, T0 + FIVE_MIN, T0 + 2 * FIVE_MIN

        # 1. Open Interest delayed closed-bar append revising already-emitted t1 -> emits splice (ZERO duplicate timestamps!)
        oi_stream = _AsyncStream([
            {
                "type": "replace",
                "page": {
                    "columns": {"time": [_ns(t0), _ns(t1)], "value": ["100.0", "110.0"]},
                    "fill": {"state": "done", "problem": None},
                    "hasMoreBefore": False,
                },
            },
        ])
        market_oi = SimpleNamespace(subscribe=lambda i, s, w: _async_return(oi_stream), client=SimpleNamespace())
        feed_oi = _make_feed(inst, [t0, t1], market=market_oi)
        feed_oi.forming = {"time": t2, "closeTime": t2 + FIVE_MIN, "close": 50_000.0}
        mgr_oi = NativeDerivativesManager(market_oi)
        out_oi: list[dict] = []
        ind_oi = await mgr_oi.attach(feed_oi, {"source": "builtin", "id": "open_interest"}, {}, out_oi.append)
        await _settle()
        assert ind_oi.output["time"] == [t0, t1]

        # Push delayed OI point revising already-closed bar t1 -> emits splice at start=1 + forming update, NO dup timestamps!
        oi_stream.push({
            "type": "append",
            "columns": {"time": [_ns(t1)], "value": ["135.0"]},
        })
        await _settle()
        splice_msgs = [m for m in out_oi if m["op"] == "splice"]
        assert len(splice_msgs) == 1
        assert splice_msgs[0]["start"] == 1
        assert splice_msgs[0]["time"] == [t1]
        assert ind_oi.output["time"] == [t0, t1]  # strictly deduplicated!
        assert ind_oi.output["values"]["Open Interest (close)"] == [100.0, 135.0]

        # IndicatorBinding forwards `start` for op="splice"
        outbox = Outbox()
        fake_flow = SimpleNamespace(current=True, replay=None, _replay_transitioning=False, feed=feed_oi, bindings={}, replay_bindings={}, out=outbox)
        binding = IndicatorBinding(fake_flow, "oi-1", {"source": "builtin", "id": "open_interest"}, {})
        binding.feed = feed_oi
        fake_flow.bindings["oi-1"] = binding
        binding(splice_msgs[0])
        assert outbox.items[-1][1][0]["op"] == "splice"
        assert outbox.items[-1][1][0]["start"] == 1

        # Direct _broadcast(op="append") with duplicate timestamp merges in-place cleanly without duplicates!
        ind_oi._broadcast({
            "op": "append",
            "time": [t1],
            "values": {
                "Open Interest (open)": [110.0],
                "Open Interest (high)": [140.0],
                "Open Interest (low)": [110.0],
                "Open Interest (close)": [140.0],
            },
            "colors": {"Open Interest (close)": ["#26A69AFF"]},
        })
        assert ind_oi.output["time"] == [t0, t1]
        assert ind_oi.output["values"]["Open Interest (close)"] == [100.0, 140.0]
        await mgr_oi.aclose()

        # 2. Funding Rate delayed settled append revising closed bar t1 -> splice, NO duplicate timestamps!
        fr_stream = _AsyncStream([
            {
                "type": "replace",
                "page": {
                    "columns": {"time": [_ns(t0)], "rate": ["0.0001"], "intervalHours": ["8"]},
                    "fill": {"state": "done", "problem": None},
                    "hasMoreBefore": False,
                },
            },
        ])
        market_fr = SimpleNamespace(subscribe=lambda i, s, w: _async_return(fr_stream), client=SimpleNamespace())
        feed_fr = _make_feed(inst, [t0, t1], market=market_fr)
        mgr_fr = NativeDerivativesManager(market_fr)
        out_fr: list[dict] = []
        ind_fr = await mgr_fr.attach(feed_fr, {"source": "builtin", "id": "funding_rate"}, {}, out_fr.append)
        await _settle()
        fr_stream.push({"type": "append", "columns": {"time": [_ns(t1)], "rate": ["0.0005"], "intervalHours": ["8"]}})
        await _settle()
        assert out_fr[-1]["op"] == "splice"
        assert out_fr[-1]["start"] == 1
        assert ind_fr.output["time"] == [t0, t1]
        assert ind_fr.output["values"]["Funding rate"][-1] == pytest.approx(0.05)
        await mgr_fr.aclose()

        # 3. Liquidation Flow delayed append revising closed bar t1 -> splice, NO duplicate timestamps!
        lf_stream = _AsyncStream([
            {
                "type": "replace",
                "page": {
                    "columns": {"time": [_ns(t0)], "longUsd": ["1000.0"], "shortUsd": ["2000.0"]},
                    "fill": {"state": "done", "problem": None},
                    "hasMoreBefore": False,
                },
            },
        ])
        market_lf = SimpleNamespace(subscribe=lambda i, s, w: _async_return(lf_stream), client=SimpleNamespace())
        feed_lf = _make_feed(inst, [t0, t1], market=market_lf)
        mgr_lf = NativeDerivativesManager(market_lf)
        out_lf: list[dict] = []
        ind_lf = await mgr_lf.attach(feed_lf, {"source": "builtin", "id": "liquidation_flow"}, {}, out_lf.append)
        await _settle()
        lf_stream.push({"type": "append", "columns": {"time": [_ns(t1)], "longUsd": ["5000.0"], "shortUsd": ["0.0"]}})
        await _settle()
        assert out_lf[-1]["op"] == "splice"
        assert out_lf[-1]["start"] == 1
        assert ind_lf.output["time"] == [t0, t1]
        assert ind_lf.output["values"]["long_liq"] == [1000.0, 5000.0]
        await mgr_lf.aclose()

    asyncio.run(main())


def test_liquidation_flow_disconnect_coverage_post_replace_status_replay_spans_and_fifo(monkeypatch) -> None:
    async def main() -> None:
        inst = _perp_wire("binance", "BTC/USDT:USDT", "BTC", "Binance")
        t0, t1, t2, t3 = T0, T0 + FIVE_MIN, T0 + 2 * FIVE_MIN, T0 + 3 * FIVE_MIN

        # 1. LiquidationFlow disconnect commits [t1, t2 + 1m) and stops fabricating 0.0 during recovering/history_only/failed!
        lf_stream = _AsyncStream([
            {
                "type": "replace",
                "page": {
                    "columns": {"time": [], "longUsd": [], "shortUsd": []},
                    "coveredSpans": [],
                    "fill": {"state": "done", "problem": None},
                    "hasMoreBefore": False,
                },
            },
            {"type": "status", "state": "live", "since": _ns(t1)},
        ])
        market_lf = SimpleNamespace(subscribe=lambda i, s, w: _async_return(lf_stream), client=SimpleNamespace())
        feed_lf = _make_feed(inst, [t0], market=market_lf)
        feed_lf.forming = {"time": t1, "closeTime": t2, "close": 50_000.0}
        mgr_lf = NativeDerivativesManager(market_lf)
        out_lf: list[dict] = []
        ind_lf = await mgr_lf.attach(feed_lf, {"source": "builtin", "id": "liquidation_flow"}, {}, out_lf.append)
        await _settle()

        # Bar t1 closes while live -> 0.0
        feed_lf.columns["time"].append(t1)
        feed_lf.columns["closeTime"].append(t2)
        feed_lf.columns["close"].append(50_000.0)
        feed_lf.forming = {"time": t2, "closeTime": t3, "close": 50_000.0}
        ind_lf.on_appended(feed_lf, 1)
        assert out_lf[-1]["values"]["long_liq"] == [0.0]

        # Stream disconnects mid-bar t2 (at t2 + 1m) -> commits [t1, t2 + 1m), resets _live_covered_since_ms=None,
        # AND broadcasts updated statusText/statusDetail immediately to Legend!
        before_count = len(out_lf)
        lf_stream.push({
            "type": "status",
            "state": "recovering",
            "since": _ns(t2 + MINUTE),
            "statusText": "Reconnecting",
            "statusDetail": "Exchange stream disconnected",
        })
        await _settle()
        assert ind_lf._live_covered_since_ms is None
        assert (t1, t2 + MINUTE) in ind_lf._covered_spans
        assert len(out_lf) > before_count
        assert out_lf[-1]["statusText"] == "Reconnecting"
        assert out_lf[-1]["statusDetail"] == "Exchange stream disconnected"

        # Bar t2 closes while disconnected -> MUST be None (uncovered!), NEVER fabricated 0.0!
        feed_lf.columns["time"].append(t2)
        feed_lf.columns["closeTime"].append(t3)
        feed_lf.columns["close"].append(50_000.0)
        feed_lf.forming = {"time": t3, "closeTime": t3 + FIVE_MIN, "close": 50_000.0}
        ind_lf.on_appended(feed_lf, 1)
        assert out_lf[-1]["values"]["long_liq"] == [None]
        assert out_lf[-1]["values"]["short_liq"] == [None]
        # Bar t1 (closed before disconnect) stays 0.0 when recomputed!
        ind_lf.emit_replace()
        assert out_lf[-1]["values"]["long_liq"] == [None, 0.0, None]
        await mgr_lf.aclose()

        # 2. Post-replace status broadcast works across open_interest, funding_rate, realized_liquidations, liquidation_heatmap!
        remedy = {"label": "Check source", "action": "platform.panels.open_target", "input": {"module": "market"}}
        for ind_id, metric, page_cols in (
            ("open_interest", "open_interest", {"time": [_ns(t0)], "oiUsd": [10e6], "oiCoin": [200.0]}),
            ("funding_rate", "funding_rate", {"time": [_ns(t0)], "rate8h": [0.0001]}),
            ("liquidation_heatmap", "open_interest", {"time": [_ns(t0), _ns(t1)], "oiUsd": [10e6, 15e6], "oiCoin": [200.0, 300.0]}),
        ):
            stream = _AsyncStream([
                _validated_agg_replace(metric=metric, timeframe="5m", columns=page_cols),
            ])
            mkt = SimpleNamespace(
                subscribe_aggregate=lambda *a, **k: _async_return(stream),
                aggregate_series=lambda *a, **k: _async_return(_validated_agg_page(metric=metric, timeframe="5m", columns=page_cols)),
                default_series=lambda i, tf: {"capability": "ohlcv", "timeframe": tf},
                span=lambda *a, **k: _async_return({"columns": {"time": []}}),
                client=SimpleNamespace(read_series=lambda req: _async_return({"columns": {"time": []}})),
            )
            feed_s = _make_feed(inst, [t0, t1], market=mkt)
            mgr_s = NativeDerivativesManager(mkt)
            emitted_s: list[dict] = []
            params = {"scope": "aggregated", "lookback": "24h"} if ind_id == "liquidation_heatmap" else {"scope": "aggregated"}
            await mgr_s.attach(feed_s, {"source": "builtin", "id": ind_id}, params, emitted_s.append)
            await _settle()
            n_before = len(emitted_s)
            stream.push(_validated_agg_status(
                "history_only",
                t1,
                statusText="History only",
                statusDetail="Live feed unavailable",
                problem={
                    "code": "source_unavailable",
                    "message": "Live feed unavailable",
                    "sourceId": None,
                    "status": None,
                    "retryAt": None,
                    "remedy": remedy,
                },
            ))
            await _settle()
            assert len(emitted_s) > n_before, f"{ind_id} swallowed post-replace status!"
            assert emitted_s[-1]["statusText"] == "History only"
            assert emitted_s[-1]["statusDetail"] == "Live feed unavailable"
            assert emitted_s[-1]["remedy"]["action"] == remedy["action"]
            await mgr_s.aclose()

        # RealizedLiquidations post-replace status broadcast too
        rl_stream = _AsyncStream([])
        mkt_rl = SimpleNamespace(
            client=SimpleNamespace(read_series=lambda req: _async_return({"columns": {"time": []}})),
            subscribe=lambda *a, **k: _async_return(rl_stream),
        )
        feed_rl = _make_feed(inst, [t0, t1], market=mkt_rl)
        mgr_rl = NativeDerivativesManager(mkt_rl)
        out_rl: list[dict] = []
        await mgr_rl.attach(feed_rl, {"source": "builtin", "id": "realized_liquidations"}, {}, out_rl.append)
        await _settle()
        rl_before = len(out_rl)
        rl_stream.push({"type": "status", "state": "recovering", "since": _ns(t1), "statusText": "Reconnecting"})
        await _settle()
        assert len(out_rl) > rl_before
        assert out_rl[-1]["statusText"] == "Reconnecting"
        await mgr_rl.aclose()

        # 3. ensure_replay_range updates quiet covered liquidation region from None -> 0.0 when spans_changed (added == 0)!
        call_n = 0

        async def _read_replay_spans(req: dict) -> dict:
            nonlocal call_n
            call_n += 1
            if call_n == 1:
                return {"columns": {"time": []}, "coveredSpans": [{"start": _ns(t0), "end": _ns(t1)}], "hasMoreBefore": False}
            return {"columns": {"time": []}, "coveredSpans": [{"start": _ns(t1), "end": _ns(t2)}], "hasMoreBefore": False}

        mkt_rs = SimpleNamespace(client=SimpleNamespace(read_series=_read_replay_spans))
        feed_rs = _make_feed(inst, [t0], all_times=[t0], replay=True, at=t1 - 1, market=mkt_rs)
        mgr_rs = NativeDerivativesManager(mkt_rs)
        out_rs: list[dict] = []
        ind_rs = await mgr_rs.attach(feed_rs, {"source": "builtin", "id": "liquidation_flow"}, {}, out_rs.append)
        await _settle()
        assert out_rs[-1]["values"]["long_liq"] == [0.0]

        feed_rs.all["time"].append(t1)
        feed_rs.all["closeTime"].append(t2)
        feed_rs.columns["time"].append(t1)
        feed_rs.columns["closeTime"].append(t2)
        feed_rs.columns["close"].append(50_000.0)
        feed_rs.at = t2 - 1
        ind_rs.on_appended(feed_rs, 1)
        assert out_rs[-1]["values"]["long_liq"] == [None]  # Not covered yet before ensure_replay_range!
        await ind_rs.ensure_replay_range(t2)
        assert out_rs[-1]["op"] == "replace"
        assert out_rs[-1]["values"]["long_liq"] == [0.0, 0.0]  # Quiet covered span flipped None -> 0.0!
        await mgr_rs.aclose()

        # 4. Bounded FIFO eviction of _tick_seen_ids / _tick_seen_tuples (never clears recent ticks wholesale!)
        monkeypatch.setattr(lf_mod, "MAX_DERIV_POINTS", 3)
        feed_fifo = _make_feed(inst, [t0], step=30_000, timeframe="30s", market=mkt_rs)
        ind_fifo = mgr_rs._create_instance(("fifo",), feed_fifo, {"id": "liquidation_flow"}, {"scope": "venue"})
        ind_fifo._ingest_liq_ticks_into_bars({
            "time": [_ns(t0 + 1000), _ns(t0 + 2000), _ns(t0 + 3000), _ns(t0 + 4000)],
            "price": ["50000", "50001", "50002", "50003"],
            "size": ["1", "1", "1", "1"],
            "notionalUsd": ["50000", "50001", "50002", "50003"],
            "side": ["long", "long", "long", "long"],
            "eventId": ["e1", "e2", "e3", "e4"],
        })
        assert "e1" not in ind_fifo._tick_seen_ids
        assert ind_fifo._tick_seen_ids == {"e2", "e3", "e4"}
        # Re-ingesting recent e4 is still deduped (returns 0)!
        assert ind_fifo._ingest_liq_ticks_into_bars({
            "time": [_ns(t0 + 4000)],
            "price": ["50003"],
            "size": ["1"],
            "notionalUsd": ["50003"],
            "side": ["long"],
            "eventId": ["e4"],
        }) == 0
        ind_fifo.close()

    asyncio.run(main())


def test_alerts_create_and_update_reject_visual_only_native_indicators(tmp_path: Path) -> None:
    from modules.chart.backend.alerting import Alerts
    from modules.chart.backend.charts import Charts
    from modules.chart.backend.feeds import Hub
    from modules.chart.backend.pine.indicators import Indicators
    from modules.chart.backend.store import Store
    from modules.chart.backend.watchlists import Watchlists

    async def main() -> None:
        inst = _perp_wire("binance", "BTC/USDT:USDT", "BTC", "Binance")
        series = {
            "identityVersion": 1,
            "seriesId": "s:5m",
            "instrumentId": inst["instrumentId"],
            "capability": "ohlcv",
            "timeframe": "5m",
            "priceBasis": "last",
            "sessionScope": "continuous",
            "adjustment": "not_applicable",
            "adjustmentAnchor": None,
            "importId": None,
        }
        store = Store(tmp_path / "chart.db")
        engine = PineEngine(tmp_path / "logs")
        catalog = Catalog(engine, tmp_path / "user")
        pins = Pins(catalog, tmp_path / "pins")
        fake_market = SimpleNamespace(
            client=SimpleNamespace(),
            subscribe=lambda *a, **k: _async_return(_AsyncStream([])),
        )
        hub = Hub(fake_market)
        indicators = Indicators(engine, catalog, hub)
        charts = Charts(store, fake_market, lambda *a: None)
        watchlists = Watchlists(fake_market)
        notifier = SimpleNamespace(deliver=lambda *a, **k: _async_return({}))
        alerts = Alerts(store, hub, indicators, pins, watchlists, charts, lambda ws, msg: None, notifier)

        def _spec(ind_id: str, output: str, params: dict | None = None) -> dict:
            return {
                "target": {"kind": "series", "instrument": inst, "series": series, "chartId": None},
                "conditions": [{
                    "left": {
                        "kind": "indicator",
                        "definition": {"source": "builtin", "id": ind_id},
                        "params": params or {},
                        "output": output,
                    },
                    "op": "greater",
                    "right": {"kind": "value", "value": 100.0},
                }],
                "frequency": "once",
                "expiresAt": None,
                "message": "test",
                "name": None,
                "channels": {"toast": False, "sound": False, "mobile": False},
            }

        try:
            # Alerts.create MUST reject liquidation_heatmap (visual-only, empty NATIVE_OUTPUTS)
            with pytest.raises(ContractError) as exc_lh:
                await alerts.create("w1", _spec("liquidation_heatmap", "any"))
            assert exc_lh.value.code == "invalid_input"

            # Alerts.create MUST reject realized_liquidations in lookback_bars mode (visual-only!)
            with pytest.raises(ContractError) as exc_rl_lb:
                await alerts.create("w1", _spec("realized_liquidations", "any", {"rangeMode": "lookback_bars"}))
            assert exc_rl_lb.value.code == "invalid_input"

            # Alerts.create MUST reject realized_liquidations in visible mode as unsupported
            with pytest.raises(ContractError) as exc_rl_vis:
                await alerts.create("w1", _spec("realized_liquidations", "any", {"rangeMode": "visible"}))
            assert exc_rl_vis.value.code == "unsupported"

            # Valid open_interest alert creates cleanly, and Alerts.update MUST reject switching to visual-only!
            created = await alerts.create("w1", _spec("open_interest", "Open Interest (close)"))
            assert created["state"] == "active"

            with pytest.raises(ContractError) as exc_upd_lh:
                await alerts.update("w1", created["id"], created["revision"], _spec("liquidation_heatmap", "any"))
            assert exc_upd_lh.value.code == "invalid_input"

            with pytest.raises(ContractError) as exc_upd_rl:
                await alerts.update(
                    "w1", created["id"], created["revision"],
                    _spec("realized_liquidations", "any", {"rangeMode": "lookback_bars"}),
                )
            assert exc_upd_rl.value.code == "invalid_input"
        finally:
            await alerts.close()
            await indicators.derivatives.aclose()
            await hub.close()
            store.close()

    asyncio.run(main())


def test_funding_rate_meta_percent_format_and_crisp_liquidation_heatmap_step() -> None:
    """Browser-acceptance regressions: funding_rate carries format='percent' and heatmap uses ~0.12% tick-aligned step."""
    # 1. Crisp ~0.12% tick-aligned liquidation heatmap step (not chunky 0.25% slabs)
    assert compute_price_grid_step(100_000.0, 0.1) == pytest.approx(120.0)
    assert compute_price_grid_step(50_000.0, 0.5) == pytest.approx(60.0)
    assert compute_price_grid_step(100.0, 0.05) == pytest.approx(0.15)  # ceil(0.12 / 0.05) * 0.05

    # 2. Funding rate emits format='percent' with precision 4 (8h/interval) and 2 (annual)
    async def main() -> None:
        inst = _perp_wire("binance", "BTC/USDT:USDT", "BTC", "Binance")
        for display, expected_prec in (("8h", 4), ("annual", 2), ("interval", 4)):
            stream = _AsyncStream([
                {
                    "type": "replace",
                    "page": {
                        "columns": {"time": [_ns(T0)], "rate": ["0.0001"], "intervalHours": [8.0]},
                        "fill": {"state": "done", "problem": None},
                        "hasMoreBefore": False,
                    },
                },
            ])
            market = SimpleNamespace(subscribe=lambda i, s, w, st=stream: _async_return(st), client=SimpleNamespace())
            feed = _make_feed(inst, [T0, T0 + FIVE_MIN], market=market)
            mgr = NativeDerivativesManager(market)
            emitted: list[dict] = []
            await mgr.attach(feed, {"source": "builtin", "id": "funding_rate"}, {"display": display}, emitted.append)
            await _settle()
            plot_meta = emitted[-1]["meta"][0]
            assert plot_meta["format"] == "percent"
            assert plot_meta["precision"] == expected_prec
            await mgr.aclose()

    asyncio.run(main())


def test_open_interest_flat_closed_bars_with_live_forming_variation_does_not_recurse() -> None:
    """1m chart consuming 5m OI points stays in line mode when forming bar gets a live observation (no RecursionError)."""
    async def main() -> None:
        inst = _perp_wire("binance", "BTC/USDT:USDT", "BTC", "Binance")
        t0, t1, t2 = T0, T0 + MINUTE, T0 + 2 * MINUTE
        stream = _AsyncStream([
            {
                "type": "replace",
                "page": {
                    "columns": {
                        "time": [_ns(t0)],
                        "value": ["100.0"],
                        "valueQuote": ["5000000.0"],
                    },
                    "fill": {"state": "done", "problem": None},
                    "hasMoreBefore": False,
                },
            },
        ])
        market = SimpleNamespace(subscribe=lambda i, s, w: _async_return(stream), client=SimpleNamespace())
        feed = _make_feed(inst, [t0, t1], step=MINUTE, timeframe="1m", market=market)
        feed.forming = {"time": t2, "closeTime": t2 + MINUTE, "close": 50_000.0}
        mgr = NativeDerivativesManager(market)
        emitted: list[dict] = []
        await mgr.attach(feed, {"source": "builtin", "id": "open_interest"}, {"scope": "venue"}, emitted.append)
        await _settle()
        assert emitted[0]["op"] == "replace"
        assert emitted[0]["meta"][0]["kind"] == "plot"

        # Live 30s observation differs from carried 100.0 -> forming bar has O != C, H != L.
        stream.push({"type": "update", "row": {"time": _ns(t2 + 20_000), "value": "125.5", "valueQuote": "6275000.0"}})
        await _settle()
        assert emitted[-1]["op"] == "update"
        assert emitted[-1]["values"]["Open Interest (close)"] == [125.5]
        assert "Open Interest (close)" in emitted[-1]["colors"]
        await mgr.aclose()

    asyncio.run(main())
