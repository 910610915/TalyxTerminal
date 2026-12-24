"""Unit tests for v0.4.0 Block B: fine-grained prepare stages, cacheOnly pass-through, and crypto tick archive truncation."""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.quant.backend import (
    allocation_runs,
    data_freeze,
    execution,
    market_inputs,
    market_precheck,
    public_inputs,
    public_objects,
    research_inputs,
    signal_runs,
)
from modules.quant.backend.adapters.strategy import StrategyAdapter
from modules.quant.backend.freeze_store import DataFreezeStore

DAY1_OPEN = "2026-04-06T01:30:00+00:00"
DAY1_CLOSE = "2026-04-06T07:00:00+00:00"
DAY2_OPEN = "2026-04-07T01:30:00+00:00"
DAY2_CLOSE = "2026-04-07T07:00:00+00:00"


CN_IID = "vi2_" + "a" * 32
FX_IID = "vi2_" + "b" * 32
PERP_IID = "vi2_" + "c" * 32


def _cn_stock_inst() -> dict[str, Any]:
    return {
        "identityVersion": 2,
        "instrumentId": CN_IID,
        "venueId": "CN",
        "symbol": "600519.SH",
        "displaySymbol": "600519.SH",
        "marketType": "spot",
        "assetClass": "equity",
        "contractOrientation": "none",
        "calendarId": "XSHG",
        "currency": "CNY",
        "adjustmentEligible": True,
    }


def _fx_cny_inst() -> dict[str, Any]:
    return {
        "identityVersion": 2,
        "instrumentId": FX_IID,
        "venueId": "FX",
        "symbol": "FX:CNYUSD",
        "displaySymbol": "CNYUSD",
        "marketType": "spot",
        "assetClass": "fx",
        "contractOrientation": "none",
        "calendarId": "XSHG",
        "currency": "USD",
        "adjustmentEligible": False,
    }


def _crypto_perp_inst() -> dict[str, Any]:
    return {
        "identityVersion": 2,
        "instrumentId": PERP_IID,
        "venueId": "binance",
        "symbol": "BTC/USDT:USDT",
        "displaySymbol": "binance:BTC/USDT:USDT",
        "marketType": "swap",
        "assetClass": "crypto",
        "contractOrientation": "linear",
        "calendarId": "24_7",
        "currency": "USDT",
        "quote": "USDT",
        "adjustmentEligible": False,
    }


def _ns(iso_str: str) -> int:
    return int(pd.Timestamp(iso_str).as_unit("ns").value)


class _RecordingCall:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.task_id = "task-1"
        self.call_id = "call-1"
        self.caller = SimpleNamespace(origin="user")

    def progress(self, payload: dict[str, Any]) -> None:
        self.events.append(dict(payload))


