"""SEC EDGAR v2 company facts: canonical 29-metric standardization + deduplicated raw XBRL facts.

The SEC asks every automated client to name a contact e-mail in its User-Agent; the user enters it
in this source's settings (``contactEmail``). Without it the source answers ``unsupported`` before
any request.

Key guarantees:
- Retains ``start``, ``end``, ``accn``, ``form``, and ALL duration lengths (``FQ``, ``H1``, ``9M``,
  ``FY``) plus non-comparative balance-sheet instants (``MRQ``).
- Locks onto a single functional reporting currency (by ``Assets`` frequency, normalizing ``RMB`` ->
  ``CNY``) so dual-currency 20-F filers (``BABA``, ``TSM``) never mix currencies.
- Cross-period ``us-gaap`` / ``ifrs-full`` priority tag tracking seamlessly bridges tag migrations.
- Comparative-period deduplication preserves earliest ``knownAt`` for unchanged re-reports and
  creates ``revision + 1`` ONLY on material restatements (``10-K/A``, ``10-Q/A``).
- Exact date-chaining Q4/Q2/Q3/TTM engine supports standard calendar quarters AND 52/53-week retail
  calendars (``COST`` ``[83, 167, 251, 363, 370]`` days) AND pure-annual 20-F filers.
- Derives missing ``total_liabilities_mrq = Assets - Equity``, ``gross_profit_ttm = Rev - COGS``,
  ``fcf_ttm = ocf - abs(capex)``, ``ebitda_ttm = opinc + D&A`` (leaving bank/financial N/As as NaN).
- Detects pure-annual 20-F ADR filers and flags ``reportingCadence="annual"`` + ``adrGuard=True``.
- Emits both ``scope="standard"`` (29 canonical metrics) and deduplicated numeric
  ``raw:sec:<taxonomy>:<concept>`` (``scope="raw"``) rows.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter, defaultdict
from datetime import date
from typing import Any

from talyx_sdk.i18n import mark, t

from ..common import MarketError
from ..financials_norm import (
    FQ_MAX_DAYS,
    FQ_MIN_DAYS,
    FY_MAX_DAYS,
    FY_MIN_DAYS,
    DerivedPoint,
    FactObservation,
    MissingKnownAtTracker,
    ResearchPayload,
    classify_duration,
    combine_same_period,
    compute_yoy_series,
    dedupe_comparative_facts,
    derive_duration_series,
    derive_instant_series,
    format_metric_value,
    local_day_end_ns,
    local_day_start_ns,
    normalize_currency,
    normalize_known_at_ns,
    overlay_fallback,
    parse_date,
    values_close,
)
from .base import Source, Target, coverage, row
from .fundamentals_common import (
    DeferredSharesWriter,
    compute_standard_ratios,
    local_splits,
    pack_financials_payload,
    parse_float,
)

TICKERS = "https://www.sec.gov/files/company_tickers.json"
FACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
NY_TZ = "America/New_York"
ANNUAL_FORMS = frozenset({"10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A"})
QUARTER_FORMS = frozenset({"10-Q", "10-Q/A"})
ADR_FORMS = frozenset({"20-F", "20-F/A"})
FOREIGN_ANNUAL_FORMS = frozenset({"20-F", "20-F/A", "40-F", "40-F/A"})
US_DOMESTIC_FORMS = frozenset({"10-K", "10-K/A", "10-Q", "10-Q/A"})
ALLOWED_FORMS = ANNUAL_FORMS | QUARTER_FORMS

# Ordered cross-period priority lists: (taxonomy, concept)
_REVENUE_TAGS = (
    "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
    "us-gaap:Revenues",
    "us-gaap:SalesRevenueNet",
    "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
    "us-gaap:SalesRevenueGoodsNet",
    "us-gaap:RevenuesNetOfInterestExpense",
    "us-gaap:InterestAndDividendIncomeOperating",
    "ifrs-full:Revenue",
    "ifrs-full:RevenueFromContractsWithCustomers",
)
_COGS_TAGS = (
    "us-gaap:CostOfGoodsAndServicesSold",
    "us-gaap:CostOfRevenue",
    "us-gaap:CostOfGoodsSold",
    "us-gaap:CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization",
    "ifrs-full:CostOfSales",
)
_GROSS_PROFIT_TAGS = (
    "us-gaap:GrossProfit",
    "ifrs-full:GrossProfit",
)
_OPINC_TAGS = (
    "us-gaap:OperatingIncomeLoss",
    "ifrs-full:ProfitLossFromOperatingActivities",
)
_DA_TAGS = (
    "us-gaap:DepreciationDepletionAndAmortization",
    "us-gaap:DepreciationAndAmortization",
    "us-gaap:DepreciationAmortizationAndAccretionNet",
    "us-gaap:Depreciation",
    "ifrs-full:DepreciationAndAmortisationExpense",
    "ifrs-full:AdjustmentsForDepreciationAndAmortisationExpense",
)
_NET_INCOME_TAGS = (
    "us-gaap:NetIncomeLoss",
    "us-gaap:NetIncomeLossAvailableToCommonStockholdersBasic",
    "us-gaap:ProfitLoss",
    "ifrs-full:ProfitLossAttributableToOwnersOfParent",
    "ifrs-full:ProfitLoss",
)
_OCF_TAGS = (
    "us-gaap:NetCashProvidedByUsedInOperatingActivities",
    "us-gaap:NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
    "ifrs-full:CashFlowsFromUsedInOperatingActivities",
)
_CAPEX_TAGS = (
    "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
    "us-gaap:PaymentsToAcquireOtherPropertyPlantAndEquipment",
    "us-gaap:PaymentsToAcquireProductiveAssets",
    "us-gaap:PaymentsToAcquireMachineryAndEquipment",
    "ifrs-full:PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
    "ifrs-full:PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssets",
)
_RD_TAGS = (
    "us-gaap:ResearchAndDevelopmentExpense",
    "us-gaap:ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost",
    "ifrs-full:ResearchAndDevelopmentExpense",
)
_DIVIDENDS_PAID_TAGS = (
    "us-gaap:PaymentsOfDividendsCommonStock",
    "us-gaap:PaymentsOfDividends",
    "us-gaap:PaymentsOfOrdinaryDividends",
    "ifrs-full:DividendsPaidClassifiedAsFinancingActivities",
    "ifrs-full:DividendsPaid",
)
_DILUTED_SHARES_TAGS = (
    "us-gaap:WeightedAverageNumberOfDilutedSharesOutstanding",
    "us-gaap:WeightedAverageNumberOfShareOutstandingBasicAndDiluted",
    "us-gaap:WeightedAverageNumberOfSharesOutstandingBasic",
    "ifrs-full:AdjustedWeightedAverageShares",
    "ifrs-full:WeightedAverageShares",
)
_EPS_DILUTED_TAGS = (
    "us-gaap:EarningsPerShareDiluted",
    "us-gaap:EarningsPerShareBasicAndDiluted",
    "ifrs-full:DilutedEarningsLossPerShare",
)
_ASSETS_TAGS = (
    "us-gaap:Assets",
    "ifrs-full:Assets",
)
_LIABILITIES_TAGS = (
    "us-gaap:Liabilities",
    "ifrs-full:Liabilities",
)
_BOOK_VALUE_TAGS = (
    "us-gaap:StockholdersEquity",
    "ifrs-full:EquityAttributableToOwnersOfParent",
    "us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    "ifrs-full:Equity",
)
_TOTAL_EQUITY_TAGS = (
    "us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    "ifrs-full:Equity",
    "us-gaap:StockholdersEquity",
    "ifrs-full:EquityAttributableToOwnersOfParent",
)
_CASH_TAGS = (
    "us-gaap:CashAndCashEquivalentsAtCarryingValue",
    "ifrs-full:CashAndCashEquivalents",
    "us-gaap:CashCashEquivalentsAndShortTermInvestments",
    "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
)
_ST_DEBT_AGG_TAGS = (
    "us-gaap:DebtCurrent",
    "ifrs-full:CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings",
)
_ST_DEBT_PART_GROUPS = (
    ("us-gaap:ShortTermBorrowings", "us-gaap:NotesPayableCurrent", "ifrs-full:ShorttermBorrowings"),
    ("us-gaap:LongTermDebtCurrent", "ifrs-full:CurrentPortionOfLongtermBorrowings"),
    ("us-gaap:CommercialPaper",),
)
_ST_DEBT_NON_LTD_GROUPS = (
    ("us-gaap:ShortTermBorrowings", "us-gaap:NotesPayableCurrent", "ifrs-full:ShorttermBorrowings"),
    ("us-gaap:CommercialPaper",),
)
_LT_DEBT_NONCURRENT_TAGS = (
    "us-gaap:LongTermDebtNoncurrent",
    "us-gaap:LongTermNotesAndLoans",
    "ifrs-full:NoncurrentPortionOfNoncurrentBorrowings",
    "us-gaap:LongTermDebtAndCapitalLeaseObligations",
)
_LT_DEBT_TOTAL_TAGS = (
    "us-gaap:LongTermDebt",
    "ifrs-full:LongtermBorrowings",
)
_TOTAL_DEBT_FALLBACK_TAGS = (
    "us-gaap:DebtAndCapitalLeaseObligations",
)
_CURRENT_ASSETS_TAGS = (
    "us-gaap:AssetsCurrent",
    "ifrs-full:CurrentAssets",
)
_CURRENT_LIABILITIES_TAGS = (
    "us-gaap:LiabilitiesCurrent",
    "ifrs-full:CurrentLiabilities",
)
_COVER_SHARES_TAG = "dei:EntityCommonStockSharesOutstanding"
_BS_SHARES_TAGS = (
    "us-gaap:CommonStockSharesOutstanding",
)
_WEIGHTED_AVG_SHARES_TAGS = (
    "us-gaap:WeightedAverageNumberOfSharesOutstandingBasic",
    "us-gaap:WeightedAverageNumberOfShareOutstandingBasicAndDiluted",
    "us-gaap:WeightedAverageNumberOfDilutedSharesOutstanding",
    "ifrs-full:WeightedAverageShares",
    "ifrs-full:AdjustedWeightedAverageShares",
)
_FILING_END_CORE_TAGS = (
    frozenset(_ASSETS_TAGS)
    | frozenset(_LIABILITIES_TAGS)
    | frozenset(_BOOK_VALUE_TAGS)
    | frozenset(_REVENUE_TAGS)
    | frozenset(_NET_INCOME_TAGS)
    | frozenset(_CASH_TAGS)
)
# Unclassified-balance-sheet financial institutions (banks, insurers, broker-dealers):
# operating deposits, policyholder reserves, and brokerage payables make corporate net_debt meaningless.
_FINANCIAL_INSTITUTION_TAGS = frozenset({
    "us-gaap:Deposits",
    "us-gaap:DepositsDomestic",
    "us-gaap:InterestBearingDepositLiabilities",
    "us-gaap:NoninterestBearingDepositLiabilities",
    "us-gaap:InterestBearingDepositLiabilitiesDomestic",
    "us-gaap:PolicyholderBenefitsAndClaimsIncurredNet",
    "us-gaap:LiabilityForClaimsAndClaimsAdjustmentExpense",
    "us-gaap:LiabilityForFuturePolicyBenefits",
    "us-gaap:PremiumsEarnedNet",
    "us-gaap:PayablesToCustomers",
    "us-gaap:PayablesToBrokerDealersAndClearingOrganizations",
})
# Subordinate share classes whose economic rights per share differ drastically from the primary
# class reported in non-dimensional SEC companyfacts (e.g. BRK.B is 1/1500 of Class A reported by CIK 0001067983).
_UNEQUAL_CLASS_SHARE_MISMATCH_TICKERS = frozenset({"BRK.B", "BRK-B"})


class SecFilings(Source):
    id = "sec"
    research_seconds_per_instrument: dict[str, float] = {"financials": 0.5, "shares": 0.5}
    research_pit_flags: dict[str, tuple[bool, bool]] = {"financials": (True, False), "shares": (True, False)}
    descriptor = {
        "name": "SEC EDGAR company facts",
        "sourceIds": ["sec"],
        "kinds": ["financials", "shares"],
        "assetClasses": ["equity"],
        "credentials": "none",
        "paid": False,
        "supports": ["research"],
        "settings": [
            {
                "name": "contactEmail",
                "label": mark("Contact e-mail (sent to the SEC with each request)"),
                "type": "string",
                "secret": False,
                "required": True,
            }
        ],
    }

    def __init__(self, market):
        super().__init__(market)
        self._ciks: tuple[float, dict[str, int]] | None = None
        self._ciks_lock = asyncio.Lock()
        self._shares_writer = DeferredSharesWriter(market, "sec")

    async def describe(self, source_id: str) -> dict:
        us_eq = {"markets": ["US"], "assetClasses": ["equity"]}
        fin_pit, fin_stat = self.research_pit_flags["financials"]
        sh_pit, sh_stat = self.research_pit_flags["shares"]
        return coverage(
            [
                row(us_eq, "financials", point_in_time=fin_pit, statutory_lag=fin_stat, completeness="full"),
                row(us_eq, "shares", point_in_time=sh_pit, statutory_lag=sh_stat, completeness="full"),
            ],
            concurrency=4,
            rpm=600,
        )

    def _agent(self, source_id: str) -> dict:
        email = (self.settings.get("contactEmail") or "").strip()
        if "@" not in email:
            raise MarketError(
                "unsupported",
                t("SEC filings need a contact e-mail in the SEC source's settings"),
                source_id=source_id,
            )
        return {"User-Agent": f"TALYX research {email}", "Accept-Encoding": "gzip, deflate"}

    async def _cik(self, source_id: str, code: str, headers: dict, *, refresh: bool = False) -> int | None:
        if refresh or self._ciks is None or time.monotonic() - self._ciks[0] > 86400:
            async with self._ciks_lock:
                if refresh or self._ciks is None or time.monotonic() - self._ciks[0] > 86400:
                    data = await self.egress.json(self.id, TICKERS, headers=headers, timeout=60)
                    table = {str(item["ticker"]).upper(): int(item["cik_str"]) for item in data.values()}
                    self._ciks = (time.monotonic(), table)
        table = self._ciks[1]
        return table.get(code.upper()) or table.get(code.upper().replace(".", "-"))

    async def probe(self, source_id: str) -> dict[str, Any]:
        """Lightweight read-only reachability and User-Agent verification without disk writes."""
        headers = self._agent(source_id)
        cik = await self._cik(source_id, "AAPL", headers, refresh=True)
        if cik is None:
            raise MarketError(
                "source_unavailable",
                t("SEC EDGAR ticker index returned no matching filer"),
                source_id=source_id,
            )
        return {"symbol": "AAPL", "cik": cik}

    async def research(self, source_id: str, target: Target, kind: str) -> ResearchPayload:
        if kind not in ("financials", "shares"):
            raise MarketError(
                "unsupported",
                t(
                    "{Source} doesn't provide {kind}",
                    Source=self.descriptor["name"],
                    kind=t(kind.replace("_", " ")),
                ),
                source_id=source_id,
            )
        headers = self._agent(source_id)
        code_upper = target.code_at().upper()
        cik = await self._cik(source_id, code_upper, headers)
        if cik is None:
            raise MarketError(
                "no_data",
                t("The SEC has no filer for {code_at}", code_at=target.code_at()),
                source_id=source_id,
            )
        data = await self.egress.json(self.id, FACTS.format(cik=cik), headers=headers, timeout=60)
        share_class_guard = code_upper in _UNEQUAL_CLASS_SHARE_MISMATCH_TICKERS
        if kind == "shares":
            return parse_company_shares(data, share_class_guard=share_class_guard)
        instrument_id = target.instrument["instrumentId"]
        splits = local_splits(self.market, instrument_id, NY_TZ)
        fin_payload = parse_company_facts(data, splits=splits, share_class_guard=share_class_guard)
        sh_payload = parse_company_shares(data, share_class_guard=share_class_guard)
        if sh_payload.rows:
            await self._shares_writer.commit(instrument_id, sh_payload.rows, meta=sh_payload.meta)
        return fin_payload


# ── Pure SEC EDGAR v2 Parser & Canonicalizer ─────────────────────────────────


def _known_at(accepted: str | None, filed: str | None) -> int | None:
    if accepted:
        parsed = normalize_known_at_ns(accepted, NY_TZ)
        if parsed is not None:
            return parsed
    if filed:
        filed_day = parse_date(filed)
        if filed_day is not None:
            return local_day_end_ns(filed_day, NY_TZ)
    return None


def _collect_filing_ends(facts_root: dict[str, Any]) -> dict[str, date]:
    """Map each 10-Q/10-Q/A accession number to its financial statement period ``end`` date.

    Strictly excludes the ``dei`` taxonomy (whose cover-page ``EntityCommonStockSharesOutstanding``
    date is typically 15–45 days AFTER quarter end and would otherwise wipe out Q1/Q2/Q3 balance
    sheet instants) and prefers duration / core financial statement concepts over footnote dates.
    """
    core_end: dict[str, date] = {}
    fallback_end: dict[str, date] = {}
    for taxonomy, concepts in facts_root.items():
        if taxonomy == "dei" or not isinstance(concepts, dict):
            continue
        for concept, body in concepts.items():
            if not isinstance(body, dict):
                continue
            full_concept = f"{taxonomy}:{concept}"
            is_core_concept = full_concept in _FILING_END_CORE_TAGS
            for entries in (body.get("units") or {}).values():
                if not isinstance(entries, list):
                    continue
                for fact in entries:
                    if not isinstance(fact, dict):
                        continue
                    accn = fact.get("accn")
                    form = fact.get("form") or ""
                    if not accn or form not in QUARTER_FORMS:
                        continue
                    end_day = parse_date(fact.get("end"))
                    if end_day is None:
                        continue
                    prev_fb = fallback_end.get(accn)
                    if prev_fb is None or end_day > prev_fb:
                        fallback_end[accn] = end_day
                    if is_core_concept or fact.get("start") is not None:
                        prev_core = core_end.get(accn)
                        if prev_core is None or end_day > prev_core:
                            core_end[accn] = end_day
    return {accn: core_end.get(accn) or fallback_end[accn] for accn in set(core_end) | set(fallback_end)}


def _is_comparative_10q_instant(
    fact: dict[str, Any],
    end_day: date,
    filing_end: dict[str, date],
) -> bool:
    """True when an instantaneous fact inside a 10-Q/10-Q/A is a comparative prior-FY balance sheet row."""
    form = fact.get("form") or ""
    if form not in QUARTER_FORMS:
        return False
    accn = fact.get("accn")
    if accn and accn in filing_end:
        return (filing_end[accn] - end_day).days > 15
    if form == "10-Q":
        filed_day = parse_date(fact.get("filed"))
        if filed_day is not None and (filed_day - end_day).days > 120:
            return True
    return False


def _detect_functional_currency(observations: list[FactObservation]) -> str | None:
    """Lock a single functional reporting currency (preferring ``Assets`` frequency, then overall frequency, then USD)."""
    asset_counts: Counter[str] = Counter()
    all_counts: Counter[str] = Counter()
    for obs in observations:
        if obs.currency is None or "/" in obs.unit:
            continue
        all_counts[obs.currency] += 1
        if obs.concept in _ASSETS_TAGS:
            asset_counts[obs.currency] += 1
    counts = asset_counts if asset_counts else all_counts
    if not counts:
        return None
    return min(counts, key=lambda ccy: (-counts[ccy], -all_counts[ccy], 0 if ccy == "USD" else 1, ccy))


def _unit_matches(obs: FactObservation, expected_unit: str) -> bool:
    if obs.unit.lower() == expected_unit.lower():
        return True
    if "/" in expected_unit and "/" in obs.unit:
        exp_num, exp_den = (part.strip() for part in expected_unit.split("/", 1))
        obs_den = obs.unit.split("/", 1)[1].strip().lower()
        return normalize_currency(obs.unit) == normalize_currency(exp_num) and obs_den == exp_den.lower()
    return False


def _merge_priority_observations(
    by_concept: dict[str, list[FactObservation]],
    tags: tuple[str, ...],
    *,
    want_duration: bool,
    func_currency: str | None = None,
    expected_unit: str | None = None,
) -> list[FactObservation]:
    """Merge cross-period XBRL tags by priority per ``(start, end)`` without mixing currencies."""
    # Group candidate observations by (start, end) along with tag priority index.
    by_span: dict[tuple[date | None, date], list[tuple[int, FactObservation]]] = {}
    for prio, tag in enumerate(tags):
        for obs in by_concept.get(tag, ()):
            if want_duration and obs.start is None:
                continue
            if not want_duration and obs.start is not None:
                continue
            if expected_unit is not None:
                if not _unit_matches(obs, expected_unit):
                    continue
            elif func_currency is not None:
                if obs.currency != func_currency:
                    continue
            by_span.setdefault((obs.start, obs.end), []).append((prio, obs))

    merged: list[FactObservation] = []
    for (s, e) in sorted(by_span, key=lambda k: (k[1], k[0] or date.min)):
        entries = by_span[(s, e)]
        timestamps = sorted({obs.known_at for _p, obs in entries})
        kept: list[FactObservation] = []
        for ts in timestamps:
            eligible = [(p, obs) for p, obs in entries if obs.known_at <= ts]
            if not eligible:
                continue
            best_prio = min(p for p, _o in eligible)
            # Latest observation from the highest-priority tag known at <= ts.
            chosen = max(
                (obs for p, obs in eligible if p == best_prio),
                key=lambda o: (o.known_at, o.revision),
            )
            if not kept:
                kept.append(
                    FactObservation(
                        concept=tags[0],
                        start=s,
                        end=e,
                        value=chosen.value,
                        unit=chosen.unit,
                        currency=chosen.currency,
                        known_at=ts,
                        form=chosen.form,
                        fp=chosen.fp,
                        accn=chosen.accn,
                        revision=0,
                    )
                )
            elif not values_close(chosen.value, kept[-1].value):
                kept.append(
                    FactObservation(
                        concept=tags[0],
                        start=s,
                        end=e,
                        value=chosen.value,
                        unit=chosen.unit,
                        currency=chosen.currency,
                        known_at=ts,
                        form=chosen.form,
                        fp=chosen.fp,
                        accn=chosen.accn,
                        revision=kept[-1].revision + 1,
                    )
                )
        merged.extend(kept)
    return merged


def _select_period_shares(
    diluted_obs: list[FactObservation],
    *,
    is_annual_only: bool,
) -> tuple[list[DerivedPoint], list[DerivedPoint]]:
    """Build PIT diluted share counts keyed by ``period_end`` for ``eps_ttm`` and quarterly/annual EPS.

    Returns ``(shares_for_ttm, shares_for_period)`` where ``shares_for_ttm`` prefers single-quarter
    diluted shares at ``period_end`` (so a post-split Q4/Q3 uses post-split diluted shares) and falls
    back to FY diluted shares when FQ is absent.
    """
    fq_by_end: dict[date, list[FactObservation]] = {}
    fy_by_end: dict[date, list[FactObservation]] = {}
    for obs in diluted_obs:
        if obs.start is None or obs.value <= 0.0:
            continue
        days = (obs.end - obs.start).days
        if FQ_MIN_DAYS <= days <= FQ_MAX_DAYS:
            fq_by_end.setdefault(obs.end, []).append(obs)
        elif FY_MIN_DAYS <= days <= FY_MAX_DAYS:
            fy_by_end.setdefault(obs.end, []).append(obs)

    def _to_points(by_end: dict[date, list[FactObservation]], pkind: str) -> list[DerivedPoint]:
        out: list[DerivedPoint] = []
        for p_end in sorted(by_end):
            items = sorted(by_end[p_end], key=lambda o: (o.known_at, o.revision))
            kept: list[DerivedPoint] = []
            for obs in items:
                if not kept:
                    kept.append(DerivedPoint(p_end, pkind, obs.value, obs.known_at, None, "shares", 0))
                elif not values_close(obs.value, kept[-1].value):
                    kept.append(
                        DerivedPoint(p_end, pkind, obs.value, obs.known_at, None, "shares", kept[-1].revision + 1)
                    )
            out.extend(kept)
        return out

    fq_pts = _to_points(fq_by_end, "FQ")
    fy_pts = _to_points(fy_by_end, "FY")
    if is_annual_only:
        return fy_pts, fy_pts
    # For TTM denominator: prefer latest FQ diluted shares at period_end, fallback to FY diluted shares.
    ttm_shares = overlay_fallback(fq_pts, fy_pts)
    return ttm_shares, fq_pts


def _derive_direct_eps(
    eps_obs: list[FactObservation],
    *,
    is_annual_only: bool,
) -> tuple[list[DerivedPoint], list[DerivedPoint]]:
    """Extract direct diluted EPS observations for ``FQ`` and ``FY``."""
    fq_by_end: dict[date, list[FactObservation]] = {}
    fy_by_end: dict[date, list[FactObservation]] = {}
    for obs in eps_obs:
        if obs.start is None:
            continue
        days = (obs.end - obs.start).days
        if FQ_MIN_DAYS <= days <= FQ_MAX_DAYS:
            fq_by_end.setdefault(obs.end, []).append(obs)
        elif FY_MIN_DAYS <= days <= FY_MAX_DAYS:
            fy_by_end.setdefault(obs.end, []).append(obs)

    def _to_pts(by_end: dict[date, list[FactObservation]], pkind: str) -> list[DerivedPoint]:
        out: list[DerivedPoint] = []
        for p_end in sorted(by_end):
            items = sorted(by_end[p_end], key=lambda o: (o.known_at, o.revision))
            kept: list[DerivedPoint] = []
            for obs in items:
                if not kept:
                    kept.append(DerivedPoint(p_end, pkind, obs.value, obs.known_at, obs.currency, obs.unit, 0))
                elif not values_close(obs.value, kept[-1].value):
                    kept.append(
                        DerivedPoint(
                            p_end, pkind, obs.value, obs.known_at, obs.currency, obs.unit, kept[-1].revision + 1
                        )
                    )
            out.extend(kept)
        return out

    fq_pts = [] if is_annual_only else _to_pts(fq_by_end, "FQ")
    fy_pts = _to_pts(fy_by_end, "FY")
    return fq_pts, fy_pts


def _sum_instant_components(
    series_list: list[list[DerivedPoint]],
    *,
    currency: str | None,
    required_indices: tuple[int, ...] = (),
) -> list[DerivedPoint]:
    """PIT sum of non-overlapping balance-sheet debt components.

    When ``required_indices`` is set, emits at ``(period_end, ts)`` ONLY if every required series
    has a known observation at ``<= ts`` (preventing partial sums from shadowing fallback series).
    """
    by_end: dict[date, list[list[DerivedPoint]]] = {}
    for s_idx, series in enumerate(series_list):
        for pt in series:
            slot = by_end.setdefault(pt.period_end, [[] for _ in range(len(series_list))])
            slot[s_idx].append(pt)
    out: list[DerivedPoint] = []
    for p_end in sorted(by_end):
        comp_hists = by_end[p_end]
        for h in comp_hists:
            h.sort(key=lambda p: (p.known_at, p.revision))
        timestamps = sorted({p.known_at for h in comp_hists for p in h})
        kept: list[DerivedPoint] = []
        for ts in timestamps:
            total = 0.0
            found_any = False
            missing_required = False
            unit = currency or "USD"
            for idx, h in enumerate(comp_hists):
                latest = None
                for p in h:
                    if p.known_at <= ts:
                        latest = p
                    else:
                        break
                if latest is not None:
                    total += latest.value
                    found_any = True
                    unit = latest.unit
                elif idx in required_indices:
                    missing_required = True
                    break
            if missing_required or not found_any:
                continue
            if not kept:
                kept.append(DerivedPoint(p_end, "MRQ", total, ts, currency, unit, 0))
            elif not values_close(total, kept[-1].value):
                kept.append(DerivedPoint(p_end, "MRQ", total, ts, currency, unit, kept[-1].revision + 1))
        out.extend(kept)
    return out


def _raw_period_kind(obs: FactObservation) -> str | None:
    if obs.start is None:
        return "MRQ"
    dur = classify_duration(obs.start, obs.end)
    if dur in ("H1", "9M"):
        return "YTD"
    return dur


def parse_company_facts(
    data: dict[str, Any],
    *,
    splits: list[tuple[date, float, int]] | None = None,
    share_class_guard: bool = False,
) -> ResearchPayload:
    """Parse SEC EDGAR ``companyfacts`` JSON into canonical 29-metric standard rows + raw rows + metadata."""
    facts_root = data.get("facts") or {}
    filing_end = _collect_filing_ends(facts_root)
    missing_known = MissingKnownAtTracker()

    raw_observations: list[FactObservation] = []
    forms_seen: set[str] = set()
    primary_flow_tags = frozenset(_REVENUE_TAGS) | frozenset(_NET_INCOME_TAGS)
    has_primary_quarterly_span = False

    for taxonomy, concepts in facts_root.items():
        if not isinstance(concepts, dict):
            continue
        for concept, body in concepts.items():
            if not isinstance(body, dict):
                continue
            full_concept = f"{taxonomy}:{concept}"
            for unit, entries in (body.get("units") or {}).items():
                if not isinstance(entries, list):
                    continue
                ccy = normalize_currency(unit)
                for fact in entries:
                    if not isinstance(fact, dict):
                        continue
                    form = str(fact.get("form") or "").strip()
                    if form not in ALLOWED_FORMS:
                        continue
                    val = parse_float(fact.get("val"))
                    if val is None:
                        continue
                    end_day = parse_date(fact.get("end"))
                    if end_day is None:
                        continue
                    start_day = parse_date(fact.get("start"))
                    if start_day is None and taxonomy != "dei" and _is_comparative_10q_instant(fact, end_day, filing_end):
                        continue
                    known = _known_at(fact.get("acceptanceDateTime"), fact.get("filed"))
                    if known is None:
                        missing_known.record(f"{full_concept}@{end_day.isoformat()}({form})")
                        continue
                    if start_day is not None:
                        span_kind = classify_duration(start_day, end_day)
                        if span_kind is None:
                            continue
                        if span_kind == "FQ" and full_concept in primary_flow_tags:
                            has_primary_quarterly_span = True
                    forms_seen.add(form)
                    raw_observations.append(
                        FactObservation(
                            concept=full_concept,
                            start=start_day,
                            end=end_day,
                            value=val,
                            unit=str(unit),
                            currency=ccy,
                            known_at=known,
                            form=form,
                            fp=str(fact.get("fp") or ""),
                            accn=str(fact.get("accn") or ""),
                        )
                    )

    deduped_all = dedupe_comparative_facts(raw_observations)
    by_concept: dict[str, list[FactObservation]] = {}
    for obs in deduped_all:
        by_concept.setdefault(obs.concept, []).append(obs)

    has_20f = bool(forms_seen & ADR_FORMS)
    has_foreign_annual = bool(forms_seen & FOREIGN_ANNUAL_FORMS)
    has_domestic = bool(forms_seen & US_DOMESTIC_FORMS)
    has_quarterly = bool(forms_seen & QUARTER_FORMS) or has_primary_quarterly_span
    is_annual_only = bool(has_foreign_annual and not has_quarterly)
    reporting_cadence = "annual" if is_annual_only else "quarterly"
    adr_guard = bool(has_20f and not has_domestic)
    func_currency = _detect_functional_currency(deduped_all)

    # ── 1. Flow metrics (duration date-chaining) ─────────────────────────────
    rev_obs = _merge_priority_observations(by_concept, _REVENUE_TAGS, want_duration=True, func_currency=func_currency)
    revenue_fq, revenue_ttm = derive_duration_series(rev_obs, include_fq=not is_annual_only, include_ttm=True)

    cogs_obs = _merge_priority_observations(by_concept, _COGS_TAGS, want_duration=True, func_currency=func_currency)
    _, cogs_ttm = derive_duration_series(cogs_obs, include_fq=False, include_ttm=True)

    gp_obs = _merge_priority_observations(by_concept, _GROSS_PROFIT_TAGS, want_duration=True, func_currency=func_currency)
    _, gp_direct_ttm = derive_duration_series(gp_obs, include_fq=False, include_ttm=True)
    gp_derived_ttm = combine_same_period(
        revenue_ttm, cogs_ttm, lambda r, c: r - c, period_kind="TTM"
    )
    gross_profit_ttm = overlay_fallback(gp_direct_ttm, gp_derived_ttm)

    opinc_obs = _merge_priority_observations(by_concept, _OPINC_TAGS, want_duration=True, func_currency=func_currency)
    _, operating_income_ttm = derive_duration_series(opinc_obs, include_fq=False, include_ttm=True)

    da_obs = _merge_priority_observations(by_concept, _DA_TAGS, want_duration=True, func_currency=func_currency)
    _, da_ttm = derive_duration_series(da_obs, include_fq=False, include_ttm=True, abs_value=True)
    ebitda_ttm = combine_same_period(
        operating_income_ttm, da_ttm, lambda op, da: op + abs(da), period_kind="TTM"
    )

    ni_obs = _merge_priority_observations(by_concept, _NET_INCOME_TAGS, want_duration=True, func_currency=func_currency)
    net_income_fq, net_income_ttm = derive_duration_series(ni_obs, include_fq=not is_annual_only, include_ttm=True)

    ocf_obs = _merge_priority_observations(by_concept, _OCF_TAGS, want_duration=True, func_currency=func_currency)
    _, ocf_ttm = derive_duration_series(ocf_obs, include_fq=False, include_ttm=True)

    capex_obs = _merge_priority_observations(by_concept, _CAPEX_TAGS, want_duration=True, func_currency=func_currency)
    _, capex_ttm = derive_duration_series(capex_obs, include_fq=False, include_ttm=True, abs_value=True)
    fcf_ttm = combine_same_period(
        ocf_ttm, capex_ttm, lambda ocf, cx: ocf - abs(cx), period_kind="TTM"
    )

    rd_obs = _merge_priority_observations(by_concept, _RD_TAGS, want_duration=True, func_currency=func_currency)
    _, rd_expense_ttm = derive_duration_series(rd_obs, include_fq=False, include_ttm=True, abs_value=True)

    div_obs = _merge_priority_observations(by_concept, _DIVIDENDS_PAID_TAGS, want_duration=True, func_currency=func_currency)
    _, dividends_paid_ttm = derive_duration_series(div_obs, include_fq=False, include_ttm=True, abs_value=True)

    # ── 2. Split-safe EPS & YoY growth ───────────────────────────────────────
    sh_obs = _merge_priority_observations(
        by_concept, _DILUTED_SHARES_TAGS, want_duration=True, expected_unit="shares"
    )
    shares_for_ttm, shares_for_period = _select_period_shares(sh_obs, is_annual_only=is_annual_only)

    eps_unit = f"{func_currency}/shares" if func_currency else "USD/shares"
    eps_obs = _merge_priority_observations(
        by_concept, _EPS_DILUTED_TAGS, want_duration=True, expected_unit=eps_unit
    )
    direct_eps_fq, direct_eps_fy = _derive_direct_eps(eps_obs, is_annual_only=is_annual_only)

    derived_eps_ttm = combine_same_period(
        net_income_ttm,
        shares_for_ttm,
        lambda ni, sh: (ni / sh) if sh > 0.0 else None,
        period_kind="TTM",
        unit_override=eps_unit,
        require_same_currency=False,
    )
    direct_eps_fy_as_ttm = [
        DerivedPoint(p.period_end, "TTM", p.value, p.known_at, p.currency, eps_unit, p.revision)
        for p in direct_eps_fy
    ]
    eps_ttm = overlay_fallback(derived_eps_ttm, direct_eps_fy_as_ttm)

    yoy_kind = "FY" if is_annual_only else "FQ"
    revenue_yoy = compute_yoy_series(
        revenue_ttm if is_annual_only else revenue_fq,
        period_kind=yoy_kind,
        require_positive_prior=True,
    )
    net_income_yoy = compute_yoy_series(
        net_income_ttm if is_annual_only else net_income_fq,
        period_kind=yoy_kind,
        require_positive_prior=True,
    )
    if is_annual_only:
        eps_period_base = overlay_fallback(
            combine_same_period(
                net_income_ttm,
                shares_for_period,
                lambda ni, sh: (ni / sh) if sh > 0.0 else None,
                period_kind="FY",
                unit_override=eps_unit,
                require_same_currency=False,
            ),
            direct_eps_fy,
        )
    else:
        # Priority for single-quarter EPS base (incl. Q4 on FY-only 10-K filings):
        # 1. Direct reported FQ diluted EPS (10-Q quarters).
        # 2. Q4 (and any missing FQ) = (FY - 9M) net_income_fq / (FQ or FY diluted shares).
        # 3. Last-resort cumulative EPS subtraction when diluted share counts are absent and no
        #    known split falls within the same fiscal year.
        derived_eps_fq = combine_same_period(
            net_income_fq,
            shares_for_ttm,
            lambda ni, sh: (ni / sh) if sh > 0.0 else None,
            period_kind="FQ",
            unit_override=eps_unit,
            require_same_currency=False,
        )
        direct_eps_chained_fq, _ = derive_duration_series(eps_obs, include_fq=True, include_ttm=False)
        if splits:
            split_years = {ex_day.year for ex_day, ratio, _k in splits if abs(ratio - 1.0) > 1e-12}
            direct_eps_chained_fq = [p for p in direct_eps_chained_fq if p.period_end.year not in split_years]
        eps_period_base = overlay_fallback(
            direct_eps_fq,
            overlay_fallback(derived_eps_fq, direct_eps_chained_fq),
        )
    if share_class_guard:
        eps_ttm = []
        eps_period_base = []
        eps_yoy = []
    else:
        eps_yoy = compute_yoy_series(
            eps_period_base,
            period_kind=yoy_kind,
            require_positive_prior=True,
            splits=splits,
            tz_name=NY_TZ,
        )

    # ── 3. Balance sheet (MRQ instants) ──────────────────────────────────────
    assets_obs = _merge_priority_observations(by_concept, _ASSETS_TAGS, want_duration=False, func_currency=func_currency)
    total_assets_mrq = derive_instant_series(assets_obs)

    bv_obs = _merge_priority_observations(by_concept, _BOOK_VALUE_TAGS, want_duration=False, func_currency=func_currency)
    book_value_mrq = derive_instant_series(bv_obs)

    tot_eq_obs = _merge_priority_observations(by_concept, _TOTAL_EQUITY_TAGS, want_duration=False, func_currency=func_currency)
    total_equity_mrq = derive_instant_series(tot_eq_obs)

    liab_obs = _merge_priority_observations(by_concept, _LIABILITIES_TAGS, want_duration=False, func_currency=func_currency)
    liab_direct_mrq = derive_instant_series(liab_obs)
    liab_derived_mrq = combine_same_period(
        total_assets_mrq,
        total_equity_mrq,
        lambda a, eq: (a - eq) if (a - eq) >= 0.0 else None,
        period_kind="MRQ",
    )
    total_liabilities_mrq = overlay_fallback(liab_direct_mrq, liab_derived_mrq)

    cash_obs = _merge_priority_observations(by_concept, _CASH_TAGS, want_duration=False, func_currency=func_currency)
    cash_mrq = derive_instant_series(cash_obs)

    st_agg_obs = _merge_priority_observations(by_concept, _ST_DEBT_AGG_TAGS, want_duration=False, func_currency=func_currency)
    st_agg_mrq = derive_instant_series(st_agg_obs)
    st_part_series = [
        derive_instant_series(
            _merge_priority_observations(by_concept, grp, want_duration=False, func_currency=func_currency)
        )
        for grp in _ST_DEBT_PART_GROUPS
    ]
    st_parts_sum = _sum_instant_components(st_part_series, currency=func_currency)
    st_debt_mrq = overlay_fallback(st_agg_mrq, st_parts_sum)

    lt_nc_obs = _merge_priority_observations(
        by_concept, _LT_DEBT_NONCURRENT_TAGS, want_duration=False, func_currency=func_currency
    )
    lt_nc_mrq = derive_instant_series(lt_nc_obs)

    lt_tot_obs = _merge_priority_observations(
        by_concept, _LT_DEBT_TOTAL_TAGS, want_duration=False, func_currency=func_currency
    )
    lt_tot_mrq = derive_instant_series(lt_tot_obs)
    st_non_ltd_series = [
        derive_instant_series(
            _merge_priority_observations(by_concept, grp, want_duration=False, func_currency=func_currency)
        )
        for grp in _ST_DEBT_NON_LTD_GROUPS
    ]
    st_non_ltd_sum = _sum_instant_components(st_non_ltd_series, currency=func_currency)

    # Prefer noncurrent LT debt + all ST debt (incl. current portion); if only total LongTermDebt is reported,
    # add only non-overlapping ShortTermBorrowings/CommercialPaper so LongTermDebtCurrent is never double-counted.
    # Require the LT component to exist for each period so ST-only periods fall through to the LT-total branch.
    total_debt_primary = (
        _sum_instant_components([st_debt_mrq, lt_nc_mrq], currency=func_currency, required_indices=(1,))
        if lt_nc_mrq
        else []
    )
    total_debt_from_lt_tot = (
        _sum_instant_components([st_non_ltd_sum, lt_tot_mrq], currency=func_currency, required_indices=(1,))
        if lt_tot_mrq
        else []
    )
    total_debt_sum = overlay_fallback(
        total_debt_primary,
        overlay_fallback(total_debt_from_lt_tot, st_debt_mrq),
    )
    tot_debt_fb_obs = _merge_priority_observations(
        by_concept, _TOTAL_DEBT_FALLBACK_TAGS, want_duration=False, func_currency=func_currency
    )
    total_debt_mrq = overlay_fallback(total_debt_sum, derive_instant_series(tot_debt_fb_obs))
    ca_obs = _merge_priority_observations(by_concept, _CURRENT_ASSETS_TAGS, want_duration=False, func_currency=func_currency)
    cl_obs = _merge_priority_observations(by_concept, _CURRENT_LIABILITIES_TAGS, want_duration=False, func_currency=func_currency)
    current_assets_mrq = derive_instant_series(ca_obs)
    current_liabilities_mrq = derive_instant_series(cl_obs)

    is_financial_institution = (
        not current_assets_mrq
        and not current_liabilities_mrq
        and bool(_FINANCIAL_INSTITUTION_TAGS.intersection(by_concept))
    )
    if is_financial_institution:
        net_debt_mrq = []
    else:
        net_debt_mrq = combine_same_period(
            total_debt_mrq, cash_mrq, lambda d, c: d - c, period_kind="MRQ"
        )

    # ── 4. Pure accounting ratios (same periodEnd, same currency) ────────────
    ratios = compute_standard_ratios(
        revenue_ttm=revenue_ttm,
        gross_profit_ttm=gross_profit_ttm,
        operating_income_ttm=operating_income_ttm,
        net_income_ttm=net_income_ttm,
        rd_expense_ttm=rd_expense_ttm,
        total_assets_mrq=total_assets_mrq,
        total_liabilities_mrq=total_liabilities_mrq,
        book_value_mrq=book_value_mrq,
        current_assets_mrq=current_assets_mrq,
        current_liabilities_mrq=current_liabilities_mrq,
    )

    standard_series: dict[str, list[DerivedPoint]] = {
        "revenue_ttm": revenue_ttm,
        "revenue_q": revenue_fq,
        "gross_profit_ttm": gross_profit_ttm,
        "operating_income_ttm": operating_income_ttm,
        "ebitda_ttm": ebitda_ttm,
        "net_income_ttm": net_income_ttm,
        "net_income_q": net_income_fq,
        "eps_ttm": eps_ttm,
        "ocf_ttm": ocf_ttm,
        "fcf_ttm": fcf_ttm,
        "rd_expense_ttm": rd_expense_ttm,
        "dividends_paid_ttm": dividends_paid_ttm,
        "revenue_yoy": revenue_yoy,
        "net_income_yoy": net_income_yoy,
        "eps_yoy": eps_yoy,
        "total_assets_mrq": total_assets_mrq,
        "total_liabilities_mrq": total_liabilities_mrq,
        "book_value_mrq": book_value_mrq,
        "cash_mrq": cash_mrq,
        "net_debt_mrq": net_debt_mrq,
        **ratios,
    }

    # ── 5. Deduplicated raw rows (scope="raw", raw:sec:<taxonomy>:<concept>) ─
    raw_rows: list[dict[str, Any]] = []
    func_raw_keys: set[tuple[str, date | None, date]] = set()
    if func_currency is not None:
        for obs in deduped_all:
            if obs.currency == func_currency:
                func_raw_keys.add((obs.concept, obs.start, obs.end))
    for obs in deduped_all:
        p_kind = _raw_period_kind(obs)
        if p_kind is None:
            continue
        if (
            func_currency is not None
            and obs.currency is not None
            and obs.currency != func_currency
            and (obs.concept, obs.start, obs.end) in func_raw_keys
        ):
            continue
        raw_rows.append({
            "metric": f"raw:sec:{obs.concept}",
            "periodEnd": str(local_day_start_ns(obs.end, NY_TZ)),
            "periodKind": p_kind,
            "value": format_metric_value(obs.value),
            "unit": obs.unit,
            "currency": obs.currency,
            "knownAt": str(obs.known_at),
            "revision": obs.revision,
            "scope": "raw",
        })

    return pack_financials_payload(
        standard_series,
        raw_rows,
        NY_TZ,
        meta={
            "pointInTime": True,
            "statutoryLag": False,
            "filingDateMode": "strict",
            "reportingCadence": reporting_cadence,
            "functionalCurrency": func_currency,
            "adrGuard": adr_guard,
            "shareClassGuard": share_class_guard,
            "droppedMissingKnownAt": missing_known.to_dict(),
        },
        eps_quarter_base=eps_period_base,
    )


def _form_priority(form: str) -> int:
    f = (form or "").upper()
    if f.endswith("/A"):
        return 2
    if f in ("10-K", "20-F", "40-F"):
        return 1
    return 0


def _diverges_over_1pct(values: list[float]) -> bool:
    if len(values) < 2:
        return False
    lo = min(values)
    hi = max(values)
    return lo > 0.0 and (hi - lo) / lo > 0.01


def parse_company_shares(
    data: dict[str, Any],
    *,
    share_class_guard: bool = False,
) -> ResearchPayload:
    """Extract free US PIT ``shares`` from SEC EDGAR ``companyfacts`` JSON.

    Safety invariants:
    - 20-F foreign ADR filers (``adr_guard=True``) emit zero shares (preventing ordinary share
      count * ADS price from fabricating 5-8x inflated market caps).
    - Single-class filings prefer cover-page ``dei:EntityCommonStockSharesOutstanding``; if a
      filing/date reports multiple distinct ``dei`` values differing by > 1% (multi-class issuers
      such as GOOGL/META/BRK), falls back to consolidated income-statement weighted-average basic
      or diluted shares so market cap is never halved.
    - ``us-gaap:CommonStockSharesOutstanding`` (and weighted-average fallbacks) apply earliest-
      ``knownAt`` comparative deduplication per ``end`` date so next-year post-split comparative
      rows never trigger double split multiplication.
    """
    facts_root = data.get("facts") or {}
    filing_end = _collect_filing_ends(facts_root)
    missing_known = MissingKnownAtTracker()
    forms_seen: set[str] = set()

    dei_obs: list[FactObservation] = []
    bs_obs: list[FactObservation] = []
    wa_obs: list[FactObservation] = []
    wa_tag_set = frozenset(_WEIGHTED_AVG_SHARES_TAGS)
    bs_tag_set = frozenset(_BS_SHARES_TAGS)

    for taxonomy, concepts in facts_root.items():
        if not isinstance(concepts, dict):
            continue
        for concept, body in concepts.items():
            if not isinstance(body, dict):
                continue
            full_concept = f"{taxonomy}:{concept}"
            is_share_tag = (
                full_concept == _COVER_SHARES_TAG
                or full_concept in bs_tag_set
                or full_concept in wa_tag_set
            )
            for unit, entries in (body.get("units") or {}).items():
                if not isinstance(entries, list):
                    continue
                unit_is_shares = str(unit).strip().lower() == "shares"
                for fact in entries:
                    if not isinstance(fact, dict):
                        continue
                    form = str(fact.get("form") or "").strip()
                    if form not in ALLOWED_FORMS:
                        continue
                    forms_seen.add(form)
                    if not (is_share_tag and unit_is_shares):
                        continue
                    val = parse_float(fact.get("val"))
                    if val is None or val <= 0.0:
                        continue
                    end_day = parse_date(fact.get("end"))
                    if end_day is None:
                        continue
                    start_day = parse_date(fact.get("start"))
                    if full_concept in bs_tag_set and start_day is None:
                        if _is_comparative_10q_instant(fact, end_day, filing_end):
                            continue
                    known = _known_at(fact.get("acceptanceDateTime"), fact.get("filed"))
                    if known is None:
                        missing_known.record(f"{full_concept}@{end_day.isoformat()}({form})")
                        continue
                    obs = FactObservation(
                        concept=full_concept,
                        start=start_day,
                        end=end_day,
                        value=val,
                        unit="shares",
                        currency=None,
                        known_at=known,
                        form=form,
                        fp=str(fact.get("fp") or ""),
                        accn=str(fact.get("accn") or ""),
                    )
                    if full_concept == _COVER_SHARES_TAG and start_day is None:
                        dei_obs.append(obs)
                    elif full_concept in bs_tag_set and start_day is None:
                        bs_obs.append(obs)
                    elif full_concept in wa_tag_set and start_day is not None:
                        if classify_duration(start_day, end_day) in ("FQ", "FY"):
                            wa_obs.append(obs)

    has_20f = bool(forms_seen & ADR_FORMS)
    has_domestic = bool(forms_seen & US_DOMESTIC_FORMS)
    adr_guard = bool(has_20f and not has_domestic)
    if adr_guard or share_class_guard:
        return ResearchPayload(
            rows=[],
            meta={
                "pointInTime": True,
                "statutoryLag": False,
                "filingDateMode": "strict",
                "adrGuard": adr_guard,
                "shareClassGuard": share_class_guard,
                "droppedMissingKnownAt": missing_known.to_dict(),
            },
        )

    def _fkey(obs: FactObservation) -> str:
        return obs.accn or f"ts:{obs.known_at}"

    multiclass_filings: set[str] = set()
    multiclass_ends: set[date] = set()
    covered_filings: set[str] = set()
    emitted: dict[tuple[date, int], float] = {}

    # 1. Cover-page dei:EntityCommonStockSharesOutstanding (preferred when unambiguous).
    dei_by_filing: dict[str, list[FactObservation]] = defaultdict(list)
    dei_by_end: dict[date, list[FactObservation]] = defaultdict(list)
    for obs in dei_obs:
        dei_by_filing[_fkey(obs)].append(obs)
        dei_by_end[obs.end].append(obs)
    for fk, grp in dei_by_filing.items():
        if _diverges_over_1pct([o.value for o in grp]):
            multiclass_filings.add(fk)
            multiclass_ends.update(o.end for o in grp)
    for end_day, grp in dei_by_end.items():
        min_known = min(o.known_at for o in grp)
        earliest = [o for o in grp if o.known_at == min_known]
        if _diverges_over_1pct([o.value for o in earliest]):
            multiclass_ends.add(end_day)
            multiclass_filings.update(_fkey(o) for o in earliest)
    for end_day in sorted(dei_by_end):
        if end_day in multiclass_ends:
            continue
        clean = [o for o in dei_by_end[end_day] if _fkey(o) not in multiclass_filings]
        if not clean:
            continue
        min_known = min(o.known_at for o in clean)
        earliest = [o for o in clean if o.known_at == min_known]
        chosen = max(earliest, key=lambda o: (_form_priority(o.form), o.accn))
        emitted[(end_day, min_known)] = chosen.value
        covered_filings.update(_fkey(o) for o in earliest)

    # 2. Balance-sheet us-gaap:CommonStockSharesOutstanding with earliest-knownAt comparative dedup.
    bs_by_end: dict[date, list[FactObservation]] = defaultdict(list)
    for obs in bs_obs:
        bs_by_end[obs.end].append(obs)
    for end_day in sorted(bs_by_end):
        grp = bs_by_end[end_day]
        min_known = min(o.known_at for o in grp)
        earliest = [o for o in grp if o.known_at == min_known]
        fkeys = {_fkey(o) for o in earliest}
        if (fkeys & covered_filings) or (fkeys & multiclass_filings):
            continue
        if _diverges_over_1pct([o.value for o in earliest]):
            multiclass_filings.update(fkeys)
            continue
        chosen = max(earliest, key=lambda o: (_form_priority(o.form), o.accn))
        emitted[(end_day, min_known)] = chosen.value
        covered_filings.update(fkeys)

    # 3. Consolidated weighted-average Basic/Diluted shares fallback (for multi-class & uncovered filings).
    wa_by_end: dict[date, list[FactObservation]] = defaultdict(list)
    for obs in wa_obs:
        wa_by_end[obs.end].append(obs)
    for end_day in sorted(wa_by_end):
        grp = wa_by_end[end_day]
        min_known = min(o.known_at for o in grp)
        earliest = [o for o in grp if o.known_at == min_known]
        if {_fkey(o) for o in earliest} & covered_filings:
            continue
        fq_only = [o for o in earliest if o.start is not None and classify_duration(o.start, o.end) == "FQ"]
        pool = fq_only if fq_only else earliest
        chosen: FactObservation | None = None
        for tag in _WEIGHTED_AVG_SHARES_TAGS:
            tag_pool = [o for o in pool if o.concept == tag]
            if not tag_pool:
                continue
            if _diverges_over_1pct([o.value for o in tag_pool]):
                continue
            chosen = max(tag_pool, key=lambda o: (_form_priority(o.form), o.accn))
            break
        if chosen is None:
            continue
        emitted[(end_day, min_known)] = chosen.value

    rows = [
        {
            "date": str(local_day_start_ns(end_day, NY_TZ)),
            "shares": str(int(round(val))),
            "kind": "outstanding",
            "knownAt": str(known_at),
        }
        for (end_day, known_at), val in sorted(emitted.items())
    ]
    return ResearchPayload(
        rows=rows,
        meta={
            "pointInTime": True,
            "statutoryLag": False,
            "filingDateMode": "strict",
            "adrGuard": False,
            "droppedMissingKnownAt": missing_known.to_dict(),
        },
    )


def facts_rows(
    data: dict[str, Any],
    *,
    splits: list[tuple[date, float, int]] | None = None,
) -> list[dict[str, Any]]:
    """Return canonical + raw SEC EDGAR v2 rows from a ``companyfacts`` JSON payload."""
    return parse_company_facts(data, splits=splits).rows
