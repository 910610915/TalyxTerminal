"""D1 Wave 2A: Market 4 Remaining Financial Sources (Sharadar SF1, Tushare Pro, BaoStock, Eastmoney F10).

All fixtures are inline synthetic payloads (zero dependence on restricted recorded fixtures).
Covers:
1. Sharadar SF1: ARQ/ART/ARY -> 29 canonical metrics + raw:sharadar:<col>, datekey vs lastupdated,
   double-factor unadjustment (10-for-1 split S_after + BABA 8:1 ADR sharefactor), delisted
   permaticker lookup via table="SF1", dividends_paid_ttm = max(-ncfdiv, 0), and shares kind.
2. Tushare Pro: report_type="1" consolidated statements + fina_indicator, update_flag 0/1
   restatements (revision + 1 ONLY when ann_date > f_ann_date), Asia/Shanghai EOD knownAt,
   comp_type="2" bank gross_profit_ttm omitted, 40203 dataKind="financials" across all 4 APIs,
   and dividends_paid_ttm omitted (never c_pay_dist_dpcp_int_exp).
3. BaoStock: 5-endpoint quarterly financials with Moutai 2024Q1-Q4 + 2023Q1-Q4 fixture,
   liabilityToAsset=0.001832 bug fix -> debt_to_assets=0.183242, assetToEquity=0.8 -> omitted,
   parent netProfit * dupontPnitoni, guarded MBRevenue/npMargin fallback, YTD->FQ/TTM margins &
   YoY, Q4-only roe_ttm, resumable research_parts, CSI 300 x 5yr ~44 min ETA, and lock-safe
   shares reuse without overwriting Tushare.
4. Eastmoney F10 (Scheme 1A): G/B/I/S 4-industry routing + probe & cached f10IndustryTable (0
   probes on refresh), SHARE_CAPITAL par-value guard rejecting 0.1-RMB par (601899.SH), pre-IPO
   listedFrom filter, statutory deadline clamping (overwritten 2026-04-17 -> 2025-05-01, fresh
   2026-04-03 -> 2026-04-03 23:59:59 CST), strict vs statutory_lag routing, and zero-overwrite
   coexistence with BaoStock.
"""

from __future__ import annotations

import asyncio
import gc
import json
import math
import tracemalloc
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, now_ns, ns_of_date
from modules.market.backend.financials_eval import (
    ShareObservation,
    SplitEvent,
    effective_pit_shares,
)
from modules.market.backend.financials_norm import (
    CANONICAL_VERSION,
    STANDARD_STORED_METRICS,
    STANDARD_STORED_SET,
    local_day_end_ns,
    local_day_start_ns,
    normalize_known_at_ns,
)
from modules.market.backend.research import BULK_DOC_MAX_CACHED, doc_key
from modules.market.backend.sources.baostock import build_baostock_financials
from modules.market.backend.sources.eastmoney import (
    clamp_eastmoney_known_at,
    extract_eastmoney_shares,
    parse_eastmoney_f10,
    prefix_from_org_type,
    route_f10_prefix,
)
from modules.market.backend.sources.sec import parse_company_facts, parse_company_shares
from modules.market.backend.sources.sharadar import (
    parse_sharadar_sf1,
    parse_sharadar_shares,
    split_factor_after,
    unadjusted_traded_shares,
)
from modules.market.backend.sources.tushare import parse_tushare_financials
from modules.market.backend.store import DocumentStore
from tests.fixtures.market.replay import ReplayEgress

NY_TZ = "America/New_York"
SH_TZ = "Asia/Shanghai"


def _run(coro):
    return asyncio.run(coro)


def _table(fields: list[str], rows: list[list[Any]], cursor: str | None = None) -> dict[str, Any]:
    return {
        "datatable": {"columns": [{"name": name} for name in fields], "data": rows},
        "meta": {"next_cursor_id": cursor},
    }


def _register_equity(
    market: Market,
    mkt: str,
    code: str,
    name: str,
    currency: str,
    cal: str,
    *,
    source: str = "test",
    source_key: str | None = None,
    listed_from: str | None = None,
    delisted_at: str | None = None,
) -> str:
    item: dict[str, Any] = {
        "code": code,
        "name": name,
        "assetClass": "equity",
        "currency": currency,
        "calendarId": cal,
    }
    if source_key is not None:
        item["sourceKey"] = source_key
    if listed_from is not None:
        item["listedFrom"] = str(local_day_start_ns(date.fromisoformat(listed_from), SH_TZ if mkt == "CN" else NY_TZ))
    if delisted_at is not None:
        item["delistedAt"] = str(local_day_start_ns(date.fromisoformat(delisted_at), SH_TZ if mkt == "CN" else NY_TZ))
    return market.identity.upsert_listings(mkt, [item], source=source)[0]


# ── 1. Sharadar SF1 + Double-Factor Unadjustment + Delisted + Shares ────────


def test_sharadar_sf1_all_29_metrics_datekey_split_unadj_and_adr():
    sf1_fields = [
        "ticker", "dimension", "calendardate", "datekey", "reportperiod", "lastupdated",
        "revenue", "gp", "opinc", "ebitda", "netinccmn", "epsdil",
        "ncfo", "fcf", "rnd", "ncfdiv",
        "assets", "liabilities", "equity", "cashneq", "debt", "assetsc", "liabilitiesc",
        "sharesbas", "sharefactor",
    ]
    # 10-for-1 split on 2024-06-10 -> pre-split rows (<= 2024-03-31) have S_after=10.0; post-split (>= 2024-06-30) have S_after=1.0.
    # datekey is strictly used as knownAt; lastupdated is a MUCH later revision timestamp and must NEVER become knownAt!
    sf1_rows = [
        # 2023Q2 ARQ (for YoY anchor)
        ["NVDA", "ARQ", "2023-06-30", "2023-08-28", "2023-06-30", "2026-01-15",
         13_500, 9_500, 6_800, 7_200, 6_000, 0.25,
         6_300, 6_000, 2_000, -100,
         49_500, 22_000, 27_500, 16_000, 9_700, 28_800, 10_300,
         24_700_000_000, 1.0],
        # 2024Q1 ARQ (pre-split! sharesbas=24.6B split-adj -> 2.46B actual pre-split; epsdil=0.60 split-adj -> 6.00 actual)
        ["NVDA", "ARQ", "2024-03-31", "2024-05-29", "2024-03-31", "2026-01-15",
         26_000, 20_400, 16_900, 17_300, 14_880, 0.60,
         15_300, 14_900, 2_720, -98,
         77_000, 27_900, 49_100, 31_400, 9_700, 53_700, 15_200,
         24_600_000_000, 1.0],
        # 2024Q1 ART (pre-split epsdil=1.71 split-adj -> 17.10 unadjusted!)
        ["NVDA", "ART", "2024-03-31", "2024-05-29", "2024-03-31", "2026-01-15",
         79_800, 60_000, 48_000, 49_600, 42_600, 1.71,
         43_000, 41_500, 9_500, -395,
         77_000, 27_900, 49_100, 31_400, 9_700, 53_700, 15_200,
         24_600_000_000, 1.0],
        # 2024Q2 ARQ (post-split! S_after=1.0; sharesbas=24.6B -> 24.6B actual; epsdil=0.67 same-basis -> YoY vs 0.25 = +168%)
        ["NVDA", "ARQ", "2024-06-30", "2024-08-28", "2024-06-30", "2026-01-15",
         30_000, 22_500, 18_600, 19_100, 16_600, 0.67,
         14_500, 13_500, 3_090, -246,
         85_200, 27_000, 58_200, 34_800, 8_500, 59_600, 14_000,
         24_600_000_000, 1.0],
        # 2024Q2 ART (post-split epsdil=2.13 -> 2.13 unadjusted)
        ["NVDA", "ART", "2024-06-30", "2024-08-28", "2024-06-30", "2026-01-15",
         96_300, 73_000, 59_800, 61_500, 53_200, 2.13,
         51_200, 49_000, 10_600, -541,
         85_200, 27_000, 58_200, 34_800, 8_500, 59_600, 14_000,
         24_600_000_000, 1.0],
        # Row with missing datekey -> dropped into MissingKnownAtTracker!
        ["NVDA", "ARQ", "2024-09-30", None, "2024-09-30", "2026-01-15",
         35_000, 26_000, 21_800, 22_300, 19_300, 0.78,
         17_600, 16_800, 3_390, -245,
         96_000, 30_000, 66_000, 38_500, 8_500, 67_000, 16_500,
         24_500_000_000, 1.0],
    ]
    splits = [(date(2024, 6, 10), 10.0)]

    assert split_factor_after(date(2024, 3, 31), splits) == pytest.approx(10.0)
    assert split_factor_after(date(2024, 6, 30), splits) == pytest.approx(1.0)
    assert unadjusted_traded_shares(24_600_000_000, 1.0, date(2024, 3, 31), splits) == pytest.approx(2_460_000_000.0)
    assert unadjusted_traded_shares(24_600_000_000, 1.0, date(2024, 6, 30), splits) == pytest.approx(24_600_000_000.0)

    payload = parse_sharadar_sf1(sf1_fields, sf1_rows, splits=splits)
    assert payload.meta["canonicalVersion"] == CANONICAL_VERSION
    assert payload.meta["pointInTime"] is True
    assert payload.meta["filingDateMode"] == "strict"
    assert payload.meta["reportingCadence"] == "quarterly"
    assert payload.meta["droppedMissingKnownAt"]["count"] == 1

    std_rows = [r for r in payload.rows if r["scope"] == "standard"]
    assert {r["metric"] for r in std_rows} == STANDARD_STORED_SET

    # Verify knownAt strictly uses datekey (NY EOD 23:59:59.999999999), NEVER lastupdated (2026-01-15)!
    end_q1 = str(local_day_start_ns(date(2024, 3, 31), NY_TZ))
    end_q2 = str(local_day_start_ns(date(2024, 6, 30), NY_TZ))
    q1_map = {r["metric"]: r for r in std_rows if r["periodEnd"] == end_q1}
    q2_map = {r["metric"]: r for r in std_rows if r["periodEnd"] == end_q2}

    assert int(q1_map["revenue_ttm"]["knownAt"]) == normalize_known_at_ns("2024-05-29", NY_TZ)
    assert int(q1_map["revenue_ttm"]["knownAt"]) != normalize_known_at_ns("2026-01-15", NY_TZ)

    # Pre-split eps_ttm unadjusted by S_after=10 -> 1.71 * 10 = 17.1; post-split eps_ttm -> 2.13 * 1 = 2.13
    assert float(q1_map["eps_ttm"]["value"]) == pytest.approx(17.1)
    assert float(q2_map["eps_ttm"]["value"]) == pytest.approx(2.13)
    # Same-basis epsdil(ARQ) YoY across the split: (0.67 - 0.25) / 0.25 = 1.68 (ZERO 10x split distortion!)
    assert float(q2_map["eps_yoy"]["value"]) == pytest.approx((0.67 - 0.25) / 0.25, rel=1e-6)
    assert float(q2_map["revenue_yoy"]["value"]) == pytest.approx((30_000 - 13_500) / 13_500, rel=1e-6)
    assert float(q2_map["net_income_yoy"]["value"]) == pytest.approx((16_600 - 6_000) / 6_000, rel=1e-6)
    # dividends_paid_ttm = max(-ncfdiv, 0) = 541
    assert float(q2_map["dividends_paid_ttm"]["value"]) == pytest.approx(541.0)
    assert float(q2_map["net_debt_mrq"]["value"]) == pytest.approx(8_500.0 - 34_800.0)
    assert float(q2_map["current_ratio"]["value"]) == pytest.approx(59_600.0 / 14_000.0, rel=1e-6)
    assert float(q2_map["roe_ttm"]["value"]) == pytest.approx(53_200.0 / 58_200.0, rel=1e-6)

    # Raw numeric rows present with raw:sharadar:<col> and never lastupdated
    raw_metrics = {r["metric"] for r in payload.rows if r["scope"] == "raw"}
    assert "raw:sharadar:revenue" in raw_metrics
    assert "raw:sharadar:sharefactor" in raw_metrics
    assert "raw:sharadar:lastupdated" not in raw_metrics

    # Shares parsing: 10-for-1 split restores pre-split 2.46B shares and post-split 24.6B shares
    sh_payload = parse_sharadar_shares(sf1_fields, sf1_rows, splits=splits)
    sh_by_day = {r["date"]: int(r["shares"]) for r in sh_payload.rows}
    assert sh_by_day[end_q1] == 2_460_000_000
    assert sh_by_day[end_q2] == 24_600_000_000

    # BABA 8:1 ADR (sharefactor=0.125, ARY annual-only): 20B ordinary shares * 0.125 = 2.5B ADS!
    baba_rows = [
        ["BABA", "ARY", "2024-12-31", "2025-05-22", "2025-03-31", "2026-01-01",
         996_000, 390_000, 140_000, 170_000, 120_000, 48.0,
         160_000, 110_000, 55_000, 25.0,  # positive ncfdiv -> dividends_paid_ttm = 0.0
         1_800_000, 700_000, 1_100_000, 400_000, 200_000, 750_000, 420_000,
         20_000_000_000, 0.125],
    ]
    baba_sh = parse_sharadar_shares(sf1_fields, baba_rows, splits=[])
    assert len(baba_sh.rows) == 1
    assert int(baba_sh.rows[0]["shares"]) == 2_500_000_000
    baba_fin = parse_sharadar_sf1(sf1_fields, baba_rows, splits=[], default_currency="CNY")
    assert baba_fin.meta["reportingCadence"] == "annual"
    baba_div = next(r for r in baba_fin.rows if r["metric"] == "dividends_paid_ttm")
    assert float(baba_div["value"]) == 0.0


def test_sharadar_delisted_sf1_permaticker_lookup_shares_and_ranking(tmp_path: Path):
    async def scenario():
        egress = ReplayEgress()
        seen_ticker_params: list[dict[str, Any]] = []

        def _tickers(_url, params):
            seen_ticker_params.append(dict(params))
            if params.get("table") == "SF1" and params.get("permaticker") == "12345":
                return _table(["ticker", "permaticker", "currency"], [["SIVB1", 12345, "USD"]])
            return _table(["ticker", "permaticker", "currency"], [])

        sf1_cols = [
            "ticker", "dimension", "calendardate", "datekey", "reportperiod", "lastupdated",
            "revenue", "gp", "opinc", "ebitda", "netinccmn", "epsdil",
            "ncfo", "fcf", "rnd", "ncfdiv",
            "assets", "liabilities", "equity", "cashneq", "debt", "assetsc", "liabilitiesc",
            "sharesbas", "sharefactor",
        ]
        sf1_data = [
            ["SIVB1", "ARQ", "2022-12-31", "2023-02-24", "2022-12-31", "2024-01-01",
             1_500, None, 500, None, 275, 4.62,
             300, 280, None, -10,
             211_793, 195_498, 16_295, 13_803, 18_000, None, None,
             59_200_000, 1.0],
            ["SIVB1", "ART", "2022-12-31", "2023-02-24", "2022-12-31", "2024-01-01",
             6_000, None, 2_100, None, 1_509, 25.35,
             1_200, 1_100, None, -40,
             211_793, 195_498, 16_295, 13_803, 18_000, None, None,
             59_200_000, 1.0],
        ]
        egress.add("/TICKERS.json", _tickers)
        egress.add("/ACTIONS.json", _table(["date", "action", "ticker", "value"], []))
        egress.add(lambda u, p: "/SF1.json" in u and p.get("ticker") == "SIVB1", _table(sf1_cols, sf1_data))

        market = Market(None, tmp_path / "m", egress=egress)
        await market.start(load_catalogs=False)
        try:
            await market.admin.configure("sec", {"contactEmail": "user@example.com"}, allow_secrets=False)
            await market.admin.configure("sharadar", {"apiKey": "test-key"}, allow_secrets=True)
            sivb_id = _register_equity(
                market, "US", "SIVB", "SVB Financial", "USD", "XNYS",
                source="sharadar", source_key="12345", delisted_at="2023-03-10",
            )
            rec = market.identity.record(sivb_id)
            assert rec is not None

            # Sharadar ranks strictly above SEC for US financials when configured.
            assert market.research.source_for(rec, "financials", pit_mode="strict") == "sharadar"
            assert market.research.source_for(rec, "shares", pit_mode="strict") == "sharadar"

            fin_page = await market.research.read({"kind": "financials", "instruments": [rec], "fill": "await"})
            assert any(p.get("table") == "SF1" and p.get("permaticker") == "12345" for p in seen_ticker_params)
            assert fin_page["coverage"][0]["sourceId"] == "sharadar"
            metrics = dict(zip(fin_page["columns"]["metric"], fin_page["columns"]["value"], strict=True))
            assert float(metrics["revenue_ttm"]) == pytest.approx(6_000.0)
            assert float(metrics["book_value_mrq"]) == pytest.approx(16_295.0)

            sh_page = await market.research.read({"kind": "shares", "instruments": [rec], "fill": "await"})
            assert sh_page["coverage"][0]["sourceId"] == "sharadar"
            assert sh_page["columns"]["shares"] == ["59200000"]
        finally:
            await market.close()

    _run(scenario())


# ── 2. Tushare Pro Consolidated Financials + update_flag + comp_type + 40203 ─


