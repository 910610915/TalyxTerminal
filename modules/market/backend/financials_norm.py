"""Canonical 37-metric financial statement normalization engine for Market.

Single source of truth for:
- The 29 Market-stored pure accounting metrics (``scope == "standard"``) and 8 price-dependent
  dynamic valuation metrics (computed in ``financials_eval.py`` and Quant's ``native/fundamentals.py``).
- Exchange-local end-of-day ``knownAt`` normalization (``23:59:59.999999999`` local time) so
  date-only filings are never visible at announcement-day market close.
- Comparative-period deduplication (preserving earliest ``knownAt`` for unchanged re-reports and
  bumping ``revision`` only on material restatements).
- Reusable date-chaining ``FQ`` / ``TTM`` engine (supporting standard calendar quarters, 52/53-week
  retail calendars such as Costco ``[83, 167, 251, 363, 370]`` days, and pure-annual 20-F filers).
- Reusable ``YTD -> FQ / TTM`` engine (for CN sources: Tushare, BaoStock, Eastmoney F10).
- Split-safe ``eps_ttm`` / ``eps_yoy``, pure-accounting ratios, and missing-``knownAt`` drop tracking.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time
from decimal import Decimal
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from .common import DAY_NS, NS

CANONICAL_VERSION = 1

# ── 37-Metric Canonical Dictionary (29 stored + 8 dynamic) ───────────────────

METRIC_CATALOG: tuple[dict[str, str], ...] = (
    # Income statement & cash flow (TTM / FQ)
    {"name": "revenue_ttm", "periodKind": "TTM", "unit": "currency", "category": "income", "storage": "stored"},
    {"name": "revenue_q", "periodKind": "FQ", "unit": "currency", "category": "income", "storage": "stored"},
    {"name": "gross_profit_ttm", "periodKind": "TTM", "unit": "currency", "category": "income", "storage": "stored"},
    {"name": "operating_income_ttm", "periodKind": "TTM", "unit": "currency", "category": "income", "storage": "stored"},
    {"name": "ebitda_ttm", "periodKind": "TTM", "unit": "currency", "category": "income", "storage": "stored"},
    {"name": "net_income_ttm", "periodKind": "TTM", "unit": "currency", "category": "income", "storage": "stored"},
    {"name": "net_income_q", "periodKind": "FQ", "unit": "currency", "category": "income", "storage": "stored"},
    {"name": "eps_ttm", "periodKind": "TTM", "unit": "currency/share", "category": "income", "storage": "stored"},
    {"name": "ocf_ttm", "periodKind": "TTM", "unit": "currency", "category": "cashflow", "storage": "stored"},
    {"name": "fcf_ttm", "periodKind": "TTM", "unit": "currency", "category": "cashflow", "storage": "stored"},
    {"name": "rd_expense_ttm", "periodKind": "TTM", "unit": "currency", "category": "income", "storage": "stored"},
    {"name": "dividends_paid_ttm", "periodKind": "TTM", "unit": "currency", "category": "cashflow", "storage": "stored"},
    # Growth (YoY decimals)
    {"name": "revenue_yoy", "periodKind": "FQ", "unit": "ratio", "category": "growth", "storage": "stored"},
    {"name": "net_income_yoy", "periodKind": "FQ", "unit": "ratio", "category": "growth", "storage": "stored"},
    {"name": "eps_yoy", "periodKind": "FQ", "unit": "ratio", "category": "growth", "storage": "stored"},
    # Balance sheet (MRQ)
    {"name": "total_assets_mrq", "periodKind": "MRQ", "unit": "currency", "category": "balance", "storage": "stored"},
    {"name": "total_liabilities_mrq", "periodKind": "MRQ", "unit": "currency", "category": "balance", "storage": "stored"},
    {"name": "book_value_mrq", "periodKind": "MRQ", "unit": "currency", "category": "balance", "storage": "stored"},
    {"name": "cash_mrq", "periodKind": "MRQ", "unit": "currency", "category": "balance", "storage": "stored"},
    {"name": "net_debt_mrq", "periodKind": "MRQ", "unit": "currency", "category": "balance", "storage": "stored"},
    # Profitability & solvency ratios (decimals)
    {"name": "roe_ttm", "periodKind": "TTM", "unit": "ratio", "category": "profitability", "storage": "stored"},
    {"name": "roa_ttm", "periodKind": "TTM", "unit": "ratio", "category": "profitability", "storage": "stored"},
    {"name": "gross_margin_ttm", "periodKind": "TTM", "unit": "ratio", "category": "profitability", "storage": "stored"},
    {"name": "net_margin_ttm", "periodKind": "TTM", "unit": "ratio", "category": "profitability", "storage": "stored"},
    {"name": "operating_margin_ttm", "periodKind": "TTM", "unit": "ratio", "category": "profitability", "storage": "stored"},
    {"name": "rd_to_revenue_ttm", "periodKind": "TTM", "unit": "ratio", "category": "profitability", "storage": "stored"},
    {"name": "debt_to_assets", "periodKind": "MRQ", "unit": "ratio", "category": "solvency", "storage": "stored"},
    {"name": "debt_to_equity", "periodKind": "MRQ", "unit": "ratio", "category": "solvency", "storage": "stored"},
    {"name": "current_ratio", "periodKind": "MRQ", "unit": "ratio", "category": "solvency", "storage": "stored"},
    # Dynamic price-dependent valuation metrics (#30-#37)
    {"name": "market_cap", "periodKind": "PIT", "unit": "currency", "category": "valuation", "storage": "dynamic"},
    {"name": "pe_ttm", "periodKind": "TTM", "unit": "multiple", "category": "valuation", "storage": "dynamic"},
    {"name": "pb_mrq", "periodKind": "MRQ", "unit": "multiple", "category": "valuation", "storage": "dynamic"},
    {"name": "ps_ttm", "periodKind": "TTM", "unit": "multiple", "category": "valuation", "storage": "dynamic"},
    {"name": "pcf_ttm", "periodKind": "TTM", "unit": "multiple", "category": "valuation", "storage": "dynamic"},
    {"name": "ev_ebitda", "periodKind": "TTM", "unit": "multiple", "category": "valuation", "storage": "dynamic"},
    {"name": "fcf_yield", "periodKind": "TTM", "unit": "ratio", "category": "valuation", "storage": "dynamic"},
    {"name": "dividend_yield", "periodKind": "TTM", "unit": "ratio", "category": "valuation", "storage": "dynamic"},
)

STANDARD_STORED_METRICS: tuple[str, ...] = tuple(
    item["name"] for item in METRIC_CATALOG if item["storage"] == "stored"
)
DYNAMIC_VALUATION_METRICS: tuple[str, ...] = tuple(
    item["name"] for item in METRIC_CATALOG if item["storage"] == "dynamic"
)
STANDARD_FINANCIAL_METRICS: tuple[str, ...] = STANDARD_STORED_METRICS + DYNAMIC_VALUATION_METRICS
STANDARD_STORED_SET: frozenset[str] = frozenset(STANDARD_STORED_METRICS)
DYNAMIC_VALUATION_SET: frozenset[str] = frozenset(DYNAMIC_VALUATION_METRICS)
STANDARD_FINANCIAL_SET: frozenset[str] = frozenset(STANDARD_FINANCIAL_METRICS)
METRIC_SPECS: dict[str, dict[str, str]] = {item["name"]: dict(item) for item in METRIC_CATALOG}

_MARKET_TIMEZONES: dict[str, str] = {
    "US": "America/New_York",
    "CN": "Asia/Shanghai",
    "HK": "Asia/Hong_Kong",
    "TW": "Asia/Taipei",
}

# Duration window bounds (end - start in days, inclusive endpoints so 12w=83d, 13w=90d, 16w=111d, 52w=363d, 53w=370d).
FQ_MIN_DAYS = 65
FQ_MAX_DAYS = 130
H1_MIN_DAYS = 150
H1_MAX_DAYS = 205
M9_MIN_DAYS = 235
M9_MAX_DAYS = 295
FY_MIN_DAYS = 335
FY_MAX_DAYS = 395
YOY_MIN_DAYS = 335
YOY_MAX_DAYS = 395
CHAIN_GAP_MAX_DAYS = 2


@dataclass(slots=True)
class ResearchPayload:
    """Rich return payload from canonical financial sources: normalized rows + document metadata."""

    rows: list[dict[str, Any]]
    meta: dict[str, Any] = field(default_factory=dict)
    replace_rows: bool = False


@dataclass(slots=True)
class MissingKnownAtTracker:
    """Tracks rows dropped due to missing or unparseable ``knownAt`` publication timestamps."""

    count: int = 0
    samples: list[str] = field(default_factory=list)
    max_samples: int = 10

    def record(self, sample: str) -> None:
        self.count += 1
        if len(self.samples) < self.max_samples:
            self.samples.append(sample[:160])

    def to_dict(self) -> dict[str, Any]:
        return {"count": self.count, "samples": list(self.samples)}


@dataclass(frozen=True, slots=True)
class FactObservation:
    """One raw filed accounting observation before comparative deduplication."""

    concept: str
    start: date | None
    end: date
    value: float
    unit: str
    currency: str | None
    known_at: int
    form: str = ""
    fp: str = ""
    accn: str = ""
    revision: int = 0


@dataclass(frozen=True, slots=True)
class DerivedPoint:
    """One PIT-derived canonical metric observation at ``(period_end, period_kind, known_at)``."""

    period_end: date
    period_kind: str
    value: float
    known_at: int
    currency: str | None
    unit: str
    revision: int = 0


@dataclass(frozen=True, slots=True)
class YtdPoint:
    """One PIT year-to-date cumulative report observation (for CN sources)."""

    period_end: date
    quarter: int  # 1, 2, 3, or 4
    value: float
    known_at: int
    currency: str | None
    unit: str
    revision: int = 0


# ── Time & Exchange End-of-Day Helpers ───────────────────────────────────────

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)


def _dt_to_utc_ns(moment: datetime) -> int:
    delta = moment.astimezone(UTC) - _EPOCH_UTC
    return (delta.days * 86400 + delta.seconds) * NS + delta.microseconds * 1000


def market_timezone(market_code: str) -> str:
    """IANA timezone name for a listing market code."""
    return _MARKET_TIMEZONES.get(str(market_code or "").upper(), "UTC")


@lru_cache(maxsize=16384)
def _zone(tz_name: str) -> ZoneInfo:
    return ZoneInfo(tz_name)


@lru_cache(maxsize=32768)
def local_day_start_ns(day: date, tz_name: str) -> int:
    """Local midnight (``00:00:00``) of ``day`` in ``tz_name`` as UTC epoch nanoseconds."""
    return _dt_to_utc_ns(datetime.combine(day, clock_time(), _zone(tz_name)))


@lru_cache(maxsize=32768)
def local_day_end_ns(day: date, tz_name: str) -> int:
    """Local end-of-day (``23:59:59.999999999`` = next local midnight minus 1 ns) in ``tz_name``."""
    return local_day_start_ns(day + timedelta(days=1), tz_name) - 1


def exchange_date_of_ns(ts_ns: int, tz_name: str = "UTC", *, treat_utc_midnight_as_date: bool = True) -> date:
    """Convert an epoch-nanosecond timestamp into an exchange-local calendar ``date``.

    When ``treat_utc_midnight_as_date`` is True (for date-only fields such as ``shares.date`` or
    ``exDate``), exact UTC midnights (``ts_ns % DAY_NS == 0``, as stamped by Yahoo Finance shares
    or ``ns_of_date``) preserve their UTC calendar date so US stocks never shift backward by 1 day
    against NY-midnight corporate action dates.
    """
    if (treat_utc_midnight_as_date and ts_ns % DAY_NS == 0) or not tz_name or tz_name == "UTC":
        return datetime.fromtimestamp(ts_ns // NS, tz=UTC).date()
    return datetime.fromtimestamp(ts_ns / NS, tz=UTC).astimezone(_zone(tz_name)).date()


def parse_date(value: date | datetime | str | None) -> date | None:
    """Parse ISO ``YYYY-MM-DD`` or compact ``YYYYMMDD`` date strings cleanly."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    if len(text) == 8 and text.isdigit():
        try:
            return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
        except ValueError:
            return None
    return None


