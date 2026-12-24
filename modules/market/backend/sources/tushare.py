"""Tushare Pro: A-share daily bars, shares, index weights, and PIT consolidated financials.

Every call is one HTTP POST to ``api.tushare.pro`` naming the API, the user's token and
parameters; answers are ``{code, msg, data: {fields, items}}``. The free tier (120
points) defaults to 50 requests a minute for unadjusted daily bars (``daily``);
``daily`` by ``trade_date`` gives every stock that traded that day. Volume is in lots of
100 shares and amount in thousands of yuan; Market stores shares. A token without the
points an API needs answers code 40203 with the reason in words: the source is then
set aside for that data kind until its settings change or it reconnects.

Financials use the 4 consolidated tables ``income``, ``balancesheet``, ``cashflow``
(``report_type="1"``) and ``fina_indicator``, preserving restatements via ``update_flag``
with exchange-local ``Asia/Shanghai`` end-of-day ``knownAt`` (``23:59:59.999999999``).
"""

from __future__ import annotations

import math
import time
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import numpy as np
from talyx_sdk.i18n import mark, t

from .. import bars, calendars
from ..common import DAY_NS, NS, MarketError, now_ns
from ..financials_norm import (
    DerivedPoint,
    MissingKnownAtTracker,
    ResearchPayload,
    YtdPoint,
    combine_same_period,
    compute_yoy_series,
    derive_ytd_series,
    format_metric_value,
    local_day_end_ns,
    local_day_start_ns,
    overlay_fallback,
    parse_date,
    values_close,
)
from .baostock import day_ns
from .base import History, MeteredSource, Target, coverage, empty_history, row, rpm_setting
from .fundamentals_common import (
    compute_standard_ratios,
    derive_safe_direct_eps,
    direct_ytd_fallback_keys,
    local_splits,
    pack_financials_payload,
    parse_float,
    validate_par_value_shares,
)
from .indices import CN_INDICES

URL = "https://api.tushare.pro"
CALENDAR = "XSHG"
SH_TZ = "Asia/Shanghai"
SCOPE = {"markets": ["CN"], "assetClasses": ["equity"]}
_SPAN_DAYS = 365 * 20  # 6,000 rows a request at most; twenty years of trading days stay below it
_FINANCIAL_COMP_TYPES = frozenset({"2", "3", "4"})
_QUARTER_BY_MONTH = {3: 1, 6: 2, 9: 3, 12: 4}
_TUSHARE_META_COLS = frozenset({
    "ts_code",
    "ann_date",
    "f_ann_date",
    "end_date",
    "report_type",
    "comp_type",
    "end_type",
    "update_flag",
})
_TUSHARE_DATA_KIND_BY_API = {
    "daily": "bars",
    "index_weight": "weights",
    "daily_basic": "shares",
    "income": "financials",
    "balancesheet": "financials",
    "cashflow": "financials",
    "fina_indicator": "financials",
}
# Real Tushare Pro ``fina_indicator`` omits ``update_flag`` unless requested explicitly in ``fields``.
_FINA_INDICATOR_FIELDS = (
    "ts_code,ann_date,end_date,eps,dt_eps,total_revenue_ps,revenue_ps,capital_rese_ps,"
    "surplus_rese_ps,undist_profit_ps,extra_item,profit_dedt,gross_margin,current_ratio,"
    "quick_ratio,cash_ratio,ar_turn,ca_turn,fa_turn,assets_turn,op_income,ebit,ebitda,"
    "fcff,fcfe,current_exint,noncurrent_exint,interestdebt,netdebt,tangible_asset,"
    "working_capital,networking_capital,invest_capital,retained_earnings,diluted2_eps,"
    "bps,ocfps,retainedps,cfps,ebit_ps,fcff_ps,fcfe_ps,netprofit_margin,grossprofit_margin,"
    "cogs_of_sales,expense_of_sales,profit_to_gr,saleexp_to_gr,adminexp_of_gr,finaexp_of_gr,"
    "impai_ttm,gc_of_gr,op_of_gr,ebit_of_gr,roe,roe_waa,roe_dt,roa,npta,roic,roe_yearly,"
    "roa2_yearly,debt_to_assets,assets_to_eqt,dp_assets_to_eqt,ca_to_assets,nca_to_assets,"
    "tbassets_to_totalassets,int_to_talcap,eqt_to_talcapital,currentdebt_to_debt,"
    "longdeb_to_debt,ocf_to_shortdebt,debt_to_eqt,eqt_to_debt,eqt_to_interestdebt,"
    "tangibleasset_to_debt,tangasset_to_intdebt,tangibleasset_to_netdebt,ocf_to_debt,"
    "ocf_to_interestdebt,ocf_to_netdebt,ebit_to_interest,longdebt_to_workingcapital,"
    "ebitda_to_debt,turn_days,roa_yearly,roa_dp,fixed_assets,profit_to_op,"
    "q_saleexp_to_gr,q_gc_to_gr,q_roe,q_dt_roe,q_npta,q_ocf_to_sales,"
    "basic_eps_yoy,dt_eps_yoy,cfps_yoy,op_yoy,ebt_yoy,netprofit_yoy,dt_netprofit_yoy,"
    "ocf_yoy,roe_yoy,bps_yoy,assets_yoy,eqt_yoy,tr_yoy,or_yoy,q_sales_yoy,q_op_yoy,"
    "equity_yoy,update_flag"
)
_TS_SHARE_COLS = frozenset({"total_share", "float_share", "free_share"})
_TS_PER_SHARE_COLS = frozenset({
    "eps",
    "dt_eps",
    "basic_eps",
    "diluted_eps",
    "diluted2_eps",
    "bps",
    "ocfps",
    "cfps",
    "retainedps",
    "q_eps",
})
_TS_FI_MONETARY_COLS = frozenset({
    "extra_item",
    "profit_dedt",
    "gross_margin",
    "op_income",
    "ebit",
    "ebitda",
    "fcff",
    "fcfe",
    "current_exint",
    "noncurrent_exint",
    "interestdebt",
    "netdebt",
    "tangible_asset",
    "working_capital",
    "networking_capital",
    "invest_capital",
    "retained_earnings",
    "fixed_assets",
    "rd_exp",
})