def test_tushare_consolidated_restatements_bank_and_40203(tmp_path: Path):
    inc_fields = [
        "ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "comp_type", "update_flag",
        "total_revenue", "revenue", "oper_cost", "operate_profit", "n_income_attr_p", "rd_exp", "diluted_eps", "basic_eps",
    ]
    bs_fields = [
        "ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "comp_type", "update_flag",
        "total_assets", "total_liab", "total_hldr_eqy_exc_min_int", "money_cap",
        "st_borr", "lt_borr", "bond_payable", "non_cur_liab_due_1y",
        "total_cur_assets", "total_cur_liab", "total_share",
    ]
    cf_fields = [
        "ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "comp_type", "update_flag",
        "n_cashflow_act", "c_pay_acq_const_fiolta", "c_pay_dist_dpcp_int_exp",
        "depr_fa_coga_dpba", "amort_intang_assets", "lt_amort_deferred_exp",
    ]
    fi_fields = ["ts_code", "ann_date", "end_date", "update_flag", "ebitda"]

    # General enterprise (comp_type="1") covering 2023Q1..2024Q4 with a restatement on 2024Q4:
    # - 2024Q4 update_flag="0" announced 20250402: revenue=174_000
    # - 2024Q4 update_flag="1" announced 20250425 (> f_ann_date 20250402): revenue=176_000 -> revision=1!
    # - 2024Q3 has update_flag="0" AND update_flag="1" with SAME ann_date==f_ann_date -> NO spurious revision!
    # - One corrupt row missing both f_ann_date and ann_date -> tracked in droppedMissingKnownAt!
    inc_items = [
        ["600519.SH", "20230426", "20230426", "20230331", "1", "1", "0", 39_000, 38_700, 3_000, 29_000, 20_800, 120, 16.5, 16.5],
        ["600519.SH", "20230803", "20230803", "20230630", "1", "1", "0", 70_000, 69_500, 5_600, 50_000, 36_000, 240, 28.6, 28.6],
        ["600519.SH", "20231021", "20231021", "20230930", "1", "1", "0", 105_000, 104_200, 8_400, 74_000, 52_900, 360, 42.1, 42.1],
        ["600519.SH", "20240403", "20240403", "20231231", "1", "1", "0", 150_000, 149_000, 12_000, 103_000, 74_700, 500, 59.5, 59.5],
        ["600519.SH", "20240427", "20240427", "20240331", "1", "1", "0", 46_000, 45_700, 3_500, 33_000, 24_000, 150, 19.1, 19.1],
        ["600519.SH", "20240809", "20240809", "20240630", "1", "1", "0", 83_000, 82_400, 6_600, 58_000, 41_700, 300, 33.2, 33.2],
        # Same-day update_flag="1" (ann_date == f_ann_date) -> must NOT create revision=1
        ["600519.SH", "20241026", "20241026", "20240930", "1", "1", "0", 123_000, 122_000, 9_800, 86_000, 60_800, 450, 48.4, 48.4],
        ["600519.SH", "20241026", "20241026", "20240930", "1", "1", "1", 123_000, 122_000, 9_800, 86_000, 60_800, 450, 48.4, 48.4],
        # Restated FY2024 (ann_date 20250425 > f_ann_date 20250402) -> creates revision=1!
        ["600519.SH", "20250402", "20250402", "20241231", "1", "1", "0", 174_000, 172_500, 14_000, 119_000, 86_200, 600, 68.6, 68.6],
        ["600519.SH", "20250425", "20250402", "20241231", "1", "1", "1", 176_000, 174_500, 14_000, 121_000, 87_200, 600, 69.4, 69.4],
        # Missing dates -> dropped into MissingKnownAtTracker
        ["600519.SH", None, None, "20221231", "1", "1", "0", 127_000, 126_000, 10_000, 87_000, 62_700, 400, 49.9, 49.9],
    ]
    bs_items = [
        ["600519.SH", "20250402", "20250402", "20241231", "1", "1", "1",
         298_945, 57_000, 233_100, 160_000, 0, 0, 0, 0, 240_000, 50_000, 1_256],
    ]
    cf_items = [
        ["600519.SH", "20240403", "20240403", "20231231", "1", "1", "1", 66_500, 3_500, 59_000, 1_800, 200, 100],
        ["600519.SH", "20250402", "20250402", "20241231", "1", "1", "1", 92_400, 4_200, 64_000, 2_000, 300, 100],
    ]
    fi_items = [
        ["600519.SH", "20250402", "20241231", "1", 122_500],
    ]

    payload = parse_tushare_financials(
        income=(inc_fields, inc_items),
        balancesheet=(bs_fields, bs_items),
        cashflow=(cf_fields, cf_items),
        fina_indicator=(fi_fields, fi_items),
    )
    assert payload.meta["pointInTime"] is True
    assert payload.meta["filingDateMode"] == "strict"
    assert payload.meta["droppedMissingKnownAt"]["count"] == 1

    std_rows = [r for r in payload.rows if r["scope"] == "standard"]
    std_metrics = {r["metric"] for r in std_rows}
    # All 29 standard metrics EXCEPT dividends_paid_ttm (strictly omitted for CN; NEVER uses c_pay_dist_dpcp_int_exp!)
    assert std_metrics == STANDARD_STORED_SET - {"dividends_paid_ttm"}
    assert "dividends_paid_ttm" not in std_metrics

    end_24fy = str(local_day_start_ns(date(2024, 12, 31), SH_TZ))
    end_24q3 = str(local_day_start_ns(date(2024, 9, 30), SH_TZ))
    rev_fy24 = [r for r in std_rows if r["metric"] == "revenue_ttm" and r["periodEnd"] == end_24fy]
    assert len(rev_fy24) == 2
    assert [r["revision"] for r in rev_fy24] == [0, 1]
    assert [float(r["value"]) for r in rev_fy24] == [174_000.0, 176_000.0]
    assert int(rev_fy24[0]["knownAt"]) == local_day_end_ns(date(2025, 4, 2), SH_TZ)
    assert int(rev_fy24[1]["knownAt"]) == local_day_end_ns(date(2025, 4, 25), SH_TZ)

    # Same-day update_flag="1" on 2024Q3 must NOT create a second revision
    rev_q3 = [r for r in std_rows if r["metric"] == "revenue_ttm" and r["periodEnd"] == end_24q3]
    assert len(rev_q3) == 1 and rev_q3[0]["revision"] == 0

    # Bank (comp_type="2") forces gross_profit_ttm and gross_margin_ttm omitted/NaN!
    bank_inc = [
        ["600036.SH", "20250326", "20250326", "20241231", "1", "2", "0", 337_500, 337_500, 110_000, 178_000, 148_300, 0, 5.66, 5.66],
    ]
    bank_bs = [
        ["600036.SH", "20250326", "20250326", "20241231", "1", "2", "0", 12_150_000, 10_900_000, 1_100_000, 600_000, None, None, None, None, None, None, 25_220],
    ]
    bank_payload = parse_tushare_financials(
        income=(inc_fields, bank_inc),
        balancesheet=(bs_fields, bank_bs),
        cashflow=(cf_fields, []),
        fina_indicator=(fi_fields, []),
    )
    bank_metrics = {r["metric"] for r in bank_payload.rows if r["scope"] == "standard"}
    assert "gross_profit_ttm" not in bank_metrics
    assert "gross_margin_ttm" not in bank_metrics
    assert "net_debt_mrq" not in bank_metrics
    assert "revenue_ttm" in bank_metrics and "roe_ttm" in bank_metrics

    # Verify TushareSource API calls use report_type="1" for raw statements AND 40203 maps all 4 APIs to dataKind="financials"
    async def scenario():
        egress = ReplayEgress()
        seen_calls: list[tuple[str, dict[str, Any]]] = []

        def _tushare_ok(_url, body):
            api = body["api_name"]
            seen_calls.append((api, {k: v for k, v in body.items() if k != "api_name"}))
            if api == "income":
                return {"code": 0, "data": {"fields": inc_fields, "items": inc_items[:4]}}
            if api == "balancesheet":
                return {"code": 0, "data": {"fields": bs_fields, "items": bs_items}}
            if api == "cashflow":
                return {"code": 0, "data": {"fields": cf_fields, "items": cf_items}}
            if api == "fina_indicator":
                return {"code": 0, "data": {"fields": fi_fields, "items": fi_items}}
            return {"code": 0, "data": {"fields": [], "items": []}}

        egress.add("api.tushare.pro", _tushare_ok)
        market = Market(None, tmp_path / "m_ts", egress=egress)
        await market.start(load_catalogs=False)
        try:
            await market.admin.configure("tushare", {"token": "tok"}, allow_secrets=True)
            cn_id = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG")
            rec = market.identity.record(cn_id)
            assert rec is not None

            # Tushare ranks #1 for CN in both strict and statutory_lag!
            assert market.research.source_for(rec, "financials", pit_mode="strict") == "tushare"
            assert market.research.source_for(rec, "financials", pit_mode="statutory_lag") == "tushare"

            page = await market.research.read({"kind": "financials", "instruments": [rec], "fill": "await"})
            assert page["coverage"][0]["sourceId"] == "tushare"
            by_api = dict(seen_calls)
            assert by_api["income"] == {"ts_code": "600519.SH", "report_type": "1"}
            assert by_api["balancesheet"] == {"ts_code": "600519.SH", "report_type": "1"}
            assert by_api["cashflow"] == {"ts_code": "600519.SH", "report_type": "1"}
            assert by_api["fina_indicator"] == {"ts_code": "600519.SH"}
        finally:
            await market.close()

        # Verify 40203 error maps all 4 financial APIs to dataKind == "financials"
        egress_err = ReplayEgress()
        egress_err.add("api.tushare.pro", {"code": 40203, "msg": "抱歉，您没有接口访问权限"})
        market_err = Market(None, tmp_path / "m_ts_err", egress=egress_err)
        await market_err.start(load_catalogs=False)
        try:
            await market_err.admin.configure("tushare", {"token": "tok"}, allow_secrets=True)
            src = market_err.registry.entry("tushare").source
            for api in ("income", "balancesheet", "cashflow", "fina_indicator"):
                with pytest.raises(MarketError) as exc_info:
                    await src._call(api, {"ts_code": "600519.SH"})
                assert exc_info.value.code == "forbidden"
                assert exc_info.value.details["dataKind"] == "financials"
        finally:
            await market_err.close()

    _run(scenario())


# ── 3. BaoStock 5-Endpoint Financials + Bug Fixes + ETA + Lock-Safe Shares ──


def _moutai_baostock_quarters() -> dict[str, dict[str, dict[str, str]]]:
    """Synthetic Moutai 2023Q1-2024Q4 5-endpoint snapshots exercising every BaoStock bug fix."""
    return {
        "2023Q1": {
            "profit": {"code": "sh.600519", "pubDate": "2023-04-26", "statDate": "2023-03-31", "roeAvg": "0.098", "npMargin": "0.53", "gpMargin": "0.925", "netProfit": "21500", "epsTTM": "52.0", "MBRevenue": "38700", "totalShare": "1256197800", "liqaShare": "1256197800"},
            "growth": {"code": "sh.600519", "pubDate": "2023-04-26", "statDate": "2023-03-31", "YOYNI": "0.19"},
            "balance": {"code": "sh.600519", "pubDate": "2023-04-26", "statDate": "2023-03-31", "currentRatio": "4.2", "liabilityToAsset": "0.19", "assetToEquity": "1.234568"},
            "cashflow": {"code": "sh.600519", "pubDate": "2023-04-26", "statDate": "2023-03-31", "CFOToNP": "0.50"},
            "dupont": {"code": "sh.600519", "pubDate": "2023-04-26", "statDate": "2023-03-31", "dupontPnitoni": "0.96"},
        },
        "2023Q2": {
            "profit": {"code": "sh.600519", "pubDate": "2023-08-03", "statDate": "2023-06-30", "roeAvg": "0.17", "npMargin": "0.52", "gpMargin": "0.918", "netProfit": "37500", "epsTTM": "55.0", "MBRevenue": "69500", "totalShare": "1256197800", "liqaShare": "1256197800"},
            "growth": {"code": "sh.600519", "pubDate": "2023-08-03", "statDate": "2023-06-30", "YOYNI": "0.20"},
            "balance": {"code": "sh.600519", "pubDate": "2023-08-03", "statDate": "2023-06-30", "currentRatio": "4.1", "liabilityToAsset": "0.185", "assetToEquity": "1.226994"},
            "cashflow": {"code": "sh.600519", "pubDate": "2023-08-03", "statDate": "2023-06-30", "CFOToNP": "0.80"},
            "dupont": {"code": "sh.600519", "pubDate": "2023-08-03", "statDate": "2023-06-30", "dupontPnitoni": "0.96"},
        },
        "2023Q3": {
            "profit": {"code": "sh.600519", "pubDate": "2023-10-21", "statDate": "2023-09-30", "roeAvg": "0.24", "npMargin": "0.52", "gpMargin": "0.917", "netProfit": "55000", "epsTTM": "57.0", "MBRevenue": "104200", "totalShare": "1256197800", "liqaShare": "1256197800"},
            "growth": {"code": "sh.600519", "pubDate": "2023-10-21", "statDate": "2023-09-30", "YOYNI": "0.19"},
            "balance": {"code": "sh.600519", "pubDate": "2023-10-21", "statDate": "2023-09-30", "currentRatio": "4.3", "liabilityToAsset": "0.18", "assetToEquity": "1.219512"},
            "cashflow": {"code": "sh.600519", "pubDate": "2023-10-21", "statDate": "2023-09-30", "CFOToNP": "0.90"},
            "dupont": {"code": "sh.600519", "pubDate": "2023-10-21", "statDate": "2023-09-30", "dupontPnitoni": "0.96"},
        },
        "2023Q4": {
            "profit": {"code": "sh.600519", "pubDate": "2024-04-03", "statDate": "2023-12-31", "roeAvg": "0.3419", "npMargin": "0.52", "gpMargin": "0.9196", "netProfit": "77500", "epsTTM": "59.49", "MBRevenue": "149000", "totalShare": "1256197800", "liqaShare": "1256197800"},
            "growth": {"code": "sh.600519", "pubDate": "2024-04-03", "statDate": "2023-12-31", "YOYNI": "0.19"},
            "balance": {"code": "sh.600519", "pubDate": "2024-04-03", "statDate": "2023-12-31", "currentRatio": "4.5", "liabilityToAsset": "0.18", "assetToEquity": "1.219512"},
            "cashflow": {"code": "sh.600519", "pubDate": "2024-04-03", "statDate": "2023-12-31", "CFOToNP": "0.86"},
            "dupont": {"code": "sh.600519", "pubDate": "2024-04-03", "statDate": "2023-12-31", "dupontPnitoni": "0.96"},
        },
        # 2024Q1: MBRevenue blank -> must recover revenue via netProfit / npMargin = 25000 / 0.50 = 50000!
        "2024Q1": {
            "profit": {"code": "sh.600519", "pubDate": "2024-04-27", "statDate": "2024-03-31", "roeAvg": "0.105", "npMargin": "0.50", "gpMargin": "0.90", "netProfit": "25000", "epsTTM": "62.0", "MBRevenue": "", "totalShare": "1256197800", "liqaShare": "1256197800"},
            "growth": {"code": "sh.600519", "pubDate": "2024-04-27", "statDate": "2024-03-31", "YOYNI": "0.15"},
            "balance": {"code": "sh.600519", "pubDate": "2024-04-27", "statDate": "2024-03-31", "currentRatio": "4.6", "liabilityToAsset": "0.18", "assetToEquity": "1.22"},
            "cashflow": {"code": "sh.600519", "pubDate": "2024-04-27", "statDate": "2024-03-31", "CFOToNP": "0.40"},
            "dupont": {"code": "sh.600519", "pubDate": "2024-04-27", "statDate": "2024-03-31", "dupontPnitoni": "0.96"},
        },
        # 2024Q2: Measured BaoStock 100x bug! liabilityToAsset=0.001832 (WRONG!), assetToEquity=1.224353 -> debt_to_assets=0.183242!
        "2024Q2": {
            "profit": {"code": "sh.600519", "pubDate": "2024-08-09", "statDate": "2024-06-30", "roeAvg": "0.18", "npMargin": "0.51", "gpMargin": "0.91", "netProfit": "43000", "epsTTM": "64.0", "MBRevenue": "82000", "totalShare": "1256197800", "liqaShare": "1256197800"},
            "growth": {"code": "sh.600519", "pubDate": "2024-08-09", "statDate": "2024-06-30", "YOYNI": "0.16"},
            "balance": {"code": "sh.600519", "pubDate": "2024-08-09", "statDate": "2024-06-30", "currentRatio": "4.7", "liabilityToAsset": "0.001832", "assetToEquity": "1.224353"},
            "cashflow": {"code": "sh.600519", "pubDate": "2024-08-09", "statDate": "2024-06-30", "CFOToNP": "0.85"},
            "dupont": {"code": "sh.600519", "pubDate": "2024-08-09", "statDate": "2024-06-30", "dupontPnitoni": "0.96"},
        },
        # 2024Q3: assetToEquity=0.8 (< 1.0) -> debt_to_assets & debt_to_equity MUST be omitted (NaN)!
        "2024Q3": {
            "profit": {"code": "sh.600519", "pubDate": "2024-10-26", "statDate": "2024-09-30", "roeAvg": "0.26", "npMargin": "0.52", "gpMargin": "0.92", "netProfit": "63000", "epsTTM": "66.0", "MBRevenue": "121000", "totalShare": "1256197800", "liqaShare": "1256197800"},
            "growth": {"code": "sh.600519", "pubDate": "2024-10-26", "statDate": "2024-09-30", "YOYNI": "0.15"},
            "balance": {"code": "sh.600519", "pubDate": "2024-10-26", "statDate": "2024-09-30", "currentRatio": "4.8", "liabilityToAsset": "0.0018", "assetToEquity": "0.8"},
            "cashflow": {"code": "sh.600519", "pubDate": "2024-10-26", "statDate": "2024-09-30", "CFOToNP": "0.92"},
            "dupont": {"code": "sh.600519", "pubDate": "2024-10-26", "statDate": "2024-09-30", "dupontPnitoni": "0.96"},
        },
        # 2024Q4: Annual Q4 -> roe_ttm emitted from profit.roeAvg!
        "2024Q4": {
            "profit": {"code": "sh.600519", "pubDate": "2025-04-03", "statDate": "2024-12-31", "roeAvg": "0.3596", "npMargin": "0.52", "gpMargin": "0.92", "netProfit": "90000", "epsTTM": "68.64", "MBRevenue": "171000", "totalShare": "1256197800", "liqaShare": "1256197800"},
            "growth": {"code": "sh.600519", "pubDate": "2025-04-03", "statDate": "2024-12-31", "YOYNI": "0.15"},
            "balance": {"code": "sh.600519", "pubDate": "2025-04-03", "statDate": "2024-12-31", "currentRatio": "4.9", "liabilityToAsset": "0.0019", "assetToEquity": "1.235"},
            "cashflow": {"code": "sh.600519", "pubDate": "2025-04-03", "statDate": "2024-12-31", "CFOToNP": "1.02"},
            "dupont": {"code": "sh.600519", "pubDate": "2025-04-03", "statDate": "2024-12-31", "dupontPnitoni": "0.96"},
        },
        # Blank pubDate quarter -> dropped into MissingKnownAtTracker
        "2025Q1": {
            "profit": {"code": "sh.600519", "pubDate": "", "statDate": "2025-03-31", "netProfit": "28000", "MBRevenue": "50000"},
            "growth": {},
            "balance": {},
            "cashflow": {},
            "dupont": {"dupontPnitoni": "0.96"},
        },
    }


def test_baostock_moutai_bug_fixes_ytd_ttm_and_omitted_metrics():
    payload = build_baostock_financials(_moutai_baostock_quarters())
    assert payload.replace_rows is True
    assert payload.meta["pointInTime"] is True
    assert payload.meta["filingDateMode"] == "strict"
    assert payload.meta["droppedMissingKnownAt"]["count"] == 1

    std_rows = [r for r in payload.rows if r["scope"] == "standard"]
    std_metrics = {r["metric"] for r in std_rows}
    # Honestly omitted metrics must NOT appear in BaoStock standard output
    for omitted in ("eps_yoy", "fcf_ttm", "roa_ttm", "rd_expense_ttm", "total_assets_mrq", "book_value_mrq", "dividends_paid_ttm"):
        assert omitted not in std_metrics

    end_24q1 = str(local_day_start_ns(date(2024, 3, 31), SH_TZ))
    end_24q2 = str(local_day_start_ns(date(2024, 6, 30), SH_TZ))
    end_24q3 = str(local_day_start_ns(date(2024, 9, 30), SH_TZ))
    end_24q4 = str(local_day_start_ns(date(2024, 12, 31), SH_TZ))

    q1 = {r["metric"]: r for r in std_rows if r["periodEnd"] == end_24q1}
    q2 = {r["metric"]: r for r in std_rows if r["periodEnd"] == end_24q2}
    q3 = {r["metric"]: r for r in std_rows if r["periodEnd"] == end_24q3}
    q4 = {r["metric"]: r for r in std_rows if r["periodEnd"] == end_24q4}

    # 100x bug fix: Moutai 2024Q2 assetToEquity=1.224353 -> debt_to_assets=0.183242 (NOT 0.001832!)
    assert float(q2["debt_to_assets"]["value"]) == pytest.approx(0.183242, abs=1e-6)
    assert float(q2["debt_to_equity"]["value"]) == pytest.approx(0.224353, abs=1e-6)
    # assetToEquity=0.8 (< 1.0) on 2024Q3 -> omitted/NaN!
    assert "debt_to_assets" not in q3
    assert "debt_to_equity" not in q3

    # 2024Q1 MBRevenue blank -> netProfit / npMargin = 25000 / 0.50 = 50000
    assert float(q1["revenue_q"]["value"]) == pytest.approx(50_000.0)
    # 2024Q2 single-quarter revenue = 82000 - 50000 = 32000; 2023Q2 single-quarter = 69500 - 38700 = 30800
    assert float(q2["revenue_q"]["value"]) == pytest.approx(32_000.0)
    assert float(q2["revenue_yoy"]["value"]) == pytest.approx((32_000.0 - 30_800.0) / 30_800.0, rel=1e-6)

    # Parent net income strictly via netProfit * dupontPnitoni (0.96):
    # 2024Q2 FQ = (43000 - 25000) * 0.96 = 17280; 2023Q2 FQ = (37500 - 21500) * 0.96 = 15360
    assert float(q2["net_income_q"]["value"]) == pytest.approx(17_280.0)
    assert float(q2["net_income_yoy"]["value"]) == pytest.approx((17_280.0 - 15_360.0) / 15_360.0, rel=1e-6)

    # TTM gross_margin & net_margin computed from derived TTM totals (NOT YTD gpMargin/npMargin!)
    # 2024Q2 revenue_ttm = 82000 + 149000 - 69500 = 161500
    # 2024Q2 gross_profit_ttm = (82000*0.91) + (149000*0.9196) - (69500*0.918) = 74620 + 137020.4 - 63801 = 147839.4
    expected_rev_ttm_q2 = 82_000.0 + 149_000.0 - 69_500.0
    expected_gp_ttm_q2 = 82_000.0 * 0.91 + 149_000.0 * 0.9196 - 69_500.0 * 0.918
    expected_ni_ttm_q2 = (43_000.0 + 77_500.0 - 37_500.0) * 0.96
    assert float(q2["revenue_ttm"]["value"]) == pytest.approx(expected_rev_ttm_q2, rel=1e-6)
    assert float(q2["gross_profit_ttm"]["value"]) == pytest.approx(expected_gp_ttm_q2, rel=1e-6)
    assert float(q2["gross_margin_ttm"]["value"]) == pytest.approx(expected_gp_ttm_q2 / expected_rev_ttm_q2, rel=1e-6)
    assert float(q2["gross_margin_ttm"]["value"]) != pytest.approx(0.91, abs=1e-4)  # distinct from raw YTD gpMargin!
    assert float(q2["net_margin_ttm"]["value"]) == pytest.approx(expected_ni_ttm_q2 / expected_rev_ttm_q2, rel=1e-6)

    # Q4-only roe_ttm (Q1, Q2, Q3 strictly omitted!)
    assert "roe_ttm" not in q1
    assert "roe_ttm" not in q2
    assert "roe_ttm" not in q3
    assert float(q4["roe_ttm"]["value"]) == pytest.approx(0.3596)

    # pubDate normalized to Asia/Shanghai EOD 23:59:59.999999999
    assert int(q4["roe_ttm"]["knownAt"]) == local_day_end_ns(date(2025, 4, 3), SH_TZ)


