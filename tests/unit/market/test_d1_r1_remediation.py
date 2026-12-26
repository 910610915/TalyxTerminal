"""Wave R1 targeted regression tests for Market D1 remediation.

Covers every architecture & defect fix landed in Wave R1 using purely inline synthetic data:
1. Layered storage (`financials` vs `financials_raw`), `DocumentStore(max_cached)` LRU bound,
   streaming `MergedStore._write_financials` / `_write_shares`, v9 upgrade raw-splitting & orphan
   cleanup, and `panel._sources` `held_counts` + `_delete_source_data`.
2. 3-state PIT (`strict` / `statutory_lag` / `none`), HK & legacy non-PIT shares protection,
   and pure `Window.start` + explicit `includePrior=True`.
3. Part state machine (`refresh=True`, empty part never poisoned in `done`, `validate_research_rows`,
   batched commits), disabled source offline read, empty-doc `filingDateMode=None`, and
   `forbidden` batch consistency across both `research.read` and `jobs.fetch`.
4. Exchange-local trading-day split comparison (Yahoo UTC-midnight shares vs NY-midnight split),
   `split_factor_between` by `ex_day` (early-announced splits), `epsQuarterBase` + `actions` commit
   recomputing `eps_yoy` in `MergedStore` and `research.read`.
5. Screener `_fin_cache` mixed equity/crypto layout key, mixed-market pure-date `asOf` per-market
   timezone cutoff, live HK non-PIT shares vs historical strict rejection, `screens.save()` clearing
   `migrationNote` + `mode="script"` legacy detection, downstream 3 pages rejecting `raw:*` & `TTM`,
   `jobs` Gate/Metered `rpm` floor, `capabilities.split_fetch_batches` filtering by `source_override`,
   and `sources/fundamentals_common.py` shared primitives.
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from modules.market.backend import capabilities
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, MarketError, ns_of_date
from modules.market.backend.entry import upgrade_v9_canonical_financials_sync
from modules.market.backend.financials_eval import (
    ShareObservation,
    SplitEvent,
    effective_pit_shares,
    evaluate_screener_fundamentals,
)
from modules.market.backend.financials_norm import (
    CANONICAL_VERSION,
    DerivedPoint,
    compute_yoy_series,
    local_day_end_ns,
    local_day_start_ns,
    market_timezone,
    normalize_known_at_ns,
)
from modules.market.backend.intel_providers.earnings import financial_periods_pit
from modules.market.backend.research import BULK_DOC_MAX_CACHED, doc_key
from modules.market.backend.sources.base import MeteredSource, Source, coverage, row
from modules.market.backend.sources.fundamentals_common import (
    DeferredSharesWriter,
    compute_standard_ratios,
    encode_eps_quarter_base,
    local_splits,
    pack_financials_payload,
    parse_float,
    validate_par_value_shares,
)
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


# ── 1. Layered Storage, Cache Bound, Streaming Rebuild, v9 Upgrade & Panel ──


def test_layered_storage_cache_bound_streaming_merged_upgrade_and_panel_delete(tmp_path: Path):
    # DocumentStore LRU bound & read_uncached behavior
    bounded = DocumentStore(tmp_path / "ds", "bounded", max_cached=3)
    for i in range(6):
        bounded.write(f"doc_{i}", {"v": i})
    assert len(bounded._documents) == 3
    assert set(bounded._documents) == {"doc_3", "doc_4", "doc_5"}
    # read_uncached must NOT disturb cache or insert evicted key
    assert bounded.read_uncached("doc_0") == {"v": 0}
    assert "doc_0" not in bounded._documents

    uncached = DocumentStore(tmp_path / "ds", "uncached", max_cached=0)
    uncached.write("a", {"x": 1})
    assert len(uncached._documents) == 0
    assert uncached.read("a") == {"x": 1}
    assert len(uncached._documents) == 0

    async def scenario():
        class _PureResearchSrc(Source):
            id = "sec"
            descriptor = {
                "name": "SEC",
                "sourceIds": ["sec"],
                "kinds": ["financials"],
                "assetClasses": ["equity"],
                "credentials": "none",
                "paid": False,
                "supports": ["research"],
                "settings": [],
            }

            def __init__(self):
                self.settings: dict[str, Any] = {}
                self.key_configured = False
                self.configured_secrets: set[str] = set()
                self.secret_digest = None

            async def describe(self, source_id: str) -> dict:
                return coverage(
                    [row({"markets": ["US"], "assetClasses": ["equity"]}, "financials", point_in_time=True)],
                    concurrency=2,
                    rpm=600,
                )

        market = Market(None, tmp_path / "m", sources=[_PureResearchSrc()])
        await market.start(load_catalogs=False)
        try:
            p_end = str(ns_of_date("2025-03-31"))
            k_at = str(ns_of_date("2025-04-20"))
            inst_ids: list[str] = []
            for idx in range(BULK_DOC_MAX_CACHED + 18):
                iid = _register_equity(market, "US", f"S{idx:03d}", f"Stock {idx}", "USD", "XNYS")
                inst_ids.append(iid)
                rows = [
                    {
                        "metric": "roe_ttm",
                        "periodEnd": p_end,
                        "periodKind": "TTM",
                        "value": "0.20",
                        "unit": "ratio",
                        "currency": None,
                        "knownAt": k_at,
                        "revision": 0,
                        "scope": "standard",
                    },
                    *[
                        {
                            "metric": f"raw:sec:us-gaap:Line{j}",
                            "periodEnd": p_end,
                            "periodKind": "FQ",
                            "value": str(1000 + j),
                            "unit": "USD",
                            "currency": "USD",
                            "knownAt": k_at,
                            "revision": 0,
                            "scope": "raw",
                        }
                        for j in range(15)
                    ],
                ]
                market.research.write_financials(
                    iid,
                    {
                        "source": "sec",
                        "canonicalVersion": CANONICAL_VERSION,
                        "pointInTime": True,
                        "filingDateMode": "strict",
                        "rows": rows,
                    },
                    source="sec",
                )

            # Bounded RAM cache on main financials store + zero RAM cache on raw sidecar store
            fin_store = market.research.documents["financials"]
            raw_store = market.research.financials_raw
            assert len(fin_store._documents) <= BULK_DOC_MAX_CACHED
            assert len(raw_store._documents) == 0

            # Main file on disk holds ONLY standard rows; sidecar holds raw rows
            first_key = doc_key(inst_ids[0], "sec")
            main_disk = fin_store.read_uncached(first_key)
            raw_disk = raw_store.read_uncached(first_key)
            assert main_disk is not None and len(main_disk["rows"]) == 1
            assert raw_disk is not None and len(raw_disk["rows"]) == 15

            # Clear caches, then stream MergedStore rebuild: cache MUST stay completely empty (0 resident docs)!
            fin_store.clear_cache()
            market.research.documents["shares"].clear_cache()
            market.merged._write_financials()
            market.merged._write_shares()
            assert len(fin_store._documents) == 0
            assert len(raw_store._documents) == 0
            assert market.merged.read_financials().num_rows == len(inst_ids)

            # Standard read returns only canonical row; raw/all read streams raw sidecar without caching it
            rec0 = market.identity.record(inst_ids[0])
            assert rec0 is not None
            std_page = await market.research.read({"kind": "financials", "instruments": [rec0], "fill": "none"})
            assert std_page["columns"]["metric"] == ["roe_ttm"]
            assert len(raw_store._documents) == 0
            raw_page = await market.research.read(
                {"kind": "financials", "instruments": [rec0], "metrics": ["raw:sec:us-gaap:Line3"], "fill": "none"}
            )
            assert raw_page["columns"]["metric"] == ["raw:sec:us-gaap:Line3"]
            assert len(raw_store._documents) == 0

            # Panel _sources held_counts includes research/ so pure research source `sec` is deletable!
            src_view = await market.panel.call({"op": "sources"})
            sec_row = next(s for s in src_view["sources"] if s["source"]["sourceId"] == "sec")
            assert sec_row["held"] == len(inst_ids)

            # Plant an orphan sidecar too, then delete source data -> both main & sidecar dirs purged!
            raw_store.write(doc_key("vi2_orphan", "sec"), {"source": "sec", "rows": []})
            del_res = await market.panel.call({"op": "delete_source_data", "source": "sec"})
            assert del_res["deleted"] >= len(inst_ids) + 1
            assert fin_store.ids() == []
            assert raw_store.ids() == []

            # v9 upgrade splits legacy inline raw rows, purges orphan raw sidecars, and fixes non-PIT shares mode
            legacy_inline_key = doc_key(inst_ids[0], "sec")
            (fin_store.root / f"{legacy_inline_key}.json").write_text(
                json.dumps({
                    "source": "sec",
                    "canonicalVersion": CANONICAL_VERSION,
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "rows": [
                        {"metric": "roe_ttm", "periodEnd": p_end, "periodKind": "TTM", "value": "0.2", "knownAt": k_at, "scope": "standard"},
                        {"metric": "raw:sec:X", "periodEnd": p_end, "periodKind": "FQ", "value": "5", "knownAt": k_at, "scope": "raw"},
                    ],
                }),
                encoding="utf-8",
            )
            (raw_store.root / "vi2_dead__sec.json").write_text(json.dumps({"source": "sec", "rows": []}), encoding="utf-8")
            sh_dir = market.research.documents["shares"].root
            (sh_dir / f"{inst_ids[0]}__yfinance.json").write_text(
                json.dumps({"source": "yfinance", "pointInTime": False, "statutoryLag": False, "filingDateMode": "strict", "rows": []}),
                encoding="utf-8",
            )
            summary = upgrade_v9_canonical_financials_sync(tmp_path / "m", running=market)
            assert summary["splitRawDocs"] == 1
            assert summary["purgedOrphanRaw"] == 1
            assert not (raw_store.root / "vi2_dead__sec.json").exists()
            assert len((fin_store.read_uncached(legacy_inline_key) or {})["rows"]) == 1
            assert len((raw_store.read_uncached(legacy_inline_key) or {})["rows"]) == 1
            fixed_sh = market.research.documents["shares"].read_uncached(f"{inst_ids[0]}__yfinance")
            assert fixed_sh is not None and fixed_sh["filingDateMode"] == "none"
        finally:
            await market.close()

    _run(scenario())


# ── 2. PIT 3-State, HK Shares Protection & Pure start + includePrior ────────


def test_pit_three_state_hk_shares_protection_and_include_prior(tmp_path: Path):
    class _NonPitSharesSource(Source):
        id = "yfinance"
        descriptor = {
            "name": "Yahoo",
            "sourceIds": ["yfinance"],
            "kinds": ["shares"],
            "assetClasses": ["equity"],
            "credentials": "none",
            "paid": False,
            "supports": ["research"],
            "settings": [],
        }

        def __init__(self):
            self.settings: dict[str, Any] = {}
            self.key_configured = False
            self.configured_secrets: set[str] = set()
            self.secret_digest = None

        async def describe(self, source_id: str) -> dict:
            return coverage(
                [row({"markets": ["US", "HK"], "assetClasses": ["equity"]}, "shares", point_in_time=False, statutory_lag=False)],
                concurrency=2,
                rpm=600,
            )

        async def research(self, source_id, target, kind):
            d1 = str(ns_of_date("2024-01-15"))
            d2 = str(ns_of_date("2025-02-15"))
            return [
                {"date": d1, "shares": "1000000000", "kind": "outstanding", "knownAt": d1},
                {"date": d2, "shares": "1100000000", "kind": "outstanding", "knownAt": d2},
            ]

    async def scenario():
        market = Market(None, tmp_path / "m", sources=[_NonPitSharesSource()])
        await market.start(load_catalogs=False)
        try:
            hk_id = _register_equity(market, "HK", "00700.HK", "Tencent", "HKD", "XHKG")
            hk_rec = market.identity.record(hk_id)
            assert hk_rec is not None
            fresh_day = (datetime.now(UTC) - timedelta(days=2)).strftime("%Y-%m-%d")
            _write_daily_bar(market, hk_id, fresh_day, 400.0)

            # 1) Omitted pitMode on shares allows non-PIT HK Yahoo shares and writes filingDateMode="none"
            page_default = await market.public.research({"data": "shares", "symbols": ["00700.HK"], "fill": "await"})
            assert len(page_default["rows"]) == 2
            doc = market.research.stored(hk_id, "shares", source="yfinance")
            assert doc is not None and doc["filingDateMode"] == "none"

            # 2) Explicit pitMode="strict" or "statutory_lag" on shares STRICTLY rejects filingDateMode="none"
            with pytest.raises(MarketError) as err_strict:
                market.research.source_for(hk_rec, "shares", pit_mode="strict", source="yfinance")
            assert err_strict.value.code == "unsupported"
            with pytest.raises(MarketError) as err_lag:
                market.research.source_for(hk_rec, "shares", pit_mode="statutory_lag", source="yfinance")
            assert err_lag.value.code == "unsupported"
            assert market.research.source_for(hk_rec, "shares", pit_mode="strict") is None
            assert market.research.source_for(hk_rec, "shares", pit_mode="statutory_lag") is None
            assert market.research.stored(hk_id, "shares", pit_mode="strict") is None
            assert market.research.stored(hk_id, "shares", pit_mode="statutory_lag") is None

            # 3) Live today Screener (asOf=None) allows HK non-PIT shares; historical asOf rejects them!
            market.merged.ensure_synced()
            res_live = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "HK"},
                "formula": "market_cap > 0",
                "columns": ["market_cap"],
                "fill": "none",
            })
            assert len(res_live["rows"]) == 1
            assert _rows_as_dicts(res_live)[0]["market_cap"] == pytest.approx(400.0 * 1_100_000_000.0)

            res_hist_strict = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "HK"},
                "formula": "market_cap > 0",
                "columns": ["market_cap"],
                "asOf": fresh_day,
                "fill": "none",
            })
            assert len(res_hist_strict["rows"]) == 0

            res_hist_lag = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "market", "market": "HK"},
                "formula": "market_cap > 0",
                "columns": ["market_cap"],
                "asOf": fresh_day,
                "pitMode": "statutory_lag",
                "fill": "none",
            })
            assert len(res_hist_lag["rows"]) == 0

            # 4) Pure start vs includePrior=True for shares & financials
            pure_sh = await market.public.research({
                "data": "shares",
                "symbols": ["00700.HK"],
                "start": "2025-01-01",
                "fill": "none",
            })
            assert len(pure_sh["rows"]) == 1  # only 2025-02-15

            prior_sh = await market.public.research({
                "data": "shares",
                "symbols": ["00700.HK"],
                "start": "2025-01-01",
                "includePrior": True,
                "fill": "none",
            })
            assert len(prior_sh["rows"]) == 2  # carries forward 2024-01-15 baseline + 2025-02-15

            us_id = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            market.research.write_financials(
                us_id,
                {
                    "source": "sec",
                    "canonicalVersion": CANONICAL_VERSION,
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "rows": [
                        {"metric": "roe_ttm", "periodEnd": str(ns_of_date("2024-03-31")), "periodKind": "TTM", "value": "0.15", "knownAt": str(ns_of_date("2024-05-01")), "revision": 0, "scope": "standard"},
                        {"metric": "roe_ttm", "periodEnd": str(ns_of_date("2024-06-30")), "periodKind": "TTM", "value": "0.18", "knownAt": str(ns_of_date("2024-08-01")), "revision": 0, "scope": "standard"},
                        {"metric": "roe_ttm", "periodEnd": str(ns_of_date("2024-12-31")), "periodKind": "TTM", "value": "0.20", "knownAt": str(ns_of_date("2025-02-01")), "revision": 0, "scope": "standard"},
                        {"metric": "roe_ttm", "periodEnd": str(ns_of_date("2024-12-31")), "periodKind": "TTM", "value": "0.21", "knownAt": str(ns_of_date("2025-03-01")), "revision": 1, "scope": "standard"},
                        {"metric": "roe_ttm", "periodEnd": str(ns_of_date("2025-03-31")), "periodKind": "TTM", "value": "0.24", "knownAt": str(ns_of_date("2025-05-01")), "revision": 0, "scope": "standard"},
                    ],
                },
                source="sec",
            )
            pure_fin = await market.public.research({
                "data": "financials",
                "symbols": ["AAPL"],
                "start": "2025-01-01",
                "fill": "none",
            })
            assert len(pure_fin["rows"]) == 1  # only 2025-03-31

            prior_fin = await market.public.research({
                "data": "financials",
                "symbols": ["AAPL"],
                "start": "2025-01-01",
                "includePrior": True,
                "includeRevisions": True,
                "fill": "none",
            })
            # Day-1 known baseline 2024-06-30 (knownAt 2024-08-01 <= start) + late-filed 2024-12-31 (revs 0 & 1, knownAt > start)
            # + in-window 2025-03-31; excludes superseded older 2024-03-31!
            assert len(prior_fin["rows"]) == 4
            assert {r["value"] for r in _rows_as_dicts(prior_fin)} == {"0.18", "0.20", "0.21", "0.24"}
        finally:
            await market.close()

    _run(scenario())


# ── 3. Parts State Machine, Disabled Offline Read, Empty Coverage & Forbidden ─


def test_parts_refresh_empty_not_done_validation_offline_read_and_forbidden_consistency(tmp_path: Path):
    class _PartedSource(Source):
        id = "parted"
        descriptor = {
            "name": "Parted",
            "sourceIds": ["parted"],
            "kinds": ["financials"],
            "assetClasses": ["equity"],
            "credentials": "none",
            "paid": False,
            "supports": ["research"],
            "settings": [],
        }

        def __init__(self):
            self.settings: dict[str, Any] = {}
            self.key_configured = False
            self.configured_secrets: set[str] = set()
            self.secret_digest = None
            self.part_answers: dict[str, list[dict]] = {}
            self.calls: list[str] = []

        async def describe(self, source_id: str) -> dict:
            return coverage(
                [row({"markets": ["CN"], "assetClasses": ["equity"]}, "financials", point_in_time=True)],
                concurrency=1,
                rpm=600,
            )

        def research_parts(self, source_id, target, kind, start, end):
            return ["2025Q1", "2025Q2"]

        async def research_part(self, source_id, target, kind, part):
            self.calls.append(part)
            return list(self.part_answers.get(part) or [])

    async def scenario():
        src = _PartedSource()
        q1_row = {
            "metric": "roe_ttm",
            "periodEnd": str(ns_of_date("2025-03-31")),
            "periodKind": "TTM",
            "value": "0.15",
            "unit": "ratio",
            "currency": None,
            "knownAt": str(ns_of_date("2025-04-20")),
            "revision": 0,
            "scope": "standard",
        }
        q2_row = {
            "metric": "roe_ttm",
            "periodEnd": str(ns_of_date("2025-06-30")),
            "periodKind": "TTM",
            "value": "0.19",
            "unit": "ratio",
            "currency": None,
            "knownAt": str(ns_of_date("2025-08-20")),
            "revision": 0,
            "scope": "standard",
        }
        src.part_answers = {"2025Q1": [q1_row], "2025Q2": []}  # Q2 not filed yet!

        market = Market(None, tmp_path / "m_parts", sources=[src])
        await market.start(load_catalogs=False)
        try:
            cn_id = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG")
            rec = market.identity.record(cn_id)
            assert rec is not None

            # Empty doc coverage has filingDateMode=None (never falsely "strict")
            empty_page = await market.research.read({"kind": "financials", "instruments": [rec], "fill": "none"})
            assert empty_page["coverage"][0]["filingDateMode"] is None

            # Fetch when Q2 is empty: Q2 must NOT be permanently added to `parts`, and gets 24h cooldown
            doc1 = await market.research.ensure(rec, "financials", source="parted")
            assert doc1 is not None and doc1["parts"] == ["2025Q1"]
            assert "2025Q2" in (doc1.get("emptyCheckedAt") or {})

            # Within 24h cooldown, non-refresh ensure skips the empty quarter (0 upstream calls)
            src.calls.clear()
            src.part_answers["2025Q2"] = [q2_row]
            doc_cool = await market.research.ensure(rec, "financials", source="parted")
            assert src.calls == []
            assert doc_cool is not None and doc_cool["parts"] == ["2025Q1"]

            # Once cooldown expires (>24h), next ensure fetches ONLY Q2 and clears emptyCheckedAt
            raw_doc = market.research.documents["financials"].read_uncached(doc_key(cn_id, "parted"))
            assert raw_doc is not None
            raw_doc["emptyCheckedAt"]["2025Q2"] = int(raw_doc["emptyCheckedAt"]["2025Q2"]) - 2 * DAY_NS
            market.research.documents["financials"].write(doc_key(cn_id, "parted"), raw_doc)
            src.calls.clear()
            doc2 = await market.research.ensure(rec, "financials", source="parted")
            assert src.calls == ["2025Q2"]
            assert doc2 is not None and doc2["parts"] == ["2025Q1", "2025Q2"]
            assert "emptyCheckedAt" not in doc2

            # refresh=True re-fetches parts even when already in `done`
            src.calls.clear()
            await market.research.ensure(rec, "financials", source="parted", refresh=True)
            assert src.calls == ["2025Q1", "2025Q2"]

            # validate_research_rows rejects invalid timestamp in research_part
            src.part_answers["2025Q1"] = [{**q1_row, "knownAt": "not-a-timestamp"}]
            with pytest.raises(MarketError) as err_bad:
                await market.research.ensure(rec, "financials", source="parted", refresh=True)
            assert err_bad.value.code == "source_unavailable"

            # Disabled source offline read (fill="none") still reads already-stored data!
            await market.admin.write({"operation": {"op": "disable", "source": "parted"}})
            offline = await market.research.read({"kind": "financials", "instruments": [rec], "source": "parted", "fill": "none"})
            assert len(offline["columns"]["value"]) == 2
        finally:
            await market.close()

        # Batch forbidden consistency: preferred paid source returns forbidden on stock 1 ->
        # BOTH research.read AND jobs.fetch fail the entire batch without mixing in fallback source!
        class _ForbiddenPaidSource(Source):
            id = "paid_primary"
            descriptor = {
                "name": "PaidPrimary",
                "sourceIds": ["paid_primary"],
                "kinds": ["financials"],
                "assetClasses": ["equity"],
                "credentials": "required",
                "paid": True,
                "supports": ["research"],
                "settings": [],
            }

            def __init__(self):
                self.settings: dict[str, Any] = {}
                self.key_configured = True
                self.configured_secrets = {"token"}
                self.secret_digest = "abc"
                self.calls = 0

            async def describe(self, source_id: str) -> dict:
                return coverage(
                    [row({"markets": ["CN"], "assetClasses": ["equity"]}, "financials", point_in_time=True, completeness="full")],
                    concurrency=2,
                    rpm=600,
                )

            async def research(self, source_id, target, kind):
                self.calls += 1
                raise MarketError(
                    "forbidden",
                    "Plan does not include financials",
                    source_id=source_id,
                    status=403,
                    details={"dataKind": "financials"},
                )

        class _FallbackFreeSource(Source):
            id = "free_fallback"
            descriptor = {
                "name": "FreeFallback",
                "sourceIds": ["free_fallback"],
                "kinds": ["financials"],
                "assetClasses": ["equity"],
                "credentials": "none",
                "paid": False,
                "supports": ["research"],
                "settings": [],
            }

            def __init__(self):
                self.settings: dict[str, Any] = {}
                self.key_configured = False
                self.configured_secrets: set[str] = set()
                self.secret_digest = None
                self.calls = 0

            async def describe(self, source_id: str) -> dict:
                return coverage(
                    [row({"markets": ["CN"], "assetClasses": ["equity"]}, "financials", point_in_time=True, completeness="partial")],
                    concurrency=2,
                    rpm=600,
                )

            async def research(self, source_id, target, kind):
                self.calls += 1
                return [q1_row]

        paid_src = _ForbiddenPaidSource()
        free_src = _FallbackFreeSource()
        m_forb = Market(None, tmp_path / "m_forb", sources=[paid_src, free_src])
        await m_forb.start(load_catalogs=False)
        try:
            ids = [_register_equity(m_forb, "CN", f"60000{i}.SH", f"S{i}", "CNY", "XSHG") for i in range(3)]
            recs = [m_forb.identity.record(iid) for iid in ids]

            # 1) research.read aborts whole batch with forbidden and records denied_kinds; fallback NOT called!
            with pytest.raises(MarketError) as read_err:
                await m_forb.research.read({"kind": "financials", "instruments": recs, "fill": "await"})
            assert read_err.value.code == "forbidden"
            assert "financials" in m_forb.registry.entry("paid_primary").denied_kinds
            assert free_src.calls == 0

            # 2) Clear denied_kinds and test jobs.fetch batch consistency: all 3 items fail with forbidden, ZERO fallback!
            m_forb.registry.entry("paid_primary").denied_kinds.clear()
            res_job = await m_forb.jobs.fetch(
                {"targets": [{"instrument": r} for r in recs], "kinds": [{"kind": "financials"}]},
                workspace_id="ws-forb",
            )
            job = m_forb.jobs.get(res_job["jobId"])
            await asyncio.wait_for(job.done.wait(), 10)
            assert job.record["state"] == "failed"
            assert all(it["state"] == "failed" and (it.get("problem") or {}).get("code") == "forbidden" for it in job.record["items"])
            assert free_src.calls == 0
        finally:
            await m_forb.close()

    _run(scenario())


# ── 4. Local-Day Splits, split_factor_between ex_day & eps_yoy Recomputation ─


def test_local_day_splits_early_announced_split_and_eps_yoy_recomputation(tmp_path: Path):
    us_tz = market_timezone("US")

    # 1) Yahoo US same-day split: shares stamped 2024-06-10T00:00:00Z, split exDate 2024-06-10T04:00:00Z (NY midnight)
    sh_same_day = [
        ShareObservation(ns_of_date("2024-06-10"), 24_600_000_000.0, "outstanding", ns_of_date("2024-06-10")),
    ]
    sp_ny = [
        SplitEvent(local_day_start_ns(date(2024, 6, 10), us_tz), 10.0, local_day_start_ns(date(2024, 5, 22), us_tz)),
    ]
    cutoff_ex = local_day_end_ns(date(2024, 6, 10), us_tz) - 1
    # Same-day post-split shares MUST NOT be multiplied 10x again!
    assert effective_pit_shares(cutoff_ex, sh_same_day, sp_ny, tz_name=us_tz) == pytest.approx(24_600_000_000.0)
    # Pre-split shares (2024-03-31) MUST be multiplied 10x on 2024-06-10!
    sh_pre = [
        ShareObservation(ns_of_date("2024-03-31"), 2_460_000_000.0, "outstanding", ns_of_date("2024-05-01")),
    ]
    assert effective_pit_shares(cutoff_ex, sh_pre, sp_ny, tz_name=us_tz) == pytest.approx(24_600_000_000.0)

    # 2) Early-announced split: announced 2024-04-15 (BEFORE Q1 filing 2024-05-01), ex-date 2024-06-10 (AFTER Q1 filing)
    early_splits = [(date(2024, 6, 10), 4.0, normalize_known_at_ns("2024-04-15", us_tz))]
    eps_pts = [
        DerivedPoint(date(2024, 3, 31), "FQ", 4.00, normalize_known_at_ns("2024-05-01", us_tz), "USD", "USD/shares"),
        DerivedPoint(date(2025, 3, 31), "FQ", 1.20, normalize_known_at_ns("2025-05-01", us_tz), "USD", "USD/shares"),
    ]
    yoy = compute_yoy_series(eps_pts, splits=early_splits, tz_name=us_tz)
    assert len(yoy) == 1
    assert yoy[0].value == pytest.approx(0.20, rel=1e-6)  # NOT -0.70!

    # 3) Write financials BEFORE actions -> commit split -> MergedStore & research.read recompute eps_yoy!
    async def scenario():
        market = Market(None, tmp_path / "m_eps", sources=[])
        try:
            iid = _register_equity(market, "US", "NVDA", "Nvidia", "USD", "XNYS")
            rec = market.identity.record(iid)
            assert rec is not None
            payload = pack_financials_payload(
                {"eps_yoy": compute_yoy_series(eps_pts, splits=[], tz_name=us_tz)},
                [],
                us_tz,
                meta={"pointInTime": True, "filingDateMode": "strict", "reportingCadence": "quarterly"},
                eps_quarter_base=eps_pts,
            )
            market.research.write_financials(iid, {"source": "sec", **payload.meta, "rows": payload.rows}, source="sec")
            market.merged.ensure_synced()

            # Before split arrives, eps_yoy is unadjusted (1.20 - 4.00) / 4.00 = -0.70
            tbl_before = market.merged.read_financials()
            assert tbl_before["value"].to_pylist() == [pytest.approx(-0.70, rel=1e-6)]

            # Now commit 4:1 split via actions -> automatically marks merged/financials dirty!
            market.actions.write(
                iid,
                [{"exDate": str(local_day_start_ns(date(2024, 6, 10), us_tz)), "kind": "split", "ratio": "4", "knownAt": str(normalize_known_at_ns("2024-04-15", us_tz))}],
                start=ns_of_date("2024-01-01"),
                end=ns_of_date("2025-12-31"),
                source="yfinance",
                revision=1,
            )
            tbl_after = market.merged.read_financials()
            assert tbl_after["value"].to_pylist() == [pytest.approx(0.20, rel=1e-6)]

            # research.read also returns freshly recomputed +0.20
            read_res = await market.research.read({"kind": "financials", "instruments": [rec], "metrics": ["eps_yoy"], "fill": "none"})
            assert float(read_res["columns"]["value"][0]) == pytest.approx(0.20, rel=1e-6)
        finally:
            await market.close()

    _run(scenario())


# ── 5. Screener Cache Layout, Mixed-Market asOf, Screens, Downstream, RPM & Common ─


def test_screener_cache_mixed_asof_screens_downstream_rpm_and_common(tmp_path: Path):
    async def scenario():
        class _MeteredTushareStub(MeteredSource):
            id = "tushare"
            research_requests_per_instrument = {"financials": 4}
            research_seconds_per_instrument = {"financials": 0.5}
            descriptor = {
                "name": "Tushare",
                "sourceIds": ["tushare"],
                "kinds": ["financials"],
                "assetClasses": ["equity"],
                "credentials": "none",
                "paid": True,
                "supports": ["research"],
                "settings": [],
            }

            def __init__(self, mkt):
                super().__init__(mkt)
                self.key_configured = True

            @property
            def rpm(self) -> int:
                return 50

            async def describe(self, source_id: str) -> dict:
                return coverage(
                    [row({"markets": ["CN"], "assetClasses": ["equity"]}, "financials", point_in_time=True)],
                    concurrency=2,
                    rpm=self.rpm,
                )

        class _SecStub(Source):
            id = "sec"
            descriptor = {
                "name": "SEC",
                "sourceIds": ["sec"],
                "kinds": ["financials"],
                "assetClasses": ["equity"],
                "credentials": "none",
                "paid": False,
                "supports": ["research"],
                "settings": [],
            }

            def __init__(self):
                self.settings: dict[str, Any] = {}
                self.key_configured = False
                self.configured_secrets: set[str] = set()
                self.secret_digest = None

            async def describe(self, source_id: str) -> dict:
                return coverage(
                    [row({"markets": ["US"], "assetClasses": ["equity"]}, "financials", point_in_time=True)],
                    concurrency=2,
                    rpm=600,
                )

        market = Market(None, tmp_path / "m", sources=[])
        ts_stub = _MeteredTushareStub(market)
        sec_stub = _SecStub()
        market.registry.add(ts_stub)
        market.registry.add(sec_stub)
        await market.start(load_catalogs=False)
        try:
            aapl_id = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            cn_id = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG")
            btc_id = market.identity.upsert_contracts(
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
            aapl_rec = market.identity.record(aapl_id)
            cn_rec = market.identity.record(cn_id)
            btc_rec = market.identity.record(btc_id)
            assert aapl_rec and cn_rec and btc_rec

            # Seed AAPL (filed 2025-04-27) & Moutai (filed AFTER close 2025-04-28 CST -> must NOT leak on asOf="2025-04-28"!)
            market.research.write_financials(
                aapl_id,
                {
                    "source": "sec",
                    "canonicalVersion": CANONICAL_VERSION,
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "rows": [
                        {"metric": "roe_ttm", "periodEnd": str(ns_of_date("2025-03-31")), "periodKind": "TTM", "value": "0.30", "unit": "ratio", "knownAt": str(normalize_known_at_ns("2025-04-27", "America/New_York")), "scope": "standard"},
                        {"metric": "revenue_q", "periodEnd": str(ns_of_date("2025-03-31")), "periodKind": "FQ", "value": "100000", "currency": "USD", "knownAt": str(normalize_known_at_ns("2025-04-27", "America/New_York")), "scope": "standard"},
                        {"metric": "revenue_ttm", "periodEnd": str(ns_of_date("2025-03-31")), "periodKind": "TTM", "value": "450000", "currency": "USD", "knownAt": str(normalize_known_at_ns("2025-04-27", "America/New_York")), "scope": "standard"},
                        {"metric": "raw:sharadar:roe", "periodEnd": str(ns_of_date("2025-03-31")), "periodKind": "TTM", "value": "30.0", "knownAt": str(normalize_known_at_ns("2025-04-27", "America/New_York")), "scope": "raw"},
                    ],
                },
                source="sec",
            )
            market.research.write_financials(
                cn_id,
                {
                    "source": "tushare",
                    "canonicalVersion": CANONICAL_VERSION,
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "rows": [
                        {"metric": "roe_ttm", "periodEnd": str(ns_of_date("2025-03-31")), "periodKind": "TTM", "value": "0.25", "unit": "ratio", "knownAt": str(normalize_known_at_ns("2025-04-28", "Asia/Shanghai")), "scope": "standard"},
                    ],
                },
                source="tushare",
            )
            market.merged.ensure_synced()

            # 1) _fin_cache layout isolation: [AAPL, BTC] vs [BTC, AAPL] vs [AAPL] never collide!
            as_of = ns_of_date("2025-05-10")
            r1 = evaluate_screener_fundamentals(market.screener, [aapl_rec, btc_rec], np.asarray([200.0, 90000.0]), {"roe_ttm"}, as_of)
            r2 = evaluate_screener_fundamentals(market.screener, [btc_rec, aapl_rec], np.asarray([90000.0, 200.0]), {"roe_ttm"}, as_of)
            r3 = evaluate_screener_fundamentals(market.screener, [aapl_rec], np.asarray([200.0]), {"roe_ttm"}, as_of)
            assert r1["roe_ttm"][0] == pytest.approx(0.30) and math.isnan(r1["roe_ttm"][1])
            assert math.isnan(r2["roe_ttm"][0]) and r2["roe_ttm"][1] == pytest.approx(0.30)
            assert len(r3["roe_ttm"]) == 1 and r3["roe_ttm"][0] == pytest.approx(0.30)

            # 2) Mixed-market US + CN Screener pure-date asOf="2025-04-28": CN after-hours filing MUST NOT leak!
            _write_daily_bar(market, aapl_id, "2025-04-28", 200.0)
            _write_daily_bar(market, cn_id, "2025-04-28", 1500.0)
            market.merged.ensure_synced()
            mixed_res = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "instruments", "instruments": [aapl_rec, cn_rec]},
                "formula": "roe_ttm > 0.10",
                "columns": ["roe_ttm"],
                "asOf": "2025-04-28",
                "fill": "none",
            })
            assert [r["symbol"] for r in _rows_as_dicts(mixed_res)] == ["AAPL"]

            # 3) Downstream 3 pages: never polluted by raw:sharadar:roe or TTM masquerading as cumulative!
            wl_item: dict[str, Any] = {}
            market.board._watchlist._overlay_local_research(aapl_id, wl_item, market.research.documents["market_cap"])
            assert wl_item["roe"] == pytest.approx(30.0)  # NOT 3000.0 from raw:sharadar:roe!

            detail_fin = market.board._detail._load_local_financials(aapl_id)
            assert len(detail_fin) == 1
            assert detail_fin[0]["periodScope"] == "single_quarter"
            assert detail_fin[0]["revenue"] == pytest.approx(100_000.0)  # NOT 450,000 TTM!

            earn_periods = financial_periods_pit(market, aapl_id, ns_of_date("2025-05-10"))
            assert len(earn_periods) == 1 and earn_periods[0]["periodKind"] == "FQ"
            assert earn_periods[0]["revenue"] == pytest.approx(100_000.0)

            # 4) screens.save() clears migrationNote AND mode="script" detects legacy financial fields
            ws_store = WorkspaceStore(tmp_path / "m" / "workspace.sqlite")
            try:
                with ws_store.transaction():
                    ws_store.db.execute(
                        "INSERT INTO screens (id, workspace, name, revision, record, position, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            "sc-legacy-f",
                            "ws-1",
                            "Legacy Formula",
                            1,
                            json.dumps({"id": "sc-legacy-f", "name": "Legacy Formula", "revision": 1, "mode": "formula", "scope": {"kind": "market", "market": "CN"}, "timeframe": "1d", "formula": "roe > 15"}),
                            0,
                            1,
                        ),
                    )
                    ws_store.db.execute(
                        "INSERT INTO screens (id, workspace, name, revision, record, position, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            "sc-legacy-s",
                            "ws-1",
                            "Legacy Script",
                            1,
                            json.dumps({"id": "sc-legacy-s", "name": "Legacy Script", "revision": 1, "mode": "script", "scope": {"kind": "market", "market": "CN"}, "timeframe": "1d", "script": 'SCREEN = {"fields": ["close", "roe"]}\ndef screen(m): return [s for s in m.instruments if s.roe > 15]'}),
                            1,
                            2,
                        ),
                    )
            finally:
                ws_store.close()

            f_loaded = market.screens.get("ws-1", "sc-legacy-f")
            assert f_loaded.get("migrationNote")
            f_saved = market.screens.save("ws-1", f_loaded["id"], f_loaded["revision"], {**f_loaded, "formula": "roe_ttm > 0.15"})
            assert not f_saved.get("migrationNote")
            assert not market.screens.get("ws-1", "sc-legacy-f").get("migrationNote")

            s_loaded = market.screens.get("ws-1", "sc-legacy-s")
            assert s_loaded.get("migrationNote")
            s_saved = market.screens.save(
                "ws-1",
                s_loaded["id"],
                s_loaded["revision"],
                {**s_loaded, "script": 'SCREEN = {"fields": ["close", "roe_ttm"]}\ndef screen(m): return []'},
            )
            assert not s_saved.get("migrationNote")

            # 5) MeteredSource RPM floor: Tushare 4 reqs @ 50 rpm -> >= 4.8s/stock (NOT 0.5s!)
            cn2_id = _register_equity(market, "CN", "000001.SZ", "PingAn", "CNY", "XSHE")
            cn2_rec = market.identity.record(cn2_id)
            assert cn2_rec is not None
            est_sec, miss = market.research.estimate_research_fill([cn2_rec], "financials", None, None, source="tushare")
            assert miss == 1 and est_sec == pytest.approx(4.8, rel=1e-3)
            job_req = {"targets": [{"instrument": cn2_rec}], "kinds": [{"kind": "financials"}], "source": "tushare"}
            job = await market.jobs.create(job_req, market.jobs.key(job_req), workspace_id=None)
            job_est = await market.jobs.estimate(job, include_cost=False)
            assert job_est["estimatedSeconds"] == pytest.approx(4.8, rel=1e-3)

            # 6) split_fetch_batches with source_override="sec" filters out CN stock!
            batches = capabilities.split_fetch_batches(
                market,
                [aapl_rec, cn_rec],
                [{"kind": "financials"}],
                source_override="sec",
            )
            assert len(batches) == 1
            assert [inst["instrumentId"] for inst in batches[0]["instruments"]] == [aapl_id]

            # 7) fundamentals_common helpers: factor splits, par value guard, ratios, DeferredSharesWriter
            market.actions.write(
                cn_id,
                [
                    {"exDate": str(local_day_start_ns(date(2024, 6, 10), "Asia/Shanghai")), "kind": "factor", "ratio": "2.0", "dividendFactor": "1.0", "knownAt": str(local_day_start_ns(date(2024, 6, 10), "Asia/Shanghai"))},
                    {"exDate": str(local_day_start_ns(date(2024, 6, 10), "Asia/Shanghai")), "kind": "split", "ratio": "2.0", "knownAt": str(local_day_start_ns(date(2024, 6, 10), "Asia/Shanghai"))},
                ],
                start=ns_of_date("2024-01-01"),
                end=ns_of_date("2025-01-01"),
                source="baostock",
                revision=1,
            )
            sp_list = local_splits(market, cn_id, "Asia/Shanghai")
            assert len(sp_list) == 1 and sp_list[0][0] == date(2024, 6, 10) and sp_list[0][1] == pytest.approx(2.0)

            assert parse_float("12.5") == pytest.approx(12.5)
            assert parse_float("--") is None and parse_float(True) is None
            assert validate_par_value_shares([(1e9, 5e8, 0.50)]) is True
            assert validate_par_value_shares([(1e8, 5e8, 0.50)]) is False  # 0.1-RMB par rejected!

            ratios = compute_standard_ratios(
                net_income_ttm=[DerivedPoint(date(2025, 3, 31), "TTM", 200.0, 10, "USD", "currency")],
                book_value_mrq=[DerivedPoint(date(2025, 3, 31), "MRQ", 1000.0, 10, "USD", "currency")],
            )
            assert ratios["roe_ttm"][0].value == pytest.approx(0.20)
            encoded = encode_eps_quarter_base([DerivedPoint(date(2025, 3, 31), "FQ", 1.5, 10, "USD", "USD/shares")])
            assert encoded[0]["periodEnd"] == "2025-03-31"

            writer = DeferredSharesWriter(market, "sec", lock_timeout=0.01)
            lock = market.research._locks.setdefault((aapl_id, "shares", "sec"), asyncio.Lock())
            async with lock:
                await writer.commit(
                    aapl_id,
                    [{"date": str(ns_of_date("2025-03-31")), "shares": "15000000000", "kind": "outstanding", "knownAt": str(ns_of_date("2025-04-20"))}],
                    meta={"pointInTime": True, "filingDateMode": "strict"},
                )
            # Release lock and allow background flush task to finish
            for _ in range(20):
                if market.research.stored(aapl_id, "shares", source="sec") is not None:
                    break
                await asyncio.sleep(0.01)
            flushed = market.research.stored(aapl_id, "shares", source="sec")
            assert flushed is not None and flushed["rows"][0]["shares"] == "15000000000"
        finally:
            await market.close()

    _run(scenario())


# ── 6. Wave R2 Targeted Regression Tests (P0-1/2/3, P1-1/2, P2-1/1B/4B) ────


def test_p0_1_v8_yfinance_shares_upgrade_never_whitewashed_to_strict(tmp_path: Path):
    """Real v8 yfinance shares JSON (without pointInTime/statutoryLag/filingDateMode) must migrate to
    filingDateMode='none', pointInTime=False and be rejected by strict PIT reads after MergedStore.rebuild."""
    from modules.market.backend.research_parts.storage import doc_filing_date_mode

    async def scenario():
        root = tmp_path / "m_v8_sh"
        market = Market(None, root, sources=[])
        try:
            aapl_id = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            # Write genuine v8 shares JSON (no pointInTime / statutoryLag / filingDateMode, unsplit key).
            v8_payload = {
                "source": "yfinance",
                "fetchedAt": ns_of_date("2025-04-01"),
                "revision": 1,
                "rows": [
                    {
                        "date": str(ns_of_date("2025-03-31")),
                        "shares": "15000000000",
                        "kind": "outstanding",
                        "knownAt": str(ns_of_date("2025-03-31")),
                    }
                ],
            }
            # Even before upgrade, doc_filing_date_mode must NOT whitewash v8 yfinance shares as "strict".
            assert doc_filing_date_mode(v8_payload, kind="shares") == "none"
            assert doc_filing_date_mode(v8_payload) == "none"

            sh_dir = root / "research" / "shares"
            sh_dir.mkdir(parents=True, exist_ok=True)
            (sh_dir / f"{aapl_id}.json").write_text(json.dumps(v8_payload), encoding="utf-8")
        finally:
            await market.close()

        # Run cold v8 -> v9 upgrade (running=None, matching real app startup migration)
        summary = upgrade_v9_canonical_financials_sync(root, running=None)
        assert summary["migratedShares"] == 1
        migrated_path = root / "research" / "shares" / f"{aapl_id}__yfinance.json"
        assert migrated_path.is_file()
        assert not (root / "research" / "shares" / f"{aapl_id}.json").exists()
        migrated_doc = json.loads(migrated_path.read_text(encoding="utf-8"))
        assert migrated_doc["pointInTime"] is False
        assert migrated_doc["statutoryLag"] is False
        assert migrated_doc["filingDateMode"] == "none"

        # Reopen Market, rebuild merged indices, and verify strict PIT read returns empty!
        market2 = Market(None, root, sources=[])
        try:
            market2.merged.rebuild()
            strict_res = await market2.public.research({
                "data": "shares",
                "symbols": ["AAPL"],
                "pitMode": "strict",
                "fill": "none",
            })
            assert strict_res["rows"] == []
            # Unconstrained read (pitMode omitted) still serves cached Yahoo shares
            any_res = await market2.public.research({
                "data": "shares",
                "symbols": ["AAPL"],
                "fill": "none",
            })
            assert len(any_res["rows"]) == 1
        finally:
            await market2.close()

    _run(scenario())


def test_p0_2_baostock_unfiled_quarter_cooldown_and_tushare_pre_listing_parts(tmp_path: Path):
    """35 BaoStock stocks with 1 unfiled quarter must cool down for 24h after fetch so estimate=0s and
    read_research(fill='await') passes; refresh=True or cooldown expiry picks up newly filed reports;
    Tushare listedFrom=2022-06-01 never generates 2019/2020/2021 empty parts."""
    from modules.market.backend.sources.base import Target
    from modules.market.backend.sources.tushare import TushareSource

    class _BaoStub(Source):
        id = "baostock"
        research_requests_per_part = {"financials": 5}
        research_seconds_per_part = {"financials": 2.0}
        research_pit_flags = {"financials": (True, False)}
        descriptor = {
            "name": "Baostock",
            "sourceIds": ["baostock"],
            "kinds": ["financials"],
            "assetClasses": ["equity"],
            "credentials": "none",
            "paid": False,
            "supports": ["research"],
            "settings": [],
        }

        def __init__(self):
            self.settings: dict[str, Any] = {}
            self.key_configured = False
            self.configured_secrets: set[str] = set()
            self.secret_digest = None
            self.q2_filed = False
            self.calls: list[tuple[str, str]] = []

        async def describe(self, source_id: str) -> dict:
            return coverage(
                [row({"markets": ["CN"], "assetClasses": ["equity"]}, "financials", point_in_time=True)],
                concurrency=1,
                rpm=30,
            )

        def research_parts(self, source_id, target, kind, start, end):
            return ["2025Q1", "2025Q2"]

        async def research_part(self, source_id, target, kind, part):
            self.calls.append((target.instrument["symbol"], part))
            if part == "2025Q1":
                return [{
                    "metric": "roe_ttm",
                    "periodEnd": str(ns_of_date("2025-03-31")),
                    "periodKind": "TTM",
                    "value": "0.18",
                    "unit": "ratio",
                    "currency": None,
                    "knownAt": str(ns_of_date("2025-04-20")),
                    "revision": 0,
                    "scope": "standard",
                }]
            if part == "2025Q2" and self.q2_filed:
                return [{
                    "metric": "roe_ttm",
                    "periodEnd": str(ns_of_date("2025-06-30")),
                    "periodKind": "TTM",
                    "value": "0.21",
                    "unit": "ratio",
                    "currency": None,
                    "knownAt": str(ns_of_date("2025-08-20")),
                    "revision": 0,
                    "scope": "standard",
                }]
            return []

    async def scenario():
        bao = _BaoStub()
        market = Market(None, tmp_path / "m_bao35", sources=[bao])
        await market.start(load_catalogs=False)
        try:
            ids = [_register_equity(market, "CN", f"600{i:03d}.SH", f"CN{i}", "CNY", "XSHG") for i in range(35)]
            recs = [market.identity.record(iid) for iid in ids]
            assert all(r is not None for r in recs)

            # Before fetch: 35 stocks x 2 parts @ 30rpm -> 140s > 60s
            est_before, miss_before = market.research.estimate_research_fill(recs, "financials", None, None)
            assert miss_before == 35 and est_before > 60.0

            # Run fetch for all 35 stocks (2025Q2 is unfiled -> emptyCheckedAt recorded)
            for rec in recs:
                await market.research.fetch(rec, {"kind": "financials"}, None, None, "production")

            # Immediately after: estimate_research_fill MUST be 0s & read_research(fill="await") MUST pass!
            bao.calls.clear()
            est_after, miss_after = market.research.estimate_research_fill(recs, "financials", None, None)
            assert est_after == 0.0 and miss_after == 0
            page = await market.research.read({"kind": "financials", "instruments": recs, "fill": "await"})
            assert len(page["columns"]["value"]) == 35
            assert bao.calls == []

            # Once 2025Q2 is filed:
            bao.q2_filed = True
            # 1) Explicit refresh=True on stock 0 immediately picks up 2025Q2
            doc0 = await market.research.ensure(recs[0], "financials", refresh=True)
            assert doc0 is not None and "2025Q2" in doc0["parts"]
            # 2) Cooldown expiry (>24h) on stock 1 allows normal ensure to pick up 2025Q2
            k1 = doc_key(ids[1], "baostock")
            raw1 = market.research.documents["financials"].read_uncached(k1)
            assert raw1 is not None
            raw1["emptyCheckedAt"]["2025Q2"] = int(raw1["emptyCheckedAt"]["2025Q2"]) - 2 * DAY_NS
            market.research.documents["financials"].write(k1, raw1)
            bao.calls.clear()
            doc1 = await market.research.ensure(recs[1], "financials")
            assert bao.calls == [(recs[1]["symbol"], "2025Q2")]
            assert doc1 is not None and "2025Q2" in doc1["parts"]

            # Tushare pre-listing shares parts: listed 2022-06-01, start=2019-01-01 -> no 2019/2020/2021!
            ts = TushareSource(market)
            t_inst = {
                "instrumentId": "vi2_ts_ipo",
                "symbol": "688001.SH",
                "venueId": "CN",
                "listedFrom": str(ns_of_date("2022-06-01")),
            }
            target = Target(instrument=t_inst, codes=[{"code": "688001.SH"}])
            parts = ts.research_parts("tushare", target, "shares", ns_of_date("2019-01-01"), ns_of_date("2025-01-01"))
            assert parts is not None
            assert not any(p.startswith(("2019", "2020", "2021")) for p in parts)
            assert parts[0].startswith("20220101:")
        finally:
            await market.close()

    _run(scenario())


def test_p0_3_mixed_us_cn_pure_date_asof_zero_cn_next_day_bar_and_valuation_leak(tmp_path: Path):
    """US+CN mixed scope with pure-date asOf='2024-04-29' must truncate CN bars & valuations at Asia/Shanghai
    EOD and never leak 2024-04-30 CN daily bars (9999.0) via scalar US EOD cutoff."""
    from modules.market.backend import calendars

    async def scenario():
        market = Market(None, tmp_path / "m_mixbar", sources=[])
        try:
            us_id = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            cn_id = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG")
            us_rec = market.identity.record(us_id)
            cn_rec = market.identity.record(cn_id)
            assert us_rec and cn_rec

            # Write genuine exchange-local daily bars for CN (2024-04-29 09:30 CST = 01:30 UTC;
            # 2024-04-30 09:30 CST = 2024-04-30 01:30 UTC which is BEFORE US 2024-04-29 EOD 03:59 UTC!).
            cn_opens, cn_closes = calendars.daily_times("XSHG", np.asarray(["2024-04-29", "2024-04-30"], dtype="datetime64[D]"))
            market.store.write(
                SeriesKey(cn_id, "ohlcv", "last", "regular", "1d"),
                {
                    "time": cn_opens,
                    "close_time": cn_closes,
                    "open": np.asarray([1600.0, 9999.0], dtype=np.float64),
                    "high": np.asarray([1600.0, 9999.0], dtype=np.float64),
                    "low": np.asarray([1600.0, 9999.0], dtype=np.float64),
                    "close": np.asarray([1600.0, 9999.0], dtype=np.float64),
                    "volume": np.asarray([100_000.0, 100_000.0], dtype=np.float64),
                    "turnover": np.asarray([1600.0 * 100_000.0, 9999.0 * 100_000.0], dtype=np.float64),
                },
                source="test",
            )
            us_opens, us_closes = calendars.daily_times("XNYS", np.asarray(["2024-04-29", "2024-04-30"], dtype="datetime64[D]"))
            market.store.write(
                SeriesKey(us_id, "ohlcv", "last", "regular", "1d"),
                {
                    "time": us_opens,
                    "close_time": us_closes,
                    "open": np.asarray([173.0, 170.0], dtype=np.float64),
                    "high": np.asarray([173.0, 170.0], dtype=np.float64),
                    "low": np.asarray([173.0, 170.0], dtype=np.float64),
                    "close": np.asarray([173.0, 170.0], dtype=np.float64),
                    "volume": np.asarray([100_000.0, 100_000.0], dtype=np.float64),
                    "turnover": np.asarray([173.0 * 100_000.0, 170.0 * 100_000.0], dtype=np.float64),
                },
                source="test",
            )
            p_end = str(ns_of_date("2024-03-31"))
            k_at = str(ns_of_date("2024-04-20"))
            market.research.write_financials(
                cn_id,
                {
                    "source": "baostock",
                    "canonicalVersion": CANONICAL_VERSION,
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "rows": [
                        {"metric": "net_income_ttm", "periodEnd": p_end, "periodKind": "TTM", "value": "80000000000", "currency": "CNY", "knownAt": k_at, "scope": "standard"},
                    ],
                },
                source="baostock",
            )
            market.research.write_shares(
                cn_id,
                {
                    "source": "baostock",
                    "pointInTime": True,
                    "filingDateMode": "strict",
                    "rows": [{"date": p_end, "shares": "1250000000", "kind": "outstanding", "knownAt": k_at}],
                },
                source="baostock",
            )
            market.merged.ensure_synced()

            res_29 = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "instruments", "instruments": [us_rec, cn_rec]},
                "formula": "close > 0",
                "columns": ["close", "market_cap", "pe_ttm"],
                "asOf": "2024-04-29",
                "fill": "none",
            })
            by_sym = {r["symbol"]: r for r in _rows_as_dicts(res_29)}
            assert by_sym["AAPL"]["close"] == pytest.approx(173.0)
            assert by_sym["600519.SH"]["close"] == pytest.approx(1600.0)
            assert by_sym["600519.SH"]["market_cap"] == pytest.approx(1600.0 * 1_250_000_000.0)
            assert by_sym["600519.SH"]["pe_ttm"] == pytest.approx((1600.0 * 1_250_000_000.0) / 80_000_000_000.0)

            # Querying 2024-04-30 afterwards must NOT collide with 2024-04-29 cache entry
            res_30 = await market.screener.run({
                "mode": "formula",
                "scope": {"kind": "instruments", "instruments": [us_rec, cn_rec]},
                "formula": "close > 0",
                "columns": ["close"],
                "asOf": "2024-04-30",
                "fill": "none",
            })
            by_sym_30 = {r["symbol"]: r for r in _rows_as_dicts(res_30)}
            assert by_sym_30["600519.SH"]["close"] == pytest.approx(9999.0)
        finally:
            await market.close()

    _run(scenario())


def test_p1_1_non_part_fetch_resumes_within_24h_cooldown_without_redownload(tmp_path: Path):
    """Non-part financials/shares sources must skip upstream calls inside 24h cooldown for end=None and
    end=now+12h, only fetching missing instruments unless force_refresh=True."""
    from modules.market.backend.common import NS, now_ns

    class _NonPartSecStub(Source):
        id = "sec"
        research_pit_flags = {"financials": (True, False)}
        descriptor = {
            "name": "SEC",
            "sourceIds": ["sec"],
            "kinds": ["financials"],
            "assetClasses": ["equity"],
            "credentials": "none",
            "paid": False,
            "supports": ["research"],
            "settings": [],
        }

        def __init__(self):
            self.settings: dict[str, Any] = {}
            self.key_configured = False
            self.configured_secrets: set[str] = set()
            self.secret_digest = None
            self.calls: list[str] = []

        async def describe(self, source_id: str) -> dict:
            return coverage(
                [row({"markets": ["US"], "assetClasses": ["equity"]}, "financials", point_in_time=True)],
                concurrency=2,
                rpm=600,
            )

        async def research(self, source_id, target, kind):
            self.calls.append(target.instrument["symbol"])
            return [{
                "metric": "roe_ttm",
                "periodEnd": str(ns_of_date("2025-03-31")),
                "periodKind": "TTM",
                "value": "0.25",
                "unit": "ratio",
                "currency": None,
                "knownAt": str(ns_of_date("2025-04-20")),
                "revision": 0,
                "scope": "standard",
            }]

    async def scenario():
        sec = _NonPartSecStub()
        market = Market(None, tmp_path / "m_np_resume", sources=[sec])
        await market.start(load_catalogs=False)
        try:
            id1 = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            id2 = _register_equity(market, "US", "MSFT", "Microsoft", "USD", "XNYS")
            rec1 = market.identity.record(id1)
            rec2 = market.identity.record(id2)
            assert rec1 and rec2

            # Seed rec1 as recently fetched; leave rec2 unstored
            await market.research.fetch(rec1, {"kind": "financials"}, None, None, "production")
            assert sec.calls == ["AAPL"]
            sec.calls.clear()

            # Resuming with end=None or end=now+12h MUST skip rec1 and only fetch rec2!
            await market.research.fetch(rec1, {"kind": "financials"}, None, None, "production")
            await market.research.fetch(rec1, {"kind": "financials"}, None, now_ns() + 12 * 3600 * NS, "production")
            assert sec.calls == []

            await market.research.fetch(rec2, {"kind": "financials"}, None, None, "production")
            assert sec.calls == ["MSFT"]

            # Explicit force_refresh=True forces an upstream call even within 24h cooldown
            sec.calls.clear()
            await market.research.fetch(rec1, {"kind": "financials"}, None, None, "production", force_refresh=True)
            assert sec.calls == ["AAPL"]
        finally:
            await market.close()

    _run(scenario())


def test_p1_2_eastmoney_empty_non1rmb_par_shares_falls_back_to_baostock_in_statutory_lag(tmp_path: Path):
    """Zijin Mining (601899.SH, 0.1-RMB par): empty Eastmoney shares must not shadow valid BaoStock
    shares in statutory_lag mode (both fill='none' and fill='await')."""
    class _EmEmptyShares(Source):
        id = "eastmoney"
        research_pit_flags = {"shares": (False, True)}
        descriptor = {
            "name": "Eastmoney",
            "sourceIds": ["eastmoney"],
            "kinds": ["shares"],
            "assetClasses": ["equity"],
            "credentials": "none",
            "paid": False,
            "supports": ["research"],
            "settings": [],
        }

        def __init__(self):
            self.settings: dict[str, Any] = {}
            self.key_configured = False
            self.configured_secrets: set[str] = set()
            self.secret_digest = None

        async def describe(self, source_id: str) -> dict:
            return coverage(
                [row({"markets": ["CN"], "assetClasses": ["equity"]}, "shares", point_in_time=False, statutory_lag=True, completeness="full")],
                concurrency=1,
                rpm=60,
            )

        async def research(self, source_id, target, kind):
            return []  # 0.1-RMB par stock rejected by validate_par_value_shares

    class _BaoShares(Source):
        id = "baostock"
        research_pit_flags = {"shares": (True, False)}
        descriptor = {
            "name": "Baostock",
            "sourceIds": ["baostock"],
            "kinds": ["shares"],
            "assetClasses": ["equity"],
            "credentials": "none",
            "paid": False,
            "supports": ["research"],
            "settings": [],
        }

        def __init__(self):
            self.settings: dict[str, Any] = {}
            self.key_configured = False
            self.configured_secrets: set[str] = set()
            self.secret_digest = None

        async def describe(self, source_id: str) -> dict:
            return coverage(
                [row({"markets": ["CN"], "assetClasses": ["equity"]}, "shares", point_in_time=True, statutory_lag=False, completeness="partial")],
                concurrency=1,
                rpm=30,
            )

        async def research(self, source_id, target, kind):
            return [{
                "date": str(ns_of_date("2025-03-31")),
                "shares": "26577573940",
                "kind": "outstanding",
                "knownAt": str(ns_of_date("2025-04-22")),
            }]

    async def scenario():
        market = Market(None, tmp_path / "m_zijin", sources=[_EmEmptyShares(), _BaoShares()])
        await market.start(load_catalogs=False)
        try:
            zj_id = _register_equity(market, "CN", "601899.SH", "Zijin Mining", "CNY", "XSHG")
            market.research.write_shares(
                zj_id,
                {"source": "eastmoney", "pointInTime": False, "statutoryLag": True, "filingDateMode": "statutory_lag", "rows": []},
                source="eastmoney",
            )
            market.research.write_shares(
                zj_id,
                {
                    "source": "baostock",
                    "pointInTime": True,
                    "statutoryLag": False,
                    "filingDateMode": "strict",
                    "rows": [{
                        "date": str(ns_of_date("2025-03-31")),
                        "shares": "26577573940",
                        "kind": "outstanding",
                        "knownAt": str(ns_of_date("2025-04-22")),
                    }],
                },
                source="baostock",
            )

            # fill="none" skips Eastmoney's empty shares doc and returns BaoStock
            res_offline = await market.public.research({
                "data": "shares",
                "symbols": ["601899.SH"],
                "pitMode": "statutory_lag",
                "fill": "none",
            })
            assert len(res_offline["rows"]) == 1
            assert _rows_as_dicts(res_offline)[0]["shares"] == "26577573940"

            # fill="await" also falls back from Eastmoney's empty shares to BaoStock
            res_await = await market.public.research({
                "data": "shares",
                "symbols": ["601899.SH"],
                "pitMode": "statutory_lag",
                "fill": "await",
            })
            assert len(res_await["rows"]) == 1
            assert _rows_as_dicts(res_await)[0]["shares"] == "26577573940"
        finally:
            await market.close()

    _run(scenario())


def test_p2_1_sp500_cap_uses_cached_yahoo_shares_and_direct_ytd_split_recompute_and_sec_wa_diluted(tmp_path: Path):
    """Covers P2-1 (_resolve_sp500_cap pit_mode=None), P2-1(B) (direct_ytd epsQuarterBase cross-split
    pruning when actions arrive after financials), and P2-4(B) (SEC multi-class WA Basic -> Diluted fallback)."""
    from modules.market.backend.sources.eastmoney import parse_eastmoney_f10
    from modules.market.backend.sources.sec import parse_company_shares

    # 1) P2-4(B): SEC multi-class where dei, bs, and WA Basic diverge >1%, while WA Diluted is consolidated
    sec_payload = {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {"end": "2024-06-30", "val": 1_000_000_000, "filed": "2024-08-01", "form": "10-Q", "accn": "0001"},
                            {"end": "2024-06-30", "val": 500_000_000, "filed": "2024-08-01", "form": "10-Q", "accn": "0001"},
                        ]
                    }
                }
            },
            "us-gaap": {
                "WeightedAverageNumberOfSharesOutstandingBasic": {
                    "units": {
                        "shares": [
                            {"start": "2024-04-01", "end": "2024-06-30", "val": 1_000_000_000, "filed": "2024-08-01", "form": "10-Q", "accn": "0001"},
                            {"start": "2024-04-01", "end": "2024-06-30", "val": 500_000_000, "filed": "2024-08-01", "form": "10-Q", "accn": "0001"},
                        ]
                    }
                },
                "WeightedAverageNumberOfDilutedSharesOutstanding": {
                    "units": {
                        "shares": [
                            {"start": "2024-04-01", "end": "2024-06-30", "val": 1_550_000_000, "filed": "2024-08-01", "form": "10-Q", "accn": "0001"},
                        ]
                    }
                },
            },
        }
    }
    sh_payload = parse_company_shares(sec_payload)
    assert len(sh_payload.rows) == 1
    assert sh_payload.rows[0]["shares"] == "1550000000"

    # 2) P2-1(B) & P2-1 inside Market
    async def scenario():
        market = Market(None, tmp_path / "m_p2", sources=[])
        try:
            # P2-1: _resolve_sp500_cap reads locally cached non-PIT Yahoo US shares
            us_id = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            market.research.write_shares(
                us_id,
                {
                    "source": "yfinance",
                    "pointInTime": False,
                    "statutoryLag": False,
                    "filingDateMode": "none",
                    "rows": [{"date": str(ns_of_date("2025-03-31")), "shares": "15000000000", "kind": "outstanding", "knownAt": str(ns_of_date("2025-03-31"))}],
                },
                source="yfinance",
            )
            cap = market.board._us._resolve_sp500_cap("AAPL", us_id, 200.0, {}, market.research.documents["market_cap"])
            assert cap == pytest.approx(200.0 * 15_000_000_000.0)

            # P2-1(B): 0.1-RMB par CN stock fetched BEFORE split actions arrive -> epsQuarterBase tags
            # direct_ytd + ytdStart, and after split arrives MergedStore & research.read drop distorted Q2!
            cn_id = _register_equity(market, "CN", "601899.SH", "Zijin", "CNY", "XSHG")
            cn_rec = market.identity.record(cn_id)
            assert cn_rec is not None
            income_items = [
                # 2024 Q1 (pre-split): EPS=0.40, NI=400M -> implied shares 1B; SHARE_CAPITAL=100M (0.1 par!)
                {"REPORT_DATE": "2024-03-31", "NOTICE_DATE": "2024-04-20", "PARENT_NETPROFIT": 4e8, "BASIC_EPS": 0.40, "DILUTED_EPS": 0.40},
                # 2024 H1 (post 2:1 split on 2024-05-15): YTD EPS=0.50 -> naive Q2=0.50-0.40=0.10 (distorted!)
                {"REPORT_DATE": "2024-06-30", "NOTICE_DATE": "2024-08-20", "PARENT_NETPROFIT": 10e8, "BASIC_EPS": 0.50, "DILUTED_EPS": 0.50},
                # 2025 Q1: EPS=0.24 (vs split-adj 2024 Q1 0.40/2=0.20 -> +0.20 YoY!)
                {"REPORT_DATE": "2025-03-31", "NOTICE_DATE": "2025-04-20", "PARENT_NETPROFIT": 4.8e8, "BASIC_EPS": 0.24, "DILUTED_EPS": 0.24},
                # 2025 H1: YTD EPS=0.54 -> Q2=0.30 (if paired with distorted 2024 Q2=0.10 -> fake +200% YoY!)
                {"REPORT_DATE": "2025-06-30", "NOTICE_DATE": "2025-08-20", "PARENT_NETPROFIT": 10.8e8, "BASIC_EPS": 0.54, "DILUTED_EPS": 0.54},
            ]
            balance_items = [
                {"REPORT_DATE": "2024-03-31", "NOTICE_DATE": "2024-04-20", "SHARE_CAPITAL": 1e8},
                {"REPORT_DATE": "2024-06-30", "NOTICE_DATE": "2024-08-20", "SHARE_CAPITAL": 2e8},
                {"REPORT_DATE": "2025-03-31", "NOTICE_DATE": "2025-04-20", "SHARE_CAPITAL": 2e8},
                {"REPORT_DATE": "2025-06-30", "NOTICE_DATE": "2025-08-20", "SHARE_CAPITAL": 2e8},
            ]
            # Step 1: Parse financials BEFORE split actions exist (splits=[])
            em_payload, em_shares = parse_eastmoney_f10("G", income_items, balance_items, [], splits=[])
            assert em_shares == []  # 0.1-RMB par rejected!
            q_base = em_payload.meta["epsQuarterBase"]
            q2_2024_entry = next(e for e in q_base if e["periodEnd"] == "2024-06-30")
            assert q2_2024_entry["source"] == "direct_ytd"
            assert q2_2024_entry["ytdStart"] == "2024-03-31"

            market.research.write_financials(
                cn_id, {"source": "eastmoney", **em_payload.meta, "rows": em_payload.rows}, source="eastmoney"
            )
            market.merged.ensure_synced()

            # Step 2: Later, 2:1 split on 2024-05-15 arrives via actions -> triggers eps_yoy recomputation
            sh_tz = market_timezone("CN")
            market.actions.write(
                cn_id,
                [{
                    "exDate": str(local_day_start_ns(date(2024, 5, 15), sh_tz)),
                    "kind": "split",
                    "ratio": "2",
                    "knownAt": str(normalize_known_at_ns("2024-05-01", sh_tz)),
                }],
                start=ns_of_date("2024-01-01"),
                end=ns_of_date("2025-12-31"),
                source="baostock",
                revision=1,
            )
            tbl = market.merged.read_financials()
            eps_yoy_rows = [
                (p_end, val)
                for m, p_end, val in zip(
                    tbl["metric"].to_pylist(),
                    tbl["periodEnd"].to_pylist(),
                    tbl["value"].to_pylist(),
                    strict=True,
                )
                if m == "eps_yoy"
            ]
            # Only 2025-03-31 (+0.20) remains; distorted 2025-06-30 (+2.00) was pruned!
            assert len(eps_yoy_rows) == 1
            assert eps_yoy_rows[0][0] == local_day_start_ns(date(2025, 3, 31), sh_tz)
            assert eps_yoy_rows[0][1] == pytest.approx(0.20, rel=1e-6)

            read_yoy = await market.research.read({
                "kind": "financials",
                "instruments": [cn_rec],
                "metrics": ["eps_yoy"],
                "pitMode": "statutory_lag",
                "fill": "none",
            })
            assert len(read_yoy["columns"]["value"]) == 1
            assert float(read_yoy["columns"]["value"][0]) == pytest.approx(0.20, rel=1e-6)
        finally:
            await market.close()

    _run(scenario())