class _FakeMarketCtx:
    """In-memory synthetic Market action router recording every call payload."""

    def __init__(
        self,
        *,
        bars_empty: bool = False,
        coverage_rows: list[dict[str, Any]] | None = None,
        estimate_paid: bool = False,
        export_files: list[dict[str, Any]] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.bars_empty = bars_empty
        self.coverage_rows = coverage_rows if coverage_rows is not None else []
        self.estimate_paid = estimate_paid
        self.export_files = export_files if export_files is not None else []
        self._tasks: dict[str, dict[str, Any]] = {}
        self.actions: dict[str, Any] = {
            "market.instruments.get": True,
            "market.calendar.sessions": True,
            "market.read_series": True,
            "market.read_research": True,
            "market.instruments.terms": True,
            "market.read_coverage": True,
            "market.estimate_fetch": True,
            "market.fetch": True,
            "market.export": True,
        }

    async def call(self, name: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, dict(payload)))
        if name == "market.instruments.get":
            items = []
            for sym in payload.get("symbols") or []:
                if "CNY" in str(sym) or sym == FX_IID:
                    items.append({"symbol": sym, "status": "ok", "instrument": _fx_cny_inst(), "codes": []})
                elif "BTC" in str(sym) or sym == PERP_IID:
                    items.append({"symbol": sym, "status": "ok", "instrument": _crypto_perp_inst(), "codes": []})
                else:
                    items.append({"symbol": sym, "status": "ok", "instrument": _cn_stock_inst(), "codes": []})
            return {"items": items, "nextCursor": None}

        if name == "market.calendar.sessions":
            cal_id = payload["calendarId"]
            cur = date.fromisoformat(payload["startDate"])
            stop = date.fromisoformat(payload["endDate"])
            sessions = []
            while cur <= stop:
                day = cur.isoformat()
                if cal_id == "XSHG":
                    sessions.append({"date": day, "open": f"{day}T01:30:00+00:00", "close": f"{day}T07:00:00+00:00", "breaks": []})
                else:
                    sessions.append({"date": day, "open": f"{day}T00:00:00+00:00", "close": f"{day}T23:59:59+00:00", "breaks": []})
                cur += timedelta(days=1)
            return {
                "timezone": "Asia/Shanghai" if cal_id == "XSHG" else "UTC",
                "dayStart": "00:00",
                "evidence": "verified",
                "sessions": sessions,
                "nextCursor": None,
            }

        if name == "market.read_series":
            series = payload["series"]
            iid = payload["instrumentId"]
            if self.bars_empty:
                return {
                    "instrumentId": iid,
                    "seriesId": series["seriesId"],
                    "revision": 1,
                    "source": {"sourceId": "tushare"},
                    "gaps": [],
                    "columns": {"time": [], "closeTime": [], "open": [], "high": [], "low": [], "close": [], "volume": []},
                    "range": None,
                    "hasMoreBefore": False,
                    "nextBefore": None,
                }
            t1, t2 = _ns(DAY1_OPEN), _ns(DAY2_OPEN)
            c1, c2 = _ns(DAY1_CLOSE), _ns(DAY2_CLOSE)
            return {
                "instrumentId": iid,
                "seriesId": series["seriesId"],
                "revision": 1,
                "source": {"sourceId": "tushare"},
                "gaps": [],
                "columns": {
                    "time": [t1, t2],
                    "closeTime": [c1, c2],
                    "open": [100.0, 102.0],
                    "high": [103.0, 105.0],
                    "low": [99.0, 101.0],
                    "close": [102.0, 104.0],
                    "volume": [1000.0, 1200.0],
                },
                "range": {"start": str(t1), "end": str(t2 + 1), "unit": "ns", "bounds": "[)"},
                "hasMoreBefore": False,
                "nextBefore": None,
            }

        if name == "market.read_research":
            data_kind = payload["data"]
            if data_kind == "members":
                return {
                    "columns": [{"name": "instrumentId"}, {"name": "start"}, {"name": "end"}, {"name": "knownAt"}],
                    "rows": [[CN_IID, "2026-01-01", None, "2026-01-01T00:00:00Z"]],
                    "meta": [],
                    "unmapped": 0,
                    "total": 1,
                    "note": None,
                    "nextCursor": None,
                }
            return {
                "columns": [{"name": "instrumentId"}],
                "rows": [],
                "meta": [{"instrumentId": CN_IID, "revision": 1, "source": {"sourceId": "tushare"}}],
                "unmapped": 0,
                "total": 0,
                "note": None,
                "nextCursor": None,
            }

        if name == "market.instruments.terms":
            items = []
            for entry in payload.get("series") or []:
                items.append({
                    "instrumentId": entry["instrumentId"],
                    "stock": {"sessions": []} if payload.get("start") else None,
                    "unavailable": {},
                })
            return {"items": items, "nextCursor": None}

        if name == "market.read_coverage":
            cols = [{"name": k} for k in ("instrumentId", "symbol", "data", "timeframe", "start", "end")]
            rows = [[r.get(c["name"]) for c in cols] for r in self.coverage_rows]
            return {"columns": cols, "rows": rows, "total": len(rows), "nextCursor": None}

        if name == "market.estimate_fetch":
            if self.estimate_paid:
                return {
                    "paidRequired": True,
                    "paidSources": ["databento"],
                    "estimatedBytes": 1024,
                    "estimatedSeconds": 5.0,
                    "conflicts": [],
                }
            return {"paidRequired": False, "paidSources": [], "estimatedBytes": 0, "estimatedSeconds": 0.0, "conflicts": []}

        if name == "market.fetch":
            tid = f"task-fetch-{len(self._tasks) + 1}"
            self._tasks[tid] = {"state": "completed", "result": {"state": "completed", "jobId": "job-1", "failures": []}}
            return {"taskId": tid}

        if name == "market.export":
            tid = f"task-export-{len(self._tasks) + 1}"
            self._tasks[tid] = {"state": "completed", "result": {"files": list(self.export_files), "failures": [], "gaps": []}}
            return {"taskId": tid}

        if name == "platform.tasks.get":
            return self._tasks[payload["taskId"]]

        raise AssertionError(f"Unexpected Market action: {name}")


# ── 1. Fine-grained A-share cold-start progress stages ────────────────────────


def test_freeze_bars_reports_all_fine_grained_stages_in_order(tmp_path: Path) -> None:
    ctx = _FakeMarketCtx()
    store = DataFreezeStore(tmp_path / "freeze")
    service = data_freeze.FreezeService(ctx, store, lists=None)
    call = _RecordingCall()

    asyncio.run(service.freeze_bars(
        symbols=["600519.SH"],
        timeframe="1d",
        start="2026-04-06",
        end="2026-04-07",
        extras=["limits", "corporate_actions", "industry", "shares", "st", "fx"],
        magnifier_timeframe="1m",
        tick_kind="trades",
        fill_ticks=False,
        export=False,
        call=call,
    ))
    stages = [event["stage"] for event in call.events if "stage" in event]
    expected = [
        "fetching_bars",
        "fetching_factors",
        "fetching_magnifier",
        "fetching_ticks",
        "fetching_limits",
        "fetching_corporate_actions",
        "fetching_classification",
        "fetching_shares",
        "fetching_st",
        "fetching_aux",
    ]
    assert stages == expected


