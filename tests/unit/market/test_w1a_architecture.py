"""Regression tests for W1-A Market architecture refactoring.

Covers:
- SeriesStore streaming replacement transactions (begin_replace/write_staged/commit/abort/min_overlap)
- SeriesStore lock discipline (lock_many canonical ordering, pin context manager, move atomic delete inside lock,
  _copy_series_files_into unlinking outside _pins)
- Sub-minute (< 1m) bars excluded from _tables LRU hot cache
- bars.divides delegation to vocabulary.identity.timeframe_divides
- downloads op=resume/resume_paid/inspect_resume billing & funds-effect closure
- ExportFile explicit layout/instrumentId/timeframe/timeUnit contract
- read_coverage structured top-level capabilities summary (incl. HK no footprint)
- Library dataset eligibleSources computed via real Registry/divisibility rules
"""

from __future__ import annotations

import asyncio
import dataclasses
import gzip
import hashlib
import json
import zlib
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from modules.market.backend import bars, routing
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, ns_of_date
from modules.market.backend.data import (
    FREE_BILLING,
    PAID_BILLING,
    ArchiveFetcher,
    BillingPolicy,
    Data,
    FetchPlan,
    Planner,
    SeriesRenderer,
)
from modules.market.backend.models import ExportResult, Remedy
from modules.market.backend.public_inputs import Fetch
from modules.market.backend.public_results import CoverageResult, DownloadResumeInspection
from modules.market.backend.sources._archive_io import (
    ChunkedGzipLineStreamer,
    cleanup_source_tmp_dirs,
)
from modules.market.backend.sources._fanout import CLOSED, BoundedFanoutHub, BoundedSubscriberQueue
from modules.market.backend.sources.base import History, Source, Target, coverage
from modules.market.backend.sources.gate_files import _ManagedSpillCache
from modules.market.backend.store import SeriesKey, SeriesStore, _should_cache_series
from vocabulary.instruments import MarketInstrument, market_data_series, ohlcv_series


def _run(coro):
    return asyncio.run(coro)


def _listing(market: Market, venue: str, symbol: str, *, asset_class: str, calendar_id: str, name: str) -> dict:
    iid = f"vi2_{hashlib.sha256(f'{venue}:{symbol}'.encode()).hexdigest()[:32]}"
    rec = MarketInstrument(
        instrumentId=iid,
        identityVersion=2,
        venueId=venue,
        symbol=symbol,
        displaySymbol=symbol,
        marketType="spot",
        assetClass=asset_class,
        contractOrientation="none",
        calendarId=calendar_id,
        adjustmentEligible=(asset_class == "equity"),
        currency="USD",
        name=name,
        nativeId=symbol,
    ).wire_dict()
    market.identity.adopt(rec)
    return market.identity.record(rec["instrumentId"])


def _bar_rows(start_ns: int, count: int, step_ns: int, price: float = 100.0) -> dict[str, np.ndarray]:
    times = np.arange(count, dtype=np.int64) * step_ns + start_ns
    arr = np.full(count, price, dtype=np.float64)
    return {
        "time": times,
        "close_time": times + step_ns,
        "open": arr,
        "high": arr + 1.0,
        "low": arr - 1.0,
        "close": arr + 0.5,
        "volume": np.full(count, 10.0, dtype=np.float64),
    }


class _StubSource(Source):
    def __init__(
        self,
        source_id: str,
        *,
        name: str | None = None,
        paid: bool = False,
        usage_billed: bool = False,
        credentials: str = "none",
        key_configured: bool = False,
        coverage_rows: list[dict] | None = None,
        cost_usd: float = 0.0,
    ):
        self.id = source_id
        self.usage_billed = usage_billed
        self.descriptor = {
            "name": name or source_id.title(),
            "sourceIds": [source_id],
            "kinds": ["bars", "quotes", "trades"],
            "assetClasses": ["equity", "crypto", "fx", "precious_metal"],
            "credentials": credentials,
            "paid": paid,
            "usageBilled": usage_billed,
            "supports": ["history"],
        }
        self._coverage_rows = coverage_rows or []
        self._cost_usd = cost_usd
        self.settings = {}
        self.key_configured = key_configured
        self.configured_secrets = set()
        self.secret_digest = None
        self.cost_calls = 0
        self.accepts_billing_policy = True
        self.rows_by_call: list[dict[str, np.ndarray]] = []
        self.observed_billing: list[str] = []

    async def describe(self, source_id: str) -> dict:
        return coverage(self._coverage_rows, concurrency=2, rpm=120)

    async def estimate_cost(self, source_id: str, symbols, timeframe, start, end, **_kwargs) -> float:
        self.cost_calls += 1
        return float(self._cost_usd)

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
        billing: BillingPolicy = FREE_BILLING,
    ) -> History:
        self.observed_billing.append(billing.mode)
        if self.usage_billed and not billing.is_paid:
            raise MarketError("payment_required", "paid required", source_id=source_id, status=402)
        if self.rows_by_call:
            return History(self.rows_by_call.pop(0))
        return History(bars.empty_for_kind(kind))


