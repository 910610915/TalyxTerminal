"""Sharadar (Nasdaq Data Link, paid): US daily prices, SF1 fundamentals, and unadjusted shares (incl. delisted).

- ``datatables/SHARADAR/SEP`` answers daily OHLCV rows ``ticker, date, open, high, low, close, volume,
  closeadj, closeunadj, lastupdated`` (10,000 rows/page, ``qopts.cursor_id`` to continue). Prices and
  volume are split-adjusted; Market un-adjusts each row by ``closeunadj / close`` before storing.
- ``datatables/SHARADAR/SF1`` answers canonical as-reported fundamentals (``ARQ``, ``ART``, ``ARY``)
  using ``datekey`` as strict PIT ``knownAt`` (America/New_York EOD ``23:59:59.999999999``; NEVER
  ``lastupdated``) and ``reportperiod`` as ``periodEnd``.
- Double-factor unadjustment: ``sharefactor`` is Sharadar's ADR/multi-class multiplier (``1.0`` for
  standard US equities), while ``sharesbas`` / ``shareswa`` / ``shareswadil`` / ``epsdil`` are
  retroactively split-adjusted to the latest date. Using ``S_after(reportperiod)`` from
  ``SHARADAR/ACTIONS`` (``action="split"``, fallback local Market ``actions``):
  ``unadj_traded_shares = (sharesbas * sharefactor) / S_after(reportperiod)`` and
  ``unadj_epsdil = epsdil * S_after(reportperiod)``.
"""

from __future__ import annotations

import math
import time
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from itertools import batched
from typing import Any

import numpy as np
from talyx_sdk.i18n import mark, t

from .. import bars, calendars
from ..common import NS, MarketError, now_ns
from ..financials_norm import (
    DerivedPoint,
    MissingKnownAtTracker,
    ResearchPayload,
    combine_same_period,
    compute_yoy_series,
    format_metric_value,
    local_day_start_ns,
    normalize_currency,
    normalize_known_at_ns,
    overlay_fallback,
    parse_date,
    values_close,
)
from .base import History, MeteredSource, Target, coverage, empty_history, row, rpm_setting
from .fundamentals_common import (
    DeferredSharesWriter,
    compute_standard_ratios,
    local_split_ratios,
    pack_financials_payload,
    parse_float,
)

URL = "https://data.nasdaq.com/api/v3/datatables/SHARADAR"
SCOPE = {"markets": ["US"], "assetClasses": ["equity"]}
NY_TZ = "America/New_York"
_SF1_META_COLS = frozenset({
    "ticker",
    "dimension",
    "calendardate",
    "datekey",
    "reportperiod",
    "lastupdated",
    "currency",
})
_SF1_DIM_PERIOD_KIND = {"ARQ": "FQ", "ART": "TTM", "ARY": "FY"}
_SF1_TICKER_CACHE_TTL_SEC = 86_400.0
_SF1_SHARE_COLS = frozenset({"sharesbas", "shareswa", "shareswadil"})
_SF1_PER_SHARE_COLS = frozenset({"eps", "epsdil", "epsusd", "bvps", "dps", "fcfps", "sps", "tbvps", "price"})
_SF1_RATIO_COLS = frozenset({
    "sharefactor",
    "fxusd",
    "roe",
    "roa",
    "roic",
    "ros",
    "grossmargin",
    "netmargin",
    "ebitdamargin",
    "assetturnover",
    "currentratio",
    "de",
    "pe",
    "pe1",
    "pb",
    "ps",
    "ps1",
    "evebit",
    "evebitda",
    "divyield",
    "payoutratio",
    "taxeff",
})


def _sf1_raw_unit(col: str, ccy: str) -> tuple[str, str | None]:
    col_l = col.lower()
    if col_l in _SF1_SHARE_COLS:
        return "shares", None
    if col_l in _SF1_PER_SHARE_COLS:
        return ("USD/shares" if col_l == "epsusd" else f"{ccy}/shares"), None
    if col_l in _SF1_RATIO_COLS or col_l.endswith(("margin", "ratio", "turnover", "yield", "factor")):
        return "ratio", None
    return ccy, ccy


