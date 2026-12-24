"""Shared helpers for fundamental financial data sources (SEC, Sharadar, Tushare, BaoStock, Eastmoney).

Centralizes the cross-source primitives previously duplicated across all 5 sources:
- ``parse_float``: strict finite float parsing rejecting sentinel strings.
- ``local_splits`` / ``local_split_ratios``: reads ``split``, ``stock_dividend``, AND ``factor``
  rows from ``market.actions`` in the exchange's local timezone.
- ``validate_par_value_shares``: stock-level median par-value sanity guard (rejects non-1-RMB par
  stocks such as 0.1-RMB par issuers whose ``SHARE_CAPITAL`` differs 10x from share count).
- ``DeferredSharesWriter``: concurrency-safe sidecar ``shares`` persistence that never deadlocks a
  source's rate-limit gate when ``financials`` and ``shares`` fetches overlap.
- ``compute_standard_ratios``: computes the 9 canonical pure-accounting ratios from base series.
- ``encode_eps_quarter_base`` / ``decode_eps_quarter_base``: compact document metadata for
  merge/read-time split-adjusted ``eps_yoy`` recomputation.
- ``pack_financials_payload``: serializes standard + raw rows and metadata into ``ResearchPayload``.
"""

from __future__ import annotations

import asyncio
import math
import statistics
from collections.abc import Iterable
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from ..common import NS, now_ns
from ..financials_norm import (
    CANONICAL_VERSION,
    DerivedPoint,
    ResearchPayload,
    YtdPoint,
    compute_ratio_series,
    derive_ytd_series,
    derived_points_to_rows,
    exchange_date_of_ns,
    parse_date,
)
from .base import Target

_SENTINEL_STRINGS = frozenset({"", "-", "--", "N/A", "null", "None", "NaN", "nan"})
_PREV_QUARTER_END_MD: dict[int, tuple[int, int]] = {6: (3, 31), 9: (6, 30), 12: (9, 30)}


def parse_float(value: Any) -> float | None:
    """Parse a finite numeric value from raw source JSON/CSV fields; returns None on sentinels."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v if math.isfinite(v) else None
    text = str(value).strip()
    if text in _SENTINEL_STRINGS:
        return None
    try:
        v = float(text)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def listed_date_in_tz(target: Target, tz_name: str) -> date | None:
    """Extract an instrument's ``listedFrom`` timestamp as a local calendar ``date``."""
    raw = target.instrument.get("listedFrom")
    if raw is None:
        return None
    try:
        ns = int(raw)
    except (ValueError, TypeError):
        return parse_date(str(raw))
    return datetime.fromtimestamp(ns / NS, tz=UTC).astimezone(ZoneInfo(tz_name)).date()


def local_splits(market: Any, instrument_id: str, tz_name: str) -> list[tuple[date, float, int]]:
    """Read local split events ``(ex_day, ratio, known_at_ns)`` from ``market.actions``.

    Honors ``kind in ("split", "stock_dividend", "factor")`` so factor-publishing CN sources
    (BaoStock, Tushare) and explicit-event sources (Yahoo, Sharadar) both participate. When a
    source publishes both a ``factor`` row and a ``split``/``stock_dividend`` row on the same
    ``exDate``, the ``factor`` row takes precedence (matching ``Actions._work_out``).
    """
    actions = getattr(market, "actions", None)
    if actions is None:
        return []
    doc = actions.read(instrument_id)
    rows = doc.get("rows") or ()
    if not rows:
        return []

    given_factor_ex = {
        int(item["exDate"])
        for item in rows
        if item.get("kind") == "factor" and item.get("exDate") is not None
    }
    out: list[tuple[date, float, int]] = []
    for item in rows:
        kind = item.get("kind")
        if kind not in ("split", "stock_dividend", "factor"):
            continue
        raw_ratio = item.get("ratio")
        raw_ex = item.get("exDate")
        if raw_ratio is None or raw_ex is None:
            continue
        try:
            ratio = float(raw_ratio)
            ex_ns = int(raw_ex)
            known_ns = int(item.get("knownAt") or ex_ns)
        except (ValueError, TypeError):
            continue
        if kind != "factor" and ex_ns in given_factor_ex:
            continue
        if math.isfinite(ratio) and ratio > 0.0 and abs(ratio - 1.0) > 1e-12:
            ex_day = exchange_date_of_ns(ex_ns, tz_name)
            out.append((ex_day, ratio, known_ns))
    return out


