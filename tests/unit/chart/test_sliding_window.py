"""Comprehensive backend tests for Chart v0.3.9 unlimited history & 50,000-bar sliding window.

Covers:
- 50,000-bar sliding left/right pagination with right-trim & left-trim
- One-step deep-history jump (with warmup, without stepping backward from today)
- Smooth re-attach on right-edge drag (retaining 50k window) vs explicit jump_latest (shared live 10k)
- Historical feed lifecycle (wait_whole, retry, chart_summary seriesId@chartId, read_data hasMoreAfter/last)
- Dual-chart same-symbol isolation for request.security + PointsFeed (zero contamination on live chart/alert)
- Anchored VWAP pre-window prefix accuracy (< 1e-9 vs direct), missing-volume parity, Heikin Ashi, revision cache invalidation
- Deep-history Replay start, TF switch, >cap step extension with bounded memory & lockstep caches
- Renko pinned box_size across private sliding feed switch
- 50,000-bar streaming export via FileRef + GET /charts/export/{download_id} (no 16 MiB inline base64)
"""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from modules.chart.backend import actions, avwap, routes
from modules.chart.backend.app import ChartApp
from modules.chart.backend.derived import PointsFeed
from modules.chart.backend.document import COMMANDS
from modules.chart.backend.marketdata import Market
from modules.chart.backend.pine.engine import PineEngine
from modules.chart.backend.wire import (
    Backfill,
    ChartCommit,
    ChartCreate,
    ChartTarget,
    ExportChart,
    ReplayStart,
    ReplayStep,
)
from tests.unit.chart.fake_market import BTC, ETH, FakeMarket, series_of

MINUTE = 60_000
BASE_TS = 1_609_459_200_000  # 2021-01-01T00:00:00Z


def make_rows(count: int, *, start_ms: int = BASE_TS, step_ms: int = MINUTE,
              base_price: float = 100.0, amp: float = 1.0, missing_vol_at: set[int] | None = None) -> list[dict]:
    rows = []
    px = base_price
    for i in range(count):
        delta = amp * (((i % 7) - 3) * 0.25)
        o = px
        c = max(1.0, o + delta)
        h = max(o, c) + amp * 0.5
        lo = max(0.5, min(o, c) - amp * 0.5)
        vol = None if (missing_vol_at and i in missing_vol_at) else (10.0 + (i % 13) * 2.5)
        rows.append({
            "time": start_ms + i * step_ms,
            "closeTime": start_ms + (i + 1) * step_ms,
            "open": o,
            "high": h,
            "low": lo,
            "close": c,
            "volume": vol,
        })
        px = c
    return rows


def commit(chart_id: str, revision: int, *commands: dict) -> ChartCommit:
    return ChartCommit(chartId=chart_id, baseRevision=revision, commands=COMMANDS.validate_python(list(commands)))


class Reader:
    def __init__(self, stream):
        self.stream = stream
        self.items: list[dict] = []

    async def until(self, predicate, timeout: float = 15.0) -> dict:
        async def wait():
            while True:
                item = await anext(self.stream)
                self.items.append(item)
                if predicate(item):
                    return item
        return await asyncio.wait_for(wait(), timeout)


async def wait_new_session(market: FakeMarket, prev_count: int):
    for _ in range(500):
        if len(market.sessions) > prev_count:
            return market.sessions[-1]
        await asyncio.sleep(0.01)
    raise AssertionError(f"Expected new session after {prev_count}, got {len(market.sessions)}")