def test_baostock_resumable_parts_lock_safe_shares_and_realistic_csi300_eta(tmp_path: Path, monkeypatch):
    async def scenario():
        quarters = _moutai_baostock_quarters()
        market = Market(None, tmp_path / "m_bs", egress=ReplayEgress())
        await market.start(load_catalogs=False)
        try:
            cn_id = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG", listed_from="2001-08-27")
            rec = market.identity.record(cn_id)
            assert rec is not None

            bs_source = market.registry.entry("baostock").source
            ep_by_fn = {
                "query_profit_data": "profit",
                "query_growth_data": "growth",
                "query_balance_data": "balance",
                "query_cash_flow_data": "cashflow",
                "query_dupont_data": "dupont",
            }

            async def fake_query(fn_name: str, _code: str, year: int, quarter: int):
                snap = quarters.get(f"{year}Q{quarter}", {}).get(ep_by_fn[fn_name], {})
                if not snap:
                    return [], []
                fields = list(snap.keys())
                return fields, [[snap[f] for f in fields]]

            monkeypatch.setattr(bs_source.client, "query", fake_query)

            # Fetch 2024Q1..2024Q4 via BaoStock -> 5-quarter TTM/YoY warmup pulls 2023Q1..2024Q4
            # (2022Q4 is empty in fixture and NOT poisoned in parts), populates financials AND reuses shares!
            doc = await market.research.ensure(
                rec,
                "financials",
                start=ns_of_date("2024-01-01"),
                end=ns_of_date("2025-01-01"),
                pit_mode="strict",
                source="baostock",
            )
            assert doc is not None
            assert doc["parts"] == [
                "2023Q1", "2023Q2", "2023Q3", "2023Q4",
                "2024Q1", "2024Q2", "2024Q3", "2024Q4",
            ]
            # 5-quarter warmup guarantees 2024Q1 has complete non-empty TTM and YoY!
            end_24q1 = str(local_day_start_ns(date(2024, 3, 31), SH_TZ))
            q1_metrics = {r["metric"] for r in doc["rows"] if r["periodEnd"] == end_24q1}
            assert {"revenue_ttm", "net_income_ttm", "revenue_yoy", "net_income_yoy"} <= q1_metrics
            sh_doc = market.research.stored(cn_id, "shares", source="baostock")
            assert sh_doc is not None
            assert sh_doc["parts"] == [
                "2023Q1", "2023Q2", "2023Q3", "2023Q4",
                "2024Q1", "2024Q2", "2024Q3", "2024Q4",
            ]
            # Reused shares carry Asia/Shanghai EOD pubDate!
            q4_sh = [r for r in sh_doc["rows"] if r["date"] == str(local_day_start_ns(date(2024, 12, 31), SH_TZ))]
            assert len(q4_sh) == 2
            assert int(q4_sh[0]["knownAt"]) == local_day_end_ns(date(2025, 4, 3), SH_TZ)

            # When Tushare is configured, BaoStock financials MUST NOT overwrite Tushare shares!
            await market.admin.configure("tushare", {"token": "tok"}, allow_secrets=True)
            market.research.write_shares(
                cn_id,
                {"source": "tushare", "pointInTime": True, "rows": [{"date": str(local_day_start_ns(date(2024, 12, 31), SH_TZ)), "shares": "999999", "kind": "outstanding", "knownAt": str(local_day_end_ns(date(2025, 4, 3), SH_TZ))}]},
                source="tushare",
            )
            cn2_id = _register_equity(market, "CN", "000858.SZ", "Wuliangye", "CNY", "XSHE", listed_from="1998-04-27")
            rec2 = market.identity.record(cn2_id)
            assert rec2 is not None
            assert market.research.source_for(rec2, "shares", pit_mode="strict") == "tushare"
            await market.research.ensure(
                rec2, "financials", start=ns_of_date("2024-01-01"), end=ns_of_date("2025-01-01"),
                pit_mode="strict", source="baostock",
            )
            assert market.research.stored(cn2_id, "shares", source="baostock") is None
            assert market.research.stored(cn_id, "shares", source="tushare")["rows"][0]["shares"] == "999999"

            # Realistic CSI 300 x 5yr estimation (~44 minutes = ~2640 s, NOT 16 hours!)
            await market.admin.write({"operation": {"op": "disable", "source": "tushare"}})
            csi_ids = market.identity.upsert_listings(
                "CN",
                [
                    {
                        "code": f"{600001 + i:06d}.SH",
                        "name": f"CSI {i}",
                        "assetClass": "equity",
                        "currency": "CNY",
                        "calendarId": "XSHG",
                        "listedFrom": str(local_day_start_ns(date(2010, 1, 1), SH_TZ)),
                    }
                    for i in range(300)
                ],
                source="test",
            )
            csi_recs = [market.identity.record(iid) for iid in csi_ids]
            req = {
                "targets": [{"instrument": r} for r in csi_recs],
                "kinds": [{"kind": "financials"}],
                "source": "baostock",
                "pitMode": "strict",
                "start": "2021-01-01",
                "end": "2025-12-31",
            }
            job = await market.jobs.create(req, market.jobs.key(req), workspace_id=None)
            est = await market.jobs.estimate(job, include_cost=False)
            # 300 stocks * (20 requested + 5 warmup = 25 quarters) = 7,500 parts gated by BaoStock's Gate(rpm=30) -> 2.0s/part = 15,000s.
            assert 14_500.0 <= est["estimatedSeconds"] <= 15_500.0
        finally:
            await market.close()

    _run(scenario())


# ── 4. Eastmoney F10 4-Industry Routing + Statutory Clamping + Coexistence ──


def test_eastmoney_f10_industry_routing_par_guard_pre_ipo_and_statutory_clamping():
    assert route_f10_prefix("银行业", "J66") == "B"
    assert route_f10_prefix("保险业", "J68") == "I"
    assert route_f10_prefix("证券业", "J67") == "S"
    assert route_f10_prefix("多元金融", None) == "S"
    assert route_f10_prefix("酒、饮料和精制茶制造业", "C15") == "G"

    # Statutory deadline clamping:
    # - Overwritten NOTICE_DATE=2026-04-17 on FY2024 (2024-12-31) -> clamped to 2025-05-01 00:00 CST
    clamped_24 = clamp_eastmoney_known_at(date(2024, 12, 31), "2026-04-17 00:00:00")
    assert clamped_24 == local_day_start_ns(date(2025, 5, 1), SH_TZ)
    # - Fresh NOTICE_DATE=2026-04-03 on FY2025 (2025-12-31) -> kept as 2026-04-03 23:59:59.999999999 CST!
    fresh_25 = clamp_eastmoney_known_at(date(2025, 12, 31), "2026-04-03 00:00:00")
    assert fresh_25 == local_day_end_ns(date(2026, 4, 3), SH_TZ)
    # - Q1/H1/Q3 deadlines
    assert clamp_eastmoney_known_at(date(2024, 3, 31), "2025-04-20") == local_day_start_ns(date(2024, 5, 1), SH_TZ)
    assert clamp_eastmoney_known_at(date(2024, 6, 30), None) == local_day_start_ns(date(2024, 9, 1), SH_TZ)
    assert clamp_eastmoney_known_at(date(2024, 9, 30), "2025-10-20") == local_day_start_ns(date(2024, 11, 1), SH_TZ)

    # General enterprise (G) with pre-IPO row (2022-12-31 < listed_from 2023-06-01) filtered out!
    inc_g = [
        {"REPORT_DATE": "2022-12-31 00:00:00", "NOTICE_DATE": "2024-04-01", "TOTAL_OPERATE_INCOME": 90_000, "OPERATE_INCOME": 90_000, "OPERATE_COST": 40_000, "OPERATE_PROFIT": 30_000, "PARENT_NETPROFIT": 22_000, "RESEARCH_EXPENSE": 3_000, "BASIC_EPS": 2.2, "DILUTED_EPS": 2.2},
        {"REPORT_DATE": "2023-12-31 00:00:00", "NOTICE_DATE": "2026-04-17", "TOTAL_OPERATE_INCOME": 100_000, "OPERATE_INCOME": 100_000, "OPERATE_COST": 45_000, "OPERATE_PROFIT": 35_000, "PARENT_NETPROFIT": 25_000, "RESEARCH_EXPENSE": 4_000, "BASIC_EPS": 2.5, "DILUTED_EPS": 2.5},
        {"REPORT_DATE": "2024-12-31 00:00:00", "NOTICE_DATE": "2026-04-17", "TOTAL_OPERATE_INCOME": 120_000, "OPERATE_INCOME": 120_000, "OPERATE_COST": 50_000, "OPERATE_PROFIT": 42_000, "PARENT_NETPROFIT": 30_000, "RESEARCH_EXPENSE": 5_000, "BASIC_EPS": 3.0, "DILUTED_EPS": 3.0},
        {"REPORT_DATE": "2025-12-31 00:00:00", "NOTICE_DATE": "2026-04-03", "TOTAL_OPERATE_INCOME": 140_000, "OPERATE_INCOME": 140_000, "OPERATE_COST": 56_000, "OPERATE_PROFIT": 50_000, "PARENT_NETPROFIT": 36_000, "RESEARCH_EXPENSE": 6_000, "BASIC_EPS": 3.6, "DILUTED_EPS": 3.6},
    ]
    bs_g = [
        {"REPORT_DATE": "2022-12-31 00:00:00", "NOTICE_DATE": "2024-04-01", "TOTAL_ASSETS": 180_000, "TOTAL_LIABILITIES": 70_000, "TOTAL_PARENT_EQUITY": 100_000, "MONETARYFUNDS": 40_000, "SHORT_LOAN": 5_000, "LONG_LOAN": 10_000, "BOND_PAYABLE": 0, "NONCURRENT_LIAB_1YEAR": 2_000, "TOTAL_CURRENT_ASSETS": 90_000, "TOTAL_CURRENT_LIAB": 45_000, "SHARE_CAPITAL": 10_000},
        {"REPORT_DATE": "2024-12-31 00:00:00", "NOTICE_DATE": "2026-04-17", "TOTAL_ASSETS": 220_000, "TOTAL_LIABILITIES": 80_000, "TOTAL_PARENT_EQUITY": 130_000, "MONETARYFUNDS": 50_000, "SHORT_LOAN": 5_000, "LONG_LOAN": 10_000, "BOND_PAYABLE": 5_000, "NONCURRENT_LIAB_1YEAR": 2_000, "TOTAL_CURRENT_ASSETS": 110_000, "TOTAL_CURRENT_LIAB": 55_000, "SHARE_CAPITAL": 10_000},
        {"REPORT_DATE": "2025-12-31 00:00:00", "NOTICE_DATE": "2026-04-03", "TOTAL_ASSETS": 250_000, "TOTAL_LIABILITIES": 90_000, "TOTAL_PARENT_EQUITY": 150_000, "MONETARYFUNDS": 60_000, "SHORT_LOAN": 4_000, "LONG_LOAN": 8_000, "BOND_PAYABLE": 4_000, "NONCURRENT_LIAB_1YEAR": 2_000, "TOTAL_CURRENT_ASSETS": 125_000, "TOTAL_CURRENT_LIAB": 50_000, "SHARE_CAPITAL": 10_000},
    ]
    cf_g = [
        {"REPORT_DATE": "2024-12-31 00:00:00", "NOTICE_DATE": "2026-04-17", "NETCASH_OPERATE": 38_000, "CONSTRUCT_LONG_ASSET": 8_000, "FA_IR_DEPR": 3_000, "IA_AMORTIZE": 500},
        {"REPORT_DATE": "2025-12-31 00:00:00", "NOTICE_DATE": "2026-04-03", "NETCASH_OPERATE": 44_000, "CONSTRUCT_LONG_ASSET": 9_000, "FA_IR_DEPR": 3_500, "IA_AMORTIZE": 500},
    ]
    payload_g, shares_g = parse_eastmoney_f10("G", inc_g, bs_g, cf_g, listed_from=date(2023, 6, 1))
    assert payload_g.meta["pointInTime"] is False
    assert payload_g.meta["statutoryLag"] is True
    assert payload_g.meta["filingDateMode"] == "statutory_lag"
    assert payload_g.meta["f10IndustryTable"] == "G"

    # Pre-IPO 2022-12-31 filtered out from BOTH financials and shares!
    end_22 = str(local_day_start_ns(date(2022, 12, 31), SH_TZ))
    end_24 = str(local_day_start_ns(date(2024, 12, 31), SH_TZ))
    end_25 = str(local_day_start_ns(date(2025, 12, 31), SH_TZ))
    assert not any(r["periodEnd"] == end_22 for r in payload_g.rows)
    assert not any(r["date"] == end_22 for r in shares_g)
    assert len(shares_g) == 2

    std_24 = {r["metric"]: r for r in payload_g.rows if r["scope"] == "standard" and r["periodEnd"] == end_24}
    std_25 = {r["metric"]: r for r in payload_g.rows if r["scope"] == "standard" and r["periodEnd"] == end_25}
    assert int(std_24["revenue_ttm"]["knownAt"]) == local_day_start_ns(date(2025, 5, 1), SH_TZ)
    assert int(std_25["revenue_ttm"]["knownAt"]) == local_day_end_ns(date(2026, 4, 3), SH_TZ)
    assert float(std_25["gross_profit_ttm"]["value"]) == pytest.approx(84_000.0)
    assert float(std_25["ebitda_ttm"]["value"]) == pytest.approx(54_000.0)
    assert float(std_25["fcf_ttm"]["value"]) == pytest.approx(35_000.0)
    assert float(std_25["net_debt_mrq"]["value"]) == pytest.approx(18_000.0 - 60_000.0)
    assert float(std_25["current_ratio"]["value"]) == pytest.approx(2.5)
    assert "dividends_paid_ttm" not in std_25

    # Bank (B): uses CASH_DEPOSIT_PBC for cash_mrq, omits gross_profit_ttm / rd_expense_ttm / current_ratio / net_debt_mrq!
    inc_b = [{"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-26", "OPERATE_INCOME": 337_500, "OPERATE_PROFIT": 178_000, "PARENT_NETPROFIT": 148_300, "BASIC_EPS": 5.66}]
    bs_b = [{"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-26", "TOTAL_ASSETS": 12_150_000, "TOTAL_LIABILITIES": 10_900_000, "TOTAL_PARENT_EQUITY": 1_100_000, "CASH_DEPOSIT_PBC": 600_000, "SHARE_CAPITAL": 25_220}]
    cf_b = [{"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-26", "NETCASH_OPERATE": 200_000, "CONSTRUCT_LONG_ASSET": 15_000}]
    payload_b, _ = parse_eastmoney_f10("B", inc_b, bs_b, cf_b)
    b_map = {r["metric"]: float(r["value"]) for r in payload_b.rows if r["scope"] == "standard"}
    assert b_map["cash_mrq"] == pytest.approx(600_000.0)
    assert b_map["revenue_ttm"] == pytest.approx(337_500.0)
    assert b_map["fcf_ttm"] == pytest.approx(185_000.0)
    for omitted in ("gross_profit_ttm", "rd_expense_ttm", "current_ratio", "net_debt_mrq", "dividends_paid_ttm"):
        assert omitted not in b_map

    # Insurance (I) & Securities (S): use MONETARYFUNDS, omit gross_profit_ttm / rd_expense_ttm / current_ratio / net_debt_mrq
    for pref in ("I", "S"):
        inc_is = [{"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-20", "OPERATE_INCOME": 50_000, "OPERATE_PROFIT": 15_000, "PARENT_NETPROFIT": 12_000, "BASIC_EPS": 1.2}]
        bs_is = [{"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-20", "TOTAL_ASSETS": 500_000, "TOTAL_LIABILITIES": 400_000, "TOTAL_PARENT_EQUITY": 95_000, "MONETARYFUNDS": 40_000, "BOND_PAYABLE": 60_000, "SHARE_CAPITAL": 10_000}]
        cf_is = [{"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-20", "NETCASH_OPERATE": 18_000, "CONSTRUCT_LONG_ASSET": 2_000}]
        p_is, _ = parse_eastmoney_f10(pref, inc_is, bs_is, cf_is)
        is_map = {r["metric"]: float(r["value"]) for r in p_is.rows if r["scope"] == "standard"}
        assert is_map["cash_mrq"] == pytest.approx(40_000.0)
        for omitted in ("gross_profit_ttm", "rd_expense_ttm", "current_ratio", "net_debt_mrq", "dividends_paid_ttm"):
            assert omitted not in is_map

    # Par-value guard: 0.1-RMB par stock (601899.SH Zijin Mining: SHARE_CAPITAL=2.658B, implied=26.58B -> ratio=0.1) REJECTED!
    zijin_inc = [{"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-22", "PARENT_NETPROFIT": 32_051_000_000, "BASIC_EPS": 1.206}]
    zijin_bs = [{"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-22", "SHARE_CAPITAL": 2_657_757_394}]
    assert extract_eastmoney_shares(zijin_bs, zijin_inc) == []

    # Par-value guard also rejects >2x par mismatch!
    high_par_bs = [{"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-22", "SHARE_CAPITAL": 100_000_000_000}]
    assert extract_eastmoney_shares(high_par_bs, zijin_inc) == []