class SharadarSource(MeteredSource):
    catalog_family = "delisted_listings"
    default_rpm = 200  # 2,000 calls per ten minutes with a free Nasdaq Data Link key
    id = "sharadar"
    research_requests_per_instrument: dict[str, int] = {"financials": 2, "shares": 2}
    research_seconds_per_instrument: dict[str, float] = {"financials": 0.4, "shares": 0.3}
    research_pit_flags: dict[str, tuple[bool, bool]] = {"financials": (True, False), "shares": (True, False)}
    descriptor = {
        "name": "Sharadar (Nasdaq Data Link)",
        "sourceIds": ["sharadar"],
        "kinds": ["bars", "listings", "financials", "shares"],
        "assetClasses": ["equity"],
        "credentials": "required",
        "paid": True,
        "supports": ["history", "catalog", "research"],
        "settings": [
            rpm_setting(200),
            {
                "name": "apiKey",
                "label": mark("Nasdaq Data Link API key"),
                "type": "string",
                "secret": True,
                "required": True,
            },
        ],
    }
    secret_settings = ("apiKey",)

    def __init__(self, market):
        super().__init__(market)
        self._sf1_permaticker_cache: dict[str, tuple[float, str, str | None]] = {}
        self._sf1_ticker_cache: dict[str, tuple[float, str, str | None]] = {}
        self._shares_writer = DeferredSharesWriter(market, "sharadar")

    async def close(self) -> None:
        self._sf1_permaticker_cache.clear()
        self._sf1_ticker_cache.clear()

    async def describe(self, source_id: str) -> dict:
        fin_pit, fin_stat = self.research_pit_flags["financials"]
        sh_pit, sh_stat = self.research_pit_flags["shares"]
        return coverage(
            [
                row(SCOPE, "bars", [("1d", "1998-01-02", 10000)], delisted=True),
                row(SCOPE, "listings", delisted=True),
                row(
                    SCOPE,
                    "financials",
                    [("1d", "1998-01-02", 10000)],
                    delisted=True,
                    point_in_time=fin_pit,
                    statutory_lag=fin_stat,
                    completeness="full",
                ),
                row(
                    SCOPE,
                    "shares",
                    [("1d", "1998-01-02", 10000)],
                    delisted=True,
                    point_in_time=sh_pit,
                    statutory_lag=sh_stat,
                    completeness="full",
                ),
            ],
            concurrency=1,
            rpm=self.rpm,
            plan="SEP daily prices & SF1 financials",
        )

    async def _page(self, table, params, cursor=None):
        key = await self.secret(self.id, "apiKey")
        if not key:
            raise MarketError("unauthorized", t("Sharadar needs a Nasdaq Data Link API key"), source_id=self.id)
        params = {**params, "api_key": key}
        if cursor:
            params["qopts.cursor_id"] = cursor
        data = await self.request(self.egress.json, f"{URL}/{table}.json", params=params, timeout=60)
        answer = data["datatable"]
        return [c["name"] for c in answer["columns"]], answer["data"], data["meta"]["next_cursor_id"]

    async def catalog(self, source_id, scope, environment, cursor):
        columns = "ticker,permaticker,name,isdelisted,firstpricedate,lastpricedate,relatedtickers"
        fields, rows, following = await self._page("TICKERS", {"table": "SEP", "qopts.columns": columns}, cursor)
        tickers = [dict(zip(fields, values, strict=True)) for values in rows if values[fields.index("isdelisted")] == "Y"]
        changes = defaultdict(list)
        for group in batched((item["ticker"] for item in tickers if item.get("relatedtickers")), 100):
            page = None
            while True:
                fields, values, page = await self._page("ACTIONS", {"action": "tickerchangefrom",
                                                        "ticker": ",".join(group)}, page)
                for value in values:
                    action = dict(zip(fields, value, strict=True))
                    changes[action["ticker"]].append((action["date"], action["contraticker"]))
                if not page:
                    break
        candidates = []
        for item in tickers:
            first, last = item["firstpricedate"], item["lastpricedate"]
            if not first or not last:
                continue
            # Nasdaq's SEP symbols are name-adjusted. Recycled exchange codes carry a numeric suffix.
            ticker = item["ticker"]
            until = (date.fromisoformat(last) + timedelta(days=1)).isoformat()
            begin = first
            for stop, symbol in [*sorted(changes[ticker]), (until, ticker)]:
                if stop <= begin or stop > until:
                    continue
                candidates.append({"type": "listing", "market": "US", "code": symbol.rstrip("0123456789"),
                                   "name": item["name"], "assetClass": "equity", "currency": "USD",
                                   "calendarId": "XNYS", "sourceKey": str(item["permaticker"]),
                                   "listedFrom": first, "delistedAt": until,
                                   "codeFrom": begin, "codeUntil": stop})
                begin = stop
        date_fields = ("listedFrom", "delistedAt", "codeFrom", "codeUntil")
        days = sorted({item[field] for item in candidates for field in date_fields})
        stamps = calendars.local_midnight("XNYS", np.array(days, dtype="datetime64[D]"))
        midnights = dict(zip(days, map(str, stamps), strict=True))
        for item in candidates:
            for field in date_fields:
                item[field] = midnights[item[field]]
        return candidates, following

    async def history(self, source_id: str, target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int,
                      archive: tuple[str, int] | None = None) -> History:
        if kind != "bars" or timeframe != "1d":
            raise MarketError("unsupported", t("Sharadar gives daily bars only (asked {kind} {timeframe})", kind=kind, timeframe=timeframe),
                              source_id=self.id)
        stop = min(end, now_ns())
        if stop <= start:
            return empty_history("source_has_none")
        calendar = target.instrument["calendarId"]
        ticker = target.code_at(start)
        permanent = target.source_key
        if permanent:
            fields, rows, _ = await self._page("TICKERS", {"table": "SEP", "permaticker": permanent,
                                                           "qopts.columns": "ticker,permaticker"})
            ticker = next((r[fields.index("ticker")] for r in rows
                           if str(r[fields.index("permaticker")]) == permanent), None)
            if ticker is None:
                return empty_history("source_has_none")
        params = {"ticker": ticker, "date.gte": _day(start, calendar), "date.lte": _day(stop - 1, calendar)}
        rows: list[list] = []
        cursor = None
        while True:
            columns_meta, page, cursor = await self._page("SEP", params, cursor)
            rows.extend(page)
            if not cursor:
                break
        columns = bars.window(_columns(columns_meta, rows, calendar), start, end)
        history = History(columns)
        if not bars.length(columns):
            history.empty_reason = "source_has_none"
        return history

    # ── SF1 fundamentals & unadjusted shares ────────────────────────────────

    async def _resolve_sf1_ticker(self, target: Target) -> tuple[str | None, str | None]:
        """Resolve Sharadar SF1 ticker & functional reporting currency with 24h TTL caching.

        ``SHARADAR/SF1`` does not carry a ``currency`` column; reporting currency lives in
        ``SHARADAR/TICKERS`` (``table="SF1"``), so both delisted (``permaticker``) and active
        stocks (including foreign ADRs such as BABA/TSM/ASML) resolve their currency there.
        """
        now_mono = time.monotonic()
        permanent = target.source_key
        if permanent:
            cached = self._sf1_permaticker_cache.get(str(permanent))
            if cached is not None and (now_mono - cached[0]) < _SF1_TICKER_CACHE_TTL_SEC:
                return cached[1], cached[2]
            fields, rows, _ = await self._page(
                "TICKERS",
                {
                    "table": "SF1",
                    "permaticker": permanent,
                    "qopts.columns": "ticker,permaticker,currency",
                },
            )
            idx_t = fields.index("ticker") if "ticker" in fields else -1
            idx_p = fields.index("permaticker") if "permaticker" in fields else -1
            idx_c = fields.index("currency") if "currency" in fields else -1
            if idx_t >= 0 and idx_p >= 0:
                for item in rows:
                    if str(item[idx_p]) == str(permanent):
                        ticker = str(item[idx_t])
                        ccy = normalize_currency(item[idx_c]) if idx_c >= 0 else None
                        self._sf1_permaticker_cache[str(permanent)] = (now_mono, ticker, ccy)
                        return ticker, ccy
            return None, None

        code = target.code_at().strip().upper()
        cached_active = self._sf1_ticker_cache.get(code)
        if cached_active is not None and (now_mono - cached_active[0]) < _SF1_TICKER_CACHE_TTL_SEC:
            return cached_active[1], cached_active[2]
        candidates = [code]
        if "-" in code:
            dotted = code.replace("-", ".")
            if dotted not in candidates:
                candidates.append(dotted)
        for cand in candidates:
            try:
                fields, rows, _ = await self._page(
                    "TICKERS",
                    {
                        "table": "SF1",
                        "ticker": cand,
                        "qopts.columns": "ticker,permaticker,currency",
                    },
                )
            except MarketError as exc:
                if exc.code in ("no_data", "not_found"):
                    continue
                raise
            idx_t = fields.index("ticker") if "ticker" in fields else -1
            idx_c = fields.index("currency") if "currency" in fields else -1
            if idx_t >= 0:
                for item in rows:
                    row_ticker = str(item[idx_t]).strip()
                    if row_ticker.upper() == cand:
                        ccy = normalize_currency(item[idx_c]) if idx_c >= 0 else None
                        self._sf1_ticker_cache[code] = (now_mono, row_ticker, ccy)
                        return row_ticker, ccy
        return code, None

    async def _fetch_splits(self, ticker: str, instrument_id: str) -> list[tuple[date, float]]:
        splits: list[tuple[date, float]] = []
        cursor = None
        try:
            while True:
                fields, page, cursor = await self._page(
                    "ACTIONS",
                    {"ticker": ticker, "action": "split"},
                    cursor,
                )
                if "date" in fields and "value" in fields:
                    i_date = fields.index("date")
                    i_val = fields.index("value")
                    for item in page:
                        ex_day = parse_date(item[i_date])
                        ratio = parse_float(item[i_val])
                        if ex_day is not None and ratio is not None and ratio > 0.0 and abs(ratio - 1.0) > 1e-12:
                            splits.append((ex_day, ratio))
                if not cursor:
                    break
        except MarketError as exc:
            if exc.code not in ("no_data", "not_found"):
                raise
        if splits:
            return splits
        return local_split_ratios(self.market, instrument_id, NY_TZ)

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
        ticker, ticker_currency = await self._resolve_sf1_ticker(target)
        if ticker is None:
            raise MarketError(
                "no_data",
                t("{Source} has no data for this symbol", Source=self.descriptor["name"]),
                source_id=source_id,
            )
        dims = "ARQ,ART,ARY" if kind == "financials" else "ARQ,ARY"
        sf1_fields: list[str] = []
        sf1_rows: list[list[Any]] = []
        cursor = None
        while True:
            page_fields, page_rows, cursor = await self._page(
                "SF1",
                {"ticker": ticker, "dimension": dims},
                cursor,
            )
            if page_fields:
                sf1_fields = page_fields
            sf1_rows.extend(page_rows)
            if not cursor:
                break
        splits = await self._fetch_splits(ticker, target.instrument["instrumentId"])
        if kind == "shares":
            return parse_sharadar_shares(sf1_fields, sf1_rows, splits=splits)
        sh_payload = parse_sharadar_shares(sf1_fields, sf1_rows, splits=splits)
        await self._shares_writer.commit(target.instrument["instrumentId"], sh_payload.rows, meta=sh_payload.meta)
        return parse_sharadar_sf1(
            sf1_fields,
            sf1_rows,
            splits=splits,
            default_currency=ticker_currency or "USD",
        )


