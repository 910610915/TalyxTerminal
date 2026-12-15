"""Self-contained unit tests for aggregated timeframe live catch-up, mid-period 1m drop healing,
and suppressing pointless _replace broadcasts on 0-row backfills."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import numpy as np
import pytest

from modules.market.backend import bars, common, live
from modules.market.backend.app import Market
from modules.market.backend.common import NS
from modules.market.backend.sources.base import History, Source, coverage, row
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
    clk = _Clock(int(datetime(2026, 6, 8, 10, 0, tzinfo=UTC).timestamp()) * NS)
    common.set_clock(clk)
    monkeypatch.setattr("talyx_sdk.network.request.getproxies_environment", lambda: {"no": "*"})
    yield clk
    common.set_clock(None)


def _bars_at(times_ns: list[int], step: int = MINUTE, base_px: float = 100.0, volume: float = 10.0) -> bars.Columns:
    arr = np.asarray(times_ns, dtype=np.int64)
    vals = np.full(len(arr), base_px, dtype=np.float64)
    return {
        "time": arr,
        "close_time": arr + step,
        "open": vals,
        "high": vals + 1.0,
        "low": vals - 1.0,
        "close": vals + 0.5,
        "volume": np.full(len(arr), volume, dtype=np.float64),
    }


def _make_instrument(venue: str = "AG", symbol: str = "AGBTC", hex_char: str = "a") -> dict:
    return {
        "instrumentId": "vi2_" + hex_char * 32,
        "identityVersion": 2,
        "venueId": venue,
        "symbol": symbol,
        "displaySymbol": symbol,
        "marketType": "spot",
        "assetClass": "crypto",
        "calendarId": "24_7",
        "adjustmentEligible": False,
    }


def test_same_base_aggregated_disconnect_heals_entire_gap(tmp_path, clock):
    """Aggregated timeframes sharing the live base (same_base() == True, e.g. 3m from 1m) must
    return the end of their last closed bar from need_from() so reconnect catch_up fills the
    entire disconnect gap instead of leaving a permanent hole."""
    t0 = int(datetime(2026, 6, 8, 10, 0, tzinfo=UTC).timestamp()) * NS
    clock.value = t0 + 3 * MINUTE + 5 * NS

    class _Base1mOnlySource(Source):
        id = "agg1m"
        descriptor = {
            "name": "Agg1m", "sourceIds": ["agg1m"], "kinds": ["bars"],
            "assetClasses": ["crypto"], "credentials": "none", "paid": False,
            "supports": ["history", "live"],
        }

        def __init__(self, market):
            super().__init__(market)
            self.history_calls: list[tuple[str, int, int]] = []
            self.queue: asyncio.Queue[dict] = asyncio.Queue()

        async def describe(self, source_id):
            return coverage([
                row({"markets": ["A1"]}, "bars", [("1m", "2024-01-01", 1000)], live="realtime", live_periods=["1m"]),
            ], concurrency=2, rpm=None)

        async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
            self.history_calls.append((timeframe, start, end))
            first = start - start % MINUTE
            if first < start:
                first += MINUTE
            times = list(range(first, end, MINUTE))
            return History(_bars_at(times, step=MINUTE))

        async def live(self, source_id, target, kind, timeframe, price_basis="last", depth=None):
            yield {"type": "subscribed", "mode": "live"}
            while True:
                yield await self.queue.get()

    async def scenario():
        market = Market(None, tmp_path / "m", egress=ReplayEgress(), sources=[])
        src = _Base1mOnlySource(market)
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            rec = (await market.public.get({"records": [_make_instrument("A1", "A1BTC")]}))["items"][0]["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(rec), "3m")
            plan = market.data.plan(rec, series, t0 - 3 * MINUTE)
            # Seed [09:57..10:03) so 09:57 and 10:00 closed 3m bars are already warm.
            seed = [t0 - 3 * MINUTE + i * MINUTE for i in range(6)]
            market.store.write(plan.key, _bars_at(seed), fetched=[(seed[0], t0 + 3 * MINUTE)], source="agg1m")

            reader = market.sessions.open({"instrument": rec, "series": series.to_dict(), "warmup": 30, "start": str(seed[0])})
            try:
                seen_closed: set[int] = set()
                while True:
                    ev = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if ev["type"] == "replace":
                        seen_closed.update(int(x) for x in ev["page"]["columns"]["time"])
                    elif ev["type"] == "status" and ev["state"] == "live":
                        break
                assert {t0 - 3 * MINUTE, t0} <= seen_closed

                session = market.sessions.sessions[(series.seriesId, "production")]
                assert session.same_base() and not session.same_timeframe()
                assert session.need_from() == t0 + 3 * MINUTE

                # Simulate a 32-minute disconnect (10:03 -> 10:35) then reconnect.
                src.history_calls.clear()
                await src.queue.put({"type": "gap"})
                clock.value = t0 + 35 * MINUTE + 5 * NS
                await src.queue.put({"type": "subscribed", "mode": "live"})

                expected_3m = {t0 + k * 3 * MINUTE for k in range(1, 11)}  # 10:03 .. 10:30
                seen_forming_time: int | None = None
                for _ in range(30):
                    ev = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if ev["type"] == "append":
                        seen_closed.update(int(x) for x in ev["columns"]["time"])
                    elif ev["type"] == "replace":
                        seen_closed.update(int(x) for x in ev["page"]["columns"]["time"])
                        if ev["page"].get("forming"):
                            seen_forming_time = int(ev["page"]["forming"]["time"])
                    elif ev["type"] == "update":
                        seen_forming_time = int(ev["row"]["time"])
                    if expected_3m <= seen_closed and seen_forming_time == t0 + 33 * MINUTE:
                        break

                assert expected_3m <= seen_closed, f"Missing 3m bars after reconnect: {expected_3m - seen_closed}"
                assert seen_forming_time == t0 + 33 * MINUTE
                assert any(tf == "1m" and s <= t0 + 3 * MINUTE and e >= t0 + 35 * MINUTE for tf, s, e in src.history_calls)
            finally:
                await reader.aclose()
        finally:
            await market.close()

    asyncio.run(scenario())


def test_higher_timeframe_mid_period_1m_drop_mends_upstream_and_recomputes_forming(tmp_path, monkeypatch, clock):
    """When a coarser timeframe (e.g. 1h stored on 1h, live stream on 1m -> same_base() == False)
    misses a mid-period 1m bar, _mend() must fill upstream.plan (1m), reload period_rows, and
    recompute the forming 1h bar accurately without spinning on the unclosed 1h plan."""
    monkeypatch.setattr(live, "BACKOFF", (0.01, 0.02))
    t0 = int(datetime(2026, 6, 8, 10, 0, tzinfo=UTC).timestamp()) * NS
    clock.value = t0 + 10 * NS
    spike_time = t0 + MINUTE  # 10:01 dropped mid-period with distinct high=150 and volume=500

    class _MultiTfSource(Source):
        id = "multi"
        descriptor = {
            "name": "Multi", "sourceIds": ["multi"], "kinds": ["bars"],
            "assetClasses": ["crypto"], "credentials": "none", "paid": False,
            "supports": ["history", "live"],
        }

        def __init__(self, market):
            super().__init__(market)
            self.history_calls: list[tuple[str, int, int]] = []
            self.queue: asyncio.Queue[dict] = asyncio.Queue()

        async def describe(self, source_id):
            return coverage([
                row(
                    {"markets": ["M1"]},
                    "bars",
                    [("1m", "2024-01-01", 1000), ("1h", "2024-01-01", 1000)],
                    live="realtime",
                    live_periods=["1m"],
                ),
            ], concurrency=2, rpm=None)

        async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
            self.history_calls.append((timeframe, start, end))
            step = MINUTE if timeframe == "1m" else HOUR
            first = start - start % step
            if first < start:
                first += step
            times = list(range(first, end, step))
            if not times:
                return History(bars.empty())
            cols = _bars_at(times, step=step, base_px=100.0, volume=10.0)
            if timeframe == "1m":
                for idx, ts in enumerate(times):
                    if ts == spike_time:
                        cols["high"][idx] = 150.0
                        cols["low"][idx] = 80.0
                        cols["volume"][idx] = 500.0
            return History(cols)

        async def live(self, source_id, target, kind, timeframe, price_basis="last", depth=None):
            yield {"type": "subscribed", "mode": "live"}
            while True:
                yield await self.queue.get()

    async def scenario():
        market = Market(None, tmp_path / "m", egress=ReplayEgress(), sources=[])
        src = _MultiTfSource(market)
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            rec = (await market.public.get({"records": [_make_instrument("M1", "M1BTC", "b")]}))["items"][0]["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1h")
            plan = market.data.plan(rec, series, t0 - 2 * HOUR)
            seed_1h = [t0 - 2 * HOUR, t0 - HOUR]
            market.store.write(plan.key, _bars_at(seed_1h, step=HOUR), fetched=[(seed_1h[0], t0)], source="multi")

            reader = market.sessions.open({"instrument": rec, "series": series.to_dict(), "warmup": 20, "start": str(seed_1h[0])})
            try:
                while True:
                    ev = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if ev["type"] == "status" and ev["state"] == "live":
                        break

                session = market.sessions.sessions[(series.seriesId, "production")]
                assert not session.same_base() and not session.same_timeframe()
                src.history_calls.clear()

                # Emit 10:00 closed 1m bar.
                clock.value = t0 + MINUTE + 5 * NS
                await src.queue.put({
                    "type": "bar", "closed": True,
                    "row": {"time": t0, "close_time": t0 + MINUTE, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 10.0},
                })
                ev1 = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                assert ev1["type"] == "update" and float(ev1["row"]["high"]) == 101.0

                # Drop 10:01! Emit 10:02 closed + 10:03 forming tick (high=103, vol=5).
                clock.value = t0 + 3 * MINUTE + 5 * NS
                await src.queue.put({
                    "type": "bar", "closed": True,
                    "row": {"time": t0 + 2 * MINUTE, "close_time": t0 + 3 * MINUTE, "open": 100.5, "high": 102.0, "low": 99.5, "close": 101.0, "volume": 10.0},
                })
                await src.queue.put({
                    "type": "bar", "closed": False,
                    "row": {"time": t0 + 3 * MINUTE, "close_time": t0 + 4 * MINUTE, "open": 101.0, "high": 103.0, "low": 100.5, "close": 102.5, "volume": 5.0},
                })

                # Wait for _mend() to fetch 1m (10:01, 10:02), reload period_rows, and emit healed forming bar.
                healed_row = None
                for _ in range(20):
                    ev = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if ev["type"] == "update" and float(ev["row"]["high"]) == 150.0:
                        healed_row = ev["row"]
                        break

                assert healed_row is not None, "Forming 1h bar was not recomputed with mended 10:01 1m bar"
                assert float(healed_row["low"]) == 80.0
                # 10:00 (10) + 10:01 (500) + 10:02 (10) + forming 10:03 (5) = 525.0
                assert float(healed_row["volume"]) == pytest.approx(525.0)
                assert any(tf == "1m" and s == spike_time and e == spike_time + MINUTE for tf, s, e in src.history_calls)
                assert not any(tf == "1h" for tf, _, _ in src.history_calls)

                # Wait briefly and verify _mender finished cleanly without spinning.
                if session._mender is not None:
                    await asyncio.wait_for(session._mender, timeout=2.0)
                assert session.holes == []
                assert session.live_holes == []

                # Close the 1h period at 10:59 -> closed 1h bar must keep the mended 10:01 values!
                clock.value = t0 + HOUR + 5 * NS
                await src.queue.put({
                    "type": "bar", "closed": True,
                    "row": {"time": t0 + 59 * MINUTE, "close_time": t0 + HOUR, "open": 101.0, "high": 104.0, "low": 100.0, "close": 103.5, "volume": 15.0},
                })
                closed_1h = None
                for _ in range(10):
                    ev = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if ev["type"] == "append":
                        closed_1h = ev["columns"]
                        break
                assert closed_1h is not None
                assert float(closed_1h["high"][0]) == 150.0
                assert float(closed_1h["low"][0]) == 80.0
                assert float(closed_1h["close"][0]) == 103.5
            finally:
                await reader.aclose()
        finally:
            await market.close()

    asyncio.run(scenario())


def test_same_base_mid_period_drop_reloads_period_rows_without_spurious_replace(tmp_path, monkeypatch, clock):
    """For same_base() == True aggregated sessions (e.g. 15m from 1m), mending a mid-period 1m drop
    reloads period_rows and updates the forming bar in place without full-chart _replace churn."""
    monkeypatch.setattr(live, "BACKOFF", (0.01, 0.02))
    t0 = int(datetime(2026, 6, 8, 10, 0, tzinfo=UTC).timestamp()) * NS
    clock.value = t0 + 10 * NS
    spike_time = t0 + MINUTE

    class _SameBaseSource(Source):
        id = "sb15"
        descriptor = {
            "name": "Sb15", "sourceIds": ["sb15"], "kinds": ["bars"],
            "assetClasses": ["crypto"], "credentials": "none", "paid": False,
            "supports": ["history", "live"],
        }

        def __init__(self, market):
            super().__init__(market)
            self.history_calls: list[tuple[int, int]] = []
            self.queue: asyncio.Queue[dict] = asyncio.Queue()

        async def describe(self, source_id):
            return coverage([
                row({"markets": ["S1"]}, "bars", [("1m", "2024-01-01", 1000)], live="realtime", live_periods=["1m"]),
            ], concurrency=2, rpm=None)

        async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
            self.history_calls.append((start, end))
            times = list(range(start - start % MINUTE, end, MINUTE))
            cols = _bars_at(times, step=MINUTE, base_px=100.0, volume=10.0)
            for idx, ts in enumerate(times):
                if ts == spike_time:
                    cols["high"][idx] = 200.0
                    cols["volume"][idx] = 300.0
            return History(cols)

        async def live(self, source_id, target, kind, timeframe, price_basis="last", depth=None):
            yield {"type": "subscribed", "mode": "live"}
            while True:
                yield await self.queue.get()

    async def scenario():
        market = Market(None, tmp_path / "m", egress=ReplayEgress(), sources=[])
        src = _SameBaseSource(market)
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            rec = (await market.public.get({"records": [_make_instrument("S1", "S1BTC", "c")]}))["items"][0]["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(rec), "15m")
            plan = market.data.plan(rec, series, t0 - 15 * MINUTE)
            seed = [t0 - 15 * MINUTE + i * MINUTE for i in range(15)]
            market.store.write(plan.key, _bars_at(seed), fetched=[(seed[0], t0)], source="sb15")

            reader = market.sessions.open({"instrument": rec, "series": series.to_dict(), "warmup": 20, "start": str(seed[0])})
            try:
                while True:
                    ev = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if ev["type"] == "status" and ev["state"] == "live":
                        break

                session = market.sessions.sessions[(series.seriesId, "production")]
                assert session.same_base() and not session.same_timeframe()
                src.history_calls.clear()

                clock.value = t0 + MINUTE + 5 * NS
                await src.queue.put({
                    "type": "bar", "closed": True,
                    "row": {"time": t0, "close_time": t0 + MINUTE, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 10.0},
                })
                await asyncio.wait_for(reader.__anext__(), timeout=2.0)

                # Drop 10:01, emit 10:02 closed.
                clock.value = t0 + 3 * MINUTE + 5 * NS
                await src.queue.put({
                    "type": "bar", "closed": True,
                    "row": {"time": t0 + 2 * MINUTE, "close_time": t0 + 3 * MINUTE, "open": 100.5, "high": 102.0, "low": 99.5, "close": 101.0, "volume": 10.0},
                })

                replace_count = 0
                healed = None
                for _ in range(15):
                    ev = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if ev["type"] == "replace":
                        replace_count += 1
                    elif ev["type"] == "update" and float(ev["row"]["high"]) == 200.0:
                        healed = ev["row"]
                        break

                assert healed is not None
                assert float(healed["volume"]) == pytest.approx(320.0)
                assert replace_count == 0
                assert (spike_time, spike_time + MINUTE) in src.history_calls
                if session._mender is not None:
                    await asyncio.wait_for(session._mender, timeout=2.0)
                assert session.holes == []
            finally:
                await reader.aclose()
        finally:
            await market.close()

    asyncio.run(scenario())


def test_zero_row_backfill_does_not_broadcast_pointless_replace(tmp_path, monkeypatch, clock):
    """When _mend() backfills a hole and the source returns 0 rows (e.g. broker maintenance break
    or confirmed empty span), _mend() must not trigger a pointless full-chart _replace."""
    monkeypatch.setattr(live, "BACKOFF", (0.01, 0.02))
    t0 = int(datetime(2026, 6, 8, 10, 0, tzinfo=UTC).timestamp()) * NS
    clock.value = t0 + 2 * MINUTE + 5 * NS

    class _EmptyGapSource(Source):
        id = "emptygap"
        descriptor = {
            "name": "EmptyGap", "sourceIds": ["emptygap"], "kinds": ["bars"],
            "assetClasses": ["crypto"], "credentials": "none", "paid": False,
            "supports": ["history", "live"],
        }

        def __init__(self, market):
            super().__init__(market)
            self.history_calls: list[tuple[int, int]] = []
            self.queue: asyncio.Queue[dict] = asyncio.Queue()

        async def describe(self, source_id):
            return coverage([
                row({"markets": ["E1"]}, "bars", [("1m", "2024-01-01", 1000)], live="realtime", live_periods=["1m"]),
            ], concurrency=2, rpm=None)

        async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
            self.history_calls.append((start, end))
            # Source confirms 0 rows for the gap (e.g., illiquid / maintenance break).
            return History(bars.empty(), empty_reason="no_data")

        async def live(self, source_id, target, kind, timeframe, price_basis="last", depth=None):
            yield {"type": "subscribed", "mode": "live"}
            while True:
                yield await self.queue.get()

    async def scenario():
        market = Market(None, tmp_path / "m", egress=ReplayEgress(), sources=[])
        src = _EmptyGapSource(market)
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            rec = (await market.public.get({"records": [_make_instrument("E1", "E1BTC", "e")]}))["items"][0]["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1m")
            plan = market.data.plan(rec, series, t0)
            seed = [t0, t0 + MINUTE]
            market.store.write(plan.key, _bars_at(seed), fetched=[(t0, t0 + 2 * MINUTE)], source="emptygap")

            reader = market.sessions.open({"instrument": rec, "series": series.to_dict(), "warmup": 20, "start": str(t0)})
            try:
                while True:
                    ev = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if ev["type"] == "status" and ev["state"] == "live":
                        break

                session = market.sessions.sessions[(series.seriesId, "production")]
                await asyncio.wait_for(session.window.done.wait(), timeout=2.0)
                consumer = next(iter(session.consumers))
                consumer.items.clear()
                src.history_calls.clear()

                # Advance clock and ask mender to heal [10:02, 10:05) where source returns 0 rows.
                clock.value = t0 + 10 * MINUTE
                session.missed(t0 + 2 * MINUTE, t0 + 5 * MINUTE)
                assert session._mender is not None
                await asyncio.wait_for(session._mender, timeout=2.0)
                assert src.history_calls, "Mender should have queried history for the missing span"
                assert session.holes == []

                # Verify NO _replace was pushed onto the consumer queue.
                assert not any(item["type"] in ("_replace", "replace") for item in consumer.items)
            finally:
                await reader.aclose()
        finally:
            await market.close()

    asyncio.run(scenario())


def test_late_mid_period_mend_after_bar_close_rebuilds_sent_and_replaces(tmp_path, monkeypatch, clock):
    """If a dropped 1m bar near the end of an aggregated bar finishes mending after the target bar
    already closed, _mend() rebuilds that closed bar in session.sent and broadcasts _replace."""
    monkeypatch.setattr(live, "BACKOFF", (0.05, 0.05))
    t0 = int(datetime(2026, 6, 8, 10, 0, tzinfo=UTC).timestamp()) * NS
    clock.value = t0 + 10 * NS
    dropped_time = t0 + 58 * MINUTE  # 10:58 dropped right before 10:59 closes the 1h bar

    class _LateMendSource(Source):
        id = "latemend"
        descriptor = {
            "name": "LateMend", "sourceIds": ["latemend"], "kinds": ["bars"],
            "assetClasses": ["crypto"], "credentials": "none", "paid": False,
            "supports": ["history", "live"],
        }

        def __init__(self, market):
            super().__init__(market)
            self.queue: asyncio.Queue[dict] = asyncio.Queue()

        async def describe(self, source_id):
            return coverage([
                row(
                    {"markets": ["F1"]},
                    "bars",
                    [("1m", "2024-01-01", 1000), ("1h", "2024-01-01", 1000)],
                    live="realtime",
                    live_periods=["1m"],
                ),
            ], concurrency=2, rpm=None)

        async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
            step = MINUTE if timeframe == "1m" else HOUR
            first = start - start % step
            if first < start:
                first += step
            times = list(range(first, end, step))
            if not times:
                return History(bars.empty())
            cols = _bars_at(times, step=step, base_px=100.0, volume=10.0)
            if timeframe == "1m":
                for idx, ts in enumerate(times):
                    if ts == dropped_time:
                        cols["high"][idx] = 250.0
                        cols["volume"][idx] = 700.0
            return History(cols)

        async def live(self, source_id, target, kind, timeframe, price_basis="last", depth=None):
            yield {"type": "subscribed", "mode": "live"}
            while True:
                yield await self.queue.get()

    async def scenario():
        market = Market(None, tmp_path / "m", egress=ReplayEgress(), sources=[])
        src = _LateMendSource(market)
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            rec = (await market.public.get({"records": [_make_instrument("F1", "F1BTC", "f")]}))["items"][0]["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(rec), "1h")
            plan = market.data.plan(rec, series, t0 - HOUR)
            market.store.write(plan.key, _bars_at([t0 - HOUR], step=HOUR), fetched=[(t0 - HOUR, t0)], source="latemend")

            reader = market.sessions.open({"instrument": rec, "series": series.to_dict(), "warmup": 20, "start": str(t0 - HOUR)})
            try:
                while True:
                    ev = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if ev["type"] == "status" and ev["state"] == "live":
                        break

                # Emit 10:57 closed, then skip 10:58 and immediately emit 10:59 closing 10:00..11:00!
                clock.value = t0 + 58 * MINUTE + NS
                await src.queue.put({
                    "type": "bar", "closed": True,
                    "row": {"time": t0 + 57 * MINUTE, "close_time": t0 + 58 * MINUTE, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 10.0},
                })
                await asyncio.wait_for(reader.__anext__(), timeout=2.0)

                clock.value = t0 + HOUR + NS
                await src.queue.put({
                    "type": "bar", "closed": True,
                    "row": {"time": t0 + 59 * MINUTE, "close_time": t0 + HOUR, "open": 100.5, "high": 102.0, "low": 99.5, "close": 101.0, "volume": 10.0},
                })

                # Expect initial append (without 10:58) followed by a replace containing healed high=250.0!
                repaired_high = None
                for _ in range(15):
                    ev = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if ev["type"] == "replace":
                        cols = ev["page"]["columns"]
                        times = [int(x) for x in cols["time"]]
                        if t0 in times:
                            idx = times.index(t0)
                            if float(cols["high"][idx]) == 250.0:
                                repaired_high = float(cols["high"][idx])
                                break
                assert repaired_high == 250.0
            finally:
                await reader.aclose()
        finally:
            await market.close()

    asyncio.run(scenario())


def test_mend_when_period_is_none_does_not_mark_unclosed_period_as_sent(tmp_path, monkeypatch, clock):
    """P1-3: When self.period is None, mending live_holes inside the current unclosed period must update forming
    without inserting a partial bar into self.sent or advancing last_closed."""
    t0 = int(datetime(2026, 6, 8, 10, 0, tzinfo=UTC).timestamp()) * NS
    five_min = 5 * MINUTE
    clock.value = t0 + 2 * MINUTE + 30 * NS  # inside unclosed [t0, t0 + 5m)
    monkeypatch.setattr(live, "BACKOFF", (0.02, 0.05))

    class _GapMidPeriodSource(Source):
        id = "gapmid"
        descriptor = {
            "name": "GapMid", "sourceIds": ["gapmid"], "kinds": ["bars"],
            "assetClasses": ["crypto"], "credentials": "none", "paid": False,
            "supports": ["history", "live"],
        }

        def __init__(self, market):
            super().__init__(market)
            self.queue: asyncio.Queue = asyncio.Queue()

        async def describe(self, source_id):
            return coverage([
                row(
                    {"markets": ["G1"]},
                    "bars",
                    [("1m", "2024-01-01", 1000), ("5m", "2024-01-01", 1000)],
                    live="realtime",
                    live_periods=["1m"],
                ),
            ], concurrency=2, rpm=None)

        async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
            step = MINUTE if timeframe == "1m" else five_min
            first = start - start % step
            if first < start:
                first += step
            times = list(range(first, end, step))
            if not times:
                return History(bars.empty())
            cols = _bars_at(times, step=step, base_px=100.0, volume=10.0)
            if timeframe == "1m":
                for idx, ts in enumerate(times):
                    if ts == t0 + MINUTE:
                        cols["high"][idx] = 175.0
            return History(cols)

        async def live(self, source_id, target, kind, timeframe, price_basis="last", depth=None):
            yield {"type": "subscribed", "mode": "live"}
            while True:
                yield await self.queue.get()

    async def scenario():
        market = Market(None, tmp_path / "m", egress=ReplayEgress(), sources=[])
        src = _GapMidPeriodSource(market)
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            rec = (await market.public.get({"records": [_make_instrument("G1", "G1BTC", "1")]}))["items"][0]["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(rec), "5m")
            plan = market.data.plan(rec, series, t0 - five_min)
            market.store.write(plan.key, _bars_at([t0 - five_min], step=five_min), fetched=[(t0 - five_min, t0)], source="gapmid")

            reader = market.sessions.open({"instrument": rec, "series": series.to_dict(), "warmup": 20, "start": str(t0 - five_min)})
            try:
                while True:
                    ev = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if ev["type"] == "status" and ev["state"] == "live":
                        break

                session = next(iter(market.sessions.sessions.values()))
                # Simulate period rollover just completed: self.period is None, forming is None, last_closed = t0 - 5m
                session.period = None
                session.period_rows = bars.empty()
                session.forming = None
                session.sent = bars.empty()
                # Clear 1m store for [t0, t0+2m) so _mend actually fills new rows
                market.store.delete(session.live_plan.key)
                session.missed(t0, t0 + 2 * MINUTE, live=True)

                for _ in range(40):
                    if session.forming is not None and float(session.forming["high"]) == 175.0:
                        break
                    await asyncio.sleep(0.05)

                assert session.forming is not None
                assert float(session.forming["high"]) == 175.0
                # Unclosed period [t0, t0+5m) MUST NOT be placed into self.sent or advance last_closed
                assert bars.length(session.sent) == 0
                assert session.last_closed == t0 - five_min
            finally:
                await reader.aclose()
        finally:
            await market.close()

    asyncio.run(scenario())


def test_reload_forming_period_clears_stale_forming_base_after_mend(tmp_path, clock):
    """P1-4: After mending closed base bars >= _forming_base['time'], _reload_forming_period must clear stale
    _forming_base instead of discarding the newly healed closed bars."""
    t0 = int(datetime(2026, 6, 8, 10, 0, tzinfo=UTC).timestamp()) * NS
    five_min = 5 * MINUTE
    clock.value = t0 + 3 * MINUTE + 10 * NS

    class _StaleBaseSource(Source):
        id = "stalebase"
        descriptor = {
            "name": "StaleBase", "sourceIds": ["stalebase"], "kinds": ["bars"],
            "assetClasses": ["crypto"], "credentials": "none", "paid": False,
            "supports": ["history", "live"],
        }

        def __init__(self, market):
            super().__init__(market)
            self.queue: asyncio.Queue = asyncio.Queue()

        async def describe(self, source_id):
            return coverage([
                row(
                    {"markets": ["S1"]},
                    "bars",
                    [("1m", "2024-01-01", 1000), ("5m", "2024-01-01", 1000)],
                    live="realtime",
                    live_periods=["1m"],
                ),
            ], concurrency=2, rpm=None)

        async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
            step = MINUTE if timeframe == "1m" else five_min
            first = start - start % step
            if first < start:
                first += step
            times = list(range(first, end, step))
            if not times:
                return History(bars.empty())
            return History(_bars_at(times, step=step, base_px=100.0, volume=10.0))

        async def live(self, source_id, target, kind, timeframe, price_basis="last", depth=None):
            yield {"type": "subscribed", "mode": "live"}
            while True:
                yield await self.queue.get()

    async def scenario():
        market = Market(None, tmp_path / "m", egress=ReplayEgress(), sources=[])
        src = _StaleBaseSource(market)
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            rec = (await market.public.get({"records": [_make_instrument("S1", "S1BTC", "2")]}))["items"][0]["instrument"]
            series = ohlcv_series(MarketInstrument.from_wire(rec), "5m")
            plan = market.data.plan(rec, series, t0 - five_min)
            market.store.write(plan.key, _bars_at([t0 - five_min], step=five_min), fetched=[(t0 - five_min, t0)], source="stalebase")

            reader = market.sessions.open({"instrument": rec, "series": series.to_dict(), "warmup": 20, "start": str(t0 - five_min)})
            try:
                while True:
                    ev = await asyncio.wait_for(reader.__anext__(), timeout=2.0)
                    if ev["type"] == "status" and ev["state"] == "live":
                        break

                session = next(iter(market.sessions.sessions.values()))
                # Set active period and a stale forming tick for t0+1m
                session.period = (t0, t0 + five_min)
                session.period_rows = _bars_at([t0], step=MINUTE, base_px=100.0, volume=10.0)
                session._forming_base = {
                    "time": t0 + MINUTE,
                    "close_time": t0 + 2 * MINUTE,
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.5,
                    "volume": 5.0,
                }
                # Now healed closed bars for t0+1m and t0+2m arrive in store
                healed = _bars_at([t0, t0 + MINUTE, t0 + 2 * MINUTE], step=MINUTE, base_px=100.0, volume=10.0)
                healed["high"][1] = 220.0
                healed["close"][2] = 215.0
                market.store.write(session.live_plan.key, healed, fetched=[(t0, t0 + 3 * MINUTE)], source="stalebase")

                await session._reload_forming_period()

                assert session._forming_base is None
                assert session.forming is not None
                assert float(session.forming["high"]) == 220.0
                assert float(session.forming["close"]) == 215.0
            finally:
                await reader.aclose()
        finally:
            await market.close()

    asyncio.run(scenario())