def test_eastmoney_prefix_caching_pit_rejection_and_baostock_coexistence(tmp_path: Path, monkeypatch):
    async def scenario():
        egress = ReplayEgress()
        seen_reports: list[str] = []

        def _dc(_url, params):
            rep = params.get("reportName", "")
            seen_reports.append(rep)
            # 600036.SH lives in Bank (B) tables ONLY -> probing from default G must find B and cache it!
            if rep == "RPT_F10_FINANCE_BINCOME":
                return {"result": {"pages": 1, "data": [
                    {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-26", "OPERATE_INCOME": 337_500, "OPERATE_PROFIT": 178_000, "PARENT_NETPROFIT": 148_300, "BASIC_EPS": 5.88},
                ]}}
            if rep == "RPT_F10_FINANCE_BBALANCE":
                return {"result": {"pages": 1, "data": [
                    {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-26", "TOTAL_ASSETS": 12_150_000, "TOTAL_LIABILITIES": 10_900_000, "TOTAL_PARENT_EQUITY": 1_100_000, "CASH_DEPOSIT_PBC": 600_000, "SHARE_CAPITAL": 25_220},
                ]}}
            if rep == "RPT_F10_FINANCE_BCASHFLOW":
                return {"result": {"pages": 1, "data": [
                    {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-26", "NETCASH_OPERATE": 200_000, "CONSTRUCT_LONG_ASSET": 15_000},
                ]}}
            return {"result": {"pages": 1, "data": []}}

        egress.add("datacenter-web.eastmoney.com", _dc)
        market = Market(None, tmp_path / "m_em", egress=egress)
        await market.start(load_catalogs=False)
        try:
            # Zero sleep during unit test while still verifying strict sequential calls
            em_src = market.registry.entry("eastmoney").source
            em_src.datacenter_interval_seconds = 0.0

            cn_id = _register_equity(market, "CN", "600036.SH", "CMB", "CNY", "XSHG", listed_from="2002-04-09")
            rec = market.identity.record(cn_id)
            assert rec is not None

            # pitMode="strict" rejects Eastmoney while statutory_lag selects Eastmoney over BaoStock!
            with pytest.raises(MarketError) as exc_strict:
                market.research.source_for(rec, "financials", pit_mode="strict", source="eastmoney")
            assert exc_strict.value.code == "unsupported"
            assert market.research.source_for(rec, "financials", pit_mode="strict") == "baostock"
            assert market.research.source_for(rec, "financials", pit_mode="statutory_lag") == "eastmoney"

            # First fetch probes G (empty) -> finds B -> fetches B BALANCE & B CASHFLOW -> caches f10IndustryTable="B"!
            doc1 = await market.research.ensure(rec, "financials", pit_mode="statutory_lag", source="eastmoney")
            assert doc1 is not None and doc1["f10IndustryTable"] == "B"
            assert seen_reports == [
                "RPT_F10_FINANCE_GINCOME",
                "RPT_F10_FINANCE_BINCOME",
                "RPT_F10_FINANCE_BBALANCE",
                "RPT_F10_FINANCE_BCASHFLOW",
            ]
            # Eastmoney shares extracted cleanly under (instrumentId, "eastmoney")
            em_sh = market.research.stored(cn_id, "shares", source="eastmoney")
            assert em_sh is not None and em_sh["rows"][0]["shares"] == "25220"

            # Refresh makes ZERO probe requests (goes straight to cached B tables)!
            seen_reports.clear()
            await market.research.ensure(rec, "financials", refresh=True, pit_mode="statutory_lag", source="eastmoney")
            assert seen_reports == [
                "RPT_F10_FINANCE_BINCOME",
                "RPT_F10_FINANCE_BBALANCE",
                "RPT_F10_FINANCE_BCASHFLOW",
            ]

            # Coexistence with BaoStock: fetch BaoStock on the SAME stock -> ZERO overwrite!
            bs_src = market.registry.entry("baostock").source

            async def fake_bs_query(fn_name: str, _code: str, _year: int, _quarter: int):
                if fn_name == "query_profit_data":
                    return (
                        ["code", "pubDate", "statDate", "roeAvg", "npMargin", "gpMargin", "netProfit", "epsTTM", "MBRevenue", "totalShare", "liqaShare"],
                        [["sh.600036", "2025-03-26", "2024-12-31", "0.145", "0.44", "", "149000", "5.66", "337500", "25220", "20629"]],
                    )
                if fn_name == "query_dupont_data":
                    return (["code", "pubDate", "statDate", "dupontPnitoni"], [["sh.600036", "2025-03-26", "2024-12-31", "0.995"]])
                if fn_name == "query_balance_data":
                    return (["code", "pubDate", "statDate", "assetToEquity"], [["sh.600036", "2025-03-26", "2024-12-31", "11.0"]])
                if fn_name == "query_cash_flow_data":
                    return (["code", "pubDate", "statDate", "CFOToNP"], [["sh.600036", "2025-03-26", "2024-12-31", "1.3"]])
                return (["code", "pubDate", "statDate"], [["sh.600036", "2025-03-26", "2024-12-31"]])

            monkeypatch.setattr(bs_src.client, "query", fake_bs_query)
            await market.research.ensure(
                rec,
                "financials",
                start=ns_of_date("2024-10-01"),
                end=ns_of_date("2025-01-01"),
                pit_mode="strict",
                source="baostock",
            )

            fin_store = DocumentStore(tmp_path / "m_em" / "research", "financials")
            sh_store = DocumentStore(tmp_path / "m_em" / "research", "shares")
            assert fin_store.read(doc_key(cn_id, "baostock")) is not None
            assert fin_store.read(doc_key(cn_id, "eastmoney")) is not None
            assert sh_store.read(doc_key(cn_id, "baostock")) is not None
            assert sh_store.read(doc_key(cn_id, "eastmoney")) is not None

            # strict reads BaoStock; statutory_lag reads Eastmoney!
            p_strict = await market.research.read({"kind": "financials", "instruments": [rec], "pitMode": "strict", "fill": "none"})
            p_lag = await market.research.read({"kind": "financials", "instruments": [rec], "pitMode": "statutory_lag", "fill": "none"})
            assert p_strict["coverage"][0]["sourceId"] == "baostock"
            assert p_lag["coverage"][0]["sourceId"] == "eastmoney"
            assert p_lag["coverage"][0]["filingDateMode"] == "statutory_lag"
            # Same-day 15:00 CST close on 2025-03-26 cannot see the 2025-03-26 EOD report!
            close_same = int(datetime(2025, 3, 26, 7, 0, tzinfo=UTC).timestamp()) * NS  # 15:00 CST
            p_same = await market.research.read({"kind": "financials", "instruments": [rec], "pitMode": "strict", "asOf": str(close_same), "fill": "none"})
            assert p_same["columns"]["value"] == []
        finally:
            await market.close()

    _run(scenario())


# ── 5. Manifest & Source Descriptor Parity ──────────────────────────────────


def test_d1_five_sources_manifest_parity(tmp_path: Path):
    manifest = json.loads((Path(__file__).parents[3] / "modules/market/talyx.module.json").read_text(encoding="utf-8"))
    by_id = {item["id"]: item["descriptor"] for item in manifest["provides"]["market.data_source"]}
    market = Market(None, tmp_path / "m_manifest", egress=ReplayEgress())
    for sid in ("sec", "sharadar", "tushare", "baostock", "eastmoney"):
        assert by_id[sid] == market.registry.entry(sid).source.descriptor
        assert "financials" in by_id[sid]["kinds"]
    assert "shares" in by_id["sec"]["kinds"]
    assert "shares" in by_id["sharadar"]["kinds"]
    assert "shares" in by_id["eastmoney"]["kinds"]


# ── 6. Review 2A Targeted Regression Tests (P0 / P1 / P2 Fixes) ─────────────


def test_sharadar_active_adr_currency_lookup_caching_dot_ticker_and_auto_shares(tmp_path: Path):
    """P0 regression: active non-USD US ADRs (no permaticker) MUST resolve currency via SHARADAR/TICKERS
    (table='SF1'), cache TICKERS responses, normalize '-' -> '.', and sync-commit shares on financials fetch."""

    async def scenario():
        egress = ReplayEgress()
        ticker_calls: list[dict[str, Any]] = []
        sf1_calls: list[dict[str, Any]] = []

        def _tickers(_url, params):
            if params.get("table") == "SF1":
                ticker_calls.append(dict(params))
                if params.get("ticker") == "BABA":
                    return _table(["ticker", "permaticker", "currency"], [["BABA", 99100, "CNY"]])
                if params.get("ticker") == "BRK.B":
                    return _table(["ticker", "permaticker", "currency"], [["BRK.B", 99200, "USD"]])
            return _table(["ticker", "permaticker", "currency"], [])

        # Real SHARADAR/SF1 has NO 'currency' column!
        sf1_cols = [
            "ticker", "dimension", "calendardate", "datekey", "reportperiod", "lastupdated",
            "revenue", "gp", "opinc", "ebitda", "netinccmn", "epsdil",
            "ncfo", "fcf", "rnd", "ncfdiv",
            "assets", "liabilities", "equity", "cashneq", "debt", "assetsc", "liabilitiesc",
            "sharesbas", "sharefactor",
        ]
        baba_rows = [
            ["BABA", "ARY", "2024-12-31", "2025-05-22", "2025-03-31", "2026-01-01",
             996_000, 390_000, 140_000, 170_000, 120_000, 48.0,
             160_000, 110_000, 55_000, -10_000,
             1_800_000, 700_000, 1_100_000, 400_000, 200_000, 750_000, 420_000,
             20_000_000_000, 0.125],
        ]
        brk_rows = [
            ["BRK.B", "ARQ", "2024-12-31", "2025-02-24", "2024-12-31", "2025-03-01",
             95_000, None, 15_000, None, 19_000, 8.8,
             12_000, 8_000, None, 0,
             1_100_000, 500_000, 600_000, 300_000, 120_000, None, None,
             None, 1.0],
            ["BRK.B", "ARY", "2024-12-31", "2025-02-24", "2024-12-31", "2025-03-01",
             370_000, None, 47_000, None, 89_000, 41.0,
             45_000, 30_000, None, 0,
             1_100_000, 500_000, 600_000, 300_000, 120_000, None, None,
             2_150_000_000, 1.0],
        ]

        def _sf1(_url, params):
            sf1_calls.append(dict(params))
            if params.get("ticker") == "BABA":
                return _table(sf1_cols, baba_rows)
            if params.get("ticker") == "BRK.B":
                return _table(sf1_cols, brk_rows)
            return _table(sf1_cols, [])

        egress.add("/TICKERS.json", _tickers)
        egress.add("/ACTIONS.json", _table(["date", "action", "ticker", "value"], []))
        egress.add("/SF1.json", _sf1)

        market = Market(None, tmp_path / "m_sh_adr", egress=egress)
        await market.start(load_catalogs=False)
        try:
            await market.admin.configure("sharadar", {"apiKey": "test-key"}, allow_secrets=True, defer_switch=True)
            # Active BABA registered without Sharadar permaticker (like nasdaqtrader active listing).
            baba_id = _register_equity(market, "US", "BABA", "Alibaba", "USD", "XNYS", source="nasdaqtrader")
            baba_rec = market.identity.record(baba_id)
            assert baba_rec is not None

            fin_page = await market.research.read({"kind": "financials", "instruments": [baba_rec], "fill": "await"})
            assert fin_page["coverage"][0]["sourceId"] == "sharadar"
            assert fin_page["coverage"][0]["functionalCurrency"] == "CNY"
            rev_idx = fin_page["columns"]["metric"].index("revenue_ttm")
            assert fin_page["columns"]["currency"][rev_idx] == "CNY"

            # Financials fetch MUST have sync-committed unadjusted ADR shares (20B * 0.125 = 2.5B) with 0 extra calls!
            sf1_count_before = len(sf1_calls)
            ticker_count_before = len(ticker_calls)
            sh_page = await market.research.read({"kind": "shares", "instruments": [baba_rec], "fill": "await"})
            assert sh_page["coverage"][0]["sourceId"] == "sharadar"
            assert sh_page["columns"]["shares"] == ["2500000000"]
            assert len(sf1_calls) == sf1_count_before
            assert len(ticker_calls) == ticker_count_before

            # Refreshing financials hits the 24h TICKERS cache (zero repeat TICKERS query for BABA).
            await market.research.ensure(baba_rec, "financials", refresh=True, pit_mode="strict", source="sharadar")
            assert len(ticker_calls) == ticker_count_before

            # BRK-B normalizes to BRK.B via TICKERS, AND ARQ with sharesbas=None falls back cleanly to ARY sharesbas!
            brk_id = _register_equity(market, "US", "BRK-B", "Berkshire B", "USD", "XNYS", source="nasdaqtrader")
            brk_rec = market.identity.record(brk_id)
            assert brk_rec is not None
            await market.research.read({"kind": "financials", "instruments": [brk_rec], "fill": "await"})
            sh_brk = market.research.stored(brk_id, "shares", source="sharadar")
            assert sh_brk is not None and sh_brk["rows"][0]["shares"] == "2150000000"
        finally:
            await market.close()

    _run(scenario())


def test_tushare_f_ann_date_restatement_bank_cash_par_median_and_fi_pagination(tmp_path: Path):
    """P1/P2 regressions for Tushare: f_ann_date > ann_date restatements, bank cash_reser_cb + no current_ratio,
    median par-value guard tolerating break-even EPS rounding, and 100-row fina_indicator pagination."""
    inc_fields = [
        "ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "comp_type", "update_flag",
        "total_revenue", "revenue", "oper_cost", "operate_profit", "n_income_attr_p", "rd_exp", "diluted_eps", "basic_eps",
    ]
    bs_fields = [
        "ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "comp_type", "update_flag",
        "total_assets", "total_liab", "total_hldr_eqy_exc_min_int", "money_cap", "cash_reser_cb",
        "st_borr", "lt_borr", "bond_payable", "non_cur_liab_due_1y",
        "total_cur_assets", "total_cur_liab", "total_share",
    ]
    cf_fields = ["ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "comp_type", "update_flag", "n_cashflow_act"]
    fi_fields = ["ts_code", "ann_date", "end_date", "update_flag", "ebitda"]

    # Reverse Tushare convention: update_flag="1" updates f_ann_date (20250425 > ann_date 20250402)
    # Plus single update_flag="1" row for 20231231 with f_ann_date (20240415) > ann_date (20240401)
    # Plus 1 break-even quarter (20240331) with rounded basic_eps=0.01 producing ratio=4.0 alongside 3 clean quarters (ratio=1.0).
    inc_items = [
        ["600001.SH", "20240401", "20240415", "20231231", "1", "1", "1", 10_000, 10_000, 5_000, 2_000, 1_000, 100, 1.0, 1.0],
        ["600001.SH", "20240428", "20240428", "20240331", "1", "1", "0", 2_000, 2_000, 1_000, 50, 2.5, 20, 0.01, 0.01],
        ["600001.SH", "20240828", "20240828", "20240630", "1", "1", "0", 5_000, 5_000, 2_500, 1_000, 500, 50, 0.5, 0.5],
        ["600001.SH", "20241028", "20241028", "20240930", "1", "1", "0", 8_000, 8_000, 4_000, 1_600, 800, 80, 0.8, 0.8],
        ["600001.SH", "20250402", "20250402", "20241231", "1", "1", "0", 11_000, 11_000, 5_500, 2_200, 1_100, 100, 1.1, 1.1],
        ["600001.SH", "20250402", "20250425", "20241231", "1", "1", "1", 11_500, 11_500, 5_500, 2_500, 1_200, 100, 1.2, 1.2],
    ]
    bs_items = [
        ["600001.SH", "20240401", "20240415", "20231231", "1", "1", "1", 20_000, 8_000, 12_000, 3_000, None, 1_000, 0, 0, 0, 10_000, 4_000, 1_000],
        ["600001.SH", "20240428", "20240428", "20240331", "1", "1", "0", 20_500, 8_200, 12_300, 3_100, None, 1_000, 0, 0, 0, 10_200, 4_100, 1_000],
        ["600001.SH", "20240828", "20240828", "20240630", "1", "1", "0", 21_000, 8_400, 12_600, 3_200, None, 1_000, 0, 0, 0, 10_400, 4_200, 1_000],
        ["600001.SH", "20241028", "20241028", "20240930", "1", "1", "0", 21_500, 8_500, 13_000, 3_300, None, 1_000, 0, 0, 0, 10_600, 4_300, 1_000],
        ["600001.SH", "20250402", "20250402", "20241231", "1", "1", "0", 22_000, 8_600, 13_400, 3_500, None, 1_000, 0, 0, 0, 10_800, 4_400, 1_000],
    ]
    payload = parse_tushare_financials(
        income=(inc_fields, inc_items),
        balancesheet=(bs_fields, bs_items),
        cashflow=(cf_fields, []),
        fina_indicator=(fi_fields, []),
    )
    std = [r for r in payload.rows if r["scope"] == "standard"]
    end_23 = str(local_day_start_ns(date(2023, 12, 31), SH_TZ))
    end_24 = str(local_day_start_ns(date(2024, 12, 31), SH_TZ))
    # Single update_flag="1" row uses max(ann_date, f_ann_date) = 2024-04-15 EOD (zero look-ahead)
    rev_23 = [r for r in std if r["metric"] == "revenue_ttm" and r["periodEnd"] == end_23]
    assert len(rev_23) == 1
    assert int(rev_23[0]["knownAt"]) == local_day_end_ns(date(2024, 4, 15), SH_TZ)
    # Restated 20241231 via f_ann_date=20250425 > ann_date=20250402 creates revision=1!
    rev_24 = [r for r in std if r["metric"] == "revenue_ttm" and r["periodEnd"] == end_24]
    assert len(rev_24) == 2
    assert [float(r["value"]) for r in rev_24] == [11_000.0, 11_500.0]
    assert int(rev_24[1]["knownAt"]) == local_day_end_ns(date(2025, 4, 25), SH_TZ)
    # Median par guard tolerated the single break-even quarter -> eps_ttm computed from total_share!
    eps_24 = [r for r in std if r["metric"] == "eps_ttm" and r["periodEnd"] == end_24]
    assert len(eps_24) == 2 and float(eps_24[-1]["value"]) == pytest.approx(1.2)

    # Bank fallback to cash_reser_cb and omission of current_ratio even if cur_assets/liab non-null
    bank_inc = [["600036.SH", "20250326", "20250326", "20241231", "1", "2", "0", 337_500, 337_500, 110_000, 178_000, 148_300, None, 5.66, 5.66]]
    bank_bs = [["600036.SH", "20250326", "20250326", "20241231", "1", "2", "0", 12_150_000, 10_900_000, 1_100_000, None, 650_000, None, None, None, None, 100, 50, 25_220]]
    bank_pl = parse_tushare_financials(
        income=(inc_fields, bank_inc),
        balancesheet=(bs_fields, bank_bs),
        cashflow=(cf_fields, []),
        fina_indicator=(fi_fields, []),
    )
    bank_map = {r["metric"]: float(r["value"]) for r in bank_pl.rows if r["scope"] == "standard"}
    assert bank_map["cash_mrq"] == pytest.approx(650_000.0)
    assert "current_ratio" not in bank_map

    # Verify fina_indicator 100-row backward pagination
    async def paginate_scenario():
        egress = ReplayEgress()
        fi_params: list[dict[str, Any]] = []
        # Build 100 synthetic quarterly rows for page 1 + 1 row for page 2
        q_ends = ["0331", "0630", "0930", "1231"]
        page1 = []
        y, q_idx = 2024, 3
        for i in range(100):
            page1.append(["600519.SH", f"{y + 1}0401", f"{y}{q_ends[q_idx]}", "1", 1000.0 + i])
            q_idx -= 1
            if q_idx < 0:
                q_idx = 3
                y -= 1
        page2 = [["600519.SH", "20000401", "19991231", "1", 500.0]]

        def _ts(_url, body):
            if body["api_name"] == "fina_indicator":
                params = {k: v for k, v in body.items() if k != "api_name"}
                fi_params.append(params)
                if "end_date" in params:
                    return {"code": 0, "data": {"fields": fi_fields, "items": page2}}
                return {"code": 0, "data": {"fields": fi_fields, "items": page1}}
            return {"code": 0, "data": {"fields": [], "items": []}}

        egress.add("api.tushare.pro", _ts)
        market = Market(None, tmp_path / "m_ts_pg", egress=egress)
        await market.start(load_catalogs=False)
        try:
            await market.admin.configure("tushare", {"token": "tok"}, allow_secrets=True)
            src = market.registry.entry("tushare").source
            _fields, all_rows = await src._fetch_fina_indicator_all("600519.SH")
            assert len(fi_params) == 2
            assert "end_date" not in fi_params[0]
            assert fi_params[1]["end_date"] == "20000330"
            assert len(all_rows) == 101
        finally:
            await market.close()

    _run(paginate_scenario())


def test_baostock_concurrent_financials_shares_no_deadlock_eod_shares_and_no_future_quarter(
    tmp_path: Path, monkeypatch
):
    """P0/P1/P2 regressions for BaoStock:
    1. Concurrent financials + shares on the same stock MUST NOT deadlock on (baostock.gate <-> shares lock).
    2. Direct shares fetch normalizes pubDate to Asia/Shanghai EOD 23:59:59.999999999 and drops blank pubDate.
    3. research_parts(end=None) never queries or poisons an unfinished current quarter (quarter_end > today)."""

    async def scenario():
        quarters = _moutai_baostock_quarters()
        market = Market(None, tmp_path / "m_bs_conc", egress=ReplayEgress())
        await market.start(load_catalogs=False)
        try:
            cn_id = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG", listed_from="2001-08-27")
            rec = market.identity.record(cn_id)
            assert rec is not None
            bs_source = market.registry.entry("baostock").source
            ep_by_fn = {
                "query_profit_data": "profit",
                "query_growth_data": "growth",
                "query_balance_data": "balance",
                "query_cash_flow_data": "cashflow",
                "query_dupont_data": "dupont",
            }

            async def slow_query(fn_name: str, _code: str, year: int, quarter: int):
                await asyncio.sleep(0.01)  # force task interleaving across gate & lock!
                snap = quarters.get(f"{year}Q{quarter}", {}).get(ep_by_fn[fn_name], {})
                if not snap:
                    return [], []
                fields = list(snap.keys())
                return fields, [[snap[f] for f in fields]]

            monkeypatch.setattr(bs_source.client, "query", slow_query)

            # Launch shares & financials concurrently on the SAME stock (previously permanently deadlocked!)
            start_ns = ns_of_date("2024-01-01")
            end_ns = ns_of_date("2025-01-01")
            fin_doc, sh_doc = await asyncio.wait_for(
                asyncio.gather(
                    market.research.ensure(rec, "financials", start=start_ns, end=end_ns, pit_mode="strict", source="baostock"),
                    market.research.ensure(rec, "shares", start=start_ns, end=end_ns, pit_mode="strict", source="baostock"),
                ),
                timeout=5.0,
            )
            assert fin_doc is not None and sh_doc is not None
            assert fin_doc["parts"] == [
                "2023Q1", "2023Q2", "2023Q3", "2023Q4",
                "2024Q1", "2024Q2", "2024Q3", "2024Q4",
            ]
            assert sh_doc["parts"] == ["2024Q1", "2024Q2", "2024Q3", "2024Q4"]
            # Direct shares rows MUST use Asia/Shanghai EOD (23:59:59.999999999), never local midnight 00:00:00!
            q4_day = str(local_day_start_ns(date(2024, 12, 31), SH_TZ))
            q4_rows = [r for r in sh_doc["rows"] if r["date"] == q4_day]
            assert len(q4_rows) == 2
            assert all(int(r["knownAt"]) == local_day_end_ns(date(2025, 4, 3), SH_TZ) for r in q4_rows)

            # Direct shares fetch drops blank pubDate (2025Q1 has pubDate="") instead of fabricating statDate!
            cn2_id = _register_equity(market, "CN", "000858.SZ", "Wuliangye", "CNY", "XSHE", listed_from="1998-04-27")
            rec2 = market.identity.record(cn2_id)
            assert rec2 is not None
            sh2 = await market.research.ensure(
                rec2, "shares", start=ns_of_date("2025-01-01"), end=ns_of_date("2025-04-01"),
                pit_mode="strict", source="baostock",
            )
            assert sh2 is not None and sh2["rows"] == []

            # research_parts(end=None) never returns an unfinished quarter whose quarter_end > today!
            target = market.data.target(rec, "production", "baostock")
            live_parts = bs_source.research_parts("baostock", target, "financials", ns_of_date("2025-01-01"), None)
            assert live_parts is not None
            today_cn = datetime.now(UTC).astimezone(ZoneInfo(SH_TZ)).date()
            for part_str in live_parts:
                yr_s, q_s = part_str.split("Q")
                yr_i, q_i = int(yr_s), int(q_s)
                ny, nq = (yr_i + 1, 1) if q_i == 4 else (yr_i, q_i + 1)
                q_end = date(ny, nq * 3 - 2, 1) - date.resolution
                assert q_end <= today_cn
        finally:
            await market.close()

    _run(scenario())


def test_eastmoney_concurrent_financials_shares_no_deadlock_and_median_par_guard(tmp_path: Path):
    """P0/P2 regressions for Eastmoney:
    1. Concurrent financials + shares on the same stock MUST NOT deadlock on (eastmoney.gate <-> shares lock).
    2. Median par-value guard keeps valid 1-RMB par stocks despite one break-even quarter with BASIC_EPS=0.01.
    3. Empty F10 response does NOT poison cached f10IndustryTable."""
    # Break-even quarter tolerance on normal 1-RMB par stock (3 healthy quarters ratio=1.0 + 1 noisy EPS=0.01 quarter ratio=4.0)
    inc_noisy = [
        {"REPORT_DATE": "2024-03-31", "NOTICE_DATE": "2024-04-25", "PARENT_NETPROFIT": 2_500_000, "BASIC_EPS": 0.01},
        {"REPORT_DATE": "2024-06-30", "NOTICE_DATE": "2024-08-25", "PARENT_NETPROFIT": 500_000_000, "BASIC_EPS": 0.50},
        {"REPORT_DATE": "2024-09-30", "NOTICE_DATE": "2024-10-25", "PARENT_NETPROFIT": 800_000_000, "BASIC_EPS": 0.80},
        {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-04-10", "PARENT_NETPROFIT": 1_100_000_000, "BASIC_EPS": 1.10},
    ]
    bs_noisy = [
        {"REPORT_DATE": "2024-03-31", "NOTICE_DATE": "2024-04-25", "SHARE_CAPITAL": 1_000_000_000},
        {"REPORT_DATE": "2024-06-30", "NOTICE_DATE": "2024-08-25", "SHARE_CAPITAL": 1_000_000_000},
        {"REPORT_DATE": "2024-09-30", "NOTICE_DATE": "2024-10-25", "SHARE_CAPITAL": 1_000_000_000},
        {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-04-10", "SHARE_CAPITAL": 1_000_000_000},
    ]
    kept_shares = extract_eastmoney_shares(bs_noisy, inc_noisy)
    assert len(kept_shares) == 4
    assert all(r["shares"] == "1000000000" for r in kept_shares)

    # Empty F10 response does NOT write f10IndustryTable
    empty_pl, empty_sh = parse_eastmoney_f10("G", [], [], [])
    assert "f10IndustryTable" not in empty_pl.meta
    assert empty_sh == []

    async def scenario():
        egress = ReplayEgress()

        def _dc(_url, params):
            rep = params.get("reportName", "")
            if rep == "RPT_F10_FINANCE_GINCOME":
                return {"result": {"pages": 1, "data": [
                    {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-04-02", "TOTAL_OPERATE_INCOME": 100_000, "OPERATE_INCOME": 100_000, "OPERATE_COST": 40_000, "OPERATE_PROFIT": 35_000, "PARENT_NETPROFIT": 25_000, "BASIC_EPS": 2.5},
                ]}}
            if rep == "RPT_F10_FINANCE_GBALANCE":
                return {"result": {"pages": 1, "data": [
                    {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-04-02", "TOTAL_ASSETS": 200_000, "TOTAL_LIABILITIES": 80_000, "TOTAL_PARENT_EQUITY": 120_000, "MONETARYFUNDS": 50_000, "SHARE_CAPITAL": 10_000},
                ]}}
            if rep == "RPT_F10_FINANCE_GCASHFLOW":
                return {"result": {"pages": 1, "data": [
                    {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-04-02", "NETCASH_OPERATE": 30_000, "CONSTRUCT_LONG_ASSET": 5_000},
                ]}}
            return {"result": {"pages": 1, "data": []}}

        egress.add("datacenter-web.eastmoney.com", _dc)
        market = Market(None, tmp_path / "m_em_conc", egress=egress)
        await market.start(load_catalogs=False)
        try:
            em_src = market.registry.entry("eastmoney").source
            em_src.datacenter_interval_seconds = 0.01  # forces asyncio.sleep interleaving!
            cn_id = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG", listed_from="2001-08-27")
            rec = market.identity.record(cn_id)
            assert rec is not None

            fin_doc, sh_doc = await asyncio.wait_for(
                asyncio.gather(
                    market.research.ensure(rec, "financials", pit_mode="statutory_lag", source="eastmoney"),
                    market.research.ensure(rec, "shares", pit_mode="statutory_lag", source="eastmoney"),
                ),
                timeout=5.0,
            )
            assert fin_doc is not None and sh_doc is not None
            assert sh_doc["rows"][0]["shares"] == "10000"
        finally:
            await market.close()

    _run(scenario())


def test_jobs_missing_sec_email_error_and_capabilities_zh_cn_financials_label(tmp_path: Path):
    """P1 regressions:
    1. Multi-stock US financials estimate & fetch job surface SEC missing contact e-mail clearly (not clobbered).
    2. capabilities.py translates 'financials' as '财报' in zh-CN (NOT GICS sector '金融') and 'Financials' in en."""
    from talyx_sdk import i18n as sdk_i18n

    from modules.market.backend.capabilities import capabilities_for_instrument

    async def scenario():
        market = Market(None, tmp_path / "m_sec_err", egress=ReplayEgress())
        await market.start(load_catalogs=False)
        try:
            us1 = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            us2 = _register_equity(market, "US", "MSFT", "Microsoft", "USD", "XNYS")
            rec1 = market.identity.record(us1)
            rec2 = market.identity.record(us2)
            assert rec1 is not None and rec2 is not None

            # SEC has NO contactEmail and Sharadar has NO key -> estimate preserves specific SEC email message for 2 stocks!
            req = {
                "targets": [{"instrument": rec1}, {"instrument": rec2}],
                "kinds": [{"kind": "financials"}],
                "pitMode": "strict",
            }
            job = await market.jobs.create(req, market.jobs.key(req), workspace_id=None)
            est = await market.jobs.estimate(job, include_cost=False)
            assert est["failures"]
            msg = est["failures"][0]["problem"]["message"]
            assert "SEC" in msg and "e-mail" in msg.lower()

            # Running the fetch job also fails with the clear SEC contact e-mail message!
            res = await market.jobs.fetch(req, workspace_id=None)
            assert res["state"] == "failed"
            assert res["failures"]
            fetch_msg = res["failures"][0]["problem"]["message"]
            assert "SEC" in fetch_msg and "e-mail" in fetch_msg.lower()

            # Capabilities label for 'financials': 'Financials' in en, '财报' in zh-CN (never GICS '金融'!)
            prev_lang = sdk_i18n.language()
            sdk_i18n.configure({"zh-CN": Path("modules/market/locales/zh-CN.json")}, "en")
            try:
                sdk_i18n.set_language("en")
                caps_en = capabilities_for_instrument(market, rec1)
                fin_en = next(item for item in caps_en["downloadKinds"] if item["id"] == "financials")
                assert fin_en["label"] == "Financials"

                sdk_i18n.set_language("zh-CN")
                caps_zh = capabilities_for_instrument(market, rec1)
                fin_zh = next(item for item in caps_zh["downloadKinds"] if item["id"] == "financials")
                assert fin_zh["label"] == "财报"
            finally:
                sdk_i18n.set_language(prev_lang)
        finally:
            await market.close()

    _run(scenario())


# ── 7. Wave R2A Real-Shape Source Fixtures & 500-Stock Memory Residence ─────


def test_sec_real_10q_dei_preserves_balance_sheet_and_10k_q4_eps_yoy(tmp_path: Path):
    """P0-2 & P1-6 regressions for SEC EDGAR:
    1. Real 10-Q filings carry cover-page ``dei:EntityCommonStockSharesOutstanding`` dated ~20 days
       AFTER quarter end; Q1/Q2/Q3 balance sheet metrics MUST all be preserved while comparative
       prior-FY balance sheet rows inside the 10-Q are still filtered out.
    2. Real 10-K filings report FY-only spans (NO standalone Q4 EPS or Q4 diluted shares span);
       Q4 EPS base = (FY - 9M) net_income / FY diluted shares MUST be derived and stored in
       ``epsQuarterBase`` so Q4 ``eps_yoy`` is non-null AND recomputes cleanly after a later split.
    """
    sec_data = {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            # Cover dates 19-22 days AFTER quarter end (previously triggered >15d filter wiping all 10-Q balance sheets!)
                            {"end": "2023-04-20", "filed": "2023-05-03", "form": "10-Q", "fp": "Q1", "accn": "a23q1", "val": 1_000_000_000},
                            {"end": "2023-07-21", "filed": "2023-08-03", "form": "10-Q", "fp": "Q2", "accn": "a23q2", "val": 1_000_000_000},
                            {"end": "2023-10-20", "filed": "2023-11-02", "form": "10-Q", "fp": "Q3", "accn": "a23q3", "val": 1_000_000_000},
                            {"end": "2024-01-22", "filed": "2024-02-02", "form": "10-K", "fp": "FY", "accn": "a23fy", "val": 1_000_000_000},
                            {"end": "2024-04-22", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "a24q1", "val": 1_000_000_000},
                            {"end": "2024-07-22", "filed": "2024-08-02", "form": "10-Q", "fp": "Q2", "accn": "a24q2", "val": 4_000_000_000},
                            {"end": "2024-10-21", "filed": "2024-11-01", "form": "10-Q", "fp": "Q3", "accn": "a24q3", "val": 4_000_000_000},
                            {"end": "2025-01-20", "filed": "2025-02-01", "form": "10-K", "fp": "FY", "accn": "a24fy", "val": 4_000_000_000},
                        ]
                    }
                }
            },
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {"start": "2023-01-01", "end": "2023-03-31", "filed": "2023-05-03", "form": "10-Q", "fp": "Q1", "accn": "a23q1", "val": 10_000_000_000},
                            {"start": "2023-01-01", "end": "2023-06-30", "filed": "2023-08-03", "form": "10-Q", "fp": "Q2", "accn": "a23q2", "val": 21_000_000_000},
                            {"start": "2023-01-01", "end": "2023-09-30", "filed": "2023-11-02", "form": "10-Q", "fp": "Q3", "accn": "a23q3", "val": 33_000_000_000},
                            {"start": "2023-01-01", "end": "2023-12-31", "filed": "2024-02-02", "form": "10-K", "fp": "FY", "accn": "a23fy", "val": 46_000_000_000},
                            {"start": "2024-01-01", "end": "2024-03-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "a24q1", "val": 12_000_000_000},
                            {"start": "2024-01-01", "end": "2024-06-30", "filed": "2024-08-02", "form": "10-Q", "fp": "Q2", "accn": "a24q2", "val": 25_000_000_000},
                            {"start": "2024-01-01", "end": "2024-09-30", "filed": "2024-11-01", "form": "10-Q", "fp": "Q3", "accn": "a24q3", "val": 39_000_000_000},
                            {"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-02-01", "form": "10-K", "fp": "FY", "accn": "a24fy", "val": 55_000_000_000},
                        ]
                    }
                },
                # NetIncomeLoss: 2023 Q4 = 10B - 7B = 3B; 2024 Q4 = 13.6B - 10B = 3.6B (+20% YoY!)
                "NetIncomeLoss": {
                    "units": {
                        "USD": [
                            {"start": "2023-01-01", "end": "2023-03-31", "filed": "2023-05-03", "form": "10-Q", "fp": "Q1", "accn": "a23q1", "val": 2_000_000_000},
                            {"start": "2023-01-01", "end": "2023-06-30", "filed": "2023-08-03", "form": "10-Q", "fp": "Q2", "accn": "a23q2", "val": 4_500_000_000},
                            {"start": "2023-01-01", "end": "2023-09-30", "filed": "2023-11-02", "form": "10-Q", "fp": "Q3", "accn": "a23q3", "val": 7_000_000_000},
                            {"start": "2023-01-01", "end": "2023-12-31", "filed": "2024-02-02", "form": "10-K", "fp": "FY", "accn": "a23fy", "val": 10_000_000_000},
                            {"start": "2024-01-01", "end": "2024-03-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "a24q1", "val": 2_400_000_000},
                            {"start": "2024-01-01", "end": "2024-06-30", "filed": "2024-08-02", "form": "10-Q", "fp": "Q2", "accn": "a24q2", "val": 6_000_000_000},
                            {"start": "2024-01-01", "end": "2024-09-30", "filed": "2024-11-01", "form": "10-Q", "fp": "Q3", "accn": "a24q3", "val": 10_000_000_000},
                            {"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-02-01", "form": "10-K", "fp": "FY", "accn": "a24fy", "val": 13_600_000_000},
                        ]
                    }
                },
                # Realistic 10-K: FY-only diluted shares (NO standalone Q4 span!). 4:1 split on 2024-06-10 -> 2024 FY shares = 4B.
                "WeightedAverageNumberOfDilutedSharesOutstanding": {
                    "units": {
                        "shares": [
                            {"start": "2023-01-01", "end": "2023-03-31", "filed": "2023-05-03", "form": "10-Q", "fp": "Q1", "accn": "a23q1", "val": 1_000_000_000},
                            {"start": "2023-04-01", "end": "2023-06-30", "filed": "2023-08-03", "form": "10-Q", "fp": "Q2", "accn": "a23q2", "val": 1_000_000_000},
                            {"start": "2023-07-01", "end": "2023-09-30", "filed": "2023-11-02", "form": "10-Q", "fp": "Q3", "accn": "a23q3", "val": 1_000_000_000},
                            {"start": "2023-01-01", "end": "2023-12-31", "filed": "2024-02-02", "form": "10-K", "fp": "FY", "accn": "a23fy", "val": 1_000_000_000},
                            {"start": "2024-01-01", "end": "2024-03-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "a24q1", "val": 1_000_000_000},
                            {"start": "2024-04-01", "end": "2024-06-30", "filed": "2024-08-02", "form": "10-Q", "fp": "Q2", "accn": "a24q2", "val": 4_000_000_000},
                            {"start": "2024-07-01", "end": "2024-09-30", "filed": "2024-11-01", "form": "10-Q", "fp": "Q3", "accn": "a24q3", "val": 4_000_000_000},
                            {"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-02-01", "form": "10-K", "fp": "FY", "accn": "a24fy", "val": 4_000_000_000},
                        ]
                    }
                },
                # Direct diluted EPS reported ONLY for Q1/Q2/Q3 (FQ) and FY (NO standalone Q4 span!).
                "EarningsPerShareDiluted": {
                    "units": {
                        "USD/shares": [
                            {"start": "2023-01-01", "end": "2023-03-31", "filed": "2023-05-03", "form": "10-Q", "fp": "Q1", "accn": "a23q1", "val": 2.00},
                            {"start": "2023-04-01", "end": "2023-06-30", "filed": "2023-08-03", "form": "10-Q", "fp": "Q2", "accn": "a23q2", "val": 2.50},
                            {"start": "2023-07-01", "end": "2023-09-30", "filed": "2023-11-02", "form": "10-Q", "fp": "Q3", "accn": "a23q3", "val": 2.50},
                            {"start": "2023-01-01", "end": "2023-12-31", "filed": "2024-02-02", "form": "10-K", "fp": "FY", "accn": "a23fy", "val": 10.00},
                            {"start": "2024-01-01", "end": "2024-03-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "a24q1", "val": 2.40},
                            {"start": "2024-04-01", "end": "2024-06-30", "filed": "2024-08-02", "form": "10-Q", "fp": "Q2", "accn": "a24q2", "val": 0.90},
                            {"start": "2024-07-01", "end": "2024-09-30", "filed": "2024-11-01", "form": "10-Q", "fp": "Q3", "accn": "a24q3", "val": 1.00},
                            {"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-02-01", "form": "10-K", "fp": "FY", "accn": "a24fy", "val": 3.40},
                        ]
                    }
                },
                "Assets": {
                    "units": {
                        "USD": [
                            {"end": "2023-12-31", "filed": "2024-02-02", "form": "10-K", "fp": "FY", "accn": "a23fy", "val": 100_000_000_000},
                            # Comparative prior-FY row inside Q1 2024 10-Q -> MUST still be filtered out!
                            {"end": "2023-12-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "a24q1", "val": 101_000_000_000},
                            # Actual Q1/Q2/Q3 2024 10-Q balance sheet instants -> MUST ALL be preserved!
                            {"end": "2024-03-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "a24q1", "val": 105_000_000_000},
                            {"end": "2024-06-30", "filed": "2024-08-02", "form": "10-Q", "fp": "Q2", "accn": "a24q2", "val": 110_000_000_000},
                            {"end": "2024-09-30", "filed": "2024-11-01", "form": "10-Q", "fp": "Q3", "accn": "a24q3", "val": 115_000_000_000},
                            {"end": "2024-12-31", "filed": "2025-02-01", "form": "10-K", "fp": "FY", "accn": "a24fy", "val": 120_000_000_000},
                        ]
                    }
                },
                "Liabilities": {
                    "units": {
                        "USD": [
                            {"end": "2024-03-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "a24q1", "val": 45_000_000_000},
                            {"end": "2024-06-30", "filed": "2024-08-02", "form": "10-Q", "fp": "Q2", "accn": "a24q2", "val": 47_000_000_000},
                            {"end": "2024-09-30", "filed": "2024-11-01", "form": "10-Q", "fp": "Q3", "accn": "a24q3", "val": 49_000_000_000},
                            {"end": "2024-12-31", "filed": "2025-02-01", "form": "10-K", "fp": "FY", "accn": "a24fy", "val": 50_000_000_000},
                        ]
                    }
                },
                "StockholdersEquity": {
                    "units": {
                        "USD": [
                            {"end": "2024-03-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "a24q1", "val": 60_000_000_000},
                            {"end": "2024-06-30", "filed": "2024-08-02", "form": "10-Q", "fp": "Q2", "accn": "a24q2", "val": 63_000_000_000},
                            {"end": "2024-09-30", "filed": "2024-11-01", "form": "10-Q", "fp": "Q3", "accn": "a24q3", "val": 66_000_000_000},
                            {"end": "2024-12-31", "filed": "2025-02-01", "form": "10-K", "fp": "FY", "accn": "a24fy", "val": 70_000_000_000},
                        ]
                    }
                },
                "AssetsCurrent": {
                    "units": {
                        "USD": [
                            {"end": "2024-03-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "a24q1", "val": 50_000_000_000},
                            {"end": "2024-06-30", "filed": "2024-08-02", "form": "10-Q", "fp": "Q2", "accn": "a24q2", "val": 52_000_000_000},
                            {"end": "2024-09-30", "filed": "2024-11-01", "form": "10-Q", "fp": "Q3", "accn": "a24q3", "val": 54_000_000_000},
                        ]
                    }
                },
                "LiabilitiesCurrent": {
                    "units": {
                        "USD": [
                            {"end": "2024-03-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "a24q1", "val": 25_000_000_000},
                            {"end": "2024-06-30", "filed": "2024-08-02", "form": "10-Q", "fp": "Q2", "accn": "a24q2", "val": 26_000_000_000},
                            {"end": "2024-09-30", "filed": "2024-11-01", "form": "10-Q", "fp": "Q3", "accn": "a24q3", "val": 27_000_000_000},
                        ]
                    }
                },
            },
        }
    }

    # Parse BEFORE splits arrive, then verify Q1/Q2/Q3 balance sheets & Q4 epsQuarterBase!
    payload_no_split = parse_company_facts(sec_data, splits=[])
    std = [r for r in payload_no_split.rows if r["scope"] == "standard"]

    # 1) Q1/Q2/Q3 2024 balance sheets MUST ALL be preserved (NOT wiped by dei cover date!)
    for q_str, exp_assets, exp_bv in (
        ("2024-03-31", 105e9, 60e9),
        ("2024-06-30", 110e9, 63e9),
        ("2024-09-30", 115e9, 66e9),
    ):
        p_ns = str(local_day_start_ns(date.fromisoformat(q_str), NY_TZ))
        q_map = {r["metric"]: float(r["value"]) for r in std if r["periodEnd"] == p_ns}
        assert q_map["total_assets_mrq"] == pytest.approx(exp_assets)
        assert q_map["book_value_mrq"] == pytest.approx(exp_bv)
        assert q_map["current_ratio"] == pytest.approx(2.0)
        assert "roe_ttm" in q_map and "roa_ttm" in q_map and "debt_to_assets" in q_map

    # Comparative 2023-12-31 row inside Q1 2024 10-Q (101B) MUST still be filtered out -> only 100B from 10-K remains!
    end_23fy = str(local_day_start_ns(date(2023, 12, 31), NY_TZ))
    assets_23 = [float(r["value"]) for r in std if r["metric"] == "total_assets_mrq" and r["periodEnd"] == end_23fy]
    assert assets_23 == [pytest.approx(100e9)]

    # 2) Q4 2023 & Q4 2024 EPS base derived from (FY - 9M) / FY diluted shares & emitted into epsQuarterBase!
    eps_base = payload_no_split.meta.get("epsQuarterBase") or []
    base_by_end = {item["periodEnd"]: item["value"] for item in eps_base}
    assert base_by_end["2023-12-31"] == pytest.approx(3.0)   # (10B - 7B) / 1B
    assert base_by_end["2024-12-31"] == pytest.approx(0.90)  # (13.6B - 10B) / 4B

    # Parse WITH 4:1 split on 2024-06-10 -> Q4 2024 eps_yoy = (0.90 - 3.0/4) / (3.0/4) = +0.20!
    splits = [(date(2024, 6, 10), 4.0, normalize_known_at_ns("2024-05-20", NY_TZ))]
    payload_split = parse_company_facts(sec_data, splits=splits)
    end_24fy = str(local_day_start_ns(date(2024, 12, 31), NY_TZ))
    q4_yoy = [
        float(r["value"])
        for r in payload_split.rows
        if r["metric"] == "eps_yoy" and r["periodEnd"] == end_24fy
    ]
    assert q4_yoy == [pytest.approx(0.20, rel=1e-6)]

    # 3) Write financials BEFORE actions -> later commit 4:1 split -> MergedStore & research.read recompute Q4 eps_yoy = +0.20!
    async def scenario():
        market = Market(None, tmp_path / "m_sec_q4", sources=[])
        try:
            iid = _register_equity(market, "US", "DEMO", "Demo Inc", "USD", "XNYS")
            rec = market.identity.record(iid)
            assert rec is not None
            market.research.write_financials(iid, {"source": "sec", **payload_no_split.meta, "rows": payload_no_split.rows}, source="sec")
            market.merged.ensure_synced()

            market.actions.write(
                iid,
                [{"exDate": str(local_day_start_ns(date(2024, 6, 10), NY_TZ)), "kind": "split", "ratio": "4", "knownAt": str(normalize_known_at_ns("2024-05-20", NY_TZ))}],
                start=ns_of_date("2024-01-01"),
                end=ns_of_date("2025-12-31"),
                source="yfinance",
                revision=1,
            )
            page = await market.research.read(
                {"kind": "financials", "instruments": [rec], "metrics": ["eps_yoy"], "fill": "none"}
            )
            pairs = list(zip(page["columns"]["periodEnd"], page["columns"]["value"], strict=True))
            q4_read = [float(v) for p, v in pairs if p == end_24fy]
            assert q4_read == [pytest.approx(0.20, rel=1e-6)]
        finally:
            await market.close()

    _run(scenario())


def test_sec_free_pit_shares_sidecar_independent_adr_guard_multiclass_and_comparative_dedup(tmp_path: Path):
    """Verify free US PIT ``shares`` from SEC EDGAR:
    1. Sidecar write during ``research(kind="financials")`` (zero extra network requests) +
       independent ``research(kind="shares")`` + concurrent gather without deadlock.
    2. 20-F ADR guard (``adr_guard=True``) blocks shares emission completely.
    3. Multi-class equity (GOOGL/META/BRK with >1% diverging ``dei`` cover values) falls back
       to consolidated income-statement weighted-average basic/diluted shares.
    4. ``us-gaap:CommonStockSharesOutstanding`` earliest-``knownAt`` comparative deduplication
       prevents next-year post-split comparative restatements from double-multiplying shares.
    """
    # A) 20-F ADR (BABA): MUST emit zero shares and set adrGuard=True!
    baba_20f = {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {"end": "2025-03-31", "filed": "2025-05-22", "form": "20-F", "fp": "FY", "accn": "b25", "val": 19_000_000_000},
                        ]
                    }
                }
            },
            "ifrs-full": {
                "Revenue": {
                    "units": {
                        "CNY": [
                            {"start": "2024-04-01", "end": "2025-03-31", "filed": "2025-05-22", "form": "20-F", "fp": "FY", "accn": "b25", "val": 996e9},
                        ]
                    }
                }
            },
        }
    }
    baba_sh = parse_company_shares(baba_20f)
    assert baba_sh.rows == []
    assert baba_sh.meta["adrGuard"] is True

    # B) Multi-class equity (GOOGL style): 3 diverging dei classes (>1%) -> falls back to consolidated Basic weighted avg (12.37B)!
    googl_multiclass = {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {"end": "2024-04-16", "filed": "2024-04-26", "form": "10-Q", "fp": "Q1", "accn": "g24q1", "val": 5_874_000_000},
                            {"end": "2024-04-16", "filed": "2024-04-26", "form": "10-Q", "fp": "Q1", "accn": "g24q1", "val": 867_000_000},
                            {"end": "2024-04-16", "filed": "2024-04-26", "form": "10-Q", "fp": "Q1", "accn": "g24q1", "val": 5_625_000_000},
                            # Q2 where only diluted weighted avg exists:
                            {"end": "2024-07-16", "filed": "2024-07-24", "form": "10-Q", "fp": "Q2", "accn": "g24q2", "val": 5_850_000_000},
                            {"end": "2024-07-16", "filed": "2024-07-24", "form": "10-Q", "fp": "Q2", "accn": "g24q2", "val": 867_000_000},
                        ]
                    }
                }
            },
            "us-gaap": {
                # Also present on balance sheet per-class (should be bypassed for multiclass filing!)
                "CommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {"end": "2024-03-31", "filed": "2024-04-26", "form": "10-Q", "fp": "Q1", "accn": "g24q1", "val": 5_874_000_000},
                        ]
                    }
                },
                "WeightedAverageNumberOfSharesOutstandingBasic": {
                    "units": {
                        "shares": [
                            {"start": "2024-01-01", "end": "2024-03-31", "filed": "2024-04-26", "form": "10-Q", "fp": "Q1", "accn": "g24q1", "val": 12_366_000_000},
                        ]
                    }
                },
                "WeightedAverageNumberOfDilutedSharesOutstanding": {
                    "units": {
                        "shares": [
                            {"start": "2024-01-01", "end": "2024-03-31", "filed": "2024-04-26", "form": "10-Q", "fp": "Q1", "accn": "g24q1", "val": 12_520_000_000},
                            {"start": "2024-04-01", "end": "2024-06-30", "filed": "2024-07-24", "form": "10-Q", "fp": "Q2", "accn": "g24q2", "val": 12_495_000_000},
                        ]
                    }
                },
            },
        }
    }
    googl_sh = parse_company_shares(googl_multiclass)
    assert len(googl_sh.rows) == 2
    assert googl_sh.rows[0]["shares"] == "12366000000"  # Q1 consolidated Basic (NOT halved 5.87B!)
    assert googl_sh.rows[0]["date"] == str(local_day_start_ns(date(2024, 3, 31), NY_TZ))
    assert googl_sh.rows[0]["knownAt"] == str(local_day_end_ns(date(2024, 4, 26), NY_TZ))
    assert googl_sh.rows[1]["shares"] == "12495000000"  # Q2 fallback to consolidated Diluted

    # C) Balance-sheet us-gaap:CommonStockSharesOutstanding earliest-knownAt comparative deduplication:
    # Next-year 10-K restates 2024-03-31 shares 10x after 2024-06-10 split -> MUST drop the comparative row!
    comp_split_data = {
        "facts": {
            "us-gaap": {
                "CommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {"end": "2024-03-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q1", "accn": "n24q1", "val": 2_460_000_000},
                            # Next year's comparative row restated 10x post-split -> MUST NOT overwrite or emit!
                            {"end": "2024-03-31", "filed": "2025-05-02", "form": "10-K", "fp": "FY", "accn": "n25fy", "val": 24_600_000_000},
                        ]
                    }
                }
            }
        }
    }
    comp_sh = parse_company_shares(comp_split_data)
    assert len(comp_sh.rows) == 1
    assert comp_sh.rows[0]["shares"] == "2460000000"
    assert comp_sh.rows[0]["knownAt"] == str(local_day_end_ns(date(2024, 5, 3), NY_TZ))
    # Verify effective_pit_shares multiplies ONCE by 10 -> 24.6B (NEVER 246B!) when fresh,
    # proves the 2025-05-02 comparative row was dropped (reporting_cadence=None at 2025-06-01 -> 24.6B),
    # and enforces quarterly staleness expiry at 2025-06-01 (427d old -> NaN).
    sh_obs = [ShareObservation(int(r["date"]), float(r["shares"]), r["kind"], int(r["knownAt"])) for r in comp_sh.rows]
    sp_ev = [SplitEvent(local_day_start_ns(date(2024, 6, 10), NY_TZ), 10.0, local_day_start_ns(date(2024, 5, 22), NY_TZ))]
    assert effective_pit_shares(local_day_end_ns(date(2024, 7, 1), NY_TZ), sh_obs, sp_ev, tz_name=NY_TZ) == pytest.approx(24_600_000_000.0)
    assert effective_pit_shares(
        local_day_end_ns(date(2025, 6, 1), NY_TZ), sh_obs, sp_ev, tz_name=NY_TZ, reporting_cadence=None
    ) == pytest.approx(24_600_000_000.0)
    assert math.isnan(effective_pit_shares(local_day_end_ns(date(2025, 6, 1), NY_TZ), sh_obs, sp_ev, tz_name=NY_TZ))

    # D) End-to-end SecFilings: sidecar write on financials (0 extra HTTP calls) + independent shares + concurrent no deadlock!
    aapl_facts = {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {"end": "2024-04-19", "filed": "2024-05-03", "form": "10-Q", "fp": "Q2", "accn": "aapl24q2", "val": 15_334_082_000},
                        ]
                    }
                }
            },
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {"start": "2024-01-01", "end": "2024-03-31", "filed": "2024-05-03", "form": "10-Q", "fp": "Q2", "accn": "aapl24q2", "val": 90_753_000_000},
                        ]
                    }
                },
            },
        }
    }

    async def scenario():
        egress = ReplayEgress()
        facts_hits: list[str] = []
        egress.add("company_tickers.json", {"0": {"ticker": "AAPL", "cik_str": 320193}, "1": {"ticker": "MSFT", "cik_str": 789019}})

        def _facts(url, _params):
            facts_hits.append(url)
            return aapl_facts

        egress.add("api/xbrl/companyfacts/CIK", _facts)
        market = Market(None, tmp_path / "m_sec_sh", egress=egress)
        await market.start(load_catalogs=False)
        try:
            await market.admin.configure("sec", {"contactEmail": "user@example.com"}, allow_secrets=False)
            aapl_id = _register_equity(market, "US", "AAPL", "Apple", "USD", "XNYS")
            msft_id = _register_equity(market, "US", "MSFT", "Microsoft", "USD", "XNYS")
            aapl_rec = market.identity.record(aapl_id)
            msft_rec = market.identity.record(msft_id)
            assert aapl_rec is not None and msft_rec is not None

            # SEC is now the free strict-PIT shares source for US equities!
            assert market.research.source_for(aapl_rec, "shares", pit_mode="strict") == "sec"

            # 1) Fetch financials -> sidecar writes shares with ZERO extra network calls!
            await market.research.read({"kind": "financials", "instruments": [aapl_rec], "pitMode": "strict", "fill": "await"})
            hits_after_fin = len(facts_hits)
            assert hits_after_fin == 1
            sh_page = await market.research.read({"kind": "shares", "instruments": [aapl_rec], "pitMode": "strict", "fill": "await"})
            assert sh_page["coverage"][0]["sourceId"] == "sec"
            assert sh_page["coverage"][0]["filingDateMode"] == "strict"
            assert sh_page["columns"]["shares"] == ["15334082000"]
            assert len(facts_hits) == hits_after_fin  # ZERO extra SEC request!

            # 2) Independent shares fetch & concurrent financials+shares on MSFT without deadlock!
            fin_doc, sh_doc = await asyncio.wait_for(
                asyncio.gather(
                    market.research.ensure(msft_rec, "financials", pit_mode="strict", source="sec"),
                    market.research.ensure(msft_rec, "shares", pit_mode="strict", source="sec"),
                ),
                timeout=5.0,
            )
            assert fin_doc is not None and sh_doc is not None
            assert sh_doc["rows"][0]["shares"] == "15334082000"
        finally:
            await market.close()

    _run(scenario())


