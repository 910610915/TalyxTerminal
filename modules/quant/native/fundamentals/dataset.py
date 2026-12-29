"""Picklable pure-Python fundamentals dataset and freeze loading helpers."""
from __future__ import annotations

import json
import math
import re
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from operator import itemgetter
from typing import Any

from talyx_sdk.i18n import t

from .catalog import (
    _MARKET_DEFAULT_CURRENCY,
    _MARKET_TIMEZONES,
    MS_TO_NS,
    NS,
    STANDARD_STORED_SET,
    format_source_display_name,
)
from .math import (
    AnnualMetricRows,
    CashDividendEvent,
    FactRow,
    ShareObservation,
    SplitEvent,
    _zoneinfo,
    resolve_metric_cadence,
    symbol_has_quarterly_disclosures,
)

_FACT_SORT_KEY = itemgetter(0, 1, 2)


@dataclass(frozen=True, slots=True)
class SymbolFundamentals:
    """Immutable, picklable pure-Python PIT fundamentals record for one instrument."""

    instrument_id: str
    symbol: str
    trade_currency: str
    reporting_currency: str
    reporting_cadence: str = "quarterly"
    filing_date_mode: str = "strict"
    source_id: str = ""
    source_name: str = ""
    adr_guard: bool = False
    dropped_missing_known_at: int = 0
    facts_by_metric: dict[str, tuple[FactRow, ...]] = field(default_factory=dict)
    raw_facts_by_alias: dict[str, tuple[FactRow, ...]] = field(default_factory=dict)
    shares: tuple[ShareObservation, ...] = ()
    splits: tuple[SplitEvent, ...] = ()
    dividends: tuple[CashDividendEvent, ...] = ()
    timezone: str = "UTC"


@dataclass(frozen=True, slots=True)
class FundamentalsDataset:
    """Picklable pure-Python dataset carried by Strategy/Signal/Notebook with zero numpy overhead."""

    by_id: dict[str, SymbolFundamentals]
    aliases: dict[str, str]  # symbol / displaySymbol / column / instrumentId -> instrumentId
    fx_usd_per_ccy: dict[str, tuple[tuple[int, ...], tuple[float, ...]]]  # ccy -> (known_at_ns, usd_per_ccy)
    filing_date_mode: str = "strict"
    statutory_lag_used: bool = False
    statutory_lag_sources: tuple[str, ...] = ()
    dropped_missing_known_at: int = 0
    adr_guarded_symbols: tuple[str, ...] = ()
    missing_reporting_fx: tuple[str, ...] = ()
    raw_aliases: tuple[str, ...] = ()

    def resolve_id(self, symbol: str) -> str | None:
        key = str(symbol or "")
        if key in self.by_id:
            return key
        return self.aliases.get(key)

    def fx_rate(self, from_ccy: str, to_ccy: str, cutoff_ns: int) -> float:
        """Causal FX conversion rate ``1 from_ccy = rate * to_ccy`` at ``<= cutoff_ns``."""
        src = (from_ccy or "").upper().strip()
        dst = (to_ccy or "").upper().strip()
        if not src or not dst or src == dst:
            return 1.0

        def _to_usd(ccy: str) -> float:
            if ccy == "USD":
                return 1.0
            series = self.fx_usd_per_ccy.get(ccy)
            if series is None and ccy in ("CNH", "CNY"):
                series = self.fx_usd_per_ccy.get("CNY" if ccy == "CNH" else "CNH")
            if series is None:
                return math.nan
            times, rates = series
            pos = bisect_right(times, cutoff_ns) - 1
            if pos < 0:
                return math.nan
            return rates[pos]

        r_src = _to_usd(src)
        r_dst = _to_usd(dst)
        if not (math.isfinite(r_src) and r_src > 0.0 and math.isfinite(r_dst) and r_dst > 0.0):
            return math.nan
        return r_src / r_dst

    def summary_meta(self, *, stale_decayed_count: int = 0) -> dict[str, Any]:
        """Build structured metadata and quiet Data Notes footnotes for reports."""
        footnotes: list[str] = []
        if self.filing_date_mode == "statutory_lag" or self.statutory_lag_used:
            display_sources = [
                label for label in (format_source_display_name(s) for s in self.statutory_lag_sources) if label
            ]
            sources_text = ", ".join(dict.fromkeys(display_sources)) if display_sources else t("Statutory deadline")
            footnotes.append(
                t(
                    "Filing date mode: statutory deadline when unavailable ({sources}); restated figures may be reflected and delisted stocks are excluded.",
                    sources=sources_text,
                )
            )
        else:
            footnotes.append(t("Filing date mode: actual filing date only (strict PIT)."))
        if self.dropped_missing_known_at > 0:
            footnotes.append(
                t(
                    "Dropped {count} financial rows lacking a valid publication timestamp.",
                    count=self.dropped_missing_known_at,
                )
            )
        if self.adr_guarded_symbols:
            footnotes.append(
                t(
                    "Valuation multiples (#30-#36) blanked to NaN for SEC 20-F ADR symbols ({symbols}) due to unavailable ordinary-to-ADS share ratios in free filings.",
                    symbols=", ".join(self.adr_guarded_symbols[:10]),
                )
            )
        if stale_decayed_count > 0:
            footnotes.append(
                t(
                    "Expired stale financial readings decayed to NaN ({count} observations beyond 195/230d quarterly or 400/510d annual limits).",
                    count=stale_decayed_count,
                )
            )
        if self.missing_reporting_fx:
            footnotes.append(
                t(
                    "Missing FX series for reporting currencies ({currencies}); cross-currency valuation multiples for affected symbols evaluated to NaN.",
                    currencies=", ".join(self.missing_reporting_fx),
                )
            )
        return {
            "filingDateMode": self.filing_date_mode,
            "statutoryLagUsed": bool(self.statutory_lag_used),
            "statutoryLagSources": list(self.statutory_lag_sources),
            "droppedMissingKnownAtCount": int(self.dropped_missing_known_at),
            "adrGuardedSymbols": list(self.adr_guarded_symbols),
            "staleDecayedCount": int(stale_decayed_count),
            "missingReportingFx": list(self.missing_reporting_fx),
            "rawAliases": list(self.raw_aliases),
            "footnotes": footnotes,
        }


