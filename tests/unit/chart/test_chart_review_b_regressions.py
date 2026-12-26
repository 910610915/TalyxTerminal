"""Regression tests for Architecture Review B — Chart full-stack backend fixes.

Covers:
- B-H4: Chart 402 payment_required / cost_exceeded remedy preservation across partial fill, live status(problem=None), append, and update
- B-M8: ReplayController.start() and _restore_after_switch() move wait_whole/jump_to outside flow.lock and roll back flow.extended & restore live feed + indicators on jump failure or uncovered target
- B-L12: collect_referenced_layer_digests() preserves research layer sidecars referenced by rollbackable changes(kind='chart') rows
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from talyx_sdk import ContractError

from modules.chart.backend import feeds, research
from modules.chart.backend.app import ChartApp
from modules.chart.backend.document import COMMANDS
from modules.chart.backend.models import ResearchLayer
from modules.chart.backend.store import Store
from modules.chart.backend.wire import ChartCommit, ChartCreate, ReplayStart
from tests.unit.chart.fake_market import BTC, FakeMarket, series_of

MINUTE = 60_000
BASE_TS = 1_700_000_000_000


def _make_rows(count: int, *, start_ms: int = BASE_TS, step_ms: int = MINUTE) -> list[dict]:
    return [
        {
            "time": start_ms + i * step_ms,
            "closeTime": start_ms + (i + 1) * step_ms,
            "open": 100.0 + i * 0.1,
            "high": 101.0 + i * 0.1,
            "low": 99.0 + i * 0.1,
            "close": 100.5 + i * 0.1,
            "volume": 10.0,
        }
        for i in range(count)
    ]


def _page_from_rows(rows: list[dict], *, fill: dict, has_more_before: bool = False) -> dict:
    return {
        "columns": {
            "time": [str(r["time"] * 1_000_000) for r in rows],
            "closeTime": [str(r["closeTime"] * 1_000_000) for r in rows],
            "open": [str(r["open"]) for r in rows],
            "high": [str(r["high"]) for r in rows],
            "low": [str(r["low"]) for r in rows],
            "close": [str(r["close"]) for r in rows],
            "volume": [str(r["volume"]) for r in rows],
        },
        "forming": None,
        "hasMoreBefore": has_more_before,
        "fill": fill,
        "revision": 1,
    }


def _remedy() -> dict:
    return {
        "label": "Check cost and fetch",
        "action": "market.fetch",
        "input": {"symbols": ["BTC/USDT"], "billing": "paid"},
        "view": "market.fetch_confirm",
        "props": {"request": {"symbols": ["BTC/USDT"], "billing": "paid"}, "sourceId": "databento"},
    }


# ── B-H4 (backend): 402 payment_required on partial fill & sticky across status/append/update ─


def test_b_h4_payment_fill_partial_and_sticky_remedy_across_live_events():
    async def scenario():
        remedy = _remedy()
        for state in ("failed", "partial"):
            for code in ("payment_required", "cost_exceeded"):
                page = {
                    "fill": {
                        "state": state,
                        "problem": {"code": code, "message": "Confirm billing", "remedy": remedy},
                    }
                }
                with pytest.raises(ContractError) as exc:
                    feeds._raise_if_payment_fill_failed(page)
                assert exc.value.code == code
                assert exc.value.details == {"remedy": remedy}

        # Feed.replace with partial fill + cached bars surfaces payment remedy AND Feed.take keeps it across status/append/update!
        market = FakeMarket()
        hub = feeds.Hub(feeds.Market(market))
        series = series_of(BTC, "1m")
        feed = feeds.Feed(hub, series["seriesId"], BTC, series, None)
        statuses: list[dict] = []

        class _Listener:
            def on_replaced(self, _f):
                pass

            def on_appended(self, _f, _c):
                pass

            def on_forming(self, _f):
                pass

            def on_status(self, f):
                statuses.append(dict(f.status))

            def on_format(self, _f):
                pass

        feed.listeners.append(_Listener())
        rows = _make_rows(5)
        pay_problem = {"code": "payment_required", "message": "Paid history needed", "remedy": remedy}
        await feed.take({
            "type": "replace",
            "page": _page_from_rows(rows, fill={"state": "partial", "problem": pay_problem}, has_more_before=True),
        })
        assert feed.fill_problem == pay_problem
        assert feed.status is not None and feed.status["problem"] == pay_problem

        # Subsequent live status(problem=None) MUST keep the payment remedy even though columns["time"] is non-empty!
        await feed.take({"type": "status", "state": "live", "problem": None, "since": str(BASE_TS * 1_000_000)})
        assert feed.status["state"] == "live"
        assert feed.status["problem"] == pay_problem

        # Subsequent live append and forming update MUST NOT clear the payment remedy!
        next_bar = _make_rows(1, start_ms=rows[-1]["time"] + MINUTE)[0]
        await feed.take({
            "type": "append",
            "columns": {
                "time": [str(next_bar["time"] * 1_000_000)],
                "closeTime": [str(next_bar["closeTime"] * 1_000_000)],
                "open": [str(next_bar["open"])],
                "high": [str(next_bar["high"])],
                "low": [str(next_bar["low"])],
                "close": [str(next_bar["close"])],
                "volume": [str(next_bar["volume"])],
            },
        })
        assert feed.fill_problem == pay_problem
        assert feed.status["problem"] == pay_problem

        await feed.take({
            "type": "update",
            "row": {
                "time": str((next_bar["time"] + MINUTE) * 1_000_000),
                "closeTime": str((next_bar["time"] + 2 * MINUTE) * 1_000_000),
                "open": "101", "high": "102", "low": "100", "close": "101.5", "volume": "5",
            },
        })
        assert feed.fill_problem == pay_problem
        assert feed.status["problem"] == pay_problem

        # A clean subsequent replace (after user completed payment) clears it normally.
        await feed.take({"type": "replace", "page": _page_from_rows(rows, fill={"state": "done", "problem": None})})
        assert feed.fill_problem is None

        # Non-payment fill_problem still clears on live append as before.
        non_pay = {"code": "unavailable", "message": "Transient gap"}
        await feed.take({"type": "replace", "page": _page_from_rows(rows, fill={"state": "failed", "problem": non_pay})})
        assert feed.fill_problem == non_pay
        await feed.take({
            "type": "append",
            "columns": {
                "time": [str((next_bar["time"] + 2 * MINUTE) * 1_000_000)],
                "closeTime": [str((next_bar["time"] + 3 * MINUTE) * 1_000_000)],
                "open": ["101"], "high": ["102"], "low": ["100"], "close": ["101.5"], "volume": ["5"],
            },
        })
        assert feed.fill_problem is None
        await feed.close()

    asyncio.run(scenario())


# ── B-M8: ReplayController.start() & _restore_after_switch() lock-free I/O + rollback ─


def test_b_m8_replay_start_unlocks_io_and_rolls_back_on_jump_error_or_uncovered_target(tmp_path: Path):
    async def scenario():
        market = FakeMarket()
        rows = _make_rows(50, start_ms=BASE_TS + 1_000 * MINUTE)
        market.older = rows
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            created = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1m"))
            cid = created["chartId"]
            stream = await app.chart_stream("w1", cid)
            sess = await market.session(BTC["instrumentId"])
            sess.replace(rows, has_more_before=True)
            sess.status("live")

            # Wait until live feed is ready and default built-in indicator ('volume') is bound.
            flow = app.flow("w1", cid)
            for _ in range(100):
                if flow.feed is not None and flow.feed.ready.is_set() and "volume" in flow.bindings:
                    break
                await asyncio.sleep(0.02)
            assert flow.feed is not None and flow.feed.ready.is_set()
            assert "volume" in flow.bindings
            shared_feed = flow.feed

            # 1) Block market.read during jump_to -> verify flow.lock is NOT held during jump_to,
            #    then fail jump_to with 402 payment_required -> verify rollback to shared live feed + indicators!
            jump_entered = asyncio.Event()
            release_jump = asyncio.Event()
            orig_read = market.read

            async def _failing_402_read(params):
                jump_entered.set()
                await release_jump.wait()
                raise ContractError("payment_required", "Paid data required", {"remedy": _remedy()})

            market.read = _failing_402_read
            too_early = rows[0]["time"] - 500 * MINUTE
            start_task = asyncio.create_task(app.start_replay("w1", ReplayStart(chartId=cid, at=too_early)))
            await asyncio.wait_for(jump_entered.wait(), timeout=15.0)

            # Lock MUST be free while jump_to I/O is blocked!
            assert not flow.lock.locked()
            async with asyncio.timeout(1.0):
                async with flow.lock:
                    pass

            release_jump.set()
            with pytest.raises(ContractError) as exc_402:
                await start_task
            assert exc_402.value.code == "payment_required"

            # Chart MUST have rolled back flow.extended=False, restored shared live feed (non-blank) and indicators!
            assert flow.extended is False
            assert flow.feed is shared_feed
            assert len(flow.feed.columns["time"]) == len(rows)
            assert "volume" in flow.bindings
            assert flow.replay is None

            # 2) jump_to succeeds returning rows whose earliest bar is STILL > target_time:
            #    must ALSO roll back flow.extended=False and restore shared live feed + indicators!
            market.read = orig_read
            with pytest.raises(ContractError) as exc_early:
                await app.start_replay("w1", ReplayStart(chartId=cid, at=too_early))
            assert exc_early.value.code == "invalid_input"
            assert flow.extended is False
            assert flow.feed is shared_feed
            assert len(flow.feed.columns["time"]) == len(rows)
            assert "volume" in flow.bindings
            await stream.aclose()
        finally:
            await app.close()

    asyncio.run(scenario())


def test_b_m8_restore_after_switch_rolls_back_shared_feed_and_indicators_on_jump_failure(tmp_path: Path):
    async def scenario():
        market = FakeMarket()
        rows_5m = _make_rows(40, start_ms=BASE_TS, step_ms=5 * MINUTE)
        # 1m live feed only covers the very tail, and older 1m jump fails with 402!
        rows_1m_live = _make_rows(20, start_ms=BASE_TS + 1_000 * MINUTE, step_ms=MINUTE)
        app = ChartApp(market, tmp_path / "data", tmp_path / "indicators")
        try:
            created = await app.create_chart("w1", ChartCreate(instrumentId=BTC["instrumentId"], timeframe="5m"))
            cid = created["chartId"]
            rev = created["revision"]
            stream = await app.chart_stream("w1", cid)
            sess_5m = await market.session(BTC["instrumentId"])
            sess_5m.replace(rows_5m, has_more_before=False)
            sess_5m.status("live")

            flow = app.flow("w1", cid)
            for _ in range(100):
                if flow.feed is not None and flow.feed.ready.is_set() and "volume" in flow.bindings:
                    break
                await asyncio.sleep(0.02)
            assert "volume" in flow.bindings

            # Start replay at an early 5m timestamp (BASE_TS + 10 * 5m).
            replay_at = rows_5m[10]["time"]
            await app.start_replay("w1", ReplayStart(chartId=cid, at=replay_at))
            assert flow.replay is not None

            # Intercept 1m jump_to older read: assert lock is NOT held, then fail with 402.
            jump_entered = asyncio.Event()
            release_jump = asyncio.Event()

            async def _fail_1m_jump(params):
                jump_entered.set()
                await release_jump.wait()
                raise ContractError("payment_required", "1m history requires payment", {"remedy": _remedy()})

            market.read = _fail_1m_jump

            # Switch timeframe from 5m -> 1m while replaying!
            prev_sessions = len(market.sessions)
            await app.commit(
                "w1",
                ChartCommit(
                    chartId=cid,
                    baseRevision=rev,
                    commands=COMMANDS.validate_python([{"type": "selection.set", "timeframe": "1m"}]),
                ),
            )
            for _ in range(100):
                if len(market.sessions) > prev_sessions:
                    break
                await asyncio.sleep(0.02)
            sess_1m = market.sessions[-1]
            sess_1m.replace(rows_1m_live, has_more_before=True)
            sess_1m.status("live")

            await asyncio.wait_for(jump_entered.wait(), timeout=5.0)
            assert not flow.lock.locked()
            release_jump.set()

            # Wait for follow_latest to finish restoring shared 1m live feed and rebinding indicators!
            for _ in range(150):
                if (
                    flow.following is not None
                    and flow.following.done()
                    and flow.feed is not None
                    and not flow.extended
                    and "volume" in flow.bindings
                ):
                    break
                await asyncio.sleep(0.02)

            assert flow.extended is False
            assert flow.replay is None
            assert flow.feed is not None
            assert len(flow.feed.columns["time"]) == len(rows_1m_live)
            assert "volume" in flow.bindings
            await stream.aclose()
        finally:
            await app.close()

    asyncio.run(scenario())


# ── B-L12: collect_referenced_layer_digests scans changes table (kind='chart') ─


def test_b_l12_collect_referenced_layer_digests_preserves_rollback_history_sidecars(tmp_path: Path):
    data_dir = tmp_path / "chart_data"
    store = Store(data_dir / "chart.db")
    layer_store = research.LayerStore(data_dir / "research_layers")
    try:
        def _layer(run_id: str, value: float) -> ResearchLayer:
            return ResearchLayer.model_validate({
                "id": run_id,
                "label": f"Layer {run_id}",
                "instrumentId": BTC["instrumentId"],
                "timeframe": "1d",
                "adjustment": "raw",
                "window": {"from": "2025-06-01T00:00:00Z", "to": "2025-06-03T00:00:00Z"},
                "panes": [],
                "series": [],
                "markers": [{"time": "2025-06-02T00:00:00Z", "side": "buy", "price": value, "quantity": 1.0}],
            })

        digest_orig = layer_store.write(_layer("run:orig", 100.0))
        digest_chg = layer_store.write(_layer("run:chg", 200.0))
        digest_orphan = layer_store.write(_layer("run:orphan", 300.0))

        # Chart currently has NO layers (all deleted), but changes table holds rollback history referencing both digests!
        store.put_chart("c1", "w1", 2, {"id": "c1", "layers": []})
        store.db.execute(
            "INSERT INTO changes(call_id, run_id, workspace, kind, object_id, original, changed) VALUES(?,?,?,?,?,?,?)",
            (
                "call-1",
                "run-1",
                "w1",
                "chart",
                "c1",
                json.dumps({"id": "c1", "layers": [{"id": "run:orig", "digest": digest_orig}]}),
                json.dumps({"id": "c1", "layers": [{"id": "run:chg", "digest": digest_chg}]}),
            ),
        )

        refs = research.collect_referenced_layer_digests(store)
        assert digest_orig in refs
        assert digest_chg in refs
        assert digest_orphan not in refs

        pruned = research.prune_unreferenced_research_layers(data_dir, refs)
        assert pruned == 1
        assert layer_store.path_for(digest_orig).is_file()
        assert layer_store.path_for(digest_chg).is_file()
        assert not layer_store.path_for(digest_orphan).exists()
    finally:
        store.close()
