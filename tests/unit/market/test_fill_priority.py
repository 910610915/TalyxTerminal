"""Concurrency regression tests for Data.fill priority inversion elimination."""

from __future__ import annotations

import asyncio
from pathlib import Path

import numpy as np

from modules.market.backend.app import Market
from modules.market.backend.common import NS
from modules.market.backend.routing import INTERACTIVE, JOBS, LIVE, PRIORITY
from modules.market.backend.sources.base import History, Source, Target, coverage, row
from vocabulary.instruments import MarketInstrument, ohlcv_series

HOUR = 3600 * NS


def _bars(start: int, end: int, step: int = HOUR, price: float = 100.0) -> dict[str, np.ndarray]:
    times = np.arange(start, end, step, dtype=np.int64)
    n = len(times)
    vals = np.full(n, price, dtype=np.float64)
    return {
        "time": times,
        "close_time": times + step,
        "open": vals.copy(),
        "high": vals + 1.0,
        "low": vals - 1.0,
        "close": vals + 0.5,
        "volume": np.full(n, 10.0, dtype=np.float64),
    }


class _StallingJobsSource(Source):
    """Fake source that stalls JOBS requests until explicitly released, while serving INTERACTIVE/LIVE immediately."""

    id = "slowfake"
    descriptor = {
        "name": "SlowFake",
        "sourceIds": ["slowfake"],
        "kinds": ["bars"],
        "assetClasses": ["crypto"],
        "credentials": "none",
        "paid": False,
        "supports": ["history"],
    }

    def __init__(self, market, *, concurrency: int = 4):
        super().__init__(market)
        self.concurrency = concurrency
        self.jobs_entered = asyncio.Event()
        self.release_jobs = asyncio.Event()
        self.calls: list[tuple[int, int, int]] = []  # (priority, start, end)

    async def describe(self, source_id: str) -> dict:
        return coverage(
            [row({"venues": ["slowfake"]}, "bars", [("1h", "2020-01-01", 1000)], live="none")],
            concurrency=self.concurrency,
            rpm=None,
        )

    async def history(
        self,
        source_id: str,
        target: Target,
        kind: str,
        timeframe: str | None,
        price_basis: str,
        start: int,
        end: int,
        archive: tuple[str, int] | None = None,
    ) -> History:
        prio = PRIORITY.get()
        self.calls.append((prio, start, end))
        if prio == JOBS:
            self.jobs_entered.set()
            await self.release_jobs.wait()
        return History(_bars(start, end, HOUR, price=100.0 + prio))


def _make_contract() -> dict:
    return {
        "identityVersion": 1,
        "venueId": "slowfake",
        "symbol": "BTC/USDT",
        "displaySymbol": "BTC/USDT",
        "base": "BTC",
        "quote": "USDT",
        "settle": None,
        "marketType": "spot",
        "assetClass": "crypto",
        "contractOrientation": "none",
        "calendarId": "24_7",
        "adjustmentEligible": False,
        "active": True,
    }