def test_50k_sliding_window_left_right_smooth_reattach_and_jump_latest(tmp_path):
    """Slide left past 50k (right-trim + detach), slide right (left-trim + smooth re-attach retaining 50k),
    and click jump_latest to cleanly return to the shared live 10k feed."""
    async def main_concurrent():
        market = FakeMarket()
        all_rows = make_rows(65_000, start_ms=BASE_TS)
        market.older = all_rows
        app = ChartApp(market, tmp_path / "data2", tmp_path / "indicators2")
        state = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m"))
        cid = state["chartId"]
        reader = Reader(await app.chart_stream("w1", cid))
        live_session = await market.session(BTC["instrumentId"])
        live_session.replace(all_rows[-10_000:], has_more_before=True)
        live_session.status("live")
        first = await reader.until(lambda x: x["type"] == "bars" and x["op"] == "replace")
        assert len(first["time"]) == 10_000
        assert first["hasMoreBefore"] is True
        assert first["hasMoreAfter"] is False

        prev_n = len(market.sessions)
        bf_task = asyncio.create_task(app.backfill("w1", Backfill(chartId=cid, bars=45_000)))
        priv_session = await wait_new_session(market, prev_n)
        priv_session.replace(all_rows[-10_000:], has_more_before=True)
        res_left = await bf_task

        assert res_left["loaded"] == 45_000
        assert res_left["limitReached"] is False
        assert res_left["hasMoreAfter"] is True
        assert priv_session.closed is True  # detached from live market.session when right-trimmed

        flow = app.flow("w1", cid)
        feed = flow.feed.raw
        assert len(feed.columns["time"]) == 50_000
        assert feed.columns["time"][0] == all_rows[10_000]["time"]
        assert feed.columns["time"][-1] == all_rows[59_999]["time"]
        assert feed.has_more_before is True
        assert feed.has_more_after is True
        assert feed._historical is True

        # Historical feed lifecycle checks: wait_whole succeeds immediately; retry(force=False) does NOT subscribe!
        await feed.wait_whole()
        sessions_before = len(market.sessions)
        assert await feed.retry(force=False) is False
        assert len(market.sessions) == sessions_before
        assert await feed.retry(force=True) is True
        assert len(market.sessions) == sessions_before  # refreshed via read_series, zero live session!

        # chart_summary resolves seriesId@chartId, and read_data exposes window.last + window.hasMoreAfter.
        summary = actions.chart_summary(app, app.charts.entry("w1", cid), "w1")
        assert summary["status"]["state"] == "live"
        call_ctx = SimpleNamespace(workspace_id="w1")
        data = await actions.read_data(app, {"chartId": cid, "limit": 5}, call_ctx)
        assert data["window"]["bars"] == 50_000
        assert data["window"]["hasMoreAfter"] is True
        assert data["window"]["last"] == actions.iso(all_rows[59_999]["time"])

        # Slide forward back to live -> smooth re-attach retains 50k window (NEVER truncates back to 10k!).
        prev_n = len(market.sessions)
        fwd_task = asyncio.create_task(app.backfill("w1", Backfill(chartId=cid, bars=10_000, direction="forward")))
        reattach_session = await wait_new_session(market, prev_n)
        res_fwd = await fwd_task
        assert res_fwd["loaded"] == 5_000
        assert res_fwd["hasMoreAfter"] is False
        assert res_fwd["reattached"] is True
        assert len(feed.columns["time"]) == 50_000
        assert feed.columns["time"][-1] == all_rows[-1]["time"]

        # Live session sends its 10k replace + 1 new bar: must keep 50k window, NOT truncate to 10k!
        new_bar = make_rows(1, start_ms=all_rows[-1]["time"] + MINUTE)[0]
        reattach_session.replace([*all_rows[-9_999:], new_bar], has_more_before=True)
        for _ in range(100):
            if feed.columns["time"][-1] == new_bar["time"]:
                break
            await asyncio.sleep(0.02)
        assert len(feed.columns["time"]) == 50_000
        assert feed.columns["time"][-1] == new_bar["time"]
        assert feed.has_more_after is False
        assert feed._historical is False

        # Explicit jump_latest switches cleanly back to shared live 10k feed.
        prev_n = len(market.sessions)
        jl_task = asyncio.create_task(app.jump_latest("w1", ChartTarget(chartId=cid)))
        # Live shared feed was released when switching to private feed, so jump_latest opens a new live session.
        shared_session = await wait_new_session(market, prev_n)
        shared_session.replace(all_rows[-10_000:], has_more_before=True)
        jl_res = await jl_task
        assert jl_res["switched"] is True
        assert flow.extended is False
        assert await flow.feed.wait_ready() is True
        assert len(flow.feed.columns["time"]) == 10_000
        assert flow.feed.has_more_after is False

        await app.close()

    asyncio.run(main_concurrent())


def test_deep_history_one_step_jump_without_stepping_from_today(tmp_path):
    """Jumping to a deep historical date (~100k bars back) loads warmup+context in one step
    without incrementally paging backward from today."""
    async def main():
        market = FakeMarket()
        all_rows = make_rows(120_000, start_ms=BASE_TS)
        market.older = all_rows
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        state = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m"))
        cid = state["chartId"]
        reader = Reader(await app.chart_stream("w1", cid))
        live_session = await market.session(BTC["instrumentId"])
        live_session.replace(all_rows[-10_000:], has_more_before=True)
        await reader.until(lambda x: x["type"] == "bars" and x["op"] == "replace")

        market.reads.clear()
        sessions_before = len(market.sessions)
        target_ms = all_rows[10_000]["time"]
        res = await app.backfill("w1", Backfill(chartId=cid, to=target_ms))
        assert res["loaded"] == 10_000  # 3,000 warmup before + 7,000 context after
        assert res["hasMoreAfter"] is True
        assert res["limitReached"] is False
        # Zero new live market.session subscriptions were opened for the deep jump!
        assert len(market.sessions) == sessions_before
        # Only 2 reads (1 before-warmup + 1 after-context), NOT 11 incremental backward pages from today!
        assert len(market.reads) <= 3
        # Verify no read asked near today's tail (all_rows[110_000]).
        today_cutoff_ns = all_rows[100_000]["time"] * 1_000_000
        for req in market.reads:
            if req.get("before"):
                assert int(req["before"]) < today_cutoff_ns

        flow = app.flow("w1", cid)
        times = flow.feed.columns["time"]
        assert times[0] == all_rows[7_001]["time"]
        assert target_ms in times
        assert flow.feed.has_more_after is True
        await app.close()

    asyncio.run(main())


