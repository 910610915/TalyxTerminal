"""Regression tests for Architecture Review B — Market full-stack fixes.

Covers:
- B-H1: Partitioned export hardlink naming uniqueness and refusal to overwrite existing targets on FileExistsError
- B-H2: Jobs.fetch() only joins truly active jobs (running/queued/waiting with live task), never silent-restarts interrupted paid jobs
- B-H3: Single shared Planner.replace_window() between Planner.missing() and ArchiveFetcher._fill_replace() (left + right tail)
- B-M5: PublicActions.coverage 18KB page budget protection for 80+ symbols, cursor pagination omits capabilities, 25 symbols limit=1 keeps all 25
- B-M6: Gate _ManagedSpillCache reference counting (in_use) preventing concurrent eviction from deleting active temp directories
- B-M7: SeriesStore._copy_series_files_into() allocating unique names on collision/pin and lock-safe SeriesStore.move() without TOCTOU
- B-M9: _StreamingReplaceSink.on_terminal() rejecting unpublished/retry_at spans instead of committing a holey replacement
- B-M10: Paid job retry_failed requires 402 payment_required -> market.fetch_confirm -> inspect_resume + resume_paid with spent-budget deduction
- B-L11: Jobs.estimate() returns None (not 0.0) when a usage-billed source lacks estimate_cost; check_max_cost enforces unknown cost
- B-L13: SeriesStore.write() appends a process-monotonic sequence number to avoid same-microsecond filename collisions
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import pytest

from modules.market.backend import data_fill, exports, public_identity, routing
from modules.market.backend import store as store_mod
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, ns_of_date
from modules.market.backend.planner import Unit
from modules.market.backend.sources import gate_files, tick_agg
from modules.market.backend.sources.base import History, Source
from modules.market.backend.store import SeriesKey, SeriesStore, _file_sha256
from vocabulary.instruments import MarketInstrument, ohlcv_series


def _run(coro):
    return asyncio.run(coro)


def _us_record(market: Market, symbol: str = "AAPL") -> dict:
    iid = f"vi2_{hashlib.sha256(f'US:{symbol}'.encode()).hexdigest()[:32]}"
    rec = MarketInstrument(
        instrumentId=iid,
        identityVersion=2,
        venueId="US",
        symbol=symbol,
        displaySymbol=symbol,
        marketType="spot",
        assetClass="equity",
        contractOrientation="none",
        calendarId="XNYS",
        adjustmentEligible=True,
        currency="USD",
        name=f"{symbol} Inc.",
    ).wire_dict()
    market.identity.adopt(rec)
    return market.identity.record(rec["instrumentId"])


def _crypto_record(market: Market, symbol: str = "BTC/USDT:USDT", venue: str = "gate") -> dict:
    rec = MarketInstrument(
        identityVersion=1,
        venueId=venue,
        symbol=symbol,
        displaySymbol=symbol,
        marketType="swap",
        assetClass="crypto",
        contractOrientation="linear",
        calendarId="24_7",
        adjustmentEligible=False,
        base="BTC",
        quote="USDT",
        settle="USDT",
        nativeId="BTC_USDT",
    ).wire_dict()
    market.identity.adopt(rec)
    return market.identity.record(rec["instrumentId"])


def _bars_1s(start_ns: int, count: int, price: float) -> dict[str, np.ndarray]:
    times = start_ns + np.arange(count, dtype=np.int64) * NS
    vals = np.full(count, price, dtype=np.float64)
    return {
        "time": times,
        "close_time": times + NS,
        "open": vals.copy(),
        "high": vals + 0.5,
        "low": vals - 0.5,
        "close": vals.copy(),
        "volume": np.full(count, 10.0, dtype=np.float64),
    }


def _daily_bars(start_day: str, count: int, price: float = 100.0) -> dict[str, np.ndarray]:
    t0 = ns_of_date(start_day)
    times = t0 + np.arange(count, dtype=np.int64) * DAY_NS
    vals = np.full(count, price, dtype=np.float64)
    return {
        "time": times,
        "close_time": times + DAY_NS,
        "open": vals.copy(),
        "high": vals + 1.0,
        "low": vals - 1.0,
        "close": vals.copy(),
        "volume": np.full(count, 1_000.0, dtype=np.float64),
    }


class _StubSource(Source):
    accepts_billing_policy = True

    def __init__(
        self,
        source_id: str,
        *,
        paid: bool = False,
        usage_billed: bool = False,
        coverage_rows: list[dict] | None = None,
        cost_fn=None,
        history_fn=None,
        supports_cost: bool = True,
    ):
        self.id = source_id
        self.name = source_id.title()
        self.paid = paid
        self.usage_billed = usage_billed
        self.credentials = "none"
        self.key_configured = True
        self.settings = {}
        self.secret_settings = ()
        self._rows = coverage_rows or []
        self._cost_fn = cost_fn
        self._history_fn = history_fn
        self.history_calls: list[tuple] = []
        self.cost_calls: list[tuple] = []
        self.descriptor = {
            "sourceIds": [self.id],
            "name": self.name,
            "paid": self.paid,
            "usageBilled": self.usage_billed,
            "credentials": "none",
            "supports": ["history"],
            "settings": [],
        }
        if not supports_cost:
            self.estimate_cost = None  # type: ignore[assignment]

    async def load_secrets(self, source_id: str) -> None:
        return None

    async def describe(self, source_id: str) -> dict:
        return {
            "rows": [{"live": "none", **r} for r in self._rows],
            "concurrency": 2,
            "requestsPerMinute": 60,
            "plan": "paid" if self.paid else "free",
            "requestsPerDay": None,
            "subscriptionsPerConnection": None,
        }

    async def estimate_cost(self, source_id, symbols, timeframe, start, end, *, kind="bars", targets=None):
        self.cost_calls.append((kind, timeframe, list(symbols), start, end))
        if self._cost_fn is not None:
            return await self._cost_fn(source_id, symbols, timeframe, start, end, kind=kind, targets=targets)
        return 1.50

    async def history(
        self,
        source_id,
        target,
        kind,
        timeframe,
        price_basis,
        start,
        end,
        archive=None,
        *,
        billing: routing.BillingPolicy = routing.FREE_BILLING,
    ):
        self.history_calls.append((target.instrument["symbol"], kind, timeframe, start, end, archive))
        if self._history_fn is not None:
            return await self._history_fn(source_id, target, kind, timeframe, price_basis, start, end, archive, billing=billing)
        if self.usage_billed and not billing.is_paid:
            raise MarketError("payment_required", "Payment required", source_id=source_id, status=402)
        step = NS if timeframe == "1s" else DAY_NS
        return History(
            columns={
                "time": np.array([start], dtype=np.int64),
                "close_time": np.array([start + step], dtype=np.int64),
                "open": np.array([150.0]),
                "high": np.array([151.0]),
                "low": np.array([149.0]),
                "close": np.array([150.5]),
                "volume": np.array([500.0]),
            }
        )


async def _open_stub_market(tmp_path: Path, sources: list[Source]) -> Market:
    market = Market(None, tmp_path, sources=sources)
    await market.start(load_catalogs=False)
    return market


# ── B-H1: Partitioned export hardlink naming & FileExistsError guard ──────────


def test_b_h1_partitioned_export_distinct_price_bases_and_duplicate_windows_preserve_store(tmp_path: Path, monkeypatch):
    async def scenario():
        src = _StubSource(
            "gate_stub",
            coverage_rows=[{
                "scope": {"venues": ["gate"]},
                "kind": "bars",
                "priceBases": ["last", "mark"],
                "periods": [{"timeframe": "1s", "depth": "2024-01-01"}],
            }],
        )
        market = await _open_stub_market(tmp_path / "market", [src])
        try:
            inst = _crypto_record(market)
            model = MarketInstrument.from_wire(inst)
            s_last = ohlcv_series(model, "1s", adjustment="raw", price_basis="last")
            s_mark = ohlcv_series(model, "1s", adjustment="raw", price_basis="mark")

            day_start = ns_of_date("2025-02-01")
            day_end = day_start + DAY_NS
            plan_last = market.data.plan(inst, s_last, day_start, local_only=True)
            plan_mark = market.data.plan(inst, s_mark, day_start, local_only=True)

            market.store.write(plan_last.key, _bars_1s(day_start, 5, 100.0), fetched=[(day_start, day_end)], source="gate_stub")
            market.store.write(plan_mark.key, _bars_1s(day_start, 5, 250.0), fetched=[(day_start, day_end)], source="gate_stub")

            part_last = market.store.part_paths(plan_last.key)[0][1]
            part_mark = market.store.part_paths(plan_mark.key)[0][1]
            sha_last_before = _file_sha256(part_last)
            sha_mark_before = _file_sha256(part_mark)
            assert sha_last_before != sha_mark_before

            # Export last + mark + duplicate overlapping window for last in a SINGLE export call!
            result = await market.exports.export(
                {
                    "format": "parquet",
                    "fill": "none",
                    "selections": [
                        {"instrument": inst, "series": s_last.to_dict(), "start": str(day_start), "end": str(day_end)},
                        {"instrument": inst, "series": s_mark.to_dict(), "start": str(day_start), "end": str(day_end)},
                        {"instrument": inst, "series": s_last.to_dict(), "start": str(day_start), "end": str(day_start + 3 * NS)},
                    ],
                },
                workspace_id="ws1",
            )
            assert len(result["files"]) == 3
            assert all(f["layout"] == "raw_partition" for f in result["files"])

            # Verify SeriesStore files are completely uncorrupted (exact same SHA-256 and prices)!
            assert _file_sha256(part_last) == sha_last_before
            assert _file_sha256(part_mark) == sha_mark_before
            assert float(market.store.read(plan_last.key)["close"][0]) == pytest.approx(100.0)
            assert float(market.store.read(plan_mark.key)["close"][0]) == pytest.approx(250.0)

            # Verify exported artifacts carry distinct accurate values.
            closes = [
                float(pq.read_table(Path(f["artifact"]["path"])).column("close")[0].as_py())
                for f in result["files"]
            ]
            assert closes == [pytest.approx(100.0), pytest.approx(250.0), pytest.approx(100.0)]
            assert result["files"][2]["rows"] == 3

            # Direct _export_full_part guard: FileExistsError MUST NOT fall back to shutil.copy2!
            conflict_target = tmp_path / "hardlink_conflict.parquet"
            os.link(part_last, conflict_target)
            with pytest.raises(FileExistsError):
                market.exports._export_full_part(
                    plan_mark, "2025-02-01", part_mark, conflict_target, day_start, day_end, allow_hardlink=True,
                )
            assert _file_sha256(part_last) == sha_last_before

            # Cross-device EXDEV fallback copies via temp file onto a fresh non-existent target cleanly.
            def _raise_exdev(_src, _dst):
                raise OSError(errno.EXDEV, "Cross-device link")

            monkeypatch.setattr(exports.os, "link", _raise_exdev)
            fresh_target = tmp_path / "exdev_target.parquet"
            res = market.exports._export_full_part(
                plan_mark, "2025-02-01", part_mark, fresh_target, day_start, day_end, allow_hardlink=True,
            )
            assert res is not None and fresh_target.is_file()
            assert _file_sha256(fresh_target) == sha_mark_before
        finally:
            await market.close()

    _run(scenario())


# ── B-H2: Jobs.fetch() never reuses interrupted paid job bypassing maxCostUsd ─


def test_b_h2_fetch_does_not_reuse_interrupted_paid_job_or_bypass_max_cost(tmp_path: Path):
    async def scenario():
        paid_src = _StubSource(
            "paid_src",
            paid=True,
            usage_billed=True,
            coverage_rows=[{
                "scope": {"markets": ["US"]},
                "kind": "bars",
                "periods": [{"timeframe": "1s", "depth": "2024-01-01"}],
            }],
        )
        market = await _open_stub_market(tmp_path / "market", [paid_src])
        try:
            _us_record(market, "AAPL")
            base_req = await market.public.fetch_request({
                "symbols": ["AAPL"],
                "data": [{"kind": "bars", "timeframe": "1s"}],
                "start": "2025-01-02",
                "end": "2025-01-03",
                "billing": "paid",
                "maxCostUsd": 10.0,
            })
            key = market.jobs.key(base_req)
            interrupted = await market.jobs.prepare(base_req, key, workspace_id="ws1")
            interrupted.record["state"] = "interrupted"
            interrupted.record["interruption"] = "host_stopped"
            market.jobs.jobs[interrupted.id] = interrupted

            # Calling fetch again with a low maxCostUsd MUST NOT reuse the interrupted job!
            low_cap_req = await market.public.fetch_request({
                "symbols": ["AAPL"],
                "data": [{"kind": "bars", "timeframe": "1s"}],
                "start": "2025-01-02",
                "end": "2025-01-03",
                "billing": "paid",
                "maxCostUsd": 0.10,
            })
            assert market.jobs.key(low_cap_req) == key
            with pytest.raises(MarketError) as exc:
                await market.jobs.fetch(low_cap_req, workspace_id="ws1")
            assert exc.value.code == "cost_exceeded"
            assert exc.value.status == 409
            assert interrupted.record["state"] == "interrupted"
            assert paid_src.history_calls == []
        finally:
            await market.close()

    _run(scenario())


# ── B-H3: replaceSource=True estimate and real fill share right-tail window ───


def test_b_h3_replace_source_estimate_and_fill_match_right_tail_endpoint(tmp_path: Path):
    async def scenario():
        src_old = _StubSource(
            "old_free",
            coverage_rows=[{
                "scope": {"markets": ["US"]},
                "kind": "bars",
                "periods": [{"timeframe": "1d", "depth": "2020-01-01"}],
            }],
        )
        seen_cost_windows: list[tuple[int, int]] = []

        async def _cost_by_days(_sid, _syms, _tf, lo, hi, **_kw):
            seen_cost_windows.append((lo, hi))
            days = max(1.0, (hi - lo) / DAY_NS)
            return round(days * 0.01, 4)

        src_paid = _StubSource(
            "new_paid",
            paid=True,
            usage_billed=True,
            coverage_rows=[{
                "scope": {"markets": ["US"]},
                "kind": "bars",
                "periods": [{"timeframe": "1d", "depth": "2020-01-01"}],
            }],
            cost_fn=_cost_by_days,
        )
        market = await _open_stub_market(tmp_path / "market", [src_old, src_paid])
        try:
            inst = _us_record(market, "AAPL")
            model = MarketInstrument.from_wire(inst)
            s_1d = ohlcv_series(model, "1d", adjustment="raw")
            key = market.data._key(inst, s_1d, "1d", "production")

            # Existing local store has bars from 2024-01-02 all the way to 2025-12-15!
            cols_2024 = _daily_bars("2024-01-02", 5, 100.0)
            cols_2025 = _daily_bars("2025-12-10", 5, 200.0)
            merged = {k: np.concatenate([cols_2024[k], cols_2025[k]]) for k in cols_2024}
            market.store.write(
                key,
                merged,
                fetched=[(ns_of_date("2024-01-02"), ns_of_date("2025-12-16"))],
                source="old_free",
            )

            # Request replaceSource=True with an EARLY end="2024-02-28".
            plan = market.data.plan(
                inst, s_1d, ns_of_date("2024-01-02"), source_override="new_paid", replace_source=True,
            )
            assert plan.replace_source == "old_free"

            req_start = ns_of_date("2024-01-02")
            req_end = ns_of_date("2024-02-29")
            fixed_now = ns_of_date("2026-01-10")
            market.data.planner._clock = lambda: fixed_now
            market.data.fetcher._clock = lambda: fixed_now

            est_gaps = market.data.missing(plan, req_start, req_end, now=fixed_now)
            assert len(est_gaps) == 1
            est_lo, est_hi = est_gaps[0]
            assert est_hi >= ns_of_date("2025-12-15")

            await market.data.fill(plan, req_start, req_end, billing=routing.PAID_BILLING, limit=None)
            assert len(src_paid.history_calls) == 1
            _, _, _, fill_lo, fill_hi, _ = src_paid.history_calls[0]
            assert (est_lo, est_hi) == (fill_lo, fill_hi)

            # Re-seed old_free and verify check_max_cost uses the expanded tail cost (not 2024-02 cost).
            market.store.replace(key, merged, [[ns_of_date("2024-01-02"), ns_of_date("2025-12-16"), "have"]], "old_free")
            seen_cost_windows.clear()
            params = await market.public.fetch_request({
                "symbols": ["AAPL"],
                "data": [{"kind": "bars", "timeframe": "1d"}],
                "start": "2024-01-02",
                "end": "2024-02-28",
                "source": "new_paid",
                "replaceSource": True,
                "billing": "paid",
                "maxCostUsd": 1.00,  # ~58 days would cost $0.58, but full ~714-day tail costs ~$7.14!
            })
            with pytest.raises(MarketError) as cap_exc:
                await market.jobs.create(params, market.jobs.key(params), workspace_id="ws1")
            assert cap_exc.value.code == "cost_exceeded"
            assert seen_cost_windows[-1] == (est_lo, est_hi)
        finally:
            await market.close()

    _run(scenario())


# ── B-M5: PublicActions.coverage 18KB budget guard ────────────────────────────


def test_b_m5_coverage_budget_guards_85_symbols_and_keeps_25_with_limit_1(tmp_path: Path):
    async def scenario():
        src = _StubSource(
            "us_stub",
            coverage_rows=[{
                "scope": {"markets": ["US"]},
                "kind": "bars",
                "periods": [
                    {"timeframe": "1d", "depth": "2020-01-01"},
                    {"timeframe": "1h", "depth": "2023-01-01"},
                    {"timeframe": "1m", "depth": "2024-01-01"},
                ],
            }],
        )
        market = await _open_stub_market(tmp_path / "market", [src])
        try:
            records = [_us_record(market, f"SYM{i:03d}") for i in range(85)]
            all_syms = [r["symbol"] for r in records]

            # 1) 85 symbols with coverage rows -> never raises too_large, fits 18KB, page 2 omits capabilities.
            page1 = await market.public.coverage({"symbols": all_syms, "data": "bars", "timeframe": "1d"})
            assert public_identity.fits(page1)
            assert len(page1["rows"]) > 0
            assert isinstance(page1.get("capabilities"), dict)
            iid_col = next(i for i, c in enumerate(page1["columns"]) if c["name"] == "instrumentId")
            page1_iids = {row[iid_col] for row in page1["rows"]}
            assert set(page1["capabilities"].keys()) == page1_iids
            assert page1["nextCursor"] is not None

            page2 = await market.public.coverage({
                "symbols": all_syms, "data": "bars", "timeframe": "1d", "cursor": page1["nextCursor"],
            })
            assert public_identity.fits(page2)
            assert "capabilities" not in page2

            # 2) 85 symbols with ZERO coverage rows -> still fits 18KB without raising too_large!
            empty_page = await market.public.coverage({"symbols": all_syms, "data": "bars", "timeframe": "1s"})
            assert empty_page["rows"] == []
            assert public_identity.fits(empty_page)
            assert isinstance(empty_page.get("capabilities"), dict)
            assert 0 < len(empty_page["capabilities"]) < 85

            # 3) 25 symbols with limit=1 (Quant batch probe) -> returns ALL 25 capabilities on page 1!
            batch25 = records[:25]
            p25 = await market.public.coverage({
                "symbols": [r["symbol"] for r in batch25], "data": "bars", "timeframe": "1d", "limit": 1,
            })
            assert public_identity.fits(p25)
            assert len(p25["rows"]) == 1
            assert set(p25["capabilities"].keys()) == {r["instrumentId"] for r in batch25}
        finally:
            await market.close()

    _run(scenario())


# ── B-M6: Gate _ManagedSpillCache refcounted eviction concurrency safety ──────


def test_b_m6_managed_spill_cache_defers_cleanup_while_readers_active(tmp_path: Path):
    cache = gate_files._ManagedSpillCache(ttl_seconds=0.05, max_entries=1)
    day0 = ns_of_date("2025-01-02")
    day1 = day0 + DAY_NS

    def _make_spill(tag: int) -> tick_agg.DaySpillBuffer:
        buf = tick_agg.DaySpillBuffer(tmp_path / f"sp_{tag}")
        buf.write_columns(_bars_1s(day0, 5, float(tag)))
        buf.write_columns(_bars_1s(day1, 5, float(tag) + 0.5))
        return buf

    # 1) Deterministic lifecycle: eviction while acquired defers cleanup until final release!
    k1 = ("spot", "BTC_USDT", "1s", 1)
    k2 = ("spot", "ETH_USDT", "1s", 1)
    s1 = _make_spill(1)
    s2 = _make_spill(2)
    cache.put(k1, s1, day0, now_mono=100.0)
    acquired = cache.acquire(k1, now_mono=100.0)
    assert acquired is not None and acquired[0] is s1

    # Evict via max_entries=1 AND TTL expiration while s1 is acquired: temp dir MUST stay alive!
    cache.put(k2, s2, day0, now_mono=100.0)
    cache.evict_expired(now_mono=200.0)
    assert s1.dir.is_dir()
    cols = s1.pop_day(day0)
    assert len(cols["time"]) == 5

    # Releasing s1 now triggers deferred cleanup immediately!
    cache.release(s1, key=k1)
    assert not s1.dir.exists()

    # 2) Multi-threaded concurrency stress: readers acquire & read while evictors hammer put/evict_expired/clear.
    stress_cache = gate_files._ManagedSpillCache(ttl_seconds=0.001, max_entries=2)
    errors: list[Exception] = []
    stop = threading.Event()
    spills_created: list[tick_agg.DaySpillBuffer] = []
    spills_lock = threading.Lock()

    def _producer():
        idx = 10
        while not stop.is_set():
            buf = _make_spill(idx)
            with spills_lock:
                spills_created.append(buf)
            stress_cache.put(("spot", f"S{idx % 4}", "1s", 1), buf, day0)
            stress_cache.evict_expired()
            idx += 1
            if idx > 40:
                break

    def _reader():
        while not stop.is_set():
            for slot in range(4):
                key = ("spot", f"S{slot}", "1s", 1)
                got = stress_cache.acquire(key)
                if got is None:
                    continue
                buf, _ = got
                try:
                    # Simulate worker thread reading a parquet file inside spill.dir
                    for p in list(buf.dir.glob("*.parquet")):
                        tbl = pq.read_table(p)
                        assert tbl.num_rows == 5
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
                finally:
                    stress_cache.release(buf, key=key)

    prod = threading.Thread(target=_producer)
    readers = [threading.Thread(target=_reader) for _ in range(4)]
    for t_rd in readers:
        t_rd.start()
    prod.start()
    prod.join(timeout=15)
    stop.set()
    for t_rd in readers:
        t_rd.join(timeout=15)
    stress_cache.clear()

    assert errors == []
    assert all(not buf.dir.exists() for buf in spills_created)


# ── B-M7: SeriesStore._copy_series_files_into & move() concurrency safety ─────


def test_b_m7_store_move_never_overwrites_pinned_target_and_has_no_toctou(tmp_path: Path):
    store = SeriesStore(tmp_path / "store")
    src_key = SeriesKey("inst_old", "ohlcv", "last", "continuous", "1d")
    dst_key = SeriesKey("inst_new", "ohlcv", "last", "continuous", "1d")

    # 1) Create identical part filenames in both src and dst, pin dst's part, then move(src -> dst)!
    day0 = ns_of_date("2024-01-02")
    store.write(src_key, _daily_bars("2024-01-02", 3, 222.0), fetched=[(day0, day0 + 3 * DAY_NS)], source="s1")
    store.write(dst_key, _daily_bars("2024-01-02", 3, 111.0), fetched=[(day0, day0 + 3 * DAY_NS)], source="s1")

    # Force dst to have the EXACT SAME part filename as src to trigger the collision path deterministically.
    src_ptr = store.pointer(src_key)
    dst_ptr = store.pointer(dst_key)
    src_part_name = src_ptr["parts"]["all"]
    dst_old_name = dst_ptr["parts"]["all"]
    dst_dir = store.directory(dst_key)
    colliding_dst_path = dst_dir / src_part_name
    (dst_dir / dst_old_name).replace(colliding_dst_path)
    dst_ptr_copy = {**dst_ptr, "parts": {"all": src_part_name}}
    store._commit(dst_key, dst_dir, dst_ptr_copy, [])
    dst_sha_before = _file_sha256(colliding_dst_path)

    with store.pin(dst_key) as (_pinned_ptr, pinned_paths):
        assert pinned_paths == [colliding_dst_path]
        store.move(src_key, dst_key)
        # Pinned old destination file MUST NOT have been overwritten in place!
        assert colliding_dst_path.exists()
        assert _file_sha256(colliding_dst_path) == dst_sha_before
        assert float(pq.read_table(colliding_dst_path).column("close")[0].as_py()) == pytest.approx(111.0)

        # Target pointer now points to a freshly allocated distinct part file with src's rows (222.0)!
        new_ptr = store.pointer(dst_key)
        assert new_ptr is not None
        assert new_ptr["parts"]["all"] != src_part_name
        assert float(store.read(dst_key)["close"][0]) == pytest.approx(222.0)

    # After unpin, the doomed colliding file is automatically removed, leaving the moved part intact!
    assert not colliding_dst_path.exists()
    assert float(store.read(dst_key)["close"][0]) == pytest.approx(222.0)

    # 2) Concurrent reader pinning src_key while move(src_key -> dst_key) runs must never fail with FileNotFoundError!
    errors: list[Exception] = []
    for round_i in range(15):
        k_from = SeriesKey(f"src_{round_i}", "ohlcv", "last", "continuous", "1d")
        k_to = SeriesKey(f"dst_{round_i}", "ohlcv", "last", "continuous", "1d")
        store.write(k_from, _daily_bars("2024-02-01", 5, 50.0 + round_i), fetched=[(ns_of_date("2024-02-01"), ns_of_date("2024-02-06"))], source="s1")

        stop_rd = threading.Event()
        started = threading.Event()

        def _reader(k=k_from, expected=50.0 + round_i):
            started.set()
            while not stop_rd.is_set():
                try:
                    cols = store.read(k)
                    if cols and len(cols["time"]):
                        assert float(cols["close"][0]) == pytest.approx(expected)
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
                    return

        threads = [threading.Thread(target=_reader) for _ in range(3)]
        for th in threads:
            th.start()
        started.wait(timeout=5)
        store.move(k_from, k_to)
        time.sleep(0.002)
        stop_rd.set()
        for th in threads:
            th.join(timeout=5)
        assert float(store.read(k_to)["close"][0]) == pytest.approx(50.0 + round_i)

    assert errors == []


# ── B-M9: _StreamingReplaceSink.on_terminal rejects unpublished/retry_at spans ─


def test_b_m9_streaming_replace_aborts_on_retry_at_terminal_unit(tmp_path: Path):
    async def scenario():
        day0 = ns_of_date("2025-01-01")
        day2 = day0 + 2 * DAY_NS
        day4 = day0 + 4 * DAY_NS

        async def _hist(_sid, _target, _kind, _tf, _basis, start, end, archive, *, billing):
            # First archive day succeeds; second day is missing (within publish grace -> retry_at terminal unit!).
            if start < day2:
                return History(columns=_daily_bars("2025-01-01", 2, 200.0))
            return History(columns={}, missing=True)

        # Archive-only source (api depth P0D) with 5-day publish delay so missing archive becomes retry_at terminal unit.
        src_new = _StubSource(
            "archive_new",
            coverage_rows=[{
                "scope": {"markets": ["US"]},
                "kind": "bars",
                "periods": [{
                    "timeframe": "1d",
                    "depth": "P0D",
                    "archives": [{
                        "unit": "day",
                        "from": "2024-01-01",
                        "until": None,
                        "dayZone": "+00:00",
                        "priceBases": ["last"],
                        "publishDelay": "P10D",
                    }],
                }],
            }],
            history_fn=_hist,
        )
        market = await _open_stub_market(tmp_path / "market", [src_new])
        try:
            inst = _us_record(market, "AAPL")
            model = MarketInstrument.from_wire(inst)
            s_1d = ohlcv_series(model, "1d", adjustment="raw")
            plan = market.data.plan(inst, s_1d, day0, source_override="archive_new", replace_source=True)

            # Seed existing complete 4-day series from old source.
            market.store.write(plan.key, _daily_bars("2025-01-01", 4, 100.0), fetched=[(day0, day4)], source="old_src")
            market.data.planner._clock = lambda: day4 + DAY_NS
            market.data.fetcher._clock = lambda: day4 + DAY_NS

            # Direct unit test of _StreamingReplaceSink.on_terminal with retry_at (not unit.none).
            tx = market.store.begin_replace(plan.key, "archive_new")
            try:
                sink = data_fill._StreamingReplaceSink(
                    market.data.fetcher, plan, None, market.data.target(inst, "production", "archive_new"),
                    routing.FREE_BILLING, tx, cutoff_ns=None, progress=None,
                )
                prob = await sink.on_terminal(Unit(day2, day4, archive=None, retry_at=day4 + 5 * DAY_NS), None)
                assert prob is not None and prob["code"] == "no_data"
                assert len(sink.problems) == 1
            finally:
                tx.abort()

            # End-to-end replace_series MUST abort and keep the original complete 4-day series untouched!
            fill_res, changed = await market.data.replace_series(plan, [(day0, day4)], limit=None)
            assert changed is False
            assert fill_res.state == "failed"
            assert fill_res.problem is not None and fill_res.problem["code"] == "no_data"

            surviving_ptr = market.store.pointer(plan.key)
            assert surviving_ptr["source"] == "old_src"
            surviving_cols = market.store.read(plan.key)
            assert len(surviving_cols["time"]) == 4
            assert float(surviving_cols["close"][0]) == pytest.approx(100.0)
        finally:
            await market.close()

    _run(scenario())


# ── B-M10 (backend): paid retry_failed -> 402 remedy -> resume_paid + spent budget ─


def test_b_m10_paid_retry_failed_requires_confirmation_and_deducts_spent_budget(tmp_path: Path):
    async def scenario():
        cost_per_sym = {"AAPL": 2.0, "MSFT": 2.0}
        fail_msft = {"flag": True}

        async def _cost(_sid, syms, _tf, _lo, _hi, **_kw):
            return sum(cost_per_sym[s] for s in syms)

        async def _hist(sid, target, _kind, tf, _basis, start, _end, _arch, *, billing):
            sym = target.instrument["symbol"]
            if sym == "MSFT" and fail_msft["flag"]:
                raise MarketError("source_unavailable", "Temporary MSFT error", source_id=sid)
            return History(columns=_bars_1s(start, 2, 100.0))

        paid_src = _StubSource(
            "paid_src",
            paid=True,
            usage_billed=True,
            coverage_rows=[{
                "scope": {"markets": ["US"]},
                "kind": "bars",
                "periods": [{"timeframe": "1s", "depth": "2024-01-01"}],
            }],
            cost_fn=_cost,
            history_fn=_hist,
        )
        free_src = _StubSource(
            "free_src",
            coverage_rows=[{
                "scope": {"markets": ["US"]},
                "kind": "bars",
                "periods": [{"timeframe": "1d", "depth": "2024-01-01"}],
            }],
            history_fn=_hist,
        )
        market = await _open_stub_market(tmp_path / "market", [paid_src, free_src])
        try:
            _us_record(market, "AAPL")
            _us_record(market, "MSFT")

            # 1) Paid job with 2 symbols ($2 + $2 = $4, maxCostUsd=$4.0): AAPL succeeds, MSFT fails.
            paid_req = await market.public.fetch_request({
                "symbols": ["AAPL", "MSFT"],
                "data": [{"kind": "bars", "timeframe": "1s"}],
                "start": "2025-01-02",
                "end": "2025-01-02",
                "billing": "paid",
                "maxCostUsd": 4.0,
            })
            res = await market.jobs.fetch(paid_req, workspace_id="ws1")
            job_id = res["jobId"]
            job = market.jobs.get(job_id)
            assert res["completed"] == 1 and res["failureCount"] == 1
            assert job.record["initialEstimatedCostUsd"] == pytest.approx(4.0)

            # Direct retry_failed on paid job MUST fail with 402 payment_required -> market.fetch_confirm!
            with pytest.raises(MarketError) as retry_exc:
                await market.jobs.control("retry_failed", job_id, "ws1")
            assert retry_exc.value.code == "payment_required"
            assert retry_exc.value.status == 402
            rem = retry_exc.value.problem()["remedy"]
            assert rem["view"] == "market.fetch_confirm"
            assert rem["props"] == {"jobId": job_id}
            assert rem["input"] == {"operation": {"op": "resume_paid", "jobId": job_id}}

            # MSFT upstream cost doubles to $3.50; inspect_resume reports $3.50 remaining.
            cost_per_sym["MSFT"] = 3.5
            inspected = await market.public.downloads({"operation": {"op": "inspect_resume", "jobId": job_id}}, "ws1")
            assert inspected["remainingSeries"] == 1
            assert inspected["estimatedCostUsd"] == pytest.approx(3.5)

            # Calling resume_paid WITHOUT a new maxCostUsd deducts spent budget ($2.0 spent -> $2.0 remaining < $3.50)!
            with pytest.raises(MarketError) as deducted_exc:
                await market.public.downloads({"operation": {"op": "resume_paid", "jobId": job_id}}, "ws1")
            assert deducted_exc.value.code == "cost_exceeded"
            assert deducted_exc.value.status == 409

            # Confirming resume_paid WITH updated maxCostUsd=3.50 resets failed MSFT and completes cleanly!
            fail_msft["flag"] = False
            resumed = await market.public.downloads(
                {"operation": {"op": "resume_paid", "jobId": job_id, "maxCostUsd": 3.5}},
                "ws1",
            )
            assert resumed["state"] in ("queued", "running", "completed")
            await job.done.wait()
            assert job.record["state"] == "completed"
            assert all(item["state"] == "done" for item in job.record["items"])

            # 2) Free job with failed item still retries directly via retry_failed without 402!
            fail_msft["flag"] = True
            free_req = await market.public.fetch_request({
                "symbols": ["MSFT"],
                "data": [{"kind": "bars", "timeframe": "1d"}],
                "start": "2025-01-02",
                "end": "2025-01-02",
                "billing": "free",
            })
            free_res = await market.jobs.fetch(free_req, workspace_id="ws1")
            assert free_res["failureCount"] == 1
            fail_msft["flag"] = False
            free_retry = await market.jobs.control("retry_failed", free_res["jobId"], "ws1")
            assert free_retry["state"] in ("queued", "running", "completed")
            await market.jobs.get(free_res["jobId"]).done.wait()
            assert market.jobs.get(free_res["jobId"]).record["state"] == "completed"
        finally:
            await market.close()

    _run(scenario())


# ── B-L11: usage-billed source without estimate_cost returns None & guards cap ─


def test_b_l11_unestimable_paid_source_returns_none_and_blocks_max_cost(tmp_path: Path):
    async def scenario():
        unestimable = _StubSource(
            "mystery_paid",
            paid=True,
            usage_billed=True,
            supports_cost=False,
            coverage_rows=[{
                "scope": {"markets": ["US"]},
                "kind": "bars",
                "periods": [{"timeframe": "1s", "depth": "2024-01-01"}],
            }],
        )
        market = await _open_stub_market(tmp_path / "market", [unestimable])
        try:
            _us_record(market, "AAPL")
            params = await market.public.fetch_request({
                "symbols": ["AAPL"],
                "data": [{"kind": "bars", "timeframe": "1s"}],
                "start": "2025-01-02",
                "end": "2025-01-02",
                "billing": "paid",
                "maxCostUsd": 5.0,
            })
            job = await market.jobs.prepare(params, market.jobs.key(params), workspace_id="ws1")
            est = await market.jobs.estimate(job, include_cost=True)
            assert est["paidRequired"] is True
            assert est["estimatedCostUsd"] is None

            # Setting maxCostUsd on a source without cost estimation must fail cleanly instead of bypassing.
            with pytest.raises(MarketError) as cap_exc:
                await market.jobs.check_max_cost(job)
            assert cap_exc.value.code == "cost_exceeded"
            assert cap_exc.value.status == 409

            # Omitting maxCostUsd allows proceeding explicitly.
            uncapped = {k: v for k, v in params.items() if k != "maxCostUsd"}
            job2 = await market.jobs.prepare(uncapped, market.jobs.key(uncapped), workspace_id="ws1")
            await market.jobs.check_max_cost(job2)
        finally:
            await market.close()

    _run(scenario())


# ── B-L13: SeriesStore.write() monotonic suffix prevents same-us collisions ───


def test_b_l13_series_store_write_unique_filenames_within_same_microsecond(tmp_path: Path, monkeypatch):
    class _FrozenDatetime:
        @staticmethod
        def now(_tz=None):
            return datetime(2025, 6, 1, 12, 0, 0, 123456, tzinfo=UTC)

    monkeypatch.setattr(store_mod, "datetime", _FrozenDatetime)
    store = SeriesStore(tmp_path / "store")
    key = SeriesKey("inst_mono", "ohlcv", "last", "continuous", "1d")

    p1 = store.write(key, _daily_bars("2025-01-02", 2, 10.0), fetched=[(ns_of_date("2025-01-02"), ns_of_date("2025-01-04"))], source="s1")
    name1 = p1["parts"]["all"]
    with store.pin(key):
        p2 = store.write(key, _daily_bars("2025-01-04", 2, 20.0), fetched=[(ns_of_date("2025-01-04"), ns_of_date("2025-01-06"))], source="s1")
        name2 = p2["parts"]["all"]
        assert name1 != name2
        # Old pinned file still exists untouched alongside the new file!
        assert (store.directory(key) / name1).is_file()
        assert (store.directory(key) / name2).is_file()
        assert len(pq.read_table(store.directory(key) / name1)) == 2
        assert len(pq.read_table(store.directory(key) / name2)) == 4