def split_factor_after(report_period: date, splits: list[tuple[date, float]] | None) -> float:
    """Cumulative split multiplier for all splits with ``ex_date > report_period``."""
    if not splits:
        return 1.0
    factor = 1.0
    for ex_day, ratio in splits:
        if ex_day > report_period and math.isfinite(ratio) and ratio > 0.0:
            factor *= ratio
    return factor


def unadjusted_traded_shares(
    sharesbas: float | None,
    sharefactor: float | None,
    report_period: date,
    splits: list[tuple[date, float]] | None,
) -> float | None:
    """Restore point-in-time traded share count: ``(sharesbas * sharefactor) / S_after(reportperiod)``."""
    if sharesbas is None or not math.isfinite(sharesbas) or sharesbas <= 0.0:
        return None
    sf = 1.0 if sharefactor is None else sharefactor
    if not math.isfinite(sf) or sf <= 0.0:
        return None
    s_after = split_factor_after(report_period, splits)
    if s_after <= 0.0:
        return None
    return (sharesbas * sf) / s_after


def _parse_sf1_records(
    fields: list[str],
    rows: list[list[Any]],
    *,
    allowed_dims: frozenset[str],
    default_currency: str,
    missing_known: MissingKnownAtTracker,
) -> list[tuple[str, date, int, str, dict[str, Any]]]:
    """Convert raw SF1 rows to ``(dimension, period_end, known_at_ns, currency, row_dict)``."""
    out: list[tuple[str, date, int, str, dict[str, Any]]] = []
    for raw in rows:
        item = dict(zip(fields, raw, strict=True))
        dim = str(item.get("dimension") or "").strip().upper()
        if dim not in allowed_dims:
            continue
        period_end = parse_date(item.get("reportperiod"))
        if period_end is None:
            continue
        # Strictly use datekey (America/New_York EOD 23:59:59.999999999); NEVER lastupdated!
        known_at = normalize_known_at_ns(item.get("datekey"), NY_TZ)
        if known_at is None:
            missing_known.record(f"sharadar:{dim}@{period_end.isoformat()}")
            continue
        ccy = normalize_currency(item.get("currency")) or default_currency
        out.append((dim, period_end, known_at, ccy, item))
    out.sort(key=lambda rec: (rec[1], rec[2], rec[0], str(rec[4].get("lastupdated") or "")))
    return out