def local_split_ratios(market: Any, instrument_id: str, tz_name: str) -> list[tuple[date, float]]:
    """Return ``(ex_day, ratio)`` pairs from ``local_splits`` (for sources that only need ratios)."""
    return [(ex_day, ratio) for ex_day, ratio, _known_ns in local_splits(market, instrument_id, tz_name)]


def validate_par_value_shares(
    samples: Iterable[tuple[float | None, float | None, float | None]],
    *,
    min_abs_eps: float = 0.05,
    max_ratio: float = 2.0,
    min_ratio: float = 0.5,
) -> bool:
    """Validate that balance-sheet ``share_capital`` matches ``net_income / basic_eps`` (1-unit par).

    ``samples`` yields ``(share_capital, net_income, basic_eps)`` tuples across matched reporting
    periods. Prefers periods with ``abs(basic_eps) >= min_abs_eps`` so break-even quarters with
    2-decimal EPS rounding do not trigger false rejections; non-1-RMB par stocks (e.g. 0.1-RMB par
    issuers with median ratio ≈ 0.1) fail and return ``False``.
    """
    reliable_ratios: list[float] = []
    all_ratios: list[float] = []
    for share_cap, net_income, basic_eps in samples:
        if share_cap is None or share_cap <= 0.0:
            continue
        if net_income is None or basic_eps is None or abs(net_income) <= 0.0 or abs(basic_eps) <= 1e-12:
            continue
        implied_shares = net_income / basic_eps
        if implied_shares <= 0.0:
            continue
        ratio = share_cap / implied_shares
        if not math.isfinite(ratio):
            continue
        all_ratios.append(ratio)
        if abs(basic_eps) >= min_abs_eps:
            reliable_ratios.append(ratio)
    chosen = reliable_ratios or all_ratios
    if not chosen:
        return True
    med = statistics.median(chosen)
    return min_ratio <= med <= max_ratio