def test_dual_chart_same_symbol_request_security_and_points_feed_isolation(tmp_path):
    """Chart B jumped to 2021 loading request.security + PointsFeed uses its own scoped supply
    and produces ZERO contamination or overwrite on Chart A (live 2026) or live alerts."""
    async def main():
        market = FakeMarket()
        hist_2021 = make_rows(500, start_ms=BASE_TS, base_price=30_000.0)
        live_2026 = make_rows(500, start_ms=BASE_TS + 5 * 365 * 86_400_000, base_price=95_000.0)
        market.histories[ETH["instrumentId"]] = hist_2021 + live_2026

        engine = PineEngine(tmp_path / "logs")
        recorded_supplies: list[tuple[str, str, str, int | None, int | None]] = []

        def fake_supply_scoped(scope: str, symbol: str, tf: str, start: int | None, end: int | None):
            recorded_supplies.append((scope, symbol, tf, start, end))
            return lambda: None

        engine.supply_scoped = fake_supply_scoped

        # Register Chart A (live 2026) and Chart B (historical 2021) on same symbol.
        syminfo = {"prefix": "OKX", "description": "BTC/USDT", "ticker": "BTC/USDT",
                   "currency": "USDT", "basecurrency": "BTC", "period": "1", "type": "crypto",
                   "timezone": "UTC", "mintick": 0.01, "pricescale": 100}
        def cols_of(rows):
            return {k: [r[k] for r in rows] for k in ("time", "closeTime", "open", "high", "low", "close", "volume")}

        engine.set_series("live_btc", syminfo, cols_of(live_2026), None, whole=True, historical=False)
        engine.set_series("hist_btc@chartB", syminfo, cols_of(hist_2021), None, whole=True, historical=True)

        assert engine.feeds["live_btc"]["scope"] == ""
        assert engine.feeds["hist_btc@chartB"]["scope"] == "hist_btc@chartB"

        # Simulate worker requesting ("OKX:ETH/USDT", "60") for Chart A (scope="") and Chart B (scope="hist_btc@chartB").
        dummy_worker = SimpleNamespace(secondaries=set(), state=lambda: ("down", "stub"))
        inst_a = SimpleNamespace(key="live_btc", needs=set())
        inst_b = SimpleNamespace(key="hist_btc@chartB", needs=set())

        engine.need(dummy_worker, ("", "OKX:ETH/USDT", "60"), inst_a)
        engine.need(dummy_worker, ("hist_btc@chartB", "OKX:ETH/USDT", "60"), inst_b)

        assert len(recorded_supplies) == 2
        assert recorded_supplies[0][0] == "" and recorded_supplies[0][4] is None
        assert recorded_supplies[1][0] == "hist_btc@chartB" and recorded_supplies[1][4] == hist_2021[-1]["closeTime"]

        # Supply distinct secondary data for live ("") vs historical ("hist_btc@chartB").
        engine.set_secondary(("", "OKX:ETH/USDT", "60"), cols_of(live_2026), None)
        engine.set_secondary(("hist_btc@chartB", "OKX:ETH/USDT", "60"), cols_of(hist_2021), None)

        # Verify Chart A's global live secondary is completely untouched by Chart B's 2021 data!
        assert engine.secondaries[("OKX:ETH/USDT", "60")]["columns"]["time"][0] == live_2026[0]["time"]
        assert engine.secondaries[("hist_btc@chartB", "OKX:ETH/USDT", "60")]["columns"]["time"][0] == hist_2021[0]["time"]

        # Failing Chart B's scoped secondary must NOT drop or fail Chart A's global live secondary!
        engine.secondary_failed(("hist_btc@chartB", "OKX:ETH/USDT", "60"), "historical gap")
        assert ("OKX:ETH/USDT", "60") in engine.secondaries
        assert ("hist_btc@chartB", "OKX:ETH/USDT", "60") not in engine.secondaries

        # Verify bounded PointsFeed reads historical points without opening a live market.session.
        m = Market(market)
        market.derived_histories[("testprov", "metric")] = [
            {"time": hist_2021[0]["time"], "value": 11.5},
            {"time": hist_2021[10]["time"], "value": 12.5},
            {"time": live_2026[0]["time"], "value": 99.9},
        ]
        failed_msgs: list[str] = []
        pf = PointsFeed(
            m, BTC, "@testprov/metric", "1m", failed_msgs.append,
            start_ms=hist_2021[0]["time"], end_ms=hist_2021[20]["closeTime"],
        )
        sessions_before = len(market.sessions)
        await pf.open()
        assert pf.ready.is_set()
        assert not failed_msgs
        assert len(market.sessions) == sessions_before  # zero live session opened!
        assert pf.forming is None
        assert pf.times == [hist_2021[0]["time"], hist_2021[10]["time"]]
        assert all(c <= 12.5 for c in pf.columns["close"])  # never leaked 2026 value 99.9!
        await pf.close()
        await engine.close()

    asyncio.run(main())