def test_store_streaming_replace_commit_abort_and_min_overlap(tmp_path: Path):
    store = SeriesStore(tmp_path)
    key = SeriesKey("vi2_stream_test", "ohlcv", "last", "regular", "1s")
    day1 = ns_of_date("2025-01-02")
    day2 = ns_of_date("2025-01-03")
    day3 = ns_of_date("2025-01-04")

    # Seed initial series across day1 and day2 from src_a.
    store.write(
        key,
        _bar_rows(day1, 3, NS, price=10.0),
        fetched=[(day1, day1 + DAY_NS)],
        source="src_a",
    )
    store.write(
        key,
        _bar_rows(day2, 3, NS, price=11.0),
        fetched=[(day2, day2 + DAY_NS)],
        source="src_a",
    )
    old_ptr = store.pointer(key)
    assert old_ptr is not None and old_ptr["source"] == "src_a"
    old_parts = set(old_ptr["parts"].values())

    # 1) Abort cleans up staged parquet files and leaves original series untouched.
    with store.begin_replace(key, "src_b") as tx:
        tx.write_staged(_bar_rows(day1, 2, NS, price=20.0), fetched=[(day1, day1 + DAY_NS)])
        staged_files = list(tx._created_paths)
        assert len(staged_files) == 1 and staged_files[0].is_file()
        # Context exit without commit() auto-aborts.
    assert not staged_files[0].exists()
    assert store.pointer(key)["source"] == "src_a"
    assert set(store.pointer(key)["parts"].values()) == old_parts

    # 2) min_overlap=0.98 fails when staged covers only 1 of 2 existing days (50%).
    with store.begin_replace(key, "src_b") as tx:
        tx.write_staged(_bar_rows(day1, 2, NS, price=20.0), fetched=[(day1, day1 + DAY_NS)])
        staged_fail = list(tx._created_paths)
        res = tx.commit(min_overlap=0.98)
        assert res is None
    assert not staged_fail[0].exists()
    assert store.pointer(key)["source"] == "src_a"

    # 3) Multi-chunk streaming replace across same and new partitions commits atomically.
    with store.begin_replace(key, "src_b") as tx:
        tx.write_staged(_bar_rows(day1, 2, NS, price=30.0), fetched=[(day1, day1 + 2 * NS)])
        tx.write_staged(_bar_rows(day1 + 2 * NS, 2, NS, price=31.0), fetched=[(day1 + 2 * NS, day1 + DAY_NS)])
        tx.write_staged(_bar_rows(day2, 2, NS, price=32.0), fetched=[(day2, day2 + DAY_NS)])
        tx.write_staged(_bar_rows(day3, 1, NS, price=33.0), fetched=[(day3, day3 + DAY_NS)])
        new_ptr = tx.commit(min_overlap=0.98)
    assert new_ptr is not None
    assert new_ptr["source"] == "src_b"
    assert new_ptr["revision"] == old_ptr["revision"] + 1
    assert new_ptr["rows"] == 7
    assert len(new_ptr["parts"]) == 3
    assert set(new_ptr["partHashes"]) == set(new_ptr["parts"].values())
    loaded = store.read(key)
    assert len(loaded["time"]) == 7
    assert loaded["open"][0] == pytest.approx(30.0)
    assert loaded["open"][-1] == pytest.approx(33.0)