def parse_sharadar_shares(
    fields: list[str],
    rows: list[list[Any]],
    *,
    splits: list[tuple[date, float]] | None = None,
) -> ResearchPayload:
    """Parse Sharadar SF1 rows into unadjusted PIT ``shares`` rows via ``(sharesbas * sharefactor) / S_after``."""
    missing_known = MissingKnownAtTracker()
    records = _parse_sf1_records(
        fields,
        rows,
        allowed_dims=frozenset({"ARQ", "ARY"}),
        default_currency="USD",
        missing_known=missing_known,
    )
    arq_ends = {
        p_end
        for dim, p_end, _k, _c, item in records
        if dim == "ARQ" and (sb := parse_float(item.get("sharesbas"))) is not None and sb > 0.0
    }
    by_end: dict[date, list[tuple[int, float]]] = defaultdict(list)
    for dim, p_end, known_at, _ccy, item in records:
        if dim == "ARY" and p_end in arq_ends:
            continue
        unadj = unadjusted_traded_shares(
            parse_float(item.get("sharesbas")),
            parse_float(item.get("sharefactor")),
            p_end,
            splits,
        )
        if unadj is None or unadj <= 0.0:
            continue
        by_end[p_end].append((known_at, unadj))

    out: list[dict[str, Any]] = []
    for p_end in sorted(by_end):
        entries = sorted(by_end[p_end], key=lambda pair: pair[0])
        kept: list[tuple[int, float]] = []
        for known_at, val in entries:
            if kept and kept[-1][0] == known_at:
                kept[-1] = (known_at, val)
            elif not kept or not values_close(val, kept[-1][1]):
                kept.append((known_at, val))
        day_str = str(local_day_start_ns(p_end, NY_TZ))
        for known_at, val in kept:
            out.append({
                "date": day_str,
                "shares": str(int(round(val))),
                "kind": "outstanding",
                "knownAt": str(known_at),
            })
    return ResearchPayload(
        rows=out,
        meta={
            "pointInTime": True,
            "statutoryLag": False,
            "filingDateMode": "strict",
            "droppedMissingKnownAt": missing_known.to_dict(),
        },
    )