def test_prepare_stage_call_updates_run_stage_and_publishes_on_transitions() -> None:
    updates: list[tuple[str, dict[str, Any]]] = []
    published: list[tuple[str, dict[str, Any]]] = []
    run = {"id": "run-1", "objectId": "obj-1", "workspaceId": "ws-1", "number": 3, "state": "preparing", "stage": "preparing"}

    class _FakeStore:
        def update(self, run_id: str, **changes: Any) -> dict[str, Any]:
            updates.append((run_id, changes))
            run.update(changes)
            return dict(run)

    services = SimpleNamespace(
        library=SimpleNamespace(ctx=SimpleNamespace(publish=lambda ev, payload: published.append((ev, payload))))
    )
    inner = _RecordingCall()
    wrapped = execution._PrepareStageCall(inner, _FakeStore(), services, run, min_progress_interval=0.2)

    wrapped.progress({"stage": "fetching_bars", "done": 0, "total": 500, "progress": 0.0})
    for idx in range(1, 499):
        wrapped.progress({"stage": "fetching_bars", "done": idx, "total": 500, "progress": idx / 500})
    wrapped.progress({"stage": "fetching_bars", "done": 500, "total": 500, "progress": 1.0})
    wrapped.progress({"stage": "fetching_factors"})
    wrapped.progress({"stage": "fetching_classification"})

    assert [chg["stage"] for _, chg in updates] == ["fetching_bars", "fetching_factors", "fetching_classification"]
    assert len(published) == 3
    assert all(ev == "object_run_changed" and payload["runId"] == "run-1" for ev, payload in published)
    # 500 tight intra-stage ticks are throttled instead of spamming 500 IPC events, while transitions + final step emit
    assert len(inner.events) < 20
    assert inner.events[0]["stage"] == "fetching_bars" and inner.events[0]["done"] == 0
    assert any(e["stage"] == "fetching_bars" and e.get("done") == 500 for e in inner.events)
    assert [e["stage"] for e in inner.events[-2:]] == ["fetching_factors", "fetching_classification"]
    assert all(e["runId"] == "run-1" and e["number"] == 3 for e in inner.events)

    # Also works when inner call is None (private HTTP route invocation)
    wrapped_none = execution._PrepareStageCall(None, _FakeStore(), services, run)
    wrapped_none.progress({"stage": "fetching_st"})
    assert run["stage"] == "fetching_st"
    assert len(published) == 4


# ── 2. cacheOnly end-to-end pass-through ──────────────────────────────────────


def test_market_inputs_and_research_inputs_force_fill_none_when_cache_only() -> None:
    ctx = _FakeMarketCtx()
    inst = _cn_stock_inst()
    series = market_inputs.price_series(inst, "1d", False)

    async def _run() -> None:
        await market_inputs.read_window(ctx, series, _ns(DAY1_OPEN), _ns(DAY2_CLOSE) + 1, cache_only=True)
        await research_inputs.read_pages(
            ctx,
            {"asOf": "2026-04-08T00:00:00Z", "data": "factors", "symbols": [inst["instrumentId"]]},
            cache_only=True,
        )

    asyncio.run(_run())
    series_calls = [p for name, p in ctx.calls if name == "market.read_series"]
    research_calls = [p for name, p in ctx.calls if name == "market.read_research"]
    assert series_calls and all(c["fill"] == "none" for c in series_calls)
    assert research_calls and all(c["fill"] == "none" for c in research_calls)


