"""Non-primary Market series and rules captured alongside the bars that use them."""
from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.instruments import (
    RATIO_CAPABILITIES,
    MarketInstrument,
    derived_value_instrument,
    derived_value_series,
    market_data_series,
)

from ..native import capabilities as CAP
from ..native.fundamentals import STANDARD_STORED_METRICS
from ..native.market_facts import instant_ms
from . import market_inputs as M
from . import research_calendar, research_inputs, strategy_settings
from .allocation_prep import money
from .materials import plain
from .research_data import labels_of

MARGIN_NUMERIC_FIELDS: tuple[str, ...] = (
    "financingBalance",
    "financingBuy",
    "financingRepay",
    "financingNetBuy",
    "lendingVolume",
    "lendingBalance",
    "lendingSell",
    "lendingRepay",
    "lendingNetSell",
    "totalBalance",
)


def _report_stage(call, stage: str) -> None:
    if call is not None:
        call.progress({"stage": stage})


async def _terms(ctx, instruments, start, end, *, cache_only: bool = False):
    by_id = {}
    first_day = (date.fromisoformat(start[:10]) - timedelta(days=1 if len(start) != 10 else 0)).isoformat()
    last_day = (date.fromisoformat(end[:10]) + timedelta(days=2 if len(end) != 10 else 0)).isoformat()
    # Matching uses unadjusted prices. Supplying the exact series avoids
    # calculating and sending a second, independently adjusted price history.
    series = [{"instrumentId": inst["instrumentId"], "series": M.price_series(inst, "1d", False)}
              for inst in instruments]
    args = {"series": series, "allowMissingPrices": True}
    if not cache_only:
        args.update(start=start, end=end)
    async for items in M.term_pages(ctx, args):
        for item in items:
            stock = item.get("stock")
            if stock:
                # Acquisition is a request timestamp. Only actual market facts identify a revision.
                stock.pop("acquiredAt", None)
                sessions = stock.get("sessions") or []
                days = [s["sessionDate"] for s in sessions]
                if days != sorted(set(days)) or (days and not first_day <= days[0] <= days[-1] <= last_day):
                    raise ContractError("conflict", t("Market returned inconsistent trading sessions."))
                # Prices live in the bar partition. Retain the execution terms, tickSchedule, and source digest.
                if isinstance(stock.get("tickSchedule"), list):
                    stock["tickSchedule"] = list(stock["tickSchedule"])
                stock["sessions"] = [
                    {key: s[key] for key in ("sessionDate", "rawLower", "rawUpper", "rawReference",
                                              "rawPriceIncrement", "priceLimitEvidence")}
                    for s in sessions
                ]
            if isinstance(item.get("fx"), dict):
                item["fx"] = dict(item["fx"])
            # Preserve Market's explicit `unavailable` map (D-07) so downstream strategy specs
            # can distinguish unavailable core specs from healthy defaults without guessing.
            if isinstance(item.get("unavailable"), dict):
                item["unavailable"] = dict(item["unavailable"])
            by_id[item["instrumentId"]] = item
    return by_id


def _actions(rows, factors):
    events = defaultdict(dict)
    for row in rows:
        iid, day = row["instrumentId"], row["exDate"]
        event = events[iid].setdefault(day, {"instrumentId": iid, "exDate": day, "ratio": 1.0,
                                              "cashDividend": 0.0, "currency": row["currency"], "knownAt": 0})
        event["knownAt"] = max(event["knownAt"], M.milliseconds(row["knownAt"]))
        if row["ratio"] is not None:
            event["ratio"] *= float(row["ratio"])
        if row["amount"] is not None:
            event["cashDividend"] += float(row["amount"])
            event["currency"] = row["currency"]
    for iid, factors_for_stock in factors.items():
        for row in factors_for_stock:
            day = row["exDate"]
            if row["basis"] == "source" and day not in events[iid]:
                events[iid][day] = {"instrumentId": iid, "exDate": day, "factorOnly": True,
                                    "dividendFactor": float(row["dividendFactor"]), "splitFactor": float(row["splitFactor"]),
                                    "knownAt": M.milliseconds(row["knownAt"])}
    return {iid: [days[d] for d in sorted(days)] for iid, days in events.items()}


def _bars_frame_to_records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    frame = frame.copy()
    frame["time"] = frame["time"] // M.MS
    if "closeTime" in frame.columns:
        frame["closeTime"] = frame["closeTime"].astype("int64") // M.MS
        cols = ["time", "closeTime", "open", "high", "low", "close"]
    else:
        cols = ["time", "open", "high", "low", "close"]
    return frame[cols].to_dict("records")


