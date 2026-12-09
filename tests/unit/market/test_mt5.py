"""Regression tests for v0.3.1 MT5 channel, fast first page, crypto calendar, timezone cache,
broker disconnect detection, PID caching, and batched quotes (build.md A.5-A.6)."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from modules.market.backend import calendars, common, data
from modules.market.backend.app import Market
from modules.market.backend.common import NS
from modules.market.backend.sources.base import Target
from modules.market.backend.sources.mt5 import (
    _TIMEFRAMES,
    Mt5Source,
    _PriorityGate,
    _WorkerClient,
)
from modules.market.backend.sources.mt5_worker import _WorkerState
from tests.fixtures.market.replay import ReplayEgress
from vocabulary.instruments import MarketInstrument, ohlcv_series

MINUTE = 60 * NS


class _Clock:
    def __init__(self, value: int):
        self.value = value

    def __call__(self) -> int:
        return self.value


@pytest.fixture
def clock(monkeypatch):
    clk = _Clock(int(datetime(2026, 6, 8, 12, 0, tzinfo=UTC).timestamp()) * NS)
    common.set_clock(clk)
    monkeypatch.setattr("talyx_sdk.network.request.getproxies_environment", lambda: {"no": "*"})
    yield clk
    common.set_clock(None)


def _make_fake_exe(tmp_path: Path) -> Path:
    exe = tmp_path / "terminal64.exe"
    exe.write_bytes(b"MZ")
    return exe


# ── A.5 (MT5 crypto weekend calendar) ──


def test_mt5_crypto_uses_24_7_calendar_and_streams_on_weekend(tmp_path, monkeypatch, clock):
    """A.5: MT5 assetClass=='crypto' symbols use 24_7 calendar, upgrade existing v0.3.0 rows,
    and stream weekend 1m/15m bars without filtering or flipping to market_closed."""
    # Saturday 2026-06-06 12:00 UTC (weekend!)
    sat_noon = int(datetime(2026, 6, 6, 12, 0, tzinfo=UTC).timestamp()) * NS
    clock.value = sat_noon

    async def scenario():
        exe = _make_fake_exe(tmp_path)

        class _Worker:
            async def call(self, op: str, **params):
                term = {"name": "MetaTrader 5", "maxbars": 100000, "connected": True}
                acct = {"server": "Exness-MT5", "login": 1, "currency": "USD", "leverage": 100}
                if op == "connect":
                    return {"pid": 1, "terminal": term, "account": acct}
                if op == "symbols":
                    return {
                        "pid": 1, "terminal": term, "account": acct,
                        "symbols": [
                            {"name": "BTCUSD.m", "path": "Crypto\\BTCUSD.m", "description": "Bitcoin", "digits": 2},
                            {"name": "EURUSD.m", "path": "Forex\\EURUSD.m", "description": "Euro", "digits": 5},
                        ],
                    }
                if op == "rates_range":
                    return {"rows": []}
                if op == "rates_last":
                    ts_s = sat_noon // NS
                    return {
                        "connected": True,
                        "rows": [[ts_s, 70000.0, 70100.0, 69900.0, 70050.0, 42.0, 0.0, 10]],
                    }
                raise AssertionError(f"unexpected op {op}")

            async def close(self):
                pass

        market = Market(None, tmp_path / "m", egress=ReplayEgress())
        mt5: Mt5Source = market.registry.entry("mt5").source
        mt5.worker = _Worker()
        mt5.poll_seconds = 0.01
        mt5.settings = {"terminalPath": str(exe), "timezoneRule": "utc"}
        await market.start(load_catalogs=False)
        try:
            # 1. Catalog assigns 24_7 to BTCUSD.m and mt5:Exness-MT5 to EURUSD.m.
            candidates, _ = await mt5.catalog("mt5", {}, "production", None)
            by_code = {c["code"]: c for c in candidates}
            assert by_code["BTCUSD.m"]["assetClass"] == "crypto"
            assert by_code["BTCUSD.m"]["calendarId"] == "24_7"
            assert by_code["EURUSD.m"]["assetClass"] == "fx"
            assert by_code["EURUSD.m"]["calendarId"] == "mt5:Exness-MT5"

            # 2. Existing v0.3.0 identity row with old mt5:Exness-MT5 calendar is repaired to 24_7 in place.
            old_ids = market.identity.upsert_listings(
                "mt5:Exness-MT5",
                [
                    {"code": "BTCUSD.m", "name": "Bitcoin", "assetClass": "crypto", "calendarId": "mt5:Exness-MT5"},
                    {"code": "EURUSD.m", "name": "Euro", "assetClass": "fx", "calendarId": "mt5:Exness-MT5"},
                ],
                source="mt5",
            )
            assert market.identity.record(old_ids[0])["calendarId"] == "mt5:Exness-MT5"
            repaired = market.identity.repair_mt5_crypto_calendars()
            assert repaired == 1
            assert market.identity.record(old_ids[0])["calendarId"] == "24_7"
            assert market.identity.record(old_ids[1])["calendarId"] == "mt5:Exness-MT5"

            # 3. Weekend 15m live session on BTCUSD.m stays "live" (never market_closed) and delivers weekend bar.
            btc = market.identity.record(old_ids[0])
            mt5._state["server"] = "Exness-MT5"
            market.registry.entry("mt5").coverage = await mt5.describe("mt5")
            series_15m = ohlcv_series(MarketInstrument.from_wire(btc), "15m").to_dict()
            reader = market.sessions.open({"instrument": btc, "series": series_15m, "start": str(sat_noon)})
            items = []
            try:
                for _ in range(10):
                    item = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    items.append(item)
                    if any(i["type"] == "status" and i["state"] == "live" for i in items) and any(
                        i["type"] == "update" for i in items
                    ):
                        break
            finally:
                await reader.aclose()
            states = [i["state"] for i in items if i["type"] == "status"]
            assert "market_closed" not in states
            assert states[-1] == "live"
            updates = [i["row"] for i in items if i["type"] == "update"]
            assert updates and float(updates[-1]["close"]) == pytest.approx(70050.0)
        finally:
            await market.close()

    asyncio.run(scenario())


# ── A.6a: Native multi-period live_periods ──


def test_mt5_native_multi_period_live_periods_no_1m_catchup(tmp_path, monkeypatch, clock):
    """A.6: mt5.py declares native multi-period live_periods; a 15m session subscribes directly to 15m."""

    async def scenario():
        exe = _make_fake_exe(tmp_path)
        calls: list[tuple[str, str | None]] = []

        class _Worker:
            async def call(self, op: str, **params):
                calls.append((op, params.get("timeframe")))
                if op == "connect":
                    return {
                        "pid": 1,
                        "terminal": {"maxbars": 100000, "connected": True},
                        "account": {"server": "Demo", "login": 1, "currency": "USD", "leverage": 100},
                    }
                if op == "rates_range":
                    return {"rows": []}
                if op == "rates_last":
                    ts_s = (clock.value // NS) // 900 * 900
                    return {"connected": True, "rows": [[ts_s, 1.1, 1.12, 1.09, 1.11, 50.0, 0.0, 2]]}
                raise AssertionError(f"unexpected op {op}")

            async def close(self):
                pass

        market = Market(None, tmp_path / "m", egress=ReplayEgress())
        mt5: Mt5Source = market.registry.entry("mt5").source
        mt5.worker = _Worker()
        mt5.poll_seconds = 0.01
        mt5.settings = {"terminalPath": str(exe), "timezoneRule": "utc"}
        mt5._state["server"] = "Demo"
        calendars.register_calendar("mt5:Demo", timezone="UTC", day_start=None, verified=True)
        await market.start(load_catalogs=False)
        try:
            cov = await mt5.describe("mt5")
            bar_row = next(r for r in cov["rows"] if r["kind"] == "bars")
            assert bar_row["livePeriods"] == list(_TIMEFRAMES)
            for tf in ("1m", "5m", "15m", "30m", "1h", "4h", "1d"):
                assert tf in bar_row["livePeriods"]
            market.registry.entry("mt5").coverage = cov

            iid = market.identity.upsert_listings(
                "mt5:Demo",
                [{"code": "EURUSD", "name": "EURUSD", "assetClass": "fx", "calendarId": "mt5:Demo"}],
                source="mt5",
            )[0]
            rec = market.identity.record(iid)
            s15 = ohlcv_series(MarketInstrument.from_wire(rec), "15m").to_dict()
            session = await market.sessions._session({"instrument": rec, "series": s15, "warmup": 50})
            consumer = session.add()
            try:
                assert session.same_base()
                assert session.upstream is not None and session.upstream.plan.base == "15m"
                for _ in range(100):
                    if any(op == "rates_last" for op, _tf in calls):
                        break
                    await asyncio.sleep(0.01)
                assert ("rates_last", "15m") in calls
                assert all(tf != "1m" for _op, tf in calls)
            finally:
                session.remove(consumer)
        finally:
            await market.close()

    asyncio.run(scenario())


# ── A.6b: Fast first-page fill_newest cap ──


def test_mt5_fill_newest_caps_first_page_instead_of_fetching_10000_bars(tmp_path, monkeypatch, clock):
    """A.6: fill_newest() caps the first screen to <= FIRST_PAGE_MAX_ROWS (1,000 bars), not all 10,000 bars."""

    async def scenario():
        exe = _make_fake_exe(tmp_path)
        requested_spans: list[tuple[int, int]] = []

        class _Worker:
            async def call(self, op: str, **params):
                if op == "connect":
                    return {
                        "pid": 1,
                        "terminal": {"maxbars": 100000, "connected": True},
                        "account": {"server": "Demo", "login": 1, "currency": "USD", "leverage": 100},
                    }
                if op == "rates_range":
                    s_sec, e_sec = int(params["start"]), int(params["end"])
                    requested_spans.append((s_sec, e_sec))
                    # Generate synthetic 1m bars for the requested slice.
                    rows = []
                    t = (s_sec // 60) * 60
                    while t < e_sec:
                        rows.append([t, 70000.0, 70010.0, 69990.0, 70005.0, 10.0, 0.0, 1])
                        t += 60
                    return {"rows": rows}
                raise AssertionError(f"unexpected op {op}")

            async def close(self):
                pass

        market = Market(None, tmp_path / "m", egress=ReplayEgress())
        mt5: Mt5Source = market.registry.entry("mt5").source
        mt5.worker = _Worker()
        mt5.settings = {"terminalPath": str(exe), "timezoneRule": "utc"}
        mt5._state["server"] = "Demo"
        await market.start(load_catalogs=False)
        try:
            market.registry.entry("mt5").coverage = await mt5.describe("mt5")
            iid = market.identity.upsert_listings(
                "mt5:Demo",
                [{"code": "BTCUSD", "name": "Bitcoin", "assetClass": "crypto", "calendarId": "24_7"}],
                source="mt5",
            )[0]
            rec = market.identity.record(iid)
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1m")
            now = clock.value
            start = now - 10_000 * MINUTE
            end = now
            plan = market.data.plan(rec, series, start)

            result = await market.data.fill_newest(plan, start, end, "production")
            assert result.state == "done"
            assert requested_spans
            total_bars_requested = sum((b - a) // 60 for a, b in requested_spans)
            assert total_bars_requested <= data.FIRST_PAGE_MAX_ROWS + 5
            assert total_bars_requested < 2_000  # strictly bounded well below 10,000!
            # And the remainder is still marked "filling" so WindowFill._fill() backfills the rest in background.
            held_state, _ = market.data.held(plan, start, end)
            assert held_state.state == "filling"
        finally:
            await market.close()

    asyncio.run(scenario())


# ── A.6c: Long rates_range chunking + _WorkerClient live priority ──


@pytest.mark.slow
def test_mt5_live_rates_last_preempts_queued_chunked_history(tmp_path, monkeypatch, clock):
    """A.6: Long rates_range requests chunk into <= 1,000 bars and _WorkerClient lets rates_last preempt."""
    script = tmp_path / "priority_worker.py"
    script.write_text(
        """