def test_freeze_bars_and_ticks_cache_only_never_fetch_and_error_when_empty(tmp_path: Path) -> None:
    # Populated local cache: all reads pass fill="none", terms omits start/end, market.fetch is never called
    ctx = _FakeMarketCtx(bars_empty=False)
    store = DataFreezeStore(tmp_path / "freeze-hit")
    service = data_freeze.FreezeService(ctx, store, lists=None)
    asyncio.run(service.freeze_bars(
        index={"symbol": "CN:000300"},
        timeframe="1d",
        start="2026-04-06",
        end="2026-04-07",
        extras=["limits", "corporate_actions", "industry", "shares", "st", "fx"],
        magnifier_timeframe="1m",
        tick_kind="trades",
        fill_ticks=True,
        export=False,
        cache_only=True,
    ))
    assert not any(name == "market.fetch" for name, _ in ctx.calls)
    assert all(p["fill"] == "none" for name, p in ctx.calls if name in ("market.read_series", "market.read_research", "market.export"))
    terms_calls = [p for name, p in ctx.calls if name == "market.instruments.terms"]
    assert terms_calls and all("start" not in p and "end" not in p for p in terms_calls)

    # Empty local cache: freeze_bars raises explicit ContractError("no_data")
    empty_ctx = _FakeMarketCtx(bars_empty=True)
    empty_svc = data_freeze.FreezeService(empty_ctx, DataFreezeStore(tmp_path / "freeze-miss"), lists=None)
    with pytest.raises(ContractError) as exc_bars:
        asyncio.run(empty_svc.freeze_bars(
            symbols=["600519.SH"],
            timeframe="1d",
            start="2026-04-06",
            end="2026-04-07",
            export=False,
            cache_only=True,
        ))
    assert exc_bars.value.code == "no_data"
    assert exc_bars.value.details.get("cacheOnly") is True
    assert not any(name == "market.fetch" for name, _ in empty_ctx.calls)

    # Empty local tick cache: freeze_ticks raises explicit ContractError("no_data") without market.fetch
    with pytest.raises(ContractError) as exc_ticks:
        asyncio.run(empty_svc.freeze_ticks(
            symbols=["600519.SH"],
            tick_kind="trades",
            start="2026-04-06",
            end="2026-04-07",
            fill="missing",
            cache_only=True,
        ))
    assert exc_ticks.value.code == "no_data"
    assert exc_ticks.value.details.get("cacheOnly") is True
    assert not any(name == "market.fetch" for name, _ in empty_ctx.calls)


def test_precheck_market_fetch_cache_only_skips_402_and_checks_local_coverage() -> None:
    # Even when estimate_fetch would return paidRequired=True, cache_only=True skips 402 and checks local coverage
    ctx_miss = _FakeMarketCtx(estimate_paid=True, coverage_rows=[])
    with pytest.raises(ContractError) as exc:
        asyncio.run(market_precheck.precheck_market_fetch(
            ctx_miss,
            symbols=[CN_IID],
            data_cfg={"timeframe": "1d"},
            run_cfg={},
            object_kind="strategy",
            start="2026-04-06",
            end="2026-04-07",
            cache_only=True,
        ))
    assert exc.value.code == "no_data"
    assert exc.value.details.get("code") == "cache_only_no_data"
    assert not any(name == "market.estimate_fetch" for name, _ in ctx_miss.calls)

    # Local coverage overlaps window -> passes without 402
    ctx_hit = _FakeMarketCtx(
        estimate_paid=True,
        coverage_rows=[{
            "instrumentId": CN_IID,
            "symbol": "600519.SH",
            "data": "bars",
            "timeframe": "1d",
            "start": "2026-04-01T00:00:00Z",
            "end": "2026-04-08T00:00:00Z",
        }],
    )
    res = asyncio.run(market_precheck.precheck_market_fetch(
        ctx_hit,
        symbols=[CN_IID],
        data_cfg={"timeframe": "1d"},
        run_cfg={},
        object_kind="strategy",
        start="2026-04-06",
        end="2026-04-07",
        cache_only=True,
    ))
    assert res["paidRequired"] is False
    assert res["cacheOnly"] is True
    assert not any(name == "market.estimate_fetch" for name, _ in ctx_hit.calls)