def test_store_lock_discipline_and_sub_minute_lru_exclusion(tmp_path: Path, monkeypatch):
    store = SeriesStore(tmp_path)
    k_1s = SeriesKey("vi2_lru_1", "ohlcv", "last", "regular", "1s")
    k_1m = SeriesKey("vi2_lru_1", "ohlcv", "last", "regular", "1m")
    day1 = ns_of_date("2025-01-02")

    assert _should_cache_series("ohlcv", "1s") is False
    assert _should_cache_series("ohlcv", "30s") is False
    assert _should_cache_series("ohlcv", "1m") is True
    assert _should_cache_series("ohlcv", "1d") is True
    assert _should_cache_series("quotes", None) is False
    assert _should_cache_series("trades", None) is False

    store.write(k_1s, _bar_rows(day1, 5, NS, price=10.0), fetched=[(day1, day1 + DAY_NS)], source="s1")
    store.write(k_1m, _bar_rows(day1, 5, 60 * NS, price=20.0), fetched=[(day1, day1 + DAY_NS)], source="s1")

    # Reading 1s MUST NOT pollute _tables LRU cache; reading 1m MUST enter _tables.
    assert len(store.read(k_1s)["time"]) == 5
    assert len(store.last_rows(k_1s, None, 3)["time"]) == 3
    assert len(store._tables) == 0
    assert len(store.read(k_1m)["time"]) == 5
    assert len(store._tables) == 1

    # lock_many acquires locks in canonical order regardless of argument order.
    k_a = SeriesKey("vi2_a", "ohlcv", "last", "regular", "1d")
    k_b = SeriesKey("vi2_b", "ohlcv", "last", "regular", "1d")
    acquired: list[SeriesKey] = []
    orig_lock = store.lock

    def _trace_lock(key: SeriesKey):
        acquired.append(key)
        return orig_lock(key)

    monkeypatch.setattr(store, "lock", _trace_lock)
    with store.lock_many(k_b, k_a, k_b):
        pass
    assert acquired == [k_a, k_b]
    monkeypatch.setattr(store, "lock", orig_lock)

    # _copy_series_files_into must NOT hold self._pins while unlinking existing files.
    src_dir = tmp_path / "copy_src"
    dst_dir = tmp_path / "copy_dst"
    src_dir.mkdir()
    dst_dir.mkdir()
    (src_dir / "data.bin").write_bytes(b"new")
    (dst_dir / "data.bin").write_bytes(b"old")
    pins_locked_during_patiently: list[bool] = []
    import modules.market.backend.store as store_mod

    orig_patiently = store_mod._patiently

    def _check_pins(fn, *args, **kwargs):
        pins_locked_during_patiently.append(store._pins.locked())
        return orig_patiently(fn, *args, **kwargs)

    monkeypatch.setattr(store_mod, "_patiently", _check_pins)
    store._copy_series_files_into(src_dir, dst_dir, pointer=None)
    assert pins_locked_during_patiently == [False]
    assert (dst_dir / "data.bin").read_bytes() == b"new"

    # store.pin context manager pins and unpins cleanly.
    with store.pin(k_1m) as (ptr, paths):
        assert ptr is not None and len(paths) == 1
        assert store._reading.get(paths[0], 0) == 1
    assert paths[0] not in store._reading

    # bars.divides strictly isolates sub-minute vs >= 1m via vocabulary.identity.timeframe_divides.
    assert bars.divides("1s", "5s", "XNYS") is True
    assert bars.divides("1s", "1m", "XNYS") is False
    assert bars.divides("1m", "1d", "24_7") is True
    assert bars.divides("1m", "1d", "XNYS") is False


def test_downloads_funds_effect_branch_and_inspect_resume_remaining(tmp_path: Path):
    async def scenario():
        day1 = ns_of_date("2025-01-02")
        paid_src = _StubSource(
            "usage_paid",
            name="UsagePaid",
            paid=True,
            usage_billed=True,
            credentials="required",
            key_configured=True,
            cost_usd=2.50,
            coverage_rows=[{
                "kind": "bars",
                "scope": {"markets": ["US"], "assetClasses": ["equity"]},
                "periods": [{"timeframe": "1s", "depth": "2020-01-01", "requestRows": 86400}],
            }],
        )
        market = Market(None, tmp_path / "mkt", sources=[paid_src])
        try:
            await market.start(load_catalogs=False)
            rec_a = _listing(market, "US", "AAPL", name="Apple", asset_class="equity", calendar_id="XNYS")
            rec_b = _listing(market, "US", "MSFT", name="Microsoft", asset_class="equity", calendar_id="XNYS")

            params = await market.public.fetch_request({
                "symbols": ["AAPL", "MSFT"],
                "data": [{"kind": "bars", "timeframe": "1s"}],
                "start": "2025-01-02",
                "end": "2025-01-03",
                "billing": "paid",
                "maxCostUsd": 5.0,
            })
            job = await market.jobs.prepare(params, market.jobs.key(params), workspace_id="ws1")
            # Mark first item done so inspect_resume must estimate ONLY remaining item (rec_b)!
            job.record["items"][0]["state"] = "done"
            job.record["state"] = "interrupted"
            job.record["interruption"] = "workspace_closed"
            market.jobs.jobs[job.id] = job
            assert rec_a["instrumentId"] != rec_b["instrumentId"] and day1 > 0

            inspected = await market.public.downloads(
                {"operation": {"op": "inspect_resume", "jobId": job.id}},
                "ws1",
            )
            model = DownloadResumeInspection.model_validate(inspected)
            assert model.done == 1
            assert model.total == 2
            assert model.remainingSeries == 1
            assert model.billing == "paid"
            assert model.estimatedCostUsd == pytest.approx(2.50)
            assert paid_src.cost_calls == 1  # only the remaining unfinished item was quoted

            # Generated contract must declare funds effect on resume_paid and NOT on resume.
            contract = json.loads(
                (Path(__file__).parents[3] / "modules" / "market" / "public" / "contract.json").read_text(encoding="utf-8")
            )
            dl_action = contract["actions"]["downloads"]
            branches = dl_action["effectBranches"]["branches"]
            assert branches["resume"]["effects"] == ["write", "external"]
            assert branches["resume_paid"]["effects"] == ["write", "external", "funds"]
            assert branches["inspect_resume"]["effects"] == ["read", "external"]
        finally:
            await market.close()

    _run(scenario())