def test_avwap_pre_window_prefix_exact_parity_missing_volume_heikin_ashi_and_cache(tmp_path):
    """Anchored VWAP pre-window prefix matches direct calculation from origin to < 1e-9,
    preserves missing-volume semantics, supports Heikin Ashi, and invalidates on revision change."""
    async def main():
        market = FakeMarket()
        rows = make_rows(2_000, start_ms=BASE_TS, base_price=250.0, amp=2.0)
        market.older = rows
        m = Market(market)
        series = series_of(BTC, "1m")
        cache = avwap.AvwapPrefixCache()

        anchor_idx = 100
        win_idx = 1_200
        anchor_ms = rows[anchor_idx]["time"]
        window_start_ms = rows[win_idx]["time"]

        # Direct full-series reference VWAP from anchor_idx to end.
        direct_pv = 0.0
        direct_v = 0.0
        for row in rows[anchor_idx:]:
            tp = (row["high"] + row["low"] + row["close"]) / 3.0
            direct_pv += tp * row["volume"]
            direct_v += row["volume"]
        direct_vwap = direct_pv / direct_v

        # Backend prefix over [anchor_ms, window_start_ms) + in-window accumulation.
        prefix = await avwap.compute_avwap_prefix(
            m, BTC, series, anchor_ms, window_start_ms, chart_type="candles", revision_hint=1, cache=cache,
        )
        assert prefix["barCount"] == win_idx - anchor_idx
        assert prefix["missingVolumeCount"] == 0
        assert prefix["hasGap"] is False

        comb_pv = prefix["cumPV"]
        comb_v = prefix["cumV"]
        for row in rows[win_idx:]:
            tp = (row["high"] + row["low"] + row["close"]) / 3.0
            comb_pv += tp * row["volume"]
            comb_v += row["volume"]
        combined_vwap = comb_pv / comb_v
        assert abs(combined_vwap - direct_vwap) < 1e-9

        # Cache hit on same revision (zero extra reads).
        reads_after_first = len(market.reads)
        prefix_cached = await avwap.compute_avwap_prefix(
            m, BTC, series, anchor_ms, window_start_ms, chart_type="candles", revision_hint=1, cache=cache,
        )
        assert prefix_cached == prefix
        assert len(market.reads) == reads_after_first

        # Revision increment invalidates cache and triggers a fresh read.
        prefix_rev2 = await avwap.compute_avwap_prefix(
            m, BTC, series, anchor_ms, window_start_ms, chart_type="candles", revision_hint=2, cache=cache,
        )
        assert len(market.reads) > reads_after_first
        assert abs(prefix_rev2["cumPV"] - prefix["cumPV"]) < 1e-9

        # Missing-volume semantics parity: any None volume in prefix increments missingVolumeCount.
        rows_missing = make_rows(500, start_ms=BASE_TS, missing_vol_at={150, 220})
        market.older = rows_missing
        prefix_missing = await avwap.compute_avwap_prefix(
            m, BTC, series, rows_missing[50]["time"], rows_missing[300]["time"],
            chart_type="candles", revision_hint=3, cache=cache,
        )
        assert prefix_missing["missingVolumeCount"] == 2

        # Heikin Ashi projection support.
        market.older = rows[:400]
        prefix_ha = await avwap.compute_avwap_prefix(
            m, BTC, series, rows[20]["time"], rows[200]["time"],
            chart_type="heikin_ashi", revision_hint=4, cache=cache,
        )
        assert prefix_ha["barCount"] == 180
        assert prefix_ha["cumV"] > 0 and prefix_ha["cumPV"] > 0

        # End-to-end ChartApp.avwap_prefix route handler check.
        market.older = rows
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        cid = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
        reader = Reader(await app.chart_stream("w1", cid))
        (await market.session(BTC["instrumentId"])).replace(rows[win_idx:], has_more_before=True)
        await reader.until(lambda x: x["type"] == "bars" and x["op"] == "replace")
        from modules.chart.backend.wire import AvwapPrefixRequest
        route_res = await app.avwap_prefix("w1", AvwapPrefixRequest(
            chartId=cid, anchorTime=anchor_ms, windowStart=window_start_ms,
        ))
        assert abs(route_res["cumPV"] - prefix["cumPV"]) < 1e-9
        assert abs(route_res["cumV"] - prefix["cumV"]) < 1e-9
        await app.close()

    asyncio.run(main())


def test_deep_history_replay_start_tf_switch_and_forward_extension_bounded_memory(tmp_path):
    """Replay can start directly at a deep historical date, switch TF to the same instant,
    auto-extend forward when stepping near buffer end, and keep memory bounded to cap."""
    async def main():
        market = FakeMarket()
        rows_1m = make_rows(30_000, start_ms=BASE_TS, step_ms=MINUTE)
        market.older = rows_1m
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        state = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m"))
        cid = state["chartId"]
        reader = Reader(await app.chart_stream("w1", cid))
        live_session = await market.session(BTC["instrumentId"])
        live_session.replace(rows_1m[-10_000:], has_more_before=True)
        await reader.until(lambda x: x["type"] == "bars" and x["op"] == "replace")

        # Start replay directly at bar 5,000 (deep history, outside live 10k window!).
        target_ms = rows_1m[5_000]["time"]
        await app.start_replay("w1", ReplayStart(chartId=cid, at=target_ms))
        flow = app.flow("w1", cid)
        assert flow.replay is not None
        assert flow.replay.raw.columns["time"][-1] == target_ms
        assert flow.replay.raw.has_more_after is True
        assert flow.replay_item()["end"] is False

        # Shrink replay cap to verify bounded memory left-trim during forward auto-extension.
        flow.replay.raw.cap = 4_000
        initial_all_len = len(flow.replay.raw.all["time"])
        # Step through the remaining buffered bars + beyond so _maybe_extend_replay_future runs!
        for _ in range(10):
            await app.step_replay("w1", ReplayStep(chartId=cid, bars=800))
        assert len(flow.replay.raw.all["time"]) > initial_all_len - 4_000  # extended forward
        assert len(flow.replay.raw.columns["time"]) <= 4_000  # bounded memory!
        assert flow.replay.raw.columns["time"][-1] > rows_1m[12_000]["time"]
        assert flow.replay.raw.has_more_before is True

        # Switch timeframe (1m -> 5m) during deep-history replay: preserves replay at the same instant!
        saved_at = flow.replay.raw.at
        rev = app.charts.entry("w1", cid).revision
        prev_n = len(market.sessions)
        await app.commit("w1", commit(cid, rev, {"type": "selection.set", "timeframe": "5m"}))
        # Deliver initial 5m live session replace so _restore_replay_after_switch can jump to saved_at.
        tf_session = await wait_new_session(market, prev_n)
        tf_session.replace(rows_1m[-10_000:], has_more_before=True)
        for _ in range(100):
            if flow.replay is not None and flow.feed.series["timeframe"] == "5m":
                break
            await asyncio.sleep(0.02)
        assert flow.replay is not None
        assert flow.feed.series["timeframe"] == "5m"
        assert abs(flow.replay.raw.at - saved_at) <= 5 * MINUTE
        await app.close()

    asyncio.run(main())