def test_interactive_chart_open_not_blocked_by_slow_jobs_fill_disjoint_and_overlapping(tmp_path: Path):
    async def run():
        market = Market(None, tmp_path, sources=[])
        src = _StallingJobsSource(market, concurrency=4)
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            iid = market.identity.upsert_contracts("slowfake", [_make_contract()])[0]
            record = market.identity.record(iid)
            series = ohlcv_series(MarketInstrument.from_wire(record), "1h")
            base = int(np.datetime64("2025-01-01T00:00:00", "ns").astype(np.int64))
            job_start, job_end = base, base + 10 * HOUR
            chart_disjoint_start, chart_disjoint_end = base + 20 * HOUR, base + 24 * HOUR
            chart_overlap_start, chart_overlap_end = base + 6 * HOUR, base + 10 * HOUR

            plan = market.data.plan(record, series, job_start)

            async def run_background_job():
                tok = PRIORITY.set(JOBS)
                try:
                    return await market.data.fill(plan, job_start, job_end, limit=None)
                finally:
                    PRIORITY.reset(tok)

            job_task = asyncio.create_task(run_background_job())
            await asyncio.wait_for(src.jobs_entered.wait(), timeout=2.0)

            # While the JOBS fill is stalled on network I/O, data.lock(key) must NOT be held
            # and coverage_items must still report status="updating" (once rows exist).
            assert not market.data.lock(plan.key).locked()
            assert market.data._coord.is_active(plan.key)

            # 1) Disjoint INTERACTIVE page open completes immediately without waiting for JOBS.
            tok_int = PRIORITY.set(INTERACTIVE)
            try:
                page1 = await asyncio.wait_for(
                    market.data.page(record, series, start=chart_disjoint_start, end=chart_disjoint_end, fill="await"),
                    timeout=2.0,
                )
            finally:
                PRIORITY.reset(tok_int)
            assert len(page1["columns"]["time"]) == 4
            assert not job_task.done()

            # coverage_items reports "updating" while job_task is still active.
            cov = market.data.coverage_items(record)
            bar_cov = [c for c in cov if c["capability"] == "ohlcv" and c["timeframe"] == "1h"]
            assert bar_cov and bar_cov[0]["status"] == "updating"

            # 2) Overlapping LIVE fill on the SAME span as the stalled JOBS download ALSO completes immediately!
            tok_live = PRIORITY.set(LIVE)
            try:
                plan_live = market.data.plan(record, series, chart_overlap_start)
                fill_live = await asyncio.wait_for(
                    market.data.fill(plan_live, chart_overlap_start, chart_overlap_end, limit=None),
                    timeout=2.0,
                )
            finally:
                PRIORITY.reset(tok_live)
            assert fill_live.state == "done"
            assert not job_task.done()

            # Now release the slow JOBS fill and ensure it finishes and commits cleanly without corrupting store.
            src.release_jobs.set()
            job_fill = await asyncio.wait_for(job_task, timeout=2.0)
            assert job_fill.state == "done"
            assert not market.data._coord.is_active(plan.key)

            all_cols = market.store.read(plan.key, job_start, chart_disjoint_end)
            assert len(all_cols["time"]) == 14
        finally:
            await market.close()

    asyncio.run(run())


def test_same_priority_concurrent_fills_deduplicate_upstream_call(tmp_path: Path):
    async def run():
        market = Market(None, tmp_path, sources=[])

        class _BarrierSource(_StallingJobsSource):
            def __init__(self, m):
                super().__init__(m, concurrency=4)
                self.entered = asyncio.Event()
                self.release = asyncio.Event()

            async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
                self.calls.append((PRIORITY.get(), start, end))
                self.entered.set()
                await self.release.wait()
                return History(_bars(start, end, HOUR, price=50.0))

        src = _BarrierSource(market)
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            iid = market.identity.upsert_contracts("slowfake", [_make_contract()])[0]
            record = market.identity.record(iid)
            series = ohlcv_series(MarketInstrument.from_wire(record), "1h")
            base = int(np.datetime64("2025-02-01T00:00:00", "ns").astype(np.int64))
            end = base + 5 * HOUR

            plan1 = market.data.plan(record, series, base)
            plan2 = market.data.plan(record, series, base)

            tok = PRIORITY.set(INTERACTIVE)
            try:
                t1 = asyncio.create_task(market.data.fill(plan1, base, end, limit=None))
                await asyncio.wait_for(src.entered.wait(), timeout=2.0)
                t2 = asyncio.create_task(market.data.fill(plan2, base, end, limit=None))
                await asyncio.sleep(0.05)
                src.release.set()
                r1, r2 = await asyncio.gather(t1, t2)
            finally:
                PRIORITY.reset(tok)

            assert r1.state == "done"
            assert r2.state == "done"
            assert len(src.calls) == 1
            assert len(market.store.read(plan1.key, base, end)["time"]) == 5
        finally:
            await market.close()

    asyncio.run(run())