def _tushare_raw_unit(table_name: str, col: str) -> tuple[str, str | None]:
    col_l = col.lower()
    if col_l in _TS_SHARE_COLS:
        return "shares", None
    if col_l in _TS_PER_SHARE_COLS or col_l.endswith(("_eps", "_ps")):
        return "CNY/shares", None
    if col_l == "turn_days" or col_l.endswith("_days"):
        return "days", None
    if table_name == "fina_indicator":
        if col_l in _TS_FI_MONETARY_COLS:
            return "CNY", "CNY"
        return "ratio", None
    if (
        "_ratio" in col_l
        or "_yoy" in col_l
        or "_qoq" in col_l
        or "_to_" in col_l
        or "_of_" in col_l
        or "_turn" in col_l
        or "margin" in col_l
        or col_l.endswith(("_pct", "_rate"))
    ):
        return "ratio", None
    return "CNY", "CNY"


class TushareSource(MeteredSource):
    default_rpm = 50
    estimated_rows_per_sec = 12_000.0
    # 4 base statements + ~1 average fina_indicator pagination call (4-7 reqs; >= 6.0s @ default rpm=50).
    research_requests_per_instrument: dict[str, int] = {"financials": 5}
    research_seconds_per_instrument: dict[str, float] = {"financials": 2.0}
    research_requests_per_part: dict[str, int] = {"shares": 1, "weights": 1}
    research_seconds_per_part: dict[str, float] = {"shares": 0.4, "weights": 0.4}
    research_pit_flags: dict[str, tuple[bool, bool]] = {"financials": (True, False), "shares": (True, False)}
    id = "tushare"
    descriptor = {
        "name": "Tushare Pro",
        "sourceIds": ["tushare"],
        "kinds": ["bars", "weights", "shares", "financials"],
        "assetClasses": ["equity", "index"],
        "credentials": "required",
        "paid": True,
        "supports": ["history", "bulk", "research"],
        "settings": [
            rpm_setting(50),
            {"name": "token", "label": mark("Tushare token"), "type": "string", "secret": True, "required": True},
        ],
    }
    secret_settings = ("token",)

    async def describe(self, source_id: str) -> dict:
        fin_pit, fin_stat = self.research_pit_flags["financials"]
        sh_pit, sh_stat = self.research_pit_flags["shares"]
        return coverage(
            [
                row(SCOPE, "bars", [("1d", "1990-12-19", 6000)], delisted=True),
                row(SCOPE, "shares", [("1d", "1990-12-19", 6000)], point_in_time=sh_pit, statutory_lag=sh_stat),
                row(
                    SCOPE,
                    "financials",
                    [("1d", "1990-12-19", 6000)],
                    delisted=True,
                    point_in_time=fin_pit,
                    statutory_lag=fin_stat,
                    completeness="full",
                ),
                row({"markets": ["CN"], "assetClasses": ["index"]}, "weights", point_in_time=True),
            ],
            concurrency=2,
            rpm=self.rpm,
            plan="Tushare Pro",
        )

    async def _call(self, api: str, params: dict, fields: str = "") -> tuple[list[str], list[list]]:
        token = await self.secret(self.id, "token")
        if not token:
            raise MarketError("unauthorized", t("Tushare needs a token in its settings"), source_id=self.id)
        data = await self.request(self.egress.json, URL, method="POST",
                                      json_body={"api_name": api, "token": token, "params": params, "fields": fields},
                                      timeout=60)
        code = data.get("code")
        if code not in (0, "0"):
            error = _error(code, str(data.get("msg") or ""))
            if error.code == "forbidden":
                error.details["dataKind"] = _TUSHARE_DATA_KIND_BY_API[api]
            raise error
        body = data.get("data") or {}
        return list(body.get("fields") or []), list(body.get("items") or [])

    async def research(self, source_id: str, target: Target, kind: str) -> ResearchPayload:
        if kind != "financials":
            raise MarketError(
                "unsupported",
                t(
                    "{Source} doesn't provide {kind}",
                    Source=self.descriptor["name"],
                    kind=t(kind.replace("_", " ")),
                ),
                source_id=source_id,
            )
        ts_code = target.code_at()
        inc_fields, inc_items = await self._call("income", {"ts_code": ts_code, "report_type": "1"})
        bs_fields, bs_items = await self._call("balancesheet", {"ts_code": ts_code, "report_type": "1"})
        cf_fields, cf_items = await self._call("cashflow", {"ts_code": ts_code, "report_type": "1"})
        fi_fields, fi_items = await self._fetch_fina_indicator_all(ts_code)
        splits = local_splits(self.market, target.instrument["instrumentId"], SH_TZ)
        return parse_tushare_financials(
            income=(inc_fields, inc_items),
            balancesheet=(bs_fields, bs_items),
            cashflow=(cf_fields, cf_items),
            fina_indicator=(fi_fields, fi_items),
            splits=splits,
        )

    async def _fetch_fina_indicator_all(self, ts_code: str) -> tuple[list[str], list[list]]:
        """Fetch ``fina_indicator`` explicitly requesting ``update_flag`` and paginating past 100 rows."""
        fields, items = await self._call("fina_indicator", {"ts_code": ts_code}, _FINA_INDICATOR_FIELDS)
        if len(items) < 100 or "end_date" not in fields:
            return fields, items
        all_items = list(items)
        idx_end = fields.index("end_date")
        for _page in range(3):
            parsed_dates = [d for row_vals in items if (d := parse_date(row_vals[idx_end])) is not None]
            if not parsed_dates:
                break
            oldest = min(parsed_dates)
            cutoff = (oldest - timedelta(days=1)).strftime("%Y%m%d")
            next_fields, next_items = await self._call(
                "fina_indicator",
                {"ts_code": ts_code, "end_date": cutoff},
                _FINA_INDICATOR_FIELDS,
            )
            if not next_items or next_fields != fields:
                break
            all_items.extend(next_items)
            items = next_items
            if len(next_items) < 100:
                break
        return fields, all_items

    def research_parts(self, source_id, target, kind, start, end):
        if kind not in ("weights", "shares"):
            return None
        if kind == "weights" and target.code_at() not in CN_INDICES:
            raise MarketError("unsupported", t("No index weights for {symbol}", symbol=target.code_at()))
        today = date.fromisoformat(_day(now_ns()))
        last = min(date.fromisoformat(_day((end or now_ns()) - 1)), today)
        floor_ns = day_ns("1990-12-19")
        listed_raw = target.instrument.get("listedFrom")
        listed_ns = int(listed_raw) if listed_raw is not None else None
        req_start_ns = start if start is not None else (listed_ns if listed_ns is not None else now_ns())
        eff_start_ns = max(req_start_ns, listed_ns if listed_ns is not None else floor_ns, floor_ns)
        first = date.fromisoformat(_day(eff_start_ns))
        if start is None and listed_ns is None:
            first = min(first, last)
        begin = first.replace(day=1, month=first.month if kind == "weights" else 1)
        parts = []
        while begin <= last:
            following = ((begin + timedelta(days=32)).replace(day=1) if kind == "weights"
                         else begin.replace(year=begin.year + 1))
            stop = min(following - timedelta(days=1), today)
            parts.append(f"{begin:%Y%m%d}:{stop:%Y%m%d}")
            begin = following
        return parts

    async def research_part(self, source_id, target, kind, part):
        start, end = part.split(":")
        if kind == "shares":
            fields, items = await self._call("daily_basic", {"ts_code": target.code_at(), "start_date": start,
                                                            "end_date": end}, "trade_date,total_share,float_share")
            rows = []
            for values in items:
                item = dict(zip(fields, values, strict=True))
                day = day_ns(date.fromisoformat(item["trade_date"]).isoformat())
                for field, label in (("total_share", "outstanding"), ("float_share", "float")):
                    raw_share = item[field]
                    if raw_share is None or not str(raw_share).strip():
                        continue
                    try:
                        count = int(Decimal(str(raw_share).strip()) * 10000)
                    except (InvalidOperation, ValueError):
                        continue
                    if count > 0:
                        rows.append({"date": str(day), "knownAt": str(day + 17 * 3600 * NS), "kind": label,
                                     "shares": str(count)})
            return rows
        # A month starts with the last published weights of the preceding month.
        begin = date.fromisoformat(start)
        previous = (begin - timedelta(days=1)).replace(day=1)
        fields, items = await self._call("index_weight", {"index_code": CN_INDICES[target.code_at()][1],
                                        "start_date": previous.strftime("%Y%m%d"), "end_date": end})
        snapshots = {}
        for values in items:
            item = dict(zip(fields, values, strict=True))
            snapshots.setdefault(item["trade_date"], []).append(item)
        rows = []
        days = sorted(snapshots)
        for i, day in enumerate(days):
            until = date.fromisoformat(days[i + 1]) if i + 1 < len(days) else date.fromisoformat(end) + timedelta(days=1)
            if until <= begin:
                continue
            known = day_ns(date.fromisoformat(day).isoformat())
            effective = max(known, day_ns(begin.isoformat()))
            rows.extend({"code": item["con_code"], "weight": item["weight"], "from": str(effective),
                         "until": str(day_ns(until.isoformat())), "knownAt": str(known)} for item in snapshots[day])
        return rows

    # ── one instrument ──────────────────────────────────────────────────────

    async def history(self, source_id: str, target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int,
                      archive: tuple[str, int] | None = None) -> History:
        if kind != "bars" or timeframe != "1d":
            raise MarketError("unsupported", t("Tushare gives daily bars only (asked {kind} {timeframe})", kind=kind, timeframe=timeframe),
                              source_id=self.id)
        stop = min(end, now_ns())
        if stop <= start:
            return empty_history("source_has_none")
        chunk_end = min(stop, start + _SPAN_DAYS * DAY_NS)
        fields, items = await self._call("daily", {"ts_code": target.code_at(start), "start_date": _day(start),
                                                   "end_date": _day(chunk_end - 1)})
        columns = bars.window(_columns(fields, items), start, chunk_end)
        history = History(columns, next=chunk_end if chunk_end < stop else None)
        if not bars.length(columns) and history.next is None:
            history.empty_reason = "source_has_none"
        return history

    # ── the whole market by date ────────────────────────────────────────────

    async def bulk(self, source_id: str, kind: str, timeframe: str | None, scope: dict, codes: list[str],
                   start: int, end: int) -> History:
        """One trading day of every A share (``codes`` empty) or of the listed codes: columns carry ``code``."""
        if kind != "bars" or timeframe != "1d":
            raise MarketError("unsupported", t("Tushare's whole-market answer is daily bars"), source_id=self.id)
        fields, items = await self._call("daily", {"trade_date": _day(start)})
        wanted = set(codes)
        if wanted:
            index = fields.index("ts_code")
            items = [item for item in items if item[index] in wanted]
        columns = _columns(fields, items, keep_code=True)
        return History(columns, next=None)