def _derive_premium_records(
    mark_records: list[dict[str, Any]],
    index_records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Derive exact bar-aligned OHLC premium ratio ``(mark - index) / index`` from mark and index OHLC bars."""
    index_by_time = {int(rec["time"]): rec for rec in index_records if rec.get("time") is not None}
    out: list[dict[str, Any]] = []
    for m in sorted(mark_records, key=lambda rec: int(rec["time"])):
        t_ms = int(m["time"])
        ix = index_by_time.get(t_ms)
        if ix is None:
            continue
        mo, mh, ml, mc = float(m["open"]), float(m["high"]), float(m["low"]), float(m["close"])
        io, ih, il, ic = float(ix["open"]), float(ix["high"]), float(ix["low"]), float(ix["close"])
        if not all(np.isfinite(v) for v in (mo, mh, ml, mc, io, ih, il, ic)):
            continue
        if io <= 0.0 or ih <= 0.0 or il <= 0.0 or ic <= 0.0:
            continue
        p_open = (mo - io) / io
        p_close = (mc - ic) / ic
        p_high = max(p_open, p_close, (mh - ih) / ih)
        p_low = min(p_open, p_close, (ml - il) / il)
        rec: dict[str, Any] = {
            "time": t_ms,
            "open": p_open,
            "high": p_high,
            "low": p_low,
            "close": p_close,
        }
        if m.get("closeTime") is not None:
            rec["closeTime"] = int(m["closeTime"])
        elif ix.get("closeTime") is not None:
            rec["closeTime"] = int(ix["closeTime"])
        out.append(rec)
    return out


async def _read_perpetual_basis(
    ctx,
    inst: dict[str, Any],
    read_start_ns: int,
    end_ns: int | None,
    ref_tf: str,
    basis: str,
    *,
    read_fill: str,
    source=None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    series = M.price_series(inst, ref_tf, False, price_basis=basis)
    frame, rev = await M.read_window(ctx, series, read_start_ns, end_ns, fill=read_fill, source=source)
    if frame.empty:
        return [], rev
    return _bars_frame_to_records(frame), rev


async def _perpetual(
    ctx,
    inst,
    bounds,
    timeframe,
    trigger=None,
    funding=False,
    extras=None,
    revisions=None,
    *,
    bases: Iterable[str] | None = None,
    provenance: dict[str, dict[str, str]] | None = None,
    source=None,
    cache_only: bool = False,
):
    from vocabulary.identity import timeframe_ms

    from .run_data_plan import resolve_mark_index_timeframe

    iid = inst["instrumentId"]
    read_fill = "none" if cache_only else "await"
    if extras is None:
        extras = {}
    if revisions is None:
        revisions = {}

    req_bases: list[str] = []
    for cand in (*(bases or ()), trigger):
        if cand in ("mark", "index", "premium") and cand not in req_bases:
            req_bases.append(cand)

    if req_bases:
        ref_tf = resolve_mark_index_timeframe(timeframe)
        ref_step_ms = int(timeframe_ms(ref_tf, approximate_calendar=True) or 60_000)
        read_start_ns = bounds[0] - ref_step_ms * M.MS if ref_tf != timeframe else bounds[0]
        cached_records: dict[str, list[dict[str, Any]]] = {}
        cached_revs: dict[str, dict[str, Any]] = {}

        for basis in ("mark", "index"):
            if basis not in req_bases:
                continue
            recs, rev = await _read_perpetual_basis(
                ctx, inst, read_start_ns, bounds[1], ref_tf, basis, read_fill=read_fill, source=source,
            )
            revisions[basis] = rev
            if not recs:
                raise ContractError("no_data", t("Market has no {basis} prices for {symbol}.", basis=basis, symbol=inst["symbol"]))
            cached_records[basis] = recs
            cached_revs[basis] = rev
            extras.setdefault(basis, {})[iid] = recs

        if "premium" in req_bases:
            native_recs: list[dict[str, Any]] = []
            native_rev: dict[str, Any] | None = None
            try:
                native_recs, native_rev = await _read_perpetual_basis(
                    ctx, inst, read_start_ns, bounds[1], ref_tf, "premium", read_fill=read_fill, source=source,
                )
            except ContractError as exc:
                if exc.code not in ("unsupported", "no_data", "not_found"):
                    raise
            if native_recs:
                extras.setdefault("premium", {})[iid] = native_recs
                revisions["premium"] = {**(native_rev or {}), "provenance": "native"}
                if provenance is not None:
                    provenance.setdefault("premium", {})[iid] = "native"
            else:
                for basis in ("mark", "index"):
                    if basis in cached_records:
                        continue
                    existing = (extras.get(basis) or {}).get(iid)
                    if existing:
                        cached_records[basis] = existing
                        cached_revs[basis] = revisions.get(basis) or {}
                        continue
                    try:
                        recs, rev = await _read_perpetual_basis(
                            ctx, inst, read_start_ns, bounds[1], ref_tf, basis, read_fill=read_fill, source=source,
                        )
                    except ContractError as exc:
                        if exc.code in ("unsupported", "no_data", "not_found"):
                            recs, rev = [], {}
                        else:
                            raise
                    if recs:
                        cached_records[basis] = recs
                        cached_revs[basis] = rev

                mark_recs = cached_records.get("mark") or []
                index_recs = cached_records.get("index") or []
                if not mark_recs or not index_recs:
                    raise ContractError(
                        "unsupported",
                        t("Market does not publish premium, mark, or index prices for {symbol}.", symbol=inst["symbol"]),
                    )
                derived_recs = _derive_premium_records(mark_recs, index_recs)
                if not derived_recs:
                    raise ContractError(
                        "no_data",
                        t("Market has no aligned mark and index prices to derive premium for {symbol}.", symbol=inst["symbol"]),
                    )
                extras.setdefault("premium", {})[iid] = derived_recs
                revisions["premium"] = {
                    "provenance": "derived_from_mark_index",
                    "mark": cached_revs.get("mark"),
                    "index": cached_revs.get("index"),
                    "count": len(derived_recs),
                }
                if provenance is not None:
                    provenance.setdefault("premium", {})[iid] = "derived_from_mark_index"

    if not funding:
        return
    series = market_data_series(MarketInstrument.from_wire(inst), "funding_rate").to_dict()
    frame, revisions["funding"] = await M.read_window(ctx, series, *bounds, fill=read_fill, source=source)
    rows = [{"instrumentId": iid, "time": M.ms(row.time), "rate": float(row.rate),
             "intervalHours": float(row.intervalHours)} for row in frame.itertuples()]
    if rows:
        # Only a mark whose bar ended at settlement constitutes settlement evidence.
        series = M.price_series(inst, "1h", False, price_basis="mark")
        try:
            marks, revisions["settlementMarks"] = await M.read_window(
                ctx, series, bounds[0] - 3_600_000 * M.MS, bounds[1], fill=read_fill, source=source,
            )
        except ContractError as exc:
            if exc.code not in ("unsupported", "no_data", "not_found"):
                raise
            marks = pd.DataFrame()
            revisions["settlementMarks"] = {"unavailable": exc.code}
        by_time = {M.ms(r.closeTime): float(r.close) for r in marks.itertuples()} if not marks.empty else {}
        for row in rows:
            row["mark"] = by_time.get(row["time"])
    extras.setdefault("funding", {})[iid] = rows


async def _daily(ctx, symbol, start, end, *, adjusted, cache_only: bool = False):
    inst = await M.resolve(ctx, symbol)
    clock = await research_calendar.trading_sessions(ctx, inst["calendarId"], start, end)
    lower, upper = research_calendar.window_ns(clock, start, end)
    series = M.price_series(inst, "1d", adjusted)
    frame, meta = await M.read_window(ctx, series, lower, upper, fill="none" if cache_only else "await")
    if frame.empty:
        return {"instrument": inst, "series": meta, "rows": []}
    times = frame["time"] // M.MS
    labels = labels_of(times, "1d", clock["timezone"], clock["dayStart"])
    days = pd.to_datetime(labels, unit="ms").dt.date.astype(str)
    _, closes = research_calendar.daily_times(days, clock, inst["instrumentId"])
    known = research_calendar.availability_ms(frame, closes)
    rows = [{"label": int(day), "closeAt": int(end_ms), "knownAt": int(at), "close": float(value)}
            for day, end_ms, at, value in zip(labels, closes, known, frame["close"], strict=True)]
    return {"instrument": inst, "series": meta, "rows": rows}


async def _fx_one(ctx, code, start, end, *, cache_only: bool = False):
    candidates: list[tuple[str, bool]] = [
        (f"FX:{code}USD", False),
        (f"FX:USD{code}", True),
        (f"FX:{code}=X", True),
        (f"FX:{code}USD=X", False),
        (f"FX:USD{code}=X", True),
    ]
    if code == "CNH":
        candidates.extend([("FX:CNY=X", True), ("FX:USDCNY=X", True)])
    for symbol, invert in candidates:
        try:
            data = await _daily(ctx, symbol, start, end, adjusted=False, cache_only=cache_only)
        except ContractError as err:
            if err.code not in ("not_found", "no_data"):
                raise
            continue
        if not data["rows"]:
            continue
        if data["instrument"]["assetClass"] not in ("fx", "forex"):
            raise ContractError("conflict", t("Expected a currency pair for {symbol}.", symbol=symbol))
        if any(not np.isfinite(r["close"]) or r["close"] <= 0 for r in data["rows"]):
            raise ContractError("invalid_input", t("Invalid exchange rate for {symbol}.", symbol=symbol))
        return {**data, "invert": invert}
    return None


async def _fx(ctx, codes, start, end, *, cache_only: bool = False):
    result = {}
    for code in sorted(codes - {"USD", ""}):
        leg = await _fx_one(ctx, code, start, end, cache_only=cache_only)
        if leg is None:
            raise ContractError("no_data", t("No exchange rate is available for {code} and USD.", code=code))
        result[f"FX:{code}_USD"] = leg
    return result


async def _fx_layered(
    ctx,
    mandatory_codes: set[str],
    optional_codes: set[str],
    start: str,
    end: str,
    *,
    cache_only: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Fetch mandatory trading/account FX strictly, and optional reporting FX gracefully."""
    result = await _fx(ctx, mandatory_codes, start, end, cache_only=cache_only)
    missing_optional: list[str] = []
    remaining_optional = sorted((optional_codes - mandatory_codes) - {"USD", ""})
    for code in remaining_optional:
        leg = await _fx_one(ctx, code, start, end, cache_only=cache_only)
        if leg is None:
            missing_optional.append(code)
            continue
        result[f"FX:{code}_USD"] = leg
    return result, missing_optional


async def _freeze_derivative_series(ctx, inst, bounds, capability, timeframe, revisions, *, source=None, cache_only: bool = False):
    """Read open_interest or long/short/taker ratio series from Market as strict canonical point-in-time records."""
    from ..native import capabilities as CAP
    from .run_data_plan import DERIVATIVE_CANONICAL_COLUMNS, resolve_ratio_timeframe

    tf = resolve_ratio_timeframe(timeframe) if capability in RATIO_CAPABILITIES else None
    series = market_data_series(MarketInstrument.from_wire(inst), capability, timeframe=tf).to_dict()
    try:
        frame, rev = await M.read_window(ctx, series, *bounds, fill="none" if cache_only else "await", source=source)
    except ContractError as exc:
        if exc.code in ("not_found", "no_data", "unsupported", "unavailable"):
            return []
        raise
    revisions[capability] = rev
    if frame.empty:
        return []
    allowed_cols = DERIVATIVE_CANONICAL_COLUMNS.get(capability, ())
    rows = []
    for row in frame.to_dict("records"):
        rec: dict[str, Any] = {"time": M.ms(row["time"])}
        if row.get("knownAt") is not None:
            rec["knownAt"] = M.ms(row["knownAt"])
        for col in allowed_cols:
            v = row.get(col)
            if v is None or isinstance(v, bool):
                continue
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if np.isfinite(fv):
                rec[col] = fv
        CAP.populate_ratio_shares(capability, rec)
        rows.append(rec)
    return rows


async def _freeze_derived_values(ctx, instruments, specs, info, window, *, cache_only: bool = False):
    """Read provider/key derived_value series (either per-instrument or global synthetic instrument)."""
    out = {}
    read_fill = "none" if cache_only else "await"
    for spec in specs or ():
        if not isinstance(spec, dict):
            continue
        provider = str(spec.get("provider") or "").strip()
        key = str(spec.get("key") or "").strip()
        if not provider or not key:
            continue
        tf = spec.get("timeframe")
        alias = str(spec.get("alias") or f"{provider}.{key}")
        scope = str(spec.get("scope") or "instrument")
        by_target = {}
        targets = (
            [derived_value_instrument(provider, key).to_dict()]
            if scope == "global"
            else instruments
        )
        for inst in targets:
            cal = inst.get("calendarId") or "24_7"
            clock = info["calendars"].get(cal)
            if clock is None:
                clock = await research_calendar.trading_sessions(ctx, cal, window["start"], window.get("end"))
                info["calendars"][cal] = clock
            bounds = research_calendar.window_ns(clock, window["start"], window.get("end"))
            series = derived_value_series(MarketInstrument.from_wire(inst), provider, key, timeframe=tf).to_dict()
            try:
                frame, rev = await M.read_window(ctx, series, *bounds, fill=read_fill)
            except ContractError as exc:
                if exc.code in ("not_found", "no_data", "unsupported", "unavailable"):
                    continue
                raise
            if frame.empty:
                continue
            rows = []
            for row in frame.to_dict("records"):
                val = row.get("value")
                if val is None or not np.isfinite(float(val)):
                    continue
                rec = {"time": M.ms(row["time"]), "value": float(val)}
                if row.get("knownAt") is not None:
                    rec["knownAt"] = M.ms(row["knownAt"])
                rows.append(rec)
            target_id = "__global__" if scope == "global" else inst["instrumentId"]
            by_target[target_id] = rows
            info["revisions"].setdefault(inst["instrumentId"], {})[f"derived:{alias}"] = rev
        out[alias] = {"provider": provider, "key": key, "timeframe": tf, "scope": scope, "byInstrument": by_target}
    return out


_FINANCIALS_REV_KEYS = (
    "sourceId",
    "sourceName",
    "revision",
    "identityRevision",
    "pointInTime",
    "filingDateMode",
    "reportingCadence",
    "functionalCurrency",
    "droppedMissingKnownAtCount",
    "adrGuard",
)
_SHARES_REV_KEYS = (
    "sourceId",
    "sourceName",
    "revision",
    "identityRevision",
    "pointInTime",
    "filingDateMode",
)


def _read_research_parquet_meta(path: str) -> dict[str, Any]:
    schema = pq.read_schema(path)
    raw = (schema.metadata or {}).get(b"talyx.research.meta")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (UnicodeDecodeError, ValueError):
        return {}


def _guard_pit_coverage(
    item: dict[str, Any],
    filing_date_mode: str,
    *,
    require_pit: bool = True,
) -> None:
    """Reject non-PIT sources when strict PIT is requested (skipped for non-financials shares paths)."""
    if not require_pit:
        return
    is_pit = item.get("pointInTime")
    src_obj = item.get("source")
    src_id = item.get("sourceId") or (src_obj.get("sourceId") if isinstance(src_obj, dict) else None)
    has_doc = bool(src_id) or int(item.get("revision") or 0) > 0
    item_mode = str(item.get("filingDateMode") or ("strict" if is_pit is not False else "none"))
    if has_doc and is_pit is False and (filing_date_mode != "statutory_lag" or item_mode == "none"):
        src_name = str(src_id or t("unknown source"))
        raise ContractError(
            "unsupported",
            t("Financial source {source} does not provide strict point-in-time filing dates.", source=src_name),
        )


def _clean_research_rev(item: dict[str, Any], allowed_keys: tuple[str, ...]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in allowed_keys:
        if k in item:
            out[k] = item[k]
    src = item.get("source")
    if isinstance(src, dict):
        if "sourceId" not in out and src.get("sourceId"):
            out["sourceId"] = src["sourceId"]
        if "sourceName" not in out and src.get("name"):
            out["sourceName"] = src["name"]
    return out


_FUND_SECURITY_TYPES: frozenset[str] = frozenset({
    "etf",
    "mutual_fund",
    "closed_end_fund",
    "leveraged_etf",
})


def _is_financials_equity(inst: dict[str, Any] | None) -> bool:
    """Return True when ``inst`` is an equity eligible for corporate financial statements (excludes ETFs/funds)."""
    if not isinstance(inst, dict):
        return True
    sec_type = str(inst.get("securityType") or "").strip().lower()
    if sec_type in _FUND_SECURITY_TYPES:
        return False
    ac = str(inst.get("assetClass") or "").strip().lower()
    if ac:
        return ac in ("equity", "stock")
    mt = str(inst.get("marketType") or "").strip().lower()
    if mt in ("swap", "cfd", "future", "option", "index"):
        return False
    return inst.get("adjustmentEligible") is not False


def _raise_financials_unsupported(
    symbols: list[str],
    *,
    reason: str | None = None,
    no_equities: bool = False,
) -> None:
    sample = ", ".join(symbols[:5])
    if len(symbols) > 5:
        sample = f"{sample} (+{len(symbols) - 5})"
    msg = (
        t(
            "Financial statement data is only available for equities, not ETFs or non-equity instruments: {symbols}.",
            symbols=sample,
        )
        if no_equities
        else t(
            "Financial statement data is not available for {symbols} in the current Market sources.",
            symbols=sample,
        )
    )
    raise ContractError(
        "unsupported",
        msg,
        details={
            "code": "financials_unsupported",
            "symbols": symbols,
            **({"reason": reason} if reason else {}),
        },
    )


async def _check_financials_source_support(ctx, instrument_ids: list[str]) -> set[str] | None:
    """Check local Market coverage metadata to determine which uncached equities have a financials source.

    Returns the set of supported ``instrumentId``s, or ``None`` if a mock test context explicitly omits
    ``market.read_coverage``.
    """
    if not instrument_ids:
        return set()
    mock_actions = getattr(ctx, "actions", None)
    if isinstance(mock_actions, dict) and "market.read_coverage" not in mock_actions:
        return None
    from .data_freeze import _unpack_coverage_rows

    supported: set[str] = set()
    for pos in range(0, len(instrument_ids), M.COVERAGE_BATCH_SIZE):
        batch = instrument_ids[pos : pos + M.COVERAGE_BATCH_SIZE]
        cursor: str | None = None
        page_limit = min(10_000, max(100, len(batch) * 4))
        while True:
            req: dict[str, Any] = {"symbols": batch, "data": "financials", "limit": page_limit}
            if cursor is not None:
                req["cursor"] = cursor
            cov_resp = plain(await ctx.call("market.read_coverage", req))
            for row in _unpack_coverage_rows(cov_resp):
                row_kind = row.get("data") or row.get("kind") or row.get("capability")
                iid = row.get("instrumentId")
                if not iid or (row_kind is not None and row_kind != "financials"):
                    continue
                if row.get("source"):
                    supported.add(str(iid))
            cursor = cov_resp.get("nextCursor")
            if not cursor:
                break
    return supported


async def _freeze_financials_extra(
    ctx,
    stocks: list[str],
    info: dict[str, Any],
    window: dict[str, Any],
    *,
    filing_date_mode: str = "strict",
    raw_financials: list[dict[str, Any]] | None = None,
    call=None,
    cache_only: bool = False,
) -> tuple[dict[str, Any], set[str]]:
    """Freeze financials in ONE whole-batch ``format='file'`` call (never split into REVISION_BATCH)."""
    from .run_data_plan import research_lookback_window

    inst_by_id = {
        str(inst["instrumentId"]): inst
        for inst in (info.get("instruments") or ())
        if isinstance(inst, dict) and inst.get("instrumentId")
    }
    symbol_by_id = {
        iid: str(inst.get("displaySymbol") or inst.get("symbol") or iid)
        for iid, inst in inst_by_id.items()
    }
    equity_stocks = [iid for iid in stocks if _is_financials_equity(inst_by_id.get(str(iid)))]
    if not equity_stocks:
        non_equity_ids = list(stocks) or list(inst_by_id.keys())
        non_equity_syms = [symbol_by_id.get(str(iid), str(iid)) for iid in non_equity_ids] or ["universe"]
        _raise_financials_unsupported(non_equity_syms, reason="no_equity_instruments", no_equities=True)

    _report_stage(call, "fetching_financials")
    lookback = research_lookback_window(window.get("start"), window.get("end"))
    req: dict[str, Any] = {
        "data": "financials",
        "symbols": list(equity_stocks),
        "asOf": window["asOf"],
        "format": "file",
        "includeRevisions": True,
        "pitMode": filing_date_mode,
        "fill": "none" if cache_only else "await",
        **lookback,
    }
    if raw_financials:
        raw_metrics = list(dict.fromkeys(str(spec["metric"]) for spec in raw_financials if spec.get("metric")))
        req["scope"] = "all"
        req["metrics"] = [*STANDARD_STORED_METRICS, *raw_metrics]
    else:
        req["scope"] = "standard"

    resp = plain(await ctx.call("market.read_research", req))
    file_ref = resp.get("file") if isinstance(resp, dict) else None
    if not isinstance(file_ref, dict) or not file_ref.get("path"):
        raise ContractError("conflict", t("Market did not return a Parquet file for financials."))

    file_path = str(file_ref["path"])
    meta_payload = _read_research_parquet_meta(file_path)
    coverage = meta_payload.get("coverage") or []

    trade_ccy_by_id = {
        iid: money(inst.get("currency") or inst.get("quote"))
        for iid, inst in inst_by_id.items()
    }
    optional_fx_codes: set[str] = set()
    unsupported_symbols: list[str] = []
    unsupported_detail: str | None = None
    seen_ids: set[str] = set()
    uncached_ids: list[str] = []

    for item in coverage:
        if not isinstance(item, dict):
            continue
        iid = item.get("instrumentId")
        if not iid:
            continue
        sid = str(iid)
        seen_ids.add(sid)
        src_obj = item.get("source")
        src_id = item.get("sourceId") or (src_obj.get("sourceId") if isinstance(src_obj, dict) else None)
        has_doc = bool(src_id) or int(item.get("revision") or 0) > 0
        prob = item.get("problem")
        if not has_doc and isinstance(prob, dict) and prob.get("code") == "unsupported":
            sym_label = symbol_by_id.get(sid, sid)
            if sym_label not in unsupported_symbols:
                unsupported_symbols.append(sym_label)
            if unsupported_detail is None and prob.get("message"):
                unsupported_detail = str(prob["message"])
            continue
        if cache_only and not has_doc:
            uncached_ids.append(sid)
        _guard_pit_coverage(item, filing_date_mode)
        clean_cov = _clean_research_rev(item, _FINANCIALS_REV_KEYS)
        info["revisions"].setdefault(sid, {})["financials"] = clean_cov
        func_ccy = money(clean_cov.get("functionalCurrency"))
        trd_ccy = trade_ccy_by_id.get(sid, "")
        if func_ccy and trd_ccy and func_ccy != trd_ccy:
            optional_fx_codes.update((func_ccy, trd_ccy))

    if cache_only:
        for iid in equity_stocks:
            sid = str(iid)
            if sid not in seen_ids and sid not in uncached_ids:
                uncached_ids.append(sid)
        if uncached_ids:
            supported_ids = await _check_financials_source_support(ctx, uncached_ids)
            if supported_ids is not None:
                for sid in uncached_ids:
                    if sid not in supported_ids:
                        sym_label = symbol_by_id.get(sid, sid)
                        if sym_label not in unsupported_symbols:
                            unsupported_symbols.append(sym_label)

    if unsupported_symbols:
        _raise_financials_unsupported(unsupported_symbols, reason=unsupported_detail)

    # Inspect distinct row currencies from the Parquet file for layered reporting FX.
    try:
        schema_names = pq.read_schema(file_path).names
        if "instrumentId" in schema_names and "currency" in schema_names:
            tbl = pq.read_table(file_path, columns=["instrumentId", "currency"])
            iids_col = tbl.column("instrumentId").to_pylist()
            ccys_col = tbl.column("currency").to_pylist()
            for iid, raw_ccy in zip(iids_col, ccys_col, strict=True):
                rep_ccy = money(raw_ccy)
                trd_ccy = trade_ccy_by_id.get(str(iid), "")
                if rep_ccy and trd_ccy and rep_ccy != trd_ccy:
                    optional_fx_codes.update((rep_ccy, trd_ccy))
    except OSError:
        pass

    parquet_extra = {
        "__parquet_extra__": True,
        "srcPath": file_path,
        "sha256": file_ref.get("sha256"),
        "meta": {
            "filingDateMode": filing_date_mode,
            "rawSpecs": list(raw_financials or ()),
        },
    }
    return parquet_extra, optional_fx_codes


def _is_cn_instrument(inst: dict[str, Any] | None) -> bool:
    if not isinstance(inst, dict):
        return False
    return CAP.classify_instrument(inst).market == "CN"


def _normalize_margin_date(raw_date: Any) -> str | None:
    if raw_date is None or raw_date == "":
        return None
    if isinstance(raw_date, str):
        text = raw_date.strip()
        if len(text) >= 10 and text[4] == "-" and text[7] == "-":
            return text[:10]
    ms_val = instant_ms(raw_date)
    if ms_val is None:
        return None
    return pd.Timestamp(ms_val, unit="ms", tz="UTC").strftime("%Y-%m-%d")


def _normalize_margin_row(row: dict[str, Any]) -> dict[str, Any] | None:
    known_ms = instant_ms(row.get("knownAt"))
    date_str = _normalize_margin_date(row.get("date"))
    if known_ms is None or date_str is None:
        return None
    rec: dict[str, Any] = {"date": date_str, "knownAt": int(known_ms)}
    for field in MARGIN_NUMERIC_FIELDS:
        raw_val = row.get(field)
        if raw_val is None or raw_val == "":
            continue
        try:
            num = float(raw_val)
        except (TypeError, ValueError):
            continue
        if np.isfinite(num):
            rec[field] = num
    return rec


async def _freeze_stock_research_extras(
    ctx,
    extras,
    stocks,
    info,
    window,
    *,
    filing_date_mode: str = "strict",
    raw_financials: list[dict[str, Any]] | None = None,
    call=None,
    cache_only: bool = False,
) -> set[str]:
    optional_fx_codes: set[str] = set()
    has_financials = "financials" in extras and bool(stocks or info.get("instruments"))
    if has_financials:
        fin_extra, fin_fx = await _freeze_financials_extra(
            ctx,
            stocks,
            info,
            window,
            filing_date_mode=filing_date_mode,
            raw_financials=raw_financials,
            call=call,
            cache_only=cache_only,
        )
        extras["financials"] = fin_extra
        optional_fx_codes.update(fin_fx)

    trade_ccy_by_id = {
        str(inst["instrumentId"]): money(inst.get("currency") or inst.get("quote"))
        for inst in (info.get("instruments") or ())
        if isinstance(inst, dict) and inst.get("instrumentId")
    }

    from .run_data_plan import research_lookback_window

    cn_ids = [
        str(inst["instrumentId"])
        for inst in (info.get("instruments") or ())
        if isinstance(inst, dict) and inst.get("instrumentId") and _is_cn_instrument(inst)
    ]

    lookback = research_lookback_window(window.get("start"), window.get("end"))
    stages = (
        ("corporate_actions", "actions", "fetching_corporate_actions"),
        ("industry", "classification", "fetching_classification"),
        ("shares", "shares", "fetching_shares"),
        ("st", "st", "fetching_st"),
    )
    for kind, data, stage in stages:
        target_syms = cn_ids if kind == "st" else stocks
        if kind not in extras or not target_syms:
            continue
        _report_stage(call, stage)
        req: dict[str, Any] = {**window, "data": data, "symbols": target_syms}
        if kind == "corporate_actions":
            req.update(lookback)
            req["includePrior"] = True
        if kind == "shares":
            # Unified 520d lookback + includePrior=True for baseline PIT shares; always freeze new shares as Parquet.
            req.update(lookback)
            req["includePrior"] = True
            if has_financials:
                req["pitMode"] = filing_date_mode
            file_req = {**req, "format": "file", "fill": "none" if cache_only else "await"}
            resp = plain(await ctx.call("market.read_research", file_req))
            if isinstance(resp, dict) and isinstance(resp.get("file"), dict) and resp["file"].get("path"):
                file_ref = resp["file"]
                meta_payload = _read_research_parquet_meta(str(file_ref["path"]))
                for meta in meta_payload.get("coverage") or ():
                    if isinstance(meta, dict) and meta.get("instrumentId"):
                        _guard_pit_coverage(meta, filing_date_mode, require_pit=has_financials)
                        info["revisions"].setdefault(str(meta["instrumentId"]), {})["shares"] = _clean_research_rev(
                            meta, _SHARES_REV_KEYS
                        )
                extras["shares"] = {
                    "__parquet_extra__": True,
                    "srcPath": str(file_ref["path"]),
                    "sha256": file_ref.get("sha256"),
                    "meta": {"filingDateMode": filing_date_mode} if has_financials else {},
                }
                continue
            if isinstance(resp, dict) and "rows" in resp and not resp.get("nextCursor"):
                material = {"rows": list(resp.get("rows") or ()), "coverage": list(resp.get("coverage") or ())}
            else:
                material = await research_inputs.read_pages(ctx, req, cache_only=cache_only)
        else:
            material = await research_inputs.read_pages(ctx, req, cache_only=cache_only)
        for meta in material["coverage"]:
            if kind == "shares":
                _guard_pit_coverage(meta, filing_date_mode, require_pit=has_financials)
                info["revisions"][meta["instrumentId"]][kind] = _clean_research_rev(meta, _SHARES_REV_KEYS)
            else:
                info["revisions"][meta["instrumentId"]][kind] = meta
        if kind == "corporate_actions":
            extras[kind] = _actions(material["rows"], info["factors"])
            if has_financials:
                for row in material["rows"]:
                    div_ccy = money(row.get("currency"))
                    trd_ccy = trade_ccy_by_id.get(str(row.get("instrumentId") or ""), "")
                    if div_ccy and trd_ccy and div_ccy != trd_ccy:
                        optional_fx_codes.update((div_ccy, trd_ccy))
        else:
            for row in material["rows"]:
                extras[kind].setdefault(row["instrumentId"], []).append(row)

    if "margin" in extras and cn_ids:
        _report_stage(call, "fetching_margin")
        material = await research_inputs.read_pages(
            ctx, {**window, "data": "margin", "symbols": cn_ids}, cache_only=cache_only,
        )
        for meta in material["coverage"]:
            info["revisions"].setdefault(meta["instrumentId"], {})["margin"] = meta
        for row in material["rows"]:
            iid = row.get("instrumentId")
            if not iid:
                continue
            norm = _normalize_margin_row(row)
            if norm is not None:
                extras["margin"].setdefault(str(iid), []).append(norm)
        for rows_list in extras["margin"].values():
            rows_list.sort(key=lambda r: (r["knownAt"], r["date"]))
    return optional_fx_codes


def _span_overlaps_window(spans: list[list[int]], win_start_ms: int, win_end_ms: int | None) -> bool:
    for s, e in spans:
        if e <= win_start_ms:
            continue
        if win_end_ms is not None and s >= win_end_ms:
            continue
        if e > s:
            return True
    return False


def _spans_fully_cover_window(
    spans: list[list[int]],
    win_start_ms: int,
    win_end_ms: int | None,
    *,
    fallback_end_ms: int | None = None,
) -> bool:
    from ..native.signal_engine.liquidations import merge_int_spans

    if not spans:
        return False
    eff_end = (
        win_end_ms
        if win_end_ms is not None
        else (fallback_end_ms if fallback_end_ms is not None else int(datetime.now(UTC).timestamp() * 1000))
    )
    if eff_end <= win_start_ms:
        return True
    merged = merge_int_spans((int(s), int(e)) for s, e in spans)
    return any(s <= win_start_ms and e >= eff_end for s, e in merged)


def _parse_nonneg_float(raw: Any, default: float = 0.0) -> float:
    if raw is None or raw == "" or isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return val if (np.isfinite(val) and val >= 0.0) else default


def _infer_liq_close_ms(
    row: dict[str, Any],
    open_ms: int,
    default_step_ms: int,
    source_segments: list[dict[str, Any]],
    *,
    timeframe: str | None = None,
) -> int:
    from ..native.signal_engine.liquidations import calendar_bar_close_ms

    raw_close = row.get("closeTime")
    if raw_close is not None and raw_close != "":
        try:
            c_int = int(raw_close)
            c_ms = M.ms(raw_close) if abs(c_int) >= 10**14 else c_int
        except (TypeError, ValueError):
            c_ms = M.ms(raw_close)
        if c_ms > open_ms:
            return c_ms
    cal_close = calendar_bar_close_ms(open_ms, timeframe) if timeframe else None
    best_close = cal_close if (cal_close is not None and cal_close > open_ms) else (open_ms + default_step_ms)
    for seg in source_segments:
        s_ms = int(seg.get("startMs") or 0)
        e_ms = int(seg.get("endMs") or 0)
        seg_tf = seg.get("sourceTimeframe")
        if s_ms <= open_ms < e_ms and seg_tf:
            seg_close = calendar_bar_close_ms(open_ms, str(seg_tf))
            if seg_close is not None and seg_close > best_close:
                best_close = seg_close
    return best_close


async def _freeze_liquidations_extra(
    ctx,
    instruments: list[dict[str, Any]],
    info: dict[str, Any],
    window: dict[str, Any],
    timeframe: str,
    *,
    cache_only: bool = False,
) -> dict[str, Any]:
    """Freeze bar-aligned periodic liquidations via Parquet sidecar, preserving coveredSpans even when rows == []."""
    from vocabulary.identity import timeframe_ms

    from ..native.signal_engine.liquidations import is_perp_instrument_dict

    try:
        default_step_ms = int(timeframe_ms(str(timeframe), approximate_calendar=True))
        if default_step_ms <= 0:
            default_step_ms = 60_000
    except ValueError:
        default_step_ms = 60_000

    perp_instruments = [inst for inst in instruments if is_perp_instrument_dict(inst)]
    if not perp_instruments:
        raise ContractError(
            "unsupported",
            t("Liquidations data is only available for crypto perpetual contracts; none of the selected symbols are perpetuals."),
            details={"code": "liquidations_unsupported_universe"},
        )

    read_fill = "none" if cache_only else "await"
    col_iids: list[str] = []
    col_opens: list[int] = []
    col_closes: list[int] = []
    col_longs: list[float] = []
    col_shorts: list[float] = []
    col_counts: list[float] = []
    meta_by_inst: dict[str, dict[str, Any]] = {}
    any_covered = False
    partial_syms: list[str] = []

    for inst in perp_instruments:
        iid = str(inst["instrumentId"])
        sym_label = str(inst.get("displaySymbol") or inst.get("symbol") or iid)
        bounds = research_calendar.window_ns(info["calendars"][inst["calendarId"]], window["start"], window.get("end"))
        win_start_ms = int(bounds[0]) // M.MS
        win_end_ms = (int(bounds[1]) // M.MS) if bounds[1] is not None else None
        series = market_data_series(MarketInstrument.from_wire(inst), "liquidations", timeframe=timeframe).to_dict()
        try:
            # Never forward bar `source` override into periodic liquidations read: bar sources like "binance"
            # only provide tick liquidations, whereas Market must resolve local recordings + configured periodic sources.
            frame, rev = await M.read_window(ctx, series, *bounds, fill=read_fill)
        except ContractError as exc:
            if exc.code in ("not_found", "no_data", "unsupported", "unavailable"):
                meta_by_inst[iid] = {
                    "timeframe": timeframe,
                    "coveredSpans": [],
                    "tickCoveredSpans": [],
                }
                info["revisions"].setdefault(iid, {})["liquidations"] = {"unavailable": exc.code}
                partial_syms.append(sym_label)
                continue
            raise

        info["revisions"].setdefault(iid, {})["liquidations"] = rev
        covered_spans = list(rev.get("coveredSpans") or [])
        tick_covered_spans = list(rev.get("tickCoveredSpans") or [])
        source_segments = list(rev.get("sourceSegments") or [])
        mixed_sources = bool(rev.get("mixedSources", False))

        inst_meta: dict[str, Any] = {
            "timeframe": timeframe,
            "coveredSpans": covered_spans,
            "tickCoveredSpans": tick_covered_spans,
            "mixedSources": mixed_sources,
        }
        if source_segments:
            inst_meta["sourceSegments"] = source_segments
        meta_by_inst[iid] = inst_meta

        bars_rev = (info.get("revisions") or {}).get(iid, {}).get("bars")
        bar_max_close: int | None = None
        if isinstance(bars_rev, dict):
            raw_last_known = bars_rev.get("lastKnownAt")
            raw_last = bars_rev.get("last")
            if isinstance(raw_last_known, (int, float)) and raw_last_known > 0:
                bar_max_close = int(raw_last_known)
            elif isinstance(raw_last, (int, float)) and raw_last > 0:
                bar_max_close = int(raw_last) + default_step_ms

        if _span_overlaps_window(covered_spans, win_start_ms, win_end_ms):
            any_covered = True
        if not _spans_fully_cover_window(covered_spans, win_start_ms, win_end_ms, fallback_end_ms=bar_max_close):
            partial_syms.append(sym_label)

        if not frame.empty:
            for row in frame.to_dict("records"):
                if row.get("time") is None:
                    continue
                open_ms = M.ms(row["time"])
                close_ms = _infer_liq_close_ms(row, open_ms, default_step_ms, source_segments, timeframe=timeframe)
                long_v = _parse_nonneg_float(row.get("longUsd"), default=0.0)
                short_v = _parse_nonneg_float(row.get("shortUsd"), default=0.0)
                count_v = _parse_nonneg_float(row.get("count"), default=float("nan"))
                col_iids.append(iid)
                col_opens.append(int(open_ms))
                col_closes.append(int(close_ms))
                col_longs.append(long_v)
                col_shorts.append(short_v)
                col_counts.append(count_v)

    if not any_covered:
        start_s = str(window.get("start") or "")[:10]
        end_s = str(window.get("end") or "latest")[:10]
        raise ContractError(
            "no_data",
            t(
                "No liquidation coverage is available for any instrument in the requested window ({start} to {end}). "
                "Enable live recording or configure a liquidation data source (e.g. Coinalyze).",
                start=start_s,
                end=end_s,
            ),
            details={
                "code": "liquidations_no_coverage",
                "symbols": [str(inst.get("displaySymbol") or inst.get("symbol") or inst["instrumentId"]) for inst in perp_instruments],
                "start": start_s,
                "end": end_s,
            },
        )

    if partial_syms:
        info.setdefault("warnings", []).append({
            "code": "liquidations_partial_coverage",
            "symbols": partial_syms[:20],
            "count": len(partial_syms),
            "message": t(
                "Liquidation coverage is incomplete for {count} instrument(s) (e.g. {sample}); uncovered bars remain NaN.",
                count=len(partial_syms),
                sample=", ".join(partial_syms[:3]),
            ),
        })

    liq_meta = {
        "timeframe": timeframe,
        "byInstrument": meta_by_inst,
    }
    schema = pa.schema(
        [
            pa.field("instrumentId", pa.string()),
            pa.field("openMs", pa.int64()),
            pa.field("closeMs", pa.int64()),
            pa.field("longUsd", pa.float64()),
            pa.field("shortUsd", pa.float64()),
            pa.field("count", pa.float64()),
        ],
        metadata={
            b"talyx.liquidations.meta": json.dumps(liq_meta, separators=(",", ":"), sort_keys=True).encode("utf-8")
        },
    )
    table = pa.table(
        {
            "instrumentId": pa.array(col_iids, type=pa.string()),
            "openMs": pa.array(col_opens, type=pa.int64()),
            "closeMs": pa.array(col_closes, type=pa.int64()),
            "longUsd": pa.array(col_longs, type=pa.float64()),
            "shortUsd": pa.array(col_shorts, type=pa.float64()),
            "count": pa.array(col_counts, type=pa.float64()),
        },
        schema=schema,
    )
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink)
    return {
        "__parquet_extra__": True,
        "bytes": sink.getvalue().to_pybytes(),
        "meta": {"timeframe": timeframe, "rowCount": len(col_iids)},
    }


async def _freeze_market_aux_series(
    ctx, instruments, extras, info, window, timeframe, trigger, derived_series,
    *, provenance: dict[str, dict[str, str]] | None = None, source=None, call=None, cache_only: bool = False,
) -> bool:
    from .run_data_plan import DERIVATIVE_CAPABILITIES

    aux_reported = False

    def _mark_aux() -> None:
        nonlocal aux_reported
        if not aux_reported:
            _report_stage(call, "fetching_aux")
            aux_reported = True

    for inst in instruments:
        if inst["marketType"] == "swap":
            perp_bases = [b for b in ("mark", "index", "premium") if b in extras or trigger == b]
            want_funding = "funding" in extras
            if perp_bases or want_funding:
                _mark_aux()
                bounds = research_calendar.window_ns(info["calendars"][inst["calendarId"]], window["start"], window.get("end"))
                await _perpetual(
                    ctx, inst, bounds, timeframe, None, want_funding, extras,
                    info["revisions"][inst["instrumentId"]],
                    bases=perp_bases, provenance=provenance, source=source, cache_only=cache_only,
                )
        for deriv_kind in DERIVATIVE_CAPABILITIES:
            if deriv_kind in extras:
                _mark_aux()
                bounds = research_calendar.window_ns(info["calendars"][inst["calendarId"]], window["start"], window.get("end"))
                rows = await _freeze_derivative_series(
                    ctx, inst, bounds, deriv_kind, timeframe, info["revisions"][inst["instrumentId"]],
                    source=source, cache_only=cache_only,
                )
                if rows:
                    extras[deriv_kind][inst["instrumentId"]] = rows
    if "liquidations" in extras:
        _mark_aux()
        extras["liquidations"] = await _freeze_liquidations_extra(
            ctx, instruments, info, window, timeframe, cache_only=cache_only,
        )
    if "derived_value" in extras and derived_series:
        _mark_aux()
        extras["derived_value"] = await _freeze_derived_values(
            ctx, instruments, derived_series, info, window, cache_only=cache_only,
        )
    return aux_reported


async def freeze_auxiliaries(
    ctx, requested, info, window, timeframe,
    *, strategy, allocation, derived_series=None, source=None,
    filing_date_mode: str = "strict", raw_financials: list[dict[str, Any]] | None = None,
    call=None, cache_only: bool = False,
):
    instruments = info["instruments"]
    stocks = [r["instrumentId"] for r in instruments if r["adjustmentEligible"]]
    first, last = info["coverage"]["start"], info["coverage"]["end"]
    extras = {kind: {} for kind in requested}
    if "limits" in extras:
        _report_stage(call, "fetching_limits")
        extras["limits"] = await _terms(ctx, instruments, window["start"], window.get("end") or last, cache_only=cache_only)
    optional_fx_codes = await _freeze_stock_research_extras(
        ctx, extras, stocks, info, window,
        filing_date_mode=filing_date_mode, raw_financials=raw_financials,
        call=call, cache_only=cache_only,
    )
    trigger = None
    benchmark, irx = [], False
    strategy_fx_codes: set[str] = set()
    if strategy is not None:
        market, run = strategy_settings.resolve(instruments, strategy, terms_by_id=extras.get("limits"))
        inst_markets = {strategy_settings.infer_market(inst) for inst in instruments}
        trigger = run["exchange"]["stopTrigger"]
        if run["benchmark"]["kind"] == "symbol":
            benchmark = [run["benchmark"]["symbol"]]
        irx = run["riskFree"]["basis"] == "irx"
        if "CRYPTO_PERP" in inst_markets:
            if not run["costs"].get("funding", True):
                extras.pop("funding", None)
            if run["exchange"]["liquidation"]:
                extras["mark"] = {}
        acct_ccy = money(run.get("currency"))
        inst_ccys = {money(inst.get("currency") or inst.get("quote")) for inst in instruments}
        tax_ccys = {
            money(row.get("taxCurrency"))
            for item in (extras.get("limits") or {}).values()
            for row in ((item.get("stock") or {}).get("taxes") or [])
            if row.get("taxCurrency")
        }
        cfd_ccys: set[str] = set()
        for item in (extras.get("limits") or {}).values():
            cfd = item.get("cfd") or {}
            if not isinstance(cfd, dict):
                continue
            m_ccy = money(cfd.get("currencyMargin"))
            b_ccy = money(cfd.get("currencyBase"))
            # Skip currencyMargin when equal to currencyBase (e.g. BTC on BTCUSD CFD), since price*fx converts base->account.
            if m_ccy and (not b_ccy or m_ccy != b_ccy):
                cfd_ccys.add(m_ccy)
            for val in (cfd.get("currencyProfit"), cfd.get("tickValueCurrency")):
                if val:
                    cfd_ccys.add(money(val))
        all_ccys = (inst_ccys | tax_ccys | cfd_ccys | ({acct_ccy} if acct_ccy else set())) - {""}
        if len(all_ccys) > 1:
            strategy_fx_codes = all_ccys
    extra_provenance: dict[str, dict[str, str]] = {}
    aux_reported = await _freeze_market_aux_series(
        ctx, instruments, extras, info, window, timeframe, trigger, derived_series,
        provenance=extra_provenance, source=source, call=call, cache_only=cache_only,
    )
    if allocation is not None:
        benchmark = allocation["benchmark"]
        irx = allocation["irx"]
        if allocation.get("strategyCalendars"):
            first = min(first, allocation["strategyStart"])
            last = max(last, allocation["strategyEnd"])
    prior = (date.fromisoformat(first) - timedelta(days=30)).isoformat()
    if irx:
        if not aux_reported:
            _report_stage(call, "fetching_aux")
            aux_reported = True
        rate = await _daily(ctx, "^IRX", prior, last, adjusted=False, cache_only=cache_only)
        if not rate["rows"]:
            raise ContractError("no_data", t("Market has no ^IRX closes in this period"))
        extras["riskFree"] = {"^IRX": rate}
    if benchmark:
        if not aux_reported:
            _report_stage(call, "fetching_aux")
            aux_reported = True
        extras["benchmark"] = {}
        for symbol in benchmark:
            try:
                data = await _daily(ctx, symbol, prior, last, adjusted=True, cache_only=cache_only)
            except (TimeoutError, ContractError) as exc:
                if isinstance(exc, ContractError) and exc.code not in ("not_found", "no_data", "unavailable", "source_unavailable", "rate_limited"):
                    raise
                data = {"rows": [], "problem": str(exc)}
            extras["benchmark"][symbol] = data
    inst_fx_codes = {money(inst.get("currency") or inst.get("quote")) for inst in instruments} - {""}
    mandatory_fx_currencies: set[str] = set()
    if allocation is not None:
        alloc_ccys = set(inst_fx_codes) | set(allocation["currencies"])
        alloc_ccys.discard("")
        if alloc_ccys and alloc_ccys != {allocation["base"]}:
            mandatory_fx_currencies.update(alloc_ccys)
            mandatory_fx_currencies.add(allocation["base"])
        for data in extras.get("benchmark", {}).values():
            if data["rows"]:
                ccy = money(data["instrument"].get("currency") or data["instrument"].get("quote"))
                if ccy and ccy != allocation["base"]:
                    mandatory_fx_currencies.update((ccy, allocation["base"]))
    elif strategy is not None:
        if strategy_fx_codes:
            mandatory_fx_currencies.update(strategy_fx_codes)
        elif len(inst_fx_codes) > 1 or "fx" in requested:
            mandatory_fx_currencies.update(inst_fx_codes)
        strat_acct_ccy = money(run.get("currency"))
        for b_data in extras.get("benchmark", {}).values():
            if b_data.get("rows") and isinstance(b_data.get("instrument"), dict):
                b_ccy = money(b_data["instrument"].get("currency") or b_data["instrument"].get("quote"))
                if b_ccy and strat_acct_ccy and b_ccy != strat_acct_ccy:
                    mandatory_fx_currencies.update((b_ccy, strat_acct_ccy))
    else:
        if "fx" in requested:
            mandatory_fx_currencies.update(inst_fx_codes)

    optional_reporting_fx_currencies = set(optional_fx_codes)
    if mandatory_fx_currencies or optional_reporting_fx_currencies:
        if not aux_reported:
            _report_stage(call, "fetching_aux")
        fx_data, missing_rep_fx = await _fx_layered(
            ctx,
            mandatory_fx_currencies,
            optional_reporting_fx_currencies,
            prior,
            last,
            cache_only=cache_only,
        )
        if fx_data or "fx" in requested:
            extras["fx"] = fx_data
        if missing_rep_fx:
            info["missingReportingFx"] = sorted(missing_rep_fx)
    out: dict[str, Any] = {}
    for kind, values in extras.items():
        if isinstance(values, dict) and values.get("__parquet_extra__"):
            out[kind] = values
        else:
            entry: dict[str, Any] = {"kind": kind, "byInstrument": values}
            if kind in extra_provenance and extra_provenance[kind]:
                entry["provenance"] = extra_provenance[kind]
            out[kind] = entry
    return out