def test_renko_pins_resolved_box_size_across_private_sliding_feed_switch(tmp_path):
    """Switching an auto-box Renko chart to a private sliding feed pins the initial box_size
    so ATR(14) on the historical slice does not jump brick height."""
    async def main():
        market = FakeMarket()
        # Historical slice has 10x larger amplitude than recent slice!
        old_rows = make_rows(15_000, start_ms=BASE_TS, base_price=500.0, amp=20.0)
        recent_rows = make_rows(10_000, start_ms=old_rows[-1]["time"] + MINUTE, base_price=500.0, amp=0.5)
        all_rows = old_rows + recent_rows
        market.older = all_rows

        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        state = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m"))
        cid = state["chartId"]
        await app.commit("w1", commit(cid, 1, {"type": "chart_type.set", "chartType": "renko"}))
        reader = Reader(await app.chart_stream("w1", cid))
        live_session = await market.session(BTC["instrumentId"])
        live_session.replace(recent_rows, has_more_before=True)
        first = await reader.until(lambda x: x["type"] == "bars" and x["op"] == "replace")
        initial_box = first["boxSize"]
        assert initial_box is not None and initial_box > 0

        # Jump back into high-volatility old_rows -> private sliding feed MUST keep initial_box pinned!
        await app.backfill("w1", Backfill(chartId=cid, to=old_rows[2_000]["time"]))
        flow = app.flow("w1", cid)
        assert flow._pinned_box_size == initial_box
        assert flow.feed.projected is True
        assert flow.feed.spec is not None
        assert flow.feed.spec.box_size == initial_box

        # Jump latest resets the pinned box_size cleanly.
        prev_n = len(market.sessions)
        jl_task = asyncio.create_task(app.jump_latest("w1", ChartTarget(chartId=cid)))
        shared_session = await wait_new_session(market, prev_n)
        shared_session.replace(recent_rows, has_more_before=True)
        await jl_task
        assert flow._pinned_box_size is None
        await app.close()

    asyncio.run(main())


def test_50k_bar_export_uses_fileref_and_streaming_download_without_inline_base64(tmp_path):
    """Exporting 50,000 bars returns FileRef + downloadId (no inline base64 data) and streams via GET."""
    async def main():
        market = FakeMarket()
        rows = make_rows(50_000, start_ms=BASE_TS)
        market.older = rows
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        state = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m"))
        cid = state["chartId"]
        reader = Reader(await app.chart_stream("w1", cid))
        live_session = await market.session(BTC["instrumentId"])
        live_session.replace(rows, has_more_before=False)
        await reader.until(lambda x: x["type"] == "bars" and x["op"] == "replace")

        res = await app.export_chart("w1", ExportChart(chartId=cid, format="csv"))
        assert res["rows"] == 50_000
        assert "data" not in res
        assert res["downloadId"]
        assert res["file"]["bytes"] > 1_000_000
        file_path = Path(res["file"]["path"])
        assert file_path.is_file()

        # Verify GET /charts/export/{download_id} streams exact file bytes matching sha256.
        client = TestClient(routes.router(app))
        resp = client.get(f"/charts/export/{res['downloadId']}", headers={"x-talyx-workspace": "w1"})
        assert resp.status_code == 200
        assert hashlib.sha256(resp.content).hexdigest() == res["file"]["sha256"]
        assert resp.text.splitlines()[0].startswith("time,closeTime,open,high,low,close,volume")
        assert len(resp.text.splitlines()) == 50_001

        # Missing download_id returns 404.
        missing = client.get("/charts/export/does-not-exist", headers={"x-talyx-workspace": "w1"})
        assert missing.status_code == 404

        # Cross-workspace download is strictly forbidden (returns 404).
        cross_ws = client.get(f"/charts/export/{res['downloadId']}", headers={"x-talyx-workspace": "w2"})
        assert cross_ws.status_code == 404

        # Expired download (> 24h old) returns 404 and is evicted.
        owner, fpath, mtype, fname, _created = app._export_downloads[res["downloadId"]]
        app._export_downloads[res["downloadId"]] = (owner, fpath, mtype, fname, 0.0)
        expired = client.get(f"/charts/export/{res['downloadId']}", headers={"x-talyx-workspace": "w1"})
        assert expired.status_code == 404
        assert res["downloadId"] not in app._export_downloads
        await app.close()

    asyncio.run(main())


def test_pine_series_message_snapshot_and_process_writer_drain_resilience(tmp_path):
    """series_message() snapshots column lists against concurrent mutations; PineProcess._write drains and survives bad messages."""
    from modules.chart.backend.pine.process import PineProcess

    async def main():
        engine = PineEngine(tmp_path / "logs")
        bars_col = {"time": [1, 2], "closeTime": [2, 3], "open": [10.0, 11.0],
                    "high": [12.0, 13.0], "low": [9.0, 10.0], "close": [11.0, 12.0], "volume": [5.0, 6.0]}
        engine.set_series("s1", {"ticker": "BTC"}, bars_col, None)
        snap = engine.series_message("s1")
        # Mutate live feed via bar() after taking snapshot -> snapshot lists MUST remain untouched.
        engine.bar("s1", {"time": 3, "closeTime": 4, "open": 12.0, "high": 14.0, "low": 11.0, "close": 13.0, "volume": 7.0}, True)
        assert snap["bars"]["time"] == [1, 2]
        assert engine.feeds["s1"]["bars"]["time"] == [1, 2, 3]

        # PineProcess._write calls drain() and survives a non-serializable message without killing the writer loop.
        written: list[bytes] = []
        drained = 0

        class _FakeStdin:
            def is_closing(self) -> bool:
                return False

            def write(self, data: bytes) -> None:
                written.append(data)

            async def drain(self) -> None:
                nonlocal drained
                drained += 1

        proc = PineProcess((), tmp_path / "p.log", tmp_path / "feeds", tmp_path / "pyc", lambda _m: None, lambda: None)
        proc.process = SimpleNamespace(stdin=_FakeStdin())
        writer = asyncio.create_task(proc._write())
        proc.send({"op": "bad", "obj": object()})  # fails orjson serialization
        proc.send({"op": "ping", "v": 1})
        proc._outbox.put_nowait(None)
        await writer
        assert len(written) == 1
        assert b'"ping"' in written[0]
        assert drained == 1

    asyncio.run(main())