def test_tushare_fina_indicator_update_flag_field_same_day_correction_split_par_and_raw_units(tmp_path: Path):
    """Wave R2A regressions for Tushare Pro:
    1. ``_fetch_fina_indicator_all`` explicitly passes ``update_flag`` in ``fields`` on initial & paginated calls.
    2. Same-day ``update_flag="1"`` correction (``ann_date == f_ann_date``) with changed value is preserved
       and supersedes the uncorrected same-day ``update_flag="0"`` value.
    3. Non-1-RMB par stock falling back to ``direct_eps_ytd`` safely omits cross-split YTD subtraction.
    4. ``raw:tushare:*`` non-monetary fields carry ``currency=None`` and proper ``unit``.
    5. Calibrated ``rpm=50`` estimation reflects 5 requests (~6.0 s/stock).
    """
    inc_fields = [
        "ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "comp_type", "update_flag",
        "total_revenue", "revenue", "oper_cost", "operate_profit", "n_income_attr_p", "basic_eps", "diluted_eps",
    ]
    bs_fields = [
        "ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "comp_type", "update_flag",
        "total_assets", "total_liab", "total_hldr_eqy_exc_min_int", "money_cap", "total_share",
    ]
    cf_fields = ["ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "comp_type", "update_flag", "n_cashflow_act"]
    fi_fields = ["ts_code", "ann_date", "end_date", "update_flag", "ebitda", "roe", "current_ratio", "turn_days"]

    # 1) Same-day correction (ann_date == f_ann_date == 20250402): update_flag="0" had typo 120_000 / 200_000,
    #    same-day update_flag="1" corrected to 123_000 / 210_000!
    corr_inc = [
        ["600519.SH", "20250402", "20250402", "20241231", "1", "1", "0", 120_000, 120_000, 20_000, 80_000, 60_000, 6.0, 6.0],
        ["600519.SH", "20250402", "20250402", "20241231", "1", "1", "1", 123_000, 123_000, 20_000, 83_000, 62_000, 6.2, 6.2],
    ]
    corr_bs = [
        ["600519.SH", "20250402", "20250402", "20241231", "1", "1", "0", 200_000, 50_000, 150_000, 80_000, 10_000],
        ["600519.SH", "20250402", "20250402", "20241231", "1", "1", "1", 210_000, 50_000, 160_000, 80_000, 10_000],
    ]
    corr_fi = [["600519.SH", "20250402", "20241231", "1", 85_000, 0.35, 3.2, 45.0]]
    corr_pl = parse_tushare_financials(
        income=(inc_fields, corr_inc),
        balancesheet=(bs_fields, corr_bs),
        cashflow=(cf_fields, []),
        fina_indicator=(fi_fields, corr_fi),
    )
    rev_rows = [r for r in corr_pl.rows if r["metric"] == "revenue_ttm"]
    assert len(rev_rows) == 1 and float(rev_rows[0]["value"]) == pytest.approx(123_000.0)
    assets_rows = [r for r in corr_pl.rows if r["metric"] == "total_assets_mrq"]
    assert [float(r["value"]) for r in assets_rows] == [200_000.0, 210_000.0]
    assert [r["revision"] for r in assets_rows] == [0, 1]

    # 2) Raw unit/currency hygiene
    raw_by_metric = {r["metric"]: r for r in corr_pl.rows if r["scope"] == "raw"}
    assert raw_by_metric["raw:tushare:balancesheet:total_share"]["unit"] == "shares"
    assert raw_by_metric["raw:tushare:balancesheet:total_share"]["currency"] is None
    assert raw_by_metric["raw:tushare:income:basic_eps"]["unit"] == "CNY/shares"
    assert raw_by_metric["raw:tushare:income:basic_eps"]["currency"] is None
    assert raw_by_metric["raw:tushare:fina_indicator:roe"]["unit"] == "ratio"
    assert raw_by_metric["raw:tushare:fina_indicator:roe"]["currency"] is None
    assert raw_by_metric["raw:tushare:fina_indicator:current_ratio"]["currency"] is None
    assert raw_by_metric["raw:tushare:fina_indicator:turn_days"]["unit"] == "days"
    assert raw_by_metric["raw:tushare:fina_indicator:turn_days"]["currency"] is None
    assert raw_by_metric["raw:tushare:fina_indicator:ebitda"]["currency"] == "CNY"
    assert raw_by_metric["raw:tushare:income:total_revenue"]["currency"] == "CNY"

    # 3) Non-1-RMB par stock (0.1-RMB par) in a 2:1 split year (exDate 2024-06-15):
    #    Q1 YTD EPS = 1.00 (pre-split 1B shares), H1 YTD EPS = 1.10 (post-split 2B shares -> true Q2 = 0.60, naive H1-Q1 = 0.10!)
    #    Q3 YTD EPS = 1.70 (post-split -> Q3 = 1.70 - 1.10 = 0.60, safe!), Q4 YTD EPS = 2.40 (post-split -> Q4 = 0.70, safe!)
    par_inc = [
        ["601899.SH", "20230425", "20230425", "20230331", "1", "1", "0", 10e9, 10e9, 5e9, 2e9, 0.8e9, 0.80, 0.80],
        ["601899.SH", "20230825", "20230825", "20230630", "1", "1", "0", 20e9, 20e9, 10e9, 4e9, 1.8e9, 1.80, 1.80],
        ["601899.SH", "20231025", "20231025", "20230930", "1", "1", "0", 30e9, 30e9, 15e9, 6e9, 2.8e9, 2.80, 2.80],
        ["601899.SH", "20240325", "20240325", "20231231", "1", "1", "0", 40e9, 40e9, 20e9, 8e9, 4.0e9, 4.00, 4.00],
        ["601899.SH", "20240425", "20240425", "20240331", "1", "1", "0", 12e9, 12e9, 6e9, 2.5e9, 1.0e9, 1.00, 1.00],
        ["601899.SH", "20240825", "20240825", "20240630", "1", "1", "0", 25e9, 25e9, 12e9, 5.5e9, 2.2e9, 1.10, 1.10],
        ["601899.SH", "20241025", "20241025", "20240930", "1", "1", "0", 38e9, 38e9, 18e9, 8.5e9, 3.4e9, 1.70, 1.70],
        ["601899.SH", "20250325", "20250325", "20241231", "1", "1", "0", 52e9, 52e9, 24e9, 12e9, 4.8e9, 2.40, 2.40],
    ]
    # total_share is 0.1x real shares (0.1-RMB par -> rejected by par-value guard -> falls back to direct_eps_ytd!)
    par_bs = [
        ["601899.SH", "20240425", "20240425", "20240331", "1", "1", "0", 100e9, 40e9, 60e9, 10e9, 0.1e9],
        ["601899.SH", "20240825", "20240825", "20240630", "1", "1", "0", 110e9, 44e9, 66e9, 11e9, 0.2e9],
    ]
    par_splits = [(date(2024, 6, 15), 2.0, normalize_known_at_ns("2024-05-20", SH_TZ))]
    par_pl = parse_tushare_financials(
        income=(inc_fields, par_inc),
        balancesheet=(bs_fields, par_bs),
        cashflow=(cf_fields, []),
        fina_indicator=(fi_fields, []),
        splits=par_splits,
    )
    eps_base = {item["periodEnd"]: item["value"] for item in par_pl.meta.get("epsQuarterBase") or []}
    assert "2024-03-31" in eps_base and eps_base["2024-03-31"] == pytest.approx(1.00)
    assert "2024-06-30" not in eps_base  # Cross-split Q2 safely omitted instead of distorted 0.10!
    assert eps_base["2024-09-30"] == pytest.approx(0.60)  # Post-split Q3 = 1.70 - 1.10
    assert eps_base["2024-12-31"] == pytest.approx(0.70)  # Post-split Q4 = 2.40 - 1.70
    # 2024-09-30 eps_yoy vs 2023-09-30 (1.00 / 2 = 0.50 post-split) -> (0.60 - 0.50) / 0.50 = +0.20!
    end_24q3 = str(local_day_start_ns(date(2024, 9, 30), SH_TZ))
    yoy_q3 = [float(r["value"]) for r in par_pl.rows if r["metric"] == "eps_yoy" and r["periodEnd"] == end_24q3]
    assert yoy_q3 == [pytest.approx(0.20, rel=1e-6)]

    # 4) Verify _fetch_fina_indicator_all explicitly requests update_flag in fields + calibrated rpm=50 estimate
    async def scenario():
        captured_fields: list[str] = []
        egress = ReplayEgress()
        orig_json = egress.json

        async def spy_json(source_id, url, *, method="GET", params=None, headers=None, data=None, json_body=None, timeout=20.0, cookies=None, accept_status=()):
            if isinstance(json_body, dict) and json_body.get("api_name") == "fina_indicator":
                captured_fields.append(str(json_body.get("fields") or ""))
                return {"code": 0, "data": {"fields": fi_fields, "items": corr_fi}}
            return await orig_json(
                source_id, url, method=method, params=params, headers=headers, data=data,
                json_body=json_body, timeout=timeout, cookies=cookies, accept_status=accept_status,
            )

        egress.json = spy_json  # type: ignore[method-assign]
        market = Market(None, tmp_path / "m_ts_r2a", egress=egress)
        await market.start(load_catalogs=False)
        try:
            await market.admin.configure("tushare", {"token": "tok"}, allow_secrets=True)
            src = market.registry.entry("tushare").source
            await src._fetch_fina_indicator_all("600519.SH")
            assert len(captured_fields) == 1
            assert "update_flag" in captured_fields[0].split(",")

            # Calibrated estimate at default rpm=50: 5 requests -> 6.0s per instrument
            cn_id = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG")
            rec = market.identity.record(cn_id)
            assert rec is not None
            est_sec, miss = market.research.estimate_research_fill([rec], "financials", None, None, source="tushare")
            assert miss == 1 and est_sec == pytest.approx(6.0, rel=1e-3)
        finally:
            await market.close()

    _run(scenario())


def test_baostock_unfiled_quarter_recovery_mid_quarter_end_5q_warmup_and_raw_units(tmp_path: Path, monkeypatch):
    """Wave R2A regressions for BaoStock:
    1. Unfiled quarter returning empty from all 5 endpoints is NOT poisoned in ``parts``/``done``
       and is cleanly recovered on subsequent ``ensure`` / ``refresh``.
    2. ``research_parts`` with ``end`` mid-quarter never emits the unfinished quarter.
    3. ``research_parts(kind="financials")`` extends ``start`` back 5 quarters (bounded by
       ``listedFrom`` and ``2007-01-01``), and ``estimate_item`` uses the exact same parts list.
    4. ``raw:baostock:*`` non-monetary fields carry ``currency=None``.
    """
    pl = build_baostock_financials(_moutai_baostock_quarters())
    raw_by_metric = {r["metric"]: r for r in pl.rows if r["scope"] == "raw"}
    assert raw_by_metric["raw:baostock:profit:totalShare"]["unit"] == "shares"
    assert raw_by_metric["raw:baostock:profit:totalShare"]["currency"] is None
    assert raw_by_metric["raw:baostock:profit:epsTTM"]["unit"] == "CNY/shares"
    assert raw_by_metric["raw:baostock:profit:epsTTM"]["currency"] is None
    assert raw_by_metric["raw:baostock:balance:assetToEquity"]["unit"] == "ratio"
    assert raw_by_metric["raw:baostock:balance:assetToEquity"]["currency"] is None
    assert raw_by_metric["raw:baostock:cashflow:CFOToNP"]["currency"] is None
    assert raw_by_metric["raw:baostock:profit:netProfit"]["currency"] == "CNY"

    async def scenario():
        quarters = dict(_moutai_baostock_quarters())
        quarters.pop("2025Q1", None)  # Initially 2025Q1 is unfiled (empty)!
        market = Market(None, tmp_path / "m_bs_r2a", egress=ReplayEgress())
        await market.start(load_catalogs=False)
        try:
            cn_id = _register_equity(market, "CN", "600519.SH", "Moutai", "CNY", "XSHG", listed_from="2001-08-27")
            ipo_id = _register_equity(market, "CN", "688999.SH", "NewIPO", "CNY", "XSHG", listed_from="2023-06-15")
            rec = market.identity.record(cn_id)
            ipo_rec = market.identity.record(ipo_id)
            assert rec is not None and ipo_rec is not None

            bs_src = market.registry.entry("baostock").source
            target = market.data.target(rec, "production", "baostock")
            ipo_target = market.data.target(ipo_rec, "production", "baostock")

            # Mid-quarter end (2024-05-15) MUST NOT emit unfinished 2024Q2!
            mid_fin = bs_src.research_parts("baostock", target, "financials", ns_of_date("2024-01-01"), ns_of_date("2024-05-15"))
            assert mid_fin == ["2022Q4", "2023Q1", "2023Q2", "2023Q3", "2023Q4", "2024Q1"]
            mid_sh = bs_src.research_parts("baostock", target, "shares", ns_of_date("2024-01-01"), ns_of_date("2024-05-15"))
            assert mid_sh == ["2024Q1"]

            # 5-quarter warmup respects listedFrom and 2007-01-01 lower bounds!
            ipo_parts = bs_src.research_parts("baostock", ipo_target, "financials", ns_of_date("2024-01-01"), ns_of_date("2024-04-01"))
            assert ipo_parts == ["2023Q2", "2023Q3", "2023Q4", "2024Q1"]
            early_parts = bs_src.research_parts("baostock", target, "financials", ns_of_date("2007-06-01"), ns_of_date("2007-10-01"))
            assert early_parts == ["2007Q1", "2007Q2", "2007Q3"]

            # Estimate uses the exact same part list (6 parts * 2.0s @ rpm=30 = 12.0s)!
            est = market.research.estimate_item(
                rec, "financials", ns_of_date("2024-01-01"), ns_of_date("2024-05-15"), pit_mode="strict", source="baostock"
            )
            assert est is not None and est["requests"] == 6 * 5 and est["seconds"] == pytest.approx(12.0, rel=1e-3)

            ep_by_fn = {
                "query_profit_data": "profit",
                "query_growth_data": "growth",
                "query_balance_data": "balance",
                "query_cash_flow_data": "cashflow",
                "query_dupont_data": "dupont",
            }
            queried_parts: list[str] = []

            async def fake_query(fn_name: str, _code: str, year: int, quarter: int):
                p_str = f"{year}Q{quarter}"
                if fn_name == "query_profit_data":
                    queried_parts.append(p_str)
                snap = quarters.get(p_str, {}).get(ep_by_fn[fn_name], {})
                if not snap:
                    return [], []
                fields = list(snap.keys())
                return fields, [[snap[f] for f in fields]]

            monkeypatch.setattr(bs_src.client, "query", fake_query)

            # First ensure with 2025Q1 unfiled -> 2025Q1 MUST NOT be marked done and gets 24h emptyCheckedAt cooldown!
            doc1 = await market.research.ensure(
                rec, "financials", start=ns_of_date("2024-04-01"), end=ns_of_date("2025-04-01"),
                pit_mode="strict", source="baostock",
            )
            assert doc1 is not None
            assert "2025Q1" not in doc1["parts"]
            assert "2024Q4" in doc1["parts"]
            assert "2025Q1" in (doc1.get("emptyCheckedAt") or {})

            # Now 2025Q1 gets published -> skipped within 24h cooldown, then once cooldown expires (>24h),
            # next ensure fetches ONLY 2025Q1 (no poison!) and recovers it!
            quarters["2025Q1"] = {
                "profit": {"code": "sh.600519", "pubDate": "2025-04-28", "statDate": "2025-03-31", "roeAvg": "0.11", "npMargin": "0.52", "gpMargin": "0.92", "netProfit": "28000", "epsTTM": "71.0", "MBRevenue": "52000", "totalShare": "1256197800", "liqaShare": "1256197800"},
                "growth": {"code": "sh.600519", "pubDate": "2025-04-28", "statDate": "2025-03-31", "YOYNI": "0.12"},
                "balance": {"code": "sh.600519", "pubDate": "2025-04-28", "statDate": "2025-03-31", "currentRatio": "5.0", "assetToEquity": "1.22"},
                "cashflow": {"code": "sh.600519", "pubDate": "2025-04-28", "statDate": "2025-03-31", "CFOToNP": "0.45"},
                "dupont": {"code": "sh.600519", "pubDate": "2025-04-28", "statDate": "2025-03-31", "dupontPnitoni": "0.96"},
            }
            queried_parts.clear()
            doc_cool = await market.research.ensure(
                rec, "financials", start=ns_of_date("2024-04-01"), end=ns_of_date("2025-04-01"),
                pit_mode="strict", source="baostock",
            )
            assert queried_parts == []
            assert doc_cool is not None and "2025Q1" not in doc_cool["parts"]

            raw_doc = market.research.documents["financials"].read_uncached(f"{cn_id}__baostock")
            assert raw_doc is not None
            raw_doc["emptyCheckedAt"]["2025Q1"] = int(raw_doc["emptyCheckedAt"]["2025Q1"]) - 2 * DAY_NS
            market.research.documents["financials"].write(f"{cn_id}__baostock", raw_doc)
            queried_parts.clear()
            doc2 = await market.research.ensure(
                rec, "financials", start=ns_of_date("2024-04-01"), end=ns_of_date("2025-04-01"),
                pit_mode="strict", source="baostock",
            )
            assert doc2 is not None and "2025Q1" in doc2["parts"]
            assert queried_parts == ["2025Q1"]
        finally:
            await market.close()

    _run(scenario())


def test_eastmoney_and_sharadar_non_par_split_eps_raw_units_and_sharadar_split_safety(tmp_path: Path):
    """Wave R2A regressions for Eastmoney & Sharadar:
    1. Eastmoney 0.1-RMB par stock in a split year omits cross-split Q2 direct EPS subtraction,
       emits ``epsQuarterBase``, and classifies non-monetary ``raw:eastmoney:*`` with ``currency=None``.
    2. Sharadar classifies non-monetary ``raw:sharadar:*`` with ``currency=None`` and preserves exact
       NVDA ``eps_yoy = +1.68`` even after ``market.actions`` records the 10:1 split (zero double-split).
    """
    # 1) Eastmoney 0.1-RMB par stock with 2:1 split on 2024-06-15
    em_inc = [
        {"REPORT_DATE": "2023-03-31", "NOTICE_DATE": "2023-04-25", "TOTAL_OPERATE_INCOME": 10e9, "TOTAL_OPERATE_INCOME_YOY": 0.15, "OPERATE_INCOME": 10e9, "OPERATE_COST": 5e9, "OPERATE_PROFIT": 2e9, "PARENT_NETPROFIT": 0.8e9, "BASIC_EPS": 0.80, "DILUTED_EPS": 0.80},
        {"REPORT_DATE": "2023-06-30", "NOTICE_DATE": "2023-08-25", "TOTAL_OPERATE_INCOME": 20e9, "TOTAL_OPERATE_INCOME_YOY": 0.16, "OPERATE_INCOME": 20e9, "OPERATE_COST": 10e9, "OPERATE_PROFIT": 4e9, "PARENT_NETPROFIT": 1.8e9, "BASIC_EPS": 1.80, "DILUTED_EPS": 1.80},
        {"REPORT_DATE": "2023-09-30", "NOTICE_DATE": "2023-10-25", "TOTAL_OPERATE_INCOME": 30e9, "TOTAL_OPERATE_INCOME_YOY": 0.17, "OPERATE_INCOME": 30e9, "OPERATE_COST": 15e9, "OPERATE_PROFIT": 6e9, "PARENT_NETPROFIT": 2.8e9, "BASIC_EPS": 2.80, "DILUTED_EPS": 2.80},
        {"REPORT_DATE": "2023-12-31", "NOTICE_DATE": "2024-03-25", "TOTAL_OPERATE_INCOME": 40e9, "TOTAL_OPERATE_INCOME_YOY": 0.18, "OPERATE_INCOME": 40e9, "OPERATE_COST": 20e9, "OPERATE_PROFIT": 8e9, "PARENT_NETPROFIT": 4.0e9, "BASIC_EPS": 4.00, "DILUTED_EPS": 4.00},
        {"REPORT_DATE": "2024-03-31", "NOTICE_DATE": "2024-04-25", "TOTAL_OPERATE_INCOME": 12e9, "TOTAL_OPERATE_INCOME_YOY": 0.20, "OPERATE_INCOME": 12e9, "OPERATE_COST": 6e9, "OPERATE_PROFIT": 2.5e9, "PARENT_NETPROFIT": 1.0e9, "BASIC_EPS": 1.00, "DILUTED_EPS": 1.00},
        {"REPORT_DATE": "2024-06-30", "NOTICE_DATE": "2024-08-25", "TOTAL_OPERATE_INCOME": 25e9, "TOTAL_OPERATE_INCOME_YOY": 0.25, "OPERATE_INCOME": 25e9, "OPERATE_COST": 12e9, "OPERATE_PROFIT": 5.5e9, "PARENT_NETPROFIT": 2.2e9, "BASIC_EPS": 1.10, "DILUTED_EPS": 1.10},
        {"REPORT_DATE": "2024-09-30", "NOTICE_DATE": "2024-10-25", "TOTAL_OPERATE_INCOME": 38e9, "TOTAL_OPERATE_INCOME_YOY": 0.27, "OPERATE_INCOME": 38e9, "OPERATE_COST": 18e9, "OPERATE_PROFIT": 8.5e9, "PARENT_NETPROFIT": 3.4e9, "BASIC_EPS": 1.70, "DILUTED_EPS": 1.70},
        {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-25", "TOTAL_OPERATE_INCOME": 52e9, "TOTAL_OPERATE_INCOME_YOY": 0.30, "OPERATE_INCOME": 52e9, "OPERATE_COST": 24e9, "OPERATE_PROFIT": 12e9, "PARENT_NETPROFIT": 4.8e9, "BASIC_EPS": 2.40, "DILUTED_EPS": 2.40},
    ]
    em_bs = [
        {"REPORT_DATE": "2024-03-31", "NOTICE_DATE": "2024-04-25", "TOTAL_ASSETS": 100e9, "TOTAL_LIABILITIES": 40e9, "TOTAL_PARENT_EQUITY": 60e9, "MONETARYFUNDS": 10e9, "SHARE_CAPITAL": 0.1e9, "GROSS_PROFIT_RATIO": 0.50},
        {"REPORT_DATE": "2024-06-30", "NOTICE_DATE": "2024-08-25", "TOTAL_ASSETS": 110e9, "TOTAL_LIABILITIES": 44e9, "TOTAL_PARENT_EQUITY": 66e9, "MONETARYFUNDS": 11e9, "SHARE_CAPITAL": 0.2e9, "GROSS_PROFIT_RATIO": 0.52},
    ]
    em_splits = [(date(2024, 6, 15), 2.0, normalize_known_at_ns("2024-05-20", SH_TZ))]
    em_pl, em_sh = parse_eastmoney_f10("G", em_inc, em_bs, [], splits=em_splits)
    assert em_sh == []  # 0.1-RMB par rejected
    em_base = {item["periodEnd"]: item["value"] for item in em_pl.meta.get("epsQuarterBase") or []}
    assert "2024-06-30" not in em_base  # Cross-split Q2 safely omitted!
    assert em_base["2024-09-30"] == pytest.approx(0.60)
    assert em_base["2024-12-31"] == pytest.approx(0.70)

    em_raw = {r["metric"]: r for r in em_pl.rows if r["scope"] == "raw"}
    assert em_raw["raw:eastmoney:SHARE_CAPITAL"]["unit"] == "shares"
    assert em_raw["raw:eastmoney:SHARE_CAPITAL"]["currency"] is None
    assert em_raw["raw:eastmoney:BASIC_EPS"]["unit"] == "CNY/shares"
    assert em_raw["raw:eastmoney:BASIC_EPS"]["currency"] is None
    assert em_raw["raw:eastmoney:TOTAL_OPERATE_INCOME_YOY"]["unit"] == "ratio"
    assert em_raw["raw:eastmoney:TOTAL_OPERATE_INCOME_YOY"]["currency"] is None
    assert em_raw["raw:eastmoney:GROSS_PROFIT_RATIO"]["unit"] == "ratio"
    assert em_raw["raw:eastmoney:GROSS_PROFIT_RATIO"]["currency"] is None
    assert em_raw["raw:eastmoney:TOTAL_OPERATE_INCOME"]["currency"] == "CNY"

    # 2) Sharadar raw unit/currency hygiene + split safety when market.actions ALSO has the 10:1 split!
    sf1_fields = [
        "ticker", "dimension", "calendardate", "datekey", "reportperiod", "lastupdated",
        "revenue", "netinccmn", "epsdil", "assets", "sharesbas", "sharefactor", "roe", "pe", "currentratio",
    ]
    sf1_rows = [
        ["NVDA", "ARQ", "2023-06-30", "2023-08-28", "2023-06-30", "2026-01-15", 13_500, 6_000, 0.25, 49_500, 24_700_000_000, 1.0, 0.45, 50.0, 2.8],
        ["NVDA", "ARQ", "2024-06-30", "2024-08-28", "2024-06-30", "2026-01-15", 30_000, 16_600, 0.67, 85_200, 24_600_000_000, 1.0, 0.90, 45.0, 4.2],
    ]
    sh_pl = parse_sharadar_sf1(sf1_fields, sf1_rows, splits=[(date(2024, 6, 10), 10.0)])
    sh_raw = {r["metric"]: r for r in sh_pl.rows if r["scope"] == "raw"}
    assert sh_raw["raw:sharadar:sharesbas"]["unit"] == "shares"
    assert sh_raw["raw:sharadar:sharesbas"]["currency"] is None
    assert sh_raw["raw:sharadar:sharefactor"]["unit"] == "ratio"
    assert sh_raw["raw:sharadar:sharefactor"]["currency"] is None
    assert sh_raw["raw:sharadar:epsdil"]["unit"] == "USD/shares"
    assert sh_raw["raw:sharadar:epsdil"]["currency"] is None
    assert sh_raw["raw:sharadar:roe"]["unit"] == "ratio"
    assert sh_raw["raw:sharadar:roe"]["currency"] is None
    assert sh_raw["raw:sharadar:pe"]["currency"] is None
    assert sh_raw["raw:sharadar:currentratio"]["currency"] is None
    assert sh_raw["raw:sharadar:revenue"]["currency"] == "USD"

    async def scenario():
        market = Market(None, tmp_path / "m_sh_split", sources=[])
        try:
            iid = _register_equity(market, "US", "NVDA", "Nvidia", "USD", "XNYS")
            rec = market.identity.record(iid)
            assert rec is not None
            market.research.write_financials(iid, {"source": "sharadar", **sh_pl.meta, "rows": sh_pl.rows}, source="sharadar")
            market.actions.write(
                iid,
                [{"exDate": str(local_day_start_ns(date(2024, 6, 10), NY_TZ)), "kind": "split", "ratio": "10", "knownAt": str(normalize_known_at_ns("2024-05-22", NY_TZ))}],
                start=ns_of_date("2024-01-01"),
                end=ns_of_date("2025-12-31"),
                source="yfinance",
                revision=1,
            )
            market.merged.ensure_synced()
            tbl = market.merged.read_financials()
            yoy_vals = [v for m, v in zip(tbl["metric"].to_pylist(), tbl["value"].to_pylist(), strict=True) if m == "eps_yoy"]
            assert yoy_vals == [pytest.approx((0.67 - 0.25) / 0.25, rel=1e-6)]
            page = await market.research.read({"kind": "financials", "instruments": [rec], "metrics": ["eps_yoy"], "fill": "none"})
            assert [float(v) for v in page["columns"]["value"]] == [pytest.approx((0.67 - 0.25) / 0.25, rel=1e-6)]
        finally:
            await market.close()

    _run(scenario())


def test_500_stock_merged_store_streaming_rebuild_and_memory_residence(tmp_path: Path):
    """P0-3 scale & memory regression:
    500 stocks x (4 quarters x 29 canonical metrics = 58,000 standard rows + 200 raw:* sidecar rows/stock = 100,000 raw rows):
    - ``DocumentStore._documents`` stays strictly <= ``BULK_DOC_MAX_CACHED`` (32) and raw sidecar stays 0.
    - ``MergedStore._write_financials()`` streams directly from disk bypassing cache (0 resident docs)
      with peak Python memory well below the OOM ceiling.
    """
    async def scenario():
        market = Market(None, tmp_path / "m_500", sources=[])
        try:
            n_stocks = 500
            periods = [
                (str(local_day_start_ns(date(2024, 3, 31), NY_TZ)), str(local_day_end_ns(date(2024, 5, 1), NY_TZ))),
                (str(local_day_start_ns(date(2024, 6, 30), NY_TZ)), str(local_day_end_ns(date(2024, 8, 1), NY_TZ))),
                (str(local_day_start_ns(date(2024, 9, 30), NY_TZ)), str(local_day_end_ns(date(2024, 11, 1), NY_TZ))),
                (str(local_day_start_ns(date(2024, 12, 31), NY_TZ)), str(local_day_end_ns(date(2025, 2, 1), NY_TZ))),
            ]
            ids = market.identity.upsert_listings(
                "US",
                [
                    {
                        "code": f"S{i:04d}",
                        "name": f"Scale Stock {i}",
                        "assetClass": "equity",
                        "currency": "USD",
                        "calendarId": "XNYS",
                    }
                    for i in range(n_stocks)
                ],
                source="test",
            )
            fin_store = market.research.documents["financials"]
            raw_store = market.research.financials_raw

            # Pre-build template rows once so seeding 500 stocks is fast (<2s) while writing real layered files!
            std_template = [
                {
                    "metric": met,
                    "periodEnd": p_end,
                    "periodKind": "TTM" if met.endswith("_ttm") else ("MRQ" if met.endswith("_mrq") else "FQ"),
                    "value": "0.25" if met.endswith(("margin_ttm", "roe_ttm", "roa_ttm", "yoy", "ratio", "assets", "equity")) else "1000000",
                    "unit": "ratio" if met.endswith(("margin_ttm", "roe_ttm", "roa_ttm", "yoy", "ratio", "assets", "equity")) else "USD",
                    "currency": None if met.endswith(("margin_ttm", "roe_ttm", "roa_ttm", "yoy", "ratio", "assets", "equity")) else "USD",
                    "knownAt": k_at,
                    "revision": 0,
                    "scope": "standard",
                }
                for p_end, k_at in periods
                for met in STANDARD_STORED_METRICS
            ]
            raw_template = [
                {
                    "metric": f"raw:sec:us-gaap:LineItem{j:03d}",
                    "periodEnd": periods[-1][0],
                    "periodKind": "FY",
                    "value": str(10_000 + j),
                    "unit": "USD",
                    "currency": "USD",
                    "knownAt": periods[-1][1],
                    "revision": 0,
                    "scope": "raw",
                }
                for j in range(200)
            ]

            for iid in ids:
                key = doc_key(iid, "sec")
                fin_store.write(
                    key,
                    {
                        "source": "sec",
                        "canonicalVersion": CANONICAL_VERSION,
                        "pointInTime": True,
                        "statutoryLag": False,
                        "filingDateMode": "strict",
                        "reportingCadence": "quarterly",
                        "fetchedAt": int(periods[-1][1]),
                        "revision": 1,
                        "rawRowCount": len(raw_template),
                        "rows": std_template,
                    },
                )
                raw_store.write(
                    key,
                    {
                        "source": "sec",
                        "fetchedAt": int(periods[-1][1]),
                        "revision": 1,
                        "rows": raw_template,
                    },
                )

            assert len(fin_store._documents) <= BULK_DOC_MAX_CACHED
            assert len(raw_store._documents) == 0

            # Trigger one-time lazy pyarrow/merged_store module import before tracemalloc
            # so tracemalloc measures pure rebuild memory rather than importlib bytecode loading.
            merged = market.merged
            merged._write_financials()
            fin_store.clear_cache()
            raw_store.clear_cache()
            gc.collect()

            tracemalloc.start()
            try:
                base_cur, _ = tracemalloc.get_traced_memory()
                merged._write_financials()
                gc.collect()
                after_cur, peak_bytes = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()

            peak_mb = peak_bytes / (1024 * 1024)
            retained_mb = max(0, after_cur - base_cur) / (1024 * 1024)

            assert len(fin_store._documents) == 0
            assert len(raw_store._documents) == 0
            tbl = merged.read_financials()
            assert tbl.num_rows == n_stocks * len(STANDARD_STORED_METRICS) * len(periods)
            assert peak_mb < 60.0, f"500-stock streaming rebuild peak too high: {peak_mb:.2f} MB"
            assert retained_mb < 5.0, f"500-stock streaming rebuild leaked resident memory: {retained_mb:.2f} MB"
        finally:
            await market.close()

    _run(scenario())


def test_sec_probe_cik_lock_tag_fixes_bank_net_debt_and_brkb_guard(tmp_path: Path):
    """Regressions for SEC EDGAR probe, concurrent _cik lock, LLY/ORCL tags, bank net_debt, and BRK.B guard."""
    from modules.market.backend.sources.base import Target
    from modules.market.backend.sources.fundamentals_common import DeferredSharesWriter

    NY_TZ = "America/New_York"

    # 1) LLY capex tag (PaymentsToAcquireOtherPropertyPlantAndEquipment) -> exact fcf_ttm
    lly_facts = {
        "facts": {
            "us-gaap": {
                "NetCashProvidedByUsedInOperatingActivities": {
                    "units": {
                        "USD": [
                            {"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-02-19", "form": "10-K", "fp": "FY", "accn": "lly24", "val": 10_000_000_000},
                        ]
                    }
                },
                "PaymentsToAcquireOtherPropertyPlantAndEquipment": {
                    "units": {
                        "USD": [
                            {"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-02-19", "form": "10-K", "fp": "FY", "accn": "lly24", "val": 4_200_000_000},
                        ]
                    }
                },
            }
        }
    }
    lly_pl = parse_company_facts(lly_facts)
    lly_std = {r["metric"]: float(r["value"]) for r in lly_pl.rows if r["scope"] == "standard"}
    assert lly_std["ocf_ttm"] == pytest.approx(10_000_000_000.0)
    assert lly_std["fcf_ttm"] == pytest.approx(5_800_000_000.0)

    # 2) ORCL Q2 debt tags (LongTermNotesAndLoans + NotesPayableCurrent) -> exact net_debt_mrq
    orcl_facts = {
        "facts": {
            "us-gaap": {
                "Assets": {"units": {"USD": [{"end": "2024-11-30", "filed": "2024-12-10", "form": "10-Q", "fp": "Q2", "accn": "orcl25q2", "val": 150_000_000_000}]}},
                "AssetsCurrent": {"units": {"USD": [{"end": "2024-11-30", "filed": "2024-12-10", "form": "10-Q", "fp": "Q2", "accn": "orcl25q2", "val": 20_000_000_000}]}},
                "LiabilitiesCurrent": {"units": {"USD": [{"end": "2024-11-30", "filed": "2024-12-10", "form": "10-Q", "fp": "Q2", "accn": "orcl25q2", "val": 25_000_000_000}]}},
                "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [{"end": "2024-11-30", "filed": "2024-12-10", "form": "10-Q", "fp": "Q2", "accn": "orcl25q2", "val": 10_000_000_000}]}},
                "NotesPayableCurrent": {"units": {"USD": [{"end": "2024-11-30", "filed": "2024-12-10", "form": "10-Q", "fp": "Q2", "accn": "orcl25q2", "val": 9_000_000_000}]}},
                "LongTermNotesAndLoans": {"units": {"USD": [{"end": "2024-11-30", "filed": "2024-12-10", "form": "10-Q", "fp": "Q2", "accn": "orcl25q2", "val": 78_000_000_000}]}},
            }
        }
    }
    orcl_pl = parse_company_facts(orcl_facts)
    orcl_std = {r["metric"]: float(r["value"]) for r in orcl_pl.rows if r["scope"] == "standard"}
    assert orcl_std["net_debt_mrq"] == pytest.approx(77_000_000_000.0)

    # 3) Bank (Deposits + unclassified BS with no AssetsCurrent/LiabilitiesCurrent) omits net_debt_mrq
    bank_facts = {
        "facts": {
            "us-gaap": {
                "Assets": {"units": {"USD": [{"end": "2024-12-31", "filed": "2025-02-14", "form": "10-K", "fp": "FY", "accn": "jpm24", "val": 4_000_000_000_000}]}},
                "Deposits": {"units": {"USD": [{"end": "2024-12-31", "filed": "2025-02-14", "form": "10-K", "fp": "FY", "accn": "jpm24", "val": 2_400_000_000_000}]}},
                "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [{"end": "2024-12-31", "filed": "2025-02-14", "form": "10-K", "fp": "FY", "accn": "jpm24", "val": 500_000_000_000}]}},
                "LongTermDebt": {"units": {"USD": [{"end": "2024-12-31", "filed": "2025-02-14", "form": "10-K", "fp": "FY", "accn": "jpm24", "val": 400_000_000_000}]}},
            }
        }
    }
    bank_pl = parse_company_facts(bank_facts)
    bank_std = {r["metric"]: float(r["value"]) for r in bank_pl.rows if r["scope"] == "standard"}
    assert bank_std["cash_mrq"] == pytest.approx(500_000_000_000.0)
    assert bank_std["total_assets_mrq"] == pytest.approx(4_000_000_000_000.0)
    assert "net_debt_mrq" not in bank_std

    # 4) BRK.B unequal-class guard vs BRK.A unaffected + probe() + _cik() lock + synthetic vi2_0000... guard
    brk_facts = {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {"shares": [{"end": "2025-02-10", "filed": "2025-02-24", "form": "10-K", "fp": "FY", "accn": "brk24", "val": 1_438_000}]}
                }
            },
            "us-gaap": {
                "Revenues": {"units": {"USD": [{"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-02-24", "form": "10-K", "fp": "FY", "accn": "brk24", "val": 371_000_000_000}]}},
                "NetIncomeLoss": {"units": {"USD": [{"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-02-24", "form": "10-K", "fp": "FY", "accn": "brk24", "val": 89_000_000_000}]}},
                "StockholdersEquity": {"units": {"USD": [{"end": "2024-12-31", "filed": "2025-02-24", "form": "10-K", "fp": "FY", "accn": "brk24", "val": 649_000_000_000}]}},
                "EarningsPerShareDiluted": {"units": {"USD/shares": [{"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-02-24", "form": "10-K", "fp": "FY", "accn": "brk24", "val": 61_800.0}]}},
                "WeightedAverageNumberOfDilutedSharesOutstanding": {"units": {"shares": [{"start": "2024-01-01", "end": "2024-12-31", "filed": "2025-02-24", "form": "10-K", "fp": "FY", "accn": "brk24", "val": 1_440_000}]}},
            },
        }
    }

    async def scenario():
        ticker_hits: list[str] = []
        facts_hits: list[str] = []

        class _SlowTickerEgress(ReplayEgress):
            async def json(self, source_id: str, url: str, **options):
                if "company_tickers.json" in url:
                    ticker_hits.append(url)
                    await asyncio.sleep(0.02)
                    return {
                        "0": {"ticker": "AAPL", "cik_str": 320193},
                        "1": {"ticker": "MSFT", "cik_str": 789019},
                        "2": {"ticker": "BRK-B", "cik_str": 1067983},
                        "3": {"ticker": "BRK-A", "cik_str": 1067983},
                    }
                if "companyfacts/CIK" in url:
                    facts_hits.append(url)
                    return brk_facts
                return await super().json(source_id, url, **options)

        egress = _SlowTickerEgress()
        market = Market(None, tmp_path / "m_sec_probe", egress=egress)
        await market.start(load_catalogs=False)
        try:
            await market.admin.configure("sec", {"contactEmail": "qa@example.com"}, allow_secrets=False)
            sec_src = market.registry.entry("sec").source

            # Concurrent _cik() lock fetches company_tickers.json only once
            headers = sec_src._agent("sec")
            ciks = await asyncio.gather(
                sec_src._cik("sec", "AAPL", headers),
                sec_src._cik("sec", "MSFT", headers),
            )
            assert ciks == [320193, 789019]
            assert len(ticker_hits) == 1

            # admin.test("sec") uses lightweight probe() -> hits live company_tickers.json even when _ciks
            # is already warm in memory, with ZERO companyfacts hits and ZERO synthetic shares on disk!
            assert sec_src._ciks is not None
            ticker_hits.clear()
            res = await market.admin.test("sec")
            assert res["unreachable"] is None
            assert res["failed"] == []
            assert res["passed"] >= 2
            assert len(ticker_hits) == 1
            assert len(facts_hits) == 0
            assert market.research.documents["shares"].ids() == []

            # DeferredSharesWriter refuses synthetic vi2_0000... IDs directly
            writer = DeferredSharesWriter(market, "sec")
            await writer.commit(
                "vi2_" + "0" * 32,
                [{"date": str(local_day_start_ns(date(2024, 12, 31), NY_TZ)), "shares": "100", "kind": "outstanding", "knownAt": str(local_day_end_ns(date(2025, 2, 1), NY_TZ))}],
            )
            assert market.research.documents["shares"].ids() == []

            # BRK.B omits shares & EPS while keeping company-level metrics; BRK.A unaffected
            brkb_id = _register_equity(market, "US", "BRK.B", "Berkshire Hathaway B", "USD", "XNYS")
            brka_id = _register_equity(market, "US", "BRK.A", "Berkshire Hathaway A", "USD", "XNYS")
            brkb_rec = market.identity.record(brkb_id)
            brka_rec = market.identity.record(brka_id)
            assert brkb_rec is not None and brka_rec is not None

            brkb_fin = await sec_src.research("sec", Target(brkb_rec, []), "financials")
            brkb_sh = await sec_src.research("sec", Target(brkb_rec, []), "shares")
            assert brkb_fin.meta["shareClassGuard"] is True
            assert brkb_sh.meta["shareClassGuard"] is True
            assert brkb_sh.rows == []
            assert market.research.stored(brkb_id, "shares", source="sec") is None
            brkb_std = {r["metric"]: float(r["value"]) for r in brkb_fin.rows if r["scope"] == "standard"}
            assert "eps_ttm" not in brkb_std and "eps_yoy" not in brkb_std
            assert brkb_std["revenue_ttm"] == pytest.approx(371_000_000_000.0)
            assert brkb_std["net_income_ttm"] == pytest.approx(89_000_000_000.0)
            assert brkb_std["book_value_mrq"] == pytest.approx(649_000_000_000.0)
            assert brkb_std["roe_ttm"] == pytest.approx(89_000_000_000.0 / 649_000_000_000.0)

            brka_fin = await sec_src.research("sec", Target(brka_rec, []), "financials")
            brka_sh = await sec_src.research("sec", Target(brka_rec, []), "shares")
            assert brka_fin.meta["shareClassGuard"] is False
            assert len(brka_sh.rows) == 1 and brka_sh.rows[0]["shares"] == "1438000"
            brka_std = {r["metric"]: float(r["value"]) for r in brka_fin.rows if r["scope"] == "standard"}
            assert brka_std["eps_ttm"] == pytest.approx(89_000_000_000.0 / 1_440_000.0)
        finally:
            await market.close()

    _run(scenario())


