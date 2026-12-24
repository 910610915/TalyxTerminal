"""D1 Wave 1: Market Multi-Source Base + SEC EDGAR v2 + Screener Cutover unit tests.

Covers all Wave 1 completion criteria:
1. Multi-source `(instrumentId, sourceId)` coexistence for `financials` & `shares`, `pitMode` routing
   (`strict` vs `statutory_lag`), rejection of non-PIT/non-statutory sources, `jobs.py` explicit source
   & `estimate_fetch` per-source accounting, and 24-hour cooldown refresh in `Research._doc`.
2. End-of-day `23:59:59.999999999` `knownAt` normalization preventing same-day announcement lookahead.
3. SEC EDGAR v2 + `financials_norm.py`:
   - `COST` 52/53-week `[83, 167, 251, 363, 370]` date-chaining producing all 29 standard stored metrics;
   - Comparative-period deduplication + `10-K/A` restatement `includeRevisions=True` vs `False`;
   - `BABA` 20-F dual-currency CNY+USD functional currency lock, `reportingCadence="annual"`, and `adrGuard`;
   - `JPM` bank `NaN` handling and `droppedMissingKnownAt` tracking;
   - Reusable `YTD -> FQ/TTM` engine (`derive_ytd_series`) and split-safe `eps_ttm` / `eps_yoy`.
4. Dynamic valuation engine (`financials_eval.py`):
   - Causal split-forward shares (10-for-1 split continuity on ex-date);
   - Split-adjusted 365-day `dividend_yield` (and fallback to `dividends_paid_ttm / market_cap`);
   - Stale decay boundaries (`195/230d` quarterly & `400/510d` annual);
   - Cross-currency FX graceful degradation in Market Screener.
5. `ResearchFile` Parquet 11-column schema + `b"talyx.research.meta"` KV metadata round-trip, `scope`
   auto-widening when `raw:*` requested, and 60-second `fill_too_large` guard on `read_research(fill="await")`.
6. `Module.data_format(9)` upgrade & `migration.py` `post_import` (purges legacy v8 financials, migrates
   single-key `shares`, rebuilds `merged/`, preserves user bars, watchlists, and saved screens).
7. Screener cutover (crypto `market_cap` intact, equity 37 metrics via `financials_eval`, live vs historical
   `pitMode` defaults, legacy saved user screen `roe > 15 -> roe_ttm > 0.15` conversion + `migrationNote`).
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from talyx_sdk.errors import ContractError

from modules.market.backend import entry as market_entry
from modules.market.backend import migration as market_migration
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns, ns_of_date
from modules.market.backend.financials_eval import (
    CashDividendEvent,
    ShareObservation,
    SplitEvent,
    compute_dynamic_valuations,
    effective_pit_shares,
    is_stale,
    trailing_split_adjusted_dividends,
)
from modules.market.backend.financials_norm import (
    CANONICAL_VERSION,
    STANDARD_FINANCIAL_METRICS,
    STANDARD_STORED_METRICS,
    STANDARD_STORED_SET,
    DerivedPoint,
    ResearchPayload,
    YtdPoint,
    compute_yoy_series,
    derive_ytd_series,
    local_day_end_ns,
    market_timezone,
    normalize_known_at_ns,
)
from modules.market.backend.public_results import ResearchFile
from modules.market.backend.research import doc_key
from modules.market.backend.sources.base import Source, coverage, row
from modules.market.backend.sources.sec import parse_company_facts
from modules.market.backend.store import DocumentStore, SeriesKey
from modules.market.backend.workspace_store import WorkspaceStore


def _run(coro):
    return asyncio.run(coro)


def _rows_as_dicts(res: dict[str, Any]) -> list[dict[str, Any]]:
    names = [c["name"] for c in res["columns"]]
    return [dict(zip(names, r, strict=True)) for r in res["rows"]]


def _register_equity(market: Market, mkt: str, code: str, name: str, currency: str, cal: str) -> str:
    return market.identity.upsert_listings(
        mkt,
        [{"code": code, "name": name, "assetClass": "equity", "currency": currency, "calendarId": cal}],
        source="test",
    )[0]


def _write_daily_bar(market: Market, inst_id: str, day_str: str, close: float) -> int:
    t0 = ns_of_date(day_str)
    key = SeriesKey(inst_id, "ohlcv", "last", "regular", "1d")
    market.store.write(
        key,
        {
            "time": np.asarray([t0], dtype=np.int64),
            "close_time": np.asarray([t0 + DAY_NS - 1], dtype=np.int64),
            "open": np.asarray([close], dtype=np.float64),
            "high": np.asarray([close], dtype=np.float64),
            "low": np.asarray([close], dtype=np.float64),
            "close": np.asarray([close], dtype=np.float64),
            "volume": np.asarray([100_000.0], dtype=np.float64),
            "turnover": np.asarray([close * 100_000.0], dtype=np.float64),
        },
        source="test",
    )
    return t0


class _StubFinancialSource(Source):
    """Minimal configurable Source stub for multi-source PIT/cooldown/jobs testing."""

    def __init__(
        self,
        source_id: str,
        *,
        market_code: str,
        point_in_time: bool,
        statutory_lag: bool = False,
        paid: bool = False,
        completeness: str = "full",
        value: float = 0.25,
        shares_val: float = 100_000_000.0,
        seconds_per_inst: float = 0.5,
        use_parts: bool = False,
    ):
        self.id = source_id
        self.descriptor = {
            "name": source_id,
            "sourceIds": [source_id],
            "kinds": ["financials", "shares"],
            "assetClasses": ["equity"],
            "credentials": "none",
            "paid": paid,
            "supports": ["research"],
            "settings": [],
        }
        self.settings: dict[str, Any] = {}
        self.key_configured = paid
        self.configured_secrets: set[str] = set()
        self.secret_digest = None
        self.market_code = market_code
        self.point_in_time = point_in_time
        self.statutory_lag = statutory_lag
        self.completeness = completeness
        self.value = value
        self.shares_val = shares_val
        self.use_parts = use_parts
        self.research_seconds_per_instrument = {"financials": seconds_per_inst, "shares": seconds_per_inst}
        self.calls: list[tuple[str, str]] = []

    async def describe(self, source_id: str) -> dict:
        return coverage(
            [
                row(
                    {"markets": [self.market_code], "assetClasses": ["equity"]},
                    "financials",
                    point_in_time=self.point_in_time,
                    statutory_lag=self.statutory_lag,
                    completeness=self.completeness,
                ),
                row(
                    {"markets": [self.market_code], "assetClasses": ["equity"]},
                    "shares",
                    point_in_time=self.point_in_time,
                    statutory_lag=self.statutory_lag,
                ),
            ],
            concurrency=2,
            rpm=600,
        )

    def research_parts(self, source_id, target, kind, start, end):
        if not self.use_parts:
            return None
        return ["2025Q1", "2025Q2"]

    def _payload(self, kind: str) -> Any:
        p_end = str(ns_of_date("2025-03-31"))
        k_at = str(normalize_known_at_ns("2025-04-20", market_timezone(self.market_code)))
        if kind == "financials":
            return ResearchPayload(
                rows=[
                    {
                        "metric": "roe_ttm",
                        "periodEnd": p_end,
                        "periodKind": "TTM",
                        "value": str(self.value),
                        "unit": "ratio",
                        "currency": None,
                        "knownAt": k_at,
                        "revision": 0,
                        "scope": "standard",
                    },
                    {
                        "metric": f"raw:{self.id}:roe_src",
                        "periodEnd": p_end,
                        "periodKind": "TTM",
                        "value": str(self.value),
                        "unit": "ratio",
                        "currency": None,
                        "knownAt": k_at,
                        "revision": 0,
                        "scope": "raw",
                    },
                ],
                meta={
                    "canonicalVersion": CANONICAL_VERSION,
                    "pointInTime": self.point_in_time,
                    "statutoryLag": self.statutory_lag,
                    "filingDateMode": "strict" if self.point_in_time else "statutory_lag",
                    "reportingCadence": "quarterly",
                },
            )
        if kind == "shares":
            return [
                {
                    "date": p_end,
                    "shares": str(int(self.shares_val)),
                    "kind": "outstanding",
                    "knownAt": k_at,
                }
            ]
        return []

    async def research(self, source_id, target, kind):
        self.calls.append((kind, target.instrument["instrumentId"]))
        return self._payload(kind)

    async def research_part(self, source_id, target, kind, part):
        self.calls.append((f"{kind}:{part}", target.instrument["instrumentId"]))
        return self._payload(kind)


# ── 1. Multi-Source Coexistence, PIT Routing, Jobs & 24h Cooldown ────────────


def test_multi_source_coexistence_pit_routing_and_jobs(tmp_path: Path):
    async def scenario():
        bs = _StubFinancialSource("baostock", market_code="CN", point_in_time=True, statutory_lag=False, completeness="partial", value=0.18, seconds_per_inst=2.0, use_parts=True)
        em = _StubFinancialSource("eastmoney", market_code="CN", point_in_time=False, statutory_lag=True, completeness="full", value=0.22, seconds_per_inst=1.5)
        ts = _StubFinancialSource("tushare", market_code="CN", point_in_time=True, statutory_lag=False, paid=True, completeness="full", value=0.25, seconds_per_inst=0.4)
        yf = _StubFinancialSource("yfinance", market_code="CN", point_in_time=False, statutory_lag=False, value=0.99)
        sec = _StubFinancialSource("sec", market_code="US", point_in_time=True, value=0.30, seconds_per_inst=0.5)
        sh = _StubFinancialSource("sharadar", market_code="US", point_in_time=True, paid=True, value=0.35, seconds_per_inst=0.2)

        market = Market(None, tmp_path / "m", sources=[bs, em, yf, sec, sh])
        await market.start(load_catalogs=False)
        try:
            cn_id = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG")
            us_id = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            cn_rec = market.identity.record(cn_id)
            us_rec = market.identity.record(us_id)
            assert cn_rec is not None and us_rec is not None

            # Ranking rules: CN without tushare -> strict=[baostock], statutory_lag=[eastmoney, baostock]
            assert market.research.source_for(cn_rec, "financials", pit_mode="strict") == "baostock"
            assert market.research.source_for(cn_rec, "financials", pit_mode="statutory_lag") == "eastmoney"
            # US: sharadar > sec in both modes
            assert market.research.source_for(us_rec, "financials", pit_mode="strict") == "sharadar"
            assert market.research.source_for(us_rec, "financials", pit_mode="statutory_lag") == "sharadar"

            # Reject pointInTime=False & statutoryLag=False source for financials
            with pytest.raises(MarketError) as err_yf_strict:
                market.research.source_for(cn_rec, "financials", pit_mode="strict", source="yfinance")
            assert err_yf_strict.value.code == "unsupported"
            with pytest.raises(MarketError) as err_yf_lag:
                market.research.source_for(cn_rec, "financials", pit_mode="statutory_lag", source="yfinance")
            assert err_yf_lag.value.code == "unsupported"
            # Reject statutory_lag-only eastmoney under pitMode="strict"
            with pytest.raises(MarketError) as err_em_strict:
                market.research.source_for(cn_rec, "financials", pit_mode="strict", source="eastmoney")
            assert err_em_strict.value.code == "unsupported"

            # Jobs fetch with explicit source + pitMode writes separate composite docs with ZERO overwrite!
            job_bs = await market.jobs.fetch(
                {
                    "targets": [{"instrument": cn_rec}],
                    "kinds": [{"kind": "financials"}],
                    "source": "baostock",
                    "pitMode": "strict",
                    "start": "2025-01-01",
                    "end": "2025-06-30",
                },
                workspace_id="ws-d1",
            )
            await asyncio.wait_for(market.jobs.get(job_bs["jobId"]).done.wait(), 10)
            assert market.jobs.get(job_bs["jobId"]).record["state"] == "completed"

            job_em = await market.jobs.fetch(
                {
                    "targets": [{"instrument": cn_rec}],
                    "kinds": [{"kind": "financials"}],
                    "source": "eastmoney",
                    "pitMode": "statutory_lag",
                    "start": "2025-01-01",
                    "end": "2025-06-30",
                },
                workspace_id="ws-d1",
            )
            await asyncio.wait_for(market.jobs.get(job_em["jobId"]).done.wait(), 10)
            assert market.jobs.get(job_em["jobId"]).record["state"] == "completed"

            # Both files coexist on disk under composite (instrumentId, sourceId) keys
            disk = DocumentStore(tmp_path / "m" / "research", "financials")
            assert disk.read(doc_key(cn_id, "baostock")) is not None
            assert disk.read(doc_key(cn_id, "eastmoney")) is not None
            assert len(market.research.stored_docs(cn_id, "financials")) == 2

            # Reading back respects pitMode & explicit source cleanly
            p_strict = await market.research.read(
                {"kind": "financials", "instruments": [cn_rec], "pitMode": "strict", "fill": "none"}
            )
            assert p_strict["columns"]["value"] == ["0.18"]
            assert p_strict["coverage"][0]["sourceId"] == "baostock"
            assert p_strict["coverage"][0]["filingDateMode"] == "strict"

            p_lag = await market.research.read(
                {"kind": "financials", "instruments": [cn_rec], "pitMode": "statutory_lag", "fill": "none"}
            )
            assert p_lag["columns"]["value"] == ["0.22"]
            assert p_lag["coverage"][0]["sourceId"] == "eastmoney"
            assert p_lag["coverage"][0]["filingDateMode"] == "statutory_lag"

            # estimate_fetch accounts for cached vs uncached instruments and respects pitMode/source
            req_cached = {
                "targets": [{"instrument": cn_rec}],
                "kinds": [{"kind": "financials"}],
                "source": "baostock",
                "pitMode": "strict",
                "start": "2025-01-01",
                "end": "2025-06-30",
            }
            job_est_cached = await market.jobs.create(req_cached, market.jobs.key(req_cached), workspace_id=None)
            est_cached = await market.jobs.estimate(job_est_cached)
            assert est_cached["estimatedBytes"] == 0

            cn2_id = _register_equity(market, "CN", "000001.SZ", "PingAn", "CNY", "XSHE")
            cn2_rec = market.identity.record(cn2_id)
            assert cn2_rec is not None
            req_uncached = {
                "targets": [{"instrument": cn2_rec}],
                "kinds": [{"kind": "financials"}],
                "source": "baostock",
                "pitMode": "strict",
                "start": "2025-01-01",
                "end": "2025-06-30",
            }
            job_est_uncached = await market.jobs.create(req_uncached, market.jobs.key(req_uncached), workspace_id=None)
            est_uncached_bs = await market.jobs.estimate(job_est_uncached)
            item_est_bs = market.research.estimate_item(
                cn2_rec,
                "financials",
                job_est_uncached.record["start"],
                job_est_uncached.record["end"],
                job_est_uncached.record["environment"],
                pit_mode="strict",
                source="baostock",
            )
            # BaoStock has 2 uncached parts (2025Q1, 2025Q2) -> 2 requests & 2 * 0.44s = 0.88s
            assert item_est_bs is not None and item_est_bs["requests"] == 2
            assert est_uncached_bs["estimatedBytes"] > 0
            assert est_uncached_bs["estimatedSeconds"] == pytest.approx(0.88, rel=0.05)

            # Verify tushare beats both eastmoney and baostock when enabled
            market_ts = Market(None, tmp_path / "m_ts", sources=[bs, em, ts])
            await market_ts.start(load_catalogs=False)
            try:
                ts_cn_id = _register_equity(market_ts, "CN", "600519.SH", "Moutai", "CNY", "XSHG")
                ts_rec = market_ts.identity.record(ts_cn_id)
                assert ts_rec is not None
                assert market_ts.research.source_for(ts_rec, "financials", pit_mode="strict") == "tushare"
                assert market_ts.research.source_for(ts_rec, "financials", pit_mode="statutory_lag") == "tushare"
            finally:
                await market_ts.close()
        finally:
            await market.close()

    _run(scenario())


def test_research_financials_24h_cooldown_refresh(tmp_path: Path):
    async def scenario():
        sec = _StubFinancialSource("sec", market_code="US", point_in_time=True, value=0.31)
        market = Market(None, tmp_path / "m", sources=[sec])
        await market.start(load_catalogs=False)
        try:
            aapl_id = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            aapl = market.identity.record(aapl_id)
            assert aapl is not None

            t_now = now_ns()
            old_fetched = t_now - 48 * 3600 * NS
            market.research.write_financials(
                aapl_id,
                {
                    "source": "sec",
                    "fetchedAt": old_fetched,
                    "revision": 1,
                    "canonicalVersion": CANONICAL_VERSION,
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "rows": [
                        {
                            "metric": "roe_ttm",
                            "periodEnd": str(ns_of_date("2025-03-31")),
                            "periodKind": "TTM",
                            "value": "0.29",
                            "unit": "ratio",
                            "currency": None,
                            "knownAt": str(ns_of_date("2025-04-20")),
                            "revision": 0,
                            "scope": "standard",
                        }
                    ],
                },
                source="sec",
            )

            # Historical window ending before old_fetched does NOT trigger refresh
            await market.research.ensure(aapl, "financials", start=ns_of_date("2025-01-01"), end=old_fetched - DAY_NS)
            assert len(sec.calls) == 0

            # Newer window (end > fetchedAt) past 24h cooldown DOES trigger refresh
            await market.research.ensure(aapl, "financials", start=ns_of_date("2025-01-01"), end=t_now)
            assert len(sec.calls) == 1

            # Subsequent call within 24h cooldown does NOT re-fetch even for end > fetchedAt
            await market.research.ensure(aapl, "financials", start=ns_of_date("2025-01-01"), end=t_now + 3600 * NS)
            assert len(sec.calls) == 1
        finally:
            await market.close()

    _run(scenario())


# ── 2. End-of-Day 23:59:59.999999999 knownAt Zero Same-Day Lookahead ─────────


def test_eod_known_at_prevents_same_day_lookahead(tmp_path: Path):
    async def scenario():
        # 2025-04-03 on XSHG (Asia/Shanghai, UTC+8) -> 2025-04-03 23:59:59.999999999+08:00
        known_cn = normalize_known_at_ns("2025-04-03", market_timezone("CN"))
        close_apr3_cn = int(datetime(2025, 4, 3, 15, 0, tzinfo=UTC).timestamp() - 8 * 3600) * NS
        close_apr4_cn = int(datetime(2025, 4, 4, 15, 0, tzinfo=UTC).timestamp() - 8 * 3600) * NS
        assert close_apr3_cn < known_cn < close_apr4_cn
        assert known_cn == local_day_end_ns(date(2025, 4, 3), "Asia/Shanghai")

        # 2025-05-01 on XNYS (America/New_York EDT, UTC-4) -> 2025-05-01 23:59:59.999999999-04:00
        known_us = normalize_known_at_ns("2025-05-01", market_timezone("US"))
        close_may1_us = int(datetime(2025, 5, 1, 20, 0, tzinfo=UTC).timestamp()) * NS  # 16:00 EDT
        close_may2_us = int(datetime(2025, 5, 2, 20, 0, tzinfo=UTC).timestamp()) * NS  # 16:00 EDT next day
        assert close_may1_us < known_us < close_may2_us

        market = Market(None, tmp_path / "m", sources=[])
        try:
            iid = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG")
            rec = market.identity.record(iid)
            assert rec is not None
            market.research.write_financials(
                iid,
                {
                    "source": "baostock",
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "canonicalVersion": CANONICAL_VERSION,
                    "rows": [
                        {
                            "metric": "roe_ttm",
                            "periodEnd": str(ns_of_date("2024-12-31")),
                            "periodKind": "TTM",
                            "value": "0.33",
                            "unit": "ratio",
                            "currency": None,
                            "knownAt": str(known_cn),
                            "revision": 0,
                            "scope": "standard",
                        }
                    ],
                },
                source="baostock",
            )
            at_close_same_day = await market.research.read(
                {"kind": "financials", "instruments": [rec], "asOf": str(close_apr3_cn), "fill": "none"}
            )
            assert at_close_same_day["columns"]["value"] == []

            at_close_next_day = await market.research.read(
                {"kind": "financials", "instruments": [rec], "asOf": str(close_apr4_cn), "fill": "none"}
            )
            assert at_close_next_day["columns"]["value"] == ["0.33"]
        finally:
            await market.close()

    _run(scenario())


# ── 3. SEC EDGAR v2: COST 52/53w, Dedup & Restatement, BABA 20-F, JPM Bank ───


def _cost_company_facts() -> dict[str, Any]:
    """Synthetic COST-style 52/53-week retail calendar covering FY2024 (52w) and FY2025 (53w)."""
    # FY2024: 2023-09-04 .. 2024-09-01 (363d)
    #   Q1: 2023-09-04..2023-11-26 (83d)   Q2 YTD: 2023-09-04..2024-02-18 (167d)
    #   Q3 YTD: 2023-09-04..2024-05-12 (251d)  FY: 2023-09-04..2024-09-01 (363d)
    # FY2025: 2024-09-02 .. 2025-09-07 (370d, 53-week year!)
    #   Q1: 2024-09-02..2024-11-24 (83d)   Q2 YTD: 2024-09-02..2025-02-16 (167d)
    #   Q3 YTD: 2024-09-02..2025-05-11 (251d)  FY: 2024-09-02..2025-09-07 (370d)
    periods_24 = [
        ("2023-09-04", "2023-11-26", "2023-12-20", "10-Q", "Q1", "a24q1"),
        ("2023-09-04", "2024-02-18", "2024-03-13", "10-Q", "Q2", "a24q2"),
        ("2023-09-04", "2024-05-12", "2024-06-05", "10-Q", "Q3", "a24q3"),
        ("2023-09-04", "2024-09-01", "2024-10-09", "10-K", "FY", "a24fy"),
    ]
    periods_25 = [
        ("2024-09-02", "2024-11-24", "2024-12-18", "10-Q", "Q1", "a25q1"),
        ("2024-09-02", "2025-02-16", "2025-03-12", "10-Q", "Q2", "a25q2"),
        ("2024-09-02", "2025-05-11", "2025-06-04", "10-Q", "Q3", "a25q3"),
        ("2024-09-02", "2025-09-07", "2025-10-08", "10-K", "FY", "a25fy"),
    ]

    def _dur(p_list, vals):
        return [
            {"start": s, "end": e, "filed": f, "form": fm, "fp": fp, "accn": ac, "val": v}
            for (s, e, f, fm, fp, ac), v in zip(p_list, vals, strict=True)
        ]

    def _inst(p_list, vals):
        return [
            {"end": e, "filed": f, "form": fm, "fp": fp, "accn": ac, "val": v}
            for (_s, e, f, fm, fp, ac), v in zip(p_list, vals, strict=True)
        ]

    rev_24 = [58_000, 117_000, 176_000, 250_000]  # Q1=58k, Q2=59k, Q3=59k, Q4=74k
    rev_25 = [62_000, 126_000, 190_000, 275_000]  # Q1=62k, Q2=64k, Q3=64k, Q4=85k
    cogs_24 = [50_000, 101_000, 152_000, 215_000]
    cogs_25 = [53_000, 108_000, 163_000, 236_000]
    op_24 = [2_000, 4_100, 6_200, 9_200]
    op_25 = [2_200, 4_600, 7_000, 10_400]
    da_24 = [500, 1_000, 1_500, 2_200]
    da_25 = [550, 1_100, 1_650, 2_400]
    ni_24 = [1_600, 3_300, 5_000, 7_400]
    ni_25 = [1_800, 3_700, 5_600, 8_400]
    eps_24 = [3.6, 7.4, 11.2, 16.6]
    eps_25 = [4.0, 8.3, 12.6, 18.9]
    ocf_24 = [2_500, 5_200, 8_000, 11_300]
    ocf_25 = [2_800, 5_800, 8_900, 12_700]
    capex_24 = [1_000, 2_100, 3_200, 4_700]
    capex_25 = [1_100, 2_300, 3_500, 5_100]
    rd_24 = [200, 400, 600, 850]
    rd_25 = [220, 450, 680, 960]
    div_24 = [450, 900, 1_350, 1_850]
    div_25 = [500, 1_000, 1_500, 2_100]

    assets_25 = [72_000, 74_000, 76_000, 80_000]
    equity_25 = [24_000, 25_000, 26_000, 28_000]  # derived liabilities = Assets - Equity = 52_000 at FY25
    cash_25 = [11_000, 11_500, 12_000, 13_000]
    lt_debt_25 = [5_800, 5_800, 5_800, 6_000]
    st_debt_25 = [1_000, 1_000, 1_000, 1_000]
    cur_assets_25 = [34_000, 35_000, 36_000, 38_000]
    cur_liab_25 = [32_000, 33_000, 34_000, 35_000]

    return {
        "facts": {
            "us-gaap": {
                "Revenues": {"units": {"USD": _dur(periods_24, rev_24) + _dur(periods_25, rev_25)}},
                "CostOfRevenue": {"units": {"USD": _dur(periods_24, cogs_24) + _dur(periods_25, cogs_25)}},
                "OperatingIncomeLoss": {"units": {"USD": _dur(periods_24, op_24) + _dur(periods_25, op_25)}},
                "DepreciationDepletionAndAmortization": {"units": {"USD": _dur(periods_24, da_24) + _dur(periods_25, da_25)}},
                "NetIncomeLoss": {"units": {"USD": _dur(periods_24, ni_24) + _dur(periods_25, ni_25)}},
                "EarningsPerShareDiluted": {"units": {"USD/shares": _dur(periods_24, eps_24) + _dur(periods_25, eps_25)}},
                "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": _dur(periods_24, ocf_24) + _dur(periods_25, ocf_25)}},
                "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": _dur(periods_24, capex_24) + _dur(periods_25, capex_25)}},
                "ResearchAndDevelopmentExpense": {"units": {"USD": _dur(periods_24, rd_24) + _dur(periods_25, rd_25)}},
                "PaymentsOfDividends": {"units": {"USD": _dur(periods_24, div_24) + _dur(periods_25, div_25)}},
                "Assets": {"units": {"USD": _inst(periods_25, assets_25)}},
                "StockholdersEquity": {"units": {"USD": _inst(periods_25, equity_25)}},
                "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": _inst(periods_25, cash_25)}},
                "LongTermDebtNoncurrent": {"units": {"USD": _inst(periods_25, lt_debt_25)}},
                "LongTermDebtCurrent": {"units": {"USD": _inst(periods_25, st_debt_25)}},
                "AssetsCurrent": {"units": {"USD": _inst(periods_25, cur_assets_25)}},
                "LiabilitiesCurrent": {"units": {"USD": _inst(periods_25, cur_liab_25)}},
            }
        }
    }


def test_sec_cost_52_53_week_date_chaining_and_all_29_metrics():
    payload = parse_company_facts(_cost_company_facts())
    assert payload.meta["canonicalVersion"] == CANONICAL_VERSION
    assert payload.meta["reportingCadence"] == "quarterly"
    assert payload.meta["adrGuard"] is False
    assert payload.meta["functionalCurrency"] == "USD"

    # ZERO aux scope and ZERO _src shadow columns
    scopes = {r["scope"] for r in payload.rows}
    assert scopes == {"standard", "raw"}
    assert not any(r["metric"].endswith("_src") for r in payload.rows)

    std_rows = [r for r in payload.rows if r["scope"] == "standard"]
    std_metrics_emitted = {r["metric"] for r in std_rows}
    assert std_metrics_emitted == STANDARD_STORED_SET
    assert len(STANDARD_STORED_METRICS) == 29
    assert len(STANDARD_FINANCIAL_METRICS) == 37

    # Check exact 53-week FY2025 Q4 chained values (periodEnd = 2025-09-07)
    end_25fy = str(ns_of_date("2025-09-07") + 4 * 3600 * NS)  # America/New_York EDT midnight
    by_metric_fy25 = {r["metric"]: float(r["value"]) for r in std_rows if r["periodEnd"] == end_25fy}

    assert by_metric_fy25["revenue_q"] == pytest.approx(85_000.0)  # 275k - 190k
    assert by_metric_fy25["revenue_ttm"] == pytest.approx(275_000.0)
    assert by_metric_fy25["gross_profit_ttm"] == pytest.approx(39_000.0)  # derived 275k - 236k
    assert by_metric_fy25["operating_income_ttm"] == pytest.approx(10_400.0)
    assert by_metric_fy25["ebitda_ttm"] == pytest.approx(12_800.0)  # 10_400 + 2_400
    assert by_metric_fy25["net_income_q"] == pytest.approx(2_800.0)  # 8_400 - 5_600
    assert by_metric_fy25["net_income_ttm"] == pytest.approx(8_400.0)
    assert by_metric_fy25["ocf_ttm"] == pytest.approx(12_700.0)
    assert by_metric_fy25["fcf_ttm"] == pytest.approx(7_600.0)  # 12_700 - 5_100
    assert by_metric_fy25["rd_expense_ttm"] == pytest.approx(960.0)
    assert by_metric_fy25["dividends_paid_ttm"] == pytest.approx(2_100.0)
    assert by_metric_fy25["eps_ttm"] == pytest.approx(18.9)
    assert by_metric_fy25["revenue_yoy"] == pytest.approx((85_000.0 - 74_000.0) / 74_000.0, rel=1e-6)
    assert by_metric_fy25["net_income_yoy"] == pytest.approx((2_800.0 - 2_400.0) / 2_400.0, rel=1e-6)
    assert by_metric_fy25["total_assets_mrq"] == pytest.approx(80_000.0)
    assert by_metric_fy25["total_liabilities_mrq"] == pytest.approx(52_000.0)  # derived 80k - 28k
    assert by_metric_fy25["book_value_mrq"] == pytest.approx(28_000.0)
    assert by_metric_fy25["cash_mrq"] == pytest.approx(13_000.0)
    assert by_metric_fy25["net_debt_mrq"] == pytest.approx((6_000.0 + 1_000.0) - 13_000.0)  # -6_000
    assert by_metric_fy25["roe_ttm"] == pytest.approx(8_400.0 / 28_000.0, rel=1e-6)
    assert by_metric_fy25["roa_ttm"] == pytest.approx(8_400.0 / 80_000.0, rel=1e-6)
    assert by_metric_fy25["gross_margin_ttm"] == pytest.approx(39_000.0 / 275_000.0, rel=1e-6)
    assert by_metric_fy25["net_margin_ttm"] == pytest.approx(8_400.0 / 275_000.0, rel=1e-6)
    assert by_metric_fy25["operating_margin_ttm"] == pytest.approx(10_400.0 / 275_000.0, rel=1e-6)
    assert by_metric_fy25["rd_to_revenue_ttm"] == pytest.approx(960.0 / 275_000.0, rel=1e-6)
    assert by_metric_fy25["debt_to_assets"] == pytest.approx(52_000.0 / 80_000.0, rel=1e-6)
    assert by_metric_fy25["debt_to_equity"] == pytest.approx(52_000.0 / 28_000.0, rel=1e-6)
    assert by_metric_fy25["current_ratio"] == pytest.approx(38_000.0 / 35_000.0, rel=1e-6)

    # Also verify Q2 & Q3 52/53-week single-quarter & TTM rolling derivation (2025-02-16)
    end_25q2 = str(ns_of_date("2025-02-16") + 5 * 3600 * NS)  # EST midnight
    by_metric_25q2 = {r["metric"]: float(r["value"]) for r in std_rows if r["periodEnd"] == end_25q2}
    assert by_metric_25q2["revenue_q"] == pytest.approx(64_000.0)  # 126k - 62k
    # TTM at 2025Q2 = 24Q3(59k) + 24Q4(74k) + 25Q1(62k) + 25Q2(64k) = 259k
    assert by_metric_25q2["revenue_ttm"] == pytest.approx(259_000.0)


def test_sec_comparative_dedup_and_10ka_restatement_revisions(tmp_path: Path):
    async def scenario():
        sec_data = {
            "facts": {
                "us-gaap": {
                    "Revenues": {
                        "units": {
                            "USD": [
                                # Original FY2023 10-K filed 2024-02-01
                                {"start": "2023-01-01", "end": "2023-12-31", "filed": "2024-02-01", "form": "10-K", "fp": "FY", "accn": "001", "val": 100_000},
                                # Unchanged comparative FY2023 in FY2024 10-K filed 2025-02-01 -> MUST dedupe keeping 2024-02-01
                                {"start": "2023-01-01", "end": "2023-12-31", "filed": "2025-02-01", "form": "10-K", "fp": "FY", "accn": "002", "val": 100_000},
                                # Material restatement 10-K/A filed 2025-03-15 -> MUST create revision + 1
                                {"start": "2023-01-01", "end": "2023-12-31", "filed": "2025-03-15", "form": "10-K/A", "fp": "FY", "accn": "003", "val": 110_000},
                            ]
                        }
                    }
                }
            }
        }
        payload = parse_company_facts(sec_data)
        rev_ttm_rows = [r for r in payload.rows if r["metric"] == "revenue_ttm"]
        assert len(rev_ttm_rows) == 2
        assert [r["value"] for r in rev_ttm_rows] == ["100000", "110000"]
        assert [r["revision"] for r in rev_ttm_rows] == [0, 1]
        assert int(rev_ttm_rows[0]["knownAt"]) == normalize_known_at_ns("2024-02-01", market_timezone("US"))
        assert int(rev_ttm_rows[1]["knownAt"]) == normalize_known_at_ns("2025-03-15", market_timezone("US"))

        # Verify Research.read includeRevisions=True vs False + PIT asOf before restatement
        market = Market(None, tmp_path / "m", sources=[])
        try:
            iid = _register_equity(market, "US", "REST", "Restated Co", "USD", "XNYS")
            rec = market.identity.record(iid)
            assert rec is not None
            market.research.write_financials(
                iid,
                {"source": "sec", **payload.meta, "rows": payload.rows},
                source="sec",
            )
            all_rev = await market.research.read(
                {"kind": "financials", "instruments": [rec], "metrics": ["revenue_ttm"], "includeRevisions": True, "fill": "none"}
            )
            assert all_rev["columns"]["value"] == ["100000", "110000"]
            assert all_rev["columns"]["revision"] == [0, 1]

            latest_only = await market.research.read(
                {"kind": "financials", "instruments": [rec], "metrics": ["revenue_ttm"], "includeRevisions": False, "fill": "none"}
            )
            assert latest_only["columns"]["value"] == ["110000"]
            assert latest_only["columns"]["revision"] == [1]

            before_restatement = await market.research.read(
                {
                    "kind": "financials",
                    "instruments": [rec],
                    "metrics": ["revenue_ttm"],
                    "asOf": str(ns_of_date("2025-03-01")),
                    "includeRevisions": False,
                    "fill": "none",
                }
            )
            assert before_restatement["columns"]["value"] == ["100000"]
        finally:
            await market.close()

    _run(scenario())


def test_sec_baba_20f_dual_currency_lock_and_adr_guard(tmp_path: Path):
    async def scenario():
        baba_facts = {
            "facts": {
                "ifrs-full": {
                    "Revenue": {
                        "units": {
                            "CNY": [
                                {"start": "2023-04-01", "end": "2024-03-31", "filed": "2024-05-23", "form": "20-F", "fp": "FY", "accn": "b24", "val": 941_000_000_000},
                                {"start": "2024-04-01", "end": "2025-03-31", "filed": "2025-05-22", "form": "20-F", "fp": "FY", "accn": "b25", "val": 996_000_000_000},
                            ],
                            # Convenience USD translation only in latest year -> must NOT mix with CNY!
                            "USD": [
                                {"start": "2024-04-01", "end": "2025-03-31", "filed": "2025-05-22", "form": "20-F", "fp": "FY", "accn": "b25", "val": 137_000_000_000},
                            ],
                        }
                    },
                    "ProfitLoss": {
                        "units": {
                            "CNY": [
                                {"start": "2023-04-01", "end": "2024-03-31", "filed": "2024-05-23", "form": "20-F", "fp": "FY", "accn": "b24", "val": 80_000_000_000},
                                {"start": "2024-04-01", "end": "2025-03-31", "filed": "2025-05-22", "form": "20-F", "fp": "FY", "accn": "b25", "val": 120_000_000_000},
                            ],
                        }
                    },
                    "Equity": {
                        "units": {
                            "CNY": [
                                {"end": "2025-03-31", "filed": "2025-05-22", "form": "20-F", "fp": "FY", "accn": "b25", "val": 1_000_000_000_000},
                            ]
                        }
                    },
                }
            }
        }
        payload = parse_company_facts(baba_facts)
        assert payload.meta["functionalCurrency"] == "CNY"
        assert payload.meta["reportingCadence"] == "annual"
        assert payload.meta["adrGuard"] is True

        std_by_metric = {
            r["metric"]: r
            for r in payload.rows
            if r["scope"] == "standard" and r["periodEnd"] == str(ns_of_date("2025-03-31") + 4 * 3600 * NS)
        }
        # Pure accounting metrics preserved in functional currency CNY
        assert float(std_by_metric["revenue_ttm"]["value"]) == pytest.approx(996_000_000_000.0)
        assert std_by_metric["revenue_ttm"]["currency"] == "CNY"
        assert float(std_by_metric["roe_ttm"]["value"]) == pytest.approx(0.12, rel=1e-6)

        # Dynamic valuation blanks #30-#36 with ADR guard note while preserving cash-dividend yield
        cutoff = ns_of_date("2025-06-15")
        val = compute_dynamic_valuations(
            cutoff_ns=cutoff,
            raw_close=100.0,
            shares_rows=[ShareObservation(ns_of_date("2025-03-31"), 19_000_000_000.0, "outstanding", ns_of_date("2025-05-22"))],
            split_events=[],
            cash_dividends=[CashDividendEvent(ns_of_date("2025-06-01"), 2.0, "USD", ns_of_date("2025-05-22"))],
            stored_metrics={"revenue_ttm": 996e9, "net_income_ttm": 120e9, "book_value_mrq": 1e12},
            trade_currency="USD",
            adr_guard=True,
        )
        for blanked in ("market_cap", "pe_ttm", "pb_mrq", "ps_ttm", "pcf_ttm", "ev_ebitda", "fcf_yield"):
            assert math.isnan(val.values[blanked])
        assert val.values["dividend_yield"] == pytest.approx(0.02, rel=1e-6)
        assert val.notes and "20-F ADR" in val.notes[0]

        # End-to-end Screener check: ADR guard persists through merged/financials.parquet KV metadata
        market = Market(None, tmp_path / "m", sources=[])
        try:
            baba_id = _register_equity(market, "US", "BABA", "Alibaba", "USD", "XNYS")
            _write_daily_bar(market, baba_id, "2025-06-15", 100.0)
            market.research.write_financials(baba_id, {"source": "sec", **payload.meta, "rows": payload.rows}, source="sec")
            market.research.write_shares(
                baba_id,
                {"source": "sec", "pointInTime": True, "rows": [{"date": ns_of_date("2025-03-31"), "shares": 19e9, "kind": "outstanding", "knownAt": ns_of_date("2025-05-22")}]},
                source="sec",
            )
            market.merged.ensure_synced()
            res = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "roe_ttm > 0.10",
                "columns": ["roe_ttm", "market_cap", "pe_ttm"],
                "asOf": "2025-06-15",
                "fill": "none",
            })
            rows = _rows_as_dicts(res)
            assert len(rows) == 1
            assert rows[0]["roe_ttm"] == pytest.approx(0.12, rel=1e-5)
            assert rows[0]["market_cap"] is None
            assert rows[0]["pe_ttm"] is None
        finally:
            await market.close()

    _run(scenario())


def test_sec_jpm_bank_nan_handling_and_missing_known_at_tracker(tmp_path: Path):
    async def scenario():
        jpm_facts = {
            "facts": {
                "us-gaap": {
                    "Revenues": {
                        "units": {
                            "USD": [
                                {"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-02-14", "form": "10-K", "fp": "FY", "accn": "j24", "val": 177_000_000_000},
                                # Two malformed entries missing `filed` / `acceptanceDateTime` -> tracked in droppedMissingKnownAt
                                {"start": "2023-01-01", "end": "2023-12-31", "form": "10-K", "fp": "FY", "accn": "j23a", "val": 158_000_000_000},
                                {"start": "2022-01-01", "end": "2022-12-31", "filed": "", "form": "10-K", "fp": "FY", "accn": "j22a", "val": 128_000_000_000},
                            ]
                        }
                    },
                    "NetIncomeLoss": {
                        "units": {
                            "USD": [
                                {"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-02-14", "form": "10-K", "fp": "FY", "accn": "j24", "val": 58_000_000_000},
                            ]
                        }
                    },
                    "Assets": {
                        "units": {
                            "USD": [
                                {"end": "2024-12-31", "filed": "2025-02-14", "form": "10-K", "fp": "FY", "accn": "j24", "val": 4_000_000_000_000},
                            ]
                        }
                    },
                    "StockholdersEquity": {
                        "units": {
                            "USD": [
                                {"end": "2024-12-31", "filed": "2025-02-14", "form": "10-K", "fp": "FY", "accn": "j24", "val": 344_000_000_000},
                            ]
                        }
                    },
                }
            }
        }
        payload = parse_company_facts(jpm_facts)
        dropped = payload.meta["droppedMissingKnownAt"]
        assert dropped["count"] == 2
        assert len(dropped["samples"]) == 2

        std_metrics = {r["metric"] for r in payload.rows if r["scope"] == "standard"}
        # Non-bank lines cleanly omitted (NOT zero-filled!)
        for non_bank in ("gross_profit_ttm", "operating_income_ttm", "ebitda_ttm", "current_ratio", "gross_margin_ttm", "operating_margin_ttm"):
            assert non_bank not in std_metrics
        # Core bank metrics present
        for bank_ok in ("revenue_ttm", "net_income_ttm", "total_assets_mrq", "total_liabilities_mrq", "book_value_mrq", "roe_ttm", "roa_ttm"):
            assert bank_ok in std_metrics

        # Verify droppedMissingKnownAtCount surfaces in read_research coverage
        market = Market(None, tmp_path / "m", sources=[])
        try:
            jpm_id = _register_equity(market, "US", "JPM", "JPMorgan", "USD", "XNYS")
            rec = market.identity.record(jpm_id)
            assert rec is not None
            market.research.write_financials(jpm_id, {"source": "sec", **payload.meta, "rows": payload.rows}, source="sec")
            page = await market.research.read({"kind": "financials", "instruments": [rec], "fill": "none"})
            assert page["coverage"][0]["droppedMissingKnownAtCount"] == 2
        finally:
            await market.close()

    _run(scenario())


def test_ytd_to_fq_ttm_engine_and_split_safe_eps():
    # CN-style cumulative YTD reports across 2023 & 2024
    cn_tz = market_timezone("CN")
    us_tz = market_timezone("US")
    ytd = [
        YtdPoint(date(2023, 3, 31), 1, 100.0, normalize_known_at_ns("2023-04-28", cn_tz), "CNY", "currency"),
        YtdPoint(date(2023, 6, 30), 2, 230.0, normalize_known_at_ns("2023-08-25", cn_tz), "CNY", "currency"),
        YtdPoint(date(2023, 9, 30), 3, 380.0, normalize_known_at_ns("2023-10-27", cn_tz), "CNY", "currency"),
        YtdPoint(date(2023, 12, 31), 4, 560.0, normalize_known_at_ns("2024-03-30", cn_tz), "CNY", "currency"),
        YtdPoint(date(2024, 3, 31), 1, 120.0, normalize_known_at_ns("2024-04-28", cn_tz), "CNY", "currency"),
        YtdPoint(date(2024, 6, 30), 2, 270.0, normalize_known_at_ns("2024-08-25", cn_tz), "CNY", "currency"),
    ]
    fq, ttm = derive_ytd_series(ytd)
    fq_map = {p.period_end: p.value for p in fq}
    ttm_map = {p.period_end: p.value for p in ttm}

    assert fq_map[date(2023, 3, 31)] == pytest.approx(100.0)
    assert fq_map[date(2023, 6, 30)] == pytest.approx(130.0)
    assert fq_map[date(2023, 9, 30)] == pytest.approx(150.0)
    assert fq_map[date(2023, 12, 31)] == pytest.approx(180.0)
    assert fq_map[date(2024, 3, 31)] == pytest.approx(120.0)
    assert fq_map[date(2024, 6, 30)] == pytest.approx(150.0)
    assert ttm_map[date(2023, 12, 31)] == pytest.approx(560.0)
    # TTM at 2024Q1 = 120 + 560 - 100 = 580; at 2024Q2 = 270 + 560 - 230 = 600
    assert ttm_map[date(2024, 3, 31)] == pytest.approx(580.0)
    assert ttm_map[date(2024, 6, 30)] == pytest.approx(600.0)

    # Split-safe eps_yoy: 4-for-1 split on 2024-06-10 (known 2024-06-01)
    # 2024Q1 pre-split EPS = $4.00 (filed 2024-05-01); 2025Q1 post-split EPS = $1.20 (filed 2025-05-01)
    # True YoY = (1.20 - 4.00/4) / (4.00/4) = +20% (NOT -70%!)
    splits = [(date(2024, 6, 10), 4.0, normalize_known_at_ns("2024-06-01", us_tz))]
    eps_pts = [
        DerivedPoint(date(2024, 3, 31), "FQ", 4.00, normalize_known_at_ns("2024-05-01", us_tz), "USD", "USD/shares"),
        DerivedPoint(date(2025, 3, 31), "FQ", 1.20, normalize_known_at_ns("2025-05-01", us_tz), "USD", "USD/shares"),
    ]
    yoy = compute_yoy_series(eps_pts, splits=splits)
    assert len(yoy) == 1
    assert yoy[0].value == pytest.approx(0.20, rel=1e-6)

    # Already-restated comparative post-split EPS (filed AFTER split) must NOT be double-divided!
    restated_eps = [
        DerivedPoint(date(2024, 3, 31), "FQ", 1.00, normalize_known_at_ns("2025-05-01", us_tz), "USD", "USD/shares"),
        DerivedPoint(date(2025, 3, 31), "FQ", 1.20, normalize_known_at_ns("2025-05-01", us_tz), "USD", "USD/shares"),
    ]
    yoy_restated = compute_yoy_series(restated_eps, splits=splits)
    assert len(yoy_restated) == 1
    assert yoy_restated[0].value == pytest.approx(0.20, rel=1e-6)


# ── 4. Dynamic Valuation Engine: Split Continuity, Div Yield, Stale Decay, FX ─


def test_causal_split_forward_shares_and_split_adjusted_dividend_yield():
    # 100M shares reported 2025-03-31; 10-for-1 split ex-date 2025-05-02 (known 2025-04-20)
    sh = [ShareObservation(ns_of_date("2025-03-31"), 100_000_000.0, "outstanding", ns_of_date("2025-04-15"))]
    sp = [SplitEvent(ns_of_date("2025-05-02"), 10.0, ns_of_date("2025-04-20"))]

    pre_cutoff = ns_of_date("2025-05-01")
    ex_cutoff = ns_of_date("2025-05-02")
    assert effective_pit_shares(pre_cutoff, sh, sp) == pytest.approx(100_000_000.0)
    assert effective_pit_shares(ex_cutoff, sh, sp) == pytest.approx(1_000_000_000.0)

    # Causality check: split with knownAt > cutoff MUST NOT apply yet
    future_known_sp = [SplitEvent(ns_of_date("2025-05-02"), 10.0, ns_of_date("2025-05-05"))]
    assert effective_pit_shares(ex_cutoff, sh, future_known_sp) == pytest.approx(100_000_000.0)

    # Zero discontinuity in market_cap & pe_ttm across 10-for-1 split ($200 -> $20)
    stored = {"net_income_ttm": 1_000_000_000.0, "book_value_mrq": 5_000_000_000.0, "revenue_ttm": 4_000_000_000.0, "ocf_ttm": 2_000_000_000.0, "fcf_ttm": 1_500_000_000.0, "ebitda_ttm": 2_500_000_000.0, "net_debt_mrq": 5_000_000_000.0, "dividends_paid_ttm": 400_000_000.0}
    v_pre = compute_dynamic_valuations(cutoff_ns=pre_cutoff, raw_close=200.0, shares_rows=sh, split_events=sp, cash_dividends=[], stored_metrics=stored)
    v_ex = compute_dynamic_valuations(cutoff_ns=ex_cutoff, raw_close=20.0, shares_rows=sh, split_events=sp, cash_dividends=[], stored_metrics=stored)
    assert v_pre.values["market_cap"] == pytest.approx(20_000_000_000.0)
    assert v_ex.values["market_cap"] == pytest.approx(20_000_000_000.0)
    assert v_pre.values["pe_ttm"] == pytest.approx(20.0)
    assert v_ex.values["pe_ttm"] == pytest.approx(20.0)
    assert v_ex.values["pb_mrq"] == pytest.approx(4.0)
    assert v_ex.values["ps_ttm"] == pytest.approx(5.0)
    assert v_ex.values["pcf_ttm"] == pytest.approx(10.0)
    assert v_ex.values["ev_ebitda"] == pytest.approx(25_000_000_000.0 / 2_500_000_000.0)
    assert v_ex.values["fcf_yield"] == pytest.approx(1_500_000_000.0 / 20_000_000_000.0)
    # Fallback dividend_yield when NO actions rows exist = dividends_paid_ttm / market_cap
    assert v_ex.values["dividend_yield"] == pytest.approx(400_000_000.0 / 20_000_000_000.0)

    # Split-adjusted 365-day dividend_yield: $2.00 pre-split (2025-01-15), 2-for-1 split (2025-03-01), $1.00 post-split (2025-04-15)
    divs = [
        CashDividendEvent(ns_of_date("2025-01-15"), 2.0, "USD", ns_of_date("2025-01-10")),
        CashDividendEvent(ns_of_date("2025-04-15"), 1.0, "USD", ns_of_date("2025-04-10")),
    ]
    sp2 = [SplitEvent(ns_of_date("2025-03-01"), 2.0, ns_of_date("2025-02-20"))]
    total_div, has_hist = trailing_split_adjusted_dividends(ns_of_date("2025-05-01"), divs, sp2, trade_currency="USD")
    assert has_hist is True
    assert total_div == pytest.approx(2.0 / 2.0 + 1.0)
    v_div = compute_dynamic_valuations(
        cutoff_ns=ns_of_date("2025-05-01"),
        raw_close=50.0,
        shares_rows=sh,
        split_events=sp2,
        cash_dividends=divs,
        stored_metrics=stored,
        trade_currency="USD",
    )
    assert v_div.values["dividend_yield"] == pytest.approx(2.0 / 50.0)


def test_stale_decay_quarterly_and_annual_boundaries():
    base_period = ns_of_date("2025-01-01")
    base_known = ns_of_date("2025-02-01")

    # Quarterly: 195d from knownAt valid, 196d stale; 230d from periodEnd valid, 231d stale
    assert is_stale(base_known + 195 * DAY_NS, base_known, base_period, "quarterly") is False
    assert is_stale(base_known + 196 * DAY_NS, base_known, base_period, "quarterly") is True
    assert is_stale(base_period + 230 * DAY_NS, base_period + 40 * DAY_NS, base_period, "quarterly") is False
    assert is_stale(base_period + 231 * DAY_NS, base_period + 40 * DAY_NS, base_period, "quarterly") is True

    # Annual (20-F): 400d from knownAt valid, 401d stale; 510d from periodEnd valid, 511d stale
    assert is_stale(base_known + 400 * DAY_NS, base_known, base_period, "annual") is False
    assert is_stale(base_known + 401 * DAY_NS, base_known, base_period, "annual") is True
    assert is_stale(base_period + 510 * DAY_NS, base_period + 120 * DAY_NS, base_period, "annual") is False
    assert is_stale(base_period + 511 * DAY_NS, base_period + 120 * DAY_NS, base_period, "annual") is True


def test_screener_cross_currency_fx_graceful_degradation(tmp_path: Path):
    async def scenario():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            aapl_id = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            sap_id = _register_equity(market, "US", "SAPX", "SAP EUR", "USD", "XNYS")
            _write_daily_bar(market, aapl_id, "2025-05-01", 100.0)
            _write_daily_bar(market, sap_id, "2025-05-01", 100.0)

            p_end = ns_of_date("2025-03-31")
            k_at = ns_of_date("2025-04-20")
            for iid, ccy in ((aapl_id, "USD"), (sap_id, "EUR")):
                market.research.write_financials(
                    iid,
                    {
                        "source": "sec",
                        "pointInTime": True,
                        "filingDateMode": "strict",
                        "canonicalVersion": CANONICAL_VERSION,
                        "rows": [
                            {"metric": "net_income_ttm", "periodEnd": p_end, "periodKind": "TTM", "value": 5_000_000.0, "currency": ccy, "knownAt": k_at, "scope": "standard"},
                            {"metric": "roe_ttm", "periodEnd": p_end, "periodKind": "TTM", "value": 0.25, "currency": None, "knownAt": k_at, "scope": "standard"},
                        ],
                    },
                    source="sec",
                )
                market.research.write_shares(
                    iid,
                    {"source": "sec", "pointInTime": True, "rows": [{"date": p_end, "shares": 1_000_000.0, "kind": "outstanding", "knownAt": k_at}]},
                    source="sec",
                )
            market.merged.ensure_synced()

            # No EUR/USD FX bars exist: scan MUST NOT abort; AAPL gets pe_ttm=20, SAPX keeps roe_ttm=0.25 & degrades pe_ttm -> None
            res = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "US"},
                "formula": "roe_ttm > 0.20",
                "columns": ["roe_ttm", "pe_ttm", "market_cap"],
                "asOf": "2025-05-01",
                "fill": "none",
            })
            by_sym = {r["symbol"]: r for r in _rows_as_dicts(res)}
            assert set(by_sym) == {"AAPL", "SAPX"}
            assert by_sym["AAPL"]["pe_ttm"] == pytest.approx(20.0)
            assert by_sym["SAPX"]["roe_ttm"] == pytest.approx(0.25)
            assert by_sym["SAPX"]["market_cap"] == pytest.approx(100_000_000.0)
            assert by_sym["SAPX"]["pe_ttm"] is None
        finally:
            await market.close()

    _run(scenario())


# ── 5. ResearchFile Parquet + KV Metadata, scope Auto-Widen & 60s Guard ──────


def test_research_file_parquet_scope_autowiden_and_60s_guard(tmp_path: Path):
    async def scenario():
        sec = _StubFinancialSource("sec", market_code="US", point_in_time=True, value=0.33, seconds_per_inst=0.5)
        market = Market(None, tmp_path / "m", sources=[sec])
        await market.start(load_catalogs=False)
        try:
            aapl_id = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")

            # Fetch via public read_research(format="file")
            res_file = await market.public.research({
                "data": "financials",
                "symbols": ["AAPL"],
                "format": "file",
                "pitMode": "strict",
                "scope": "all",
            })
            validated = ResearchFile.model_validate(res_file)
            assert validated.total == 2  # 1 standard + 1 raw
            parquet_path = Path(validated.file.path)
            assert parquet_path.is_file()

            table = pq.read_table(parquet_path)
            expected_cols = [
                "instrumentId",
                "sourceId",
                "metric",
                "periodEnd",
                "periodKind",
                "value",
                "unit",
                "currency",
                "knownAt",
                "revision",
                "scope",
            ]
            assert table.column_names == expected_cols
            assert pa.types.is_int64(table.schema.field("periodEnd").type)
            assert pa.types.is_float64(table.schema.field("value").type)
            assert pa.types.is_int64(table.schema.field("knownAt").type)
            assert pa.types.is_int64(table.schema.field("revision").type)

            # Verify b"talyx.research.meta" schema KV metadata round-trip
            raw_meta = table.schema.metadata or {}
            assert b"talyx.research.meta" in raw_meta
            meta_obj = json.loads(raw_meta[b"talyx.research.meta"].decode("utf-8"))
            assert meta_obj["data"] == "financials"
            assert meta_obj["pitMode"] == "strict"
            cov = meta_obj["coverage"][0]
            assert cov["instrumentId"] == aapl_id
            assert cov["sourceId"] == "sec"
            assert cov["pointInTime"] is True
            assert cov["filingDateMode"] == "strict"
            assert cov["reportingCadence"] == "quarterly"
            assert cov["droppedMissingKnownAtCount"] == 0
            assert "revision" in cov and "identityRevision" in cov and "adrGuard" in cov

            # Scope filtering & auto-widening when raw:* metric is requested with scope omitted
            std_page = await market.public.research({
                "data": "financials",
                "symbols": ["AAPL"],
                "fill": "none",
            })
            std_rows = _rows_as_dicts(std_page)
            assert len(std_rows) == 1 and std_rows[0]["metric"] == "roe_ttm" and std_rows[0]["scope"] == "standard"

            raw_page = await market.public.research({
                "data": "financials",
                "symbols": ["AAPL"],
                "metrics": ["raw:sec:roe_src"],
                "fill": "none",
            })
            raw_rows = _rows_as_dicts(raw_page)
            assert len(raw_rows) == 1 and raw_rows[0]["metric"] == "raw:sec:roe_src" and raw_rows[0]["scope"] == "raw"

            # 60-second fill_too_large guard: 150 uncached US stocks * 0.5s = 75s > 60s
            sec.calls.clear()
            bulk_syms = [f"BULK{i:03d}" for i in range(150)]
            market.identity.upsert_listings(
                "US",
                [{"code": s, "name": s, "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"} for s in bulk_syms],
                source="test",
            )
            with pytest.raises(MarketError) as too_large:
                await market.public.research({
                    "data": "financials",
                    "symbols": bulk_syms,
                    "fill": "await",
                    "pitMode": "strict",
                })
            assert too_large.value.code == "fill_too_large"
            assert too_large.value.details["missingInstruments"] == 150
            assert too_large.value.details["estimatedSeconds"] > 60.0
            assert len(sec.calls) == 0  # Refused before hitting upstream!
        finally:
            await market.close()

    _run(scenario())


# ── 6. Module.data_format(9) Upgrade & post_import Migration ─────────────────


def test_data_format_9_upgrade_and_post_import_preserves_user_data(tmp_path: Path):
    assert market_entry.module.format_version == 9

    async def scenario():
        root = tmp_path / "v8_store"
        market = Market(None, root, sources=[])
        try:
            iid = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            _write_daily_bar(market, iid, "2025-05-01", 190.0)

            # Seed user watchlist & saved screen (MUST survive v9 upgrade untouched)
            market.watchlists.create("ws-keep", "Core Watchlist")
            market.screens.save(
                "ws-keep",
                None,
                None,
                {
                    "name": "My Screen",
                    "mode": "conditions",
                    "scope": {"kind": "market", "market": "US"},
                    "conditions": [{"field": "roe", "op": ">", "rhs": 15}],
                },
            )

            # Legacy v8 financial doc (single key, NO canonicalVersion) + v9 canonical doc
            fin_store = market.research.documents["financials"]
            fin_store.write(iid, {"source": "sec", "revision": 1, "rows": [{"metric": "us-gaap:Revenues", "value": "100"}]})
            fin_store.write(
                doc_key(iid, "sec"),
                {
                    "source": "sec",
                    "revision": 1,
                    "canonicalVersion": CANONICAL_VERSION,
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "rows": [
                        {
                            "metric": "roe_ttm",
                            "periodEnd": str(ns_of_date("2025-03-31")),
                            "periodKind": "TTM",
                            "value": "0.42",
                            "knownAt": str(ns_of_date("2025-04-20")),
                            "scope": "standard",
                        }
                    ],
                },
            )

            # Legacy single-key shares doc (should migrate to composite key iid__sec)
            sh_store = market.research.documents["shares"]
            sh_store.write(
                iid,
                {
                    "source": "sec",
                    "revision": 1,
                    "pointInTime": True,
                    "rows": [{"date": str(ns_of_date("2025-03-31")), "shares": "15000000000", "kind": "outstanding", "knownAt": str(ns_of_date("2025-04-20"))}],
                },
            )
        finally:
            await market.close()

        # Run offline data_format 9 upgrade
        summary = market_entry.upgrade_v9_canonical_financials_sync(root)
        assert summary["purgedFinancials"] == 1
        assert summary["migratedShares"] == 1

        # Verify disk state: legacy v8 fin doc gone, v9 doc kept, shares migrated to composite key
        fin_disk = DocumentStore(root / "research", "financials")
        assert fin_disk.read(iid) is None
        assert fin_disk.read(doc_key(iid, "sec")) is not None

        sh_disk = DocumentStore(root / "research", "shares")
        assert sh_disk.read(iid) is None
        assert sh_disk.read(doc_key(iid, "sec")) is not None

        # Merged indices rebuilt cleanly
        assert (root / "merged" / "financials.parquet").is_file()
        assert (root / "merged" / "shares.parquet").is_file()
        assert (root / "merged" / "factors.parquet").is_file()
        fin_tbl = pq.read_table(root / "merged" / "financials.parquet")
        assert fin_tbl.num_rows == 1 and fin_tbl["metric"].to_pylist() == ["roe_ttm"]
        sh_tbl = pq.read_table(root / "merged" / "shares.parquet")
        assert sh_tbl.num_rows == 1 and sh_tbl["sourceId"].to_pylist() == ["sec"]

        # Re-open Market: bars, watchlists, and saved screens 100% intact!
        reopened = Market(None, root, sources=[])
        try:
            key = SeriesKey(iid, "ohlcv", "last", "regular", "1d")
            bars = reopened.store.read(key, ns_of_date("2025-04-01"), ns_of_date("2025-06-01"))
            assert len(bars["close"]) == 1 and float(bars["close"][0]) == pytest.approx(190.0)
            wls = reopened.watchlists.all("ws-keep")
            assert any(w["name"] == "Core Watchlist" for w in wls)
            screens = reopened.screens.all("ws-keep")
            assert len(screens) == 1 and screens[0]["name"] == "My Screen"

            # Also verify post_import triggers v9 cleanup for imported legacy archives
            from types import SimpleNamespace

            reopened.research.documents["financials"].write(iid, {"source": "legacy", "rows": [{"metric": "roe", "value": "15"}]})
            market_entry.upgrade_v9_canonical_financials_sync(root, running=reopened)
            assert DocumentStore(root / "research", "financials").read(iid) is None
            assert reopened.research.documents["financials"].read(iid) is None

            reopened.research.documents["financials"].write(iid, {"source": "legacy2", "rows": [{"metric": "roe", "value": "15"}]})
            fake_ctx = SimpleNamespace(platform=SimpleNamespace(storage=lambda: asyncio.sleep(0, result={"dataDir": str(root)})))
            fake_import_ctx = SimpleNamespace(dataDir=str(root), moduleMetadata={})
            await market_migration.post_import(fake_ctx, fake_import_ctx)
            assert DocumentStore(root / "research", "financials").read(iid) is None
        finally:
            await reopened.close()

    _run(scenario())


# ── 7. Screener Cutover & Legacy Saved User Screen Compatibility ─────────────


def test_screener_cutover_pit_defaults_crypto_intact_and_legacy_screen_migration(tmp_path: Path):
    async def scenario():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            # 1) Crypto market_cap preset stays intact on live snapshots
            id_btc = market.identity.upsert_contracts(
                "binance",
                [{
                    "venueId": "binance",
                    "symbol": "BTC/USDT",
                    "displaySymbol": "BTC/USDT",
                    "venueSymbol": "BTCUSDT",
                    "name": "Bitcoin",
                    "base": "BTC",
                    "quote": "USDT",
                    "marketType": "spot",
                    "assetClass": "crypto",
                    "calendarId": "24_7",
                    "active": True,
                }],
            )[0]
            res_crypto = await market.screener.run({
                "presetId": "preset:crypto_market_cap",
                "mode": "formula",
                "fill": "none",
                "liveQuotes": {id_btc: {"price": 95_000.0, "changePct": 3.0, "marketCap": 1.9e12}},
            })
            assert _rows_as_dicts(res_crypto)[0]["market_cap"] == pytest.approx(1.9e12)

            # 2) Equity Screener live today defaults statutory_lag (eastmoney > baostock),
            #    while historical asOf defaults strict (baostock only) and accepts explicit pitMode="statutory_lag"
            cn_id = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG")
            fresh_day = (datetime.now(UTC) - timedelta(days=5)).strftime("%Y-%m-%d")
            _write_daily_bar(market, cn_id, fresh_day, 1500.0)
            p_end = now_ns() - 20 * DAY_NS
            k_at = now_ns() - 10 * DAY_NS
            market.research.write_financials(
                cn_id,
                {
                    "source": "baostock",
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "canonicalVersion": CANONICAL_VERSION,
                    "rows": [{"metric": "roe_ttm", "periodEnd": p_end, "periodKind": "TTM", "value": 0.18, "knownAt": k_at, "scope": "standard"}],
                },
                source="baostock",
            )
            market.research.write_financials(
                cn_id,
                {
                    "source": "eastmoney",
                    "pointInTime": False,
                    "filingDateMode": "statutory_lag",
                    "canonicalVersion": CANONICAL_VERSION,
                    "rows": [{"metric": "roe_ttm", "periodEnd": p_end, "periodKind": "TTM", "value": 0.28, "knownAt": k_at, "scope": "standard"}],
                },
                source="eastmoney",
            )
            market.merged.ensure_synced()

            # Live today (no asOf) -> statutory_lag -> eastmoney (0.28)
            res_live = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "CN"},
                "formula": "roe_ttm > 0.10",
                "columns": ["roe_ttm"],
                "fill": "none",
            })
            assert _rows_as_dicts(res_live)[0]["roe_ttm"] == pytest.approx(0.28)

            # Historical asOf -> default strict -> baostock (0.18)
            res_hist_strict = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "CN"},
                "formula": "roe_ttm > 0.10",
                "columns": ["roe_ttm"],
                "asOf": fresh_day,
                "fill": "none",
            })
            assert _rows_as_dicts(res_hist_strict)[0]["roe_ttm"] == pytest.approx(0.18)

            # Historical asOf with explicit pitMode="statutory_lag" -> eastmoney (0.28)
            res_hist_lag = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "CN"},
                "formula": "roe_ttm > 0.10",
                "columns": ["roe_ttm"],
                "asOf": fresh_day,
                "pitMode": "statutory_lag",
                "fill": "none",
            })
            assert _rows_as_dicts(res_hist_lag)[0]["roe_ttm"] == pytest.approx(0.28)

            # Legacy aliases like `roe` are rejected in Screener formulas
            with pytest.raises(ContractError):
                await market.screener.run({
                    "mode": "formula",
                    "scope": {"kind": "market", "market": "CN"},
                    "formula": "roe > 15",
                    "fill": "none",
                })

            # 3) Legacy saved user screens in workspace.sqlite migrate cleanly on read!
            ws_store = WorkspaceStore(tmp_path / "m" / "workspace.sqlite")
            try:
                legacy_cond = {
                    "id": "legacy-cond",
                    "revision": 1,
                    "name": "Legacy Conditions",
                    "mode": "conditions",
                    "scope": {"kind": "market", "market": "CN"},
                    "conditions": [
                        {"field": "roe", "op": ">", "rhs": 15},
                        {"field": "gross_margin", "op": ">=", "rhs": 40},
                        {"field": "debt_ratio", "op": "<", "rhs": 60},
                        {"field": "rev_yoy", "op": ">", "rhs": 20},
                        {"field": "net_yoy", "op": "between", "lo": 10, "hi": 50},
                        {"field": "revenue", "op": ">", "rhs": 1_000_000_000},
                        {"field": "div_yield", "op": ">", "rhs": 0.03},
                    ],
                    "formula": "roe > 15",
                    "sortBy": "roe",
                    "createdAt": 1,
                    "updatedAt": 1,
                }
                legacy_formula = {
                    "id": "legacy-formula",
                    "revision": 1,
                    "name": "Legacy Formula",
                    "mode": "formula",
                    "scope": {"kind": "market", "market": "CN"},
                    "formula": "roe > 15 and rev_yoy > 20 and net_income > 0",
                    "createdAt": 2,
                    "updatedAt": 2,
                }
                with ws_store.transaction():
                    ws_store.db.execute(
                        "INSERT INTO screens (id, workspace, name, revision, record, position, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        ("legacy-cond", "ws-mig", "Legacy Conditions", 1, json.dumps(legacy_cond), 0, 1),
                    )
                    ws_store.db.execute(
                        "INSERT INTO screens (id, workspace, name, revision, record, position, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        ("legacy-formula", "ws-mig", "Legacy Formula", 1, json.dumps(legacy_formula), 1, 2),
                    )
            finally:
                ws_store.close()

            cond_screen = market.screens.get("ws-mig", "legacy-cond")
            assert cond_screen is not None
            by_field = {c["field"]: c for c in cond_screen["conditions"]}
            assert by_field["roe_ttm"]["rhs"] == pytest.approx(0.15)
            assert by_field["gross_margin_ttm"]["rhs"] == pytest.approx(0.40)
            assert by_field["debt_to_assets"]["rhs"] == pytest.approx(0.60)
            assert by_field["revenue_yoy"]["rhs"] == pytest.approx(0.20)
            assert by_field["net_income_yoy"]["lo"] == pytest.approx(0.10)
            assert by_field["net_income_yoy"]["hi"] == pytest.approx(0.50)
            assert by_field["revenue_ttm"]["rhs"] == pytest.approx(1_000_000_000)
            assert by_field["dividend_yield"]["rhs"] == pytest.approx(0.03)
            assert cond_screen["sortBy"] == "roe_ttm"
            assert "(roe_ttm) > (0.15)" in cond_screen["formula"]
            assert "financialsMigrated" not in cond_screen

            # Re-saving migrated screen is idempotent (must NOT divide 0.15 by 100 again!)
            saved_again = market.screens.save("ws-mig", cond_screen["id"], cond_screen["revision"], cond_screen)
            again_by_field = {c["field"]: c for c in saved_again["conditions"]}
            assert again_by_field["roe_ttm"]["rhs"] == pytest.approx(0.15)

            form_screen = market.screens.get("ws-mig", "legacy-formula")
            assert form_screen is not None
            assert form_screen["formula"] == "roe_ttm > 15 and revenue_yoy > 20 and net_income_ttm > 0"
            assert form_screen.get("migrationNote")
        finally:
            await market.close()

    _run(scenario())


# ── 8. Review 1 Regression Tests (Probes, EOD, YoY, SEC Edge Cases, Delete/Move, FX, UI Scaling) ──


def test_review1_admin_probe_and_official_handlers_unwrap_research_payload(tmp_path: Path):
    from modules.market.backend.sources import official

    async def scenario():
        # _StubFinancialSource.research() returns ResearchPayload(rows=..., meta=...)
        src = _StubFinancialSource("sec", market_code="US", point_in_time=True, value=0.25)
        market = Market(None, tmp_path / "m", sources=[src])
        await market.start(load_catalogs=False)
        try:
            _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            probe_res = await market.admin.test("sec", sample="AAPL")
            assert probe_res["unreachable"] is None
            assert probe_res["failed"] == []
            assert probe_res["passed"] >= 1

            sample_rows = await market.admin._sample("sec", market.registry.entry("sec"))
            assert isinstance(sample_rows, list) and len(sample_rows) == 2

            wire = official.handlers(src)
            aapl = market.identity.record(market.identity.find_code("US", "AAPL"))
            assert aapl is not None
            res_wire = await wire["actions"]["research"](
                {
                    "sourceId": "sec",
                    "target": {"instrument": aapl, "code": "AAPL", "environment": "production"},
                    "kind": "financials",
                },
                None,
            )
            assert isinstance(res_wire["rows"], list) and len(res_wire["rows"]) == 2
        finally:
            await market.close()

    _run(scenario())


def test_review1_naive_midnight_dst_and_screener_date_only_asof_no_lookahead(tmp_path: Path):
    # Naive SQL/JSON midnight string MUST map to exchange-local EOD (23:59:59.999999999), never 00:00:00!
    assert normalize_known_at_ns("2025-04-03 00:00:00", "Asia/Shanghai") == local_day_end_ns(
        date(2025, 4, 3), "Asia/Shanghai"
    )
    assert normalize_known_at_ns(datetime(2025, 4, 3, 0, 0, 0), "Asia/Shanghai") == local_day_end_ns(
        date(2025, 4, 3), "Asia/Shanghai"
    )
    # 10-digit Unix seconds string must NOT be silently misread as 1970 epoch nanoseconds
    assert normalize_known_at_ns("1743638400", "UTC") is None

    # DST transitions in America/New_York: spring-forward (23h) and fall-back (25h)
    from modules.market.backend.financials_norm import local_day_start_ns

    spring_len = local_day_end_ns(date(2025, 3, 9), "America/New_York") - local_day_start_ns(
        date(2025, 3, 9), "America/New_York"
    ) + 1
    fall_len = local_day_end_ns(date(2025, 11, 2), "America/New_York") - local_day_start_ns(
        date(2025, 11, 2), "America/New_York"
    ) + 1
    assert spring_len == 23 * 3600 * NS
    assert fall_len == 25 * 3600 * NS

    async def scenario():
        market = Market(None, tmp_path / "m", sources=[])
        try:
            cn_id = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG")
            # Write two real-style CN daily bars at Asia/Shanghai local midnight (Apr 3 & Apr 4)
            t_apr3 = local_day_start_ns(date(2025, 4, 3), "Asia/Shanghai")
            t_apr4 = local_day_start_ns(date(2025, 4, 4), "Asia/Shanghai")
            key = SeriesKey(cn_id, "ohlcv", "last", "regular", "1d")
            market.store.write(
                key,
                {
                    "time": np.asarray([t_apr3, t_apr4], dtype=np.int64),
                    "close_time": np.asarray([t_apr3 + DAY_NS - 1, t_apr4 + DAY_NS - 1], dtype=np.int64),
                    "open": np.asarray([1500.0, 1600.0], dtype=np.float64),
                    "high": np.asarray([1510.0, 1610.0], dtype=np.float64),
                    "low": np.asarray([1490.0, 1590.0], dtype=np.float64),
                    "close": np.asarray([1500.0, 1600.0], dtype=np.float64),
                    "volume": np.asarray([1000.0, 1000.0], dtype=np.float64),
                    "turnover": np.asarray([1_500_000.0, 1_600_000.0], dtype=np.float64),
                },
                source="test",
            )
            known_apr3 = normalize_known_at_ns("2025-04-03", "Asia/Shanghai")
            assert known_apr3 is not None
            market.research.write_financials(
                cn_id,
                {
                    "source": "baostock",
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "canonicalVersion": CANONICAL_VERSION,
                    "rows": [
                        {
                            "metric": "roe_ttm",
                            "periodEnd": str(local_day_start_ns(date(2024, 12, 31), "Asia/Shanghai")),
                            "periodKind": "TTM",
                            "value": "0.33",
                            "knownAt": str(known_apr3),
                            "scope": "standard",
                        }
                    ],
                },
                source="baostock",
            )
            market.merged.ensure_synced()

            # On date-only asOf="2025-04-03": must see Apr 3 close (1500, NOT Apr 4's 1600) AND hide Apr 3 EOD filing!
            res_apr3 = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "CN"},
                "formula": "close > 0",
                "columns": ["roe_ttm"],
                "asOf": "2025-04-03",
                "fill": "none",
            })
            r3 = _rows_as_dicts(res_apr3)[0]
            assert r3["last"] == pytest.approx(1500.0)
            assert r3["roe_ttm"] is None

            # On date-only asOf="2025-04-04": sees Apr 4 close (1600) AND Apr 3 EOD filing (0.33)!
            res_apr4 = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "CN"},
                "formula": "close > 0",
                "columns": ["roe_ttm"],
                "asOf": "2025-04-04",
                "fill": "none",
            })
            r4 = _rows_as_dicts(res_apr4)[0]
            assert r4["last"] == pytest.approx(1600.0)
            assert r4["roe_ttm"] == pytest.approx(0.33)
        finally:
            await market.close()

    _run(scenario())


def test_review1_yoy_sign_guard_and_sec_edge_cases():
    us_tz = market_timezone("US")
    # YoY sign guard: prior <= 0 MUST be omitted (NaN) by default
    pts = [
        DerivedPoint(date(2024, 3, 31), "FQ", -50.0, normalize_known_at_ns("2024-05-01", us_tz) or 0, "USD", "USD"),
        DerivedPoint(date(2025, 3, 31), "FQ", 100.0, normalize_known_at_ns("2025-05-01", us_tz) or 0, "USD", "USD"),
    ]
    assert compute_yoy_series(pts) == []

    # SEC edge cases:
    # 1) eps_ttm fallback from direct FY EPS keeps periodKind="TTM"
    # 2) RMB/shares EPS unit matches normalized CNY functional currency
    # 3) Debt tag migration: Q1 uses LongTermDebtNoncurrent, Q2 switches to LongTermDebt (must NOT drop LT debt!)
    # 4) 20-F with stray 90-day footnote concept stays annual; 40-F stays annual with adrGuard=False
    # 5) Dual-currency 1-year IPO tie-breaks by overall all_counts (CNY > USD), raw dedups USD convenience copy
    facts_20f_rmb = {
        "facts": {
            "ifrs-full": {
                "Assets": {
                    "units": {
                        "RMB": [{"end": "2024-12-31", "filed": "2025-04-15", "form": "20-F", "fp": "FY", "accn": "a1", "val": 5000}],
                        "USD": [{"end": "2024-12-31", "filed": "2025-04-15", "form": "20-F", "fp": "FY", "accn": "a1", "val": 700}],
                    }
                },
                "Revenue": {
                    "units": {
                        "RMB": [
                            {"start": "2023-01-01", "end": "2023-12-31", "filed": "2024-04-15", "form": "20-F", "fp": "FY", "accn": "a0", "val": 1000},
                            {"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-04-15", "form": "20-F", "fp": "FY", "accn": "a1", "val": 1200},
                        ],
                    }
                },
                "ProfitLoss": {
                    "units": {
                        "RMB": [
                            {"start": "2023-01-01", "end": "2023-12-31", "filed": "2024-04-15", "form": "20-F", "fp": "FY", "accn": "a0", "val": -50},
                            {"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-04-15", "form": "20-F", "fp": "FY", "accn": "a1", "val": 100},
                        ],
                    }
                },
                "DilutedEarningsLossPerShare": {
                    "units": {
                        "RMB/shares": [
                            {"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-04-15", "form": "20-F", "fp": "FY", "accn": "a1", "val": 2.5},
                        ]
                    }
                },
                # Stray 90-day footnote tag inside a 20-F must NOT flip cadence to quarterly
                "InterestPaidClassifiedAsOperatingActivities": {
                    "units": {
                        "RMB": [{"start": "2024-10-01", "end": "2024-12-31", "filed": "2025-04-15", "form": "20-F", "fp": "FY", "accn": "a1", "val": 10}]
                    }
                },
            }
        }
    }
    p20 = parse_company_facts(facts_20f_rmb)
    assert p20.meta["functionalCurrency"] == "CNY"
    assert p20.meta["reportingCadence"] == "annual"
    assert p20.meta["adrGuard"] is True
    eps_rows = [r for r in p20.rows if r["metric"] == "eps_ttm"]
    assert len(eps_rows) == 1
    assert eps_rows[0]["periodKind"] == "TTM"
    assert float(eps_rows[0]["value"]) == pytest.approx(2.5)
    # Negative prior net income (-50 -> 100) MUST omit net_income_yoy
    assert not [r for r in p20.rows if r["metric"] == "net_income_yoy"]
    # Dual-currency raw Assets deduped to functional CNY only
    raw_assets = [r for r in p20.rows if r["metric"] == "raw:sec:ifrs-full:Assets"]
    assert len(raw_assets) == 1 and raw_assets[0]["currency"] == "CNY"

    # 40-F annual Canadian filer: annual cadence, adrGuard=False
    facts_40f = {
        "facts": {
            "ifrs-full": {
                "Revenue": {
                    "units": {
                        "CAD": [{"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-03-01", "form": "40-F", "fp": "FY", "accn": "c1", "val": 5000}]
                    }
                }
            }
        }
    }
    p40 = parse_company_facts(facts_40f)
    assert p40.meta["reportingCadence"] == "annual"
    assert p40.meta["adrGuard"] is False

    # Debt tag migration: Q1 reports ST + LongTermDebtNoncurrent, Q2 switches to ST + LongTermDebt
    facts_debt_mig = {
        "facts": {
            "us-gaap": {
                "ShortTermBorrowings": {
                    "units": {
                        "USD": [
                            {"end": "2024-03-31", "filed": "2024-05-01", "form": "10-Q", "fp": "Q1", "accn": "d1", "val": 100},
                            {"end": "2024-06-30", "filed": "2024-08-01", "form": "10-Q", "fp": "Q2", "accn": "d2", "val": 100},
                        ]
                    }
                },
                "LongTermDebtNoncurrent": {
                    "units": {
                        "USD": [{"end": "2024-03-31", "filed": "2024-05-01", "form": "10-Q", "fp": "Q1", "accn": "d1", "val": 500}]
                    }
                },
                "LongTermDebt": {
                    "units": {
                        "USD": [{"end": "2024-06-30", "filed": "2024-08-01", "form": "10-Q", "fp": "Q2", "accn": "d2", "val": 700}]
                    }
                },
                "CashAndCashEquivalentsAtCarryingValue": {
                    "units": {
                        "USD": [
                            {"end": "2024-03-31", "filed": "2024-05-01", "form": "10-Q", "fp": "Q1", "accn": "d1", "val": 50},
                            {"end": "2024-06-30", "filed": "2024-08-01", "form": "10-Q", "fp": "Q2", "accn": "d2", "val": 50},
                        ]
                    }
                },
            }
        }
    }
    p_debt = parse_company_facts(facts_debt_mig)
    nd_rows = sorted(
        [r for r in p_debt.rows if r["metric"] == "net_debt_mrq"],
        key=lambda r: int(r["periodEnd"]),
    )
    assert [float(r["value"]) for r in nd_rows] == [pytest.approx(550.0), pytest.approx(750.0)]


def test_review1_composite_keys_delete_move_actions_est_fx_and_board_scaling(tmp_path: Path):
    from modules.market.backend.financials_eval import _lookup_local_fx_rate
    from modules.market.backend.intel_providers.earnings import financial_periods_pit
    from modules.market.backend.research import parse_doc_key
    from modules.market.backend.screens import migrate_legacy_screen_record

    # parse_doc_key handles sourceId containing '__' cleanly
    assert parse_doc_key("vi2_abc123__acme__v2") == ("vi2_abc123", "acme__v2")
    with pytest.raises(MarketError):
        doc_key("vi2_abc123", "../bad")

    # Legacy screen 'in' operator percentage scaling
    migrated_in = migrate_legacy_screen_record({
        "id": "sc-in",
        "mode": "conditions",
        "conditions": [{"field": "roe", "op": "in", "rhs": [15, 25]}],
    })
    assert migrated_in["conditions"][0]["field"] == "roe_ttm"
    assert migrated_in["conditions"][0]["rhs"] == [pytest.approx(0.15), pytest.approx(0.25)]

    async def scenario():
        class _StubActionsSource(Source):
            id = "yfinance"
            descriptor = {
                "name": "yfinance",
                "sourceIds": ["yfinance"],
                "kinds": ["actions"],
                "assetClasses": ["equity"],
                "credentials": "none",
                "paid": False,
                "supports": ["history"],
                "settings": [],
            }

            def __init__(self):
                self.settings: dict[str, Any] = {}
                self.key_configured = False
                self.configured_secrets: set[str] = set()
                self.secret_digest = None

            async def describe(self, source_id: str) -> dict:
                return coverage(
                    [row({"markets": ["US"], "assetClasses": ["equity"]}, "actions")],
                    concurrency=1,
                    rpm=60,
                )

        market = Market(None, tmp_path / "m", sources=[_StubActionsSource()])
        await market.start(load_catalogs=False)
        try:
            us_id = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            alt_id = _register_equity(market, "US", "AAPL2", "Apple Old", "USD", "XNYS")
            p_end = ns_of_date("2025-03-31")
            k_at = ns_of_date("2025-04-20")
            market.research.write_financials(
                alt_id,
                {
                    "source": "sec",
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "canonicalVersion": CANONICAL_VERSION,
                    "rows": [
                        {"metric": "roe_ttm", "periodEnd": str(p_end), "periodKind": "TTM", "value": "0.25", "unit": "ratio", "knownAt": str(k_at), "scope": "standard"},
                        {"metric": "revenue_q", "periodEnd": str(p_end), "periodKind": "FQ", "value": "100000", "currency": "USD", "knownAt": str(k_at), "scope": "standard"},
                        {"metric": "revenue_yoy", "periodEnd": str(p_end), "periodKind": "FQ", "value": "0.152", "unit": "ratio", "knownAt": str(k_at), "scope": "standard"},
                        {"metric": "net_income_yoy", "periodEnd": str(p_end), "periodKind": "FQ", "value": "0.225", "unit": "ratio", "knownAt": str(k_at), "scope": "standard"},
                    ],
                },
                source="sec",
            )
            market.research.write_shares(
                alt_id,
                {
                    "source": "sec",
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "rows": [{"date": str(p_end), "shares": "1000000", "kind": "total", "knownAt": str(k_at)}],
                },
                source="sec",
            )
            market.merged.ensure_synced()
            assert market.merged.read_financials().num_rows == 4

            # Listing merge moves composite docs AND marks merged/ dirty so old ID disappears
            await market.merge_listings(us_id, alt_id)
            fin_tbl = market.merged.read_financials()
            assert set(fin_tbl["instrumentId"].to_pylist()) == {us_id}
            sh_tbl = market.merged.read_shares()
            assert set(sh_tbl["instrumentId"].to_pylist()) == {us_id}

            # Board & earnings consumers scale canonical decimal ratios/growth by 100x to percentage points
            detail_fin = market.board._detail._load_local_financials(us_id)
            assert len(detail_fin) == 1
            assert detail_fin[0]["revenueYoY"] == pytest.approx(15.2)
            assert detail_fin[0]["netIncomeYoY"] == pytest.approx(22.5)

            wl_item: dict[str, Any] = {}
            market.board._watchlist._overlay_local_research(
                us_id, wl_item, market.research.documents["market_cap"]
            )
            assert wl_item["roe"] == pytest.approx(25.0)

            earn_periods = financial_periods_pit(market, us_id, k_at + DAY_NS)
            fq_period = next(p for p in earn_periods if p["periodKind"] == "FQ")
            assert fq_period["revenueYoY"] == pytest.approx(15.2)
            assert fq_period["netIncomeYoY"] == pytest.approx(22.5)

            # Typed Parquet handoff for read_research(data="shares", format="file")
            sh_file = await market.public.research({
                "data": "shares",
                "symbols": ["AAPL"],
                "format": "file",
                "fill": "none",
            })
            sh_pq = pq.read_table(sh_file["file"]["path"])
            assert sh_pq.column_names == ["instrumentId", "sourceId", "date", "shares", "kind", "knownAt"]
            assert pa.types.is_int64(sh_pq.schema.field("date").type)
            assert pa.types.is_float64(sh_pq.schema.field("shares").type)
            sh_meta = json.loads((sh_pq.schema.metadata or {})[b"talyx.research.meta"].decode("utf-8"))
            assert sh_meta["coverage"][0]["sourceId"] == "sec"
            assert sh_meta["coverage"][0]["filingDateMode"] == "strict"

            # Local FX lookup resolves Yahoo canonical CNY=X (for USD/CNY)
            fx_id = market.identity.upsert_listings(
                "FX",
                [{"code": "CNY=X", "name": "USD/CNY", "assetClass": "fx", "currency": "CNY", "calendarId": "24_7"}],
                source="test",
            )[0]
            _write_daily_bar(market, fx_id, "2025-05-01", 7.25)
            fx_rate = _lookup_local_fx_rate(market, "CNY", "USD", ns_of_date("2025-05-02"), {})
            assert fx_rate == pytest.approx(1.0 / 7.25, rel=1e-6)

            # Actions estimation: uncached reports >0 bytes, cached reports 0 bytes / 0s (no false 60s block!)
            act_req = {
                "targets": [{"instrument": market.identity.record(us_id)}],
                "kinds": [{"kind": "actions"}],
                "start": "2024-01-01",
                "end": "2025-01-01",
            }
            act_job_uncached = await market.jobs.create(act_req, market.jobs.key(act_req), workspace_id=None)
            act_est_uncached = await market.jobs.estimate(act_job_uncached)
            assert act_est_uncached["estimatedBytes"] > 0

            market.actions.write(
                us_id,
                [],
                start=ns_of_date("2020-01-01"),
                end=now_ns() + DAY_NS,
                source="yfinance",
                revision=1,
            )
            act_job = await market.jobs.create(act_req, market.jobs.key(act_req), workspace_id=None)
            act_est = await market.jobs.estimate(act_job)
            assert act_est["estimatedBytes"] == 0
            assert act_est["estimatedSeconds"] == 0.0

            # write_data delete by sourceId removes composite research docs AND updates merged/
            del_res = await market.write_data.delete({"sourceId": "sec"})
            assert del_res["instruments"] >= 1
            assert market.research.stored_docs(us_id, "financials") == []
            assert market.research.stored_docs(us_id, "shares") == []
            assert market.merged.read_financials().num_rows == 0
            assert market.merged.read_shares().num_rows == 0
        finally:
            await market.close()

    _run(scenario())
