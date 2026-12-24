"""PIT financial-period synthesis and earnings event enrichment."""

from __future__ import annotations

from typing import Any

from talyx_sdk.i18n import t

from ..common import DAY_NS, iso_of_ns
from .common import _parse_iso_or_rfc_dt, _stable_id

# Exact metric whitelists & priorities for SEC / financial research synthesis.
# Never use substring checks like ``"revenue" in met`` which let CostOfRevenue / DeferredRevenue
# overwrite true Revenue!
_REVENUE_PRIORITY: dict[str, int] = {
    "revenue_q": 0,
    "revenue": 1,
    "revenues": 2,
    "revenuefromcontractwithcustomerexcludingassessedtax": 3,
    "salesrevenuenet": 4,
    "revenuefromcontractwithcustomerincludingassessedtax": 5,
    "total_operate_income": 6,
    "operate_income": 7,
    "salesrevenuegoodsnet": 8,
    "salesrevenueservicesnet": 9,
    "revenuesnetofinterestexpense": 10,
    "interestanddividendincomeoperating": 11,
}
_REVENUE_YOY_EXACT: frozenset[str] = frozenset({
    "rev_yoy",
    "revenue_yoy",
    "total_operate_income_yoy",
    "operate_income_yoy",
})
_NET_INCOME_PRIORITY: dict[str, int] = {
    "net_income_q": 0,
    "net_income": 1,
    "netincome": 2,
    "netincomeloss": 3,
    "parent_netprofit": 4,
    "holder_profit": 5,
    "profitloss": 6,
    "netincomelossavailabletocommonstockholdersbasic": 7,
}
_NET_INCOME_YOY_EXACT: frozenset[str] = frozenset({
    "net_yoy",
    "net_income_yoy",
    "parent_netprofit_yoy",
    "netprofit_yoy",
    "holder_profit_yoy",
})
_EPS_PRIORITY: dict[str, int] = {
    "eps": 1,
    "eps_diluted": 2,
    "earningspersharediluted": 3,
    "eps_basic": 4,
    "earningspersharebasic": 5,
    "basic_eps": 6,
    "epsjb": 7,
}