# ── Loading Helpers (Parquet / JSON Freeze Extras -> FundamentalsDataset) ───


def _parse_ts_ns(value: Any, *, tz_name: str | None = None) -> int | None:
    """Parse an int (ns or ms), numeric string, ISO datetime, or YYYY-MM-DD local day into epoch ns."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(float(value)):
            return None
        iv = int(value)
        if 0 < abs(iv) < 10**14:
            return iv * MS_TO_NS
        return iv
    text = str(value).strip()
    if not text:
        return None
    if text.lstrip("-").isdigit():
        iv = int(text)
        if 0 < abs(iv) < 10**14:
            return iv * MS_TO_NS
        return iv
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        d = date.fromisoformat(text)
        tz = _zoneinfo(tz_name) if tz_name else None
        return int(datetime(d.year, d.month, d.day, tzinfo=tz or UTC).timestamp()) * NS
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(round(dt.timestamp() * 1_000_000)) * 1_000


def _arrow_ts_column_ns(col: Any, *, tz_names: list[str | None] | None = None) -> list[int | None]:
    """Fast-path conversion of a PyArrow timestamp column (int64 ns/ms or string) to epoch ns list."""
    import numpy as np
    import pyarrow as pa

    if pa.types.is_integer(col.type):
        if col.null_count == 0:
            arr = col.to_numpy(zero_copy_only=False)
            if len(arr) == 0:
                return []
            abs_arr = np.abs(arr)
            if int(abs_arr.min()) >= 10**14 or int(abs_arr.max()) == 0:
                return arr.tolist()
            needs_ms = (abs_arr > 0) & (abs_arr < 10**14)
            if bool(needs_ms.any()):
                arr = np.where(needs_ms, arr * MS_TO_NS, arr)
            return arr.tolist()
        return [
            (v * MS_TO_NS if 0 < abs(v) < 10**14 else v) if v is not None else None
            for v in col.to_pylist()
        ]
    raw = col.to_pylist()
    if tz_names is not None:
        return [_parse_ts_ns(v, tz_name=tz) for v, tz in zip(raw, tz_names, strict=True)]
    return [_parse_ts_ns(v) for v in raw]


def _inst_trade_currency(inst: dict[str, Any]) -> str:
    raw = str(inst.get("currency") or inst.get("quote") or "").upper().strip()
    if raw:
        return raw
    return _MARKET_DEFAULT_CURRENCY.get(str(inst.get("venueId") or "").upper(), "USD")


def _inst_timezone(inst: dict[str, Any], calendars: dict[str, Any]) -> str:
    cal_info = calendars.get(str(inst.get("calendarId") or "")) if isinstance(calendars, dict) else None
    tz = str(
        inst.get("timezone")
        or (cal_info.get("timezone") if isinstance(cal_info, dict) else "")
        or ""
    ).strip()
    if tz:
        return tz
    venue = str(inst.get("venueId") or "").upper().strip()
    if venue in _MARKET_TIMEZONES:
        return _MARKET_TIMEZONES[venue]
    iid = str(inst.get("instrumentId") or "").upper()
    prefix = iid.split(":", 1)[0] if ":" in iid else ""
    return _MARKET_TIMEZONES.get(prefix, "UTC")


def _extract_fx_usd_map(fx_extra: dict[str, Any] | None) -> dict[str, tuple[tuple[int, ...], tuple[float, ...]]]:
    """Convert frozen ``fx`` extra into ``ccy -> (known_at_ns_tuple, usd_per_ccy_tuple)``."""
    out: dict[str, tuple[tuple[int, ...], tuple[float, ...]]] = {}
    if not isinstance(fx_extra, dict):
        return out
    by_inst = fx_extra.get("byInstrument")
    if not isinstance(by_inst, dict):
        return out
    for pair_key, leg in by_inst.items():
        if not isinstance(leg, dict):
            continue
        rows = leg.get("rows") or []
        if not rows:
            continue
        m = re.match(r"^FX:([A-Z0-9]+)_USD$", str(pair_key).upper())
        if not m:
            continue
        ccy = m.group(1)
        invert = bool(leg.get("invert", False))
        parsed: list[tuple[int, float]] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            k_ns = _parse_ts_ns(r.get("knownAt") if r.get("knownAt") is not None else r.get("closeAt"))
            val = r.get("close")
            if k_ns is None or val is None:
                continue
            fv = float(val)
            if not math.isfinite(fv) or fv <= 0.0:
                continue
            rate = (1.0 / fv) if invert else fv
            parsed.append((k_ns, rate))
        if parsed:
            parsed.sort(key=lambda item: item[0])
            out[ccy] = (tuple(p[0] for p in parsed), tuple(p[1] for p in parsed))
    return out


def _extract_shares_map(
    shares_extra: Any,
    inst_tz_by_id: dict[str, str],
) -> dict[str, tuple[ShareObservation, ...]]:
    """Parse frozen ``shares`` (Arrow Table or legacy JSON ``byInstrument`` dict) into per-instrument tuples."""
    by_iid: dict[str, list[ShareObservation]] = {}
    if shares_extra is None:
        return {}
    if hasattr(shares_extra, "column_names") and hasattr(shares_extra, "column"):
        n_rows = getattr(shares_extra, "num_rows", 0)
        if n_rows == 0:
            return {}
        col_names = set(shares_extra.column_names)
        iids = shares_extra.column("instrumentId").to_pylist() if "instrumentId" in col_names else [None] * n_rows
        tz_list = [inst_tz_by_id.get(str(i)) if i is not None else None for i in iids]
        dates = (
            _arrow_ts_column_ns(shares_extra.column("date"), tz_names=tz_list)
            if "date" in col_names
            else [None] * n_rows
        )
        knowns = (
            _arrow_ts_column_ns(shares_extra.column("knownAt"), tz_names=tz_list)
            if "knownAt" in col_names
            else dates
        )
        if "shares" in col_names:
            sh_col = shares_extra.column("shares")
            import pyarrow as pa

            vals = (
                sh_col.to_numpy(zero_copy_only=False).tolist()
                if (pa.types.is_floating(sh_col.type) or pa.types.is_integer(sh_col.type)) and sh_col.null_count == 0
                else sh_col.to_pylist()
            )
        else:
            vals = [None] * n_rows
        kinds = shares_extra.column("kind").to_pylist() if "kind" in col_names else ["total"] * n_rows
        isfinite = math.isfinite
        for iid, dt_ns, sh_v, kind_v, k_ns in zip(iids, dates, vals, kinds, knowns, strict=True):
            if iid is None or sh_v is None or dt_ns is None or k_ns is None:
                continue
            sh_f = float(sh_v)
            if not isfinite(sh_f) or sh_f <= 0.0:
                continue
            iid_s = str(iid)
            by_iid.setdefault(iid_s, []).append(
                ShareObservation(date_ns=dt_ns, shares=sh_f, kind=str(kind_v or "total"), known_at_ns=k_ns)
            )
    elif hasattr(shares_extra, "column_names") and hasattr(shares_extra, "to_pydict"):
        cols = shares_extra.to_pydict()
        iids = cols.get("instrumentId") or []
        dates = cols.get("date") or []
        vals = cols.get("shares") or []
        kinds = cols.get("kind") or ["total"] * len(iids)
        knowns = cols.get("knownAt") or dates
        for iid, dt_v, sh_v, kind_v, k_v in zip(iids, dates, vals, kinds, knowns, strict=True):
            if iid is None or sh_v is None:
                continue
            iid_s = str(iid)
            tz = inst_tz_by_id.get(iid_s)
            dt_ns = _parse_ts_ns(dt_v, tz_name=tz)
            k_ns = _parse_ts_ns(k_v, tz_name=tz)
            sh_f = float(sh_v)
            if dt_ns is None or k_ns is None or not math.isfinite(sh_f) or sh_f <= 0.0:
                continue
            by_iid.setdefault(iid_s, []).append(
                ShareObservation(date_ns=dt_ns, shares=sh_f, kind=str(kind_v or "total"), known_at_ns=k_ns)
            )
    elif isinstance(shares_extra, dict):
        by_inst = shares_extra.get("byInstrument") or {}
        for iid_key, rows in by_inst.items():
            if not isinstance(rows, list):
                continue
            iid_s = str(iid_key)
            tz = inst_tz_by_id.get(iid_s)
            for r in rows:
                if not isinstance(r, dict):
                    continue
                sh_raw = r.get("shares")
                if sh_raw is None:
                    continue
                sh_f = float(sh_raw)
                if not math.isfinite(sh_f) or sh_f <= 0.0:
                    continue
                dt_ns = _parse_ts_ns(r.get("date") or r.get("knownAt"), tz_name=tz)
                k_ns = _parse_ts_ns(r.get("knownAt") or r.get("date"), tz_name=tz)
                if dt_ns is None or k_ns is None:
                    continue
                by_iid.setdefault(iid_s, []).append(
                    ShareObservation(
                        date_ns=dt_ns,
                        shares=sh_f,
                        kind=str(r.get("kind") or "total"),
                        known_at_ns=k_ns,
                    )
                )
    return {
        iid: tuple(sorted(items, key=lambda o: (o.known_at_ns, o.date_ns)))
        for iid, items in by_iid.items()
    }


def _extract_actions_maps(
    ca_extra: dict[str, Any] | None,
    factors_map: dict[str, Any] | None,
    inst_tz_by_id: dict[str, str],
) -> tuple[dict[str, tuple[SplitEvent, ...]], dict[str, tuple[CashDividendEvent, ...]]]:
    """Extract PIT split events and cash dividends from frozen ``corporate_actions`` and ``info['factors']``."""
    splits_by_iid: dict[str, dict[int, SplitEvent]] = {}
    divs_by_iid: dict[str, list[CashDividendEvent]] = {}

    if isinstance(ca_extra, dict):
        by_inst = ca_extra.get("byInstrument") or {}
        for iid_key, rows in by_inst.items():
            if not isinstance(rows, list):
                continue
            iid_s = str(iid_key)
            tz = inst_tz_by_id.get(iid_s)
            for row in rows:
                if not isinstance(row, dict):
                    continue
                ex_ns = _parse_ts_ns(
                    row.get("exDateNs") if row.get("exDateNs") is not None else row.get("exDate"),
                    tz_name=tz,
                )
                k_ns = _parse_ts_ns(row.get("knownAt"), tz_name=tz)
                if ex_ns is None:
                    continue
                if k_ns is None:
                    k_ns = ex_ns
                ratio_raw = row.get("ratio") if row.get("ratio") is not None else row.get("splitFactor")
                if ratio_raw is not None:
                    rv = float(ratio_raw)
                    if math.isfinite(rv) and rv > 0.0 and abs(rv - 1.0) > 1e-12:
                        splits_by_iid.setdefault(iid_s, {})[ex_ns] = SplitEvent(
                            ex_date_ns=ex_ns, ratio=rv, known_at_ns=k_ns
                        )
                amt_raw = row.get("cashDividend") if row.get("cashDividend") is not None else row.get("amount")
                if amt_raw is not None:
                    av = float(amt_raw)
                    if math.isfinite(av) and av > 0.0:
                        ccy = str(row.get("currency") or "").upper().strip() or None
                        divs_by_iid.setdefault(iid_s, []).append(
                            CashDividendEvent(ex_date_ns=ex_ns, amount=av, currency=ccy, known_at_ns=k_ns)
                        )

    if isinstance(factors_map, dict):
        for iid_key, rows in factors_map.items():
            if not isinstance(rows, list):
                continue
            iid_s = str(iid_key)
            tz = inst_tz_by_id.get(iid_s)
            for row in rows:
                if not isinstance(row, dict):
                    continue
                ex_ns = _parse_ts_ns(row.get("exDate"), tz_name=tz)
                if ex_ns is None or ex_ns in splits_by_iid.get(iid_s, {}):
                    continue
                k_ns = _parse_ts_ns(row.get("knownAt"), tz_name=tz)
                if k_ns is None:
                    k_ns = ex_ns
                rv_raw = row.get("splitFactor") if row.get("splitFactor") is not None else row.get("ratio")
                if rv_raw is not None:
                    rv = float(rv_raw)
                    if math.isfinite(rv) and rv > 0.0 and abs(rv - 1.0) > 1e-12:
                        splits_by_iid.setdefault(iid_s, {})[ex_ns] = SplitEvent(
                            ex_date_ns=ex_ns, ratio=rv, known_at_ns=k_ns
                        )

    splits_out = {
        iid: tuple(sorted(by_ex.values(), key=lambda s: s.ex_date_ns))
        for iid, by_ex in splits_by_iid.items()
    }
    divs_out = {
        iid: tuple(sorted(items, key=lambda d: d.ex_date_ns))
        for iid, items in divs_by_iid.items()
    }
    return splits_out, divs_out


def build_fundamentals_dataset(
    *,
    financials_table: Any,
    info: dict[str, Any],
    shares_extra: Any = None,
    ca_extra: dict[str, Any] | None = None,
    fx_extra: dict[str, Any] | None = None,
    raw_specs: list[dict[str, Any]] | None = None,
) -> FundamentalsDataset:
    """Build a picklable ``FundamentalsDataset`` from a frozen ``financials`` Parquet table + freeze extras."""
    instruments = [inst for inst in (info.get("instruments") or ()) if isinstance(inst, dict)]
    calendars = info.get("calendars") or {}
    inst_by_id: dict[str, dict[str, Any]] = {}
    inst_tz_by_id: dict[str, str] = {}
    aliases: dict[str, str] = {}
    for inst in instruments:
        iid = str(inst.get("instrumentId") or "")
        if not iid:
            continue
        inst_by_id[iid] = inst
        inst_tz_by_id[iid] = _inst_timezone(inst, calendars)
        for key in ("instrumentId", "column", "symbol", "displaySymbol"):
            v = inst.get(key)
            if isinstance(v, str) and v:
                aliases[v] = iid
        for raw_in in inst.get("inputs") or ():
            if isinstance(raw_in, str) and raw_in:
                aliases[raw_in] = iid

    extra_meta = (info.get("extras") or {}).get("financials") or {}
    filing_date_mode = str(extra_meta.get("filingDateMode") or "strict")
    eff_raw_specs = list(raw_specs) if raw_specs is not None else list(extra_meta.get("rawSpecs") or ())

    raw_by_metric: dict[str, list[tuple[str, str | None, str | None]]] = {}
    raw_alias_list: list[str] = []
    for spec in eff_raw_specs:
        if not isinstance(spec, dict):
            continue
        alias = str(spec.get("alias") or "").strip()
        metric = str(spec.get("metric") or "").strip()
        if not alias or not metric:
            continue
        raw_alias_list.append(alias)
        src_f = str(spec.get("source") or "").strip() or None
        pk_f = str(spec.get("periodKind") or "").strip().upper() or None
        raw_by_metric.setdefault(metric, []).append((alias, src_f, pk_f))

    revisions = info.get("revisions") or {}
    fin_cov_by_id: dict[str, dict[str, Any]] = {}
    for iid, rev_map in revisions.items():
        if isinstance(rev_map, dict) and isinstance(rev_map.get("financials"), dict):
            fin_cov_by_id[str(iid)] = rev_map["financials"]

    if financials_table is not None and hasattr(financials_table, "schema"):
        kv = financials_table.schema.metadata or {}
        if b"talyx.research.meta" in kv:
            try:
                parsed_kv = json.loads(kv[b"talyx.research.meta"].decode("utf-8"))
                for item in parsed_kv.get("coverage") or ():
                    if isinstance(item, dict) and item.get("instrumentId"):
                        fin_cov_by_id.setdefault(str(item["instrumentId"]), item)
                if not extra_meta.get("filingDateMode") and parsed_kv.get("pitMode"):
                    filing_date_mode = str(parsed_kv["pitMode"])
            except (UnicodeDecodeError, ValueError):
                pass

    std_facts: dict[str, dict[str, list[FactRow]]] = {}
    raw_facts: dict[str, dict[str, list[FactRow]]] = {}
    row_currency_by_id: dict[str, str] = {}
    row_source_by_id: dict[str, str] = {}

    if financials_table is not None and getattr(financials_table, "num_rows", 0) > 0:
        n_rows = financials_table.num_rows
        has_raw = bool(raw_by_metric)
        isfinite = math.isfinite
        std_stored = STANDARD_STORED_SET
        vals_all_finite = False
        revs_are_ints = False

        if hasattr(financials_table, "column") and hasattr(financials_table, "column_names"):
            import numpy as np
            import pyarrow as pa

            col_names = set(financials_table.column_names)
            iids = financials_table.column("instrumentId").to_pylist() if "instrumentId" in col_names else [None] * n_rows
            sources = financials_table.column("sourceId").to_pylist() if "sourceId" in col_names else [""] * n_rows
            metrics = financials_table.column("metric").to_pylist() if "metric" in col_names else [None] * n_rows
            p_ends_ns = (
                _arrow_ts_column_ns(financials_table.column("periodEnd"))
                if "periodEnd" in col_names
                else [None] * n_rows
            )
            k_ats_ns = (
                _arrow_ts_column_ns(financials_table.column("knownAt"))
                if "knownAt" in col_names
                else [None] * n_rows
            )
            period_kinds = (
                financials_table.column("periodKind").to_pylist()
                if "periodKind" in col_names
                else [""] * n_rows
            )
            if "value" in col_names:
                val_col = financials_table.column("value")
                if pa.types.is_floating(val_col.type) and val_col.null_count == 0:
                    val_arr = val_col.to_numpy(zero_copy_only=False)
                    vals_all_finite = bool(np.isfinite(val_arr).all())
                    values = val_arr.tolist()
                elif pa.types.is_integer(val_col.type) and val_col.null_count == 0:
                    vals_all_finite = True
                    values = val_col.to_numpy(zero_copy_only=False).astype(np.float64).tolist()
                else:
                    values = val_col.to_pylist()
            else:
                values = [None] * n_rows
            currencies = financials_table.column("currency").to_pylist() if "currency" in col_names else [""] * n_rows
            if "revision" in col_names:
                rev_col = financials_table.column("revision")
                if pa.types.is_integer(rev_col.type) and rev_col.null_count == 0:
                    revs = rev_col.to_numpy(zero_copy_only=False).tolist()
                    revs_are_ints = True
                else:
                    revs = rev_col.to_pylist()
            else:
                revs = [1] * n_rows
                revs_are_ints = True
            scopes = financials_table.column("scope").to_pylist() if "scope" in col_names else ["standard"] * n_rows
        else:
            cols = financials_table.to_pydict()
            iids = cols.get("instrumentId") or []
            sources = cols.get("sourceId") or [""] * n_rows
            metrics = cols.get("metric") or []
            p_ends_ns = [_parse_ts_ns(v) for v in (cols.get("periodEnd") or [])]
            k_ats_ns = [_parse_ts_ns(v) for v in (cols.get("knownAt") or [])]
            period_kinds = cols.get("periodKind") or [""] * n_rows
            values = cols.get("value") or []
            currencies = cols.get("currency") or [""] * n_rows
            revs = cols.get("revision") or [1] * n_rows
            scopes = cols.get("scope") or ["standard"] * n_rows

        last_iid: str | None = None
        last_std_map: dict[str, list[FactRow]] | None = None

        if not has_raw:
            for iid, sid, met, p_end_ns, pk, val, ccy, k_at_ns, rev, scope in zip(
                iids, sources, metrics, p_ends_ns, period_kinds, values, currencies, k_ats_ns, revs, scopes,
                strict=True,
            ):
                if iid is None or met is None or p_end_ns is None or k_at_ns is None:
                    continue
                if vals_all_finite:
                    fval = val
                else:
                    if val is None:
                        continue
                    fval = float(val)
                    if not isfinite(fval):
                        continue
                iid_s = iid if isinstance(iid, str) else str(iid)
                if sid and iid_s not in row_source_by_id:
                    row_source_by_id[iid_s] = sid if isinstance(sid, str) else str(sid)
                met_s = met if isinstance(met, str) else str(met)
                if (scope is None or scope == "standard") and met_s in std_stored:
                    rev_i = rev if revs_are_ints else int(rev or 0)
                    pk_s = pk.strip().upper() if isinstance(pk, str) else str(pk or "").strip().upper()
                    row_tuple: FactRow = (k_at_ns, p_end_ns, rev_i, fval, pk_s)
                    if iid_s != last_iid:
                        last_iid = iid_s
                        last_std_map = std_facts.get(iid_s)
                        if last_std_map is None:
                            last_std_map = {}
                            std_facts[iid_s] = last_std_map
                    assert last_std_map is not None
                    mlist = last_std_map.get(met_s)
                    if mlist is None:
                        last_std_map[met_s] = [row_tuple]
                    else:
                        mlist.append(row_tuple)
                    if ccy and iid_s not in row_currency_by_id:
                        row_currency_by_id[iid_s] = str(ccy).upper().strip()
        else:
            for iid, sid, met, p_end_ns, pk, val, ccy, k_at_ns, rev, scope in zip(
                iids, sources, metrics, p_ends_ns, period_kinds, values, currencies, k_ats_ns, revs, scopes,
                strict=True,
            ):
                if iid is None or met is None or p_end_ns is None or k_at_ns is None:
                    continue
                if vals_all_finite:
                    fval = val
                else:
                    if val is None:
                        continue
                    fval = float(val)
                    if not isfinite(fval):
                        continue
                iid_s = iid if isinstance(iid, str) else str(iid)
                met_s = met if isinstance(met, str) else str(met)
                sid_s = sid if isinstance(sid, str) else str(sid or "")
                rev_i = rev if revs_are_ints else int(rev or 0)
                pk_s = pk.strip().upper() if isinstance(pk, str) else str(pk or "").strip().upper()
                row_tuple = (k_at_ns, p_end_ns, rev_i, fval, pk_s)

                if sid_s and iid_s not in row_source_by_id:
                    row_source_by_id[iid_s] = sid_s

                if (scope is None or scope == "standard") and met_s in std_stored:
                    if iid_s != last_iid:
                        last_iid = iid_s
                        last_std_map = std_facts.get(iid_s)
                        if last_std_map is None:
                            last_std_map = {}
                            std_facts[iid_s] = last_std_map
                    assert last_std_map is not None
                    mlist = last_std_map.get(met_s)
                    if mlist is None:
                        last_std_map[met_s] = [row_tuple]
                    else:
                        mlist.append(row_tuple)
                    if ccy and iid_s not in row_currency_by_id:
                        row_currency_by_id[iid_s] = str(ccy).upper().strip()

                raw_targets = raw_by_metric.get(met_s)
                if raw_targets is not None:
                    for alias, src_f, pk_f in raw_targets:
                        if src_f and sid_s != src_f:
                            continue
                        if pk_f and pk_s != pk_f:
                            continue
                        raw_facts.setdefault(iid_s, {}).setdefault(alias, []).append(row_tuple)

    shares_map = _extract_shares_map(shares_extra, inst_tz_by_id)
    splits_map, divs_map = _extract_actions_maps(ca_extra, info.get("factors"), inst_tz_by_id)
    fx_usd = _extract_fx_usd_map(fx_extra)

    by_id: dict[str, SymbolFundamentals] = {}
    statutory_sources: set[str] = set()
    statutory_used = False
    total_dropped_known_at = 0
    adr_symbols: list[str] = []

    all_iids = list(dict.fromkeys([*inst_by_id.keys(), *std_facts.keys(), *raw_facts.keys()]))
    for iid in all_iids:
        inst = inst_by_id.get(iid) or {}
        if inst and (inst.get("identityVersion") == 1 or str(inst.get("assetClass") or "").lower() == "crypto"):
            continue
        cov = fin_cov_by_id.get(iid) or {}
        cov_source = cov.get("source")
        src_id = str(
            cov.get("sourceId")
            or (cov_source.get("sourceId") if isinstance(cov_source, dict) else "")
            or row_source_by_id.get(iid, "")
        )
        src_name = str(
            cov.get("sourceName")
            or (cov_source.get("name") if isinstance(cov_source, dict) else "")
            or ""
        ).strip()
        raw_mode = cov.get("filingDateMode")
        has_rows = (iid in std_facts) or (iid in raw_facts)
        if raw_mode is None and "filingDateMode" in cov and not has_rows:
            f_mode = "none"
        else:
            f_mode = str(raw_mode or ("strict" if cov.get("pointInTime", True) else "statutory_lag"))
        if f_mode == "statutory_lag" and has_rows:
            statutory_used = True
            statutory_label = src_name or src_id
            if statutory_label:
                statutory_sources.add(statutory_label)
        cadence = str(cov.get("reportingCadence") or "quarterly")
        adr_guard = bool(cov.get("adrGuard", False))
        dropped_cnt = int(cov.get("droppedMissingKnownAtCount") or 0)
        total_dropped_known_at += dropped_cnt

        display_sym = str(inst.get("column") or inst.get("displaySymbol") or inst.get("symbol") or iid)
        if adr_guard:
            adr_symbols.append(display_sym)

        trade_ccy = _inst_trade_currency(inst)
        rep_ccy = (
            str(cov.get("functionalCurrency") or "").upper().strip()
            or row_currency_by_id.get(iid)
            or trade_ccy
        )
        tz_name = inst_tz_by_id.get(iid) or _inst_timezone({"instrumentId": iid}, {})

        sorted_std: dict[str, tuple[FactRow, ...]] = {
            m: tuple(sorted(rows, key=_FACT_SORT_KEY))
            for m, rows in (std_facts.get(iid) or {}).items()
        }
        for m, rows_tuple in list(sorted_std.items()):
            has_q_peers = symbol_has_quarterly_disclosures(sorted_std, exclude_metric=m)
            if resolve_metric_cadence(rows_tuple, reporting_cadence=cadence, has_quarterly_peers=has_q_peers) == "annual":
                sorted_std[m] = AnnualMetricRows(rows_tuple)
        sorted_raw: dict[str, tuple[FactRow, ...]] = {
            a: tuple(sorted(rows, key=_FACT_SORT_KEY))
            for a, rows in (raw_facts.get(iid) or {}).items()
        }
        has_q_std = symbol_has_quarterly_disclosures(sorted_std)
        for a, rows_tuple in list(sorted_raw.items()):
            if resolve_metric_cadence(rows_tuple, reporting_cadence=cadence, has_quarterly_peers=has_q_std) == "annual":
                sorted_raw[a] = AnnualMetricRows(rows_tuple)
        by_id[iid] = SymbolFundamentals(
            instrument_id=iid,
            symbol=display_sym,
            trade_currency=trade_ccy,
            reporting_currency=rep_ccy,
            reporting_cadence=cadence,
            filing_date_mode=f_mode,
            source_id=src_id,
            source_name=src_name,
            adr_guard=adr_guard,
            dropped_missing_known_at=dropped_cnt,
            facts_by_metric=sorted_std,
            raw_facts_by_alias=sorted_raw,
            shares=shares_map.get(iid, ()),
            splits=splits_map.get(iid, ()),
            dividends=divs_map.get(iid, ()),
            timezone=tz_name,
        )
        aliases.setdefault(iid, iid)
        aliases.setdefault(display_sym, iid)

    missing_rep_fx = tuple(sorted(str(c).upper() for c in (info.get("missingReportingFx") or ()) if str(c).strip()))
    return FundamentalsDataset(
        by_id=by_id,
        aliases=aliases,
        fx_usd_per_ccy=fx_usd,
        filing_date_mode=filing_date_mode,
        statutory_lag_used=statutory_used,
        statutory_lag_sources=tuple(sorted(statutory_sources)),
        dropped_missing_known_at=total_dropped_known_at,
        adr_guarded_symbols=tuple(sorted(set(adr_symbols))),
        missing_reporting_fx=missing_rep_fx,
        raw_aliases=tuple(raw_alias_list),
    )


def load_fundamentals_from_freeze(
    freeze_store: Any,
    freeze_id: str,
    info: dict[str, Any],
    *,
    shares_extra: Any = None,
    ca_extra: dict[str, Any] | None = None,
    fx_extra: dict[str, Any] | None = None,
) -> FundamentalsDataset | None:
    """Load ``FundamentalsDataset`` from a freeze if a ``financials`` extra exists, else ``None``."""
    extras_meta = info.get("extras") or {}
    if "financials" not in extras_meta:
        return None
    fin_table = freeze_store.read_extra_table(freeze_id, "financials")
    if fin_table is None:
        return None
    if shares_extra is None and "shares" in extras_meta:
        if hasattr(freeze_store, "read_shares_extra"):
            shares_extra = freeze_store.read_shares_extra(freeze_id, info=info)
        else:
            sh_meta = extras_meta["shares"]
            if isinstance(sh_meta, dict) and sh_meta.get("format") == "parquet":
                shares_extra = freeze_store.read_extra_table(freeze_id, "shares")
            else:
                shares_extra = freeze_store.read_extra(freeze_id, "shares")
    if ca_extra is None and "corporate_actions" in extras_meta:
        ca_extra = freeze_store.read_extra(freeze_id, "corporate_actions")
    if fx_extra is None and "fx" in extras_meta:
        fx_extra = freeze_store.read_extra(freeze_id, "fx")
    return build_fundamentals_dataset(
        financials_table=fin_table,
        info=info,
        shares_extra=shares_extra,
        ca_extra=ca_extra,
        fx_extra=fx_extra,
    )