def _sf1_metric_series(
    records: list[tuple[str, date, int, str, dict[str, Any]]],
    *,
    dim: str,
    period_kind: str,
    extractor,
    unit_fn=None,
    currency_mode: str = "ccy",
) -> list[DerivedPoint]:
    by_end: dict[date, list[tuple[int, float, str | None, str]]] = defaultdict(list)
    for r_dim, p_end, known_at, ccy, item in records:
        if r_dim != dim:
            continue
        val = extractor(p_end, item)
        if val is None or not math.isfinite(val):
            continue
        out_ccy = ccy if currency_mode == "ccy" else None
        out_unit = unit_fn(ccy) if unit_fn is not None else (ccy if out_ccy else "ratio")
        by_end[p_end].append((known_at, val, out_ccy, out_unit))

    out: list[DerivedPoint] = []
    for p_end in sorted(by_end):
        entries = sorted(by_end[p_end], key=lambda e: e[0])
        collapsed: list[tuple[int, float, str | None, str]] = []
        for entry in entries:
            if collapsed and collapsed[-1][0] == entry[0]:
                collapsed[-1] = entry
            else:
                collapsed.append(entry)
        kept: list[DerivedPoint] = []
        for known_at, val, out_ccy, out_unit in collapsed:
            if not kept:
                kept.append(DerivedPoint(p_end, period_kind, val, known_at, out_ccy, out_unit, 0))
            elif not values_close(val, kept[-1].value):
                kept.append(
                    DerivedPoint(p_end, period_kind, val, known_at, out_ccy, out_unit, kept[-1].revision + 1)
                )
        out.extend(kept)
    return out


