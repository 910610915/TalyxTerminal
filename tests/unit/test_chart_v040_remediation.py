"""Comprehensive unit tests for Chart v0.4.0 Wave 2 Block 4 remediation (C-01..C-05)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from talyx_sdk import ContractError

from modules.chart.backend import bars as wire_bars
from modules.chart.backend import commands, research
from modules.chart.backend.app import ChartApp
from modules.chart.backend.document import ChartDocument, Comparison
from modules.chart.backend.feeds import Feed, Hub
from modules.chart.backend.flow_replay import bars_item
from modules.chart.backend.marketdata import pine_period
from modules.chart.backend.models import ResearchLayer, ResearchWindow
from modules.chart.backend.pine import intrabars
from modules.chart.backend.pine.worker import _smoke_tf_ms
from vocabulary.identity import series_id


def _crypto_inst(inst_id: str = "vi1_bybit_btc", symbol: str = "BTC/USDT") -> dict:
    return {
        "identityVersion": 1,
        "instrumentId": inst_id,
        "venueId": "bybit",
        "symbol": symbol,
        "displaySymbol": symbol,
        "marketType": "swap",
        "assetClass": "crypto",
        "calendarId": "24_7",
        "adjustmentEligible": False,
    }


def _equity_inst(inst_id: str = "vi2_us_aapl", symbol: str = "AAPL") -> dict:
    return {
        "identityVersion": 2,
        "instrumentId": inst_id,
        "venueId": "US",
        "symbol": symbol,
        "displaySymbol": symbol,
        "marketType": "spot",
        "assetClass": "equity",
        "calendarId": "XNYS",
        "adjustmentEligible": True,
    }


def _make_series(inst: dict, tf: str, basis: str = "last") -> dict:
    spec = {
        "identityVersion": 1,
        "instrumentId": inst["instrumentId"],
        "capability": "ohlcv",
        "timeframe": tf,
        "priceBasis": basis,
        "sessionScope": "continuous" if inst["calendarId"] == "24_7" else "regular",
        "adjustment": "not_applicable" if inst["assetClass"] == "crypto" else "split",
        "adjustmentAnchor": None,
        "importId": None,
    }
    return {**spec, "seriesId": series_id(spec)}


def _wire_columns(times_ms: list[int], base: float = 100.0, step_ms: int = 1_000) -> dict:
    return {
        "time": [str(t * 1_000_000) for t in times_ms],
        "closeTime": [str((t + step_ms) * 1_000_000) for t in times_ms],
        "open": [str(base)] * len(times_ms),
        "high": [str(base + 1)] * len(times_ms),
        "low": [str(base - 1)] * len(times_ms),
        "close": [str(base + 0.5)] * len(times_ms),
        "volume": ["10"] * len(times_ms),
    }


def _empty_wire_columns() -> dict:
    return _wire_columns([])


def test_c01_sub_minute_partial_and_live_only_state_machine():
    async def scenario():
        inst = _crypto_inst()
        ser = _make_series(inst, "1s")
        market = SimpleNamespace(
            price_increment=lambda _i: asyncio.sleep(0, result="0.1"),
            timezone=lambda _c: asyncio.sleep(0, result="UTC"),
        )
        hub = Hub(market)
        feed = Feed(hub, ser["seriesId"], inst, ser, start=None, skip_subscribe=True)

        # 1. Actively filling -> partial=True, not liveOnly
        await feed.replace({
            "columns": _wire_columns([1_000]),
            "forming": None,
            "hasMoreBefore": True,
            "fill": {"state": "filling", "problem": None},
        })
        item_filling = bars_item(feed, "replace", 0)
        assert item_filling.get("partial") is True
        assert item_filling.get("liveOnly") is None

        # 2. Sub-minute non-fatal archive delay ("Fills in later" / no_data):
        #    NOT stuck in partial, marks live_only=True, whole is set (alerts wait_whole() unblocked!).
        await feed.take({
            "type": "status",
            "state": "live",
            "since": str(2_000 * 1_000_000),
            "problem": {"code": "no_data", "message": "Fills in later"},
        })
        assert feed.live_only is True
        assert feed.status["problem"] is None

        await feed.replace({
            "columns": _empty_wire_columns(),
            "forming": None,
            "hasMoreBefore": True,
            "fill": {"state": "failed", "problem": {"code": "no_data", "message": "Fills in later"}},
        })
        assert feed.is_filling is False
        assert feed.live_only is True
        assert feed.whole.is_set() is True
        assert feed.fill_problem is None
        item_live_only = bars_item(feed, "replace", 0)
        assert "partial" not in item_live_only
        assert item_live_only.get("liveOnly") is True

        # wait_whole() returns immediately so indicator alerts attach cleanly on live-only 1s feeds!
        await asyncio.wait_for(feed.wait_whole(), timeout=0.5)

        # Live tick updates and appends are preserved even if another empty archive-delay replace arrives later.
        await feed.take({
            "type": "append",
            "columns": _wire_columns([2_000]),
        })
        assert feed.columns["time"] == [1_000, 2_000]

        # 3. Genuine non-archive failure (e.g. network_unreachable): is_filling is False so no stuck partial pill.
        await feed.replace({
            "columns": _wire_columns([2_000]),
            "forming": None,
            "hasMoreBefore": False,
            "fill": {"state": "failed", "problem": {"code": "network_unreachable", "message": "Proxy down"}},
        })
        assert feed.is_filling is False
        assert "partial" not in bars_item(feed, "replace", 0)

    asyncio.run(scenario())


def test_c01_extend_stops_on_unavailable_without_skipping_time_and_crosses_closed_none_gaps():
    async def scenario():
        inst = _crypto_inst()
        ser = _make_series(inst, "1s")
        t_today = 1_700_100_000_000
        calls: list[tuple[int, int]] = []

        # 1. Locked D-01: default left-scroll (to=None) MUST NOT skip across an unavailable trading gap
        #    and fragment the timeline; it stops cleanly with live_only=True, restrained historyNotice,
        #    and keeps has_more_before=True so explicit Go to date can still jump to yesterday's archive.
        async def older_unavail(_inst, _ser, before_ms: int, limit: int):
            calls.append((before_ms, limit))
            return {
                "columns": _empty_wire_columns(),
                "hasMoreBefore": True,
                "nextBefore": str((before_ms - 10 * 3_600_000) * 1_000_000),
                "gaps": [{
                    "start": str((before_ms - 3_600_000) * 1_000_000),
                    "end": str(before_ms * 1_000_000),
                    "reason": "unavailable",
                    "problem": {"code": "no_data", "message": "Bybit only provides the latest ~1,000 trades for today's 1s chart."},
                }],
                "fill": {"state": "complete", "problem": None},
            }

        hub = Hub(SimpleNamespace(older=older_unavail))
        feed = Feed(hub, ser["seriesId"], inst, ser, start=None, skip_subscribe=True)
        feed.mark_live_ready()
        feed.columns = wire_bars.columns(_wire_columns([t_today]))
        feed.has_more_before = True

        res_unavail = await feed.extend(bars=100, slide=True)
        assert len(calls) == 1
        assert res_unavail["loaded"] == 0
        assert res_unavail["reachedStart"] is False
        assert "Bybit" in (res_unavail.get("historyNotice") or "")
        assert feed.live_only is True
        assert feed.has_more_before is True
        assert feed.columns["time"] == [t_today]

        # 2. Genuine market-closed "none" spans (weekends/holidays) still hop cleanly without blocking scrollback.
        calls_none: list[tuple[int, int]] = []

        async def older_none(_inst, _ser, before_ms: int, limit: int):
            calls_none.append((before_ms, limit))
            if len(calls_none) == 1:
                return {
                    "columns": _empty_wire_columns(),
                    "hasMoreBefore": True,
                    "nextBefore": str((before_ms - 7_200_000) * 1_000_000),
                    "gaps": [{"start": str((before_ms - 7_200_000) * 1_000_000), "end": str(before_ms * 1_000_000), "reason": "none"}],
                    "fill": {"state": "complete", "problem": None},
                }
            prev = [before_ms - 3_000, before_ms - 2_000, before_ms - 1_000]
            return {
                "columns": _wire_columns(prev),
                "hasMoreBefore": True,
                "gaps": [],
                "fill": {"state": "complete", "problem": None},
            }

        hub2 = Hub(SimpleNamespace(older=older_none))
        feed2 = Feed(hub2, ser["seriesId"], inst, ser, start=None, skip_subscribe=True)
        feed2.mark_live_ready()
        feed2.columns = wire_bars.columns(_wire_columns([t_today]))
        feed2.has_more_before = True

        res_none = await feed2.extend(bars=100, slide=True)
        assert len(calls_none) == 2
        assert calls_none[1][0] == t_today - 7_200_000
        assert res_none["loaded"] == 3
        assert len(feed2.columns["time"]) == 4

    asyncio.run(scenario())


def test_c02_feed_retry_reloads_live_and_historical_feeds_with_402_and_bypasses_throttle():
    async def scenario():
        inst = _crypto_inst()
        ser = _make_series(inst, "1m")
        subs: list[int] = []

        class FakeSub:
            def __aiter__(self):
                return self

            async def __anext__(self):
                await asyncio.sleep(10)
                raise StopAsyncIteration

            async def close(self):
                return None

        async def subscribe(_inst, _ser, _warmup):
            subs.append(1)
            return FakeSub()

        hub = Hub(SimpleNamespace(subscribe=subscribe))
        feed = Feed(hub, ser["seriesId"], inst, ser, start=None, skip_subscribe=True)
        feed.mark_live_ready()
        feed.columns = wire_bars.columns(_wire_columns([60_000], step_ms=60_000))
        feed.status = {
            "type": "status",
            "state": "live",
            "since": 60_000,
            "problem": {"code": "payment_required", "message": "Confirm paid fetch"},
        }
        feed.fill_problem = feed.status["problem"]

        # Even without force=True, active payment problem triggers re-subscribe on a live feed with existing bars!
        reloaded = await feed.retry()
        assert reloaded is True
        assert len(subs) == 1
        assert feed.status is None
        assert feed.fill_problem is None

        # Forced retry with bypass_throttle=True succeeds immediately without waiting 3s.
        feed.status = {"type": "status", "state": "live", "since": 60_000, "problem": None}
        reloaded_fast = await feed.retry(force=True, bypass_throttle=True)
        assert reloaded_fast is True
        assert len(subs) == 2

        await feed.close()

        # Also verify HISTORICAL_WINDOW feed reloads via _refresh_historical on force=True!
        hist_calls: list[int] = []

        async def older(_inst, _ser, before_ms: int, _limit: int):
            hist_calls.append(before_ms)
            return {
                "columns": _wire_columns([60_000, 120_000], step_ms=60_000),
                "hasMoreBefore": False,
                "fill": {"state": "complete", "problem": None},
            }

        hist_hub = Hub(SimpleNamespace(older=older, subscribe=subscribe))
        hist_feed = Feed(hist_hub, ser["seriesId"], inst, ser, start=None, skip_subscribe=True)
        hist_feed.columns = wire_bars.columns(_wire_columns([60_000], step_ms=60_000))
        hist_feed.status = {
            "type": "status",
            "state": "history_only",
            "since": 60_000,
            "problem": {"code": "payment_required", "message": "Confirm paid fetch"},
        }
        assert hist_feed.is_historical is True
        assert await hist_feed.retry(force=True, bypass_throttle=True) is True
        assert len(hist_calls) == 1
        assert hist_feed.columns["time"] == [60_000, 120_000]
        assert hist_feed.status["problem"] is None
        await hist_feed.close()

    asyncio.run(scenario())


def test_c03_pine_period_and_smoke_tf_ms_normalize_monthly_and_seconds():
    assert pine_period("1mo") == "1M"
    assert pine_period("1M") == "1M"
    assert pine_period("3mo") == "3M"
    assert pine_period("12mo") == "12M"
    assert pine_period("1s") == "1S"
    assert pine_period("4h") == "240"

    assert _smoke_tf_ms("1mo") == 30 * 86_400_000
    assert _smoke_tf_ms("3mo") == 90 * 86_400_000
    assert _smoke_tf_ms("12mo") == 360 * 86_400_000
    assert _smoke_tf_ms("1M") == 30 * 86_400_000
    assert _smoke_tf_ms("10s") == 10_000
    assert _smoke_tf_ms("1y") == 365 * 86_400_000


def test_c04_comparison_sub_minute_guard_and_1s_intrabar_in_process(monkeypatch):
    btc = _crypto_inst()
    aapl = _equity_inst()
    doc = ChartDocument(
        id="c1",
        instrument=btc,
        series=_make_series(btc, "5m"),
        comparisons=[
            Comparison(id="cmp-aapl", instrument=aapl, series=_make_series(aapl, "5m"), scale="same_percent"),
            Comparison(id="cmp-btc", instrument=btc, series=_make_series(btc, "5m"), scale="same_percent"),
        ],
    )
    # Direct commands.apply switching main chart to 1s clamps equity comparison to 1m while crypto follows 1s.
    switched = commands.apply(doc, [{"type": "selection.set", "instrument": btc, "series": _make_series(btc, "1s")}])
    by_id = {c.id: c.series["timeframe"] for c in switched.comparisons}
    assert by_id == {"cmp-aapl": "1m", "cmp-btc": "1s"}

    # Switching back to 15m syncs both comparisons to 15m again.
    restored = commands.apply(switched, [{"type": "selection.set", "instrument": btc, "series": _make_series(btc, "15m")}])
    assert {c.id: c.series["timeframe"] for c in restored.comparisons} == {"cmp-aapl": "15m", "cmp-btc": "15m"}

    # Intrabars.open on 1S chart requesting 1S serves SameBarFeed in-process without spawning TalyxFeed!
    called_talyx_feed = False

    def fail_talyx_feed(*_a, **_kw):
        nonlocal called_talyx_feed
        called_talyx_feed = True
        raise AssertionError("Should not open a secondary TalyxFeed for 1S on 1S")

    monkeypatch.setattr(intrabars, "TalyxFeed", fail_talyx_feed)
    fake_lib = SimpleNamespace(
        syminfo=SimpleNamespace(period="1S", tickerid="OKX:BTC/USDT"),
        open=100.0, high=102.0, low=99.0, close=101.0, volume=25.0,
    )
    monkeypatch.setattr(intrabars, "lib", fake_lib)
    mgr = intrabars.Intrabars(
        chart=SimpleNamespace(config=SimpleNamespace()),
        contexts={"s1": {"is_ltf": True, "ohlcv_fields": ["high", "low", "open", "close", "volume"], "ohlcv_tuple": True}},
        signal_fn=lambda *a, **k: None,
        read_fn=lambda *a, **k: [],
        wait_fn=lambda *a, **k: None,
    )
    feed_obj = mgr.open("s1", "OKX:BTC/USDT", "1S")
    assert isinstance(feed_obj, intrabars.SameBarFeed)
    assert called_talyx_feed is False
    assert feed_obj.window() == [(102.0, 99.0, 100.0, 101.0, 25.0)]


def test_c05_research_per_side_downsample_safe_types_copy_and_inflight_prune(tmp_path: Path):
    # 1. Per-side downsampling preserves exits even when buys vastly outnumber sells.
    times = np.arange(3_200, dtype=np.int64) * 1_000
    prices = np.linspace(100.0, 150.0, 3_200)
    sides = ["buy"] * 3_000 + ["sell"] * 200
    idx = research._downsample_indices(times, prices, limit=400, sides=sides)
    assert idx.size <= 400
    assert np.all(idx[:-1] < idx[1:])
    sampled_sides = [sides[int(i)] for i in idx]
    assert sampled_sides.count("sell") == 200  # all 200 exits preserved!
    assert sampled_sides.count("buy") == 200

    # 2. Safe float64 conversion & invalid side filtering on Parquet (never 500s, never coerces "hold" -> "buy").
    pq_path = tmp_path / "mixed.parquet"
    table = pa.table({
        "time": pa.array([1_000, 2_000, 3_000, 4_000], type=pa.int64()),
        "side": pa.array(["BUY", "sell", "hold", "buy"], type=pa.string()),
        "price": pa.array(["100.5", "bad_price", "102.0", "103.25"], type=pa.string()),
        "quantity": pa.array([1.0, 2.0, 3.0, 4.0], type=pa.float64()),
    })
    pq.write_table(table, pq_path)
    sliced = research.slice_marker_parquet(pq_path, limit=100)
    assert sliced["total"] == 2
    assert [(m["side"], m["price"]) for m in sliced["markers"]] == [("buy", 100.5), ("buy", 103.25)]

    # 3. _persist_sidecar copies independently (never hard-links to mutable source).
    src = tmp_path / "src.parquet"
    dst = tmp_path / "dst.parquet"
    src.write_bytes(b"original-bytes")
    research._persist_sidecar(src, dst)
    src.write_bytes(b"mutated-bytes")
    assert dst.read_bytes() == b"original-bytes"

    # 4. In-flight digest pinning protects uncommitted sidecar from concurrent prune_unreferenced_layers().
    chart_data = tmp_path / "chart"
    chart_data.mkdir()
    app = ChartApp(SimpleNamespace(), chart_data, tmp_path / "indicators")
    inst = _crypto_inst()

    async def fake_instrument(iid: str):
        return inst, None

    app.market = SimpleNamespace(
        instrument=fake_instrument,
        default_series=lambda i, tf, **kw: _make_series(i, tf, kw.get("price_basis") or "last"),
    )
    app.charts.market = app.market
    layer = ResearchLayer(
        id="run:pin",
        label="Pinned",
        instrumentId=inst["instrumentId"],
        timeframe="1m",
        adjustment="raw",
        window=ResearchWindow(**{"from": "2026-01-01T00:00:00Z", "to": "2026-01-01T01:00:00Z"}),
        panes=[],
        series=[],
        markers=[{"time": "2026-01-01T00:01:00Z", "side": "buy", "price": 100.0, "quantity": 1.0}],
    )

    async def run_pin():
        pinned: list[str] = []
        saved = await app.charts.prepare_layer(layer, inst, pin_into=pinned)
        digest = saved.digest
        sidecar_json = chart_data / "research_layers" / f"{digest}.json"
        assert sidecar_json.is_file()
        # Concurrent prune BEFORE commit MUST NOT delete the in-flight pinned sidecar!
        app.charts.prune_unreferenced_layers()
        assert sidecar_json.is_file()
        # Once unpinned without committing, a subsequent prune cleans up the orphan.
        app.charts._unpin_layer_digests(pinned, committed=False)
        app.charts.prune_unreferenced_layers()
        assert not sidecar_json.exists()
        await app.close()

    asyncio.run(run_pin())


def test_c04_volume_profiles_use_bar_index_on_sparse_1s_bars(tmp_path: Path):
    """SVP, FRVP, and VRVP (including Right of bars & Left) render via xloc.bar_index on sparse 1s bars."""
    from modules.chart.backend.pine.engine import PineEngine
    from modules.chart.backend.pine.indicators import Catalog
    from modules.chart.backend.pine.visible import VIEW

    base = 1_700_000_000_000
    # Sparse 1s bars: irregular multi-second gaps (0s, 1s, 15s, 40s, 90s, 120s, 180s, 250s, 310s, 400s).
    offsets = [0, 1, 15, 40, 90, 120, 180, 250, 310, 400]
    cols = {
        "time": [base + s * 1_000 for s in offsets],
        "closeTime": [base + (s + 1) * 1_000 for s in offsets],
        "open": [100.0 + i * 0.1 for i in range(len(offsets))],
        "high": [101.0 + i * 0.1 for i in range(len(offsets))],
        "low": [99.5 + i * 0.1 for i in range(len(offsets))],
        "close": [100.5 + i * 0.1 for i in range(len(offsets))],
        "volume": [10.0 + i for i in range(len(offsets))],
    }
    from tests.unit.chart.test_pine_engine import SYMINFO

    syminfo = {**SYMINFO, "period": "1S"}

    async def scenario():
        engine = PineEngine(tmp_path / "logs")
        catalog = Catalog(engine, tmp_path / "user_ind")
        engine.set_series("s1s", syminfo, cols, None)

        async def run_ind(name: str, params: dict) -> dict:
            got: list[dict] = []
            ready = asyncio.Event()

            def _listener(item: dict) -> None:
                got.append(item)
                ready.set()

            defn = catalog.definition({"source": "builtin", "id": name})
            await engine.attach("s1s", defn, params, _listener)
            await asyncio.wait_for(ready.wait(), timeout=15.0)
            assert got[0].get("op") != "error", f"Indicator {name} failed: {got[0]}"
            return got[0]

        try:
            svp = await run_ind("session_volume_profile", {})
            assert svp["drawings"]["boxes"]
            assert all(b["xloc"] == "bar_index" for b in svp["drawings"]["boxes"])
            assert svp["drawings"]["lines"][0]["xloc"] == "bar_index"

            frvp = await run_ind("fixed_range_volume_profile", {"start_time": cols["time"][0]})
            assert frvp["drawings"]["boxes"]
            assert all(b["xloc"] == "bar_index" for b in frvp["drawings"]["boxes"])
            assert frvp["drawings"]["lines"][0]["xloc"] == "bar_index"

            view = {"left": cols["time"][0], "right": cols["time"][-1], "rightMargin": 0}
            for placement in ("Right of bars", "Left"):
                vrvp = await run_ind("visible_range_volume_profile", {VIEW: view, "placement": placement})
                assert vrvp["drawings"]["boxes"]
                assert all(b["xloc"] == "bar_index" for b in vrvp["drawings"]["boxes"])
                assert vrvp["drawings"]["lines"][0]["xloc"] == "bar_index"
        finally:
            await engine.close()

    asyncio.run(scenario())


def test_c01_sub_minute_extend_handles_transient_archive_errors_cleanly_while_raising_402():
    """Sub-minute Feed.extend must NOT explode with HTTP 503 on transient/archive-delay older errors
    when bars are already present, while still raising payment_required (402)."""

    async def scenario():
        inst = _crypto_inst("okx")
        series = _make_series(inst, "15s")
        err_to_raise: list[ContractError] = [ContractError("source_unavailable", "archive timeout")]

        async def older_raises(_inst, _ser, _before, _limit):
            raise err_to_raise[0]

        feed = Feed(SimpleNamespace(market=SimpleNamespace(older=older_raises)), "k-15s", inst, series, None)
        feed.columns["time"] = [1_700_000_000_000, 1_700_000_015_000]
        for col in ("open", "high", "low", "close", "volume"):
            feed.columns[col] = [100.0, 101.0]
        feed.columns["close_time"] = [1_700_000_015_000, 1_700_000_030_000]
        feed.has_more_before = True

        res = await feed.extend(bars=500, slide=True)
        assert res["loaded"] == 0

        err_to_raise[0] = ContractError("no_data", "Fills in later")
        res2 = await feed.extend(bars=500, slide=True)
        assert res2["loaded"] == 0
        assert feed.live_only is True

        err_to_raise[0] = ContractError("payment_required", "Confirm paid download")
        with pytest.raises(ContractError) as exc_info:
            await feed.extend(bars=500, slide=True)
        assert exc_info.value.code == "payment_required"

    asyncio.run(scenario())