def test_public_inputs_and_adapters_propagate_cache_only() -> None:
    assert public_inputs.StartSingleRun(objectId="obj-1", cacheOnly=True).cacheOnly is True
    assert public_inputs.StartSweepRun(
        objectId="obj-1", mode="sweep", axes=[{"name": "p", "values": [1, 2]}], cacheOnly=True,
    ).cacheOnly is True
    assert public_inputs.StartWalkForwardRun(
        objectId="obj-1", mode="walk_forward", axes=[{"name": "p", "values": [1, 2]}],
        windowType="rolling", trainLength=6, testLength=2, cacheOnly=True,
    ).cacheOnly is True
    assert public_inputs.StartNotebookBacktest(
        mode="notebook_backtest", strategy="obj-1", cacheOnly=True,
    ).cacheOnly is True
    assert public_inputs.FreezeResearchBars(
        symbols=["600519.SH"], start="2026-04-01", cacheOnly=True,
    ).cacheOnly is True
    analyze_in = public_inputs.AnalyzeRun(
        runId="run-1", kind="verify_on_ticks", end="2026-04-08", cacheOnly=True,
    )
    assert analyze_in.cacheOnly is True
    assert analyze_in.end == "2026-04-08"

    recorded: list[tuple[str, dict[str, Any]]] = []

    class _SpyFreeze:
        async def freeze_bars(self, **kwargs: Any) -> dict[str, Any]:
            recorded.append(("freeze_bars", kwargs))
            return {"freezeId": "frz-1"}

        async def freeze_ticks(self, **kwargs: Any) -> dict[str, Any]:
            recorded.append(("freeze_ticks", kwargs))
            return {"freezeId": "frz-tick"}

    fake_ctx = SimpleNamespace(handlers={}, workspace=lambda: "ws-1")
    services = SimpleNamespace(
        ctx=fake_ctx,
        freeze=_SpyFreeze(),
        freeze_store=None,
        run_store=SimpleNamespace(run_dir=lambda rid: Path(".")),
    )

    public_objects.register_object_actions(fake_ctx, services)
    asyncio.run(fake_ctx.handlers["freeze_research_bars"](
        {"symbols": ["600519.SH"], "start": "2026-04-01", "cacheOnly": True}, None,
    ))
    assert recorded[-1] == ("freeze_bars", {
        "symbols": ["600519.SH"], "list_id": None, "index": None, "timeframe": "1d",
        "start": "2026-04-01", "end": None, "extras": None, "call": None, "cache_only": True,
    })

    # StrategyAdapter.prepare
    strat = StrategyAdapter()
    asyncio.run(strat.prepare(
        {"settings": {"data": {"symbols": ["600519.SH"], "start": "2026-04-01", "timeframe": "1d"}, "run": {}}},
        {"cacheOnly": True},
        services,
        None,
    ))
    assert recorded[-1][0] == "freeze_bars"
    assert recorded[-1][1]["cache_only"] is True

    # signal_runs.prepare_signal
    asyncio.run(signal_runs.prepare_signal(
        {"settings": {"mode": "formula", "formula": "$close", "data": {"symbols": ["600519.SH"], "start": "2026-04-01"}, "run": {"filters": {"newListingDays": 0}}}},
        {"cacheOnly": True},
        services,
        None,
    ))
    assert recorded[-1][0] == "freeze_bars"
    assert recorded[-1][1]["cache_only"] is True

    # allocation_runs._freeze_for_allocation
    asyncio.run(allocation_runs._freeze_for_allocation(
        services,
        {"data": {"symbols": ["600519.SH"], "start": "2026-04-01"}, "params": {"currency": "USD"}},
        [{"ticker": "600519.SH"}],
        None,
        cache_only=True,
    ))
    assert recorded[-1][0] == "freeze_bars"
    assert recorded[-1][1]["cache_only"] is True


# ── 3. Crypto perp verify_on_ticks archive tail truncation ──────────────────────