class DeferredSharesWriter:
    """Concurrency-safe sidecar writer for ``shares`` extracted alongside ``financials`` fetches.

    When a concurrent ``shares`` fetch already holds ``market.research._locks[(iid, 'shares', src)]``,
    coalesces the latest payload and flushes it on a tracked background task instead of blocking the
    calling source's rate-limit gate.
    """

    def __init__(self, market: Any, source_id: str, *, lock_timeout: float = 0.05):
        self.market = market
        self.source_id = source_id
        self.lock_timeout = lock_timeout
        self._pending: dict[str, tuple[list[dict[str, Any]], dict[str, Any]]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    async def _write_locked(
        self,
        instrument_id: str,
        share_rows: list[dict[str, Any]],
        meta: dict[str, Any],
    ) -> None:
        existing = self.market.research.stored(instrument_id, "shares", source=self.source_id)
        same = existing is not None and existing.get("rows") == share_rows and all(
            existing.get(k) == v for k, v in meta.items()
        )
        prev_rev = int((existing or {}).get("revision") or 0)
        new_doc: dict[str, Any] = {
            **meta,
            "source": self.source_id,
            "fetchedAt": now_ns(),
            "rows": share_rows,
            "revision": prev_rev if same else (prev_rev + 1 if existing else 1),
        }
        await self.market.research._commit(instrument_id, "shares", new_doc, source_id=self.source_id)

    def _schedule_flush(
        self,
        instrument_id: str,
        share_rows: list[dict[str, Any]],
        meta: dict[str, Any],
    ) -> None:
        self._pending[instrument_id] = (share_rows, dict(meta))
        existing_task = self._tasks.get(instrument_id)
        if existing_task is not None and not existing_task.done():
            return

        async def _flush() -> None:
            lock = self.market.research._locks.setdefault((instrument_id, "shares", self.source_id), asyncio.Lock())
            try:
                while True:
                    async with lock:
                        item = self._pending.pop(instrument_id, None)
                        if item is None:
                            return
                        rows_val, meta_val = item
                        await self._write_locked(instrument_id, rows_val, meta_val)
            finally:
                if self._tasks.get(instrument_id) is asyncio.current_task():
                    self._tasks.pop(instrument_id, None)

        self._tasks[instrument_id] = self.market.track_task(asyncio.create_task(_flush()))

    async def commit(
        self,
        instrument_id: str,
        share_rows: list[dict[str, Any]],
        *,
        meta: dict[str, Any] | None = None,
    ) -> None:
        """Persist ``share_rows`` under ``(instrument_id, source_id)`` without deadlocking concurrent jobs."""
        if not share_rows or not instrument_id or instrument_id == "vi2_" + "0" * 32:
            return
        meta_dict = dict(meta or {})
        lock = self.market.research._locks.setdefault((instrument_id, "shares", self.source_id), asyncio.Lock())
        if lock.locked():
            self._schedule_flush(instrument_id, share_rows, meta_dict)
            return
        try:
            await asyncio.wait_for(lock.acquire(), timeout=self.lock_timeout)
        except TimeoutError:
            self._schedule_flush(instrument_id, share_rows, meta_dict)
            return
        try:
            self._pending.pop(instrument_id, None)
            await self._write_locked(instrument_id, share_rows, meta_dict)
        finally:
            lock.release()


def compute_standard_ratios(
    *,
    revenue_ttm: list[DerivedPoint] | None = None,
    gross_profit_ttm: list[DerivedPoint] | None = None,
    operating_income_ttm: list[DerivedPoint] | None = None,
    net_income_ttm: list[DerivedPoint] | None = None,
    rd_expense_ttm: list[DerivedPoint] | None = None,
    total_assets_mrq: list[DerivedPoint] | None = None,
    total_liabilities_mrq: list[DerivedPoint] | None = None,
    book_value_mrq: list[DerivedPoint] | None = None,
    current_assets_mrq: list[DerivedPoint] | None = None,
    current_liabilities_mrq: list[DerivedPoint] | None = None,
) -> dict[str, list[DerivedPoint]]:
    """Compute the 9 canonical pure-accounting ratios at matching ``periodEnd`` and currency."""
    rev = revenue_ttm or []
    gp = gross_profit_ttm or []
    opinc = operating_income_ttm or []
    ni = net_income_ttm or []
    rd = rd_expense_ttm or []
    assets = total_assets_mrq or []
    liab = total_liabilities_mrq or []
    bv = book_value_mrq or []
    ca = current_assets_mrq or []
    cl = current_liabilities_mrq or []

    return {
        "roe_ttm": compute_ratio_series(ni, bv, period_kind="TTM", positive_denom=True) if (ni and bv) else [],
        "roa_ttm": compute_ratio_series(ni, assets, period_kind="TTM", positive_denom=True) if (ni and assets) else [],
        "gross_margin_ttm": compute_ratio_series(gp, rev, period_kind="TTM", positive_denom=True) if (gp and rev) else [],
        "net_margin_ttm": compute_ratio_series(ni, rev, period_kind="TTM", positive_denom=True) if (ni and rev) else [],
        "operating_margin_ttm": compute_ratio_series(opinc, rev, period_kind="TTM", positive_denom=True) if (opinc and rev) else [],
        "rd_to_revenue_ttm": compute_ratio_series(rd, rev, period_kind="TTM", positive_denom=True) if (rd and rev) else [],
        "debt_to_assets": compute_ratio_series(liab, assets, period_kind="MRQ", positive_denom=True) if (liab and assets) else [],
        "debt_to_equity": compute_ratio_series(liab, bv, period_kind="MRQ", positive_denom=True) if (liab and bv) else [],
        "current_ratio": compute_ratio_series(ca, cl, period_kind="MRQ", positive_denom=True) if (ca and cl) else [],
    }


def derive_safe_direct_eps(
    direct_eps_ytd: list[YtdPoint],
    splits: list[tuple[date, float, int]] | None,
) -> tuple[list[DerivedPoint], list[DerivedPoint]]:
    """Derive FQ and TTM from per-share YTD EPS while omitting cross-split YTD subtractions.

    For non-1-RMB par stocks whose share count cannot be verified from balance-sheet share capital,
    subtracting pre-split YTD EPS from post-split YTD EPS in a split year produces distorted
    single-quarter or TTM EPS. Q1 (no subtraction) and Q4 TTM (full year) remain exact; any
    differenced point whose subtraction span crosses a split ex-date is safely omitted.
    """
    direct_fq, direct_ttm = derive_ytd_series(direct_eps_ytd, include_fq=True, include_ttm=True)
    if not splits:
        return direct_fq, direct_ttm
    split_days = [ex_day for ex_day, ratio, _k in splits if abs(ratio - 1.0) > 1e-12]
    if not split_days:
        return direct_fq, direct_ttm

    safe_fq: list[DerivedPoint] = []
    for pt in direct_fq:
        prev_md = _PREV_QUARTER_END_MD.get(pt.period_end.month)
        if prev_md is not None:
            p_prev = date(pt.period_end.year, prev_md[0], prev_md[1])
            if any(p_prev < ex_day <= pt.period_end for ex_day in split_days):
                continue
        safe_fq.append(pt)

    safe_ttm: list[DerivedPoint] = []
    for pt in direct_ttm:
        if pt.period_end.month != 12:
            p_prev_yr = pt.period_end.replace(year=pt.period_end.year - 1)
            if any(p_prev_yr < ex_day <= pt.period_end for ex_day in split_days):
                continue
        safe_ttm.append(pt)
    return safe_fq, safe_ttm


def direct_ytd_fallback_keys(
    derived_eps_fq: list[DerivedPoint],
    direct_eps_fq: list[DerivedPoint],
) -> set[tuple[date, int]]:
    """Identify ``(period_end, known_at)`` points in ``direct_eps_fq`` not covered by ``derived_eps_fq``."""
    if not direct_eps_fq:
        return set()
    derived_earliest_by_end: dict[date, int] = {}
    for dp in derived_eps_fq:
        prev = derived_earliest_by_end.get(dp.period_end)
        if prev is None or dp.known_at < prev:
            derived_earliest_by_end[dp.period_end] = dp.known_at
    out: set[tuple[date, int]] = set()
    for pt in direct_eps_fq:
        cov_ts = derived_earliest_by_end.get(pt.period_end)
        if cov_ts is None or pt.known_at < cov_ts:
            out.add((pt.period_end, pt.known_at))
    return out


def encode_eps_quarter_base(
    points: list[DerivedPoint],
    *,
    direct_ytd_keys: set[tuple[date, int]] | None = None,
) -> list[dict[str, Any]]:
    """Serialize lightweight per-period EPS base entries for merge/read-time ``eps_yoy`` recomputation."""
    out: list[dict[str, Any]] = []
    for pt in points:
        if not math.isfinite(pt.value):
            continue
        entry: dict[str, Any] = {
            "periodEnd": pt.period_end.isoformat(),
            "periodKind": pt.period_kind,
            "value": float(pt.value),
            "currency": pt.currency,
            "unit": pt.unit,
            "knownAt": str(int(pt.known_at)),
            "revision": int(pt.revision),
        }
        if direct_ytd_keys and (pt.period_end, pt.known_at) in direct_ytd_keys:
            entry["source"] = "direct_ytd"
            prev_md = _PREV_QUARTER_END_MD.get(pt.period_end.month)
            if prev_md is not None:
                entry["ytdStart"] = date(pt.period_end.year, prev_md[0], prev_md[1]).isoformat()
        out.append(entry)
    return out


def decode_eps_quarter_base(
    raw_entries: Any,
    *,
    tz_name: str = "UTC",
    splits: list[tuple[date, float, int]] | None = None,
) -> list[DerivedPoint]:
    """Decode ``epsQuarterBase`` entries stored in a financials document back into ``DerivedPoint``s.

    When ``splits`` is supplied, drops any ``source == "direct_ytd"`` entry whose YTD subtraction
    span ``(ytdStart, periodEnd]`` crosses a split ex-date (protecting non-1-RMB par stocks when
    corporate actions arrive after financials were initially fetched).
    """
    if not isinstance(raw_entries, list):
        return []
    split_days = [ex_day for ex_day, ratio, _k in (splits or ()) if abs(ratio - 1.0) > 1e-12]
    out: list[DerivedPoint] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        raw_end = item.get("periodEnd")
        p_end = parse_date(raw_end) if not (isinstance(raw_end, str) and raw_end.isdigit()) else None
        if p_end is None and raw_end is not None:
            try:
                p_end = exchange_date_of_ns(int(raw_end), tz_name)
            except (ValueError, TypeError):
                p_end = None
        if p_end is None:
            continue
        if split_days and item.get("source") == "direct_ytd":
            ytd_start = parse_date(item.get("ytdStart"))
            if ytd_start is None:
                prev_md = _PREV_QUARTER_END_MD.get(p_end.month)
                if prev_md is not None:
                    ytd_start = date(p_end.year, prev_md[0], prev_md[1])
            if ytd_start is not None and any(ytd_start < ex_day <= p_end for ex_day in split_days):
                continue
        val = parse_float(item.get("value"))
        if val is None:
            continue
        try:
            known_at = int(item["knownAt"])
        except (KeyError, ValueError, TypeError):
            continue
        out.append(
            DerivedPoint(
                period_end=p_end,
                period_kind=str(item.get("periodKind") or "FQ"),
                value=val,
                known_at=known_at,
                currency=item.get("currency"),
                unit=str(item.get("unit") or "currency/share"),
                revision=int(item.get("revision") or 0),
            )
        )
    return out


def pack_financials_payload(
    standard_series: dict[str, list[DerivedPoint]],
    raw_rows: list[dict[str, Any]],
    tz_name: str,
    *,
    meta: dict[str, Any],
    eps_quarter_base: list[DerivedPoint] | None = None,
    direct_ytd_keys: set[tuple[date, int]] | None = None,
    replace_rows: bool = False,
) -> ResearchPayload:
    """Pack canonical standard series, optional ``epsQuarterBase``, and raw rows into ``ResearchPayload``."""
    out_rows: list[dict[str, Any]] = []
    for metric_name, pts in standard_series.items():
        if pts:
            out_rows.extend(derived_points_to_rows(metric_name, pts, tz_name, scope="standard"))
    if raw_rows:
        out_rows.extend(raw_rows)
    full_meta = {"canonicalVersion": CANONICAL_VERSION, **meta}
    if eps_quarter_base:
        full_meta["epsQuarterBase"] = encode_eps_quarter_base(
            eps_quarter_base, direct_ytd_keys=direct_ytd_keys
        )
    return ResearchPayload(rows=out_rows, meta=full_meta, replace_rows=replace_rows)


__all__ = [
    "DeferredSharesWriter",
    "compute_standard_ratios",
    "decode_eps_quarter_base",
    "derive_safe_direct_eps",
    "direct_ytd_fallback_keys",
    "encode_eps_quarter_base",
    "listed_date_in_tz",
    "local_split_ratios",
    "local_splits",
    "pack_financials_payload",
    "parse_float",
    "validate_par_value_shares",
]