def test_pine_set_series_drops_stale_scoped_secondaries_before_restart(tmp_path):
    """Sliding a historical/replay chart cancels old scoped supplies and emits feed_drop BEFORE series/start."""
    async def main():
        engine = PineEngine(tmp_path / "logs")
        sent: list[dict] = []
        cancelled: list[tuple[str, int | None, int | None]] = []

        def fake_supply_scoped(scope, symbol, tf, start, end):
            return lambda: cancelled.append((scope, start, end))

        engine.supply_scoped = fake_supply_scoped

        class _FakeWorker:
            def __init__(self):
                self.series = {"s1@c1"}
                self.secondaries = {("s1@c1", "OKX:ETHUSDT", "60")}
                self.instances = {}
                self.active = None
                self.process = SimpleNamespace(send=sent.append)

            def state(self):
                return "ok", None

            def start(self, inst):
                sent.append({"op": "start", "id": inst.id})

        worker = _FakeWorker()
        inst = SimpleNamespace(id="i1", key="s1@c1", needs={("s1@c1", "OKX:ETHUSDT", "60")})
        worker.instances["i1"] = inst
        engine.workers[((), 0)] = worker

        b1 = {"time": [1000, 2000], "closeTime": [2000, 3000], "open": [1.0, 2.0],
              "high": [2.0, 3.0], "low": [0.5, 1.5], "close": [1.5, 2.5], "volume": [10.0, 10.0]}
        engine.set_series("s1@c1", {"ticker": "BTC"}, b1, None, historical=True)
        engine.supplies[("s1@c1", "OKX:ETHUSDT", "60")] = (fake_supply_scoped("s1@c1", "OKX:ETHUSDT", "60", 1000, 3000), 1000, 3000)
        sent.clear()

        # Slide window to new bounds [5000, 7000] on the same chart key -> MUST emit feed_drop BEFORE series & start.
        b2 = {"time": [5000, 6000], "closeTime": [6000, 7000], "open": [3.0, 4.0],
              "high": [4.0, 5.0], "low": [2.5, 3.5], "close": [3.5, 4.5], "volume": [10.0, 10.0]}
        engine.set_series("s1@c1", {"ticker": "BTC"}, b2, None, historical=True)
        ops = [m["op"] for m in sent]
        assert ops == ["feed_drop", "series", "start"]
        assert sent[0]["scope"] == "s1@c1"
        assert ("s1@c1", "OKX:ETHUSDT", "60") not in worker.secondaries
        assert ("s1@c1", 1000, 3000) in cancelled

    asyncio.run(main())


def test_projected_feed_trims_cleanly_on_base_left_trim_and_reattach_rejects_gap():
    """ProjectedFeed re-seeds when base left-trims at cap; Feed.replace does not stitch across a re-attach gap."""
    from modules.chart.backend.feeds import Feed, Hub, ProjectedFeed
    from modules.chart.backend.replay import ReplayFeed

    async def main():
        market = FakeMarket()
        rows = make_rows(12, start_ms=BASE_TS)
        m = Market(None)
        m.client = None
        hub = Hub(market)
        raw = Feed(hub, "s-ha", BTC, series_of(BTC, "1m"), None, cap=5, skip_subscribe=True)
        raw.columns = {
            name: [r[name] for r in rows[:5]]
            for name in ("time", "closeTime", "open", "high", "low", "close", "volume")
        }
        raw.ready.set()
        raw.whole.set()

        proj = ProjectedFeed(hub, "s-ha|ha", raw, "heikin_ashi", {"boxSize": None, "source": "close", "reversalBoxes": 3, "lineCount": 3, "rangeTicks": None})
        await proj.open()
        assert len(proj.columns["time"]) == 5

        replaced_events = 0

        class _Listener:
            def on_replaced(self, _f):
                nonlocal replaced_events
                replaced_events += 1

            def on_spliced(self, _f, _s):
                pass

            def on_status(self, _f):
                pass

            def on_format(self, _f):
                pass

        proj.listeners.append(_Listener())
        # Append 2 bars to cap=5 base -> base left-trims, ProjectedFeed MUST re-seed and stay at length 5!
        raw.append_columns({
            name: [r[name] for r in rows[5:7]]
            for name in ("time", "closeTime", "open", "high", "low", "close", "volume")
        })
        assert len(raw.columns["time"]) == 5
        assert len(proj.columns["time"]) == 5
        assert replaced_events == 1

        # ReplayFeed with custom cap=5 fires on_replaced when stepping past cap=5 trims left edge.
        rfeed = ReplayFeed(raw, rows[4]["time"])
        rfeed.cap = 5
        rfeed.append_future({
            name: [r[name] for r in rows[7:10]]
            for name in ("time", "closeTime", "open", "high", "low", "close", "volume")
        }, has_more_after=False)
        r_events: list[str] = []
        rfeed.listeners.append(SimpleNamespace(
            on_replaced=lambda _f: r_events.append("replaced"),
            on_appended=lambda _f, _c: r_events.append("appended"),
            on_forming=lambda _f: r_events.append("forming"),
        ))
        rfeed.step(4)
        assert len(rfeed.columns["time"]) == 5
        assert r_events == ["replaced"]

        # Smooth re-attach gap guard: live replace starting AFTER self.columns closeTime[-1] must NOT concatenate across gap.
        raw._reattaching = True
        gap_rows = make_rows(3, start_ms=rows[-1]["time"] + 100 * MINUTE)
        page = {
            "columns": {
                "time": [str(r["time"] * 1_000_000) for r in gap_rows],
                "closeTime": [str(r["closeTime"] * 1_000_000) for r in gap_rows],
                "open": [str(r["open"]) for r in gap_rows],
                "high": [str(r["high"]) for r in gap_rows],
                "low": [str(r["low"]) for r in gap_rows],
                "close": [str(r["close"]) for r in gap_rows],
                "volume": [str(r["volume"]) for r in gap_rows],
            },
            "forming": None,
            "hasMoreBefore": True,
            "fill": {"state": "done", "problem": None},
            "revision": 7,
        }
        await raw.replace(page)
        assert raw.columns["time"] == [r["time"] for r in gap_rows]

    asyncio.run(main())