def _is_naive_midnight(moment: datetime) -> bool:
    return (
        moment.tzinfo is None
        and moment.hour == 0
        and moment.minute == 0
        and moment.second == 0
        and moment.microsecond == 0
    )


def normalize_known_at_ns(value: str | date | datetime | int | None, tz_name: str) -> int | None:
    """Normalize a filing publication date or timestamp to UTC epoch nanoseconds.

    Date-only inputs (``date`` objects, ``YYYY-MM-DD``, ``YYYYMMDD``, and naive midnight
    ``YYYY-MM-DD 00:00:00`` SQL/JSON date strings) ALWAYS map to exchange-local end-of-day
    (``23:59:59.999999999``) so after-hours reports are never visible at announcement-day market
    close. Full timestamps with non-midnight time or explicit timezone preserve exact sub-second time.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, datetime):
        if _is_naive_midnight(value):
            return local_day_end_ns(value.date(), tz_name)
        moment = value if value.tzinfo is not None else value.replace(tzinfo=_zone(tz_name))
        return _dt_to_utc_ns(moment)
    if isinstance(value, date):
        return local_day_end_ns(value, tz_name)

    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        if len(text) == 8:
            parsed = parse_date(text)
            return local_day_end_ns(parsed, tz_name) if parsed is not None else None
        if len(text) >= 16:
            return int(text)
        return None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        parsed = parse_date(text)
        return local_day_end_ns(parsed, tz_name) if parsed is not None else None
    if "T" in text or (" " in text and ":" in text):
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            parsed = parse_date(text[:10])
            return local_day_end_ns(parsed, tz_name) if parsed is not None else None
        if _is_naive_midnight(moment):
            return local_day_end_ns(moment.date(), tz_name)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_zone(tz_name))
        return _dt_to_utc_ns(moment)
    parsed = parse_date(text)
    return local_day_end_ns(parsed, tz_name) if parsed is not None else None


def normalize_currency(unit: str | None) -> str | None:
    """Extract a 3-letter ISO currency code from a fact unit (normalizing ``RMB`` -> ``CNY``)."""
    if not unit:
        return None
    text = str(unit).strip()
    if "/" in text:
        text = text.split("/", 1)[0].strip()
    if len(text) == 3 and text.isalpha() and text.isupper():
        return "CNY" if text == "RMB" else text
    return None


def format_metric_value(value: float | int) -> str:
    """Format a finite numeric value as an exponent-free decimal string (matching Market's wire rules)."""
    if isinstance(value, bool):
        raise ValueError("Boolean is not a financial metric value")
    if isinstance(value, int):
        return str(value)
    if not math.isfinite(value):
        raise ValueError(f"Non-finite financial metric value: {value}")
    if value == 0.0:
        return "0"
    dec = Decimal(f"{value:.12g}")
    text = format(dec, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


# ── Comparative-Period Deduplication ─────────────────────────────────────────


def values_close(a: float, b: float) -> bool:
    """True when ``a`` and ``b`` agree within ``max(1e-9, 1e-6 * abs(b))`` (not a material restatement)."""
    if not (math.isfinite(a) and math.isfinite(b)):
        return False
    return abs(a - b) <= max(1e-9, 1e-6 * abs(b))


def _form_priority(form: str) -> int:
    # Amended filings sort after originals at equal known_at; 10-K/20-F after 10-Q.
    f = (form or "").upper()
    if f.endswith("/A"):
        return 2
    if f in ("10-K", "20-F", "40-F"):
        return 1
    return 0


def dedupe_comparative_facts(facts: list[FactObservation]) -> list[FactObservation]:
    """Deduplicate repeated comparative-period facts per ``(concept, start, end, unit)``.

    Sorted by ``known_at`` ascending:
    - Keeps the earliest ``known_at`` when later filings report the same value within
      ``max(1e-9, 1e-6 * abs(prev))`` (preventing comparative columns from pushing ``knownAt`` forward).
    - Emits ``revision + 1`` ONLY when a later filing materially restates the value.
    - Collapses exact same-timestamp duplicates deterministically.
    """
    groups: dict[tuple[str, date | None, date, str], list[FactObservation]] = {}
    for obs in facts:
        if not math.isfinite(obs.value):
            continue
        key = (obs.concept, obs.start, obs.end, obs.unit)
        groups.setdefault(key, []).append(obs)

    out: list[FactObservation] = []
    for key in sorted(groups, key=lambda k: (k[0], k[2], k[1] or date.min, k[3])):
        items = sorted(
            groups[key],
            key=lambda o: (o.known_at, _form_priority(o.form), o.accn),
        )
        # First collapse multiple entries arriving at the exact same known_at (keep last by form_priority/accn).
        by_ts: list[FactObservation] = []
        for obs in items:
            if by_ts and by_ts[-1].known_at == obs.known_at:
                by_ts[-1] = obs
            else:
                by_ts.append(obs)

        kept: list[FactObservation] = []
        for obs in by_ts:
            if not kept:
                kept.append(
                    FactObservation(
                        concept=obs.concept,
                        start=obs.start,
                        end=obs.end,
                        value=obs.value,
                        unit=obs.unit,
                        currency=obs.currency,
                        known_at=obs.known_at,
                        form=obs.form,
                        fp=obs.fp,
                        accn=obs.accn,
                        revision=0,
                    )
                )
            elif not values_close(obs.value, kept[-1].value):
                kept.append(
                    FactObservation(
                        concept=obs.concept,
                        start=obs.start,
                        end=obs.end,
                        value=obs.value,
                        unit=obs.unit,
                        currency=obs.currency,
                        known_at=obs.known_at,
                        form=obs.form,
                        fp=obs.fp,
                        accn=obs.accn,
                        revision=kept[-1].revision + 1,
                    )
                )
        out.extend(kept)
    return out


# ── Duration Classification & Reusable Date-Chaining Q4 / Q2 / Q3 / TTM Engine ─


def classify_duration(start: date, end: date) -> str | None:
    """Classify a duration span ``[start, end]`` into ``FQ``, ``H1``, ``9M``, or ``FY``."""
    days = (end - start).days
    if FQ_MIN_DAYS <= days <= FQ_MAX_DAYS:
        return "FQ"
    if H1_MIN_DAYS <= days <= H1_MAX_DAYS:
        return "H1"
    if M9_MIN_DAYS <= days <= M9_MAX_DAYS:
        return "9M"
    if FY_MIN_DAYS <= days <= FY_MAX_DAYS:
        return "FY"
    return None


def _chains(end_a: date, start_b: date) -> bool:
    """True when span B starts immediately after span A (0..2 days tolerance for XBRL date quirks)."""
    gap = (start_b - end_a).days
    return 0 <= gap <= CHAIN_GAP_MAX_DAYS


def _same_fy_start(start_a: date, start_b: date) -> bool:
    return abs((start_a - start_b).days) <= 1


def _compute_fq_map(
    active: dict[tuple[date, date], tuple[float, int, str | None, str]],
) -> dict[date, tuple[date, float, str | None, str]]:
    """Compute single-quarter ``FQ`` values keyed by ``end_date`` from active duration spans.

    Returns ``{end_date: (start_date, value, currency, unit)}``.
    Priority:
    1. Direct single-quarter span (65..130 days).
    2. Same-fiscal-year cumulative subtraction (``FY - 9M`` -> Q4, ``9M - H1`` -> Q3, ``H1 - Q1`` -> Q2).
    """
    direct_fq: dict[date, tuple[date, float, int, str | None, str]] = {}
    by_start: list[tuple[date, date, float, str | None, str]] = []
    for (s, e), (val, known_at, ccy, unit) in active.items():
        days = (e - s).days
        if FQ_MIN_DAYS <= days <= FQ_MAX_DAYS:
            prev = direct_fq.get(e)
            # Prefer newer known_at, else span closer to standard ~90d quarter.
            if prev is None or (known_at, -abs(days - 91)) > (prev[2], -abs((e - prev[0]).days - 91)):
                direct_fq[e] = (s, val, known_at, ccy, unit)
        if FQ_MIN_DAYS <= days <= FY_MAX_DAYS:
            by_start.append((s, e, val, ccy, unit))

    fq_map: dict[date, tuple[date, float, str | None, str]] = {
        e: (s, val, ccy, unit) for e, (s, val, _k, ccy, unit) in direct_fq.items()
    }

    # Cumulative subtraction for any end_date lacking a direct FQ (e.g. Q4 = FY - 9M, or Q2/Q3 on YTD-only cashflow).
    for s_cum, e_cum, v_cum, ccy_cum, unit_cum in sorted(by_start, key=lambda x: (x[1], (x[1] - x[0]).days)):
        if e_cum in fq_map:
            continue
        cum_days = (e_cum - s_cum).days
        if cum_days < H1_MIN_DAYS or cum_days > FY_MAX_DAYS:
            continue
        best_prev: tuple[int, date, float] | None = None
        for s_prev, e_prev, v_prev, ccy_prev, unit_prev in by_start:
            if e_prev >= e_cum or ccy_prev != ccy_cum or unit_prev != unit_cum:
                continue
            if not _same_fy_start(s_prev, s_cum):
                continue
            diff_days = (e_cum - e_prev).days
            if FQ_MIN_DAYS <= diff_days <= FQ_MAX_DAYS:
                # Prefer the closest valid prior cumulative point (e.g. 9M right before FY).
                score = -abs(diff_days - 91)
                if best_prev is None or score > best_prev[0]:
                    best_prev = (score, e_prev, v_prev)
        if best_prev is not None:
            _score, e_prev, v_prev = best_prev
            fq_map[e_cum] = (e_prev + timedelta(days=1), v_cum - v_prev, ccy_cum, unit_cum)

    return fq_map


def _compute_ttm_for_end(
    end_date: date,
    active: dict[tuple[date, date], tuple[float, int, str | None, str]],
    fq_map: dict[date, tuple[date, float, str | None, str]],
) -> tuple[float, str | None, str] | None:
    """Compute ``TTM`` ending at ``end_date`` using strict 3-tier priority (zero fabricated bridging).

    1. Direct ``FY`` span ending at ``end_date`` (335..395 days).
    2. Cumulative difference method: ``YTD_cur(cur_fy_start..end) + FY_prev(prev_fy_start..prev_fy_end) - YTD_prev(prev_fy_start..prev_ytd_end)``
       where ``prev_fy_end`` chains into ``cur_fy_start`` and ``335 <= (end_date - prev_ytd_end).days <= 395``.
    3. Exact 4-quarter contiguous date-chain sum from ``fq_map`` with total span 335..395 days.
    """
    # Priority 1: Direct FY ending at end_date
    best_fy: tuple[int, float, str | None, str] | None = None
    for (s, e), (val, known_at, ccy, unit) in active.items():
        if e == end_date and FY_MIN_DAYS <= (e - s).days <= FY_MAX_DAYS:
            if best_fy is None or known_at > best_fy[0]:
                best_fy = (known_at, val, ccy, unit)
    if best_fy is not None:
        return best_fy[1], best_fy[2], best_fy[3]

    # Priority 2: Cumulative difference method (handles standard AND 52/53-week retail calendars!)
    cur_ytds = [
        (s, val, ccy, unit)
        for (s, e), (val, _k, ccy, unit) in active.items()
        if e == end_date and FQ_MIN_DAYS <= (e - s).days <= M9_MAX_DAYS
    ]
    # Prefer longest current-year YTD (e.g. 9M > H1 > Q1) for stability.
    cur_ytds.sort(key=lambda item: (end_date - item[0]).days, reverse=True)
    for cur_fy_start, cur_ytd_val, ccy, unit in cur_ytds:
        # Find prior FY chaining into cur_fy_start.
        prior_fys = [
            (s, e, val)
            for (s, e), (val, _k, c, u) in active.items()
            if c == ccy and u == unit and FY_MIN_DAYS <= (e - s).days <= FY_MAX_DAYS and _chains(e, cur_fy_start)
        ]
        for prev_fy_start, _prev_fy_end, prev_fy_val in prior_fys:
            # Find prior-year same-period YTD starting at prev_fy_start with end ~1y before end_date.
            best_prev_ytd: tuple[int, float] | None = None
            for (s, e), (val, _k, c, u) in active.items():
                if c != ccy or u != unit or not _same_fy_start(s, prev_fy_start):
                    continue
                span_ttm = (end_date - e).days
                if YOY_MIN_DAYS <= span_ttm <= YOY_MAX_DAYS:
                    score = -abs(span_ttm - 365)
                    if best_prev_ytd is None or score > best_prev_ytd[0]:
                        best_prev_ytd = (score, val)
            if best_prev_ytd is not None:
                return cur_ytd_val + prev_fy_val - best_prev_ytd[1], ccy, unit

    # Priority 3: 4-quarter contiguous date-chain sum
    if end_date in fq_map:
        chain_vals: list[float] = []
        s_cur, v_cur, ccy, unit = fq_map[end_date]
        chain_vals.append(v_cur)
        earliest_start = s_cur
        for _step in range(3):
            found_prev: tuple[int, date, date, float] | None = None
            for e_cand, (s_cand, v_cand, c_cand, u_cand) in fq_map.items():
                if (
                    c_cand == ccy
                    and u_cand == unit
                    and e_cand <= earliest_start
                    and s_cand < earliest_start
                    and _chains(e_cand, earliest_start)
                ):
                    gap = (earliest_start - e_cand).days
                    score = -abs(gap - 1)
                    if found_prev is None or (score, e_cand) > (found_prev[0], found_prev[1]):
                        found_prev = (score, e_cand, s_cand, v_cand)
            if found_prev is None:
                break
            earliest_start, v_prev = found_prev[2], found_prev[3]
            chain_vals.append(v_prev)
        if len(chain_vals) == 4:
            total_span = (end_date - earliest_start).days
            if FY_MIN_DAYS <= total_span <= FY_MAX_DAYS:
                return sum(chain_vals), ccy, unit

    return None


def derive_duration_series(
    observations: list[FactObservation],
    *,
    include_fq: bool = True,
    include_ttm: bool = True,
    abs_value: bool = False,
) -> tuple[list[DerivedPoint], list[DerivedPoint]]:
    """PIT-exact date-chaining ``FQ`` and ``TTM`` derivation from deduplicated duration facts.

    Advances through each distinct ``known_at`` event timestamp so every derived ``FQ`` and ``TTM``
    row carries the exact earliest timestamp at which all of its input spans became public, and bumps
    ``revision`` ONLY when a subsequent filing materially changes the derived value.
    """
    if not observations:
        return [], []
    by_ts: dict[int, list[FactObservation]] = {}
    for obs in observations:
        if obs.start is None:
            continue
        if classify_duration(obs.start, obs.end) is None:
            continue
        by_ts.setdefault(obs.known_at, []).append(obs)
    if not by_ts:
        return [], []

    active: dict[tuple[date, date], tuple[float, int, str | None, str]] = {}
    fq_emitted: dict[date, list[DerivedPoint]] = {}
    ttm_emitted: dict[date, list[DerivedPoint]] = {}

    for ts in sorted(by_ts):
        batch = by_ts[ts]
        min_touched = min(obs.start for obs in batch if obs.start is not None)
        for obs in batch:
            assert obs.start is not None
            active[(obs.start, obs.end)] = (obs.value, ts, obs.currency, obs.unit)

        candidate_ends = sorted({e for (_s, e) in active if e >= min_touched})
        fq_map = _compute_fq_map(active)

        if include_fq:
            for e_date in candidate_ends:
                fq_entry = fq_map.get(e_date)
                if fq_entry is None:
                    continue
                _s_fq, raw_val, ccy, unit = fq_entry
                val = abs(raw_val) if abs_value else raw_val
                hist = fq_emitted.setdefault(e_date, [])
                if not hist:
                    hist.append(DerivedPoint(e_date, "FQ", val, ts, ccy, unit, 0))
                elif not values_close(val, hist[-1].value):
                    hist.append(DerivedPoint(e_date, "FQ", val, ts, ccy, unit, hist[-1].revision + 1))

        if include_ttm:
            for e_date in candidate_ends:
                ttm_entry = _compute_ttm_for_end(e_date, active, fq_map)
                if ttm_entry is None:
                    continue
                raw_val, ccy, unit = ttm_entry
                val = abs(raw_val) if abs_value else raw_val
                hist = ttm_emitted.setdefault(e_date, [])
                if not hist:
                    hist.append(DerivedPoint(e_date, "TTM", val, ts, ccy, unit, 0))
                elif not values_close(val, hist[-1].value):
                    hist.append(DerivedPoint(e_date, "TTM", val, ts, ccy, unit, hist[-1].revision + 1))

    fq_out = [pt for e_date in sorted(fq_emitted) for pt in fq_emitted[e_date]]
    ttm_out = [pt for e_date in sorted(ttm_emitted) for pt in ttm_emitted[e_date]]
    return fq_out, ttm_out


# ── Reusable YTD -> FQ / TTM Engine (for CN Sources: Tushare/BaoStock/Eastmoney) ─


def derive_ytd_series(
    points: list[YtdPoint],
    *,
    include_fq: bool = True,
    include_ttm: bool = True,
) -> tuple[list[DerivedPoint], list[DerivedPoint]]:
    """PIT-exact ``YTD -> FQ`` and ``YTD -> TTM`` engine for calendar-year cumulative CN filings.

    - ``FQ(Y, 1) = YTD(Y, 1)``; ``FQ(Y, q) = YTD(Y, q) - YTD(Y, q-1)`` (requires prior quarter known).
    - ``TTM(Y, 4) = YTD(Y, 4)``; ``TTM(Y, q) = YTD(Y, q) + YTD(Y-1, 4) - YTD(Y-1, q)`` (falls back to
      4-quarter ``FQ`` sum only when all 4 consecutive quarters exist and share currency).
    """
    if not points:
        return [], []
    by_ts: dict[int, list[YtdPoint]] = {}
    for pt in points:
        if not math.isfinite(pt.value) or pt.quarter not in (1, 2, 3, 4):
            continue
        by_ts.setdefault(pt.known_at, []).append(pt)
    if not by_ts:
        return [], []

    active: dict[tuple[int, int], YtdPoint] = {}
    fq_emitted: dict[date, list[DerivedPoint]] = {}
    ttm_emitted: dict[date, list[DerivedPoint]] = {}

    for ts in sorted(by_ts):
        batch = sorted(by_ts[ts], key=lambda p: (p.period_end, p.quarter, p.revision))
        min_year = min(p.period_end.year for p in batch)
        for p in batch:
            active[(p.period_end.year, p.quarter)] = p

        # Compute current FQ map across all known (year, quarter) >= min_year - 1.
        fq_by_yq: dict[tuple[int, int], tuple[date, float, str | None, str]] = {}
        for (yr, q), cur in sorted(active.items()):
            if q == 1:
                fq_by_yq[(yr, 1)] = (cur.period_end, cur.value, cur.currency, cur.unit)
            else:
                prev = active.get((yr, q - 1))
                if prev is not None and prev.currency == cur.currency:
                    fq_by_yq[(yr, q)] = (cur.period_end, cur.value - prev.value, cur.currency, cur.unit)

        candidate_keys = sorted(k for k in active if k[0] >= min_year)
        if include_fq:
            for yq in candidate_keys:
                entry = fq_by_yq.get(yq)
                if entry is None:
                    continue
                p_end, val, ccy, unit = entry
                hist = fq_emitted.setdefault(p_end, [])
                if not hist:
                    hist.append(DerivedPoint(p_end, "FQ", val, ts, ccy, unit, 0))
                elif not values_close(val, hist[-1].value):
                    hist.append(DerivedPoint(p_end, "FQ", val, ts, ccy, unit, hist[-1].revision + 1))

        if include_ttm:
            for yr, q in candidate_keys:
                cur = active[(yr, q)]
                ttm_val: float | None = None
                if q == 4:
                    ttm_val = cur.value
                else:
                    prev_fy = active.get((yr - 1, 4))
                    prev_same = active.get((yr - 1, q))
                    if (
                        prev_fy is not None
                        and prev_same is not None
                        and prev_fy.currency == cur.currency
                        and prev_same.currency == cur.currency
                    ):
                        ttm_val = cur.value + prev_fy.value - prev_same.value
                    else:
                        # Fallback to exact 4 consecutive single quarters
                        seq = [
                            (yr - (1 if (q - k) <= 0 else 0), ((q - k - 1) % 4) + 1)
                            for k in range(4)
                        ]
                        entries = [fq_by_yq.get(slot) for slot in seq]
                        if all(e is not None and e[2] == cur.currency for e in entries):
                            ttm_val = sum(e[1] for e in entries if e is not None)
                if ttm_val is None:
                    continue
                hist = ttm_emitted.setdefault(cur.period_end, [])
                if not hist:
                    hist.append(DerivedPoint(cur.period_end, "TTM", ttm_val, ts, cur.currency, cur.unit, 0))
                elif not values_close(ttm_val, hist[-1].value):
                    hist.append(
                        DerivedPoint(cur.period_end, "TTM", ttm_val, ts, cur.currency, cur.unit, hist[-1].revision + 1)
                    )

    fq_out = [pt for e_date in sorted(fq_emitted) for pt in fq_emitted[e_date]]
    ttm_out = [pt for e_date in sorted(ttm_emitted) for pt in ttm_emitted[e_date]]
    return fq_out, ttm_out


# ── Pure Accounting Combinators (Sum/Diff, Ratios, YoY, Split-Safe EPS) ──────


def derive_instant_series(observations: list[FactObservation]) -> list[DerivedPoint]:
    """Convert deduplicated instant balance-sheet facts into ``MRQ`` ``DerivedPoint`` rows."""
    by_end: dict[date, list[FactObservation]] = {}
    for obs in observations:
        if obs.start is not None or not math.isfinite(obs.value):
            continue
        by_end.setdefault(obs.end, []).append(obs)

    out: list[DerivedPoint] = []
    for p_end in sorted(by_end):
        items = sorted(by_end[p_end], key=lambda o: (o.known_at, o.revision))
        kept: list[DerivedPoint] = []
        for obs in items:
            if not kept:
                kept.append(DerivedPoint(p_end, "MRQ", obs.value, obs.known_at, obs.currency, obs.unit, 0))
            elif not values_close(obs.value, kept[-1].value):
                kept.append(
                    DerivedPoint(
                        p_end, "MRQ", obs.value, obs.known_at, obs.currency, obs.unit, kept[-1].revision + 1
                    )
                )
        out.extend(kept)
    return out


def _group_by_end(points: list[DerivedPoint]) -> dict[date, list[DerivedPoint]]:
    grouped: dict[date, list[DerivedPoint]] = {}
    for pt in points:
        grouped.setdefault(pt.period_end, []).append(pt)
    for lst in grouped.values():
        lst.sort(key=lambda p: (p.known_at, p.revision))
    return grouped


def _latest_at(history: list[DerivedPoint] | None, ts: int) -> DerivedPoint | None:
    if not history:
        return None
    best: DerivedPoint | None = None
    for pt in history:
        if pt.known_at <= ts:
            best = pt
        else:
            break
    return best


def combine_same_period(
    lhs: list[DerivedPoint],
    rhs: list[DerivedPoint],
    op,
    *,
    period_kind: str,
    unit_override: str | None = None,
    require_same_currency: bool = True,
) -> list[DerivedPoint]:
    """Combine two ``DerivedPoint`` series strictly at matching ``period_end`` with PIT ``known_at``."""
    l_map = _group_by_end(lhs)
    r_map = _group_by_end(rhs)
    common_ends = sorted(set(l_map) & set(r_map))
    out: list[DerivedPoint] = []
    for p_end in common_ends:
        l_hist = l_map[p_end]
        r_hist = r_map[p_end]
        timestamps = sorted({p.known_at for p in l_hist} | {p.known_at for p in r_hist})
        kept: list[DerivedPoint] = []
        for ts in timestamps:
            lv = _latest_at(l_hist, ts)
            rv = _latest_at(r_hist, ts)
            if lv is None or rv is None:
                continue
            if require_same_currency and lv.currency != rv.currency:
                continue
            val = op(lv.value, rv.value)
            if val is None or not math.isfinite(val):
                continue
            out_unit = unit_override if unit_override is not None else lv.unit
            out_ccy = None if out_unit == "ratio" else lv.currency
            if not kept:
                kept.append(DerivedPoint(p_end, period_kind, val, ts, out_ccy, out_unit, 0))
            elif not values_close(val, kept[-1].value):
                kept.append(DerivedPoint(p_end, period_kind, val, ts, out_ccy, out_unit, kept[-1].revision + 1))
        out.extend(kept)
    return out


def overlay_fallback(primary: list[DerivedPoint], fallback: list[DerivedPoint]) -> list[DerivedPoint]:
    """Use ``primary`` whenever present for a ``period_end``; fill missing periods from ``fallback``."""
    p_map = _group_by_end(primary)
    f_map = _group_by_end(fallback)
    all_ends = sorted(set(p_map) | set(f_map))
    out: list[DerivedPoint] = []
    for p_end in all_ends:
        p_hist = p_map.get(p_end)
        f_hist = f_map.get(p_end)
        if p_hist and not f_hist:
            out.extend(p_hist)
            continue
        if f_hist and not p_hist:
            out.extend(f_hist)
            continue
        assert p_hist is not None and f_hist is not None
        timestamps = sorted({p.known_at for p in p_hist} | {p.known_at for p in f_hist})
        kept: list[DerivedPoint] = []
        for ts in timestamps:
            chosen = _latest_at(p_hist, ts) or _latest_at(f_hist, ts)
            if chosen is None:
                continue
            if not kept:
                kept.append(
                    DerivedPoint(
                        chosen.period_end,
                        chosen.period_kind,
                        chosen.value,
                        ts,
                        chosen.currency,
                        chosen.unit,
                        0,
                    )
                )
            elif not values_close(chosen.value, kept[-1].value):
                kept.append(
                    DerivedPoint(
                        chosen.period_end,
                        chosen.period_kind,
                        chosen.value,
                        ts,
                        chosen.currency,
                        chosen.unit,
                        kept[-1].revision + 1,
                    )
                )
        out.extend(kept)
    return out


def compute_ratio_series(
    numerator: list[DerivedPoint],
    denominator: list[DerivedPoint],
    *,
    period_kind: str,
    positive_denom: bool = True,
) -> list[DerivedPoint]:
    """Compute ``numerator / denominator`` at matching ``period_end`` & currency (``NaN`` if denom ``<= 0``)."""

    def _div(num: float, den: float) -> float | None:
        if positive_denom and den <= 0.0:
            return None
        if not positive_denom and abs(den) <= 1e-12:
            return None
        return num / den

    return combine_same_period(
        numerator,
        denominator,
        _div,
        period_kind=period_kind,
        unit_override="ratio",
        require_same_currency=True,
    )


def split_factor_between(
    start_day: date,
    end_day: date,
    splits: list[tuple[date, float, int]],
    cutoff_ns: int,
    *,
    prev_known_at_ns: int | None = None,
    tz_name: str = "UTC",
) -> float:
    """Cumulative split ratio for splits with ``start_day < ex_date <= end_day`` and ``known_at <= cutoff_ns``.

    When ``prev_known_at_ns`` is supplied, skips splits whose **ex-date** ``ex_day`` had already
    occurred when the prior-period fact was filed (``prev_known_day >= ex_day``), so:
    - Early-announced splits (announced before Q1 filing, ex-date after Q1 filing) STILL adjust the
      pre-split Q1 EPS; and
    - Comparative post-split restated EPS filed after the split's ex-date is never double-divided.
    """
    prev_known_day = (
        exchange_date_of_ns(prev_known_at_ns, tz_name, treat_utc_midnight_as_date=False)
        if prev_known_at_ns is not None
        else None
    )
    factor = 1.0
    for ex_day, ratio, known_at in splits:
        if start_day < ex_day <= end_day and known_at <= cutoff_ns and ratio > 0.0 and math.isfinite(ratio):
            if prev_known_day is not None and prev_known_day >= ex_day:
                continue
            factor *= ratio
    return factor


def compute_yoy_series(
    series: list[DerivedPoint],
    *,
    period_kind: str = "FQ",
    require_positive_prior: bool = True,
    splits: list[tuple[date, float, int]] | None = None,
    tz_name: str = "UTC",
) -> list[DerivedPoint]:
    """Compute PIT year-over-year growth across ~1-year prior periods.

    Defaults to ``require_positive_prior=True`` (``prev <= 0 -> NaN`` / omitted) so sign-flip or
    near-zero negative base periods never explode cross-sectional growth factors.
    When ``splits`` is provided (for per-share series like ``eps_yoy``), prior-year values filed
    before the split's ex-date are divided by cumulative splits in ``(prev_end, cur_end]`` known at
    ``<= ts``.
    """
    if not series:
        return []
    by_ts: dict[int, list[DerivedPoint]] = {}
    for pt in series:
        by_ts.setdefault(pt.known_at, []).append(pt)

    active: dict[date, DerivedPoint] = {}
    emitted: dict[date, list[DerivedPoint]] = {}

    for ts in sorted(by_ts):
        batch = by_ts[ts]
        for pt in batch:
            active[pt.period_end] = pt
        min_end = min(pt.period_end for pt in batch)
        # Re-evaluate any period whose own value or prior-year anchor updated at ts.
        for cur_end in sorted(e for e in active if e >= min_end):
            cur = active[cur_end]
            best_prev: tuple[int, DerivedPoint] | None = None
            for prev_end, prev_pt in active.items():
                if prev_end >= cur_end or prev_pt.currency != cur.currency:
                    continue
                delta_days = (cur_end - prev_end).days
                if YOY_MIN_DAYS <= delta_days <= YOY_MAX_DAYS:
                    score = -abs(delta_days - 365)
                    if best_prev is None or score > best_prev[0]:
                        best_prev = (score, prev_pt)
            if best_prev is None:
                continue
            prev_pt = best_prev[1]
            adj_prev = prev_pt.value
            if splits:
                factor = split_factor_between(
                    prev_pt.period_end,
                    cur_end,
                    splits,
                    ts,
                    prev_known_at_ns=prev_pt.known_at,
                    tz_name=tz_name,
                )
                if factor > 0.0:
                    adj_prev = adj_prev / factor
            if require_positive_prior:
                if adj_prev <= 0.0:
                    continue
                yoy = (cur.value - adj_prev) / adj_prev
            else:
                if abs(adj_prev) <= 1e-12:
                    continue
                yoy = (cur.value - adj_prev) / abs(adj_prev)
            if not math.isfinite(yoy):
                continue
            hist = emitted.setdefault(cur_end, [])
            if not hist:
                hist.append(DerivedPoint(cur_end, period_kind, yoy, ts, None, "ratio", 0))
            elif not values_close(yoy, hist[-1].value):
                hist.append(DerivedPoint(cur_end, period_kind, yoy, ts, None, "ratio", hist[-1].revision + 1))

    return [pt for p_end in sorted(emitted) for pt in emitted[p_end]]


def derived_points_to_rows(
    metric: str,
    points: list[DerivedPoint],
    tz_name: str,
    *,
    scope: str = "standard",
) -> list[dict[str, Any]]:
    """Serialize ``DerivedPoint`` objects into canonical Market financial research rows."""
    out: list[dict[str, Any]] = []
    for pt in points:
        if not math.isfinite(pt.value):
            continue
        out.append({
            "metric": metric,
            "periodEnd": str(local_day_start_ns(pt.period_end, tz_name)),
            "periodKind": pt.period_kind,
            "value": format_metric_value(pt.value),
            "unit": pt.unit,
            "currency": pt.currency,
            "knownAt": str(pt.known_at),
            "revision": pt.revision,
            "scope": scope,
        })
    return out