import json, sys, time
for line in sys.stdin:
    req = json.loads(line)
    op = req.get("op")
    if op == "shutdown":
        sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "result": {"ok": True}}) + "\\n")
        sys.stdout.flush()
        break
    if op == "rates_range":
        time.sleep(0.05)
        sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "result": {"rows": []}}) + "\\n")
    elif op == "rates_last":
        sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "result": {"rows": [], "connected": True}}) + "\\n")
    else:
        sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "result": {}}) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )

    class _ScriptedClient(_WorkerClient):
        async def _ensure_proc(self):
            if self._proc is not None and self._proc.returncode is None:
                return self._proc
            await self._reset_proc()
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-u", str(script),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._proc = proc
            self._stderr_task = asyncio.create_task(self._drain_stderr(proc))
            return proc

    async def scenario():
        # 1. Verify _WorkerClient priority gate lets rates_last jump ahead of queued rates_range calls.
        client = _ScriptedClient(default_timeout=5.0)
        order: list[str] = []
        try:
            async def run_op(label: str, op: str):
                await client.call(op)
                order.append(label)

            # Start hist-1 (currently executing in worker), then queue hist-2, hist-3, hist-4, then queue live-1!
            t_h1 = asyncio.create_task(run_op("hist-1", "rates_range"))
            await asyncio.sleep(0.01)
            t_h2 = asyncio.create_task(run_op("hist-2", "rates_range"))
            t_h3 = asyncio.create_task(run_op("hist-3", "rates_range"))
            t_h4 = asyncio.create_task(run_op("hist-4", "rates_range"))
            await asyncio.sleep(0.005)
            t_live = asyncio.create_task(run_op("live-1", "rates_last"))
            await asyncio.gather(t_h1, t_h2, t_h3, t_h4, t_live)

            assert order[0] == "hist-1"
            assert order[1] == "live-1", f"Expected live-1 to preempt hist-2..4, got {order}"
        finally:
            await client.close()

        # 2. Verify Mt5Source.history() chunks a 2,000-bar request into <= 1,000-bar rates_range IPC calls.
        exe = _make_fake_exe(tmp_path)
        chunk_sizes: list[int] = []

        class _ChunkSpyWorker:
            async def call(self, op: str, **params):
                if op == "connect":
                    return {
                        "pid": 1,
                        "terminal": {"maxbars": 100000, "connected": True},
                        "account": {"server": "Demo", "login": 1, "currency": "USD", "leverage": 100},
                    }
                if op == "rates_range":
                    chunk_sizes.append((int(params["end"]) - int(params["start"])) // 60)
                    return {"rows": []}
                raise AssertionError(f"unexpected op {op}")

            async def close(self):
                pass

        market = Market(None, tmp_path / "m2", egress=ReplayEgress())
        mt5: Mt5Source = market.registry.entry("mt5").source
        mt5.worker = _ChunkSpyWorker()
        mt5.settings = {"terminalPath": str(exe), "timezoneRule": "utc"}
        try:
            target = Target(
                instrument={"instrumentId": "vi2_1", "symbol": "BTCUSD", "nativeId": "BTCUSD",
                            "assetClass": "crypto", "calendarId": "24_7"},
                codes=[],
            )
            now = clock.value
            await mt5.history("mt5", target, "bars", "1m", "last", now - 2000 * MINUTE, now)
            assert len(chunk_sizes) == 2
            assert all(sz <= 1000 for sz in chunk_sizes)
        finally:
            await market.close()

        # 3. Verify _PriorityGate cancellation safety (cancelling a waiter right when woken never deadlocks).
        gate = _PriorityGate()
        await gate.acquire(high=False)
        waiter = asyncio.create_task(gate.acquire(high=True))
        await asyncio.sleep(0)
        gate.release()
        waiter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiter
        # Gate must be cleanly acquirable afterwards.
        await asyncio.wait_for(gate.acquire(high=False), timeout=1.0)
        gate.release()

    asyncio.run(scenario())


# ── A.6d: _ensure_timezone() negative caching ──


def test_mt5_ensure_timezone_caches_failed_inference_per_session(tmp_path, monkeypatch, clock):
    """A.6: When infer_server_timezone returns None, repeat history/quotes/live calls must not re-fetch 365d H1."""

    async def scenario():
        exe = _make_fake_exe(tmp_path)
        h1_calls = 0

        class _Worker:
            async def call(self, op: str, **params):
                nonlocal h1_calls
                if op == "connect":
                    return {
                        "pid": 1,
                        "terminal": {"maxbars": 100000, "connected": True},
                        "account": {"server": "AmbiguousBroker", "login": 1, "currency": "USD", "leverage": 100},
                    }
                if op == "rates_range":
                    if params.get("timeframe") == "1h":
                        h1_calls += 1
                        # Only 2 H1 rows -> infer_server_timezone returns rule=None.
                        t = clock.value // NS
                        return {"rows": [[t - 7200, 1.1, 1.1, 1.1, 1.1, 10.0, 0.0, 1]]}
                    return {"rows": []}
                if op == "ticks_last":
                    return {"connected": True, "ticks": {}}
                raise AssertionError(f"unexpected op {op}")

            async def close(self):
                pass

        market = Market(None, tmp_path / "m", egress=ReplayEgress())
        mt5: Mt5Source = market.registry.entry("mt5").source
        mt5.worker = _Worker()
        mt5.settings = {"terminalPath": str(exe), "timezoneRule": "auto"}
        try:
            target = Target(
                instrument={"instrumentId": "vi2_fx", "symbol": "EURUSD", "nativeId": "EURUSD",
                            "assetClass": "fx", "calendarId": "mt5:AmbiguousBroker"},
                codes=[],
            )
            now = clock.value
            # First call attempts inference (1 H1 call -> fails with rule=None -> negative cached).
            await mt5.history("mt5", target, "bars", "1m", "last", now - 60 * MINUTE, now)
            assert h1_calls == 1

            # Repeated history and quotes calls must NOT re-fetch 365d H1!
            await mt5.history("mt5", target, "bars", "1m", "last", now - 120 * MINUTE, now - 60 * MINUTE)
            await mt5.quotes("mt5", [target], "rolling_24h")
            await mt5.quotes("mt5", [target], "rolling_24h")
            assert h1_calls == 1

            # Changing config (e.g. terminalPath) or probing clears the negative cache.
            await mt5.configure("mt5", {"terminalPath": str(exe)})
            await mt5._ensure_timezone(str(exe), "AmbiguousBroker")
            assert h1_calls == 2
        finally:
            await market.close()

    asyncio.run(scenario())


# ── A.6e: terminal_info().connected == False broker disconnect detection ──


def test_mt5_broker_disconnect_surfaces_gap_instead_of_live(tmp_path, monkeypatch, clock):
    """A.6: terminal_info().connected == False must NOT report live; must emit gap and recover when reconnected."""

    async def scenario():
        exe = _make_fake_exe(tmp_path)
        broker_connected = False
        poll_count = 0

        class _Worker:
            async def call(self, op: str, **params):
                nonlocal poll_count, broker_connected
                if op == "connect":
                    return {
                        "pid": 1,
                        "terminal": {"maxbars": 100000, "connected": broker_connected},
                        "account": {"server": "Demo", "login": 1, "currency": "USD", "leverage": 100},
                    }
                if op == "rates_last":
                    poll_count += 1
                    ts_s = clock.value // NS
                    if poll_count == 1:
                        return {"connected": False, "rows": []}
                    if poll_count == 2:
                        broker_connected = True
                        return {"connected": True, "rows": [[ts_s, 1.1, 1.11, 1.09, 1.105, 10.0, 0.0, 1]]}
                    if poll_count == 3:
                        return {"connected": False, "rows": [[ts_s, 1.1, 1.11, 1.09, 1.105, 10.0, 0.0, 1]]}
                    return {"connected": True, "rows": [[ts_s, 1.1, 1.12, 1.09, 1.115, 12.0, 0.0, 1]]}
                raise AssertionError(f"unexpected op {op}")

            async def close(self):
                pass

        market = Market(None, tmp_path / "m", egress=ReplayEgress())
        mt5: Mt5Source = market.registry.entry("mt5").source
        mt5.worker = _Worker()
        mt5.poll_seconds = 0.005
        mt5.settings = {"terminalPath": str(exe), "timezoneRule": "utc"}
        try:
            target = Target(
                instrument={"instrumentId": "vi2_fx", "symbol": "EURUSD", "nativeId": "EURUSD",
                            "assetClass": "fx", "calendarId": "24_7"},
                codes=[],
            )
            gen = mt5.live("mt5", target, "bars", "1m", "last")
            try:
                # 1. Starts disconnected -> first event is gap (NOT subscribed)!
                ev1 = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
                assert ev1["type"] == "gap"
                assert ev1["problem"]["code"] == "source_unavailable"
                assert "MetaTrader 5" in ev1["problem"]["message"]

                # 2. Reconnects -> subscribed then bar!
                ev2 = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
                ev3 = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
                assert ev2["type"] == "subscribed"
                assert ev3["type"] == "bar"

                # 3. Disconnects mid-stream -> gap again (does NOT emit stale bar)!
                ev4 = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
                assert ev4["type"] == "gap"
                assert ev4["problem"]["code"] == "source_unavailable"

                # 4. Reconnects again -> subscribed then fresh bar!
                ev5 = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
                ev6 = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
                assert ev5["type"] == "subscribed"
                assert ev6["type"] == "bar"
            finally:
                await gen.aclose()
        finally:
            await market.close()

    asyncio.run(scenario())


# ── A.6f: Batched MT5 live quotes, worker PID caching, and no redundant _connect() in history() ──


def test_mt5_batched_live_quotes_no_redundant_connect_and_worker_pid_cache(tmp_path, monkeypatch, clock):
    """A.6: Multiple MT5 watchlist symbols batch into a single ticks_last RPC; history() skips redundant
    connect RPCs; _WorkerState caches PID checks within TTL and includes connected status."""

    async def scenario():
        exe = _make_fake_exe(tmp_path)
        connect_calls = 0
        ticks_last_batches: list[list[str]] = []
        tick_seq = 0

        class _Worker:
            async def call(self, op: str, **params):
                nonlocal connect_calls, tick_seq
                if op == "connect":
                    connect_calls += 1
                    return {
                        "pid": 1,
                        "terminal": {"maxbars": 100000, "connected": True},
                        "account": {"server": "Demo", "login": 1, "currency": "USD", "leverage": 100},
                    }
                if op == "rates_range":
                    return {"rows": []}
                if op == "ticks_last":
                    syms = list(params["symbols"])
                    ticks_last_batches.append(syms)
                    tick_seq += 1
                    base_msc = (clock.value // NS) * 1000 + tick_seq
                    return {
                        "connected": True,
                        "ticks": {
                            sym: {"time_msc": base_msc, "bid": 100.0 + tick_seq, "ask": 100.5 + tick_seq, "last": 0.0}
                            for sym in syms
                        },
                    }
                raise AssertionError(f"unexpected op {op}")

            async def close(self):
                pass

        market = Market(None, tmp_path / "m", egress=ReplayEgress())
        mt5: Mt5Source = market.registry.entry("mt5").source
        mt5.worker = _Worker()
        mt5.poll_seconds = 0.01
        mt5.settings = {"terminalPath": str(exe), "timezoneRule": "utc"}
        mt5._state["server"] = "Demo"
        await market.start(load_catalogs=False)
        try:
            market.registry.entry("mt5").coverage = await mt5.describe("mt5")
            symbols = ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "BTCUSD"]
            ids = market.identity.upsert_listings(
                "mt5:Demo",
                [{"code": s, "name": s, "assetClass": "crypto" if s == "BTCUSD" else "fx",
                  "calendarId": "24_7" if s == "BTCUSD" else "mt5:Demo"} for s in symbols],
                source="mt5",
            )
            recs = [market.identity.record(i) for i in ids]

            # 1. Open a 5-symbol MT5 watchlist stream -> ticks_last must batch all 5 symbols together!
            q_stream = market.quotes.open({"instruments": recs})
            try:
                first = await asyncio.wait_for(q_stream.__anext__(), timeout=2.0)
                assert len(first["items"]) == 5
                # Wait for at least one live batched poll from _Mt5QuotePoller.
                for _ in range(100):
                    if len(ticks_last_batches) >= 2 and any(len(b) == 5 for b in ticks_last_batches[1:]):
                        break
                    await asyncio.sleep(0.01)
                live_batches = ticks_last_batches[1:]  # index 0 is the initial quotes.current snapshot
                assert live_batches and any(sorted(b) == sorted(symbols) for b in live_batches), (
                    f"Expected batched 5-symbol live ticks_last, got {live_batches}"
                )
            finally:
                await q_stream.aclose()

            # 2. Repeated history() calls must NOT issue redundant connect RPCs!
            before_connects = connect_calls
            target = Target(instrument=recs[0], codes=[])
            now = clock.value
            for i in range(4):
                await mt5.history("mt5", target, "bars", "1m", "last", now - (i + 1) * 60 * MINUTE, now - i * 60 * MINUTE)
            assert connect_calls == before_connects  # 0 extra connect RPCs while already connected!
        finally:
            await market.close()

    asyncio.run(scenario())

    # 3. _WorkerState PID check caching & connected flag in rates_last / ticks_last.
    exe = _make_fake_exe(tmp_path)
    scans = [0]

    def fake_find_pid(_path):
        scans[0] += 1
        return 4321

    monkeypatch.setattr("modules.market.backend.sources.mt5_worker.find_running_terminal_pid", fake_find_pid)
    term_state = {"connected": True, "alive": True}

    class _FakeMt5:
        TIMEFRAME_M1 = 1
        TIMEFRAME_M2 = 2
        TIMEFRAME_M3 = 3
        TIMEFRAME_M5 = 5
        TIMEFRAME_M15 = 15
        TIMEFRAME_M30 = 30
        TIMEFRAME_H1 = 60
        TIMEFRAME_H2 = 120
        TIMEFRAME_H4 = 240
        TIMEFRAME_H6 = 360
        TIMEFRAME_H8 = 480
        TIMEFRAME_H12 = 720
        TIMEFRAME_D1 = 1440
        COPY_TICKS_TRADE = 4

        def __init__(self):
            self.select_calls = 0

        def initialize(self, path, portable=False):
            return True

        def shutdown(self):
            pass

        def terminal_info(self):
            if not term_state["alive"]:
                return None
            return SimpleNamespace(company="MQ", name="MT5", build=1, maxbars=100000,
                                   connected=term_state["connected"], trade_allowed=True)

        def account_info(self):
            if not term_state["alive"]:
                return None
            return SimpleNamespace(server="Demo", login=1, currency="USD", leverage=100, company="MQ", trade_mode=0)

        def symbol_select(self, sym, enable):
            self.select_calls += 1
            return True

        def symbol_info_tick(self, sym):
            return SimpleNamespace(time_msc=1700000000000, bid=1.1, ask=1.11, last=0.0, volume=1.0, flags=2)

        def copy_rates_from_pos(self, sym, tf, pos, count):
            return []

    ws = _WorkerState()
    fake_mt5 = _FakeMt5()
    ws.mt5 = fake_mt5
    for _ in range(10):
        res = ws.ticks_last(str(exe), ["EURUSD", "GBPUSD"])
        assert res["connected"] is True
    assert scans[0] == 1  # CreateToolhelp32Snapshot called ONCE, cached for TTL!
    assert fake_mt5.select_calls == 2  # symbol_select called once per symbol, not 20 times!

    term_state["connected"] = False
    res_disc = ws.rates_last(str(exe), "EURUSD", "1m", 2)
    assert res_disc["connected"] is False