def test_validate_real_tick_coverage_crypto_tail_truncation_and_boundaries() -> None:
    now_ns = int(datetime(2026, 4, 10, 12, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
    perp = _crypto_perp_inst()
    ctx = _FakeMarketCtx(coverage_rows=[])

    # Case 1: crypto swap trades with end="latest" -> suggests 2026-04-08 (UTC today - 2d)
    with pytest.raises(ContractError) as exc_latest:
        asyncio.run(data_freeze.validate_real_tick_coverage(
            ctx, [perp], tick_kind="trades", start="2026-04-01", end="latest", now_ns=now_ns,
        ))
    details = exc_latest.value.details
    assert details["suggestedEnd"] == "2026-04-08"
    assert "2026-04-08" in details["slowTailWarning"]
    assert any(
        ex["id"] == "truncate_to_archive" and ex.get("suggestedEnd") == "2026-04-08"
        for ex in details["exits"]
    )

    # Case 2: crypto swap trades with explicit end=2026-04-09 (yesterday, unarchived) -> also suggests 2026-04-08
    with pytest.raises(ContractError) as exc_recent:
        asyncio.run(data_freeze.validate_real_tick_coverage(
            ctx, [perp], tick_kind="trades", start="2026-04-01", end="2026-04-09", now_ns=now_ns,
        ))
    assert exc_recent.value.details["suggestedEnd"] == "2026-04-08"

    # Case 3: end already <= 2026-04-08 -> NO slowTailWarning or truncate_to_archive exit
    with pytest.raises(ContractError) as exc_archived:
        asyncio.run(data_freeze.validate_real_tick_coverage(
            ctx, [perp], tick_kind="trades", start="2026-04-01", end="2026-04-08", now_ns=now_ns,
        ))
    assert "suggestedEnd" not in exc_archived.value.details
    assert not any(ex["id"] == "truncate_to_archive" for ex in exc_archived.value.details["exits"])

    # Case 4: start > archived_cutoff (2026-04-09 > 2026-04-08) -> NO invalid suggestedEnd
    with pytest.raises(ContractError) as exc_short:
        asyncio.run(data_freeze.validate_real_tick_coverage(
            ctx, [perp], tick_kind="trades", start="2026-04-09", end="latest", now_ns=now_ns,
        ))
    assert "suggestedEnd" not in exc_short.value.details

    # Case 5: tick_kind="quotes" -> NO crypto trades archive warning
    with pytest.raises(ContractError) as exc_quotes:
        asyncio.run(data_freeze.validate_real_tick_coverage(
            ctx, [perp], tick_kind="quotes", start="2026-04-01", end="latest", now_ns=now_ns,
        ))
    assert "suggestedEnd" not in exc_quotes.value.details

    # Case 6: A-share equity (non-crypto) -> NO crypto trades archive warning
    with pytest.raises(ContractError) as exc_stock:
        asyncio.run(data_freeze.validate_real_tick_coverage(
            ctx, [_cn_stock_inst()], tick_kind="trades", start="2026-04-01", end="latest", now_ns=now_ns,
        ))
    assert "suggestedEnd" not in exc_stock.value.details

    # Case 7: Crypto already has latest tail cached (2026-04-05..2026-04-10T12:00Z) and only early start is missing -> NO false tail warning
    ctx_tail_cached = _FakeMarketCtx(coverage_rows=[{
        "instrumentId": PERP_IID,
        "symbol": "binance:BTC/USDT:USDT",
        "data": "trades",
        "start": "2026-04-05T00:00:00Z",
        "end": "2026-04-10T12:00:00Z",
    }])
    with pytest.raises(ContractError) as exc_late_only:
        asyncio.run(data_freeze.validate_real_tick_coverage(
            ctx_tail_cached, [perp], tick_kind="trades", start="2026-04-01", end="latest", now_ns=now_ns,
        ))
    assert "suggestedEnd" not in exc_late_only.value.details
    assert not any(ex["id"] == "truncate_to_archive" for ex in exc_late_only.value.details["exits"])

    # Case 8: Mixed universe where crypto is fully covered and only stock is missing -> NO false crypto tail warning
    ctx_mixed_crypto_ok = _FakeMarketCtx(coverage_rows=[{
        "instrumentId": PERP_IID,
        "symbol": "binance:BTC/USDT:USDT",
        "data": "trades",
        "start": "2026-04-01T00:00:00Z",
        "end": "2026-04-10T12:00:00Z",
    }])
    with pytest.raises(ContractError) as exc_mixed:
        asyncio.run(data_freeze.validate_real_tick_coverage(
            ctx_mixed_crypto_ok, [perp, _cn_stock_inst()], tick_kind="trades", start="2026-04-01", end="latest", now_ns=now_ns,
        ))
    assert "suggestedEnd" not in exc_mixed.value.details


def test_precheck_cache_only_blocks_uncached_index_and_missing_magnifier_without_creating_qrun(tmp_path: Path) -> None:
    from modules.quant.backend import run_store
    from modules.quant.backend.work_records import WorkRecords

    # 1) Uncached index members under cacheOnly=True fails BEFORE RunController._admit() creates any qrun
    class _EmptyMembersCtx(_FakeMarketCtx):
        async def call(self, name: str, payload: dict[str, Any]) -> dict[str, Any]:
            if name == "market.read_research" and payload.get("data") == "members":
                self.calls.append((name, dict(payload)))
                return {"columns": [{"name": "instrumentId"}], "rows": [], "meta": [], "unmapped": 0, "total": 0, "note": None, "nextCursor": None}
            return await super().call(name, payload)

    records = WorkRecords(tmp_path / "records")
    try:
        rstore = run_store.RunStore(records)
        ctx = _EmptyMembersCtx(coverage_rows=[])
        services = SimpleNamespace(
            ctx=ctx,
            freeze=data_freeze.FreezeService(ctx, DataFreezeStore(tmp_path / "frz"), lists=None),
            freeze_store=DataFreezeStore(tmp_path / "frz"),
            library=SimpleNamespace(store=None, ctx=SimpleNamespace(publish=lambda *a, **k: None)),
            run_store=rstore,
        )
        sig_obj = {
            "id": "obj-sig-1",
            "kind": "signal",
            "name": "Sig Index",
            "workspaceId": "ws-1",
            "settings": {"mode": "formula", "formula": "$close", "data": {"index": {"symbol": "CN:000300"}, "start": "2026-04-01"}, "run": {}},
        }
        with pytest.raises(ContractError) as exc_idx:
            asyncio.run(rstore.jobs.start(SimpleNamespace(default_entry="signal.py"), "single", {"cacheOnly": True}, sig_obj, services, None))
        assert exc_idx.value.code == "no_data"
        assert exc_idx.value.details.get("cacheOnly") is True
        assert records.list("qrun") == []
        assert all(p["fill"] == "none" for name, p in ctx.calls if name == "market.read_research")
    finally:
        records.close()

    # 2) Strategy with intrabar="magnifier" cached 1h but missing 1m -> cacheOnly precheck rejects before _admit()
    ctx_no_mag = _FakeMarketCtx(coverage_rows=[{
        "instrumentId": CN_IID,
        "symbol": "600519.SH",
        "data": "bars",
        "timeframe": "1h",
        "start": "2026-04-01T00:00:00Z",
        "end": "2026-04-08T00:00:00Z",
    }])
    with pytest.raises(ContractError) as exc_mag:
        asyncio.run(market_precheck.precheck_market_fetch(
            ctx_no_mag,
            symbols=[CN_IID],
            data_cfg={"timeframe": "1h"},
            run_cfg={"eventMode": "bars", "intrabar": "magnifier", "magnifierTimeframe": "1m"},
            object_kind="strategy",
            start="2026-04-06",
            end="2026-04-07",
            cache_only=True,
        ))
    assert exc_mag.value.code == "no_data"
    assert exc_mag.value.details.get("timeframe") == "1m"


def test_replay_bar_strategy_on_ticks_slices_end_override_and_records_verified_range(tmp_path: Path) -> None:
    import numpy as np
    import pyarrow as pa
    import pyarrow.parquet as pq

    from modules.quant.backend import run_store, strategy_compute
    from modules.quant.backend.work_records import WorkRecords

    store = DataFreezeStore(tmp_path / "end_trim_frz")
    records = WorkRecords(tmp_path / "end_trim_rec")
    try:
        rstore = run_store.RunStore(records)
        t0_ms = int(pd.Timestamp("2026-04-01T00:00:00Z").value // 1_000_000)
        n_bars = 10  # 2026-04-01 .. 2026-04-10
        times = np.array([t0_ms + i * 86_400_000 for i in range(n_bars)], dtype=np.int64)
        prices = 100.0 + np.arange(n_bars, dtype=np.float64)
        perp = {**_crypto_perp_inst(), "column": "binance:BTC/USDT:USDT", "timezone": "UTC", "dayStart": "00:00"}
        sessions = {
            pd.Timestamp(int(t), unit="ms", tz="UTC").date().isoformat(): [int(t), int(t) + 86_400_000]
            for t in times
        }
        bars_df = pd.DataFrame({
            "instrumentId": [PERP_IID] * n_bars,
            "column": ["binance:BTC/USDT:USDT"] * n_bars,
            "symbol": ["BTC/USDT:USDT"] * n_bars,
            "time": times,
            "label": times,
            "openAt": times,
            "closeAt": times + 86_400_000,
            "knownAt": times + 86_400_000,
            "sessionDate": [pd.Timestamp(int(t), unit="ms", tz="UTC").date().isoformat() for t in times],
            "open": prices,
            "high": prices + 1.0,
            "low": prices - 1.0,
            "close": prices + 0.5,
            "volume": np.full(n_bars, 50.0),
            "mp": np.ones(n_bars),
            "mv": np.ones(n_bars),
        })
        mark_rows = [
            {
                "time": int(times[i]),
                "closeTime": int(times[i]) + 86_400_000,
                "open": float(prices[i]),
                "high": float(prices[i]) + 1.0,
                "low": float(prices[i]) - 1.0,
                "close": float(prices[i]) + 0.5,
            }
            for i in range(n_bars)
        ]
        bar_fid = store.write_freeze(
            fingerprint_payload={"perp_end_trim_bars": True},
            timeframe="1d",
            start_date="2026-04-01",
            end_date="2026-04-10",
            bars=bars_df,
            info={
                "instruments": [perp],
                "dailyAnnualization": 365,
                "calendars": {"24_7": {"timezone": "UTC", "dayStart": "00:00", "sessions": sessions, "breaks": []}},
            },
            extras={
                "mark": {"kind": "mark", "byInstrument": {PERP_IID: mark_rows}},
                "limits": {
                    "kind": "limits",
                    "byInstrument": {
                        PERP_IID: {
                            "instrumentId": PERP_IID,
                            "contractMultiplier": "1",
                            "minQuantity": "0.001",
                            "quantityIncrement": "0.001",
                            "priceIncrement": "0.1",
                            "unavailable": {},
                        }
                    },
                },
            },
        )["freezeId"]
        # Real trade ticks only frozen through archived cutoff 2026-04-08 (days 0..7)
        trunc_times = times[:8]
        trunc_prices = prices[:8]
        tick_ts = np.array([int(t) * 1_000_000 + 1_000_000_000 for t in trunc_times], dtype=np.int64)
        tr_pq = tmp_path / "perp_trades.parquet"
        pq.write_table(
            pa.table({
                "time": pa.array(tick_ts, type=pa.int64()),
                "price": pa.array(trunc_prices, type=pa.float64()),
                "size": pa.array(np.full(len(trunc_times), 1.0), type=pa.float64()),
                "side": pa.array([1] * len(trunc_times), type=pa.int8()),
            }),
            tr_pq,
        )
        tick_fid = store.write_freeze_v3(
            fingerprint_payload={"perp_end_trim_ticks": True},
            timeframe="trades",
            start_date="2026-04-01",
            end_date="2026-04-08",
            info={
                "eventMode": "trades",
                "instruments": [perp],
                "coverage": {"start": "2026-04-01", "end": "2026-04-08"},
            },
            streams={"trades": [{"instrumentId": PERP_IID, "srcPath": str(tr_pq), "rows": len(trunc_times), "startNs": int(tick_ts[0]), "endNs": int(tick_ts[-1])}]},
        )["freezeId"]
        src_dir = tmp_path / "perp_src"
        src_dir.mkdir()
        (src_dir / "strategy.py").write_text(
            "class Strategy:\n    def on_bars(self, ctx, bars):\n        if ctx.portfolio.position_qty('binance:BTC/USDT:USDT') == 0:\n            ctx.broker.buy('binance:BTC/USDT:USDT', 1.0)\n",
            encoding="utf-8",
        )
        run_dir = rstore.run_dir("run_perp_end_trim")
        run_dir.mkdir(parents=True, exist_ok=True)
        run_rec = {
            "id": "run_perp_end_trim",
            "workspaceId": "ws-1",
            "runKind": "single",
            "freezeId": bar_fid,
            "resolvedUntil": "2026-04-10",
            "entry": "strategy.py",
            "metrics": {"totalReturn": 0.09, "trades": 1},
            "settings": {"data": {"symbols": [PERP_IID], "timeframe": "1d"}, "run": {"eventMode": "bars", "capital": 10_000.0}, "params": {}},
        }
        services = SimpleNamespace(
            root=tmp_path,
            source=src_dir,
            common=tmp_path / "common",
            run_store=rstore,
            freeze_store=store,
            entry=lambda r: (src_dir / r["entry"]).read_text(encoding="utf-8"),
        )
        res = asyncio.run(
            strategy_compute.analyze_strategy_run(
                "verify_on_ticks",
                {"verifyFreezeId": tick_fid, "tickKind": "trades", "end": "2026-04-08"},
                run_rec,
                services,
            )
        )
        assert res["data"]["computed"] is True
        assert res["data"]["ticksProcessed"] == 8
        assert res["data"]["verifiedRange"] == {"start": "2026-04-01", "end": "2026-04-08"}
    finally:
        records.close()
        store.close()


def test_verify_on_ticks_precheck_and_prepare_analysis_respect_end_override() -> None:
    perp = _crypto_perp_inst()
    captured_freeze: list[dict[str, Any]] = []
    ctx = _FakeMarketCtx(coverage_rows=[])

    class _SpyFreeze:
        async def freeze_ticks(self, **kwargs: Any) -> dict[str, Any]:
            captured_freeze.append(kwargs)
            return {"freezeId": "frz-verify-1"}

    class _FakeFreezeStore:
        def get(self, fid: str) -> dict[str, Any] | None:
            if fid == "frz-base":
                return {"meta": {"start": "2026-04-01", "end": "2026-04-10", "instruments": [perp]}}
            return None

        def add_ref(self, *args: Any, **kwargs: Any) -> None:
            return None

    services = SimpleNamespace(ctx=ctx, freeze=_SpyFreeze(), freeze_store=_FakeFreezeStore())
    run = {
        "id": "run-perp-1",
        "workspaceId": "ws-1",
        "freezeId": "frz-base",
        "resolvedUntil": "2026-04-10",
        "settings": {"data": {"symbols": [perp["instrumentId"]]}, "run": {}},
        "dataRequest": {"start": "2026-04-01", "end": "2026-04-10"},
    }

    # Precheck uses args["end"] override when estimating fetch
    asyncio.run(market_precheck.precheck_verify_on_ticks(
        run,
        {"tickKind": "trades", "end": "2026-04-08", "autoFillTicks": True},
        services,
        None,
    ))
    est_calls = [p for name, p in ctx.calls if name == "market.estimate_fetch"]
    assert est_calls and est_calls[-1]["end"] == "2026-04-08"

    # StrategyAdapter.prepare_analysis forwards args["end"] to freeze_ticks
    adapter = StrategyAdapter()
    prepared = asyncio.run(adapter.prepare_analysis(
        "verify_on_ticks",
        {"tickKind": "trades", "end": "2026-04-08", "autoFillTicks": True},
        run,
        services,
        None,
    ))
    assert prepared["verifyFreezeId"] == "frz-verify-1"
    assert captured_freeze and captured_freeze[-1]["end"] == "2026-04-08"
    assert captured_freeze[-1]["fill"] == "missing"