def _columns(fields: list[str], items: list[list], *, keep_code: bool = False) -> bars.Columns:
    if not items:
        return bars.empty(("time", "close_time", "open", "high", "low", "close", "volume")
                          + (("code",) if keep_code else ()))
    index = {name: fields.index(name) for name in ("ts_code", "trade_date", "open", "high", "low", "close", "vol")}
    days = np.asarray([np.datetime64(f"{d[:4]}-{d[4:6]}-{d[6:8]}", "D")
                       for d in (str(item[index["trade_date"]]) for item in items)])
    opens, closes = calendars.daily_times(CALENDAR, days)
    columns = {"time": opens, "close_time": closes}
    for name in ("open", "high", "low", "close"):
        columns[name] = np.asarray([np.nan if item[index[name]] is None else float(item[index[name]])
                                    for item in items], dtype=np.float64)
    columns["volume"] = np.round(np.asarray([np.nan if item[index["vol"]] is None else float(item[index["vol"]])
                                             for item in items], dtype=np.float64) * 100, 4)
    if "amount" in fields:
        amount_idx = fields.index("amount")
        turnover = np.round(
            np.asarray([np.nan if item[amount_idx] is None else float(item[amount_idx])
                        for item in items], dtype=np.float64) * 1000.0,
            4,
        )
        if not np.isnan(turnover).all():
            columns["turnover"] = turnover
    if keep_code:
        columns["code"] = np.asarray([str(item[index["ts_code"]]) for item in items], dtype=object)
        order = np.lexsort((columns["time"], columns["code"]))
        return {name: values[order] for name, values in columns.items()}
    return bars.sort_unique(columns)