def test_backfill_failed_jump_restores_live_feed_and_in_window_noop(tmp_path):
    """Failed jump_to restores shared live feed instead of blanking chart; in-window to is a no-op; loaded=0 reattach notifies."""
    from talyx_sdk import ContractError

    async def main():
        market = FakeMarket()
        recent_rows = make_rows(200, start_ms=BASE_TS + 20_000 * MINUTE)
        market.older = recent_rows
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        state = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m"))
        cid = state["chartId"]
        reader = Reader(await app.chart_stream("w1", cid))
        live_session = await market.session(BTC["instrumentId"])
        live_session.replace(recent_rows, has_more_before=True)
        await reader.until(lambda x: x["type"] == "bars" and x["op"] == "replace")

        flow = app.flow("w1", cid)
        # 1. In-window target MUST return loaded=0 without switching to extended private feed.
        noop = await app.backfill("w1", Backfill(chartId=cid, to=recent_rows[50]["time"]))
        assert noop["loaded"] == 0
        assert flow.extended is False

        # 2. Failed jump_to far in the past MUST restore shared live feed (never leave chart blank/unsubscribed).
        orig_older = app.market.older

        async def _fail_older(*_args, **_kwargs):
            raise ContractError("unavailable", "boom")

        app.market.older = _fail_older  # type: ignore[method-assign]
        try:
            failed = False
            try:
                await app.backfill("w1", Backfill(chartId=cid, to=BASE_TS))
            except ContractError:
                failed = True
            assert failed is True
            assert flow.extended is False
            assert flow.feed is not None
            assert len(flow.feed.columns["time"]) == len(recent_rows)
        finally:
            app.market.older = orig_older  # type: ignore[method-assign]

        # 3. slide_forward returning loaded=0, reattached=True MUST still fire on_replaced.
        raw = flow.feed.raw
        raw.has_more_after = True
        raw._historical = True
        notified = 0
        raw.listeners.append(SimpleNamespace(on_replaced=lambda _f: nonlocal_inc()))

        def nonlocal_inc():
            nonlocal notified
            notified += 1

        res = await raw.slide_forward(bars=10)
        assert res["loaded"] == 0
        assert res["reattached"] is True
        assert notified == 1
        await app.close()

    asyncio.run(main())


def test_avwap_cache_monotonic_revision_and_skip_has_gap():
    """AvwapPrefixCache never wipes higher revisions on stale revision_hint=0 and never caches hasGap=True."""
    async def main():
        cache = avwap.AvwapPrefixCache()
        sample = {"cumPV": 100.0, "cumV": 10.0, "missingVolumeCount": 0, "hasGap": False, "barCount": 5}
        cache.put("s1", 5, 1000, 2000, "candles", sample)
        # Stale revision_hint=0 (e.g., ReplayFeed or unrefreshed raw.revision) MUST NOT wipe rev 5!
        cache.invalidate_if_changed("s1", 0)
        assert cache.current_revision("s1") == 5
        assert cache.get("s1", 5, 1000, 2000, "candles") == sample
        # Higher revision DOES invalidate old entries.
        cache.invalidate_if_changed("s1", 6)
        assert cache.get("s1", 6, 1000, 2000, "candles") is None

        # compute_avwap_prefix must NOT cache partial hasGap=True results.
        class _GapMarket:
            calls = 0

            async def newer(self, _inst, _ser, _start, _end, _limit, *, fill="await"):
                self.calls += 1
                return {
                    "columns": {"time": [], "closeTime": [], "open": [], "high": [], "low": [], "close": [], "volume": []},
                    "gaps": [{"start": str(1000 * 1_000_000), "end": str(2000 * 1_000_000), "reason": "unavailable"}],
                    "fill": {"state": "failed", "problem": {"code": "unavailable"}},
                    "revision": 6,
                }

        gm = _GapMarket()
        out = await avwap.compute_avwap_prefix(
            gm, BTC, series_of(BTC, "1m"), 1000, 2000, revision_hint=6, cache=cache,
        )
        assert out["hasGap"] is True
        assert cache.get("s1", 6, 1000, 2000, "candles") is None

    asyncio.run(main())


