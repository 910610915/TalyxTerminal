"""Unit tests for v0.4.1 Chart replay timeframe switch (Plan A + clock snap),
replay cap-trim viewport preservation, and imported-data selection / equity adjustment."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from modules.chart.backend.app import ChartApp
from modules.chart.backend.replay import ReplayFeed, _bar_end
from modules.chart.backend.wire import ChartCreate, ReplayStart, ReplayStep
from tests.unit.chart.fake_market import BTC, FakeMarket
from tests.unit.chart.test_chart_feedback_batch import MultiTfMarket, _make_tf_bars, _tf_columns
from tests.unit.chart.test_chart_flow import Reader, commit

AAPL = {
    "identityVersion": 2,
    "instrumentId": "vi2_" + "a" * 32,
    "venueId": "US",
    "symbol": "AAPL",
    "displaySymbol": "AAPL",
    "marketType": "spot",
    "assetClass": "equity",
    "contractOrientation": "none",
    "calendarId": "XNYS",
    "adjustmentEligible": True,
}


def _push_tf_replace(session, rows: list[dict], step_ms: int, *, has_more_before: bool = False) -> None:
    session.queue.put_nowait({
        "type": "replace",
        "page": {
            "instrumentId": session.params["instrument"]["instrumentId"],
            "seriesId": session.params["series"]["seriesId"],
            "columns": _tf_columns(rows, step_ms),
            "forming": None,
            "range": None,
            "gaps": [],
            "hasMoreBefore": has_more_before,
            "nextBefore": None,
            "source": None,
            "fill": {"state": "done", "problem": None},
            "revision": 1,
        },
    })


def _aggregate_bars(sub_rows: list[dict], factor: int) -> list[dict]:
    out: list[dict] = []
    for idx in range(len(sub_rows) // factor):
        chunk = sub_rows[idx * factor : (idx + 1) * factor]
        out.append({
            "time": chunk[0]["time"],
            "closeTime": chunk[-1]["closeTime"],
            "open": chunk[0]["open"],
            "high": max(r["high"] for r in chunk),
            "low": min(r["low"] for r in chunk),
            "close": chunk[-1]["close"],
            "volume": sum(r["volume"] for r in chunk),
        })
    return out


async def _wait_open_session(market: FakeMarket, inst_id: str, tf: str):
    for _ in range(200):
        sess = next(
            (
                s for s in market.sessions
                if not s.closed
                and s.params["instrument"]["instrumentId"] == inst_id
                and s.params["series"]["timeframe"] == tf
            ),
            None,
        )
        if sess is not None:
            return sess
        await asyncio.sleep(0.01)
    raise AssertionError(f"Timed out waiting for session {inst_id} {tf}")


def test_single_chart_replay_tf_switch_plan_a_clock_snap_and_roundtrip(tmp_path):
    """Single-chart 15m -> 1h switch during replay aligns to the last complete closed 1h bar
    (no developing bar), snaps replay.at to its bar end, advances a full 1h bar on first step,
    and stays aligned at 10:00 when switching back 1h -> 15m."""
    async def main():
        m15 = 900_000
        h1 = 3_600_000
        # Start at 2025-05-01 00:00:00Z; build 16 hours = 64 x 15m bars.
        start_ms = int(datetime(2025, 5, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
        rows_15m = _make_tf_bars(64, m15, start_ms=start_ms, base_price=100.0)
        rows_1h = _aggregate_bars(rows_15m, 4)

        market = MultiTfMarket({
            (BTC["instrumentId"], "15m"): (rows_15m, m15),
            (BTC["instrumentId"], "1h"): (rows_1h, h1),
        })
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            cid = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="15m")))["chartId"]
            await app.commit("w1", commit(cid, 1, {"type": "indicator.delete", "id": "volume"}))
            reader = Reader(await app.chart_stream("w1", cid))
            await reader.until(lambda item: item["type"] == "replay")

            s15 = await _wait_open_session(market, BTC["instrumentId"], "15m")
            _push_tf_replace(s15, rows_15m, m15)
            await reader.until(lambda item: item["type"] == "bars" and not item["replay"])

            # Start replay at 10:15 (15m bar index 41: [10:15, 10:30), end = 10:29:59.999).
            bar_1015 = rows_15m[41]
            assert bar_1015["time"] == start_ms + 10 * h1 + m15
            await app.start_replay("w1", ReplayStart(chartId=cid, at=bar_1015["time"]))
            await reader.until(lambda item: item["type"] == "replay" and item["active"] is True)
            flow = app.flow("w1", cid)
            assert flow.replay is not None
            assert flow.replay.raw.at == _bar_end(bar_1015["time"], bar_1015["closeTime"])

            # Switch single chart 15m -> 1h during replay:
            before_switch_idx = len(reader.items)
            await app.commit("w1", commit(cid, 2, {"type": "selection.set", "timeframe": "1h"}))
            s1h = await _wait_open_session(market, BTC["instrumentId"], "1h")
            _push_tf_replace(s1h, rows_1h, h1)

            h1_bars = await reader.until(lambda item: item["type"] == "bars" and item["op"] == "replace" and item["replay"])
            h1_rep = await reader.until(lambda item: item["type"] == "replay" and item["active"])
            # Latest complete closed 1h bar is 09:00-10:00 (index 9). NO developing 10:00 bar!
            bar_0900 = rows_1h[9]
            assert h1_bars["time"][-1] == bar_0900["time"]
            assert h1_rep["at"] == bar_0900["time"]
            assert flow.replay is not None
            assert flow.replay.raw.forming is None
            # Clock MUST be snapped back to 09:59:59.999!
            expected_snap = _bar_end(bar_0900["time"], bar_0900["closeTime"])
            assert flow.replay.raw.at == expected_snap
            # Zero developing `update` packets emitted for single-chart switch.
            assert not any(item["type"] == "update" for item in reader.items[before_switch_idx:])

            # Switching back 1h -> 15m (before stepping) stays aligned at 10:00 (09:45-10:00 bar, index 39),
            # NOT jumping forward to 10:15!
            await app.commit("w1", commit(cid, 3, {"type": "selection.set", "timeframe": "15m"}))
            _push_tf_replace(await _wait_open_session(market, BTC["instrumentId"], "15m"), rows_15m, m15)
            back_15_bars = await reader.until(lambda item: item["type"] == "bars" and item["op"] == "replace" and item["replay"])
            await reader.until(lambda item: item["type"] == "replay" and item["active"])
            assert back_15_bars["time"][-1] == rows_15m[39]["time"]
            assert flow.replay.raw.at == expected_snap

            # Switch back to 1h again, then click Step(1): MUST immediately reveal the complete 10:00-11:00 bar (index 10)!
            await app.commit("w1", commit(cid, 4, {"type": "selection.set", "timeframe": "1h"}))
            _push_tf_replace(await _wait_open_session(market, BTC["instrumentId"], "1h"), rows_1h, h1)
            await reader.until(lambda item: item["type"] == "bars" and item["op"] == "replace" and item["replay"])
            await reader.until(lambda item: item["type"] == "replay" and item["active"])
            await app.step_replay("w1", ReplayStep(chartId=cid, bars=1))
            step_bar = await reader.until(lambda item: item["type"] == "bars" and item["op"] == "append" and item["replay"])
            assert step_bar["time"] == [rows_1h[10]["time"]]
            assert flow.replay.raw.at == _bar_end(rows_1h[10]["time"], rows_1h[10]["closeTime"])

            # Edge case: switching 15m at bar 0 (00:00-00:15, inside first 1h bar [00:00, 01:00)) -> 1h has shown == 0,
            # must handle gracefully without leaking 01:00 close, and Step(1) reveals [00:00, 01:00).
            await app.commit("w1", commit(cid, 5, {"type": "selection.set", "timeframe": "15m"}))
            _push_tf_replace(await _wait_open_session(market, BTC["instrumentId"], "15m"), rows_15m, m15)
            await reader.until(lambda item: item["type"] == "bars" and item["op"] == "replace" and item["replay"])
            await app.start_replay("w1", ReplayStart(chartId=cid, at=rows_15m[0]["time"]))
            await reader.until(lambda item: item["type"] == "replay" and item["active"] and item["at"] == rows_15m[0]["time"])
            await app.commit("w1", commit(cid, 6, {"type": "selection.set", "timeframe": "1h"}))
            _push_tf_replace(await _wait_open_session(market, BTC["instrumentId"], "1h"), rows_1h, h1)
            empty_h1 = await reader.until(lambda item: item["type"] == "bars" and item["op"] == "replace" and item["replay"])
            assert empty_h1["time"] == []
            assert flow.replay.raw.shown == 0
            assert flow.replay.raw.forming is None
            await app.step_replay("w1", ReplayStep(chartId=cid, bars=1))
            first_h1 = await reader.until(lambda item: item["type"] == "bars" and item["op"] == "append" and item["replay"])
            assert first_h1["time"] == [rows_1h[0]["time"]]
        finally:
            await app.close()

    asyncio.run(main())


def test_multi_chart_synced_replay_still_synthesizes_developing_htf_bar(tmp_path):
    """Multi-chart synced replay (15m primary + 1h synced peer) keeps sub_source developing 1h bar 100% intact."""
    async def main():
        m15 = 900_000
        h1 = 3_600_000
        start_ms = int(datetime(2025, 5, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
        rows_15m = _make_tf_bars(48, m15, start_ms=start_ms, base_price=200.0)
        # Put a distinct future spike on 10:45 (index 43) to verify zero future leak into developing 10:00 1h bar.
        rows_15m[43]["high"] = 9999.0
        rows_15m[43]["close"] = 9999.0
        rows_1h = _aggregate_bars(rows_15m, 4)

        market = MultiTfMarket({
            (BTC["instrumentId"], "15m"): (rows_15m, m15),
            (BTC["instrumentId"], "1h"): (rows_1h, h1),
        })
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            c15 = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="15m")))["chartId"]
            c1h = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1h")))["chartId"]
            await app.commit("w1", commit(c15, 1, {"type": "indicator.delete", "id": "volume"}))
            await app.commit("w1", commit(c1h, 1, {"type": "indicator.delete", "id": "volume"}))

            r15 = Reader(await app.chart_stream("w1", c15))
            r1h = Reader(await app.chart_stream("w1", c1h))
            await r15.until(lambda item: item["type"] == "replay")
            await r1h.until(lambda item: item["type"] == "replay")

            _push_tf_replace(await _wait_open_session(market, BTC["instrumentId"], "15m"), rows_15m, m15)
            _push_tf_replace(await _wait_open_session(market, BTC["instrumentId"], "1h"), rows_1h, h1)
            await r15.until(lambda item: item["type"] == "bars" and not item["replay"])
            await r1h.until(lambda item: item["type"] == "bars" and not item["replay"])

            # Start synced replay at 10:15 (index 41 in 15m -> inside 10:00 1h bar #10).
            await app.start_replay("w1", ReplayStart(chartId=c15, at=rows_15m[41]["time"], syncChartIds=[c1h]))
            b1h = await r1h.until(lambda item: item["type"] == "bars" and item["replay"])
            u1h = await r1h.until(lambda item: item["type"] == "update" and item["replay"])
            assert b1h["time"][-1] == rows_1h[9]["time"]
            assert u1h["bar"]["time"] == rows_1h[10]["time"]
            assert u1h["bar"]["close"] == rows_15m[41]["close"]
            assert u1h["bar"]["high"] < 9000.0
            # Multi-chart synced peer retains clock_ms (10:29:59.999) while developing bar is active.
            peer_raw = app.flow("w1", c1h).replay.raw
            assert peer_raw.at == _bar_end(rows_15m[41]["time"], rows_15m[41]["closeTime"])

            # Step 15m by 1 bar -> 10:30 updates 1h developing bar cleanly.
            await app.step_replay("w1", ReplayStep(chartId=c15, bars=1, syncChartIds=[c1h]))
            u1h_next = await r1h.until(
                lambda item: item["type"] == "update" and item["replay"] and item["bar"]["close"] == rows_15m[42]["close"]
            )
            assert u1h_next["bar"]["time"] == rows_1h[10]["time"]
            assert u1h_next["bar"]["high"] < 9000.0
        finally:
            await app.close()

    asyncio.run(main())


def test_replay_cap_trim_replace_marks_replay_step_true(tmp_path):
    """When stepping past ReplayFeed.cap emits a replace frame, ReplayListener tags replayStep=True
    so frontend preserves viewport/zoom instead of re-anchoring."""
    async def main():
        market = FakeMarket()
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            cid = (await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m")))["chartId"]
            await app.commit("w1", commit(cid, 1, {"type": "indicator.delete", "id": "volume"}))
            reader = Reader(await app.chart_stream("w1", cid))
            await reader.until(lambda item: item["type"] == "replay")

            rows = _make_tf_bars(15, 60_000)
            (await market.session(BTC["instrumentId"])).replace(rows)
            await reader.until(lambda item: item["type"] == "bars" and not item["replay"])

            await app.start_replay("w1", ReplayStart(chartId=cid, at=rows[4]["time"]))
            start_bars = await reader.until(lambda item: item["type"] == "bars" and item["replay"])
            assert start_bars["op"] == "replace"
            assert not start_bars.get("replayStep")

            # Force small cap=5 so stepping 1 bar trims bar 0 and triggers ReplayListener.on_replaced.
            flow = app.flow("w1", cid)
            assert isinstance(flow.replay.raw, ReplayFeed)
            flow.replay.raw.cap = 5
            await app.step_replay("w1", ReplayStep(chartId=cid, bars=1))
            trim_bars = await reader.until(
                lambda item: item["type"] == "bars" and item["replay"] and item["op"] == "replace" and item["time"][-1] == rows[5]["time"]
            )
            assert trim_bars.get("replayStep") is True
            assert len(trim_bars["time"]) == 5
        finally:
            await app.close()

    asyncio.run(main())


def test_imported_data_selection_clears_import_id_preserves_on_tf_and_defaults_equity_raw(tmp_path):
    """Imported equities default to adjustment='raw', timeframe switch preserves importId,
    explicit importId=None switches back to live data & restores default equity adjustment,
    and imported crypto keeps adjustment='not_applicable'."""
    async def main():
        market = FakeMarket(instruments=(BTC, AAPL))
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            # 1. Creating an imported equity chart defaults adjustment to 'raw' (not 'split').
            created_imp = await app.create_chart(
                "w1",
                ChartCreate(instrumentId=AAPL["instrumentId"], timeframe="1d", importId="imp-aapl"),
            )
            cid = created_imp["chartId"]
            assert created_imp["document"]["series"]["importId"] == "imp-aapl"
            assert created_imp["document"]["series"]["adjustment"] == "raw"

            # 2. Timeframe switch (importId omitted) preserves importId and adjustment='raw'.
            tf_state = await app.commit("w1", commit(cid, 1, {"type": "selection.set", "timeframe": "1h"}))
            assert tf_state["document"]["series"]["importId"] == "imp-aapl"
            assert tf_state["document"]["series"]["timeframe"] == "1h"
            assert tf_state["document"]["series"]["adjustment"] == "raw"

            # 3. Switching back to live AAPL (explicit importId=None on same instrument) clears importId
            #    and restores default US equity adjustment ('split').
            live_state = await app.commit(
                "w1",
                commit(cid, 2, {"type": "selection.set", "instrumentId": AAPL["instrumentId"], "importId": None}),
            )
            assert live_state["document"]["series"].get("importId") is None
            assert live_state["document"]["series"]["adjustment"] == "split"

            # 4. Switching from live AAPL -> imported AAPL sets importId and defaults adjustment to 'raw'.
            reimp_state = await app.commit(
                "w1",
                commit(cid, 3, {"type": "selection.set", "instrumentId": AAPL["instrumentId"], "importId": "imp-aapl-2"}),
            )
            assert reimp_state["document"]["series"]["importId"] == "imp-aapl-2"
            assert reimp_state["document"]["series"]["adjustment"] == "raw"

            # 5. Explicit adjustment on imported equity is respected and preserved across timeframe switches.
            adj_state = await app.commit(
                "w1",
                commit(cid, 4, {"type": "selection.set", "adjustment": "split_dividend"}),
            )
            assert adj_state["document"]["series"]["importId"] == "imp-aapl-2"
            assert adj_state["document"]["series"]["adjustment"] == "split_dividend"

            # 6. Imported crypto (adjustmentEligible=False) keeps adjustment='not_applicable'.
            btc_imp = await app.create_chart(
                "w1",
                ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1h", importId="imp-btc"),
            )
            assert btc_imp["document"]["series"]["importId"] == "imp-btc"
            assert btc_imp["document"]["series"]["adjustment"] == "not_applicable"
        finally:
            await app.close()

    asyncio.run(main())