def _error(code, message: str) -> MarketError:
    text = f"Tushare {code}: {message}"[:300]
    if "\u6bcf\u5206\u949f" in message:
        return MarketError("rate_limited", text, source_id="tushare", retry_at=now_ns() + 60 * NS)
    if "\u6bcf\u5c0f\u65f6" in message:
        return MarketError("rate_limited", text, source_id="tushare", retry_at=now_ns() + 3600 * NS)
    if "\u6bcf\u5929" in message:
        tomorrow = datetime.combine(date.today() + timedelta(days=1), datetime.min.time(), UTC)
        return MarketError("rate_limited", text, source_id="tushare", retry_at=int(tomorrow.timestamp()) * NS)
    if str(code) in ("40101", "-2001") or "token" in message.lower():
        return MarketError("unauthorized", text, source_id="tushare")
    if str(code) == "40203":
        return MarketError("forbidden", text, source_id="tushare")
    return MarketError("source_unavailable", text, source_id="tushare")


def _day(moment: int) -> str:
    """The Beijing date holding ``moment`` as YYYYMMDD."""
    return time.strftime("%Y%m%d", time.gmtime(moment // NS + 8 * 3600))


# ── Pure Tushare Pro Financial Statement Parser & Canonicalizer ──────────────


def _normalize_tushare_table(
    table_name: str,
    fields: list[str],
    items: list[list[Any]],
    missing_known: MissingKnownAtTracker,
) -> list[tuple[date, int, int, int, dict[str, Any]]]:
    """Normalize one Tushare financial table into ``(period_end, quarter, known_at_ns, revision, row_dict)``.

    Preserves restatements strictly via ``update_flag``:
    - ``update_flag == "0"`` uses ``f_ann_date`` (fallback ``ann_date``), ``revision = 0``.
    - ``update_flag == "1"`` is kept whenever ``eff_d >= orig_anchor`` (preserving same-day
      corrections so they supersede uncorrected same-day values and later-day restatements as
      ``revision + 1``; identical values are collapsed downstream via ``values_close``).
    - All dates normalize to ``Asia/Shanghai`` EOD ``23:59:59.999999999``.
    - Rows missing both ``f_ann_date`` and ``ann_date`` are dropped into ``missing_known``.
    """
    by_end: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for raw in items:
        row_dict = dict(zip(fields, raw, strict=True))
        rtype = str(row_dict.get("report_type") or "").strip()
        if rtype and rtype != "1":
            continue
        p_end = parse_date(row_dict.get("end_date"))
        if p_end is None or p_end.month not in _QUARTER_BY_MONTH:
            continue
        by_end[p_end].append(row_dict)

    out: list[tuple[date, int, int, int, dict[str, Any]]] = []
    for p_end in sorted(by_end):
        quarter = _QUARTER_BY_MONTH[p_end.month]
        group = by_end[p_end]
        orig_rows = [r for r in group if str(r.get("update_flag") or "").strip() == "0"]
        upd_rows = [r for r in group if str(r.get("update_flag") or "").strip() != "0"]

        orig_anchor: date | None = None
        emitted_rev = -1

        if orig_rows:
            dated_orig: list[tuple[date, dict[str, Any]]] = []
            for r in orig_rows:
                d0 = parse_date(r.get("f_ann_date")) or parse_date(r.get("ann_date"))
                if d0 is None:
                    missing_known.record(f"tushare:{table_name}@{p_end.isoformat()}(update_flag=0)")
                    continue
                dated_orig.append((d0, r))
            if dated_orig:
                dated_orig.sort(key=lambda pair: pair[0])
                d0, chosen_orig = dated_orig[0]
                orig_anchor = d0
                emitted_rev = 0
                out.append((p_end, quarter, local_day_end_ns(d0, SH_TZ), 0, chosen_orig))

        if upd_rows:
            by_eff_date: dict[date, dict[str, Any]] = {}
            for r in upd_rows:
                f_d = parse_date(r.get("f_ann_date"))
                a_d = parse_date(r.get("ann_date"))
                if a_d is not None and f_d is not None:
                    eff_d = max(a_d, f_d)
                else:
                    eff_d = a_d or f_d
                if eff_d is None:
                    missing_known.record(f"tushare:{table_name}@{p_end.isoformat()}(update_flag=1)")
                    continue
                by_eff_date[eff_d] = r
            for eff_d in sorted(by_eff_date):
                if orig_anchor is not None and eff_d < orig_anchor:
                    continue
                emitted_rev += 1
                out.append((p_end, quarter, local_day_end_ns(eff_d, SH_TZ), emitted_rev, by_eff_date[eff_d]))

    out.sort(key=lambda rec: (rec[2], rec[0], rec[3]))
    return out


def _tushare_instant_series(
    rows: list[tuple[date, int, int, int, dict[str, Any]]],
    extractor,
    *,
    unit: str = "CNY",
    currency: str | None = "CNY",
) -> list[DerivedPoint]:
    by_end: dict[date, list[tuple[int, int, float]]] = defaultdict(list)
    for p_end, _q, known_at, rev, item in rows:
        val = extractor(item)
        if val is None or not math.isfinite(val):
            continue
        by_end[p_end].append((known_at, rev, val))

    out: list[DerivedPoint] = []
    for p_end in sorted(by_end):
        entries = sorted(by_end[p_end], key=lambda e: (e[0], e[1]))
        kept: list[DerivedPoint] = []
        for known_at, _rev, val in entries:
            if not kept:
                kept.append(DerivedPoint(p_end, "MRQ", val, known_at, currency, unit, 0))
            elif not values_close(val, kept[-1].value):
                kept.append(DerivedPoint(p_end, "MRQ", val, known_at, currency, unit, kept[-1].revision + 1))
        out.extend(kept)
    return out


def _tushare_ytd_points(
    rows: list[tuple[date, int, int, int, dict[str, Any]]],
    extractor,
    *,
    unit: str = "CNY",
    currency: str | None = "CNY",
) -> list[YtdPoint]:
    out: list[YtdPoint] = []
    for p_end, quarter, known_at, rev, item in rows:
        val = extractor(item)
        if val is None or not math.isfinite(val):
            continue
        out.append(YtdPoint(p_end, quarter, val, known_at, currency, unit, rev))
    return out


def parse_tushare_financials(
    *,
    income: tuple[list[str], list[list[Any]]],
    balancesheet: tuple[list[str], list[list[Any]]],
    cashflow: tuple[list[str], list[list[Any]]],
    fina_indicator: tuple[list[str], list[list[Any]]],
    splits: list[tuple[date, float, int]] | None = None,
) -> ResearchPayload:
    """Parse Tushare Pro's 4 consolidated financial tables into 29 canonical metrics + raw rows."""
    missing_known = MissingKnownAtTracker()
    inc_rows = _normalize_tushare_table("income", income[0], income[1], missing_known)
    bs_rows = _normalize_tushare_table("balancesheet", balancesheet[0], balancesheet[1], missing_known)
    cf_rows = _normalize_tushare_table("cashflow", cashflow[0], cashflow[1], missing_known)
    fi_rows = _normalize_tushare_table("fina_indicator", fina_indicator[0], fina_indicator[1], missing_known)

    # Determine company type (1=general, 2=bank, 3=insurance, 4=securities) from income/balance rows.
    detected_comp_types = {
        str(item.get("comp_type") or "").strip()
        for rows in (inc_rows, bs_rows, cf_rows)
        for _p, _q, _k, _r, item in rows
        if str(item.get("comp_type") or "").strip()
    }
    stock_is_financial = bool(detected_comp_types & _FINANCIAL_COMP_TYPES)
    stock_is_bank = "2" in detected_comp_types

    def _row_is_financial(item: dict[str, Any]) -> bool:
        ct = str(item.get("comp_type") or "").strip()
        if ct:
            return ct in _FINANCIAL_COMP_TYPES
        return stock_is_financial

    def _row_is_bank(item: dict[str, Any]) -> bool:
        ct = str(item.get("comp_type") or "").strip()
        if ct:
            return ct == "2"
        return stock_is_bank

    # ── 1. Flow metrics (YTD -> FQ / TTM via derive_ytd_series) ──────────────
    rev_pts = _tushare_ytd_points(
        inc_rows,
        lambda it: (
            parse_float(it.get("total_revenue"))
            if parse_float(it.get("total_revenue")) is not None
            else parse_float(it.get("revenue"))
        ),
    )
    revenue_fq, revenue_ttm = derive_ytd_series(rev_pts, include_fq=True, include_ttm=True)

    def _gp_extract(it: dict[str, Any]) -> float | None:
        if _row_is_financial(it):
            return None
        rev = parse_float(it.get("revenue"))
        if rev is None:
            rev = parse_float(it.get("total_revenue"))
        cost = parse_float(it.get("oper_cost"))
        if rev is None or cost is None:
            return None
        return rev - cost

    _, gross_profit_ttm = derive_ytd_series(
        _tushare_ytd_points(inc_rows, _gp_extract),
        include_fq=False,
        include_ttm=True,
    )

    _, operating_income_ttm = derive_ytd_series(
        _tushare_ytd_points(inc_rows, lambda it: parse_float(it.get("operate_profit"))),
        include_fq=False,
        include_ttm=True,
    )

    _, ebitda_direct_ttm = derive_ytd_series(
        _tushare_ytd_points(fi_rows, lambda it: parse_float(it.get("ebitda"))),
        include_fq=False,
        include_ttm=True,
    )

    def _depr_extract(it: dict[str, Any]) -> float | None:
        vals = [
            parse_float(it.get(col))
            for col in ("depr_fa_coga_dpba", "amort_intang_assets", "lt_amort_deferred_exp")
        ]
        present = [v for v in vals if v is not None]
        return sum(abs(v) for v in present) if present else None

    _, depr_ttm = derive_ytd_series(
        _tushare_ytd_points(cf_rows, _depr_extract),
        include_fq=False,
        include_ttm=True,
    )
    ebitda_fallback_ttm = combine_same_period(
        operating_income_ttm, depr_ttm, lambda op, da: op + abs(da), period_kind="TTM"
    )
    ebitda_ttm = overlay_fallback(ebitda_direct_ttm, ebitda_fallback_ttm)

    ni_pts = _tushare_ytd_points(inc_rows, lambda it: parse_float(it.get("n_income_attr_p")))
    net_income_fq, net_income_ttm = derive_ytd_series(ni_pts, include_fq=True, include_ttm=True)

    _, ocf_ttm = derive_ytd_series(
        _tushare_ytd_points(cf_rows, lambda it: parse_float(it.get("n_cashflow_act"))),
        include_fq=False,
        include_ttm=True,
    )
    _, capex_ttm = derive_ytd_series(
        _tushare_ytd_points(cf_rows, lambda it: parse_float(it.get("c_pay_acq_const_fiolta"))),
        include_fq=False,
        include_ttm=True,
    )
    fcf_ttm = combine_same_period(
        ocf_ttm, capex_ttm, lambda ocf, cx: ocf - abs(cx), period_kind="TTM"
    )

    _, rd_expense_ttm = derive_ytd_series(
        _tushare_ytd_points(
            inc_rows,
            lambda it: (abs(v) if (v := parse_float(it.get("rd_exp"))) is not None else None),
        ),
        include_fq=False,
        include_ttm=True,
    )

    # dividends_paid_ttm strictly omitted for CN (NEVER use c_pay_dist_dpcp_int_exp; dividend_yield uses Market actions).
    dividends_paid_ttm: list[DerivedPoint] = []

    # ── 2. Split-aligned EPS & YoY growth ────────────────────────────────────
    inc_by_end = {p_end: item for p_end, _q, _k, _r, item in inc_rows}
    shares_ok = validate_par_value_shares(
        (
            parse_float(bs.get("total_share")),
            parse_float((inc_by_end.get(p_end) or {}).get("n_income_attr_p")),
            parse_float((inc_by_end.get(p_end) or {}).get("basic_eps")),
        )
        for p_end, _q, _k, _r, bs in bs_rows
    )
    period_shares = (
        _tushare_instant_series(
            bs_rows,
            lambda it: (v if (v := parse_float(it.get("total_share"))) is not None and v > 0.0 else None),
            unit="shares",
            currency=None,
        )
        if shares_ok
        else []
    )
    direct_eps_ytd = _tushare_ytd_points(
        inc_rows,
        lambda it: (
            parse_float(it.get("diluted_eps"))
            if parse_float(it.get("diluted_eps")) is not None
            else parse_float(it.get("basic_eps"))
        ),
        unit="CNY/shares",
        currency="CNY",
    )
    direct_eps_fq, direct_eps_ttm = derive_safe_direct_eps(direct_eps_ytd, splits)
    derived_eps_ttm = combine_same_period(
        net_income_ttm,
        period_shares,
        lambda ni, sh: (ni / sh) if sh > 0.0 else None,
        period_kind="TTM",
        unit_override="CNY/shares",
        require_same_currency=False,
    )
    eps_ttm = overlay_fallback(derived_eps_ttm, direct_eps_ttm)

    derived_eps_fq = combine_same_period(
        net_income_fq,
        period_shares,
        lambda ni, sh: (ni / sh) if sh > 0.0 else None,
        period_kind="FQ",
        unit_override="CNY/shares",
        require_same_currency=False,
    )
    eps_fq = overlay_fallback(derived_eps_fq, direct_eps_fq)

    revenue_yoy = compute_yoy_series(revenue_fq, period_kind="FQ", require_positive_prior=True)
    net_income_yoy = compute_yoy_series(net_income_fq, period_kind="FQ", require_positive_prior=True)
    eps_yoy = compute_yoy_series(eps_fq, period_kind="FQ", require_positive_prior=True, splits=splits, tz_name=SH_TZ)

    # ── 3. Balance sheet (MRQ) ───────────────────────────────────────────────
    total_assets_mrq = _tushare_instant_series(bs_rows, lambda it: parse_float(it.get("total_assets")))
    total_liabilities_mrq = _tushare_instant_series(bs_rows, lambda it: parse_float(it.get("total_liab")))
    book_value_mrq = _tushare_instant_series(bs_rows, lambda it: parse_float(it.get("total_hldr_eqy_exc_min_int")))

    def _cash_extract(it: dict[str, Any]) -> float | None:
        val = parse_float(it.get("money_cap"))
        if val is not None:
            return val
        if _row_is_bank(it):
            return parse_float(it.get("cash_reser_cb"))
        return None

    cash_mrq = _tushare_instant_series(bs_rows, _cash_extract)

    def _net_debt_extract(it: dict[str, Any]) -> float | None:
        if _row_is_financial(it):
            return None
        cash = parse_float(it.get("money_cap"))
        if cash is None:
            return None
        debt_vals = [
            parse_float(it.get(col))
            for col in ("st_borr", "lt_borr", "bond_payable", "non_cur_liab_due_1y")
        ]
        present_debt = [v for v in debt_vals if v is not None]
        if not present_debt:
            if parse_float(it.get("total_liab")) is None:
                return None
            return -cash
        return sum(present_debt) - cash

    net_debt_mrq = _tushare_instant_series(bs_rows, _net_debt_extract)
    cur_assets_mrq = _tushare_instant_series(
        bs_rows, lambda it: None if _row_is_financial(it) else parse_float(it.get("total_cur_assets"))
    )
    cur_liab_mrq = _tushare_instant_series(
        bs_rows, lambda it: None if _row_is_financial(it) else parse_float(it.get("total_cur_liab"))
    )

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
        current_assets_mrq=cur_assets_mrq,
        current_liabilities_mrq=cur_liab_mrq,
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

    # ── 5. Numeric raw rows (raw:tushare:<table>:<field>) ────────────────────
    raw_rows: list[dict[str, Any]] = []
    for table_name, t_rows in (
        ("income", inc_rows),
        ("balancesheet", bs_rows),
        ("cashflow", cf_rows),
        ("fina_indicator", fi_rows),
    ):
        raw_groups: dict[tuple[str, date, str], list[tuple[int, int, float]]] = defaultdict(list)
        for p_end, quarter, known_at, rev, item in t_rows:
            if table_name == "balancesheet":
                p_kind = "MRQ"
            elif quarter == 4:
                p_kind = "FY"
            elif quarter == 1:
                p_kind = "FQ"
            else:
                p_kind = "YTD"
            for col, raw_val in item.items():
                if col in _TUSHARE_META_COLS:
                    continue
                val = parse_float(raw_val)
                if val is None:
                    continue
                raw_groups[(col, p_end, p_kind)].append((known_at, rev, val))
        for (col, p_end, p_kind) in sorted(raw_groups):
            entries = sorted(raw_groups[(col, p_end, p_kind)], key=lambda e: (e[0], e[1]))
            kept_vals: list[tuple[int, float, int]] = []
            for known_at, _rev, val in entries:
                if not kept_vals:
                    kept_vals.append((known_at, val, 0))
                elif not values_close(val, kept_vals[-1][1]):
                    kept_vals.append((known_at, val, kept_vals[-1][2] + 1))
            p_end_ns = str(local_day_start_ns(p_end, SH_TZ))
            raw_unit, raw_ccy = _tushare_raw_unit(table_name, col)
            for known_at, val, rev_idx in kept_vals:
                raw_rows.append({
                    "metric": f"raw:tushare:{table_name}:{col}",
                    "periodEnd": p_end_ns,
                    "periodKind": p_kind,
                    "value": format_metric_value(val),
                    "unit": raw_unit,
                    "currency": raw_ccy,
                    "knownAt": str(known_at),
                    "revision": rev_idx,
                    "scope": "raw",
                })

    return pack_financials_payload(
        standard_series,
        raw_rows,
        SH_TZ,
        meta={
            "pointInTime": True,
            "statutoryLag": False,
            "filingDateMode": "strict",
            "reportingCadence": "quarterly",
            "functionalCurrency": "CNY",
            "adrGuard": False,
            "droppedMissingKnownAt": missing_known.to_dict(),
        },
        eps_quarter_base=eps_fq,
        direct_ytd_keys=direct_ytd_fallback_keys(derived_eps_fq, direct_eps_fq),
    )