def test_eastmoney_org_type_routing_self_heal_and_financial_net_debt_omission(tmp_path: Path):
    """EastmoneySource authoritative ORG_TYPE routing self-heals wrong cached 'G' -> 'I' and omits net_debt_mrq."""
    assert prefix_from_org_type([{"ORG_TYPE": "保险"}]) == "I"
    assert prefix_from_org_type([{"ORG_TYPE": "银行"}]) == "B"
    assert prefix_from_org_type([{"ORG_TYPE": "证券"}]) == "S"
    assert prefix_from_org_type([{"ORG_TYPE": "通用"}]) == "G"
    assert prefix_from_org_type([{"ORG_TYPE": ""}]) is None

    async def scenario():
        egress = ReplayEgress()
        seen_reports: list[str] = []

        def _dc(_url, params):
            rep = params.get("reportName", "")
            seen_reports.append(rep)
            # Eastmoney's GINCOME table returns an insurance stock with ORG_TYPE="保险" -> MUST re-route to I!
            if rep == "RPT_F10_FINANCE_GINCOME":
                return {"result": {"pages": 1, "data": [
                    {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-20", "ORG_TYPE": "保险", "OPERATE_INCOME": 99_999},
                ]}}
            if rep == "RPT_F10_FINANCE_IINCOME":
                return {"result": {"pages": 1, "data": [
                    {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-20", "ORG_TYPE": "保险", "OPERATE_INCOME": 950_000, "OPERATE_PROFIT": 150_000, "PARENT_NETPROFIT": 126_000, "BASIC_EPS": 7.16},
                ]}}
            if rep == "RPT_F10_FINANCE_IBALANCE":
                return {"result": {"pages": 1, "data": [
                    {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-20", "ORG_TYPE": "保险", "TOTAL_ASSETS": 12_000_000, "TOTAL_LIABILITIES": 10_500_000, "TOTAL_PARENT_EQUITY": 930_000, "MONETARYFUNDS": 400_000, "BOND_PAYABLE": 200_000, "SHARE_CAPITAL": 18_210},
                ]}}
            if rep == "RPT_F10_FINANCE_ICASHFLOW":
                return {"result": {"pages": 1, "data": [
                    {"REPORT_DATE": "2024-12-31", "NOTICE_DATE": "2025-03-20", "ORG_TYPE": "保险", "NETCASH_OPERATE": 320_000, "CONSTRUCT_LONG_ASSET": 10_000},
                ]}}
            return {"result": {"pages": 1, "data": []}}

        egress.add("datacenter-web.eastmoney.com", _dc)
        market = Market(None, tmp_path / "m_em_org", egress=egress)
        await market.start(load_catalogs=False)
        try:
            em_src = market.registry.entry("eastmoney").source
            em_src.datacenter_interval_seconds = 0.0
            pa_id = _register_equity(market, "CN", "601318.SH", "Ping An", "CNY", "XSHG", listed_from="2007-03-01")
            rec = market.identity.record(pa_id)
            assert rec is not None

            # Seed wrongly cached f10IndustryTable="G" -> refresh must self-heal to "I" via ORG_TYPE="保险"!
            market.research.write_financials(
                pa_id,
                {
                    "source": "eastmoney",
                    "f10IndustryTable": "G",
                    "pointInTime": False,
                    "statutoryLag": True,
                    "filingDateMode": "statutory_lag",
                    "rows": [],
                },
                source="eastmoney",
            )
            doc = await market.research.ensure(rec, "financials", refresh=True, pit_mode="statutory_lag", source="eastmoney")
            assert doc is not None
            assert doc["f10IndustryTable"] == "I"
            assert seen_reports == [
                "RPT_F10_FINANCE_GINCOME",
                "RPT_F10_FINANCE_IINCOME",
                "RPT_F10_FINANCE_IBALANCE",
                "RPT_F10_FINANCE_ICASHFLOW",
            ]
            std_map = {r["metric"]: float(r["value"]) for r in doc["rows"] if r.get("scope", "standard") == "standard"}
            assert std_map["revenue_ttm"] == pytest.approx(950_000.0)
            assert std_map["cash_mrq"] == pytest.approx(400_000.0)
            assert "net_debt_mrq" not in std_map
        finally:
            await market.close()

    _run(scenario())


def test_estimate_fetch_uncached_index_completes_offline_with_realistic_eta(tmp_path: Path, monkeypatch):
    """market.estimate_fetch on uncached 000300.SH never fetches members online and returns realistic ETA/items."""
    async def scenario():
        egress = ReplayEgress()
        market = Market(None, tmp_path / "m_est_idx", egress=egress)
        await market.start(load_catalogs=False)
        try:
            idx_id = market.identity.upsert_listings(
                "CN",
                [{
                    "code": "000300.SH",
                    "name": "CSI 300",
                    "assetClass": "index",
                    "currency": "CNY",
                    "calendarId": "XSHG",
                    "adjustmentEligible": False,
                }],
                source="test",
            )[0]
            assert market.research.stored(idx_id, "members") is None

            upstream_calls: list[str] = []
            bs_src = market.registry.entry("baostock").source

            async def _fail_if_called(*args, **kwargs):
                upstream_calls.append(f"called:{args}")
                raise AssertionError("estimate_fetch must never fetch index members online")

            monkeypatch.setattr(bs_src, "research_part", _fail_if_called)
            monkeypatch.setattr(bs_src, "research", _fail_if_called)

            est = await market.public.estimate_fetch(
                {
                    "index": {"symbol": "CN:000300.SH"},
                    "data": [{"kind": "financials"}, {"kind": "shares"}],
                    "start": "2024-01-01",
                    "end": "2024-12-31",
                    "pitMode": "strict",
                    "includeCost": False,
                },
                SimpleNamespace(workspace_id="ws-est"),
            )
            assert upstream_calls == []
            assert market.research.stored(idx_id, "members") is None
            assert est["items"] == 600  # 300 approx CSI 300 constituents * 2 kinds
            assert est["estimatedSeconds"] > 60.0
            assert est["estimatedBytes"] > 0

            # 2) Partially cached index (50 stored codes + missing member parts): still estimates remaining ~250 members!
            partial_codes = []
            for i in range(50):
                code = f"{600001 + i:06d}.SH"
                _register_equity(market, "CN", code, f"Partial {i}", "CNY", "XSHG", listed_from="2020-01-01")
                partial_codes.append({
                    "code": code,
                    "from": str(local_day_start_ns(date(2024, 1, 2), "Asia/Shanghai")),
                    "until": None,
                })
            market.research.documents["members"].write(
                idx_id,
                {"source": "baostock", "fetchedAt": now_ns(), "parts": ["2024-01-01"], "rows": partial_codes, "revision": 1},
            )
            est_partial = await market.public.estimate_fetch(
                {
                    "index": {"symbol": "CN:000300.SH"},
                    "data": [{"kind": "financials"}, {"kind": "shares"}],
                    "start": "2024-01-01",
                    "end": "2024-12-31",
                    "pitMode": "strict",
                    "includeCost": False,
                },
                SimpleNamespace(workspace_id="ws-est"),
            )
            assert upstream_calls == []
            assert est_partial["items"] == 600  # 50 local + 250 missing = 300 * 2 kinds
            assert est_partial["estimatedSeconds"] > 60.0

            # 3) Unsupported CN index (000001.SH): does NOT crash estimate_fetch, records members failure cleanly!
            market.identity.upsert_listings(
                "CN",
                [{
                    "code": "000001.SH",
                    "name": "SSE Composite",
                    "assetClass": "index",
                    "currency": "CNY",
                    "calendarId": "XSHG",
                    "adjustmentEligible": False,
                }],
                source="test",
            )
            est_unsup = await market.public.estimate_fetch(
                {
                    "index": {"symbol": "CN:000001.SH"},
                    "data": [{"kind": "financials"}],
                    "start": "2024-01-01",
                    "end": "2024-12-31",
                    "pitMode": "strict",
                    "includeCost": False,
                },
                SimpleNamespace(workspace_id="ws-est"),
            )
            assert est_unsup["items"] == 0
            assert any(f.get("kind") == "members" for f in est_unsup["failures"])

            # 4) Usage-billed source on uncached ^GSPC scales estimatedCostUsd by missing_members (500x) in 1 API call!
            market.identity.upsert_listings(
                "US",
                [{
                    "code": "^GSPC",
                    "name": "S&P 500",
                    "assetClass": "index",
                    "currency": "USD",
                    "calendarId": "XNYS",
                    "adjustmentEligible": False,
                }],
                source="test",
            )
            await market.admin.configure("databento", {"apiKey": "db-test-key"}, allow_secrets=True)
            db_entry = market.registry.entry("databento")
            db_entry.coverage = await db_entry.source.describe("databento")
            cost_calls: list[list[str]] = []

            async def _fake_cost(_sid, syms, _tf, _lo, _hi, **_kw):
                cost_calls.append(list(syms))
                return 0.02 * len(syms)

            monkeypatch.setattr(db_entry.source, "estimate_cost", _fake_cost)
            est_paid = await market.public.estimate_fetch(
                {
                    "index": {"symbol": "US:^GSPC"},
                    "data": [{"kind": "bars", "timeframe": "1d"}],
                    "start": "2024-01-01",
                    "end": "2024-06-30",
                    "source": "databento",
                    "includeCost": True,
                },
                SimpleNamespace(workspace_id="ws-est"),
            )
            assert est_paid["paidRequired"] is True
            assert est_paid["items"] == 500
            assert len(cost_calls) == 1
            assert est_paid["estimatedCostUsd"] == pytest.approx(10.0)
        finally:
            await market.close()

    _run(scenario())