def _normalize_metric_key(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if ":" in text:
        text = text.rsplit(":", 1)[-1]
    return text


def _parse_research_ts(raw: Any) -> int | None:
    if raw is None:
        return None
    try:
        return int(raw) if str(raw).lstrip("-").isdigit() else _parse_iso_or_rfc_dt(str(raw))
    except (ValueError, TypeError):
        return None


def _compute_period_yoy(periods: list[dict[str, Any]]) -> None:
    for cur in periods:
        if cur["revenueYoY"] is not None and cur["netIncomeYoY"] is not None:
            continue
        target_prev = cur["periodEndNs"] - 365 * DAY_NS
        prior = min(
            (p for p in periods if p["periodKind"] == cur["periodKind"] and abs(p["periodEndNs"] - target_prev) <= 25 * DAY_NS),
            key=lambda p: abs(p["periodEndNs"] - target_prev),
            default=None,
        )
        if prior is None:
            continue
        if cur["revenueYoY"] is None and cur["revenue"] is not None and prior["revenue"] not in (None, 0):
            cur["revenueYoY"] = round((cur["revenue"] - prior["revenue"]) / abs(prior["revenue"]) * 100.0, 2)
        if cur["netIncomeYoY"] is None and cur["netIncome"] is not None and prior["netIncome"] not in (None, 0):
            cur["netIncomeYoY"] = round((cur["netIncome"] - prior["netIncome"]) / abs(prior["netIncome"]) * 100.0, 2)


def financial_periods_pit(market: Any, instrument_id: str, as_of_ns: int) -> list[dict[str, Any]]:
    """Group stored research ``financials`` by ``(periodEnd, periodKind)`` enforcing ``knownAt <= as_of_ns``.

    Uses exact metric whitelists/priorities (never substring matching) and anchors ``knownAtNs``
    to the earliest disclosure of that period so comparative re-reports in later filings never
    push a period's event timestamp forward.
    """
    doc = market.research.stored(instrument_id, "financials")
    if not doc or not doc.get("rows"):
        return []
    by_key: dict[tuple[int, str], dict[str, Any]] = {}
    ranks: dict[tuple[int, str], dict[str, tuple[int, int]]] = {}
    for row in doc["rows"]:
        raw_metric_str = str(row.get("metric") or "").strip().lower()
        if row.get("scope") == "raw" or raw_metric_str.startswith("raw:"):
            continue
        p_kind = str(row.get("periodKind") or "FQ")
        # Never treat trailing-12-month (TTM) or balance-sheet (MRQ) rows as cumulative earnings periods.
        if p_kind in ("TTM", "MRQ"):
            continue
        p_end_ns = _parse_research_ts(row.get("periodEnd"))
        if p_end_ns is None:
            continue
        raw_known = row.get("knownAt")
        known_ns = _parse_research_ts(raw_known) if raw_known is not None and raw_known != "" else p_end_ns
        if known_ns is None or known_ns > as_of_ns:
            continue
        key = (p_end_ns, p_kind)
        slot = by_key.setdefault(key, {
            "periodEndNs": p_end_ns,
            "periodEnd": iso_of_ns(p_end_ns)[:10],
            "periodKind": p_kind,
            "periodScope": "single_quarter" if p_kind == "FQ" else "cumulative",
            "knownAtNs": known_ns,
            "currency": row.get("currency"),
            "revenue": None,
            "revenueYoY": None,
            "netIncome": None,
            "netIncomeYoY": None,
            "epsActual": None,
        })
        slot_ranks = ranks.setdefault(key, {})
        if known_ns < slot["knownAtNs"]:
            slot["knownAtNs"] = known_ns
        if not slot["currency"] and row.get("currency"):
            slot["currency"] = row.get("currency")
        raw_val = row.get("value")
        if raw_val is None:
            continue
        try:
            val = float(raw_val)
        except (ValueError, TypeError):
            continue

        met = _normalize_metric_key(row.get("metric"))

        def _set_if_better(field: str, prio: int, value: float = val, k_ns: int = known_ns) -> None:
            prev = slot_ranks.get(field)
            if prev is None or prio < prev[0] or (prio == prev[0] and k_ns >= prev[1]):
                slot[field] = value
                slot_ranks[field] = (prio, k_ns)

        is_canonical_ratio = row.get("scope") == "standard" or row.get("unit") == "ratio" or met in ("revenue_yoy", "net_income_yoy")
        if met in _REVENUE_YOY_EXACT:
            scaled = round(val * 100.0, 2) if is_canonical_ratio else val
            _set_if_better("revenueYoY", 0 if met == "revenue_yoy" else 1, value=scaled)
        elif met in _REVENUE_PRIORITY:
            _set_if_better("revenue", _REVENUE_PRIORITY[met])
        elif met in _NET_INCOME_YOY_EXACT:
            scaled = round(val * 100.0, 2) if is_canonical_ratio else val
            _set_if_better("netIncomeYoY", 0 if met == "net_income_yoy" else 1, value=scaled)
        elif met in _NET_INCOME_PRIORITY:
            _set_if_better("netIncome", _NET_INCOME_PRIORITY[met])
        elif met in _EPS_PRIORITY:
            _set_if_better("epsActual", _EPS_PRIORITY[met])

    periods = sorted(by_key.values(), key=lambda x: x["periodEndNs"])
    _compute_period_yoy(periods)
    return periods


def match_financial_period(periods: list[dict[str, Any]], event_ns: int) -> dict[str, Any] | None:
    if not periods:
        return None
    candidates = [
        p for p in periods
        if p["periodEndNs"] <= event_ns + 7 * DAY_NS and (event_ns - p["periodEndNs"]) <= 180 * DAY_NS
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (0 if p["periodKind"] == "FQ" else 1, abs(event_ns - p["knownAtNs"]), -p["periodEndNs"]))
    return candidates[0]


def apply_financials_to_details(details: dict[str, Any], period: dict[str, Any] | None, fallback_ccy: str | None) -> None:
    if period is None:
        if fallback_ccy and not details.get("currency"):
            details["currency"] = fallback_ccy
        return
    if not details.get("period"):
        details["period"] = period["periodEnd"]
    for field in ("revenue", "revenueYoY", "netIncome", "netIncomeYoY", "epsActual"):
        if details.get(field) is None and period.get(field) is not None:
            details[field] = period[field]
    if not details.get("periodScope"):
        details["periodScope"] = period.get("periodScope")
    if not details.get("currency"):
        details["currency"] = period.get("currency") or fallback_ccy


def _enrich_from_earnings_dates(
    service: Any,
    rec: dict[str, Any],
    sym: str,
    ccy: str | None,
    periods: list[dict[str, Any]],
    existing_e: list[dict[str, Any]],
    items: list[dict[str, Any]],
    start_ns: int | None,
    end_ns: int | None,
    as_of_ns: int,
) -> None:
    iid = rec["instrumentId"]
    ed_doc = service.market.research.stored(iid, "earnings_dates")
    if not ed_doc or not ed_doc.get("rows"):
        return
    for row in ed_doc["rows"]:
        ev_ns = _parse_research_ts(row.get("date"))
        if ev_ns is None:
            continue
        k_ns = _parse_research_ts(row.get("knownAt"))
        if k_ns is not None and k_ns > as_of_ns:
            continue
        if (start_ns is not None and ev_ns < start_ns) or (end_ns is not None and ev_ns > end_ns):
            continue
        near = next((e for e in existing_e if abs(int(e["timeNs"]) - ev_ns) <= 5 * DAY_NS), None)
        if near is not None:
            if near["details"].get("epsActual") is None and row.get("epsActual") is not None:
                near["details"]["epsActual"] = row["epsActual"]
            if near["details"].get("epsEstimate") is None and row.get("epsEstimate") is not None:
                near["details"]["epsEstimate"] = row["epsEstimate"]
            continue
        matched = service._match_financial_period(periods, ev_ns)
        details: dict[str, Any] = {
            "period": row.get("period") or (matched["periodEnd"] if matched else iso_of_ns(ev_ns)[:10]),
            "epsActual": row.get("epsActual"),
            "epsEstimate": row.get("epsEstimate"),
            "epsPrevious": None,
            "revenue": None,
            "revenueYoY": None,
            "netIncome": None,
            "netIncomeYoY": None,
            "periodScope": None,
            "currency": ccy,
        }
        service._apply_financials_to_details(details, matched, ccy)
        ev_item = {
            "id": _stable_id("research_earnings", f"{iid}:{ev_ns}"),
            "kind": "earnings",
            "mark": "E",
            "provider": ed_doc.get("source") or "research",
            "title": t("{name} ({symbol}) {quarter} Earnings", name=rec.get("name") or sym, symbol=sym, quarter=details.get("period") or ""),
            "summary": f"{sym} · {details.get('period') or ''}",
            "time": iso_of_ns(ev_ns),
            "timeNs": ev_ns,
            "publishedAt": iso_of_ns(ev_ns),
            "importance": 2,
            "instrumentId": iid,
            "symbol": sym,
            "coin": None,
            "url": None,
            "details": details,
        }
        items.append(ev_item)
        existing_e.append(ev_item)


def _synthesize_from_periods(
    rec: dict[str, Any],
    sym: str,
    ccy: str | None,
    periods: list[dict[str, Any]],
    existing_e: list[dict[str, Any]],
    items: list[dict[str, Any]],
    start_ns: int | None,
    end_ns: int | None,
) -> None:
    iid = rec["instrumentId"]
    for period in periods:
        ev_ns = period["knownAtNs"]
        if (start_ns is not None and ev_ns < start_ns) or (end_ns is not None and ev_ns > end_ns):
            continue
        if any(abs(int(e["timeNs"]) - ev_ns) <= 10 * DAY_NS for e in existing_e):
            continue
        details = {
            "period": period["periodEnd"],
            "epsActual": period.get("epsActual"),
            "epsEstimate": None,
            "epsPrevious": None,
            "revenue": period.get("revenue"),
            "revenueYoY": period.get("revenueYoY"),
            "netIncome": period.get("netIncome"),
            "netIncomeYoY": period.get("netIncomeYoY"),
            "periodScope": period.get("periodScope"),
            "currency": period.get("currency") or ccy,
        }
        ev_item = {
            "id": _stable_id("research_financials", f"{iid}:{period['periodEnd']}:{period['periodKind']}"),
            "kind": "earnings",
            "mark": "E",
            "provider": "research",
            "title": f"{rec.get('name') or sym} ({sym}) {period['periodEnd']}",
            "summary": f"{sym} · {period['periodEnd']}",
            "time": iso_of_ns(ev_ns),
            "timeNs": ev_ns,
            "publishedAt": iso_of_ns(ev_ns),
            "importance": 2,
            "instrumentId": iid,
            "symbol": sym,
            "coin": None,
            "url": None,
            "details": details,
        }
        items.append(ev_item)
        existing_e.append(ev_item)


def enrich_and_synthesize_earnings(
    service: Any,
    target_records: list[dict[str, Any]],
    items: list[dict[str, Any]],
    start_ns: int | None,
    end_ns: int | None,
    as_of_ns: int,
) -> None:
    for rec in target_records:
        iid = rec["instrumentId"]
        sym = service.market.public.spelling(rec)
        ccy = rec.get("currency")
        periods = service._financial_periods_pit(iid, as_of_ns)
        existing_e = [it for it in items if it.get("kind") == "earnings" and it.get("instrumentId") == iid]
        for ev in existing_e:
            matched = service._match_financial_period(periods, int(ev["timeNs"]))
            service._apply_financials_to_details(ev["details"], matched, ccy)
        _enrich_from_earnings_dates(service, rec, sym, ccy, periods, existing_e, items, start_ns, end_ns, as_of_ns)
        _synthesize_from_periods(rec, sym, ccy, periods, existing_e, items, start_ns, end_ns)