def test_export_layout_read_coverage_capabilities_and_library_eligible_sources(tmp_path: Path):
    async def scenario():
        day1 = ns_of_date("2025-01-02")
        free_us_hk = _StubSource(
            "free_eq",
            name="FreeEquity",
            coverage_rows=[{
                "kind": "bars",
                "scope": {"markets": ["US", "HK"], "assetClasses": ["equity"]},
                "periods": [
                    {"timeframe": "1m", "depth": "P30D", "requestRows": 1000},
                    {"timeframe": "1d", "depth": "2010-01-01", "requestRows": 10000},
                ],
            }],
        )
        alt_us = _StubSource(
            "alt_us",
            name="AltUS",
            paid=True,
            credentials="required",
            key_configured=True,
            coverage_rows=[{
                "kind": "bars",
                "scope": {"markets": ["US"], "assetClasses": ["equity"]},
                "periods": [
                    {"timeframe": "1d", "depth": "2000-01-01", "requestRows": 10000},
                ],
            }],
        )
        fx_tick = _StubSource(
            "fx_tick",
            name="FxTick",
            coverage_rows=[
                {
                    "kind": "bars",
                    "scope": {"markets": ["FX"], "assetClasses": ["precious_metal"]},
                    "periods": [
                        {"timeframe": "1s", "depth": "2020-01-01", "requestRows": 86400},
                        {"timeframe": "1m", "depth": "2020-01-01", "requestRows": 1440},
                        {"timeframe": "1d", "depth": "2020-01-01", "requestRows": 365},
                    ],
                },
                {
                    "kind": "quotes",
                    "scope": {"markets": ["FX"], "assetClasses": ["precious_metal"]},
                    "periods": [{"timeframe": "1m", "depth": "2020-01-01", "requestRows": 100000}],
                },
            ],
        )
        market = Market(None, tmp_path / "mkt", sources=[free_us_hk, alt_us, fx_tick])
        try:
            await market.start(load_catalogs=False)
            us_rec = _listing(market, "US", "AAPL", name="Apple", asset_class="equity", calendar_id="XNYS")
            hk_rec = _listing(market, "HK", "0700.HK", name="Tencent", asset_class="equity", calendar_id="XHKG")
            fx_rec = _listing(
                market, "FX", "XAUUSD", name="Gold", asset_class="precious_metal", calendar_id="FX_24_5"
            )

            # 1) read_coverage top-level structured capabilities summary.
            cov_res = await market.public.coverage({
                "symbols": [us_rec["instrumentId"], hk_rec["instrumentId"], fx_rec["instrumentId"]],
                "limit": 200,
            })
            validated_cov = CoverageResult.model_validate(cov_res)
            assert validated_cov.capabilities is not None
            us_cap = validated_cov.capabilities[us_rec["instrumentId"]]
            hk_cap = validated_cov.capabilities[hk_rec["instrumentId"]]
            fx_cap = validated_cov.capabilities[fx_rec["instrumentId"]]

            assert us_cap.supportsSubMinute is False
            assert us_cap.supportsFootprint is True
            assert "1d" in us_cap.barTimeframes and "1m" in us_cap.barTimeframes

            # HK stocks have no trades/orderflow -> supportsFootprint MUST be False.
            assert hk_cap.supportsFootprint is False
            assert hk_cap.supportsTradesHistory is False
            assert hk_cap.supportsSubMinute is False

            # FX XAUUSD with tick quotes + 1s bars -> sub-minute + quotes history enabled.
            assert fx_cap.supportsSubMinute is True
            assert fx_cap.subMinuteTimeframes == ["1s", "5s", "15s", "30s"]
            assert fx_cap.supportsQuotesHistory is True
            assert fx_cap.supportsTradesHistory is False

            # 2) Store 1d US bars & 1s FX bars & quotes -> verify library eligibleSources & ExportFile.layout.
            s_us_1d = ohlcv_series(MarketInstrument.from_wire(us_rec), "1d", adjustment="raw")
            k_us_1d = SeriesKey(us_rec["instrumentId"], "ohlcv", "last", s_us_1d.sessionScope, "1d")
            market.store.write(k_us_1d, _bar_rows(day1, 3, DAY_NS, price=150.0), fetched=[(day1, day1 + 3 * DAY_NS)], source="free_eq")

            s_fx_1s = ohlcv_series(MarketInstrument.from_wire(fx_rec), "1s", adjustment="raw")
            k_fx_1s = SeriesKey(fx_rec["instrumentId"], "ohlcv", "last", s_fx_1s.sessionScope, "1s")
            market.store.write(k_fx_1s, _bar_rows(day1, 5, NS, price=2600.0), fetched=[(day1, day1 + DAY_NS)], source="fx_tick")

            s_fx_q = market_data_series(MarketInstrument.from_wire(fx_rec), "quotes")
            k_fx_q = SeriesKey(fx_rec["instrumentId"], "quotes", "last", s_fx_q.sessionScope, None)
            market.store.write(
                k_fx_q,
                {
                    "time": np.array([day1 + 100, day1 + 200], dtype=np.int64),
                    "bid": np.array([2600.0, 2600.1], dtype=np.float64),
                    "ask": np.array([2600.2, 2600.3], dtype=np.float64),
                    "flags": np.array([6, 6], dtype=np.int32),
                },
                fetched=[(day1, day1 + DAY_NS)],
                source="fx_tick",
            )

            # Library view exposes eligibleSources computed by Registry/divisibility.
            lib_view = market.panel.library_view()
            by_id = {d["id"]: d for d in lib_view["datasets"]}
            us_eligible = [s["sourceId"] for s in by_id["US|ohlcv|1d"]["eligibleSources"]]
            assert us_eligible == ["alt_us", "free_eq"]  # paid subscription ranks above free

            # Export raw_partition (quotes & 1s) vs canonical_long (1d).
            call = SimpleNamespace(workspace_id="ws1", progress=None)
            exp_1d = await market.public.export(
                {"series": [{"instrumentId": us_rec["instrumentId"], "series": s_us_1d.to_dict()}], "fill": "none"},
                call,
            )
            m_1d = ExportResult.model_validate(exp_1d)
            assert len(m_1d.files) == 1
            assert m_1d.files[0].layout == "canonical_long"

            exp_1s = await market.public.export(
                {"series": [{"instrumentId": fx_rec["instrumentId"], "series": s_fx_1s.to_dict()}], "fill": "none"},
                call,
            )
            m_1s = ExportResult.model_validate(exp_1s)
            assert len(m_1s.files) == 1
            assert m_1s.files[0].layout == "raw_partition"
            assert m_1s.files[0].instrumentId == fx_rec["instrumentId"]
            assert m_1s.files[0].timeframe == "1s"
            assert m_1s.files[0].timeUnit == "ns"

            exp_q = await market.public.export(
                {"series": [{"instrumentId": fx_rec["instrumentId"], "series": s_fx_q.to_dict()}], "fill": "none"},
                call,
            )
            m_q = ExportResult.model_validate(exp_q)
            assert len(m_q.files) == 1
            assert m_q.files[0].layout == "raw_partition"
            assert m_q.files[0].instrumentId == fx_rec["instrumentId"]
            assert m_q.files[0].timeframe is None
            assert m_q.files[0].timeUnit == "ns"
        finally:
            await market.close()

    _run(scenario())