def test_lagging_jobs_failure_never_clobbers_interactive_have_spans_and_unit_errors_stay_isolated(tmp_path: Path):
    from modules.market.backend.common import MarketError
    from modules.market.backend.fill_coord import FillCoordinator
    from modules.market.backend.store import SeriesKey

    async def run():
        # 1) Lagging JOBS fill returning empty/forbidden must not clobber INTERACTIVE's already-committed "have" spans.
        market = Market(None, tmp_path / "m1", sources=[])

        class _RacySource(_StallingJobsSource):
            async def history(self, source_id, target, kind, timeframe, price_basis, start, end, archive=None):
                prio = PRIORITY.get()
                if prio == JOBS:
                    self.jobs_entered.set()
                    await self.release_jobs.wait()
                    raise MarketError("forbidden", "HTTP 451", source_id=source_id, status=451)
                return History(_bars(start, end, HOUR, price=123.0))

        src = _RacySource(market, concurrency=4)
        market.registry.add(src)
        await market.start(load_catalogs=False)
        try:
            iid = market.identity.upsert_contracts("slowfake", [_make_contract()])[0]
            record = market.identity.record(iid)
            series = ohlcv_series(MarketInstrument.from_wire(record), "1h")
            base = int(np.datetime64("2025-03-01T00:00:00", "ns").astype(np.int64))
            job_start, job_end = base, base + 10 * HOUR
            int_start, int_end = base + 6 * HOUR, base + 10 * HOUR
            plan = market.data.plan(record, series, job_start)

            async def run_job():
                tok = PRIORITY.set(JOBS)
                try:
                    return await market.data.fill(plan, job_start, job_end, limit=None)
                finally:
                    PRIORITY.reset(tok)

            job_task = asyncio.create_task(run_job())
            await asyncio.wait_for(src.jobs_entered.wait(), timeout=2.0)

            tok_int = PRIORITY.set(INTERACTIVE)
            try:
                res_int = await market.data.fill(plan, int_start, int_end, limit=None)
            finally:
                PRIORITY.reset(tok_int)
            assert res_int.state == "done"

            src.release_jobs.set()
            await asyncio.wait_for(job_task, timeout=2.0)

            # [int_start, int_end) is already held: must have ZERO overlapping unavailable spans!
            assert market.data.waiting_problem(plan, int_start, int_end) is None
            ptr = market.store.pointer(plan.key)
            assert [int_start, int_end, "have"] in ptr["spans"]
            assert all(u[1] <= int_start or u[0] >= int_end for u in ptr.get("unavailable", []))
        finally:
            await market.close()

        # 2) FillCoordinator isolates different sources and persist_refusal flags.
        coord = FillCoordinator()
        key = SeriesKey("vi1_x", "ohlcv", "last", "continuous", "1h")
        entered = asyncio.Event()
        release = asyncio.Event()
        runs: list[str] = []

        async def work(tag: str) -> dict | None:
            runs.append(tag)
            if tag == "a":
                entered.set()
                await release.wait()
            return None

        t1 = asyncio.create_task(
            coord.execute_unit(key, 0, HOUR, None, INTERACTIVE, lambda: work("a"), source_id="s1", persist_refusal=False)
        )
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        # Different source must not dedupe onto s1.
        dedup_diff_src, _ = await coord.execute_unit(
            key, 0, HOUR, None, INTERACTIVE, lambda: work("b"), source_id="s2", persist_refusal=False
        )
        assert not dedup_diff_src
        # Caller requiring persist_refusal=True must not dedupe onto persist_refusal=False peer.
        dedup_persist, _ = await coord.execute_unit(
            key, 0, HOUR, None, LIVE, lambda: work("c"), source_id="s1", persist_refusal=True
        )
        assert not dedup_persist
        release.set()
        await t1
        assert runs == ["a", "b", "c"]

    asyncio.run(run())