def parse_sharadar_sf1(
    fields: list[str],
    rows: list[list[Any]],
    *,
    splits: list[tuple[date, float]] | None = None,
    default_currency: str = "USD",
) -> ResearchPayload:
    """Parse Sharadar SF1 (``ARQ``/``ART``/``ARY``) into canonical 29-metric standard rows + raw rows."""
    missing_known = MissingKnownAtTracker()
    records = _parse_sf1_records(
        fields,
        rows,
        allowed_dims=frozenset({"ARQ", "ART", "ARY"}),
        default_currency=default_currency,
        missing_known=missing_known,
    )
    seen_dims = {r[0] for r in records}
    is_annual_only = bool(seen_dims) and not (seen_dims & {"ARQ", "ART"})
    reporting_cadence = "annual" if is_annual_only else "quarterly"
    func_currency = records[-1][3] if records else default_currency

    def _ttm(col: str, *, transform=None, unit_fn=None) -> list[DerivedPoint]:
        def _ext(p_end: date, item: dict[str, Any]) -> float | None:
            v = parse_float(item.get(col))
            if v is None:
                return None
            return transform(p_end, v) if transform is not None else v

        art = _sf1_metric_series(records, dim="ART", period_kind="TTM", extractor=_ext, unit_fn=unit_fn)
        ary = _sf1_metric_series(records, dim="ARY", period_kind="TTM", extractor=_ext, unit_fn=unit_fn)
        return overlay_fallback(art, ary)

    def _mrq(col: str) -> list[DerivedPoint]:
        def _ext(_p_end: date, item: dict[str, Any]) -> float | None:
            return parse_float(item.get(col))

        arq = _sf1_metric_series(records, dim="ARQ", period_kind="MRQ", extractor=_ext)
        ary = _sf1_metric_series(records, dim="ARY", period_kind="MRQ", extractor=_ext)
        return overlay_fallback(arq, ary)

    # ── 1. Flow metrics (TTM & FQ) ───────────────────────────────────────────
    revenue_ttm = _ttm("revenue")
    revenue_fq = _sf1_metric_series(records, dim="ARQ", period_kind="FQ", extractor=lambda _p, it: parse_float(it.get("revenue")))
    gross_profit_ttm = _ttm("gp")
    operating_income_ttm = _ttm("opinc")
    ebitda_ttm = _ttm("ebitda")
    net_income_ttm = _ttm("netinccmn")
    net_income_fq = _sf1_metric_series(records, dim="ARQ", period_kind="FQ", extractor=lambda _p, it: parse_float(it.get("netinccmn")))
    eps_ttm = _ttm(
        "epsdil",
        transform=lambda p_end, v: v * split_factor_after(p_end, splits),
        unit_fn=lambda ccy: f"{ccy}/shares",
    )
    ocf_ttm = _ttm("ncfo")
    fcf_ttm = _ttm("fcf")
    rd_expense_ttm = _ttm("rnd", transform=lambda _p, v: abs(v))
    dividends_paid_ttm = _ttm("ncfdiv", transform=lambda _p, v: max(-v, 0.0))

    # ── 2. YoY growth (computed from ARQ; fallback ARY for annual-only issuers)
    yoy_dim = "ARY" if is_annual_only else "ARQ"
    yoy_kind = "FY" if is_annual_only else "FQ"
    rev_yoy_base = (
        _sf1_metric_series(records, dim=yoy_dim, period_kind=yoy_kind, extractor=lambda _p, it: parse_float(it.get("revenue")))
        if is_annual_only
        else revenue_fq
    )
    ni_yoy_base = (
        _sf1_metric_series(records, dim=yoy_dim, period_kind=yoy_kind, extractor=lambda _p, it: parse_float(it.get("netinccmn")))
        if is_annual_only
        else net_income_fq
    )
    # Sharadar SF1 epsdil is already retroactively split-adjusted across every period to one
    # consistent basis -> compute YoY directly with splits=None (and intentionally omit
    # epsQuarterBase so storage.recompute_eps_yoy_rows never double-divides by local_splits).
    epsdil_yoy_base = _sf1_metric_series(
        records,
        dim=yoy_dim,
        period_kind=yoy_kind,
        extractor=lambda _p, it: parse_float(it.get("epsdil")),
        unit_fn=lambda ccy: f"{ccy}/shares",
    )
    revenue_yoy = compute_yoy_series(rev_yoy_base, period_kind=yoy_kind, require_positive_prior=True)
    net_income_yoy = compute_yoy_series(ni_yoy_base, period_kind=yoy_kind, require_positive_prior=True)
    eps_yoy = compute_yoy_series(epsdil_yoy_base, period_kind=yoy_kind, require_positive_prior=True, splits=None)

    # ── 3. Balance sheet (MRQ) ───────────────────────────────────────────────
    total_assets_mrq = _mrq("assets")
    total_liabilities_mrq = _mrq("liabilities")
    book_value_mrq = _mrq("equity")
    cash_mrq = _mrq("cashneq")
    debt_mrq = _mrq("debt")
    net_debt_mrq = combine_same_period(debt_mrq, cash_mrq, lambda d, c: d - c, period_kind="MRQ")
    assetsc_mrq = _mrq("assetsc")
    liabilitiesc_mrq = _mrq("liabilitiesc")

    # ── 4. Pure accounting ratios ────────────────────────────────────────────
    ratios = compute_standard_ratios(
        revenue_ttm=revenue_ttm,
        gross_profit_ttm=gross_profit_ttm,
        operating_income_ttm=operating_income_ttm,
        net_income_ttm=net_income_ttm,
        rd_expense_ttm=rd_expense_ttm,
        total_assets_mrq=total_assets_mrq,
        total_liabilities_mrq=total_liabilities_mrq,
        book_value_mrq=book_value_mrq,
        current_assets_mrq=assetsc_mrq,
        current_liabilities_mrq=liabilitiesc_mrq,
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

    # ── 5. Deduplicated numeric raw rows (raw:sharadar:<col>) ────────────────
    raw_rows: list[dict[str, Any]] = []
    raw_groups: dict[tuple[str, date, str], list[tuple[int, float, str]]] = defaultdict(list)
    for dim, p_end, known_at, ccy, item in records:
        p_kind = _SF1_DIM_PERIOD_KIND[dim]
        for col, raw_val in item.items():
            if col in _SF1_META_COLS:
                continue
            val = parse_float(raw_val)
            if val is None:
                continue
            raw_groups[(col, p_end, p_kind)].append((known_at, val, ccy))

    for (col, p_end, p_kind) in sorted(raw_groups):
        entries = sorted(raw_groups[(col, p_end, p_kind)], key=lambda e: e[0])
        collapsed: list[tuple[int, float, str]] = []
        for entry in entries:
            if collapsed and collapsed[-1][0] == entry[0]:
                collapsed[-1] = entry
            else:
                collapsed.append(entry)
        kept_vals: list[tuple[int, float, str, int]] = []
        for known_at, val, ccy in collapsed:
            if not kept_vals:
                kept_vals.append((known_at, val, ccy, 0))
            elif not values_close(val, kept_vals[-1][1]):
                kept_vals.append((known_at, val, ccy, kept_vals[-1][3] + 1))
        p_end_ns = str(local_day_start_ns(p_end, NY_TZ))
        for known_at, val, ccy, rev in kept_vals:
            raw_unit, raw_ccy = _sf1_raw_unit(col, ccy)
            raw_rows.append({
                "metric": f"raw:sharadar:{col}",
                "periodEnd": p_end_ns,
                "periodKind": p_kind,
                "value": format_metric_value(val),
                "unit": raw_unit,
                "currency": raw_ccy,
                "knownAt": str(known_at),
                "revision": rev,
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
            "adrGuard": False,
            "droppedMissingKnownAt": missing_known.to_dict(),
        },
    )


def _columns(names: list[str], rows: list[list], calendar: str) -> bars.Columns:
    if not rows:
        return bars.empty()
    index = {name: names.index(name) for name in ("date", "open", "high", "low", "close", "volume", "closeunadj")}
    days = np.asarray([np.datetime64(r[index["date"]], "D") for r in rows])
    opens, closes = calendars.daily_times(calendar, days)

    def column(name):
        return np.asarray([np.nan if r[index[name]] is None else float(r[index[name]]) for r in rows], dtype=np.float64)

    close, raw = column("close"), column("closeunadj")
    factor = np.where((close > 0) & ~np.isnan(raw), raw / np.where(close > 0, close, 1.0), 1.0)
    result = {"time": opens, "close_time": closes}
    for name in ("open", "high", "low"):
        result[name] = np.round(column(name) * factor, 4)
    result["close"] = np.where(np.isnan(raw), close, raw)
    result["volume"] = np.round(column("volume") / factor, 0)
    return bars.sort_unique(result)


def _day(moment: int, calendar: str) -> str:
    day = calendars.trading_day(calendar, np.asarray([moment], dtype=np.int64))[0]
    return str(day) if day is not None else datetime.fromtimestamp(moment // NS, UTC).date().isoformat()