def test_data_composition_immutable_plan_billing_policy_and_unified_remedy(tmp_path: Path, monkeypatch):
    # 1) True composition: Data inherits directly from object (zero Mixins) and routing has no global BILLING ContextVar.
    assert Data.__mro__ == (Data, object)
    assert not hasattr(routing, "BILLING")

    manifest = json.loads(
        (Path(__file__).parents[3] / "modules" / "market" / "talyx.module.json").read_text(encoding="utf-8")
    )
    allowed_confirm_props = set(manifest["views"]["fetch_confirm"]["props"]["properties"].keys())

    async def scenario():
        day1 = ns_of_date("2025-01-02")
        free_src = _StubSource(
            "free_eq",
            name="FreeEquity",
            coverage_rows=[{
                "kind": "bars",
                "scope": {"markets": ["US"], "assetClasses": ["equity"]},
                "periods": [{"timeframe": "1d", "depth": "2020-01-01", "requestRows": 1000}],
            }],
        )
        paid_src = _StubSource(
            "usage_paid",
            name="UsagePaid",
            paid=True,
            usage_billed=True,
            credentials="required",
            key_configured=True,
            cost_usd=1.25,
            coverage_rows=[{
                "kind": "bars",
                "scope": {"markets": ["US"], "assetClasses": ["equity"]},
                "periods": [{"timeframe": "1d", "depth": "2010-01-01", "requestRows": 1000}],
            }],
        )
        alt_src = _StubSource(
            "alt_eq",
            name="AltEquity",
            coverage_rows=[{
                "kind": "bars",
                "scope": {"markets": ["US"], "assetClasses": ["equity"]},
                "periods": [{"timeframe": "1d", "depth": "2010-01-01", "requestRows": 1000}],
            }],
        )
        market = Market(None, tmp_path / "mkt", sources=[free_src, paid_src, alt_src])
        try:
            await market.start(load_catalogs=False)
            assert isinstance(market.data.planner, Planner)
            assert isinstance(market.data.fetcher, ArchiveFetcher)
            assert isinstance(market.data.renderer, SeriesRenderer)

            rec = _listing(market, "US", "AAPL", name="Apple", asset_class="equity", calendar_id="XNYS")
            s1d = ohlcv_series(MarketInstrument.from_wire(rec), "1d", adjustment="raw")

            # 2) Immutable FetchPlan with paid_tier, base_period, depth_conflict.
            plan_paid = market.data.plan(rec, s1d, day1, source_override="usage_paid")
            assert isinstance(plan_paid, FetchPlan)
            assert plan_paid.paid_tier is True
            assert plan_paid.base_period == plan_paid.period
            assert plan_paid.depth_conflict is None
            with pytest.raises(dataclasses.FrozenInstanceError):
                plan_paid.source_id = "free_eq"  # type: ignore[misc]

            # 3) Unified payment_required Remedy across ArchiveFetcher, DatabentoSource, and Jobs.
            with pytest.raises(MarketError) as fill_402:
                await market.data.fill(plan_paid, day1, day1 + 2 * DAY_NS, billing=FREE_BILLING)
            assert fill_402.value.code == "payment_required" and fill_402.value.status == 402
            fill_remedy = fill_402.value.problem()["remedy"]

            from modules.market.backend.sources.databento import DatabentoSource

            db = DatabentoSource(market)
            with pytest.raises(MarketError) as db_402:
                await db.history("databento", Target(rec, []), "bars", "1d", "last", day1, day1 + 2 * DAY_NS, billing=FREE_BILLING)
            db_remedy = db_402.value.problem()["remedy"]

            job_params = await market.public.fetch_request({
                "symbols": ["AAPL"],
                "data": [{"kind": "bars", "timeframe": "1d"}],
                "start": "2025-01-02",
                "end": "2025-01-03",
                "source": "usage_paid",
                "billing": "free",
            })
            job = await market.jobs.prepare(job_params, market.jobs.key(job_params), workspace_id="ws1")
            jobs_remedy = market.jobs.estimate_details(job)["remedy"]

            for rem in (fill_remedy, db_remedy, jobs_remedy):
                assert rem is not None
                Remedy.model_validate(rem)
                assert rem["action"] == "market.fetch"
                assert rem["view"] == "market.fetch_confirm"
                parsed_fetch = Fetch.model_validate(rem["input"])
                assert parsed_fetch.billing == "paid"
                assert set(rem["props"].keys()) <= allowed_confirm_props

            # Explicit PAID_BILLING succeeds and flows through Registry.call -> Source.history.
            paid_src.rows_by_call.append(_bar_rows(day1, 1, DAY_NS, price=210.0))
            res_paid = await market.data.fill(plan_paid, day1, day1 + DAY_NS, billing=PAID_BILLING)
            assert res_paid.state == "done"
            assert paid_src.observed_billing == ["paid"]

            # 4) source_override on an existing cache: replace_source=False raises conflict; replace_source=True streams via begin_replace.
            with pytest.raises(MarketError) as conflict_exc:
                market.data.plan(rec, s1d, day1, source_override="alt_eq", replace_source=False)
            assert conflict_exc.value.code == "conflict"

            plan_rep = market.data.plan(rec, s1d, day1, source_override="alt_eq", replace_source=True)
            assert plan_rep.replace_source == "usage_paid"
            begin_calls: list[tuple[SeriesKey, str]] = []
            orig_begin = market.store.begin_replace

            def _spy_begin(key: SeriesKey, source: str):
                begin_calls.append((key, source))
                return orig_begin(key, source)

            monkeypatch.setattr(market.store, "begin_replace", _spy_begin)
            alt_src.rows_by_call.append(_bar_rows(day1, 1, DAY_NS, price=225.0))
            rep_res = await market.data.fill(plan_rep, day1, day1 + DAY_NS, billing=FREE_BILLING)
            assert rep_res.state == "done"
            assert begin_calls == [(plan_rep.key, "alt_eq")]
            assert market.store.pointer(plan_rep.key)["source"] == "alt_eq"
            assert market.store.read(plan_rep.key)["open"][0] == pytest.approx(225.0)
        finally:
            await market.close()

    _run(scenario())


