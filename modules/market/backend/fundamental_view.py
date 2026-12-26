"""Read-only A-share projection over the existing research, summary and valuation engines."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from datetime import date
from decimal import Decimal

import numpy as np
import pandas as pd

from .common import DAY_NS, now_ns
from .financials_eval import evaluate_screener_fundamentals
from .financials_norm import (
    DYNAMIC_VALUATION_METRICS,
    METRIC_CATALOG,
    DerivedPoint,
    YtdPoint,
    derive_ytd_series,
    derived_points_to_rows,
    exchange_date_of_ns,
    format_metric_value,
)
from .fundamentals import BACKUP, MAIN, number
from .store import SeriesKey

log = logging.getLogger(__name__)
TZ = "Asia/Shanghai"
STORED = {v["name"]: v for v in METRIC_CATALOG if v["storage"] == "stored"}
# A cumulative observation must never masquerade as a single quarter or TTM.
FLOWS = {
    "revenue": "revenue",
    "netIncome": "net_income",
    "coreIncome": "core_income",
    "operatingCashFlow": "ocf",
}
RATIOS = {
    "netIncomeYoY": "net_income_yoy",
    "revenueYoY": "revenue_yoy",
    "coreIncomeYoY": "core_income_yoy",
    "roe": "weighted_roe",
    "grossMargin": "gross_margin",
    "debtRatio": "debt_to_assets",
}
POINTS = {
    "assets": "assets",
    "liabilities": "liabilities",
    "equity": "equity",
    "currentRatio": "current_ratio",
    "bookValuePerShare": "book_value_per_share",
}
PER_SHARE = {"eps": "eps", "operatingCashFlowPerShare": "ocf_per_share"}


def _day(ns):
    return exchange_date_of_ns(int(ns), TZ).isoformat()


def _cutoff(as_of):
    if as_of is None:
        return now_ns()
    instant = pd.Timestamp(as_of)
    if instant.tzinfo is None or not 0 < instant.value <= now_ns():
        raise ValueError("asOf must identify a past instant with a time zone")
    return instant.value


def _extensions(rows, cutoff, issues):
    """Turn visible versions into separate cn.* metrics, leaving the archive untouched."""
    versions = {}
    for row in rows:
        seen = row["availableAt"] * 1_000_000
        if seen > cutoff:
            continue
        period = date.fromisoformat(row["periodEnd"])
        if (
            row["currency"] != "CNY"
            or row["periodScope"] != "cumulative"
            or row["source"] not in (MAIN, BACKUP)
            or not row["periodEnd"] <= row["reportedDate"] <= _day(seen)
            or (row.get("updatedDate") or "") > _day(seen)
        ):
            issues.add("invalid_summary")
            continue
        if period not in versions or seen > versions[period][0]:
            versions[period] = seen, row

    by_source = defaultdict(list)
    out = []

    def emit(metric, point):
        out.extend(derived_points_to_rows("cn." + metric, [point], TZ, scope="extension"))

    for period, (seen, row) in versions.items():
        for field, name in (FLOWS | RATIOS | POINTS | PER_SHARE).items():
            value = number(row.get(field))
            if value is None:
                continue
            kind = "MRQ" if field in POINTS or field == "debtRatio" else "YTD"
            unit = "CNY"
            if field in RATIOS:
                value = float(Decimal(str(value)) / 100)
                unit = "ratio"
            elif field == "currentRatio":
                unit = "ratio"
            elif field in PER_SHARE or field == "bookValuePerShare":
                unit = "CNY/shares"
            currency = None if unit == "ratio" else "CNY"
            emit(name + "_" + kind.lower(), DerivedPoint(period, kind, value, seen, currency, unit))
            # Avoid rounding the original summary to the native serializer's 12 significant digits.
            out[-1]["value"] = format(Decimal(str(value)), "f")
            if field in FLOWS:
                by_source[row["source"], name].append(
                    YtdPoint(period, period.month // 3, value, seen, currency, unit)
                )

    # Corrections can arrive after the following report. Reuse the author's
    # PIT derivation, including knownAt of the last required input.
    for (_, name), points in by_source.items():
        fq, ttm = derive_ytd_series(points, include_ttm=name == "core_income")
        for pt in fq + ttm:
            emit(name + ("_q" if pt.period_kind == "FQ" else "_ttm"), pt)
    return out, {d.isoformat(): row for d, (_, row) in versions.items()}


def _visible(rows, cutoff, issues, *, instrument=None, source=None):
    values = defaultdict(dict)
    for row in rows:
        known = int(row["knownAt"])
        if not 0 < known <= cutoff or int(row["periodEnd"]) > known:
            continue
        key = row["metric"]
        if instrument is not None:
            spec = STORED.get(key)
            if (
                row["instrumentId"] != instrument
                or row.get("_sourceId") != source
                or row["scope"] != "standard"
                or not spec
                or row["periodKind"] != spec["periodKind"]
            ):
                issues.add("invalid_standard_row")
                continue
            expected = {"currency": "CNY", "currency/share": "CNY/shares"}.get(
                spec["unit"], spec["unit"]
            )
            aliases = {
                "CNY": {"CNY", "currency"},
                "CNY/shares": {"CNY/shares", "per_share", "currency/share"},
                "ratio": {"ratio"},
            }
            if row["unit"] not in aliases[expected] or row.get("currency") != (
                None if expected == "ratio" else "CNY"
            ):
                issues.add("unit_mismatch")
                continue
        if number(row["value"]) is None:
            issues.add("invalid_number")
            continue
        period = values[_day(row["periodEnd"])]
        old = period.get(key)
        if old is None or (known, row["revision"]) > (int(old["knownAt"]), old["revision"]):
            period[key] = {
                k: row[k]
                for k in (
                    "metric",
                    "periodKind",
                    "periodEnd",
                    "value",
                    "unit",
                    "currency",
                    "knownAt",
                    "revision",
                    "scope",
                )
            }
    return values


def _compare(standard, extra, issues):
    checks = []
    for key, ext, tolerance in (
        ("total_assets_mrq", "assets_mrq", "1"),
        ("total_liabilities_mrq", "liabilities_mrq", "1"),
        ("net_income_q", "net_income_q", "1"),
        ("revenue_q", "revenue_q", "1"),
        ("ocf_ttm", "ocf_ytd", "1"),
        ("debt_to_assets", "debt_to_assets_mrq", ".0001"),
        ("current_ratio", "current_ratio_mrq", ".0001"),
    ):
        a, b = standard.get(key), extra.get("cn." + ext)
        if not a or not b or (key == "ocf_ttm" and not _day(a["periodEnd"]).endswith("-12-31")):
            continue
        delta = Decimal(a["value"]) - Decimal(b["value"])
        # Do not widen all thresholds for trillion-yuan financial companies.
        # Keep the exact signed delta and identify the native wire rounding separately.
        if delta == 0:
            result = "equal"
        elif Decimal(a["value"]) == Decimal(format_metric_value(float(b["value"]))):
            result = "native_precision"
        elif abs(delta) <= Decimal(tolerance):
            result = "within_tolerance"
        else:
            result = "conflict"
            issues.add("disagreement:" + key)
        checks.append(
            dict(
                metric=key,
                extension=b["metric"],
                delta=str(delta),
                tolerance=tolerance,
                result=result,
                match=result != "conflict",
            )
        )
    return checks


def _valuation(market, record, cutoff, mode):
    # Use the regular session's unadjusted close. Filtering by bar start would
    # leak today's closing price into an intraday historical request.
    key = SeriesKey(record["instrumentId"], "ohlcv", "last", "regular", "1d")
    bars = market.store.read(key, cutoff - 45 * DAY_NS, cutoff + 1)
    if not bars:
        return None
    visible = np.flatnonzero((bars["close_time"] <= cutoff) & (bars["close_time"] > bars["time"]))
    if not len(visible):
        return None
    i = visible[-1]
    price = number(bars["close"][i])
    if price is None or price <= 0:
        return None
    market.merged.ensure_synced()
    metrics = evaluate_screener_fundamentals(
        market.screener,
        [record],
        np.array([price]),
        set(DYNAMIC_VALUATION_METRICS),
        cutoff,
        pit_mode=mode,
    )
    return dict(
        close=price,
        closeTime=str(bars["close_time"][i]),
        asOf=str(cutoff),
        values={name: number(metrics[name][0]) for name in DYNAMIC_VALUATION_METRICS},
    )


async def read_view(market, query):
    """One period per response. No network unless the caller explicitly requests a current fill."""
    symbol = query.symbol
    mode = query.pitMode or ("strict" if query.asOf else "statutory_lag")
    cutoff = _cutoff(query.asOf)
    fill = not query.asOf and query.fill == "await"
    issues = set()
    identity = market.identity.find_code("CN", symbol, cutoff)
    record = market.identity.record(identity) if identity else None
    if record and (
        record["venueId"] != "CN"
        or record["assetClass"] != "equity"
        or record["symbol"] != symbol
        or record["currency"] != "CNY"
    ):
        raise ValueError("Incompatible instrument identity")

    async def financials():
        if not record:
            issues.add("missing_identity")
            return {}
        return await market.research.read(
            dict(
                kind="financials",
                instruments=[record],
                scope="standard",
                pitMode=mode,
                fill="await" if fill else "none",
                _allRows=True,
                **({} if fill else {"asOf": str(cutoff)}),
            )
        )

    async def summary():
        if fill:
            return await market.fundamentals.read(symbol)
        rows = await asyncio.to_thread(market.fundamentals.history, symbol, cutoff // 1_000_000)
        return dict(rows=rows, status="historical" if query.asOf else "cached", issues=[])

    async def guarded(name, task):
        try:
            return await task
        except Exception:
            log.warning("Fundamental view: %s unavailable", name, exc_info=True)
            issues.add(name + "_unavailable")
            return {}

    page, local = await asyncio.gather(
        guarded("standard", financials()), guarded("summary", summary())
    )
    if fill:
        cutoff = now_ns()
    issues.update("summary:" + issue for issue in local.get("issues", []))
    cov = (page.get("coverage") or [{}])[0]
    source = cov.get("sourceId")
    filing = cov.get("filingDateMode")
    if cov.get("problem"):
        issues.add("standard_source_problem")
    allowed = filing == "strict" or (mode == "statutory_lag" and filing == "statutory_lag")
    standard = {}
    if page.get("rows"):
        if (
            identity
            and source
            and allowed
            and (filing != "strict" or cov.get("pointInTime") is True)
        ):
            standard = _visible(page["rows"], cutoff, issues, instrument=identity, source=source)
        else:
            issues.add("incompatible_filing_mode")
    extensions, summaries = _extensions(local.get("rows", []), cutoff, issues)
    extra = _visible(extensions, cutoff, issues)
    periods = sorted(standard.keys() | extra.keys(), reverse=True)
    selected = query.periodEnd or next(iter(periods), None)
    a, b = standard.get(selected, {}), extra.get(selected, {})
    row = summaries.get(selected)
    if not a:
        issues.add("missing_standard")
    if not b:
        issues.add("missing_summary")
    elif (
        row
        and row["source"] == MAIN
        and (row.get("assets") is None or row.get("liabilities") is None)
    ):
        issues.add("summary_balance_missing")
    if row and row["source"] == BACKUP:
        issues.add("summary_fallback")
    checks = _compare(a, b, issues)
    valuation = None
    if query.includeValuation and record:
        valuation = await guarded(
            "valuation", asyncio.to_thread(_valuation, market, record, cutoff, mode)
        )
        if not valuation:
            issues.add("missing_closed_price" if valuation is None else "valuation_unavailable")
            valuation = None
        elif any(v is None for v in valuation["values"].values()):
            issues.add("incomplete_valuation")
    return dict(
        symbol=symbol,
        asOfNs=str(cutoff),
        pitMode=mode,
        periodEnd=selected,
        recentPeriods=periods[:8],
        standardSource=source,
        filingDateMode=filing,
        summaryStatus=local.get("status", "unavailable"),
        summarySource=row["source"] if row else None,
        reportedDate=row["reportedDate"] if row else None,
        updatedDate=row.get("updatedDate") if row else None,
        firstSeenMs=row["availableAt"] if row else None,
        standard=list(a.values()),
        extensions=list(b.values()),
        checks=checks,
        valuation=valuation,
        issues=sorted(issues),
    )