def test_comparison_empty_historical_era_and_native_derived_far_backward_jump():
    """ComparisonBinding clears stale bars on empty historical era & skips live spam; NativeDerived restarts on far backward jump."""
    from modules.chart.backend.derived_native import NativeDerivedInstance
    from modules.chart.backend.flows import ComparisonBinding

    async def main():
        # 1. ComparisonBinding
        out_items: list[dict] = []
        main_feed = SimpleNamespace(
            columns={"time": [1000, 2000], "closeTime": [2000, 3000]},
            projected=False,
            forming=None,
            ready=asyncio.Event(),
        )
        main_feed.ready.set()
        main_feed.raw = SimpleNamespace(has_more_after=True, _historical=True)

        class _EmptyMarket:
            async def older(self, *_args, **_kwargs):
                return {"columns": {"time": [], "closeTime": [], "open": [], "high": [], "low": [], "close": [], "volume": []}, "hasMoreBefore": False}

        flow = SimpleNamespace(
            _closed=False,
            current=True,
            replay=None,
            shown=main_feed,
            feed=main_feed,
            out=SimpleNamespace(put=out_items.append),
            hub=SimpleNamespace(market=_EmptyMarket()),
        )
        comp = ComparisonBinding(flow, {"id": "cmp1", "instrument": ETH, "series": series_of(ETH, "1m")})
        comp_feed = SimpleNamespace(
            columns={"time": [9000], "closeTime": [9060], "close": [500.0]},
            forming={"time": 9060, "close": 505.0},
            price_format={"precision": 2, "minMove": 0.01},
            ready=asyncio.Event(),
        )
        comp_feed.ready.set()
        comp.feed = comp_feed
        comp._window_columns = {"time": [500], "closeTime": [600], "close": [42.0]}

        # Live comparison ticks/appends MUST be ignored while main chart is historical.
        comp.on_forming(comp_feed)
        comp.on_appended(comp_feed, 1)
        assert out_items == []

        # sync_window with empty historical era MUST clear stale _window_columns (not keep 42.0!).
        await comp.sync_window()
        assert comp._window_columns["time"] == []
        assert out_items[-1]["op"] == "replace"
        assert out_items[-1]["value"] == [None, None]

        # 2. NativeDerivedInstance far backward jump restarts + empty ensure_replay_range bounds start_after.
        d_feed = SimpleNamespace(
            key="s-d",
            instrument=BTC,
            columns={"time": [10_000, 20_000], "closeTime": [15_000, 25_000]},
            projected=False,
            forming=None,
            ready=asyncio.Event(),
            listeners=[],
        )
        d_feed.ready.set()
        d_feed.raw = SimpleNamespace(instrument=BTC, has_more_after=True, _historical=True, replay=False)
        seen_starts: list[int] = []

        class _RecMarket:
            async def newer(self, _inst, _ser, start_ms, _end_ms, _limit):
                seen_starts.append(start_ms)
                return {"columns": {"time": [], "value": []}}

        inst = NativeDerivedInstance(
            SimpleNamespace(market=_RecMarket()),
            ("s-d", "p:m", "{}"),
            d_feed,
            {"source": "derived", "id": "p:m"},
            {},
        )
        inst._is_historical_mode = True
        inst._stored_times = [500_000, 600_000]
        inst._loaded_end_ms = 600_000
        calls: list[int] = []
        inst.restart = lambda: calls.append(1)  # type: ignore[method-assign]
        inst.on_replaced(d_feed)
        assert len(calls) == 1

        inst._stored_times = []
        inst._loaded_end_ms = None
        inst._sub_instrument = BTC
        inst._sub_series = series_of(BTC, "1m")
        await inst.ensure_replay_range(30_000)
        assert seen_starts == [10_000]

    asyncio.run(main())


def test_pine_replay_scope_fallback_and_full_buffer_end_bound(tmp_path):
    """Unscoped engine.supply emits empty scope for replay series (no deadlock); scoped ReplayLink passes raw.all end."""
    from modules.chart.backend.feeds import Feed, Hub
    from modules.chart.backend.pine.indicators import PineLink
    from modules.chart.backend.replay import ReplayFeed

    async def main():
        rows = make_rows(20, start_ms=BASE_TS)
        cols = {k: [r[k] for r in rows] for k in ("time", "closeTime", "open", "high", "low", "close", "volume")}
        syminfo = {"prefix": "OKX", "description": "BTC/USDT", "ticker": "BTC/USDT",
                   "currency": "USDT", "basecurrency": "BTC", "period": "1", "type": "crypto",
                   "timezone": "UTC", "mintick": 0.01, "pricescale": 100}

        # 1. Legacy unscoped engine.supply (set either before or after set_series) emits scope == "".
        engine_before = PineEngine(tmp_path / "logs_before")
        engine_before.supply = lambda _sym, _tf, _start: (lambda: None)
        engine_before.set_series("replay:a", syminfo, cols, None, replay=True)
        assert engine_before.feeds["replay:a"]["scope"] == ""
        assert engine_before.series_message("replay:a")["scope"] == ""

        engine_after = PineEngine(tmp_path / "logs_after")
        engine_after.set_series("replay:b", syminfo, cols, None, replay=True)
        engine_after.supply = lambda _sym, _tf, _start: (lambda: None)
        assert engine_after.series_message("replay:b")["scope"] == ""

        # 2. Scoped Replay via PineLink keeps scope == replay_feed.key and passes raw.all closeTime[-1] as end.
        engine_scoped = PineEngine(tmp_path / "logs_scoped")
        recorded: list[tuple[str, str, str, int | None, int | None]] = []
        engine_scoped.supply_scoped = lambda sc, sym, tf, st, en: (recorded.append((sc, sym, tf, st, en)) or (lambda: None))

        hub = Hub(FakeMarket())
        base = Feed(hub, "s-base", BTC, series_of(BTC, "1m"), None, skip_subscribe=True)
        base.columns = {k: [r[k] for r in rows] for k in cols}
        base.syminfo = syminfo
        base.ready.set()
        base.whole.set()
        rfeed = ReplayFeed(base, rows[9]["time"])
        link = PineLink(rfeed, engine_scoped)
        try:
            assert engine_scoped.feeds[rfeed.key]["scope"] == rfeed.key
            assert engine_scoped.feeds[rfeed.key]["end"] == rows[-1]["closeTime"]
            dummy_worker = SimpleNamespace(secondaries=set(), state=lambda: ("down", "stub"))
            inst = SimpleNamespace(key=rfeed.key, needs=set())
            engine_scoped.need(dummy_worker, (rfeed.key, "OKX:ETH/USDT", "60"), inst)
            assert recorded == [(rfeed.key, "OKX:ETH/USDT", "60", rows[0]["time"], rows[-1]["closeTime"])]
        finally:
            link.close()
            await engine_scoped.close()
            await engine_before.close()
            await engine_after.close()

    asyncio.run(main())