def test_admin_switch_uses_planner_and_streaming_replace_series(tmp_path: Path, monkeypatch):
    async def scenario():
        day1 = ns_of_date("2025-01-02")
        day2 = ns_of_date("2025-01-03")
        src_old = _StubSource(
            "free_old",
            name="FreeOld",
            coverage_rows=[{
                "kind": "bars",
                "scope": {"markets": ["US"], "assetClasses": ["equity"]},
                "periods": [{"timeframe": "1d", "depth": "2020-01-01", "requestRows": 1000}],
            }],
        )
        src_new = _StubSource(
            "paid_sub",
            name="PaidSub",
            paid=True,
            credentials="required",
            key_configured=True,
            coverage_rows=[{
                "kind": "bars",
                "scope": {"markets": ["US"], "assetClasses": ["equity"]},
                "periods": [{"timeframe": "1d", "depth": "2010-01-01", "requestRows": 1000}],
            }],
        )
        market = Market(None, tmp_path / "mkt", sources=[src_old, src_new])
        try:
            await market.start(load_catalogs=False)
            rec = _listing(market, "US", "MSFT", name="Microsoft", asset_class="equity", calendar_id="XNYS")
            s1d = ohlcv_series(MarketInstrument.from_wire(rec), "1d", adjustment="raw")
            key = SeriesKey(rec["instrumentId"], "ohlcv", "last", s1d.sessionScope, "1d")
            market.store.write(
                key,
                _bar_rows(day1, 2, DAY_NS, price=300.0),
                fetched=[(day1, day2 + DAY_NS)],
                source="free_old",
            )

            moves = market.admin.moves()
            assert len(moves) == 1 and moves[0][2:] == ("free_old", "paid_sub")

            begin_calls: list[str] = []
            orig_begin = market.store.begin_replace

            def _spy_begin(k: SeriesKey, source: str):
                begin_calls.append(source)
                return orig_begin(k, source)

            monkeypatch.setattr(market.store, "begin_replace", _spy_begin)

            # Insufficient overlap (1 of 2 days = 50% < 98%) aborts cleanly and keeps free_old intact.
            src_new.rows_by_call.append(_bar_rows(day1, 1, DAY_NS, price=310.0))
            res_low = await market.admin.switch()
            assert res_low == []
            assert begin_calls == ["paid_sub"]
            assert market.store.pointer(key)["source"] == "free_old"

            # Full overlap (2 of 2 days = 100% >= 98%) swaps atomically via streaming begin_replace.
            src_new.rows_by_call.append(_bar_rows(day1, 2, DAY_NS, price=320.0))
            res_ok = await market.admin.switch()
            assert len(res_ok) == 1 and res_ok[0]["from"] == "free_old" and res_ok[0]["to"] == "paid_sub"
            assert res_ok[0]["problem"] is None
            assert market.store.pointer(key)["source"] == "paid_sub"
            assert market.store.read(key)["open"][0] == pytest.approx(320.0)
        finally:
            await market.close()

    _run(scenario())


