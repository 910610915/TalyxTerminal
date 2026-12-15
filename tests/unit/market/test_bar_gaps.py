"""Self-contained unit tests for Task 1: MT5 live jump bars, generic Upstream.on_bar
calendar-aware gap mending, and MT5 lazy-sync partial history hole handling."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import numpy as np
import pytest

from modules.market.backend import bar_gaps, bars, calendars, common, live
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS
from modules.market.backend.sources.base import History, Source, coverage, row
from modules.market.backend.sources.mt5 import Mt5Source
from tests.fixtures.market.replay import ReplayEgress
from vocabulary.instruments import MarketInstrument, ohlcv_series

MINUTE = 60 * NS
HOUR = 60 * MINUTE


class _Clock:
    def __init__(self, value: int):
        self.value = value

    def __call__(self) -> int:
        return self.value


@pytest.fixture
def clock(monkeypatch):
    # Monday 2026-06-08 12:00 UTC
    clk = _Clock(int(datetime(2026, 6, 8, 12, 0, tzinfo=UTC).timestamp()) * NS)
    common.set_clock(clk)
    monkeypatch.setattr("talyx_sdk.network.request.getproxies_environment", lambda: {"no": "*"})
    yield clk
    common.set_clock(None)


def _bars_at(times_ns: list[int], step: int = MINUTE, base_px: float = 100.0) -> bars.Columns:
    arr = np.asarray(times_ns, dtype=np.int64)
    vals = np.full(len(arr), base_px, dtype=np.float64)
    return {
        "time": arr,
        "close_time": arr + step,
        "open": vals,
        "high": vals + 1.0,
        "low": vals - 1.0,
        "close": vals + 0.5,
        "volume": np.full(len(arr), 10.0, dtype=np.float64),
    }


# ── Source 1: MT5 live jump-bar detection & catch-up ────────────────────────


def test_mt5_live_jump_bars_emit_gap_and_catch_up_while_weekend_rollover_stays_clean(tmp_path, clock):
    """Skipping multiple bars during sleep/stall triggers gap + catch_up instead of silent drop;
    a normal Fri->Sun rollover where rates_last(count=2) still contains current_open emits no gap."""
    exe = tmp_path / "terminal64.exe"
    exe.write_bytes(b"MZ")

    # 1. Weekend rollover (Fri 21:59 -> Sun 22:00 UTC): current_open is in times[:-1] -> closed, no gap.
    fri_last = int(datetime(2026, 6, 5, 21, 59, tzinfo=UTC).timestamp()) * NS
    sun_first = int(datetime(2026, 6, 7, 22, 0, tzinfo=UTC).timestamp()) * NS
    assert bar_gaps.classify_mt5_poll(fri_last, np.asarray([fri_last, sun_first], dtype=np.int64)) == ("closed", 0)

    # 2. Multi-bar jump during live session: current_open=10:00, next poll returns [10:03, 10:04].
    t0 = int(datetime(2026, 6, 8, 10, 0, tzinfo=UTC).timestamp()) * NS
    clock.value = t0 + 10 * NS

    async def scenario():
        poll_idx = 0
        history_calls: list[tuple[int, int]] = []

        class _Worker:
            async def call(self, op: str, **params):
                nonlocal poll_idx
                if op == "connect":
                    return {
                        "pid": 1,
                        "terminal": {"maxbars": 100000, "connected": True},
                        "account": {"server": "Demo", "login": 1, "currency": "USD", "leverage": 100},
                    }
                if op == "rates_range":
                    s_sec, e_sec = int(params["start"]), int(params["end"])
                    history_calls.append((s_sec, e_sec))
                    rows = []
                    cur = (s_sec // 60) * 60
                    while cur < e_sec:
                        rows.append([cur, 1.1, 1.12, 1.09, 1.11, 20.0, 0.0, 1])
                        cur += 60
                    return {"rows": rows}
                if op == "rates_last":
                    poll_idx += 1
                    base_s = t0 // NS
                    if poll_idx == 1:
                        # Forming 10:00 bar (previous 09:59 closed)
                        return {
                            "connected": True,
                            "rows": [
                                [base_s - 60, 1.1, 1.12, 1.09, 1.11, 15.0, 0.0, 1],
                                [base_s, 1.11, 1.13, 1.10, 1.12, 5.0, 0.0, 1],
                            ],
                        }
                    # Simulate stall/sleep skipping 10:00, 10:01, 10:02 -> now at [10:03, 10:04]
                    clock.value = t0 + 4 * MINUTE + 10 * NS
                    return {
                        "connected": True,
                        "rows": [
                            [base_s + 180, 1.14, 1.16, 1.13, 1.15, 25.0, 0.0, 1],
                            [base_s + 240, 1.15, 1.17, 1.14, 1.16, 8.0, 0.0, 1],
                        ],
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
        calendars.register_calendar("mt5:Demo", timezone="UTC", day_start=None, verified=True)
        await market.start(load_catalogs=False)
        try:
            market.registry.entry("mt5").coverage = await mt5.describe("mt5")
            iid = market.identity.upsert_listings(
                "mt5:Demo",
                [{"code": "EURUSD", "name": "EURUSD", "assetClass": "fx", "calendarId": "mt5:Demo"}],
                source="mt5",
            )[0]
            rec = market.identity.record(iid)
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1m")
            plan = market.data.plan(rec, series, t0 - 5 * MINUTE)
            # Pre-seed stored bars up to 09:59 so window is already warm.
            seed_times = [t0 - k * MINUTE for k in range(5, 0, -1)]
            market.store.write(plan.key, _bars_at(seed_times), fetched=[(seed_times[0], t0)], source="mt5")

            reader = market.sessions.open({"instrument": rec, "series": series.to_dict(), "warmup": 20, "start": str(seed_times[0])})
            seen_closed: set[int] = set()
            seen_gap_status = False
            try:
                for _ in range(40):
                    item = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if item["type"] == "replace":
                        seen_closed.update(int(x) for x in item["page"]["columns"]["time"])
                    elif item["type"] == "append":
                        seen_closed.update(int(x) for x in item["columns"]["time"])
                    elif item["type"] == "status" and item["state"] == "recovering":
                        seen_gap_status = True
                    expected = {t0, t0 + MINUTE, t0 + 2 * MINUTE, t0 + 3 * MINUTE}
                    if expected <= seen_closed:
                        break
            finally:
                await reader.aclose()

            assert seen_gap_status
            assert {t0, t0 + MINUTE, t0 + 2 * MINUTE, t0 + 3 * MINUTE} <= seen_closed
            assert history_calls, "catch_up must fetch skipped bars from MT5 history"
        finally:
            await market.close()

    asyncio.run(scenario())


# ── Source 2: Generic Upstream.on_bar calendar-aware gap detection ──────────


def test_missed_live_span_respects_exchange_closures_and_detects_real_gaps():
    """Lunch breaks, overnights, weekends, and holidays must never be flagged as missing bars."""
    # XSHG lunch break: 11:29 CST (03:29 UTC) -> 13:00 CST (05:00 UTC) on 2026-06-08 (Monday)
    sh_am_last = int(datetime(2026, 6, 8, 3, 29, tzinfo=UTC).timestamp()) * NS
    sh_pm_first = int(datetime(2026, 6, 8, 5, 0, tzinfo=UTC).timestamp()) * NS
    assert bar_gaps.missed_live_span("XSHG", "1m", "regular", sh_am_last, sh_pm_first) is None

    # XSHG real intra-session jump: 09:35 CST -> 09:40 CST (01:35 -> 01:40 UTC)
    sh_t1 = int(datetime(2026, 6, 8, 1, 35, tzinfo=UTC).timestamp()) * NS
    sh_t2 = int(datetime(2026, 6, 8, 1, 40, tzinfo=UTC).timestamp()) * NS
    assert bar_gaps.missed_live_span("XSHG", "1m", "regular", sh_t1, sh_t2) == (sh_t1 + MINUTE, sh_t2)

    # XNYS weekend: Fri 2026-06-05 15:59 EDT (19:59 UTC) -> Mon 2026-06-08 09:30 EDT (13:30 UTC)
    us_fri = int(datetime(2026, 6, 5, 19, 59, tzinfo=UTC).timestamp()) * NS
    us_mon = int(datetime(2026, 6, 8, 13, 30, tzinfo=UTC).timestamp()) * NS
    assert bar_gaps.missed_live_span("XNYS", "1m", "regular", us_fri, us_mon) is None

    # XNYS Memorial Day holiday weekend (2026-05-22 Fri -> 2026-05-26 Tue)
    us_before_hol = int(datetime(2026, 5, 22, 19, 59, tzinfo=UTC).timestamp()) * NS
    us_after_hol = int(datetime(2026, 5, 26, 13, 30, tzinfo=UTC).timestamp()) * NS
    assert bar_gaps.missed_live_span("XNYS", "1m", "regular", us_before_hol, us_after_hol) is None

    # XNYS real intra-session jump: Mon 10:00 EDT (14:00 UTC) -> 10:04 EDT (14:04 UTC)
    us_g1 = int(datetime(2026, 6, 8, 14, 0, tzinfo=UTC).timestamp()) * NS
    us_g2 = int(datetime(2026, 6, 8, 14, 4, tzinfo=UTC).timestamp()) * NS
    assert bar_gaps.missed_live_span("XNYS", "1m", "regular", us_g1, us_g2) == (us_g1 + MINUTE, us_g2)

    # FX_24_5 weekend: Fri 16:59 EDT (20:59 UTC) -> Sun 17:00 EDT (21:00 UTC)
    fx_fri = int(datetime(2026, 6, 5, 20, 59, tzinfo=UTC).timestamp()) * NS
    fx_sun = int(datetime(2026, 6, 7, 21, 0, tzinfo=UTC).timestamp()) * NS
    assert bar_gaps.missed_live_span("FX_24_5", "1m", "regular", fx_fri, fx_sun) is None

    # 24_7 crypto jump: 10:00 -> 10:03
    c1 = int(datetime(2026, 6, 8, 10, 0, tzinfo=UTC).timestamp()) * NS
    assert bar_gaps.missed_live_span("24_7", "1m", "continuous", c1, c1 + MINUTE) is None
    assert bar_gaps.missed_live_span("24_7", "1m", "continuous", c1, c1 + 3 * MINUTE) == (c1 + MINUTE, c1 + 3 * MINUTE)


def test_upstream_on_bar_jump_hands_exact_missing_span_to_mender_and_replaces(tmp_path, monkeypatch, clock):
    """Generic Upstream.on_bar detects a skipped closed bar on a live stream, feeds the exact
    missing span into session.missed() / _mender, and pushes a replace with all bars intact."""
    monkeypatch.setattr(live, "BACKOFF", (0.01, 0.02))
    t0 = int(datetime(2026, 6, 8, 10, 0, tzinfo=UTC).timestamp()) * NS
    clock.value = t0 + 10 * NS

    class _JumpSource(Source):
        id = "jump"
        descriptor = {
            "name": "Jump", "sourceIds": ["jump"], "kinds": ["bars"],
            "assetClasses": ["crypto"], "credentials": "none", "paid": False,
            "supports": ["history", "live"],
        }

        def __init__(self, market):
            super().__init__(market)
            self.history_spans: list[tuple[int, int]] = []
            self.queue: asyncio.Queue[dict] = asyncio.Queue()

        async def describe(self, source_id):
            return coverage([
                row({"markets": ["J"]}, "bars", [("1m", "2024-01-01", 1000)], live="realtime", live_periods=["1m"]),
            ], concurrency=2, rpm=None)

        async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
            self.history_spans.append((start, end))
            times = list(range(start - start % MINUTE, end, MINUTE))
            return History(_bars_at(times))

        async def live(self, source_id, target, kind, timeframe, price_basis="last", depth=None):
            yield {"type": "subscribed", "mode": "live"}
            while True:
                ev = await self.queue.get()
                yield ev

    async def scenario():
        market = Market(None, tmp_path / "m", egress=ReplayEgress(), sources=[])
        src = _JumpSource(market)
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            rec = {
                "instrumentId": "vi2_" + "a" * 32, "identityVersion": 2, "venueId": "J",
                "symbol": "JBT", "displaySymbol": "JBT", "marketType": "spot",
                "assetClass": "crypto", "calendarId": "24_7", "adjustmentEligible": False,
            }
            rec = (await market.public.get({"records": [rec]}))["items"][0]["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1m")
            plan = market.data.plan(rec, series, t0 - 3 * MINUTE)
            seed = [t0 - 3 * MINUTE, t0 - 2 * MINUTE, t0 - MINUTE]
            market.store.write(plan.key, _bars_at(seed), fetched=[(seed[0], t0)], source="jump")

            reader = market.sessions.open({"instrument": rec, "series": series.to_dict(), "warmup": 20, "start": str(seed[0])})
            try:
                # Drain initial replace + live status
                while True:
                    ev = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if ev["type"] == "status" and ev["state"] == "live":
                        break

                # Emit bar at t0 (adjacent to t0 - 1m -> no gap!)
                clock.value = t0 + MINUTE + NS
                await src.queue.put({
                    "type": "bar", "closed": True,
                    "row": {"time": t0, "close_time": t0 + MINUTE, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 10.0},
                })
                ev_adj = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                assert ev_adj["type"] == "append" and ev_adj["columns"]["time"] == [str(t0)]
                assert not src.history_spans

                # Now jump directly to t0 + 4m (skipping t0+1m, t0+2m, t0+3m)!
                clock.value = t0 + 5 * MINUTE + NS
                await src.queue.put({
                    "type": "bar", "closed": True,
                    "row": {"time": t0 + 4 * MINUTE, "close_time": t0 + 5 * MINUTE, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 10.0},
                })
                replaced_times: list[int] = []
                for _ in range(15):
                    ev = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if ev["type"] == "replace":
                        replaced_times = [int(t) for t in ev["page"]["columns"]["time"]]
                        if {t0 + MINUTE, t0 + 2 * MINUTE, t0 + 3 * MINUTE, t0 + 4 * MINUTE} <= set(replaced_times):
                            break
                assert {t0 + MINUTE, t0 + 2 * MINUTE, t0 + 3 * MINUTE, t0 + 4 * MINUTE} <= set(replaced_times)
                assert (t0 + MINUTE, t0 + 4 * MINUTE) in src.history_spans
            finally:
                await reader.aclose()
        finally:
            await market.close()

    asyncio.run(scenario())


# ── Source 3: MT5 lazy-sync partial history holes & bounded retry cap ───────


def test_mt5_partial_history_does_not_mark_holes_have_and_caps_rechecks_to_none(tmp_path, clock):
    """MT5 partial returns mark only covered spans as 'have', recheck missing holes with short
    cooldown, heal when MT5 finishes syncing, and confirm 'none' after 2 failed rechecks."""
    exe = tmp_path / "terminal64.exe"
    exe.write_bytes(b"MZ")
    # Monday 2026-06-08 10:00..10:20 UTC
    t0 = int(datetime(2026, 6, 8, 10, 0, tzinfo=UTC).timestamp()) * NS
    t_end = t0 + 20 * MINUTE
    clock.value = t_end + 10 * MINUTE

    async def scenario():
        mode = {"phase": "partial"}  # "partial" -> "healed" -> "permanent_hole"
        calls: list[tuple[int, int]] = []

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
                    calls.append((s_sec, e_sec))
                    base_s = t0 // NS
                    if mode["phase"] == "partial":
                        # Return 10:00..10:04 and 10:10..10:19, leaving internal hole 10:05..10:09!
                        keep = [*range(0, 5), *range(10, 20)]
                    elif mode["phase"] == "healed":
                        keep = list(range(0, 20))
                    elif mode["phase"] == "permanent_hole":
                        # Always missing 10:12..10:15 (e.g. broker daily break / holiday)
                        keep = [*range(0, 12), *range(16, 20)]
                    else:
                        keep = []
                    rows = [
                        [base_s + m * 60, 1.1, 1.12, 1.09, 1.11, 10.0, 0.0, 1]
                        for m in keep
                        if s_sec <= base_s + m * 60 < e_sec
                    ]
                    return {"rows": rows}
                raise AssertionError(f"unexpected op {op}")

            async def close(self):
                pass

        market = Market(None, tmp_path / "m", egress=ReplayEgress())
        mt5: Mt5Source = market.registry.entry("mt5").source
        mt5.worker = _Worker()
        mt5.settings = {"terminalPath": str(exe), "timezoneRule": "utc"}
        mt5._state["server"] = "Demo"
        calendars.register_calendar("mt5:Demo", timezone="UTC", day_start=None, verified=True)
        await market.start(load_catalogs=False)
        try:
            market.registry.entry("mt5").coverage = await mt5.describe("mt5")
            iid = market.identity.upsert_listings(
                "mt5:Demo",
                [{"code": "EURUSD", "name": "EURUSD", "assetClass": "fx", "calendarId": "mt5:Demo"}],
                source="mt5",
            )[0]
            rec = market.identity.record(iid)
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1m")
            plan = market.data.plan(rec, series, t0)

            # 1. Initial lazy-sync partial reply: covered sides marked 'have', internal hole 10:05..10:10 unavailable (5s).
            await market.data.fill(plan, t0, t_end, limit=None)
            ptr = market.store.pointer(plan.key)
            assert ptr["rows"] == 15
            assert [s for s in ptr["spans"] if s[2] == "have"] == [[t0, t0 + 5 * MINUTE, "have"], [t0 + 10 * MINUTE, t_end, "have"]]
            assert len(ptr["unavailable"]) == 1
            ua, ub, u_retry, _u_prob = ptr["unavailable"][0]
            assert (ua, ub) == (t0 + 5 * MINUTE, t0 + 10 * MINUTE)
            assert u_retry == clock.value + bar_gaps.LAZY_SYNC_COOLDOWNS_NS[0]

            # Before cooldown expires, fill makes 0 requests.
            calls.clear()
            assert (await market.data.fill(plan, t0, t_end, limit=None)).state == "not_needed"
            assert not calls

            # 2. After 5s cooldown, MT5 finished syncing -> only [10:05, 10:10) is re-requested and healed!
            mode["phase"] = "healed"
            clock.value = u_retry + NS
            await market.data.fill(plan, t0, t_end, limit=None)
            assert calls == [((t0 + 5 * MINUTE) // NS, (t0 + 10 * MINUTE) // NS)]
            ptr = market.store.pointer(plan.key)
            assert ptr["rows"] == 20
            assert ptr["spans"] == [[t0, t_end, "have"]]
            assert ptr["unavailable"] == []

            # 3. Permanent hole (e.g. daily maintenance break / illiquid): strictly capped at 2 rechecks -> confirmed 'none'.
            iid2 = market.identity.upsert_listings(
                "mt5:Demo",
                [{"code": "XAUUSD", "name": "Gold", "assetClass": "precious_metal", "calendarId": "mt5:Demo"}],
                source="mt5",
            )[0]
            rec2 = market.identity.record(iid2)
            series2 = ohlcv_series(MarketInstrument.from_wire(rec2), "1m")
            plan2 = market.data.plan(rec2, series2, t0)
            mode["phase"] = "permanent_hole"
            calls.clear()

            # Initial observation -> attempt 1 (5s cooldown)
            await market.data.fill(plan2, t0, t_end, limit=None)
            ptr2 = market.store.pointer(plan2.key)
            assert len(ptr2["unavailable"]) == 1
            r1 = ptr2["unavailable"][0][2]

            # Recheck #1 -> attempt 2 (15s cooldown)
            clock.value = r1 + NS
            await market.data.fill(plan2, t0, t_end, limit=None)
            ptr2 = market.store.pointer(plan2.key)
            assert len(ptr2["unavailable"]) == 1
            r2 = ptr2["unavailable"][0][2]
            assert r2 == clock.value + bar_gaps.LAZY_SYNC_COOLDOWNS_NS[1]

            # Recheck #2 -> still empty -> permanently confirmed 'none', no more retries!
            clock.value = r2 + NS
            await market.data.fill(plan2, t0, t_end, limit=None)
            ptr2 = market.store.pointer(plan2.key)
            assert ptr2["unavailable"] == []
            assert [t0 + 12 * MINUTE, t0 + 16 * MINUTE, "none"] in ptr2["spans"]

            # Future fills make 0 requests even far in the future.
            calls.clear()
            clock.value += DAY_NS
            assert (await market.data.fill(plan2, t0, t_end, limit=None)).state == "not_needed"
            assert not calls

            # 4. Pure weekend window -> immediately confirmed 'none' with 0 retries.
            sat_start = int(datetime(2026, 6, 6, 10, 0, tzinfo=UTC).timestamp()) * NS
            sat_end = sat_start + 60 * MINUTE
            mode["phase"] = "empty"
            await market.data.fill(plan2, sat_start, sat_end, limit=None)
            ptr2 = market.store.pointer(plan2.key)
            assert ptr2["unavailable"] == []
            assert any(a <= sat_start and b >= sat_end and s == "none" for a, b, s in ptr2["spans"])
        finally:
            await market.close()

    asyncio.run(scenario())


def test_partial_gap_tracker_caps_overflow_as_none_without_infinite_ping_pong():
    """Illiquid symbols with > _MAX_TRACKED_SPANS_PER_SERIES disjoint holes must never lose
    attempt counters and oscillate forever; overflow promotes immediately to confirmed 'none'."""
    tracker = bar_gaps.PartialGapTracker()
    base = int(datetime(2026, 6, 8, 10, 0, tzinfo=UTC).timestamp()) * NS
    cap = bar_gaps._MAX_TRACKED_SPANS_PER_SERIES
    holes = [(base + i * 2 * MINUTE, base + (i * 2 + 1) * MINUTE) for i in range(cap + 120)]

    now = base + 30 * DAY_NS
    unavail1, none1 = tracker.classify("illiquid", holes, now, "mt5")
    assert len(unavail1) == cap
    assert len(none1) == 120
    # Re-observing the remaining 512 unavailable holes progresses cleanly to attempt 2, then all confirm none.
    remaining = [(a, b) for a, b, _r, _p in unavail1]
    now += bar_gaps.LAZY_SYNC_COOLDOWNS_NS[0] + NS
    unavail2, none2 = tracker.classify("illiquid", remaining, now, "mt5")
    assert len(unavail2) == cap and none2 == []

    now += bar_gaps.LAZY_SYNC_COOLDOWNS_NS[1] + NS
    unavail3, none3 = tracker.classify("illiquid", remaining, now, "mt5")
    assert unavail3 == []
    assert len(none3) == cap
    assert "illiquid" not in tracker._tracked

    # Misaligned interior timestamp with matching endpoints must still be detected on continuous calendars.
    t0 = base
    bad_times = np.asarray([t0, t0 + 30 * NS, t0 + 2 * MINUTE], dtype=np.int64)
    assert bar_gaps.find_missing_bar_spans("24_7", "1m", "continuous", t0, t0 + 3 * MINUTE, bad_times) != []