def test_declarative_source_hooks_and_hf_infrastructure(tmp_path: Path):
    # 1) Declarative Source hooks across official subclasses.
    from modules.market.backend.sources.alpaca import AlpacaSource
    from modules.market.backend.sources.baostock import BaostockSource
    from modules.market.backend.sources.crypto import CryptoSource
    from modules.market.backend.sources.databento import DatabentoSource
    from modules.market.backend.sources.mt5 import Mt5Source
    from modules.market.backend.sources.precious import DukascopySource
    from modules.market.backend.sources.sina import SinaSource
    from modules.market.backend.sources.tardis import TardisSource
    from modules.market.backend.sources.tencent import TencentSource
    from modules.market.backend.sources.tushare import TushareSource
    from modules.market.backend.sources.yahoo import YahooSource

    dummy_mkt = SimpleNamespace(egress=None, root=tmp_path)
    crypto = CryptoSource(dummy_mkt)
    assert crypto.rate_limit_scope("binance", {"marketType": "spot", "contractOrientation": "none"}) == "spot"
    assert crypto.rate_limit_scope("binance", {"marketType": "swap", "contractOrientation": "inverse"}) == "futures/cm"
    assert crypto.rate_limit_scope("binance", {"marketType": "swap", "contractOrientation": "linear"}) == "futures/um"
    assert crypto.rate_limit_scope("okx", {"marketType": "swap"}) == "default"
    assert crypto.archive_settle_rules("coinbase", "1m").always_provisional is True
    assert crypto.archive_settle_rules("binance", "1m").always_provisional is False

    duka = DukascopySource(dummy_mkt)
    duka_rule = duka.archive_settle_rules("dukascopy", "1s")
    assert duka_rule.always_provisional is True and duka_rule.settle_delay_after_utc_day_ns == 2 * 3600 * NS

    tencent = TencentSource(dummy_mkt)
    assert tencent.supports_historical_download("tencent", {"venueId": "CN"}, "trades") is False
    assert tencent.supports_historical_download("tencent", {"venueId": "CN"}, "quotes") is True

    tardis = TardisSource(dummy_mkt)
    assert tardis.depth_label_override("tardis", "trades") is not None
    tardis.key_configured = True
    assert tardis.depth_label_override("tardis", "trades") is None

    assert Mt5Source.status_detail_key == "mt5"
    for cls in (SinaSource, BaostockSource, TushareSource, YahooSource, AlpacaSource, DatabentoSource, DukascopySource, Mt5Source):
        assert cls.estimated_rows_per_sec > 0

    # 2) BoundedSubscriberQueue & BoundedFanoutHub backpressure (drop_oldest & coalesce_latest) preserving control events.
    async def _test_fanout():
        q_drop = BoundedSubscriberQueue(maxsize=2, policy="drop_oldest")
        q_drop.put_nowait({"type": "subscribed"})
        q_drop.put_nowait({"type": "trades", "seq": 1})
        q_drop.put_nowait({"type": "trades", "seq": 2})
        q_drop.put_nowait({"type": "trades", "seq": 3})
        assert q_drop.dropped == 2
        assert await q_drop.get() == {"type": "subscribed"}  # control event never dropped
        assert await q_drop.get() == {"type": "trades", "seq": 3}

        q_coal = BoundedSubscriberQueue(maxsize=4, policy="coalesce_latest")
        q_coal.put_nowait({"type": "subscribed"})
        q_coal.put_nowait({"type": "ticker", "seq": 1})
        q_coal.put_nowait({"type": "ticker", "seq": 2})
        q_coal.put_nowait({"type": "ticker", "seq": 3})
        q_coal.put_nowait(CLOSED)
        assert q_coal.dropped == 2
        assert await q_coal.get() == {"type": "subscribed"}
        assert await q_coal.get() == {"type": "ticker", "seq": 3}
        assert await q_coal.get() is CLOSED

        hub = BoundedFanoutHub(maxsize=2, policy="drop_oldest")
        s1 = hub.subscribe("k1")
        s2 = hub.subscribe("k1")
        hub.broadcast("k1", {"type": "trades", "seq": 1})
        hub.broadcast("k1", {"type": "trades", "seq": 2})
        hub.broadcast("k1", {"type": "trades", "seq": 3})
        assert s1.qsize() == 2 and s2.qsize() == 2 and s1.dropped == 1
        hub.close_key("k1")
        assert s1.qsize() == 2 and s1.dropped == 2
        items_s1 = [await s1.get(), await s1.get()]
        assert items_s1 == [{"type": "trades", "seq": 3}, CLOSED]

    _run(_test_fanout())

    # 3) ChunkedGzipLineStreamer handles multi-member gzip across tiny chunks and detects truncation.
    gz_multi = gzip.compress(b"a,1\nb,2\n") + gzip.compress(b"c,3\nd,4\n")
    lines: list[str] = []
    streamer = ChunkedGzipLineStreamer(lambda raw: lines.append(raw.decode("utf-8")), auto_detect_gzip=True)
    for i in range(0, len(gz_multi), 7):
        streamer.feed(gz_multi[i : i + 7])
    streamer.finish()
    assert lines == ["a,1", "b,2", "c,3", "d,4"]

    trunc_lines: list[bytes] = []
    trunc = ChunkedGzipLineStreamer(trunc_lines.append, auto_detect_gzip=True)
    trunc.feed(gz_multi[:-5])
    with pytest.raises(zlib.error):
        trunc.finish()

    # 4) cleanup_source_tmp_dirs cleans orphan gate-spill & mt5-ipc directories.
    for sub in ("gate-spill", "mt5-ipc"):
        d = tmp_path / "tmp" / sub
        d.mkdir(parents=True)
        (d / "orphan.tmp").write_bytes(b"stale")
    cleaned = cleanup_source_tmp_dirs(tmp_path)
    assert cleaned == 2
    assert not (tmp_path / "tmp" / "gate-spill" / "orphan.tmp").exists()
    assert not (tmp_path / "tmp" / "mt5-ipc" / "orphan.tmp").exists()

    # 5) _ManagedSpillCache evicts by TTL and max_entries and runs cleanup() on clear().
    cleaned_spills: list[str] = []

    class _FakeSpill:
        def __init__(self, label: str):
            self.label = label

        def cleanup(self) -> None:
            cleaned_spills.append(self.label)

    cache = _ManagedSpillCache(ttl_seconds=10.0, max_entries=2)
    s1_spill, s2_spill, s3_spill = _FakeSpill("s1"), _FakeSpill("s2"), _FakeSpill("s3")
    k1 = ("spot", "BTC_USDT", "1s", 1)
    k2 = ("spot", "ETH_USDT", "1s", 1)
    k3 = ("spot", "SOL_USDT", "1s", 1)
    cache.put(k1, s1_spill, 10, now_mono=100.0)
    cache.put(k2, s2_spill, 20, now_mono=102.0)
    assert cache.get(k1, now_mono=103.0) == (s1_spill, 10)  # promotes k1 to MRU
    cache.put(k3, s3_spill, 30, now_mono=104.0)  # max_entries=2 evicts LRU (k2)
    assert cleaned_spills == ["s2"] and len(cache) == 2
    assert cache.get(k1, now_mono=120.0) is None  # TTL expired for k1 & k3
    assert set(cleaned_spills) == {"s1", "s2", "s3"}
    cache.put(k1, _FakeSpill("s4"), 40, now_mono=121.0)
    cache.clear()
    assert "s4" in cleaned_spills and len(cache) == 0
